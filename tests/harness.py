"""Тестовый стенд: все сервисы в одном процессе, общий брокер в памяти, межсервисные HTTP-вызовы идут напрямую в Flask-приложения.

pump() имитирует работу фоновых потоков: пересылает outbox в брокер и доставляет сообщения подписчикам, пока есть что доставлять.
Для сценариев со сбоем есть down - множество «недоступных» сервисов.
"""
from datetime import datetime, timezone, timedelta
from urllib.parse import urlparse

import requests

from mocks.keycloak_mock.app import USERS, create_app as create_keycloak
from services.common.auth import make_token, service_token
from services.common.messaging import InMemoryBroker
from services.comment_service.app import create_app as create_comment
from services.gateway.app import create_app as create_gateway
from services.notification_service.app import create_app as create_notification
from services.participation_service.app import create_app as create_participation
from services.purchase_service.app import create_app as create_purchase
from services.settlement_service.app import create_app as create_settlement

SECRET = "dev-secret-change-me"
PORTS = {8081: "purchase", 8082: "participation", 8083: "settlement", 8085: "comment", 8086: "notification", 8099: "keycloak"}
BASE = {"LOG_LEVEL": "CRITICAL", "RETRY_BACKOFF": "0", "HTTP_RETRIES": "2", "CHAOS_ENABLED": "1"}

def iso_in(days=0, hours=0, minutes=0):
    return (datetime.now(timezone.utc) + timedelta(days=days, hours=hours, minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


class Harness:
    def __init__(self, **overrides):
        cfg = {**BASE, **overrides}
        self.broker = InMemoryBroker()
        self.down = set()
        self.calls = []  # журнал межсервисных вызовов: (кто, метод, путь, статус)
        self.apps = {}
        self.apps["participation"] = create_participation(cfg, self.broker)
        self.apps["purchase"] = create_purchase(cfg, self.broker, participation_transport=self.transport("participation", "purchase"))
        self.apps["settlement"] = create_settlement(cfg, self.broker, participation_transport=self.transport("participation", "settlement"))
        self.apps["comment"] = create_comment(cfg, purchase_transport=self.transport("purchase", "comment"))
        self.apps["keycloak"] = create_keycloak(cfg)
        self.apps["notification"] = create_notification(cfg, self.broker, keycloak_transport=self.transport("keycloak", "notification"))
        self.apps["gateway"] = create_gateway(cfg, send=self.gateway_send)
        self.clients = {n: a.test_client() for n, a in self.apps.items()}
        self.consumers = ["purchase", "participation", "settlement", "notification"]
        self.paused = set()   # сервисы, которые временно не читают сообщения (outbox при этом отправляется)

    # ---- транспорт между сервисами ----
    def transport(self, target, caller):
        def send(method, url, headers, json, params, timeout):
            if target in self.down:
                raise requests.ConnectionError(f"{target} недоступен (имитация)")
            resp = self.clients[target].open(urlparse(url).path, method=method, headers=headers, json=json, query_string=params)
            self.calls.append((caller, method, urlparse(url).path, resp.status_code))
            return resp.status_code, resp.get_json(silent=True)
        return send

    def gateway_send(self, method, url, headers, data, timeout):
        u = urlparse(url)
        target = PORTS[u.port]
        if target in self.down:
            raise requests.ConnectionError("down")
        resp = self.clients[target].open(u.path + (("?" + u.query) if u.query else ""), method=method, headers=headers, data=data)
        return resp.status_code, dict(resp.headers), resp.get_data()

    # ---- брокер ----
    def pump(self, rounds=60):
        total = 0
        for _ in range(rounds):
            n = 0
            for name in self.consumers:
                m = self.apps[name].messaging
                n += m.flush()
                if name not in self.paused:
                    n += m.poll_once()
            total += n
            if n == 0:
                break
        return total

    def events(self, topic):
        return [e["message"]["eventType"] for e in self.broker.log(topic)]

    # ---- HTTP ----
    def token(self, user):
        u = USERS[user]
        return make_token(SECRET, u["id"], u["roles"], name=user)

    def uid(self, user):
        return USERS[user]["id"]

    def call(self, service, method, path, user=None, json=None, headers=None, params=None, service_auth=False):
        hdrs = dict(headers or {})
        if service_auth:
            hdrs["Authorization"] = "Bearer " + service_token(SECRET, "test")
        elif user:
            hdrs["Authorization"] = "Bearer " + self.token(user)
        return self.clients[service].open(path, method=method, headers=hdrs, json=json, query_string=params)

    def via_gateway(self, method, path, user=None, json=None, headers=None):
        hdrs = dict(headers or {})
        if user:
            hdrs["Authorization"] = "Bearer " + self.token(user)
        return self.clients["gateway"].open(path, method=method, headers=hdrs, json=json)

    # ---- типовые шаги ----
    @staticmethod
    def new_key():
        import uuid
        return {"Idempotency-Key": str(uuid.uuid4())}

    def create_purchase(self, **over):
        body = {"title": "Кофе в зёрнах Арабика 1 кг", "description": "Обжарщик, срок хранения 6 месяцев", "category": "GROCERIES", "unit": "KG",
                "quantityStep": 0.5, "minTotalQuantity": 5, "maxTotalQuantity": 30,
                "retailUnitPrice": {"amount": "1600.00", "currency": "RUB"}, "wholesaleUnitPrice": {"amount": "1250.00", "currency": "RUB"},
                "priceTiers": [{"fromTotalQuantity": 10, "unitPrice": {"amount": "1150.00", "currency": "RUB"}}],
                "recruitmentDeadline": iso_in(days=7), "pickupLocation": "Общежитие №3, комната вахтёра"}
        body.update(over)
        r = self.call("purchase", "POST", "/api/v1/purchases", "maria", body, self.new_key())
        assert r.status_code == 201, r.get_json()
        self.pump()
        return r.get_json()

    def join(self, pid, user, quantity):
        r = self.call("participation", "POST", f"/api/v1/purchases/{pid}/participations", user, {"quantity": quantity}, self.new_key())
        self.pump()
        return r

    def purchase(self, pid):
        return self.call("purchase", "GET", f"/api/v1/purchases/{pid}", "maria").get_json()
