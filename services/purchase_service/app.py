"""purchase-service: закупки, статусы, ступенчатые цены, модерация и оркестрация саги «закрытие набора».

Реализует api/purchase-service.yaml. Сага (оркестратор - этот сервис):
  1) OPEN -> CLOSING, синхронный вызов participation-service /freeze (фиксация участников и проверка минимума);
  2) фиксация цены за единицу и событие purchase.closing-started -> settlement-service создаёт начисления;
  3) settlement.charges-created -> RECRUITMENT_CLOSED; settlement.charges-failed или таймаут -> компенсация:
     CLOSING -> OPEN, команда participation.unfreeze, событие purchase.closing-failed.
"""
import logging
import uuid
from datetime import timedelta

from flask import jsonify, request

from ..common.app_factory import make_app, json_body, page_params, page_result
from ..common.auth import require, require_service
from ..common.config import Settings, iso, parse_iso
from ..common.contract import Contract
from ..common.db import Database, dumps, loads
from ..common.http_client import ServiceClient, DependencyUnavailable
from ..common.idempotency import Idempotency
from ..common.messaging import Messaging, HttpBroker
from ..common.money import D, qty_json, amount_of, tier_price, is_multiple, round_money, money
from ..common.problem import bad_request, conflict, forbidden, not_found, unavailable, ApiError

