"""settlement-service: начисления участникам, распределение доставки, ручной учёт оплат.

Реализует api/settlement-service.yaml. Участвует в саге «закрытие набора»: получает purchase.closing-started,
синхронно запрашивает зафиксированных участников у participation-service и в одной транзакции создаёт начисления
вместе с исходящими событиями (outbox). При невозможности расчёта публикует settlement.charges-failed.
"""
import logging
import uuid
from decimal import Decimal

from flask import jsonify, request

from ..common.app_factory import make_app, page_params, page_result, json_body
from ..common.auth import require
from ..common.config import Settings, iso
from ..common.db import Database, dumps, loads
from ..common.http_client import ServiceClient, DependencyUnavailable
from ..common.messaging import Messaging, HttpBroker
from ..common.money import D, qty_json, amount_of, money, round_money, distribute_delivery
from ..common.problem import bad_request, conflict, forbidden, not_found
from ..common.contract import Contract

SERVICE = "settlement-service"
CSTATUSES = ["PRELIMINARY", "UNPAID", "PAID", "VOIDED"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS purchase_snapshots (
  purchase_id TEXT PRIMARY KEY, organizer_id TEXT NOT NULL, title TEXT NOT NULL, unit TEXT NOT NULL, status TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sagas (
  saga_id TEXT PRIMARY KEY, purchase_id TEXT NOT NULL, status TEXT NOT NULL, summary TEXT, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settlements (
  purchase_id TEXT PRIMARY KEY, saga_id TEXT NOT NULL, stage TEXT NOT NULL, unit_price TEXT NOT NULL, delivery_cost TEXT
);
CREATE TABLE IF NOT EXISTS charges (
  id TEXT PRIMARY KEY, purchase_id TEXT NOT NULL, saga_id TEXT NOT NULL, participation_id TEXT NOT NULL, user_id TEXT NOT NULL,
  quantity TEXT NOT NULL, unit_price TEXT NOT NULL, items_amount TEXT NOT NULL, delivery_share TEXT NOT NULL, total_amount TEXT NOT NULL,
  status TEXT NOT NULL, paid_at TEXT, note TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  UNIQUE (purchase_id, participation_id)
);
"""


class SettlementService:
    def __init__(self, app, settings, db, messaging, participation):
        self.app, self.s, self.db, self.msg, self.participation = app, settings, db, messaging, participation
        self.clock = app.clock
        self.log = logging.getLogger(SERVICE + ".domain")

    def snapshot(self, pid, required=True):
        s = self.db.one("SELECT * FROM purchase_snapshots WHERE purchase_id=?", (pid,))
        if not s and required:
            raise not_found("Закупка не найдена")
        return s

    def api(self, c):
        s = self.snapshot(c["purchase_id"], required=False)
        cur = loads(c["unit_price"])["currency"]
        out = {"id": c["id"], "purchaseId": c["purchase_id"], "purchaseTitle": s["title"] if s else None, "participationId": c["participation_id"],
               "userId": c["user_id"], "quantity": qty_json(D(c["quantity"])), "unit": s["unit"] if s else "PCS", "unitPrice": loads(c["unit_price"]),
               "itemsAmount": money(c["items_amount"], cur), "deliveryShare": money(c["delivery_share"], cur), "totalAmount": money(c["total_amount"], cur),
               "status": c["status"], "paidAt": c["paid_at"], "note": c["note"], "createdAt": c["created_at"], "updatedAt": c["updated_at"]}
        return {k: v for k, v in out.items() if v is not None}

    def charge(self, charge_id):
        try:
            uuid.UUID(charge_id)
        except ValueError:
            raise not_found("Начисление не найдено")
        c = self.db.one("SELECT * FROM charges WHERE id=?", (charge_id,))
        if not c:
            raise not_found("Начисление не найдено")
        return c

    def organizer_of(self, pid, principal):
        s = self.snapshot(pid)
        if not principal.has("ADMIN") and s["organizer_id"] != principal.user_id:
            raise forbidden("Доступно организатору закупки")
        return s

    # ---------- события ----------
    def on_snapshot(self, msg):
        p = msg["payload"]
        self.db.execute("INSERT INTO purchase_snapshots(purchase_id, organizer_id, title, unit, status) VALUES (?,?,?,?,?) "
                        "ON CONFLICT(purchase_id) DO UPDATE SET organizer_id=excluded.organizer_id, title=excluded.title, unit=excluded.unit, status=excluded.status",
                        (p["purchaseId"], p["organizerId"], p["title"], p["unit"], p["status"]))

    def _fetch_participations(self, pid):
        items, page = [], 0
        while True:
            reply = self.participation.call("GET", f"/internal/v1/purchases/{pid}/participations", params={"page": page, "size": 200}, retries=3)
            if reply.status != 200:
                raise DependencyUnavailable(f"participation-service вернул {reply.status}")
            items += reply.body["items"]
            page += 1
            if page >= reply.body["totalPages"]:
                return items

    def on_closing_started(self, msg):
        p = msg["payload"]
        pid, saga_id = p["purchaseId"], p["sagaId"]
        saga = self.db.one("SELECT * FROM sagas WHERE saga_id=?", (saga_id,))
        if saga:
            if saga["status"] == "CREATED":
                self.log.info("Сага %s: начисления уже созданы, повторно отправляю charges-created", saga_id)
                with self.db.tx():
                    self.msg.emit("settlements", pid, "settlement.charges-created", loads(saga["summary"]), correlation_id=saga_id)
            else:
                self.log.warning("Сага %s в статусе %s: closing-started проигнорировано", saga_id, saga["status"])
            return
        self.log.info("Сага %s: шаг 2 - расчёт начислений, запрашиваю участников у participation-service", saga_id)
        try:
            items = self._fetch_participations(pid)
        except DependencyUnavailable as e:
            self._fail(saga_id, pid, "PARTICIPATION_UNAVAILABLE", str(e))
            return
        if sum((D(i["quantity"]) for i in items), Decimal(0)) != D(p["totalQuantity"]) or len(items) != p["participantsCount"]:
            self._fail(saga_id, pid, "PARTICIPANTS_MISMATCH", "Состав участников не совпал с зафиксированным при закрытии набора")
            return
        price, now = p["unitPrice"], iso(self.clock.now())
        s = self.snapshot(pid, required=False)
        with self.db.tx():
            charges = []
            for it in items:
                cid = str(uuid.uuid4())
                items_amount = round_money(D(it["quantity"]) * amount_of(price))
                self.db.execute("INSERT INTO charges(id, purchase_id, saga_id, participation_id, user_id, quantity, unit_price, items_amount, delivery_share, total_amount,"
                                " status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                (cid, pid, saga_id, it["participationId"], it["userId"], str(D(it["quantity"])), dumps(price), str(items_amount), "0.00",
                                 str(items_amount), "PRELIMINARY", now, now))
                charges.append((cid, it, items_amount))
            total = sum((c[2] for c in charges), Decimal(0))
            summary = {"purchaseId": pid, "sagaId": saga_id, "chargesCount": len(charges), "totalAmount": money(total, price["currency"])}
            self.db.execute("INSERT INTO sagas(saga_id, purchase_id, status, summary, created_at) VALUES (?,?,?,?,?)", (saga_id, pid, "CREATED", dumps(summary), now))
            self.db.execute("INSERT INTO settlements(purchase_id, saga_id, stage, unit_price) VALUES (?,?,?,?)", (pid, saga_id, "PRELIMINARY", dumps(price)))
            self.msg.emit("settlements", pid, "settlement.charges-created", summary, correlation_id=saga_id)
            for cid, it, amount in charges:
                self.msg.emit("settlements", pid, "settlement.charge-issued",
                              {"chargeId": cid, "purchaseId": pid, "userId": it["userId"], "purchaseTitle": s["title"] if s else "",
                               "quantity": qty_json(D(it["quantity"])), "totalAmount": money(amount, price["currency"])}, correlation_id=saga_id)
        self.log.info("Сага %s: создано начислений: %s (предварительные), общая сумма %s", saga_id, len(charges), money(total)["amount"])

    def _fail(self, saga_id, pid, reason, detail):
        self.log.error("Сага %s: расчёт невозможен (%s): %s. Начисления не создаются, публикую charges-failed", saga_id, reason, detail)
        with self.db.tx():
            self.db.execute("INSERT OR IGNORE INTO sagas(saga_id, purchase_id, status, created_at) VALUES (?,?,?,?)", (saga_id, pid, "FAILED", iso(self.clock.now())))
            self.msg.emit("settlements", pid, "settlement.charges-failed", {"purchaseId": pid, "sagaId": saga_id, "reason": reason, "detail": detail}, correlation_id=saga_id)

    def on_closing_failed(self, msg):
        p = msg["payload"]
        with self.db.tx():
            self.db.execute("INSERT INTO sagas(saga_id, purchase_id, status, created_at) VALUES (?,?,?,?) ON CONFLICT(saga_id) DO UPDATE SET status='CANCELLED'",
                            (p["sagaId"], p["purchaseId"], "CANCELLED", iso(self.clock.now())))
            n = self.db.execute("UPDATE charges SET status='VOIDED', updated_at=? WHERE saga_id=? AND status IN ('PRELIMINARY','UNPAID')",
                                (iso(self.clock.now()), p["sagaId"])).rowcount
            if n:
                self.db.execute("UPDATE settlements SET stage='VOIDED' WHERE saga_id=?", (p["sagaId"],))
        self.log.warning("КОМПЕНСАЦИЯ: сага %s отменена, аннулировано начислений: %s", p["sagaId"], n)

    def on_ordered(self, msg):
        p = msg["payload"]
        pid = p["purchaseId"]
        with self.db.tx():
            st = self.db.one("SELECT * FROM settlements WHERE purchase_id=?", (pid,))
            if not st or st["stage"] != "PRELIMINARY":
                self.log.warning("purchase.ordered по закупке %s: расчёт уже окончательный или начислений нет, пропуск", pid)
                return
            rows = self.db.query("SELECT * FROM charges WHERE purchase_id=? AND status='PRELIMINARY' ORDER BY created_at, id", (pid,))
            shares = distribute_delivery(amount_of(p["deliveryCost"]), [r["quantity"] for r in rows])
            now = iso(self.clock.now())
            s = self.snapshot(pid, required=False)
            for r, share in zip(rows, shares):
                total = D(r["items_amount"]) + share
                self.db.execute("UPDATE charges SET delivery_share=?, total_amount=?, status='UNPAID', updated_at=? WHERE id=?", (str(share), str(total), now, r["id"]))
                cur = loads(r["unit_price"])["currency"]
                self.msg.emit("settlements", pid, "settlement.charge-finalized",
                              {"chargeId": r["id"], "purchaseId": pid, "userId": r["user_id"], "purchaseTitle": s["title"] if s else "",
                               "deliveryShare": money(share, cur), "totalAmount": money(total, cur)})
            self.db.execute("UPDATE settlements SET stage='FINAL', delivery_cost=? WHERE purchase_id=?", (dumps(p["deliveryCost"]), pid))
        self.log.info("Закупка %s: доставка %s распределена между %s участниками, начисления окончательные", pid, p["deliveryCost"]["amount"], len(rows))

    def on_delivered(self, msg):
        self.db.execute("UPDATE purchase_snapshots SET status='DELIVERED' WHERE purchase_id=?", (msg["payload"]["purchaseId"],))

    def on_cancelled(self, msg):
        pid = msg["payload"]["purchaseId"]
        with self.db.tx():
            self.db.execute("UPDATE purchase_snapshots SET status='CANCELLED' WHERE purchase_id=?", (pid,))
            n = self.db.execute("UPDATE charges SET status='VOIDED', updated_at=? WHERE purchase_id=? AND status IN ('PRELIMINARY','UNPAID')",
                                (iso(self.clock.now()), pid)).rowcount
            self.db.execute("UPDATE settlements SET stage='VOIDED' WHERE purchase_id=?", (pid,))
        self.log.warning("Закупка %s отменена: аннулировано начислений %s", pid, n)

    # ---------- оплаты ----------
    def mark_paid(self, principal, charge_id, body):
        errors = Contract("settlement-service").validate("MarkPaidRequest", body)
        if errors:
            raise bad_request("Запрос не соответствует контракту", errors)
        with self.db.tx():
            c = self.charge(charge_id)
            self.organizer_of(c["purchase_id"], principal)
            if c["status"] == "PAID":
                return self.api(c)
            if c["status"] == "PRELIMINARY":
                raise conflict("CHARGE_NOT_FINAL", "Сумма предварительная: отметить оплату можно после оформления заказа (доставка ещё не учтена)")
            if c["status"] != "UNPAID":
                raise conflict("INVALID_STATE", f"Начисление в статусе {c['status']}")
            now = iso(self.clock.now())
            self.db.execute("UPDATE charges SET status='PAID', paid_at=?, note=?, updated_at=? WHERE id=?", (now, body.get("note"), now, charge_id))
            left = self.db.one("SELECT COUNT(*) AS n FROM charges WHERE purchase_id=? AND status IN ('PRELIMINARY','UNPAID')", (c["purchase_id"],))["n"]
            if left == 0:
                rows = self.db.query("SELECT * FROM charges WHERE purchase_id=? AND status='PAID'", (c["purchase_id"],))
                total = sum((D(r["total_amount"]) for r in rows), Decimal(0))
                self.msg.emit("settlements", c["purchase_id"], "settlement.all-paid", {"purchaseId": c["purchase_id"], "totalAmount": money(total)})
                self.log.info("Закупка %s: все начисления оплачены на сумму %s", c["purchase_id"], money(total)["amount"])
            c = self.charge(charge_id)
        self.log.info("Начисление %s отмечено оплаченным", charge_id)
        return self.api(c)

    def mark_unpaid(self, principal, charge_id):
        with self.db.tx():
            c = self.charge(charge_id)
            self.organizer_of(c["purchase_id"], principal)
            if c["status"] == "UNPAID":
                return self.api(c)
            if c["status"] != "PAID":
                raise conflict("INVALID_STATE", f"Снять отметку можно только у оплаченного начисления, сейчас {c['status']}")
            self.db.execute("UPDATE charges SET status='UNPAID', paid_at=NULL, updated_at=? WHERE id=?", (iso(self.clock.now()), charge_id))
            c = self.charge(charge_id)
        self.log.info("С начисления %s снята отметка об оплате", charge_id)
        return self.api(c)


def create_app(overrides=None, broker=None, participation_transport=None):
    settings = Settings(overrides)
    app = make_app(SERVICE, settings)
    db = Database(settings["DB_PATH"])
    db.init(SCHEMA)
    participation = ServiceClient("participation-service", settings["PARTICIPATION_URL"], settings, SERVICE, participation_transport)
    box = {}
    handlers = {
        "purchase.published": lambda m: box["svc"].on_snapshot(m),
        "purchase.updated": lambda m: box["svc"].on_snapshot(m),
        "purchase.closing-started": lambda m: box["svc"].on_closing_started(m),
        "purchase.closing-failed": lambda m: box["svc"].on_closing_failed(m),
        "purchase.ordered": lambda m: box["svc"].on_ordered(m),
        "purchase.delivered": lambda m: box["svc"].on_delivered(m),
        "purchase.cancelled": lambda m: box["svc"].on_cancelled(m),
    }
    msg = Messaging(SERVICE, db, broker or HttpBroker(settings["BROKER_URL"]), ["purchases"], handlers, retry_backoff=settings.f("RETRY_BACKOFF") / 5)
    svc = SettlementService(app, settings, db, msg, participation)
    box["svc"] = svc
    app.svc, app.messaging, app.db = svc, msg, db
    secret = settings["JWT_SECRET"]

    def listing(where, params, page, size, newest_first=False):
        total = db.one(f"SELECT COUNT(*) AS c FROM charges {where}", params)["c"]
        order = "created_at DESC, id" if newest_first else "created_at, id"
        rows = db.query(f"SELECT * FROM charges {where} ORDER BY {order} LIMIT ? OFFSET ?", (*params, size, page * size))
        return jsonify(page_result([svc.api(r) for r in rows], page, size, total))

    def status_filter(conds, params):
        status = request.args.get("status")
        if status:
            if status not in CSTATUSES:
                raise bad_request("Неизвестный статус", [{"field": "status", "message": "допустимые значения: " + ", ".join(CSTATUSES)}])
            conds.append("status=?"); params.append(status)

    @app.get("/api/v1/users/me/charges")
    def my_charges():
        p = require(secret)
        page, size = page_params()
        conds, params = ["user_id=?"], [p.user_id]
        status_filter(conds, params)
        return listing("WHERE " + " AND ".join(conds), params, page, size, newest_first=True)

    @app.get("/api/v1/charges/<charge_id>")
    def get_charge(charge_id):
        p = require(secret)
        c = svc.charge(charge_id)
        s = svc.snapshot(c["purchase_id"], required=False)
        if c["user_id"] != p.user_id and not p.has("ADMIN") and not (s and s["organizer_id"] == p.user_id):
            raise forbidden("Начисление доступно владельцу, организатору закупки и администратору")
        return jsonify(svc.api(c))

    @app.get("/api/v1/purchases/<pid>/charges")
    def purchase_charges(pid):
        p = require(secret, "ORGANIZER", "ADMIN")
        svc.organizer_of(pid, p)
        page, size = page_params()
        conds, params = ["purchase_id=?"], [pid]
        status_filter(conds, params)
        return listing("WHERE " + " AND ".join(conds), params, page, size)

    @app.get("/api/v1/purchases/<pid>/settlement")
    def summary(pid):
        p = require(secret, "ORGANIZER", "ADMIN")
        svc.organizer_of(pid, p)
        st = db.one("SELECT * FROM settlements WHERE purchase_id=?", (pid,))
        if not st:
            raise not_found("Расчёт по закупке ещё не сформирован (набор не закрыт)")
        rows = db.query("SELECT * FROM charges WHERE purchase_id=? AND status<>'VOIDED'", (pid,))
        cur = loads(st["unit_price"])["currency"]
        s = lambda key, only=None: sum((D(r[key]) for r in rows if only is None or r["status"] == only), Decimal(0))
        return jsonify({"purchaseId": pid, "stage": st["stage"], "chargesCount": len(rows),
                        "paidCount": sum(1 for r in rows if r["status"] == "PAID"), "unpaidCount": sum(1 for r in rows if r["status"] != "PAID"),
                        "itemsAmount": money(s("items_amount"), cur),
                        "deliveryCost": loads(st["delivery_cost"]) or money(0, cur), "totalAmount": money(s("total_amount"), cur),
                        "paidAmount": money(s("total_amount", "PAID"), cur)})

    @app.post("/api/v1/charges/<charge_id>/mark-paid")
    def mark_paid(charge_id):
        p = require(secret, "ORGANIZER")
        return jsonify(svc.mark_paid(p, charge_id, json_body(required=False)))

    @app.post("/api/v1/charges/<charge_id>/mark-unpaid")
    def mark_unpaid(charge_id):
        p = require(secret, "ORGANIZER")
        return jsonify(svc.mark_unpaid(p, charge_id))

    return app
