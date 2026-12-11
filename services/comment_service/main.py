"""Запуск: python -m services.comment_service.main"""
from ..common.runner import run
from .app import create_app

if __name__ == "__main__":
    run(create_app(), 8085)