SERVICE = "purchase-service"
STATUSES = ["OPEN", "CLOSING", "RECRUITMENT_CLOSED", "ORDERED", "DELIVERED", "COMPLETED", "CANCELLED"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS purchases (
  id TEXT PRIMARY KEY, organizer_id TEXT NOT NULL, title TEXT NOT NULL, description TEXT, category TEXT NOT NULL,
  unit TEXT NOT NULL, quantity_step TEXT NOT NULL, min_total TEXT NOT NULL, max_total TEXT,
  retail_price TEXT NOT NULL, wholesale_price TEXT NOT NULL, price_tiers TEXT NOT NULL,
  deadline TEXT NOT NULL, pickup_location TEXT NOT NULL, status TEXT NOT NULL, cancel_reason TEXT, cancel_comment TEXT,
  final_unit_price TEXT, supplier_name TEXT, delivery_cost TEXT, expected_delivery_date TEXT,
  collected_quantity TEXT NOT NULL DEFAULT '0', participants_count INTEGER NOT NULL DEFAULT 0,
  progress_version INTEGER NOT NULL DEFAULT 0, min_notified INTEGER NOT NULL DEFAULT 0,
  all_handed_over INTEGER NOT NULL DEFAULT 0, all_paid INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS sagas (
  id TEXT PRIMARY KEY, purchase_id TEXT NOT NULL, trigger_kind TEXT NOT NULL, status TEXT NOT NULL,
  total_quantity TEXT, participants_count INTEGER, unit_price TEXT, republished INTEGER NOT NULL DEFAULT 0,
  fail_reason TEXT, started_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
"""


def drop_none(d):
    return {k: v for k, v in d.items() if v is not None}


class PurchaseService:
    def __init__(self, app, settings, db, messaging, participation):
        self.app, self.s, self.db, self.msg, self.participation = app, settings, db, messaging, participation
        self.clock = app.clock
        self.log = logging.getLogger(SERVICE + ".domain")

    # ---------- представления ----------
    def row(self, purchase_id):
        try:
            uuid.UUID(purchase_id)
        except ValueError:
            raise not_found("Закупка не найдена")
        r = self.db.one("SELECT * FROM purchases WHERE id=?", (purchase_id,))
        if not r:
            raise not_found("Закупка не найдена")
        return r

    def api(self, r):
        collected = D(r["collected_quantity"])
        tiers = loads(r["price_tiers"])
        wholesale = loads(r["wholesale_price"])
        return drop_none({
            "id": r["id"], "organizerId": r["organizer_id"], "title": r["title"], "description": r["description"],
            "category": r["category"], "unit": r["unit"], "quantityStep": qty_json(D(r["quantity_step"])),
            "minTotalQuantity": qty_json(D(r["min_total"])),
            "maxTotalQuantity": qty_json(D(r["max_total"])) if r["max_total"] else None,
            "retailUnitPrice": loads(r["retail_price"]), "wholesaleUnitPrice": wholesale, "priceTiers": tiers,
            "currentUnitPrice": tier_price(collected, wholesale, tiers),
            "collectedQuantity": qty_json(collected), "participantsCount": r["participants_count"],
            "status": r["status"], "cancelReason": r["cancel_reason"],
            "recruitmentDeadline": r["deadline"], "pickupLocation": r["pickup_location"],
            "finalUnitPrice": loads(r["final_unit_price"]), "supplierName": r["supplier_name"],
            "deliveryCost": loads(r["delivery_cost"]), "expectedDeliveryDate": r["expected_delivery_date"],
            "createdAt": r["created_at"], "updatedAt": r["updated_at"], "version": r["version"],
        })

    def snapshot(self, r):
        return drop_none({
            "purchaseId": r["id"], "organizerId": r["organizer_id"], "title": r["title"], "description": r["description"],
            "category": r["category"], "unit": r["unit"], "quantityStep": qty_json(D(r["quantity_step"])),
            "minTotalQuantity": qty_json(D(r["min_total"])),
            "maxTotalQuantity": qty_json(D(r["max_total"])) if r["max_total"] else None,
            "retailUnitPrice": loads(r["retail_price"]), "wholesaleUnitPrice": loads(r["wholesale_price"]),
            "priceTiers": loads(r["price_tiers"]), "recruitmentDeadline": r["deadline"],
            "pickupLocation": r["pickup_location"], "status": r["status"]})

    def touch(self, purchase_id, **fields):
        """Обновляет поля закупки, увеличивая version. Вызывать внутри транзакции."""
        fields["updated_at"] = iso(self.clock.now())
        sets = ", ".join(f"{k}=?" for k in fields)
        self.db.execute(f"UPDATE purchases SET {sets}, version=version+1 WHERE id=?", (*fields.values(), purchase_id))

    def owned(self, r, principal):
        if r["organizer_id"] != principal.user_id:
            raise forbidden("Операция доступна только организатору этой закупки")

    # ---------- создание и изменение ----------
    def create(self, principal, body):
        errors = Contract("purchase-service").validate("CreatePurchaseRequest", body)
        if errors:
            raise bad_request("Запрос не соответствует контракту", errors)
        step, mn = D(body["quantityStep"]), D(body["minTotalQuantity"])
        mx = D(body["maxTotalQuantity"]) if "maxTotalQuantity" in body else None
        extra = []
        if not is_multiple(mn, step):
            extra.append({"field": "minTotalQuantity", "message": "должно быть кратно quantityStep"})
        if mx is not None and (mx < mn or not is_multiple(mx, step)):
            extra.append({"field": "maxTotalQuantity", "message": "не меньше минимума и кратно quantityStep"})
        wholesale, retail = amount_of(body["wholesaleUnitPrice"]), amount_of(body["retailUnitPrice"])
        if wholesale > retail:
            extra.append({"field": "wholesaleUnitPrice", "message": "оптовая цена не может быть выше розничной"})
        tiers = sorted(body.get("priceTiers", []), key=lambda t: D(t["fromTotalQuantity"]))
        for i, t in enumerate(tiers):
            if amount_of(t["unitPrice"]) > wholesale:
                extra.append({"field": f"priceTiers[{i}].unitPrice", "message": "цена ступени не может быть выше оптовой"})
        if parse_iso(body["recruitmentDeadline"]) <= self.clock.now():
            extra.append({"field": "recruitmentDeadline", "message": "срок набора должен быть в будущем"})
        if extra:
            raise bad_request("Нарушены правила закупки", extra)
        pid, now = str(uuid.uuid4()), iso(self.clock.now())
        with self.db.tx():
            self.db.execute(
                "INSERT INTO purchases(id, organizer_id, title, description, category, unit, quantity_step, min_total, max_total, retail_price,"
                " wholesale_price, price_tiers, deadline, pickup_location, status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (pid, principal.user_id, body["title"], body.get("description"), body["category"], body["unit"], str(step), str(mn),
                 str(mx) if mx is not None else None, dumps(body["retailUnitPrice"]), dumps(body["wholesaleUnitPrice"]), dumps(tiers),
                 body["recruitmentDeadline"], body["pickupLocation"], "OPEN", now, now))
            r = self.db.one("SELECT * FROM purchases WHERE id=?", (pid,))
            self.msg.emit("purchases", pid, "purchase.published", self.snapshot(r))
        self.log.info("Создана закупка %s организатором %s: «%s»", pid, principal.user_id, body["title"])
        return self.api(r)

    def update(self, principal, pid, body):
        errors = Contract("purchase-service").validate("UpdatePurchaseRequest", body)
        if errors:
            raise bad_request("Запрос не соответствует контракту", errors)
        with self.db.tx():
            r = self.row(pid)
            self.owned(r, principal)
            if r["status"] != "OPEN":
                raise conflict("INVALID_STATE", "Изменять закупку можно только в статусе OPEN")
            if "recruitmentDeadline" in body and parse_iso(body["recruitmentDeadline"]) <= parse_iso(r["deadline"]):
                raise bad_request("Срок набора можно только продлевать", [{"field": "recruitmentDeadline", "message": "должен быть позже текущего"}])
            fields = {}
            if "description" in body:
                fields["description"] = body["description"]
            if "pickupLocation" in body:
                fields["pickup_location"] = body["pickupLocation"]
            if "recruitmentDeadline" in body:
                fields["deadline"] = body["recruitmentDeadline"]
            self.touch(pid, **fields)
            r = self.row(pid)
            self.msg.emit("purchases", pid, "purchase.updated", self.snapshot(r))
        self.log.info("Закупка %s обновлена: %s", pid, ", ".join(fields))
        return self.api(r)

    def list_page(self, where, params, page, size):
        total = self.db.one(f"SELECT COUNT(*) AS c FROM purchases {where}", params)["c"]
        rows = self.db.query(f"SELECT * FROM purchases {where} ORDER BY created_at DESC, id LIMIT ? OFFSET ?", (*params, size, page * size))
        return page_result([self.api(r) for r in rows], page, size, total)

    # ---------- сага закрытия набора ----------
    def close_recruitment(self, principal, pid):
        with self.db.tx():
            r = self.row(pid)
            self.owned(r, principal)
            if r["status"] != "OPEN":
                raise conflict("INVALID_STATE", f"Закрыть набор можно только из статуса OPEN, сейчас {r['status']}")
            saga_id = self._begin_saga(pid, "MANUAL")
        return self._run_freeze(saga_id)

    def _begin_saga(self, pid, trigger):
        saga_id, now = str(uuid.uuid4()), iso(self.clock.now())
        self.touch(pid, status="CLOSING")
        self.db.execute("INSERT INTO sagas(id, purchase_id, trigger_kind, status, started_at, updated_at) VALUES (?,?,?,?,?,?)",
                        (saga_id, pid, trigger, "FREEZING", now, now))
        self.log.info("Сага %s: закупка %s OPEN -> CLOSING (инициатор: %s)", saga_id, pid, trigger)
        return saga_id

    def _run_freeze(self, saga_id):
        """Шаг 1 и 2 саги. Идемпотентен: freeze повторяется с тем же sagaId как Idempotency-Key."""
        saga = self.db.one("SELECT * FROM sagas WHERE id=?", (saga_id,))
        pid = saga["purchase_id"]
        r = self.row(pid)
        self.log.info("Сага %s: шаг 1 - фиксация участников (freeze) в participation-service", saga_id)
        try:
            reply = self.participation.call("POST", f"/internal/v1/purchases/{pid}/freeze",
                                            json={"sagaId": saga_id, "minTotalQuantity": qty_json(D(r["min_total"]))},
                                            headers={"Idempotency-Key": saga_id})
        except DependencyUnavailable as e:
            self._compensate(saga_id, "PARTICIPATION_UNAVAILABLE")
            raise unavailable(str(e))
        if reply.status == 409 and (reply.body or {}).get("code") == "MIN_VOLUME_NOT_REACHED":
            self._min_not_reached(saga_id)
            raise conflict("MIN_VOLUME_NOT_REACHED", "Набранный объём меньше минимального")
        if reply.status != 200:
            self._compensate(saga_id, "PARTICIPATION_UNAVAILABLE")
            raise unavailable(f"participation-service вернул неожиданный ответ {reply.status}")
        data = reply.body
        total = D(data["totalQuantity"])
        price = tier_price(total, loads(r["wholesale_price"]), loads(r["price_tiers"]))
        with self.db.tx():
            self.db.execute("UPDATE sagas SET status='AWAITING_SETTLEMENT', total_quantity=?, participants_count=?, unit_price=?, updated_at=? WHERE id=?",
                            (str(total), data["participantsCount"], dumps(price), iso(self.clock.now()), saga_id))
            self.touch(pid, final_unit_price=dumps(price), collected_quantity=str(total), participants_count=data["participantsCount"])
            self.msg.emit("purchases", pid, "purchase.closing-started",
                          {"purchaseId": pid, "sagaId": saga_id, "totalQuantity": qty_json(total),
                           "participantsCount": data["participantsCount"], "unitPrice": price}, correlation_id=saga_id)
        self.log.info("Сага %s: участники зафиксированы (%s шт., %s чел.), цена за единицу %s; шаг 2 - расчёт начислений в settlement-service",
                      saga_id, total, data["participantsCount"], price["amount"])
        return self.api(self.row(pid))

    def _min_not_reached(self, saga_id):
        with self.db.tx():
            saga = self.db.one("SELECT * FROM sagas WHERE id=?", (saga_id,))
            r = self.row(saga["purchase_id"])
            self.db.execute("UPDATE sagas SET status='FAILED', fail_reason='MIN_VOLUME_NOT_REACHED', updated_at=? WHERE id=?",
                            (iso(self.clock.now()), saga_id))
            if saga["trigger_kind"] == "DEADLINE":
                self._cancel_tx(r, "MIN_VOLUME_NOT_REACHED", "Срок набора истёк, минимальный объём не набран")
                self.log.warning("Сага %s: срок вышел, минимум не набран - закупка %s отменена", saga_id, r["id"])
            else:
                self.touch(r["id"], status="OPEN")
                self.log.warning("Сага %s: минимум не набран, закупка %s возвращена в OPEN", saga_id, r["id"])

    def _compensate(self, saga_id, reason):
        """Компенсация саги: OPEN, команда на разморозку участников, событие purchase.closing-failed."""
        with self.db.tx():
            saga = self.db.one("SELECT * FROM sagas WHERE id=?", (saga_id,))
            if not saga or saga["status"] not in ("FREEZING", "AWAITING_SETTLEMENT"):
                return
            r = self.row(saga["purchase_id"])
            self.db.execute("UPDATE sagas SET status='FAILED', fail_reason=?, updated_at=? WHERE id=?", (reason, iso(self.clock.now()), saga_id))
            self.touch(r["id"], status="OPEN", final_unit_price=None)
            self.msg.emit("participation-commands", r["id"], "participation.unfreeze", {"purchaseId": r["id"], "sagaId": saga_id}, correlation_id=saga_id)
            self.msg.emit("purchases", r["id"], "purchase.closing-failed",
                          {"purchaseId": r["id"], "organizerId": r["organizer_id"], "sagaId": saga_id, "reason": reason}, correlation_id=saga_id)
        self.log.error("Сага %s: КОМПЕНСАЦИЯ (%s): закупка %s возвращена в OPEN, отправлена команда participation.unfreeze", saga_id, reason, r["id"])

    # ---------- обработчики событий ----------
    def on_charges_created(self, msg):
        saga_id = msg["payload"]["sagaId"]
        with self.db.tx():
            saga = self.db.one("SELECT * FROM sagas WHERE id=?", (saga_id,))
            if not saga:
                self.log.warning("Получено charges-created для неизвестной саги %s", saga_id)
                return
            if saga["status"] != "AWAITING_SETTLEMENT":
                self.log.warning("Сага %s в статусе %s: charges-created проигнорировано (запоздавшее или повторное)", saga_id, saga["status"])
                return
            r = self.row(saga["purchase_id"])
            self.db.execute("UPDATE sagas SET status='COMPLETED', updated_at=? WHERE id=?", (iso(self.clock.now()), saga_id))
            self.touch(r["id"], status="RECRUITMENT_CLOSED")
            self.msg.emit("purchases", r["id"], "purchase.recruitment-closed",
                          {"purchaseId": r["id"], "organizerId": r["organizer_id"], "title": r["title"],
                           "totalQuantity": qty_json(D(saga["total_quantity"])), "participantsCount": saga["participants_count"],
                           "unitPrice": loads(saga["unit_price"])}, correlation_id=saga_id)
        self.log.info("Сага %s: ЗАВЕРШЕНА, закупка %s -> RECRUITMENT_CLOSED", saga_id, r["id"])

    def on_charges_failed(self, msg):
        p = msg["payload"]
        self.log.error("settlement-service сообщил об ошибке расчёта по саге %s: %s", p["sagaId"], p.get("reason"))
        self._compensate(p["sagaId"], "SETTLEMENT_FAILED")

    def on_participation_changed(self, msg):
        p = msg["payload"]
        with self.db.tx():
            r = self.db.one("SELECT * FROM purchases WHERE id=?", (p["purchaseId"],))
            if not r or p.get("version", 0) <= r["progress_version"]:
                return
            total = D(p["totalQuantity"])
            fields = {"collected_quantity": str(total), "participants_count": p["participantsCount"], "progress_version": p.get("version", 0)}
            if r["status"] == "OPEN" and not r["min_notified"] and total >= D(r["min_total"]):
                fields["min_notified"] = 1
                self.msg.emit("purchases", r["id"], "purchase.min-volume-reached",
                              {"purchaseId": r["id"], "organizerId": r["organizer_id"], "title": r["title"],
                               "collectedQuantity": qty_json(total), "minTotalQuantity": qty_json(D(r["min_total"]))})
            self.touch(r["id"], **fields)
        self.log.info("Счётчики закупки %s обновлены: %s, участников %s", p["purchaseId"], total, p["participantsCount"])

    def on_all_handed_over(self, msg):
        self._flag(msg["payload"]["purchaseId"], "all_handed_over")

    def on_all_paid(self, msg):
        self._flag(msg["payload"]["purchaseId"], "all_paid")

    def _flag(self, pid, flag):
        with self.db.tx():
            r = self.db.one("SELECT * FROM purchases WHERE id=?", (pid,))
            if not r:
                return
            if not r[flag]:
                self.touch(pid, **{flag: 1})
            self._try_complete(pid)

    def _try_complete(self, pid):
        r = self.db.one("SELECT * FROM purchases WHERE id=?", (pid,))
        if r["status"] == "DELIVERED" and r["all_handed_over"] and r["all_paid"]:
            self.touch(pid, status="COMPLETED")
            self.msg.emit("purchases", pid, "purchase.completed", {"purchaseId": pid, "organizerId": r["organizer_id"], "title": r["title"]})
            self.log.info("Закупка %s ЗАВЕРШЕНА: товар выдан всем и все оплаты учтены", pid)

    # ---------- заказ, доставка, отмена ----------
    def place_order(self, principal, pid, body):
        errors = Contract("purchase-service").validate("PlaceOrderRequest", body)
        if errors:
            raise bad_request("Запрос не соответствует контракту", errors)
        with self.db.tx():
            r = self.row(pid)
            self.owned(r, principal)
            if r["status"] != "RECRUITMENT_CLOSED":
                raise conflict("INVALID_STATE", f"Оформить заказ можно из статуса RECRUITMENT_CLOSED, сейчас {r['status']}")
            self.touch(pid, status="ORDERED", supplier_name=body["supplierName"], delivery_cost=dumps(body["deliveryCost"]),
                       expected_delivery_date=body.get("expectedDeliveryDate"))
            self.msg.emit("purchases", pid, "purchase.ordered",
                          drop_none({"purchaseId": pid, "organizerId": r["organizer_id"], "supplierName": body["supplierName"],
                                     "deliveryCost": body["deliveryCost"], "expectedDeliveryDate": body.get("expectedDeliveryDate")}))
        self.log.info("Закупка %s: заказ оформлен у поставщика «%s», доставка %s", pid, body["supplierName"], body["deliveryCost"]["amount"])
        return self.api(self.row(pid))

    def deliver(self, principal, pid):
        with self.db.tx():
            r = self.row(pid)
            self.owned(r, principal)
            if r["status"] == "DELIVERED":
                return self.api(r)
            if r["status"] != "ORDERED":
                raise conflict("INVALID_STATE", f"Отметить доставку можно из статуса ORDERED, сейчас {r['status']}")
            self.touch(pid, status="DELIVERED")
            self.msg.emit("purchases", pid, "purchase.delivered", {"purchaseId": pid, "organizerId": r["organizer_id"], "pickupLocation": r["pickup_location"]})
        self.log.info("Закупка %s: товар доставлен", pid)
        return self.api(self.row(pid))

    def cancel(self, pid, principal, reason, comment, admin=False):
        with self.db.tx():
            r = self.row(pid)
            if not admin:
                self.owned(r, principal)
            if r["status"] not in ("OPEN", "RECRUITMENT_CLOSED"):
                raise conflict("INVALID_STATE", f"Отменить закупку можно из OPEN или RECRUITMENT_CLOSED, сейчас {r['status']}")
            self._cancel_tx(r, reason, comment)
        self.log.warning("Закупка %s отменена (%s): %s", pid, reason, comment)
        return self.api(self.row(pid))

    def _cancel_tx(self, r, reason, comment):
        self.touch(r["id"], status="CANCELLED", cancel_reason=reason, cancel_comment=comment)
        self.msg.emit("purchases", r["id"], "purchase.cancelled",
                      {"purchaseId": r["id"], "organizerId": r["organizer_id"], "title": r["title"], "reason": reason, "comment": comment})

    # ---------- фоновые проверки: срок набора и восстановление саг ----------
    def maintenance(self):
        now = self.clock.now()
        for r in self.db.query("SELECT * FROM purchases WHERE status='OPEN' AND deadline<=?", (iso(now),)):
            recent = self.db.one("SELECT 1 AS x FROM sagas WHERE purchase_id=? AND status='FAILED' AND updated_at>?", (r["id"], iso(now - timedelta(seconds=60))))
            if recent:
                continue
            self.log.info("Срок набора закупки %s истёк, запускаю закрытие набора", r["id"])
            try:
                with self.db.tx():
                    saga_id = self._begin_saga(r["id"], "DEADLINE")
                self._run_freeze(saga_id)
            except ApiError as e:
                self.log.warning("Закрытие по сроку закупки %s: %s", r["id"], e.code)
        stuck = iso(now - timedelta(seconds=self.s.f("SAGA_FREEZE_STUCK_SECONDS")))
        for saga in self.db.query("SELECT * FROM sagas WHERE status='FREEZING' AND updated_at<=?", (stuck,)):
            self.log.warning("Сага %s зависла на шаге freeze, продолжаю", saga["id"])
            try:
                self._run_freeze(saga["id"])
            except ApiError as e:
                self.log.warning("Восстановление саги %s: %s", saga["id"], e.code)
        waiting = iso(now - timedelta(seconds=self.s.f("SAGA_TIMEOUT_SECONDS")))
        for saga in self.db.query("SELECT * FROM sagas WHERE status='AWAITING_SETTLEMENT' AND updated_at<=?", (waiting,)):
            if saga["republished"] < self.s.i("SAGA_MAX_REPUBLISH"):
                with self.db.tx():
                    self.db.execute("UPDATE sagas SET republished=republished+1, updated_at=? WHERE id=?", (iso(now), saga["id"]))
                    self.msg.emit("purchases", saga["purchase_id"], "purchase.closing-started",
                                  {"purchaseId": saga["purchase_id"], "sagaId": saga["id"], "totalQuantity": qty_json(D(saga["total_quantity"])),
                                   "participantsCount": saga["participants_count"], "unitPrice": loads(saga["unit_price"])}, correlation_id=saga["id"])
                self.log.warning("Сага %s: нет ответа settlement-service, closing-started отправлено повторно (%s)", saga["id"], saga["republished"] + 1)
            else:
                self._compensate(saga["id"], "SETTLEMENT_TIMEOUT")


def create_app(overrides=None, broker=None, participation_transport=None):
    settings = Settings(overrides)
    app = make_app(SERVICE, settings)
    db = Database(settings["DB_PATH"])
    db.init(SCHEMA)
    idem = Idempotency(db, SERVICE, app.clock)
    participation = ServiceClient("participation-service", settings["PARTICIPATION_URL"], settings, SERVICE, participation_transport)
    box = {}
    handlers = {
        "settlement.charges-created": lambda m: box["svc"].on_charges_created(m),
        "settlement.charges-failed": lambda m: box["svc"].on_charges_failed(m),
        "settlement.all-paid": lambda m: box["svc"].on_all_paid(m),
        "participation.changed": lambda m: box["svc"].on_participation_changed(m),
        "participation.all-handed-over": lambda m: box["svc"].on_all_handed_over(m),
    }
    msg = Messaging(SERVICE, db, broker or HttpBroker(settings["BROKER_URL"]), ["participations", "settlements"], handlers, retry_backoff=settings.f("RETRY_BACKOFF") / 5)
    svc = PurchaseService(app, settings, db, msg, participation)
    box["svc"] = svc
    app.svc, app.messaging, app.db = svc, msg, db
    secret = settings["JWT_SECRET"]

    @app.post("/api/v1/purchases")
    def create_purchase():
        p = require(secret, "ORGANIZER")
        body = json_body()
        return idem.run(p.user_id, lambda: (201, svc.create(p, body)), body)

    @app.get("/api/v1/purchases")
    def list_purchases():
        require(secret)
        page, size = page_params()
        status = request.args.get("status")
        if status and status not in STATUSES:
            raise bad_request("Неизвестный статус", [{"field": "status", "message": "допустимые значения: " + ", ".join(STATUSES)}])
        where, params = ("WHERE status=?", (status,)) if status else ("", ())
        return jsonify(svc.list_page(where, params, page, size))

    @app.get("/api/v1/purchases/<pid>")
    def get_purchase(pid):
        require(secret)
        return jsonify(svc.api(svc.row(pid)))

    @app.patch("/api/v1/purchases/<pid>")
    def update_purchase(pid):
        p = require(secret, "ORGANIZER")
        return jsonify(svc.update(p, pid, json_body()))

    @app.get("/api/v1/organizers/me/purchases")
    def my_purchases():
        p = require(secret, "ORGANIZER")
        page, size = page_params()
        status = request.args.get("status")
        if status and status not in STATUSES:
            raise bad_request("Неизвестный статус")
        where, params = ("WHERE organizer_id=?" + (" AND status=?" if status else ""), (p.user_id,) + ((status,) if status else ()))
        return jsonify(svc.list_page(where, params, page, size))

    @app.post("/api/v1/purchases/<pid>/close-recruitment")
    def close_recruitment(pid):
        p = require(secret, "ORGANIZER")
        return idem.run(p.user_id, lambda: (202, svc.close_recruitment(p, pid)), {"pid": pid})

    @app.post("/api/v1/purchases/<pid>/order")
    def order(pid):
        p = require(secret, "ORGANIZER")
        body = json_body()
        return idem.run(p.user_id, lambda: (200, svc.place_order(p, pid, body)), body)

    @app.post("/api/v1/purchases/<pid>/deliver")
    def deliver(pid):
        p = require(secret, "ORGANIZER")
        return jsonify(svc.deliver(p, pid))

    def cancel_body():
        body = json_body()
        errors = Contract("purchase-service").validate("CancelPurchaseRequest", body)
        if errors:
            raise bad_request("Запрос не соответствует контракту", errors)
        return body

    @app.post("/api/v1/purchases/<pid>/cancel")
    def cancel(pid):
        p = require(secret, "ORGANIZER")
        return jsonify(svc.cancel(pid, p, "BY_ORGANIZER", cancel_body()["comment"]))

    @app.get("/api/v1/admin/purchases")
    def admin_list():
        require(secret, "ADMIN")
        page, size = page_params()
        status, org = request.args.get("status"), request.args.get("organizerId")
        conds, params = [], []
        if status:
            conds.append("status=?"); params.append(status)
        if org:
            conds.append("organizer_id=?"); params.append(org)
        return jsonify(svc.list_page("WHERE " + " AND ".join(conds) if conds else "", tuple(params), page, size))

    @app.post("/api/v1/admin/purchases/<pid>/cancel")
    def admin_cancel(pid):
        p = require(secret, "ADMIN")
        return jsonify(svc.cancel(pid, p, "MODERATION", cancel_body()["comment"], admin=True))

    @app.get("/internal/v1/purchases/<pid>")
    def internal_get(pid):
        require_service(secret)
        r = svc.row(pid)
        return jsonify({"id": r["id"], "organizerId": r["organizer_id"], "status": r["status"], "title": r["title"]})

    return app
