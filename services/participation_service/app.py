"""participation-service: участие в закупках, счётчики набора, фиксация участников (freeze), выдача товара.

Реализует api/participation-service.yaml. Правила записи проверяются по локальному снимку закупки,
который обновляется событиями purchase-service, поэтому запись не требует синхронного вызова других сервисов.
"""
import logging
import uuid

from flask import jsonify, request

from ..common.app_factory import make_app, json_body, page_params, page_result
from ..common.auth import require, require_service
from ..common.config import Settings, iso, parse_iso
from ..common.contract import Contract
from ..common.db import Database, dumps, loads
from ..common.idempotency import Idempotency
from ..common.messaging import Messaging, HttpBroker
from ..common.money import D, qty_json, amount_of, tier_price, next_tier, is_multiple, money, round_money
from ..common.problem import bad_request, conflict, forbidden, not_found, ApiError

SERVICE = "participation-service"
PSTATUSES = ["ACTIVE", "FROZEN", "READY_FOR_PICKUP", "HANDED_OVER", "CANCELLED"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS purchase_snapshots (
  purchase_id TEXT PRIMARY KEY, organizer_id TEXT NOT NULL, title TEXT NOT NULL, unit TEXT NOT NULL,
  quantity_step TEXT NOT NULL, min_total TEXT NOT NULL, max_total TEXT, wholesale_price TEXT NOT NULL,
  price_tiers TEXT NOT NULL, deadline TEXT NOT NULL, pickup_location TEXT, status TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS participations (
  id TEXT PRIMARY KEY, purchase_id TEXT NOT NULL, user_id TEXT NOT NULL, quantity TEXT NOT NULL, status TEXT NOT NULL,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_active_participation ON participations(purchase_id, user_id) WHERE status <> 'CANCELLED';
CREATE TABLE IF NOT EXISTS progress (
  purchase_id TEXT PRIMARY KEY, total_quantity TEXT NOT NULL DEFAULT '0', participants_count INTEGER NOT NULL DEFAULT 0,
  version INTEGER NOT NULL DEFAULT 0, locked INTEGER NOT NULL DEFAULT 0, freeze_saga_id TEXT, freeze_result TEXT
);
"""


class ParticipationService:
    def __init__(self, app, settings, db, messaging):
        self.app, self.s, self.db, self.msg = app, settings, db, messaging
        self.clock = app.clock
        self.log = logging.getLogger(SERVICE + ".domain")

    # ---------- вспомогательное ----------
    def snapshot(self, pid, required=True):
        s = self.db.one("SELECT * FROM purchase_snapshots WHERE purchase_id=?", (pid,))
        if not s and required:
            raise not_found("Закупка не найдена (данные о ней ещё не получены или её не существует)")
        return s

    def progress(self, pid):
        self.db.execute("INSERT OR IGNORE INTO progress(purchase_id) VALUES (?)", (pid,))
        return self.db.one("SELECT * FROM progress WHERE purchase_id=?", (pid,))

    def api(self, r):
        s = self.snapshot(r["purchase_id"], required=False)
        out = {"id": r["id"], "purchaseId": r["purchase_id"], "userId": r["user_id"], "quantity": qty_json(D(r["quantity"])),
               "unit": s["unit"] if s else "PCS", "status": r["status"], "createdAt": r["created_at"], "updatedAt": r["updated_at"]}
        if s:
            out["purchaseTitle"] = s["title"]
            total = D(self.progress(r["purchase_id"])["total_quantity"])
            price = tier_price(total, loads(s["wholesale_price"]), loads(s["price_tiers"]))
            out["estimatedAmount"] = money(D(r["quantity"]) * amount_of(price), price["currency"])
        return out

    def row(self, participation_id):
        try:
            uuid.UUID(participation_id)
        except ValueError:
            raise not_found("Участие не найдено")
        r = self.db.one("SELECT * FROM participations WHERE id=?", (participation_id,))
        if not r:
            raise not_found("Участие не найдено")
        return r

    def validate_quantity(self, body, snapshot):
        errors = Contract("participation-service").validate("JoinRequest", body)
        if errors:
            raise bad_request("Запрос не соответствует контракту", errors)
        q = D(body["quantity"])
        if not is_multiple(q, D(snapshot["quantity_step"])):
            raise bad_request("Количество должно быть кратно шагу закупки",
                              [{"field": "quantity", "message": f"кратно {qty_json(D(snapshot['quantity_step']))}"}])
        return q

    def emit_changed(self, pid, reason):
        p = self.db.one("SELECT * FROM progress WHERE purchase_id=?", (pid,))
        self.msg.emit("participations", pid, "participation.changed",
                      {"purchaseId": pid, "totalQuantity": qty_json(D(p["total_quantity"])), "participantsCount": p["participants_count"],
                       "reason": reason, "version": p["version"]})

    def _bump(self, pid, delta_qty, delta_count):
        p = self.progress(pid)
        self.db.execute("UPDATE progress SET total_quantity=?, participants_count=participants_count+?, version=version+1 WHERE purchase_id=?",
                        (str(D(p["total_quantity"]) + delta_qty), delta_count, pid))

    # ---------- пользовательские операции ----------
    def join(self, principal, pid, body):
        with self.db.tx():
            s = self.snapshot(pid)
            prog = self.progress(pid)
            if prog["locked"]:
                raise conflict("PURCHASE_LOCKED", "Набор закрывается, записаться или изменить участие нельзя")
            if s["status"] != "OPEN" or parse_iso(s["deadline"]) <= self.clock.now():
                raise conflict("PURCHASE_NOT_OPEN", "Закупка не принимает участников: набор закрыт или срок вышел")
            q = self.validate_quantity(body, s)
            if self.db.one("SELECT 1 AS x FROM participations WHERE purchase_id=? AND user_id=? AND status<>'CANCELLED'", (pid, principal.user_id)):
                raise conflict("PARTICIPATION_EXISTS", "У вас уже есть участие в этой закупке, измените его через PATCH")
            if s["max_total"] and D(prog["total_quantity"]) + q > D(s["max_total"]):
                raise conflict("LIMIT_EXCEEDED", "Превышен максимальный объём закупки")
            part_id, now = str(uuid.uuid4()), iso(self.clock.now())
            self.db.execute("INSERT INTO participations(id, purchase_id, user_id, quantity, status, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                            (part_id, pid, principal.user_id, str(q), "ACTIVE", now, now))
            self._bump(pid, q, 1)
            self.emit_changed(pid, "JOINED")
            r = self.row(part_id)
        self.log.info("Пользователь %s записался на закупку %s: %s %s (участие %s)", principal.user_id, pid, q, s["unit"], part_id)
        return self.api(r)

    def change(self, principal, part_id, body):
        with self.db.tx():
            r = self.row(part_id)
            if r["user_id"] != principal.user_id:
                raise forbidden("Менять можно только своё участие")
            s, prog = self.snapshot(r["purchase_id"]), self.progress(r["purchase_id"])
            if r["status"] != "ACTIVE" or prog["locked"]:
                raise conflict("PURCHASE_LOCKED", "Набор закрыт или закрывается, количество изменить нельзя")
            q = self.validate_quantity(body, s)
            delta = q - D(r["quantity"])
            if s["max_total"] and D(prog["total_quantity"]) + delta > D(s["max_total"]):
                raise conflict("LIMIT_EXCEEDED", "Превышен максимальный объём закупки")
            self.db.execute("UPDATE participations SET quantity=?, updated_at=? WHERE id=?", (str(q), iso(self.clock.now()), part_id))
            self._bump(r["purchase_id"], delta, 0)
            self.emit_changed(r["purchase_id"], "CHANGED")
            r = self.row(part_id)
        self.log.info("Участие %s: количество изменено на %s", part_id, q)
        return self.api(r)

    def cancel(self, principal, part_id):
        with self.db.tx():
            r = self.row(part_id)
            if r["user_id"] != principal.user_id:
                raise forbidden("Отменять можно только своё участие")
            if r["status"] == "CANCELLED":
                return
            prog = self.progress(r["purchase_id"])
            if r["status"] != "ACTIVE" or prog["locked"]:
                raise conflict("PURCHASE_LOCKED", "Набор закрыт или закрывается, отменить участие нельзя")
            self.db.execute("UPDATE participations SET status='CANCELLED', updated_at=? WHERE id=?", (iso(self.clock.now()), part_id))
            self._bump(r["purchase_id"], -D(r["quantity"]), -1)
            self.emit_changed(r["purchase_id"], "CANCELLED")
            s = self.snapshot(r["purchase_id"], required=False)
            self.msg.emit("participations", r["purchase_id"], "participation.cancelled",
                          {"participationId": part_id, "purchaseId": r["purchase_id"], "userId": r["user_id"],
                           "purchaseTitle": s["title"] if s else "", "reason": "BY_USER"})
        self.log.info("Участие %s отменено пользователем", part_id)

    def handover(self, principal, part_id):
        with self.db.tx():
            r = self.row(part_id)
            s = self.snapshot(r["purchase_id"])
            if s["organizer_id"] != principal.user_id:
                raise forbidden("Выдачу отмечает организатор закупки")
            if r["status"] == "HANDED_OVER":
                return self.api(r)
            if r["status"] != "READY_FOR_PICKUP":
                raise conflict("NOT_READY_FOR_PICKUP", "Выдача возможна после перехода закупки в статус DELIVERED")
            self.db.execute("UPDATE participations SET status='HANDED_OVER', updated_at=? WHERE id=?", (iso(self.clock.now()), part_id))
            left = self.db.one("SELECT COUNT(*) AS c FROM participations WHERE purchase_id=? AND status NOT IN ('HANDED_OVER','CANCELLED')", (r["purchase_id"],))["c"]
            if left == 0:
                done = self.db.one("SELECT COUNT(*) AS c FROM participations WHERE purchase_id=? AND status='HANDED_OVER'", (r["purchase_id"],))["c"]
                self.msg.emit("participations", r["purchase_id"], "participation.all-handed-over", {"purchaseId": r["purchase_id"], "handedOverCount": done})
                self.log.info("Закупка %s: товар выдан всем участникам (%s)", r["purchase_id"], done)
            r = self.row(part_id)
        self.log.info("Участие %s: товар выдан", part_id)
        return self.api(r)

    # ---------- внутренние операции (шаги саги) ----------
    def freeze_purchase(self, pid, body):
        errors = Contract("participation-service").validate("FreezeRequest", body)
        if errors:
            raise bad_request("Запрос не соответствует контракту", errors)
        saga_id, minimum = body["sagaId"], D(body["minTotalQuantity"])
        with self.db.tx():
            prog = self.progress(pid)
            if prog["locked"]:
                if prog["freeze_saga_id"] == saga_id and prog["freeze_result"]:
                    self.log.info("freeze по саге %s повторён - возвращаю прежний результат", saga_id)
                    return loads(prog["freeze_result"])
                raise conflict("INVALID_STATE", "Закупка уже зафиксирована другой сагой")
            total = D(prog["total_quantity"])
            if total < minimum:
                self.log.warning("freeze закупки %s отклонён: набрано %s, нужно не меньше %s", pid, total, minimum)
                raise conflict("MIN_VOLUME_NOT_REACHED", f"Набрано {total}, минимум {minimum}")
            n = self.db.execute("UPDATE participations SET status='FROZEN', updated_at=? WHERE purchase_id=? AND status='ACTIVE'",
                                (iso(self.clock.now()), pid)).rowcount
            result = {"purchaseId": pid, "sagaId": saga_id, "totalQuantity": qty_json(total),
                      "participantsCount": prog["participants_count"], "frozenAt": iso(self.clock.now())}
            self.db.execute("UPDATE progress SET locked=1, freeze_saga_id=?, freeze_result=? WHERE purchase_id=?", (saga_id, dumps(result), pid))
        self.log.info("Закупка %s: участия зафиксированы (%s шт.), блокировка включена, сага %s", pid, n, saga_id)
        return result

    def list_frozen(self, pid):
        page, size = page_params(200, 500)
        prog = self.db.one("SELECT * FROM progress WHERE purchase_id=?", (pid,))
        if not prog or not prog["locked"]:
            raise conflict("PURCHASE_NOT_FROZEN", "Набор по закупке не зафиксирован")
        total = self.db.one("SELECT COUNT(*) AS c FROM participations WHERE purchase_id=? AND status='FROZEN'", (pid,))["c"]
        rows = self.db.query("SELECT * FROM participations WHERE purchase_id=? AND status='FROZEN' ORDER BY created_at, id LIMIT ? OFFSET ?",
                             (pid, size, page * size))
        items = [{"participationId": r["id"], "userId": r["user_id"], "quantity": qty_json(D(r["quantity"]))} for r in rows]
        return page_result(items, page, size, total)

    # ---------- обработчики событий ----------
    def on_purchase_snapshot(self, msg):
        p = msg["payload"]
        self.db.execute(
            "INSERT INTO purchase_snapshots(purchase_id, organizer_id, title, unit, quantity_step, min_total, max_total, wholesale_price, price_tiers, deadline, pickup_location, status)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(purchase_id) DO UPDATE SET organizer_id=excluded.organizer_id, title=excluded.title,"
            " unit=excluded.unit, quantity_step=excluded.quantity_step, min_total=excluded.min_total, max_total=excluded.max_total,"
            " wholesale_price=excluded.wholesale_price, price_tiers=excluded.price_tiers, deadline=excluded.deadline,"
            " pickup_location=excluded.pickup_location, status=excluded.status",
            (p["purchaseId"], p["organizerId"], p["title"], p["unit"], str(D(p["quantityStep"])), str(D(p["minTotalQuantity"])),
             str(D(p["maxTotalQuantity"])) if p.get("maxTotalQuantity") is not None else None, dumps(p["wholesaleUnitPrice"]),
             dumps(p.get("priceTiers", [])), p["recruitmentDeadline"], p["pickupLocation"], p["status"]))
        self.log.info("Снимок закупки %s обновлён (статус %s)", p["purchaseId"], p["status"])

    def on_ordered(self, msg):
        self.db.execute("UPDATE purchase_snapshots SET status='ORDERED' WHERE purchase_id=?", (msg["payload"]["purchaseId"],))

    def on_delivered(self, msg):
        p = msg["payload"]
        with self.db.tx():
            self.db.execute("UPDATE purchase_snapshots SET status='DELIVERED' WHERE purchase_id=?", (p["purchaseId"],))
            s = self.snapshot(p["purchaseId"], required=False)
            rows = self.db.query("SELECT * FROM participations WHERE purchase_id=? AND status='FROZEN'", (p["purchaseId"],))
            for r in rows:
                self.db.execute("UPDATE participations SET status='READY_FOR_PICKUP', updated_at=? WHERE id=?", (iso(self.clock.now()), r["id"]))
                self.msg.emit("participations", p["purchaseId"], "participation.pickup-ready",
                              {"participationId": r["id"], "purchaseId": p["purchaseId"], "userId": r["user_id"],
                               "purchaseTitle": s["title"] if s else "", "quantity": qty_json(D(r["quantity"])),
                               "unit": s["unit"] if s else "PCS", "pickupLocation": p["pickupLocation"]})
        self.log.info("Закупка %s доставлена: %s участий готовы к выдаче", p["purchaseId"], len(rows))

    def on_cancelled(self, msg):
        p = msg["payload"]
        with self.db.tx():
            self.db.execute("UPDATE purchase_snapshots SET status='CANCELLED' WHERE purchase_id=?", (p["purchaseId"],))
            self.progress(p["purchaseId"])
            self.db.execute("UPDATE progress SET locked=1 WHERE purchase_id=?", (p["purchaseId"],))
            rows = self.db.query("SELECT * FROM participations WHERE purchase_id=? AND status NOT IN ('CANCELLED','HANDED_OVER')", (p["purchaseId"],))
            for r in rows:
                self.db.execute("UPDATE participations SET status='CANCELLED', updated_at=? WHERE id=?", (iso(self.clock.now()), r["id"]))
                self.msg.emit("participations", p["purchaseId"], "participation.cancelled",
                              {"participationId": r["id"], "purchaseId": p["purchaseId"], "userId": r["user_id"],
                               "purchaseTitle": p["title"], "reason": "PURCHASE_CANCELLED"})
        self.log.info("Закупка %s отменена: отменено %s участий", p["purchaseId"], len(rows))

    def on_unfreeze(self, msg):
        p = msg["payload"]
        with self.db.tx():
            prog = self.db.one("SELECT * FROM progress WHERE purchase_id=?", (p["purchaseId"],))
            if not prog or not prog["locked"] or prog["freeze_saga_id"] != p["sagaId"]:
                self.log.info("Команда unfreeze по саге %s: размораживать нечего (уже выполнено или другая сага)", p["sagaId"])
                return
            n = self.db.execute("UPDATE participations SET status='ACTIVE', updated_at=? WHERE purchase_id=? AND status='FROZEN'",
                                (iso(self.clock.now()), p["purchaseId"])).rowcount
            self.db.execute("UPDATE progress SET locked=0, freeze_saga_id=NULL, freeze_result=NULL, version=version+1 WHERE purchase_id=?", (p["purchaseId"],))
            self.emit_changed(p["purchaseId"], "CHANGED")
        self.log.warning("КОМПЕНСАЦИЯ: закупка %s разморожена (%s участий снова ACTIVE), сага %s", p["purchaseId"], n, p["sagaId"])


def create_app(overrides=None, broker=None):
    settings = Settings(overrides)
    app = make_app(SERVICE, settings)
    db = Database(settings["DB_PATH"])
    db.init(SCHEMA)
    idem = Idempotency(db, SERVICE, app.clock)
    box = {}
    handlers = {
        "purchase.published": lambda m: box["svc"].on_purchase_snapshot(m),
        "purchase.updated": lambda m: box["svc"].on_purchase_snapshot(m),
        "purchase.ordered": lambda m: box["svc"].on_ordered(m),
        "purchase.delivered": lambda m: box["svc"].on_delivered(m),
        "purchase.cancelled": lambda m: box["svc"].on_cancelled(m),
        "participation.unfreeze": lambda m: box["svc"].on_unfreeze(m),
    }
    msg = Messaging(SERVICE, db, broker or HttpBroker(settings["BROKER_URL"]), ["purchases", "participation-commands"], handlers,
                    retry_backoff=settings.f("RETRY_BACKOFF") / 5)
    svc = ParticipationService(app, settings, db, msg)
    box["svc"] = svc
    app.svc, app.messaging, app.db = svc, msg, db
    secret = settings["JWT_SECRET"]

    @app.post("/api/v1/purchases/<pid>/participations")
    def join(pid):
        p = require(secret, "PARTICIPANT")
        body = json_body()
        return idem.run(p.user_id, lambda: (201, svc.join(p, pid, body)), {"pid": pid, **body})

    @app.get("/api/v1/purchases/<pid>/participations")
    def list_for_purchase(pid):
        p = require(secret, "ORGANIZER", "ADMIN")
        s = svc.snapshot(pid)
        if not p.has("ADMIN") and s["organizer_id"] != p.user_id:
            raise forbidden("Список участников доступен организатору закупки")
        page, size = page_params()
        status = request.args.get("status")
        conds, params = ["purchase_id=?"], [pid]
        if status:
            if status not in PSTATUSES:
                raise bad_request("Неизвестный статус")
            conds.append("status=?"); params.append(status)
        where = "WHERE " + " AND ".join(conds)
        total = db.one(f"SELECT COUNT(*) AS c FROM participations {where}", params)["c"]
        rows = db.query(f"SELECT * FROM participations {where} ORDER BY created_at, id LIMIT ? OFFSET ?", (*params, size, page * size))
        return jsonify(page_result([svc.api(r) for r in rows], page, size, total))

    @app.get("/api/v1/purchases/<pid>/progress")
    def progress(pid):
        require(secret)
        s = svc.snapshot(pid)
        prog = svc.progress(pid)
        total = D(prog["total_quantity"])
        tiers, wholesale = loads(s["price_tiers"]), loads(s["wholesale_price"])
        out = {"purchaseId": pid, "collectedQuantity": qty_json(total), "participantsCount": prog["participants_count"],
               "minTotalQuantity": qty_json(D(s["min_total"])), "minVolumeReached": total >= D(s["min_total"]),
               "currentUnitPrice": tier_price(total, wholesale, tiers)}
        if s["max_total"]:
            out["maxTotalQuantity"] = qty_json(D(s["max_total"]))
        nt = next_tier(total, tiers)
        if nt:
            out["nextTier"] = {"fromTotalQuantity": nt["fromTotalQuantity"], "unitPrice": nt["unitPrice"]}
        return jsonify(out)

    @app.get("/api/v1/users/me/participations")
    def my_participations():
        p = require(secret)
        page, size = page_params()
        status = request.args.get("status")
        conds, params = ["user_id=?"], [p.user_id]
        if status:
            if status not in PSTATUSES:
                raise bad_request("Неизвестный статус")
            conds.append("status=?"); params.append(status)
        where = "WHERE " + " AND ".join(conds)
        total = db.one(f"SELECT COUNT(*) AS c FROM participations {where}", params)["c"]
        rows = db.query(f"SELECT * FROM participations {where} ORDER BY created_at DESC, id LIMIT ? OFFSET ?", (*params, size, page * size))
        return jsonify(page_result([svc.api(r) for r in rows], page, size, total))

    @app.get("/api/v1/participations/<part_id>")
    def get_participation(part_id):
        p = require(secret)
        r = svc.row(part_id)
        s = svc.snapshot(r["purchase_id"], required=False)
        if r["user_id"] != p.user_id and not p.has("ADMIN") and not (s and s["organizer_id"] == p.user_id):
            raise forbidden("Участие доступно владельцу, организатору закупки и администратору")
        return jsonify(svc.api(r))

    @app.patch("/api/v1/participations/<part_id>")
    def change(part_id):
        p = require(secret, "PARTICIPANT")
        return jsonify(svc.change(p, part_id, json_body()))

    @app.delete("/api/v1/participations/<part_id>")
    def cancel(part_id):
        p = require(secret, "PARTICIPANT")
        svc.cancel(p, part_id)
        return "", 204

    @app.post("/api/v1/participations/<part_id>/handover")
    def handover(part_id):
        p = require(secret, "ORGANIZER")
        return jsonify(svc.handover(p, part_id))

    @app.post("/internal/v1/purchases/<pid>/freeze")
    def freeze(pid):
        p = require_service(secret)
        body = json_body()
        return idem.run(p.user_id, lambda: (200, svc.freeze_purchase(pid, body)), {"pid": pid, **body})

    @app.get("/internal/v1/purchases/<pid>/participations")
    def list_frozen(pid):
        require_service(secret)
        if app.chaos.on("failInternalList"):
            logging.getLogger(SERVICE).warning("ИМИТАЦИЯ СБОЯ: внутренний список участий недоступен (chaos.failInternalList)")
            raise ApiError(503, "DEPENDENCY_UNAVAILABLE", "Сервис временно недоступен", "Имитация сбоя participation-service")
        return jsonify(svc.list_frozen(pid))

    return app
