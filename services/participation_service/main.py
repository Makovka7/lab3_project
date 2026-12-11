"""Запуск: python -m services.participation_service.main"""
from ..common.runner import run
from .app import create_app

if __name__ == "__main__":
    app = create_app()
    app.messaging.start()
    run(app, 8082)
