"""Логирование на стандартном модуле logging.

Каждая строка содержит время, уровень, имя сервиса и идентификатор запроса (request_id), по которому можно
проследить один вызов через Gateway и все сервисы. Логи пишутся в консоль и, если задан LOG_DIR, в файл logs/<service>.log.
"""
import contextvars
import logging
import os
from logging.handlers import RotatingFileHandler

request_id_var = contextvars.ContextVar("request_id", default="-")

FORMAT = "%(asctime)s %(levelname)-7s [%(service)s] [req=%(request_id)s] %(name)s: %(message)s"


class _ContextFilter(logging.Filter):
    def __init__(self, service):
        super().__init__()
        self.service = service

    def filter(self, record):
        record.service = self.service
        record.request_id = request_id_var.get()[:8]
        return True


def setup_logging(service: str, level: str = "INFO", log_dir: str = "") -> logging.Logger:
    root = logging.getLogger(service)
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    root.propagate = False
    if getattr(root, "_configured", False):
        return root
    flt = _ContextFilter(service)
    console = logging.StreamHandler()
    console.setFormatter(logging.Formatter(FORMAT))
    console.addFilter(flt)
    root.addHandler(console)
    if log_dir:
        os.makedirs(log_dir, exist_ok=True)
        fh = RotatingFileHandler(os.path.join(log_dir, f"{service}.log"), maxBytes=2_000_000, backupCount=3, encoding="utf-8")
        fh.setFormatter(logging.Formatter(FORMAT))
        fh.addFilter(flt)
        root.addHandler(fh)
    root._configured = True
    return root
