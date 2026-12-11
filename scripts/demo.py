"""Сквозная демонстрация без Postman: python scripts/demo.py   (система должна быть запущена: scripts/run_local.py)

Делает то же, что папки 1 и 2 в Postman-коллекции: успешное закрытие набора и сценарий со сбоем и компенсацией.
Завершается кодом 1, если какое-либо ожидание не выполнилось (удобно как smoke-тест).
"""
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone

import requests

GW, KC, PART, BROKER = "http://127.0.0.1:8080", "http://127.0.0.1:8099", "http://127.0.0.1:8082", "http://127.0.0.1:9099"
failed = []


def check(cond, text):
    print(("  [OK]   " if cond else "  [FAIL] ") + text)
    if not cond:
        failed.append(text)


_tokens = {}


def token(user):
    if user in _tokens:
        return _tokens[user]
    r = requests.post(f"{KC}/realms/gp/protocol/openid-connect/token", data={"username": user, "password": "password"})
    r.raise_for_status()
    _tokens[user] = r.json()["access_token"]
    return _tokens[user]


def api(method, path, user, json=None, key=True, base=GW):
    headers = {"Authorization": "Bearer " + token(user) if user != "service" else "Bearer " + service_token()}
    if key:
        headers["Idempotency-Key"] = str(uuid.uuid4())
    return requests.request(method, base + path, headers=headers, json=json, timeout=30)


def service_token():
    return requests.post(f"{KC}/realms/gp/protocol/openid-connect/token",
                         data={"grant_type": "client_credentials", "client_id": "gp-service", "client_secret": "service-secret"}).json()["access_token"]


def wait_for(fn, text, timeout=15):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            check(True, text)
            return v
        time.sleep(0.5)
    check(False, text + " (не дождались)")
    return None


