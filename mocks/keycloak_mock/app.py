"""Мок Keycloak: выдаёт JWT тестовым пользователям и отдаёт email по Admin API.

Структура токена повторяет Keycloak (sub, preferred_username, realm_access.roles). В реальной системе токены подписаны RS256
и проверяются по JWKS; здесь для простоты подпись HS256 с общим секретом JWT_SECRET.
"""
import logging
import os

from flask import Flask, jsonify, request

from services.common.auth import make_token, decode_token, INTERNAL_ROLE
from services.common.config import Settings
from services.common.logging_setup import setup_logging

SERVICE = "keycloak-mock"

USERS = {
    "maria": {"id": "0b8f4a1e-5d34-4c0a-9f1b-6a2d3c4e5f60", "email": "maria@example.com", "firstName": "Мария", "roles": ["ORGANIZER", "PARTICIPANT"]},
    "ivan": {"id": "9e1b2c3d-4f50-4a61-8b72-c3d4e5f60718", "email": "ivan@example.com", "firstName": "Иван", "roles": ["PARTICIPANT"]},
    "anna": {"id": "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d", "email": "anna@example.com", "firstName": "Анна", "roles": ["PARTICIPANT"]},
    "petr": {"id": "b2c3d4e5-f6a7-4b8c-9d0e-1f2a3b4c5d6e", "email": "petr@example.com", "firstName": "Пётр", "roles": ["PARTICIPANT"]},
    "admin": {"id": "c3d4e5f6-a7b8-4c9d-8e1f-2a3b4c5d6e7f", "email": "admin@example.com", "firstName": "Администратор", "roles": ["ADMIN"]},
}
SERVICE_CLIENT = {"client_id": "gp-service", "client_secret": "service-secret"}


def create_app(overrides=None):
    settings = Settings(overrides)
    setup_logging(SERVICE, settings["LOG_LEVEL"], settings["LOG_DIR"])
    log = logging.getLogger(SERVICE)
    secret = settings["JWT_SECRET"]
    app = Flask(SERVICE)
    app.json.ensure_ascii = False
    app.json.sort_keys = False

    def err(status, error, desc):
        return jsonify({"error": error, "error_description": desc}), status

    @app.post("/realms/gp/protocol/openid-connect/token")
    def token():
        f = request.form if request.form else (request.get_json(silent=True) or {})
        grant = f.get("grant_type", "password")
        if grant == "client_credentials":
            if f.get("client_id") != SERVICE_CLIENT["client_id"] or f.get("client_secret") != SERVICE_CLIENT["client_secret"]:
                return err(401, "unauthorized_client", "Неверные данные сервисного клиента")
            log.info("Выдан токен сервисного аккаунта")
            return jsonify({"access_token": make_token(secret, "service-gp", [INTERNAL_ROLE], name="gp-service"), "token_type": "Bearer", "expires_in": 3600})
        user = USERS.get(f.get("username", ""))
        if not user or f.get("password") != "password":
            return err(401, "invalid_grant", "Неверный логин или пароль (для всех тестовых пользователей пароль: password)")
        log.info("Выдан токен пользователю %s (роли %s)", f["username"], user["roles"])
        return jsonify({"access_token": make_token(secret, user["id"], user["roles"], name=f["username"]), "token_type": "Bearer", "expires_in": 3600,
                        "user_id": user["id"]})

    def need_service():
        h = request.headers.get("Authorization", "")
        try:
            p = decode_token(secret, h[7:]) if h.startswith("Bearer ") else None
        except Exception:
            p = None
        return p is not None and p.has(INTERNAL_ROLE)

    @app.get("/admin/realms/gp/users/<user_id>")
    def get_user(user_id):
        if not need_service():
            return err(401, "unauthorized", "Нужен токен сервисного аккаунта")
        for name, u in USERS.items():
            if u["id"] == user_id:
                return jsonify({"id": u["id"], "username": name, "email": u["email"], "firstName": u["firstName"]})
        return err(404, "not_found", "Пользователь не найден")

    @app.get("/admin/realms/gp/users")
    def list_users():
        if not need_service():
            return err(401, "unauthorized", "Нужен токен сервисного аккаунта")
        return jsonify([{"id": u["id"], "username": n, "email": u["email"], "roles": u["roles"]} for n, u in USERS.items()])

    @app.get("/health")
    def health():
        return jsonify({"status": "UP", "service": SERVICE})

    return app


if __name__ == "__main__":
    create_app().run(host="0.0.0.0", port=int(os.environ.get("PORT", 8099)), threaded=True, use_reloader=False)
