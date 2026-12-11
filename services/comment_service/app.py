"""comment-service: комментарии к закупкам.

Реализует api/comment-service.yaml. Хранилище - SQLite (в проекте предполагалась MongoDB; для лабораторной допустима SQLite,
документная структура комментария сохранена). Синхронно обращается к purchase-service (GET /internal/v1/purchases/{id}),
чтобы убедиться, что закупка существует и принимает комментарии.
"""
import base64
import logging
import uuid
from datetime import timedelta

from flask import jsonify, request

from ..common.app_factory import make_app, json_body
from ..common.auth import require
from ..common.config import Settings, iso, parse_iso
from ..common.contract import Contract
from ..common.db import Database
from ..common.http_client import ServiceClient, DependencyUnavailable
from ..common.idempotency import Idempotency
from ..common.problem import bad_request, conflict, forbidden, not_found, unavailable

SERVICE = "comment-service"
EDIT_WINDOW = timedelta(minutes=15)

SCHEMA = """
CREATE TABLE IF NOT EXISTS comments (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL, purchase_id TEXT NOT NULL, author_id TEXT NOT NULL, author_name TEXT NOT NULL,
  parent_id TEXT, text TEXT NOT NULL, created_at TEXT NOT NULL, edited_at TEXT, deleted INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_comments_purchase ON comments(purchase_id, seq);
"""


def create_app(overrides=None, purchase_transport=None):
    settings = Settings(overrides)
    app = make_app(SERVICE, settings)
    log = logging.getLogger(SERVICE + ".domain")
    db = Database(settings["DB_PATH"])
    db.init(SCHEMA)
    idem = Idempotency(db, SERVICE, app.clock)
    purchases = ServiceClient("purchase-service", settings["PURCHASE_URL"], settings, SERVICE, purchase_transport)
    app.db = db
    secret = settings["JWT_SECRET"]

    def api(r):
        out = {"id": r["id"], "purchaseId": r["purchase_id"], "authorId": r["author_id"], "authorName": r["author_name"],
               "text": r["text"], "createdAt": r["created_at"], "deleted": bool(r["deleted"])}
        if r["parent_id"]:
            out["parentId"] = r["parent_id"]
        if r["edited_at"]:
            out["editedAt"] = r["edited_at"]
        return out

    def get_purchase(pid):
        """Синхронный вызов purchase-service. 404 - закупки нет, недоступность - 503."""
        try:
            reply = purchases.call("GET", f"/internal/v1/purchases/{pid}")
        except DependencyUnavailable as e:
            raise unavailable(str(e))
        if reply.status == 404:
            raise not_found("Закупка не найдена")
        if reply.status != 200:
            raise unavailable(f"purchase-service вернул {reply.status}")
        return reply.body

    def comment(cid):
        r = db.one("SELECT * FROM comments WHERE id=?", (cid,))
        if not r:
            raise not_found("Комментарий не найден")
        return r

    @app.get("/api/v1/purchases/<pid>/comments")
    def list_comments(pid):
        require(secret)
        try:
            limit = int(request.args.get("limit", 30))
        except ValueError:
            raise bad_request("limit должен быть числом")
        if not 1 <= limit <= 100:
            raise bad_request("limit от 1 до 100")
        after = 0
        cursor = request.args.get("cursor")
        if cursor:
            try:
                after = int(base64.urlsafe_b64decode(cursor.encode()).decode())
            except Exception:
                raise bad_request("Некорректный cursor")
        rows = db.query("SELECT * FROM comments WHERE purchase_id=? AND seq>? ORDER BY seq LIMIT ?", (pid, after, limit + 1))
        more = len(rows) > limit
        rows = rows[:limit]
        nxt = base64.urlsafe_b64encode(str(rows[-1]["seq"]).encode()).decode() if more else None
        return jsonify({"items": [api(r) for r in rows], "nextCursor": nxt})

    @app.post("/api/v1/purchases/<pid>/comments")
    def add_comment(pid):
        p = require(secret)
        body = json_body()

        def run():
            errors = Contract("comment-service").validate("CreateCommentRequest", body)
            if errors:
                raise bad_request("Запрос не соответствует контракту", errors)
            purchase = get_purchase(pid)
            if purchase["status"] in ("CANCELLED", "COMPLETED"):
                raise conflict("COMMENTS_CLOSED", "Комментировать закупки в статусах CANCELLED и COMPLETED нельзя")
            parent = body.get("parentId")
            if parent:
                pr = db.one("SELECT * FROM comments WHERE id=? AND purchase_id=?", (parent, pid))
                if not pr or pr["parent_id"]:
                    raise bad_request("Ответить можно только на комментарий верхнего уровня этой закупки", [{"field": "parentId", "message": "неверный комментарий"}])
            cid = str(uuid.uuid4())
            db.execute("INSERT INTO comments(id, purchase_id, author_id, author_name, parent_id, text, created_at) VALUES (?,?,?,?,?,?,?)",
                       (cid, pid, p.user_id, p.name, parent, body["text"], iso(app.clock.now())))
            log.info("Добавлен комментарий %s к закупке %s пользователем %s", cid, pid, p.user_id)
            return 201, api(comment(cid))

        return idem.run(p.user_id, run, {"pid": pid, **body})

    @app.patch("/api/v1/comments/<cid>")
    def edit_comment(cid):
        p = require(secret)
        body = json_body()
        errors = Contract("comment-service").validate("EditCommentRequest", body)
        if errors:
            raise bad_request("Запрос не соответствует контракту", errors)
        c = comment(cid)
        if c["author_id"] != p.user_id:
            raise forbidden("Редактировать можно только свой комментарий")
        if c["deleted"]:
            raise conflict("INVALID_STATE", "Комментарий удалён")
        if app.clock.now() - parse_iso(c["created_at"]) > EDIT_WINDOW:
            raise conflict("EDIT_WINDOW_EXPIRED", "Редактировать можно в течение 15 минут после создания")
        db.execute("UPDATE comments SET text=?, edited_at=? WHERE id=?", (body["text"], iso(app.clock.now()), cid))
        log.info("Комментарий %s изменён автором", cid)
        return jsonify(api(comment(cid)))

    @app.delete("/api/v1/comments/<cid>")
    def delete_comment(cid):
        p = require(secret)
        c = comment(cid)
        if c["author_id"] != p.user_id and not p.has("ADMIN"):
            # организатор закупки: узнаём владельца у purchase-service
            if get_purchase(c["purchase_id"])["organizerId"] != p.user_id:
                raise forbidden("Удалять может автор, организатор закупки или администратор")
        if not c["deleted"]:
            db.execute("UPDATE comments SET deleted=1, text='[комментарий удалён]' WHERE id=?", (cid,))
            log.warning("Комментарий %s удалён пользователем %s", cid, p.user_id)
        return "", 204

    return app
