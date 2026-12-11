"""Генератор Postman-коллекции: python scripts/build_postman.py  ->  postman/group-buying.postman_collection.json

Коллекцию можно редактировать и в Postman; генератор нужен, чтобы запросы, тесты и документация оставались согласованными."""
import json
import os
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

VARS = {
    "gateway": "http://127.0.0.1:8080", "keycloak": "http://127.0.0.1:8099", "broker": "http://127.0.0.1:9099",
    "purchase_direct": "http://127.0.0.1:8081", "participation_direct": "http://127.0.0.1:8082",
    "user_maria": "0b8f4a1e-5d34-4c0a-9f1b-6a2d3c4e5f60", "user_ivan": "9e1b2c3d-4f50-4a61-8b72-c3d4e5f60718",
    "user_anna": "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d", "user_petr": "b2c3d4e5-f6a7-4b8c-9d0e-1f2a3b4c5d6e",
    "demo_key": "",
}

PRE_DEADLINE = "pm.collectionVariables.set('deadline', new Date(Date.now() + 7*24*3600*1000).toISOString().replace(/\\.\\d+Z$/, 'Z'));"
MAP_USERS = ("const names = {}; ['maria','ivan','anna','petr'].forEach(n => names[pm.collectionVariables.get('user_' + n)] = n);")


def wait(ms):
    return f"// ждём, пока события дойдут до подписчиков (согласованность в конечном счёте)\nsetTimeout(function () {{}}, {ms});"


def t(name, code):
    return f"pm.test({json.dumps(name, ensure_ascii=False)}, function () {{\n{code}\n}});"


def status(code, text=None):
    return t(text or f"Статус ответа {code}", f"    pm.expect(pm.response.code).to.equal({code});")


def req(name, method, path, user=None, body=None, tests="", pre="", idem=False, key_var=None, base="{{gateway}}", desc="", extra_headers=None, auth="user"):
    headers = []
    if body is not None:
        headers.append({"key": "Content-Type", "value": "application/json"})
    if idem:
        headers.append({"key": "Idempotency-Key", "value": "{{" + (key_var or "$guid") + "}}"})
    for k, v in (extra_headers or {}).items():
        headers.append({"key": k, "value": v})
    item = {"name": name, "request": {"method": method, "header": headers, "url": base + path, "description": desc}}
    if body is not None:
        item["request"]["body"] = {"mode": "raw", "raw": json.dumps(body, ensure_ascii=False, indent=2) if not isinstance(body, str) else body,
                                   "options": {"raw": {"language": "json"}}}
    token = {"service": "{{token_service}}"}.get(auth) if auth != "user" else ("{{token_" + user + "}}" if user else None)
    if token:
        item["request"]["auth"] = {"type": "bearer", "bearer": [{"key": "token", "value": token, "type": "string"}]}
    else:
        item["request"]["auth"] = {"type": "noauth"}
    events = []
    if pre:
        events.append({"listen": "prerequest", "script": {"type": "text/javascript", "exec": pre.split("\n")}})
    if tests:
        events.append({"listen": "test", "script": {"type": "text/javascript", "exec": tests.split("\n")}})
    if events:
        item["event"] = events
    return item


def folder(name, items, desc=""):
    return {"name": name, "description": desc, "item": items}


PURCHASE_BODY = lambda title="Кофе в зёрнах Арабика 1 кг": {
    "title": title, "description": "Берём у обжарщика, срок хранения 6 месяцев", "category": "GROCERIES", "unit": "KG",
    "quantityStep": 0.5, "minTotalQuantity": 5, "maxTotalQuantity": 30,
    "retailUnitPrice": {"amount": "1600.00", "currency": "RUB"}, "wholesaleUnitPrice": {"amount": "1250.00", "currency": "RUB"},
    "priceTiers": [{"fromTotalQuantity": 10, "unitPrice": {"amount": "1150.00", "currency": "RUB"}}],
    "recruitmentDeadline": "{{deadline}}", "pickupLocation": "Общежитие №3, комната вахтёра"}


