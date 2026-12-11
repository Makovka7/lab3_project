"""Единая модель ошибок (RFC 9457, application/problem+json) для всех сервисов."""
import logging

from flask import jsonify, request
from werkzeug.exceptions import HTTPException

from .logging_setup import request_id_var


class ApiError(Exception):
    def __init__(self, status: int, code: str, title: str, detail: str = "", errors=None):
        super().__init__(f"{status} {code}: {detail or title}")
        self.status, self.code, self.title, self.detail, self.errors = status, code, title, detail, errors


def bad_request(detail, errors=None):
    return ApiError(400, "VALIDATION_ERROR", "Ошибка валидации", detail, errors)


def unauthorized(detail="Токен отсутствует или недействителен"):
    return ApiError(401, "UNAUTHORIZED", "Не авторизован", detail)


def forbidden(detail="Недостаточно прав"):
    return ApiError(403, "FORBIDDEN", "Доступ запрещён", detail)


def not_found(detail="Ресурс не найден"):
    return ApiError(404, "NOT_FOUND", "Не найдено", detail)


def conflict(code, detail):
    return ApiError(409, code, "Конфликт состояния", detail)


def unavailable(detail):
    return ApiError(503, "DEPENDENCY_UNAVAILABLE", "Сервис временно недоступен", detail)


def problem_body(status, code, title, detail="", errors=None):
    body = {
        "type": "https://gp.example/errors/" + code.lower().replace("_", "-"),
        "title": title,
        "status": status,
        "code": code,
        "instance": request.path,
        "traceId": request_id_var.get(),
    }
    if detail:
        body["detail"] = detail
    if errors:
        body["errors"] = errors
    return body


def problem_response(status, code, title, detail="", errors=None):
    resp = jsonify(problem_body(status, code, title, detail, errors))
    resp.status_code = status
    resp.headers["Content-Type"] = "application/problem+json"
    return resp


def register_error_handlers(app, logger_name):
    log = logging.getLogger(logger_name)

    @app.errorhandler(ApiError)
    def _api_error(e: ApiError):
        level = logging.WARNING if e.status < 500 else logging.ERROR
        log.log(level, "Ошибка API %s %s: %s", e.status, e.code, e.detail or e.title)
        return problem_response(e.status, e.code, e.title, e.detail, e.errors)

    @app.errorhandler(HTTPException)
    def _http_error(e: HTTPException):
        mapping = {404: ("NOT_FOUND", "Не найдено"), 405: ("METHOD_NOT_ALLOWED", "Метод не поддерживается"),
                   415: ("VALIDATION_ERROR", "Неверный Content-Type")}
        code, title = mapping.get(e.code, ("HTTP_ERROR", e.name))
        return problem_response(e.code, code, title, e.description or "")

    @app.errorhandler(Exception)
    def _unexpected(e: Exception):
        log.exception("Необработанная ошибка")
        return problem_response(500, "INTERNAL_ERROR", "Внутренняя ошибка сервиса", "traceId: " + request_id_var.get())
