"""notification-service: email-уведомления по событиям, настройки пользователя, журнал отправок.

Реализует api/notification-service.yaml. Только слушает события и отправляет письма; сбой отправки не влияет на закупку.
Адрес получателя берётся из Keycloak Admin API (здесь - мок-Keycloak) и кэшируется (в проекте Redis, здесь словарь в памяти).
Отправка писем: мок SMTP - письмо пишется в лог и в журнал; режим SMTP_MODE=fail имитирует недоступный SMTP.
"""
import logging
import time
import uuid

from flask import jsonify, request

from ..common.app_factory import make_app, page_params, page_result, json_body
from ..common.auth import require
from ..common.config import Settings, iso
from ..common.contract import Contract
from ..common.db import Database
from ..common.http_client import ServiceClient, DependencyUnavailable
from ..common.messaging import Messaging, HttpBroker
from ..common.problem import bad_request
from .templates import TEMPLATES

SERVICE = "notification-service"
NSTATUSES = ["PENDING", "SENT", "FAILED", "SKIPPED"]
CACHE_TTL = 3600

SCHEMA = """
CREATE TABLE IF NOT EXISTS notifications (
  id TEXT PRIMARY KEY, event_id TEXT NOT NULL, user_id TEXT NOT NULL, type TEXT NOT NULL, purchase_id TEXT, subject TEXT NOT NULL, body TEXT NOT NULL,
  status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, sent_at TEXT, UNIQUE (event_id, user_id)
);
CREATE TABLE IF NOT EXISTS preferences (
  user_id TEXT PRIMARY KEY, email_enabled INTEGER NOT NULL, participant_messages INTEGER NOT NULL, organizer_messages INTEGER NOT NULL
);
"""


class SmtpUnavailable(Exception):
    pass


class MockSmtp:
    def __init__(self, mode):
        self.mode, self.sent = mode, []
        self.log = logging.getLogger(SERVICE + ".smtp")

    def send(self, to, subject, body):
        if self.mode == "fail":
            raise SmtpUnavailable("SMTP-сервер недоступен (имитация)")
        self.sent.append({"to": to, "subject": subject, "body": body})
        self.log.info("ПИСЬМО отправлено: кому=%s тема=«%s»", to, subject)


