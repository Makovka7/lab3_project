"""Запуск сервиса как отдельного процесса: python -m services.<имя>.main"""
import os


def run(app, default_port: int):
    port = int(os.environ.get("PORT", default_port))
    # Встроенный сервер Flask достаточен для лабораторной; в промышленной эксплуатации - gunicorn/waitress.
    app.run(host="0.0.0.0", port=port, threaded=True, use_reloader=False)