def token_req(user, label):
    return req(f"Токен: {label}", "POST", "/realms/gp/protocol/openid-connect/token", None, base="{{keycloak}}",
               body=f"{{\n  \"grant_type\": \"password\",\n  \"username\": \"{user}\",\n  \"password\": \"password\"\n}}",
               tests=t("Токен получен", "    pm.expect(pm.response.code).to.equal(200);\n    pm.collectionVariables.set('token_" + user + "', pm.response.json().access_token);"),
               desc="Мок-Keycloak. Пароль всех тестовых пользователей: password. Токен сохраняется в переменную token_" + user + ".")


def build():
    prep = folder("00. Подготовка (токены и проверка запуска)", [
        token_req("maria", "организатор maria (роли ORGANIZER, PARTICIPANT)"),
        token_req("ivan", "участник ivan"), token_req("anna", "участник anna"), token_req("petr", "участник petr"),
        token_req("admin", "администратор admin"),
        req("Токен: сервисный аккаунт (для /internal/**)", "POST", "/realms/gp/protocol/openid-connect/token", None, base="{{keycloak}}",
            body="{\n  \"grant_type\": \"client_credentials\",\n  \"client_id\": \"gp-service\",\n  \"client_secret\": \"service-secret\"\n}",
            tests=t("Токен сервисного аккаунта получен", "    pm.expect(pm.response.code).to.equal(200);\n    pm.collectionVariables.set('token_service', pm.response.json().access_token);")),
        req("Проверка: Gateway", "GET", "/health", None, tests=status(200)),
        req("Проверка: purchase-service (напрямую)", "GET", "/health", None, base="{{purchase_direct}}", tests=status(200)),
        req("Проверка: participation-service (напрямую)", "GET", "/health", None, base="{{participation_direct}}", tests=status(200)),
        req("Проверка: брокер (топики и оффсеты)", "GET", "/debug/topics", None, base="{{broker}}", tests=status(200)),
    ], "Запустите эти запросы первыми: они получают токены. Система должна быть запущена: python scripts/run_local.py")

    s1 = folder("01. Сценарий: успешное закрытие набора и завершение закупки", [
        req("1.1 Создать закупку (организатор)", "POST", "/api/v1/purchases", "maria", PURCHASE_BODY(), idem=True, pre=PRE_DEADLINE,
            tests=status(201) + "\n" + t("Закупка открыта, цена за единицу - оптовая", "    const j = pm.response.json();\n    pm.expect(j.status).to.equal('OPEN');\n    pm.expect(j.currentUnitPrice.amount).to.equal('1250.00');\n    pm.collectionVariables.set('purchase_id', j.id);"),
            desc="POST /api/v1/purchases. Обязателен заголовок Idempotency-Key (здесь {{$guid}} - новый на каждый вызов). Публикуется событие purchase.published."),
        req("1.2 Записаться: ivan, 2.5 кг", "POST", "/api/v1/purchases/{{purchase_id}}/participations", "ivan", {"quantity": 2.5}, idem=True, pre=wait(2500),
            tests=status(201) + "\n" + t("Участие ACTIVE, показана ориентировочная сумма", "    const j = pm.response.json();\n    pm.expect(j.status).to.equal('ACTIVE');\n    pm.expect(j.estimatedAmount.amount).to.equal('3125.00');\n    pm.collectionVariables.set('participation_ivan', j.id);"),
            desc="Если получили 404: participation-service ещё не получил событие purchase.published, повторите запрос через секунду (согласованность в конечном счёте). Здесь запрос ждёт 2,5 с автоматически."),
        req("1.3 Записаться: anna, 3 кг", "POST", "/api/v1/purchases/{{purchase_id}}/participations", "anna", {"quantity": 3}, idem=True,
            tests=status(201)),
        req("1.4 Записаться: petr, 5 кг", "POST", "/api/v1/purchases/{{purchase_id}}/participations", "petr", {"quantity": 5}, idem=True,
            tests=status(201)),
        req("1.5 Прогресс набора", "GET", "/api/v1/purchases/{{purchase_id}}/progress", "ivan",
            tests=status(200) + "\n" + t("Набрано 10.5 кг, минимум достигнут, цена по ступени 1150.00", "    const j = pm.response.json();\n    pm.expect(j.collectedQuantity).to.equal(10.5);\n    pm.expect(j.participantsCount).to.equal(3);\n    pm.expect(j.minVolumeReached).to.equal(true);\n    pm.expect(j.currentUnitPrice.amount).to.equal('1150.00');")),
        req("1.6 Карточка закупки (счётчики пришли по событиям)", "GET", "/api/v1/purchases/{{purchase_id}}", "maria", pre=wait(1200),
            tests=status(200) + "\n" + t("purchase-service получил счётчики из participation-service", "    const j = pm.response.json();\n    pm.expect(j.participantsCount).to.equal(3);\n    pm.expect(j.collectedQuantity).to.equal(10.5);\n    pm.expect(j.status).to.equal('OPEN');")),
        req("1.7 Закрыть набор (запуск саги)", "POST", "/api/v1/purchases/{{purchase_id}}/close-recruitment", "maria", idem=True,
            tests=status(202, "Принято: 202 Accepted") + "\n" + t("Закупка в техническом статусе CLOSING", "    pm.expect(pm.response.json().status).to.equal('CLOSING');"),
            desc="Сага: purchase -> participation (freeze, синхронно) -> событие closing-started -> settlement создаёт начисления -> RECRUITMENT_CLOSED. Смотрите логи сервисов: один requestId проходит через все."),
        req("1.8 Статус после саги", "GET", "/api/v1/purchases/{{purchase_id}}", "maria", pre=wait(2500),
            tests=status(200) + "\n" + t("Сага завершена: RECRUITMENT_CLOSED, цена зафиксирована", "    const j = pm.response.json();\n    pm.expect(j.status).to.equal('RECRUITMENT_CLOSED');\n    pm.expect(j.finalUnitPrice.amount).to.equal('1150.00');")),
        req("1.9 Начисления по закупке (организатор)", "GET", "/api/v1/purchases/{{purchase_id}}/charges", "maria",
            tests=status(200) + "\n" + t("3 предварительных начисления", "    const j = pm.response.json();\n    pm.expect(j.totalElements).to.equal(3);\n    j.items.forEach(function (c) { pm.expect(c.status).to.equal('PRELIMINARY'); });\n    " + MAP_USERS + "\n    j.items.forEach(function (c) { pm.collectionVariables.set('charge_' + names[c.userId], c.id); });")),
        req("1.10 Мои начисления (ivan)", "GET", "/api/v1/users/me/charges", "ivan",
            tests=status(200) + "\n" + t("2.5 кг x 1150.00 = 2875.00", "    const c = pm.response.json().items.find(function (x) { return x.purchaseId === pm.collectionVariables.get('purchase_id'); });\n    pm.expect(c.itemsAmount.amount).to.equal('2875.00');\n    pm.expect(c.deliveryShare.amount).to.equal('0.00');")),
        req("1.11 Отметить оплату до заказа (ожидается отказ)", "POST", "/api/v1/charges/{{charge_ivan}}/mark-paid", "maria", {},
            tests=status(409) + "\n" + t("Код ошибки CHARGE_NOT_FINAL", "    pm.expect(pm.response.json().code).to.equal('CHARGE_NOT_FINAL');")),
        req("1.12 Оформить заказ у поставщика (доставка 600.00)", "POST", "/api/v1/purchases/{{purchase_id}}/order", "maria",
            {"supplierName": "ООО «Зерно и кофе»", "orderNumber": "A-2041", "deliveryCost": {"amount": "600.00", "currency": "RUB"}, "expectedDeliveryDate": "2026-12-20"},
            idem=True, tests=status(200) + "\n" + t("Статус ORDERED", "    pm.expect(pm.response.json().status).to.equal('ORDERED');")),
        req("1.13 Окончательные начисления (доставка распределена)", "GET", "/api/v1/purchases/{{purchase_id}}/charges", "maria", pre=wait(2500),
            tests=status(200) + "\n" + t("Все UNPAID, сумма долей доставки равна 600.00", "    const items = pm.response.json().items;\n    let cents = 0;\n    items.forEach(function (c) { pm.expect(c.status).to.equal('UNPAID'); cents += Math.round(parseFloat(c.deliveryShare.amount) * 100); });\n    pm.expect(cents).to.equal(60000);")),
        req("1.14 Сводка расчётов", "GET", "/api/v1/purchases/{{purchase_id}}/settlement", "maria",
            tests=status(200) + "\n" + t("Итого 12675.00 = 10.5 x 1150 + 600", "    const j = pm.response.json();\n    pm.expect(j.stage).to.equal('FINAL');\n    pm.expect(j.totalAmount.amount).to.equal('12675.00');\n    pm.expect(j.unpaidCount).to.equal(3);")),
        req("1.15 Отметить: товар доставлен", "POST", "/api/v1/purchases/{{purchase_id}}/deliver", "maria",
            tests=status(200) + "\n" + t("Статус DELIVERED", "    pm.expect(pm.response.json().status).to.equal('DELIVERED');")),
        req("1.16 Участники закупки (готовы к выдаче)", "GET", "/api/v1/purchases/{{purchase_id}}/participations", "maria", pre=wait(2500),
            tests=status(200) + "\n" + t("Все READY_FOR_PICKUP", "    const items = pm.response.json().items;\n    items.forEach(function (p) { pm.expect(p.status).to.equal('READY_FOR_PICKUP'); });\n    " + MAP_USERS + "\n    items.forEach(function (p) { pm.collectionVariables.set('participation_' + names[p.userId], p.id); });")),
        req("1.17 Выдача: ivan", "POST", "/api/v1/participations/{{participation_ivan}}/handover", "maria", tests=status(200)),
        req("1.18 Выдача: anna", "POST", "/api/v1/participations/{{participation_anna}}/handover", "maria", tests=status(200)),
        req("1.19 Выдача: petr", "POST", "/api/v1/participations/{{participation_petr}}/handover", "maria", tests=status(200)),
        req("1.20 Оплата: ivan", "POST", "/api/v1/charges/{{charge_ivan}}/mark-paid", "maria", {"note": "СБП"}, tests=status(200) + "\n" + t("PAID", "    pm.expect(pm.response.json().status).to.equal('PAID');")),
        req("1.21 Оплата: anna", "POST", "/api/v1/charges/{{charge_anna}}/mark-paid", "maria", {"note": "Наличные"}, tests=status(200)),
        req("1.22 Оплата: petr", "POST", "/api/v1/charges/{{charge_petr}}/mark-paid", "maria", {}, tests=status(200)),
        req("1.23 Итоговый статус закупки", "GET", "/api/v1/purchases/{{purchase_id}}", "maria", pre=wait(2500),
            tests=status(200) + "\n" + t("Закупка COMPLETED", "    pm.expect(pm.response.json().status).to.equal('COMPLETED');")),
        req("1.24 Письма участника ivan (журнал уведомлений)", "GET", "/api/v1/users/me/notifications", "ivan",
            tests=status(200) + "\n" + t("Письма отправлены (набор закрыт, окончательная сумма, можно забирать)", "    const items = pm.response.json().items;\n    pm.expect(items.length).to.be.above(2);\n    items.forEach(function (n) { pm.expect(n.status).to.equal('SENT'); });"),
            desc="Тексты писем смотрите в логе notification-service (мок SMTP пишет письма в лог)."),
        req("1.25 События брокера: топик purchases", "GET", "/debug/topics/purchases", None, base="{{broker}}", tests=status(200),
            desc="Все события закупки по порядку: purchase.published, closing-started, recruitment-closed, ordered, delivered, completed."),
    ], "Полный путь закупки по всем сервисам. Запросы нужно выполнять по порядку (Runner: Run collection) - переменные purchase_id, charge_*, participation_* заполняются автоматически.")

    chaos = lambda on: req(("2.4 ВКЛЮЧИТЬ сбой" if on else "2.9 ВЫКЛЮЧИТЬ сбой") + " (participation-service не отдаёт список участников)", "POST", "/internal/v1/chaos", None,
                           {"failInternalList": on}, base="{{participation_direct}}", auth="service", tests=status(200),
                           desc="Служебный dev-эндпоинт (CHAOS_ENABLED=1) имитирует недоступность внутреннего метода GET /internal/v1/purchases/{id}/participations.")
    s2 = folder("02. Сценарий: сбой на шаге расчёта и компенсация саги", [
        req("2.1 Создать закупку", "POST", "/api/v1/purchases", "maria", PURCHASE_BODY("Чай улун 500 г"), idem=True, pre=PRE_DEADLINE,
            tests=status(201) + "\n" + t("OPEN", "    pm.collectionVariables.set('purchase_id', pm.response.json().id);")),
        req("2.2 Записаться: ivan, 3 кг", "POST", "/api/v1/purchases/{{purchase_id}}/participations", "ivan", {"quantity": 3}, idem=True, pre=wait(2500), tests=status(201)),
        req("2.3 Записаться: anna, 3 кг", "POST", "/api/v1/purchases/{{purchase_id}}/participations", "anna", {"quantity": 3}, idem=True, tests=status(201)),
        chaos(True),
        req("2.5 Закрыть набор", "POST", "/api/v1/purchases/{{purchase_id}}/close-recruitment", "maria", idem=True, pre=wait(1200),
            tests=status(202) + "\n" + t("freeze прошёл, сага идёт (CLOSING)", "    pm.expect(pm.response.json().status).to.equal('CLOSING');"),
            desc="Сразу видно 202, но дальше settlement-service не сможет получить участников: 4 попытки с растущей паузой, потом charges-failed."),
        req("2.6 Статус закупки: КОМПЕНСАЦИЯ - вернулась в OPEN", "GET", "/api/v1/purchases/{{purchase_id}}", "maria", pre=wait(8000),
            tests=status(200) + "\n" + t("Закупка снова OPEN, цена не зафиксирована", "    const j = pm.response.json();\n    pm.expect(j.status).to.equal('OPEN');\n    pm.expect(j.finalUnitPrice).to.equal(undefined);"),
            desc="Ждёт 8 секунд: пока settlement исчерпает повторы, purchase откатит сагу и participation разморозит участников."),
        req("2.7 Участники разморожены (ACTIVE)", "GET", "/api/v1/purchases/{{purchase_id}}/participations", "maria",
            tests=status(200) + "\n" + t("Все ACTIVE", "    pm.response.json().items.forEach(function (p) { pm.expect(p.status).to.equal('ACTIVE'); });")),
        req("2.8 Начислений нет", "GET", "/api/v1/purchases/{{purchase_id}}/charges", "maria",
            tests=status(200) + "\n" + t("Пусто", "    pm.expect(pm.response.json().totalElements).to.equal(0);")),
        chaos(False),
        req("2.10 Повторно закрыть набор (новый Idempotency-Key)", "POST", "/api/v1/purchases/{{purchase_id}}/close-recruitment", "maria", idem=True, tests=status(202)),
        req("2.11 Статус: теперь сага проходит", "GET", "/api/v1/purchases/{{purchase_id}}", "maria", pre=wait(2500),
            tests=status(200) + "\n" + t("RECRUITMENT_CLOSED", "    pm.expect(pm.response.json().status).to.equal('RECRUITMENT_CLOSED');")),
        req("2.12 События брокера: команда participation.unfreeze", "GET", "/debug/topics/participation-commands", None, base="{{broker}}", tests=status(200),
            desc="Видна команда компенсации participation.unfreeze. Событие purchase.closing-failed - в топике purchases."),
        req("2.13 Письма организатора (в т.ч. «Не удалось закрыть набор»)", "GET", "/api/v1/users/me/notifications", "maria", tests=status(200)),
    ], "Показывает согласованность данных при сбое: после отказа участники разморожены, начислений нет, закупка снова открыта. Подробности - в логах (grep по correlationId).")

    s3 = folder("03. Идемпотентность и обработка ошибок", [
        req("3.1 Создать закупку с фиксированным ключом (1-й вызов)", "POST", "/api/v1/purchases", "maria", PURCHASE_BODY("Орехи кешью 1 кг"), idem=True, key_var="demo_key",
            pre=PRE_DEADLINE + "\npm.collectionVariables.set('demo_key', pm.variables.replaceIn('{{$guid}}'));",
            tests=status(201) + "\n" + t("Запомнили id", "    pm.collectionVariables.set('idem_purchase_id', pm.response.json().id);")),
        req("3.2 Тот же запрос с тем же ключом (2-й вызов)", "POST", "/api/v1/purchases", "maria", PURCHASE_BODY("Орехи кешью 1 кг"), idem=True, key_var="demo_key",
            tests=status(201) + "\n" + t("Вернулась та же закупка, заголовок Idempotent-Replay: true", "    pm.expect(pm.response.json().id).to.equal(pm.collectionVariables.get('idem_purchase_id'));\n    pm.expect(pm.response.headers.get('Idempotent-Replay')).to.equal('true');")),
        req("3.3 Тот же ключ, другое тело - конфликт", "POST", "/api/v1/purchases", "maria", PURCHASE_BODY("Совсем другая закупка"), idem=True, key_var="demo_key",
            tests=status(409) + "\n" + t("IDEMPOTENCY_KEY_REUSED", "    pm.expect(pm.response.json().code).to.equal('IDEMPOTENCY_KEY_REUSED');")),
        req("3.4 Без Idempotency-Key", "POST", "/api/v1/purchases", "maria", PURCHASE_BODY(), pre=PRE_DEADLINE,
            tests=status(400) + "\n" + t("Ошибка в поле заголовка", "    pm.expect(pm.response.json().errors[0].field).to.equal('Idempotency-Key');")),
        req("3.5 Ошибка валидации", "POST", "/api/v1/purchases", "maria", {"title": "ab", "category": "X"}, idem=True,
            tests=status(400) + "\n" + t("Problem Details со списком ошибок по полям", "    const j = pm.response.json();\n    pm.expect(j.code).to.equal('VALIDATION_ERROR');\n    pm.expect(j.errors.length).to.be.above(2);\n    pm.expect(pm.response.headers.get('Content-Type')).to.include('application/problem+json');")),
        req("3.6 Участник пытается создать закупку", "POST", "/api/v1/purchases", "ivan", PURCHASE_BODY(), idem=True, pre=PRE_DEADLINE,
            tests=status(403) + "\n" + t("FORBIDDEN", "    pm.expect(pm.response.json().code).to.equal('FORBIDDEN');")),
        req("3.7 Запрос без токена", "GET", "/api/v1/purchases", None, tests=status(401)),
        req("3.8 Закупка не найдена", "GET", "/api/v1/purchases/00000000-0000-4000-8000-000000000000", "maria", tests=status(404)),
        req("3.9 Количество не кратно шагу (0.5)", "POST", "/api/v1/purchases/{{idem_purchase_id}}/participations", "ivan", {"quantity": 2.3}, idem=True, pre=wait(2500),
            tests=status(400)),
        req("3.10 Записаться (для проверки повтора)", "POST", "/api/v1/purchases/{{idem_purchase_id}}/participations", "ivan", {"quantity": 1}, idem=True, tests=status(201)),
        req("3.11 Повторная запись тем же пользователем", "POST", "/api/v1/purchases/{{idem_purchase_id}}/participations", "ivan", {"quantity": 1}, idem=True,
            tests=status(409) + "\n" + t("PARTICIPATION_EXISTS", "    pm.expect(pm.response.json().code).to.equal('PARTICIPATION_EXISTS');")),
        req("3.12 Закрыть набор при недоборе (набрано 1 кг, минимум 5)", "POST", "/api/v1/purchases/{{idem_purchase_id}}/close-recruitment", "maria", idem=True,
            tests=status(409) + "\n" + t("MIN_VOLUME_NOT_REACHED, закупка осталась открытой", "    pm.expect(pm.response.json().code).to.equal('MIN_VOLUME_NOT_REACHED');")),
        req("3.13 Внутренний эндпоинт через Gateway - недоступен", "GET", "/internal/v1/purchases/{{idem_purchase_id}}", "maria", tests=status(404)),
        req("3.14 Внутренний эндпоинт напрямую с токеном пользователя", "GET", "/internal/v1/purchases/{{idem_purchase_id}}", "maria", base="{{purchase_direct}}",
            tests=status(403)),
        req("3.15 Внутренний эндпоинт напрямую с сервисным токеном", "GET", "/internal/v1/purchases/{{idem_purchase_id}}", None, base="{{purchase_direct}}", auth="service",
            tests=status(200)),
    ], "Идемпотентность по Idempotency-Key, единый формат ошибок (application/problem+json), права доступа.")

    s4 = folder("04. Комментарии (синхронный вызов comment -> purchase)", [
        req("4.1 Добавить комментарий", "POST", "/api/v1/purchases/{{idem_purchase_id}}/comments", "ivan", {"text": "Помол делаете? Мне нужен под турку."}, idem=True,
            tests=status(201) + "\n" + t("Комментарий создан", "    pm.collectionVariables.set('comment_id', pm.response.json().id);")),
        req("4.2 Ответить организатором", "POST", "/api/v1/purchases/{{idem_purchase_id}}/comments", "maria", {"text": "Нет, только зерном.", "parentId": "{{comment_id}}"}, idem=True,
            tests=status(201)),
        req("4.3 Список комментариев (по 1 на странице)", "GET", "/api/v1/purchases/{{idem_purchase_id}}/comments?limit=1", "anna",
            tests=status(200) + "\n" + t("Есть nextCursor", "    pm.expect(pm.response.json().nextCursor).to.be.a('string');\n    pm.collectionVariables.set('cursor', pm.response.json().nextCursor);")),
        req("4.4 Следующая страница по курсору", "GET", "/api/v1/purchases/{{idem_purchase_id}}/comments?limit=1&cursor={{cursor}}", "anna",
            tests=status(200) + "\n" + t("Вторая страница, дальше пусто", "    const j = pm.response.json();\n    pm.expect(j.items.length).to.equal(1);\n    pm.expect(j.nextCursor).to.equal(null);")),
        req("4.5 Изменить свой комментарий", "PATCH", "/api/v1/comments/{{comment_id}}", "ivan", {"text": "Помол делаете? Нужен под турку, 500 г."}, tests=status(200)),
        req("4.6 Удалить чужой комментарий (не организатор)", "DELETE", "/api/v1/comments/{{comment_id}}", "anna", tests=status(403)),
        req("4.7 Удалить комментарий организатором закупки", "DELETE", "/api/v1/comments/{{comment_id}}", "maria", tests=status(204)),
        req("4.8 Комментарий к несуществующей закупке", "POST", "/api/v1/purchases/00000000-0000-4000-8000-000000000000/comments", "ivan", {"text": "Есть кто?"}, idem=True,
            tests=status(404)),
    ], "comment-service при добавлении синхронно вызывает purchase-service (GET /internal/v1/purchases/{id}). Смотрите вызов в логах обоих сервисов.")

    s5 = folder("05. Уведомления, модерация, справочные GET-запросы", [
        req("5.1 Настройки уведомлений (по умолчанию)", "GET", "/api/v1/notification-preferences", "ivan", tests=status(200)),
        req("5.2 Отключить письма организатора", "PUT", "/api/v1/notification-preferences", "maria", {"emailEnabled": True, "participantMessages": True, "organizerMessages": False},
            tests=status(200) + "\n" + t("Сохранено", "    pm.expect(pm.response.json().organizerMessages).to.equal(false);")),
        req("5.3 Включить обратно", "PUT", "/api/v1/notification-preferences", "maria", {"emailEnabled": True, "participantMessages": True, "organizerMessages": True}, tests=status(200)),
        req("5.4 Список закупок", "GET", "/api/v1/purchases?size=5", "ivan", tests=status(200)),
        req("5.5 Список закупок со статусом", "GET", "/api/v1/purchases?status=OPEN&page=0&size=5", "ivan", tests=status(200)),
        req("5.6 Мои закупки (организатор)", "GET", "/api/v1/organizers/me/purchases", "maria", tests=status(200)),
        req("5.7 Мои участия (ivan)", "GET", "/api/v1/users/me/participations", "ivan", tests=status(200)),
        req("5.8 Все закупки для модерации (admin)", "GET", "/api/v1/admin/purchases?size=5", "admin", tests=status(200)),
        req("5.9 Модерация: отменить закупку (admin)", "POST", "/api/v1/admin/purchases/{{idem_purchase_id}}/cancel", "admin", {"comment": "Нарушение правил площадки"},
            tests=status(200) + "\n" + t("CANCELLED, причина MODERATION", "    const j = pm.response.json();\n    pm.expect(j.status).to.equal('CANCELLED');\n    pm.expect(j.cancelReason).to.equal('MODERATION');")),
        req("5.10 Участия отменены вместе с закупкой", "GET", "/api/v1/users/me/participations", "ivan", pre=wait(2500), tests=status(200)),
        req("5.11 Поиск (discovery-service не реализован в ЛР4)", "GET", "/api/v1/discovery/purchases?q=кофе", "ivan",
            tests=status(501, "501: discovery-service будет реализован позже")),
    ])

    collection = {
        "info": {"_postman_id": str(uuid.uuid5(uuid.NAMESPACE_DNS, "group-buying-lab4")), "name": "Совместные покупки - микросервисы (ЛР4)",
                 "description": "Подготовленные GET и POST запросы ко всем сервисам через API Gateway. Порядок: 00 (токены), затем 01 и 02 по порядку (Runner), остальное - в любом порядке.",
                 "schema": "https://schema.getpostman.com/json/collection/v2.1.0/collection.json"},
        "item": [prep, s1, s2, s3, s4, s5],
        "variable": [{"key": k, "value": v} for k, v in VARS.items()],
    }
    env = {"id": str(uuid.uuid5(uuid.NAMESPACE_DNS, "group-buying-lab4-env")), "name": "Локальный запуск (run_local.py)",
           "values": [{"key": k, "value": v, "enabled": True} for k, v in VARS.items() if k in ("gateway", "keycloak", "broker", "purchase_direct", "participation_direct")],
           "_postman_variable_scope": "environment"}
    os.makedirs(os.path.join(ROOT, "postman"), exist_ok=True)
    with open(os.path.join(ROOT, "postman", "group-buying.postman_collection.json"), "w", encoding="utf-8") as f:
        json.dump(collection, f, ensure_ascii=False, indent=2)
    with open(os.path.join(ROOT, "postman", "local.postman_environment.json"), "w", encoding="utf-8") as f:
        json.dump(env, f, ensure_ascii=False, indent=2)
    n = sum(len(x["item"]) for x in collection["item"])
    print(f"Коллекция собрана: {n} запросов в {len(collection['item'])} папках")


if __name__ == "__main__":
    build()