class NotificationService:
    def __init__(self, app, settings, db, keycloak, smtp):
        self.app, self.db, self.keycloak, self.smtp = app, db, keycloak, smtp
        self.cache = {}
        self.log = logging.getLogger(SERVICE + ".domain")

    def recipient(self, user_id):
        hit = self.cache.get(user_id)
        if hit and time.time() - hit[1] < CACHE_TTL:
            return hit[0]
        try:
            reply = self.keycloak.call("GET", f"/admin/realms/gp/users/{user_id}")
        except DependencyUnavailable as e:
            raise RuntimeError(f"Keycloak недоступен: {e}")
        if reply.status != 200:
            return None
        self.cache[user_id] = (reply.body, time.time())
        return reply.body

    def prefs(self, user_id):
        r = self.db.one("SELECT * FROM preferences WHERE user_id=?", (user_id,))
        if not r:
            return {"emailEnabled": True, "participantMessages": True, "organizerMessages": True}
        return {"emailEnabled": bool(r["email_enabled"]), "participantMessages": bool(r["participant_messages"]), "organizerMessages": bool(r["organizer_messages"])}

    def handle(self, msg):
        etype, payload, event_id = msg["eventType"], msg["payload"], msg["eventId"]
        field, ntype, audience, build = TEMPLATES[etype]
        if etype == "participation.cancelled" and payload.get("reason") != "PURCHASE_CANCELLED":
            return  # при отмене самим пользователем письмо не нужно
        user_id = payload[field]
        if self.db.one("SELECT 1 AS x FROM notifications WHERE event_id=? AND user_id=?", (event_id, user_id)):
            self.log.info("Уведомление по событию %s для %s уже есть, повтор пропущен", event_id, user_id)
            return
        subject, body = build(payload)
        prefs = self.prefs(user_id)
        allowed = prefs["emailEnabled"] and (prefs["participantMessages"] if audience == "participant" else prefs["organizerMessages"])
        nid, now = str(uuid.uuid4()), iso(self.app.clock.now())
        if not allowed:
            self.db.execute("INSERT INTO notifications(id, event_id, user_id, type, purchase_id, subject, body, status, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                            (nid, event_id, user_id, ntype, payload.get("purchaseId"), subject, body, "SKIPPED", now))
            self.log.info("Уведомление %s для %s пропущено настройками пользователя", ntype, user_id)
            return
        who = self.recipient(user_id)  # при недоступности Keycloak - исключение, сообщение будет обработано повторно
        if not who or not who.get("email"):
            self.db.execute("INSERT INTO notifications(id, event_id, user_id, type, purchase_id, subject, body, status, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                            (nid, event_id, user_id, ntype, payload.get("purchaseId"), subject, body, "FAILED", now))
            self.log.error("Для пользователя %s не найден email, уведомление %s не отправлено", user_id, ntype)
            return
        self.db.execute("INSERT INTO notifications(id, event_id, user_id, type, purchase_id, subject, body, status, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                        (nid, event_id, user_id, ntype, payload.get("purchaseId"), subject, body, "PENDING", now))
        for attempt in range(1, 4):
            try:
                self.smtp.send(who["email"], subject, body)
                self.db.execute("UPDATE notifications SET status='SENT', attempts=?, sent_at=? WHERE id=?", (attempt, iso(self.app.clock.now()), nid))
                return
            except SmtpUnavailable as e:
                self.db.execute("UPDATE notifications SET attempts=? WHERE id=?", (attempt, nid))
                self.log.warning("Отправка %s не удалась (попытка %s из 3): %s", ntype, attempt, e)
        self.db.execute("UPDATE notifications SET status='FAILED' WHERE id=?", (nid,))
        self.log.error("Уведомление %s для %s не отправлено: попытки исчерпаны (на основной процесс это не влияет)", ntype, user_id)


def create_app(overrides=None, broker=None, keycloak_transport=None, smtp=None):
    settings = Settings(overrides)
    app = make_app(SERVICE, settings)
    db = Database(settings["DB_PATH"])
    db.init(SCHEMA)
    keycloak = ServiceClient("keycloak", settings["KEYCLOAK_URL"], settings, SERVICE, keycloak_transport)
    smtp = smtp or MockSmtp(settings["SMTP_MODE"])
    svc = NotificationService(app, settings, db, keycloak, smtp)
    handlers = {etype: svc.handle for etype in TEMPLATES}
    msg = Messaging(SERVICE, db, broker or HttpBroker(settings["BROKER_URL"]), ["purchases", "participations", "settlements"], handlers,
                    retry_backoff=settings.f("RETRY_BACKOFF") / 5)
    app.svc, app.messaging, app.db, app.smtp = svc, msg, db, smtp
    secret = settings["JWT_SECRET"]

    @app.get("/api/v1/notification-preferences")
    def get_prefs():
        p = require(secret)
        return jsonify(svc.prefs(p.user_id))

    @app.put("/api/v1/notification-preferences")
    def put_prefs():
        p = require(secret)
        body = json_body()
        errors = Contract("notification-service").validate("NotificationPreferences", body)
        if errors:
            raise bad_request("Запрос не соответствует контракту", errors)
        db.execute("INSERT INTO preferences(user_id, email_enabled, participant_messages, organizer_messages) VALUES (?,?,?,?) "
                   "ON CONFLICT(user_id) DO UPDATE SET email_enabled=excluded.email_enabled, participant_messages=excluded.participant_messages, organizer_messages=excluded.organizer_messages",
                   (p.user_id, int(body["emailEnabled"]), int(body["participantMessages"]), int(body["organizerMessages"])))
        logging.getLogger(SERVICE + ".domain").info("Пользователь %s изменил настройки уведомлений: %s", p.user_id, svc.prefs(p.user_id))
        return jsonify(svc.prefs(p.user_id))

    @app.get("/api/v1/users/me/notifications")
    def my_notifications():
        p = require(secret)
        page, size = page_params()
        conds, params = ["user_id=?"], [p.user_id]
        status = request.args.get("status")
        if status:
            if status not in NSTATUSES:
                raise bad_request("Неизвестный статус")
            conds.append("status=?"); params.append(status)
        where = "WHERE " + " AND ".join(conds)
        total = db.one(f"SELECT COUNT(*) AS c FROM notifications {where}", params)["c"]
        rows = db.query(f"SELECT * FROM notifications {where} ORDER BY created_at DESC, id LIMIT ? OFFSET ?", (*params, size, page * size))
        items = []
        for r in rows:
            it = {"id": r["id"], "type": r["type"], "purchaseId": r["purchase_id"], "subject": r["subject"], "status": r["status"],
                  "attempts": r["attempts"], "createdAt": r["created_at"], "sentAt": r["sent_at"]}
            items.append({k: v for k, v in it.items() if v is not None})
        return jsonify(page_result(items, page, size, total))

    return app
