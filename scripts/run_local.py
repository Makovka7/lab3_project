"""Запуск всей системы локально: python scripts/run_local.py [--fresh]

Поднимает отдельными процессами: мок-брокер (9099), мок-Keycloak (8099), пять сервисов (8081, 8082, 8083, 8085, 8086)
и Gateway (8080). Вывод каждого процесса печатается с префиксом [имя]; те же логи пишутся в logs/<имя>.log.
Базы SQLite лежат в data/. Ключ --fresh удаляет их перед стартом (чистая демонстрация). Остановка: Ctrl+C.
"""
import os
import subprocess
import sys
import threading
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROCESSES = [
    ("broker", "mocks.broker_mock.app", 9099),
    ("keycloak", "mocks.keycloak_mock.app", 8099),
    ("purchase", "services.purchase_service.main", 8081),
    ("participation", "services.participation_service.main", 8082),
    ("settlement", "services.settlement_service.main", 8083),
    ("comment", "services.comment_service.main", 8085),
    ("notification", "services.notification_service.main", 8086),
    ("gateway", "services.gateway.main", 8080),
]


def pump(name, proc):
    for line in iter(proc.stdout.readline, b""):
        sys.stdout.write(f"[{name}] " + line.decode("utf-8", "replace"))
        sys.stdout.flush()


def wait_health(port, timeout=20):
    end = time.time() + timeout
    while time.time() < end:
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1).read()
            return True
        except Exception:
            time.sleep(0.2)
    return False


def main():
    os.makedirs(os.path.join(ROOT, "data"), exist_ok=True)
    if "--fresh" in sys.argv:
        for f in os.listdir(os.path.join(ROOT, "data")):
            if f.endswith(".db"):
                os.remove(os.path.join(ROOT, "data", f))
    procs = []
    try:
        for name, module, port in PROCESSES:
            env = {**os.environ, "PORT": str(port), "PYTHONPATH": ROOT, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8",
                   "LOG_DIR": os.path.join(ROOT, "logs"), "DB_PATH": os.path.join(ROOT, "data", f"{name}.db"),
                   "CHAOS_ENABLED": "1", "RETRY_BACKOFF": os.environ.get("RETRY_BACKOFF", "0.3"),
                   "RATE_LIMIT_PER_MINUTE": os.environ.get("RATE_LIMIT_PER_MINUTE", "600")}   # для демонстрации лимит Gateway повышен
            p = subprocess.Popen([sys.executable, "-m", module], cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            procs.append(p)
            threading.Thread(target=pump, args=(name, p), daemon=True).start()
        bad = [n for n, _, port in PROCESSES if not wait_health(port)]
        if bad:
            print("Не запустились:", ", ".join(bad))
            return 1
        print("\n=== Система запущена. Gateway: http://127.0.0.1:8080, Keycloak-мок: http://127.0.0.1:8099, брокер-мок: http://127.0.0.1:9099 ===")
        print("=== Импортируйте postman/*.json в Postman. Остановка: Ctrl+C ===\n")
        while all(p.poll() is None for p in procs):
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        for p in procs:
            p.terminate()
        for p in procs:
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                p.kill()
    return 0


if __name__ == "__main__":
    sys.exit(main())
