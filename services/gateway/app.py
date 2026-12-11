"""API Gateway (минимальная реализация): единая точка входа для клиента.

Проверяет JWT, ограничивает частоту запросов, маршрутизирует по префиксу пути к сервисам и добавляет X-Request-Id.
Пути /internal/** наружу не маршрутизируются. В реальной системе - Spring Cloud Gateway (см. README лабораторной 3).
"""
import logging
import re
import time
from collections import defaultdict, deque

import requests
from flask import Response, request

from ..common.app_factory import make_app
from ..common.auth import authenticate
from ..common.config import Settings
from ..common.logging_setup import request_id_var
from ..common.problem import problem_response, ApiError

SERVICE = "api-gateway"

ROUTES = [
    (r"^/api/v1/purchases/[^/]+/(participations|progress)$", "PARTICIPATION_URL"),
    (r"^/api/v1/purchases/[^/]+/(charges|settlement)$", "SETTLEMENT_URL"),
    (r"^/api/v1/purchases/[^/]+/comments$", "COMMENT_URL"),
    (r"^/api/v1/(purchases|organizers|admin)(/.*)?$", "PURCHASE_URL"),
    (r"^/api/v1/(participations(/.*)?|users/me/participations)$", "PARTICIPATION_URL"),
    (r"^/api/v1/(charges(/.*)?|users/me/charges)$", "SETTLEMENT_URL"),
    (r"^/api/v1/comments(/.*)?$", "COMMENT_URL"),
    (r"^/api/v1/(notification-preferences|users/me/notifications)$", "NOTIFICATION_URL"),
]
NOT_IMPLEMENTED = r"^/api/v1/discovery(/.*)?$"
FORWARD_HEADERS = ["Authorization", "Content-Type", "Idempotency-Key", "X-Request-Id", "Accept"]


def requests_send(method, url, headers, data, timeout):
    r = requests.request(method, url, headers=headers, data=data, timeout=timeout)
    return r.status_code, dict(r.headers), r.content


def create_app(overrides=None, send=None):
    settings = Settings(overrides)
    app = make_app(SERVICE, settings)
    log = logging.getLogger(SERVICE + ".proxy")
    send = send or requests_send
    secret = settings["JWT_SECRET"]
    limit = settings.i("RATE_LIMIT_PER_MINUTE")
    hits = defaultdict(deque)

    def check_rate(user):
        now, q = time.time(), hits[user]
        while q and now - q[0] > 60:
            q.popleft()
        if len(q) >= limit:
            return False
        q.append(now)
        return True

    @app.route("/<path:path>", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
    def proxy(path):
        full = "/" + path
        if full.startswith("/internal"):
            log.warning("Попытка обращения к внутреннему пути %s через Gateway - отклонено", full)
            return problem_response(404, "NOT_FOUND", "Не найдено", "Внутренние эндпоинты через Gateway недоступны")
        principal = authenticate(secret)  # 401 при отсутствии или недействительном токене
        if not check_rate(principal.user_id):
            log.warning("Превышен лимит запросов пользователем %s", principal.user_id)
            resp = problem_response(429, "RATE_LIMITED", "Слишком много запросов", f"Не более {limit} запросов в минуту")
            resp.headers["Retry-After"] = "60"
            return resp
        if re.match(NOT_IMPLEMENTED, full):
            return problem_response(501, "NOT_IMPLEMENTED", "Не реализовано", "discovery-service в лабораторной 4 не реализован")
        upstream = next((settings[key] for pattern, key in ROUTES if re.match(pattern, full)), None)
        if not upstream:
            return problem_response(404, "NOT_FOUND", "Не найдено", f"Маршрут {full} не найден")
        url = upstream.rstrip("/") + full + (("?" + request.query_string.decode()) if request.query_string else "")
        headers = {h: request.headers[h] for h in FORWARD_HEADERS if h in request.headers}
        headers["X-Request-Id"] = request_id_var.get()
        started = time.time()
        try:
            status, up_headers, body = send(request.method, url, headers, request.get_data() or None, 15)
        except (requests.ConnectionError, requests.Timeout) as e:
            log.error("%s %s: сервис недоступен (%s)", request.method, full, type(e).__name__)
            return problem_response(503, "DEPENDENCY_UNAVAILABLE", "Сервис временно недоступен", f"Не удалось связаться с {upstream}")
        log.info("%s %s -> %s %s (%.0f мс, пользователь %s)", request.method, full, upstream, status, (time.time() - started) * 1000, principal.name)
        resp = Response(body, status=status)
        for h in ("Content-Type", "Idempotent-Replay", "Retry-After"):
            if h in up_headers:
                resp.headers[h] = up_headers[h]
        return resp

    return app