def new_purchase(title):
    deadline = (datetime.now(timezone.utc) + timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
    r = api("POST", "/api/v1/purchases", "maria", {
        "title": title, "description": "Демо", "category": "GROCERIES", "unit": "KG", "quantityStep": 0.5, "minTotalQuantity": 5, "maxTotalQuantity": 30,
        "retailUnitPrice": {"amount": "1600.00", "currency": "RUB"}, "wholesaleUnitPrice": {"amount": "1250.00", "currency": "RUB"},
        "priceTiers": [{"fromTotalQuantity": 10, "unitPrice": {"amount": "1150.00", "currency": "RUB"}}],
        "recruitmentDeadline": deadline, "pickupLocation": "Общежитие №3"})
    check(r.status_code == 201, f"создана закупка «{title}»")
    return r.json()["id"]


def status(pid):
    return api("GET", f"/api/v1/purchases/{pid}", "maria", key=False).json()["status"]


def joined(pid, plan):
    """Запись на закупку. Сразу после создания закупки participation-service может ещё не получить событие purchase.published
    (согласованность в конечном счёте) и ответить 404 - в этом случае запрос повторяют с тем же Idempotency-Key."""
    for user, q in plan:
        key = str(uuid.uuid4())

        def attempt():
            r = requests.post(f"{GW}/api/v1/purchases/{pid}/participations", json={"quantity": q}, timeout=30,
                              headers={"Authorization": "Bearer " + token(user), "Idempotency-Key": key})
            return r.status_code == 201
        wait_for(attempt, f"{user} записан на {q} кг")


def scenario_success():
    print("\n=== Сценарий 1: успешное закрытие набора и завершение закупки ===")
    pid = new_purchase("Кофе (успех)")
    joined(pid, [("ivan", 2.5), ("anna", 3), ("petr", 5)])
    wait_for(lambda: api("GET", f"/api/v1/purchases/{pid}", "maria", key=False).json()["participantsCount"] == 3, "счётчики закупки обновились по событиям")
    r = api("POST", f"/api/v1/purchases/{pid}/close-recruitment", "maria")
    check(r.status_code == 202 and r.json()["status"] == "CLOSING", "close-recruitment -> 202, статус CLOSING")
    wait_for(lambda: status(pid) == "RECRUITMENT_CLOSED", "сага завершена: RECRUITMENT_CLOSED")
    charges = api("GET", f"/api/v1/purchases/{pid}/charges", "maria", key=False).json()["items"]
    check(len(charges) == 3 and all(c["status"] == "PRELIMINARY" for c in charges), "созданы 3 предварительных начисления")
    r = api("POST", f"/api/v1/purchases/{pid}/order", "maria", {"supplierName": "ООО Зерно", "deliveryCost": {"amount": "600.00", "currency": "RUB"}})
    check(r.status_code == 200, "заказ оформлен")
    wait_for(lambda: all(c["status"] == "UNPAID" for c in api("GET", f"/api/v1/purchases/{pid}/charges", "maria", key=False).json()["items"]),
             "начисления стали окончательными")
    charges = api("GET", f"/api/v1/purchases/{pid}/charges", "maria", key=False).json()["items"]
    check(round(sum(float(c["deliveryShare"]["amount"]) for c in charges), 2) == 600.0, "доли доставки в сумме равны 600.00")
    check(api("POST", f"/api/v1/purchases/{pid}/deliver", "maria").status_code == 200, "товар доставлен")
    parts = wait_for(lambda: (lambda items: items if items and all(p["status"] == "READY_FOR_PICKUP" for p in items) else None)(
        api("GET", f"/api/v1/purchases/{pid}/participations", "maria", key=False).json()["items"]), "участия готовы к выдаче")
    for p in parts:
        check(api("POST", f"/api/v1/participations/{p['id']}/handover", "maria", key=False).status_code == 200, "выдача отмечена")
    for c in charges:
        check(api("POST", f"/api/v1/charges/{c['id']}/mark-paid", "maria", {}, key=False).status_code == 200, "оплата отмечена")
    wait_for(lambda: status(pid) == "COMPLETED", "закупка COMPLETED")
    mails = api("GET", "/api/v1/users/me/notifications", "ivan", key=False).json()["items"]
    check({m["status"] for m in mails} == {"SENT"} and len(mails) >= 3, f"участник получил письма ({len(mails)} шт.)")


def scenario_failure():
    print("\n=== Сценарий 2: сбой на шаге расчёта и компенсация саги ===")
    chaos = lambda on: requests.post(f"{PART}/internal/v1/chaos", headers={"Authorization": "Bearer " + service_token()}, json={"failInternalList": on})
    pid = new_purchase("Чай (сбой)")
    joined(pid, [("ivan", 3), ("anna", 3)])
    wait_for(lambda: api("GET", f"/api/v1/purchases/{pid}", "maria", key=False).json()["participantsCount"] == 2, "счётчики обновились")
    check(chaos(True).status_code == 200, "включён сбой: participation-service не отдаёт список участников")
    check(api("POST", f"/api/v1/purchases/{pid}/close-recruitment", "maria").status_code == 202, "close-recruitment принят (202)")
    wait_for(lambda: status(pid) == "OPEN", "КОМПЕНСАЦИЯ: закупка вернулась в OPEN", timeout=25)
    parts = api("GET", f"/api/v1/purchases/{pid}/participations", "maria", key=False).json()["items"]
    check(all(p["status"] == "ACTIVE" for p in parts), "участники разморожены (ACTIVE)")
    check(api("GET", f"/api/v1/purchases/{pid}/charges", "maria", key=False).json()["totalElements"] == 0, "начислений нет")
    check(api("POST", f"/api/v1/purchases/{pid}/participations", "petr", {"quantity": 1}).status_code == 201, "запись снова работает")
    chaos(False)
    check(api("POST", f"/api/v1/purchases/{pid}/close-recruitment", "maria").status_code == 202, "повторное закрытие принято")
    wait_for(lambda: status(pid) == "RECRUITMENT_CLOSED", "после восстановления сага завершилась")
    dlq = requests.get(f"{BROKER}/debug/topics").json()
    check(True, "топики брокера: " + ", ".join(f"{t}({v['messages']})" for t, v in dlq.items()))


if __name__ == "__main__":
    try:
        scenario_success()
        scenario_failure()
    except requests.ConnectionError:
        print("Система не запущена. Сначала: python scripts/run_local.py")
        sys.exit(2)
    print("\nИТОГ:", "ВСЕ ПРОВЕРКИ ПРОЙДЕНЫ" if not failed else f"ОШИБОК: {len(failed)}")
    sys.exit(1 if failed else 0)
