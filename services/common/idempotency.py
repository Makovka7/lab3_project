"""Идемпотентность по заголовку Idempotency-Key.

Один и тот же ключ с тем же телом возвращает сохранённый ответ первого вызова, а не выполняет операцию повторно.
Тот же ключ с другим телом - 409 IDEMPOTENCY_KEY_REUSED. Сохраняются только успешные (2xx) результаты.
"""
import hashlib
import json
import logging
import re
import threading

from flask import request, jsonify

from .problem import bad_request, conflict

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

SCHEMA = """
CREATE TABLE IF NOT EXISTS idempotency (
  scope TEXT PRIMARY KEY, request_hash TEXT NOT NULL, status INTEGER NOT NULL, response TEXT NOT NULL, created_at TEXT NOT NULL
);
"""


class Idempotency:
    def __init__(self, db, logger_name, clock):
        self.db, self.log, self.clock = db, logging.getLogger(logger_name + ".idempotency"), clock
        self._locks = {}
        self._guard = threading.Lock()
        db.init(SCHEMA)

    def _lock_for(self, scope):
        with self._guard:
            return self._locks.setdefault(scope, threading.Lock())

    def run(self, subject: str, fn, body=None):
        """fn() -> (status, dict). Возвращает Flask-ответ."""
        key = request.headers.get("Idempotency-Key", "")
        if not key:
            raise bad_request("Заголовок Idempotency-Key обязателен", [{"field": "Idempotency-Key", "message": "обязательный заголовок"}])
        if not UUID_RE.match(key):
            raise bad_request("Idempotency-Key должен быть UUID", [{"field": "Idempotency-Key", "message": "ожидается UUID"}])
        scope = f"{subject}|{request.method}|{request.path}|{key}"
        body_hash = hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        with self._lock_for(scope):
            row = self.db.one("SELECT * FROM idempotency WHERE scope=?", (scope,))
            if row:
                if row["request_hash"] != body_hash:
                    raise conflict("IDEMPOTENCY_KEY_REUSED", "Idempotency-Key уже использован с другим телом запроса")
                self.log.info("Повтор запроса с Idempotency-Key=%s: возвращён сохранённый ответ %s", key, row["status"])
                resp = jsonify(json.loads(row["response"]))
                resp.status_code = row["status"]
                resp.headers["Idempotent-Replay"] = "true"
                return resp
            status, payload = fn()
            if 200 <= status < 300:
                self.db.execute("INSERT INTO idempotency(scope, request_hash, status, response, created_at) VALUES (?,?,?,?,?)",
                                (scope, body_hash, status, json.dumps(payload, ensure_ascii=False), self.clock.now().isoformat()))
            resp = jsonify(payload)
            resp.status_code = status
            return resp
