"""Проверка JWT и ролей.

В реальной системе токены выдаёт Keycloak (RS256, проверка по JWKS). Здесь Keycloak заменён мок-сервисом
mocks/keycloak_mock, который подписывает токены общим секретом (HS256); структура токена такая же, как у Keycloak:
sub, preferred_username, realm_access.roles.
"""
import time
from dataclasses import dataclass, field

import jwt
from flask import request

from .problem import forbidden, unauthorized

INTERNAL_ROLE = "internal-service"


@dataclass
class Principal:
    user_id: str
    name: str
    roles: list = field(default_factory=list)

    def has(self, *roles) -> bool:
        return any(r in self.roles for r in roles)


def make_token(secret: str, sub: str, roles, name: str = "", ttl: int = 3600) -> str:
    now = int(time.time())
    claims = {"sub": sub, "preferred_username": name or sub, "realm_access": {"roles": list(roles)},
              "iat": now, "exp": now + ttl, "iss": "http://keycloak-mock/realms/gp"}
    return jwt.encode(claims, secret, algorithm="HS256")


def service_token(secret: str, service: str) -> str:
    return make_token(secret, f"service-{service}", [INTERNAL_ROLE], name=service, ttl=300)


def decode_token(secret: str, token: str) -> Principal:
    try:
        claims = jwt.decode(token, secret, algorithms=["HS256"], options={"require": ["exp", "sub"]})
    except jwt.ExpiredSignatureError:
        raise unauthorized("Срок действия токена истёк")
    except jwt.PyJWTError:
        raise unauthorized("Токен недействителен")
    roles = (claims.get("realm_access") or {}).get("roles", [])
    return Principal(claims["sub"], claims.get("preferred_username", claims["sub"]), roles)


def authenticate(secret: str) -> Principal:
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        raise unauthorized()
    return decode_token(secret, header[7:].strip())


def require(secret: str, *roles) -> Principal:
    """Проверяет токен и, если указаны роли, что у пользователя есть хотя бы одна из них."""
    p = authenticate(secret)
    if roles and not p.has(*roles):
        raise forbidden("Требуется роль: " + " или ".join(roles))
    return p


def require_service(secret: str) -> Principal:
    """Для /internal/**: токен сервисного аккаунта с ролью internal-service."""
    p = authenticate(secret)
    if not p.has(INTERNAL_ROLE):
        raise forbidden("Эндпоинт доступен только сервисам (роль internal-service)")
    return p
