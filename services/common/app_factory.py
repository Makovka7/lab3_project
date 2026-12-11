"""Каркас Flask-приложения: логирование запросов, request_id, единые ошибки, /health, dev-эндпоинт имитации сбоев."""
import time
import uuid

from flask import Flask, g, jsonify, request

from .auth import require_service
from .config import Settings, Clock
from .logging_setup import setup_logging, request_id_var
from .problem import register_error_handlers, bad_request


class Chaos:
    """Флаги имитации сбоев для демонстрации (включаются только при CHAOS_ENABLED=1)."""
    def __init__(self):
        self.flags = {}

    def on(self, name) -> bool:
        return bool(self.flags.get(name))


def make_app(service: str, settings: Settings):
    logger = setup_logging(service, settings["LOG_LEVEL"], settings["LOG_DIR"])
    app = Flask(service, static_folder=None)   # статических файлов у API нет
    app.json.ensure_ascii = False
    app.json.sort_keys = False
    app.settings, app.clock, app.chaos, app.logger_name = settings, Clock(), Chaos(), service
    register_error_handlers(app, service)

    @app.before_request
    def _start():
        rid = request.headers.get("X-Request-Id", "")
        try:
            uuid.UUID(rid)
        except ValueError:
            rid = str(uuid.uuid4())
        g.token = request_id_var.set(rid)
        g.started = time.time()

    @app.after_request
    def _finish(resp):
        ms = (time.time() - g.get("started", time.time())) * 1000
        resp.headers["X-Request-Id"] = request_id_var.get()
        if request.path != "/health":
            logger.info("%s %s -> %s (%.0f мс)", request.method, request.path, resp.status_code, ms)
        return resp

    @app.teardown_request
    def _end(_exc):
        tok = g.pop("token", None)
        if tok is not None:
            request_id_var.reset(tok)

    @app.get("/health")
    def health():
        return jsonify({"status": "UP", "service": service})

    if settings["CHAOS_ENABLED"] == "1":
        @app.post("/internal/v1/chaos")
        def chaos():
            require_service(settings["JWT_SECRET"])
            body = request.get_json(silent=True)
            if not isinstance(body, dict):
                raise bad_request("Ожидается объект {\"флаг\": true|false}")
            app.chaos.flags.update({k: bool(v) for k, v in body.items()})
            logger.warning("Изменены флаги имитации сбоев: %s", app.chaos.flags)
            return jsonify(app.chaos.flags)

    return app


def json_body(required=True):
    body = request.get_json(silent=True)
    if body is None and not required:
        return {}
    if not isinstance(body, dict):
        raise bad_request("Тело запроса должно быть JSON-объектом")
    return body


def page_params(default_size=20, max_size=100):
    try:
        page = int(request.args.get("page", 0))
        size = int(request.args.get("size", default_size))
    except ValueError:
        raise bad_request("page и size должны быть числами")
    if page < 0 or size < 1 or size > max_size:
        raise bad_request(f"page >= 0, size от 1 до {max_size}")
    return page, size


def page_result(items, page, size, total):
    return {"items": items, "page": page, "size": size, "totalElements": total, "totalPages": (total + size - 1) // size}
