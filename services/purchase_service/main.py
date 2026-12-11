"""Запуск: python -m services.purchase_service.main"""
import threading
import time

from ..common.runner import run
from .app import create_app

if __name__ == "__main__":
    app = create_app()
    app.messaging.start()

    def scheduler():
        while True:
            try:
                app.svc.maintenance()
            except Exception:
                app.svc.log.exception("Ошибка фоновой проверки сроков и саг")
            time.sleep(5)

    threading.Thread(target=scheduler, daemon=True, name="purchase-scheduler").start()
    run(app, 8081)
