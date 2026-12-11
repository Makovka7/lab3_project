"""Запуск: python -m services.gateway.main"""
from ..common.runner import run
from .app import create_app

if __name__ == "__main__":
    run(create_app(), 8080)
