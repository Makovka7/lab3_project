"""Настройки сервиса: значения по умолчанию подходят для локального запуска, всё переопределяется переменными окружения."""
import os
from datetime import datetime, timezone

DEFAULTS = {
    "JWT_SECRET": "dev-secret-change-me",          # общий секрет мок-Keycloak (в реальной системе - проверка по JWKS Keycloak)
    "BROKER_URL": "http://127.0.0.1:9099",         # мок-брокер сообщений
    "KEYCLOAK_URL": "http://127.0.0.1:8099",       # мок-Keycloak
    "PURCHASE_URL": "http://127.0.0.1:8081",
    "PARTICIPATION_URL": "http://127.0.0.1:8082",
    "SETTLEMENT_URL": "http://127.0.0.1:8083",
    "COMMENT_URL": "http://127.0.0.1:8085",
    "NOTIFICATION_URL": "http://127.0.0.1:8086",
    "DB_PATH": ":memory:",                         # путь к файлу SQLite или :memory:
    "LOG_LEVEL": "INFO",
    "LOG_DIR": "",                                 # если задан - дополнительно пишем logs/<service>.log
    "HTTP_TIMEOUT": "2.0",                         # таймаут межсервисного вызова, секунды
    "HTTP_RETRIES": "2",                           # число повторов (кроме первой попытки)
    "RETRY_BACKOFF": "0.5",                        # пауза перед первым повтором, дальше удваивается
    "SAGA_TIMEOUT_SECONDS": "600",                 # через сколько ждать ответ settlement до повтора closing-started
    "SAGA_FREEZE_STUCK_SECONDS": "60",             # через сколько считать зависшей сагу без завершённого freeze
    "SAGA_MAX_REPUBLISH": "3",
    "CHAOS_ENABLED": "0",                          # 1 - включить dev-эндпоинт имитации сбоев
    "SMTP_MODE": "log",                            # log - письма пишутся в лог и журнал; fail - имитация недоступного SMTP
    "RATE_LIMIT_PER_MINUTE": "120",
}


class Clock:
    """Источник времени. В тестах подменяется, чтобы проверять сроки без ожидания."""
    def __init__(self):
        self._fixed = None

    def now(self) -> datetime:
        return self._fixed or datetime.now(timezone.utc)

    def set(self, value):
        self._fixed = value


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value: str) -> datetime:
    return datetime.strptime(value[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)


class Settings(dict):
    def __init__(self, overrides=None):
        super().__init__(DEFAULTS)
        for k in DEFAULTS:
            if k in os.environ:
                self[k] = os.environ[k]
        self.update(overrides or {})

    def f(self, key):
        return float(self[key])

    def i(self, key):
        return int(self[key])
