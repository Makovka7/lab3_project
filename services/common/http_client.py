"""HTTP-клиент для синхронных вызовов других сервисов: токен сервисного аккаунта, X-Request-Id, таймаут,
повторы с экспоненциальной паузой, различие «ответ получен» и «сервис недоступен»."""
import logging
import time

import requests

from .auth import service_token
from .logging_setup import request_id_var


class DependencyUnavailable(Exception):
    """Сервис не ответил (сеть, таймаут, 502/503/504) после всех повторов."""


class Reply:
    def __init__(self, status, body):
        self.status, self.body = status, body

    def ok(self):
        return 200 <= self.status < 300


def requests_transport(method, url, headers, json, params, timeout):
    r = requests.request(method, url, headers=headers, json=json, params=params, timeout=timeout)
    try:
        body = r.json()
    except ValueError:
        body = None
    return r.status_code, body


class ServiceClient:
    def __init__(self, name, base_url, settings, caller, transport=None):
        self.name, self.base = name, base_url.rstrip("/")
        self.secret, self.caller = settings["JWT_SECRET"], caller
        self.timeout, self.retries, self.backoff = settings.f("HTTP_TIMEOUT"), settings.i("HTTP_RETRIES"), settings.f("RETRY_BACKOFF")
        self.transport = transport or requests_transport
        self.log = logging.getLogger(f"{caller}.http.{name}")

    def call(self, method, path, json=None, params=None, headers=None, retries=None) -> Reply:
        hdrs = {"Authorization": "Bearer " + service_token(self.secret, self.caller),
                "X-Request-Id": request_id_var.get(), **(headers or {})}
        attempts = (self.retries if retries is None else retries) + 1
        last = None
        for n in range(1, attempts + 1):
            started = time.time()
            try:
                status, body = self.transport(method, self.base + path, hdrs, json, params, self.timeout)
                self.log.info("%s %s %s -> %s (%d мс, попытка %d)", self.name, method, path, status, (time.time() - started) * 1000, n)
                if status in (502, 503, 504):
                    last = f"HTTP {status}"
                else:
                    return Reply(status, body)
            except (requests.ConnectionError, requests.Timeout) as e:
                last = type(e).__name__
                self.log.warning("%s %s %s: %s (попытка %d из %d)", self.name, method, path, last, n, attempts)
            if n < attempts:
                time.sleep(self.backoff * 2 ** (n - 1))
        raise DependencyUnavailable(f"{self.name} недоступен: {last}")
