# Демонстрационные сценарии (лабораторная работа №4)

Все сценарии выполнены на запущенной системе (`python scripts/run_local.py --fresh`): восемь отдельных процессов общаются между собой по HTTP, события идут через мок-брокер. Цифры и фрагменты логов ниже взяты из реального прогона.

## 1. Что реальное, а что мок

| Взаимодействие | Как реализовано в этих сценариях |
| --- | --- |
| Клиент → API Gateway → сервисы | **реальное**: Gateway (`services/gateway`) проверяет JWT, ограничивает частоту, маршрутизирует по префиксам, закрывает `/internal/**` |
| purchase-service → participation-service (`POST /internal/v1/purchases/{id}/freeze`) | **реальный** HTTP-вызов между процессами, с сервисным токеном, таймаутом и повторами |
| settlement-service → participation-service (`GET /internal/v1/purchases/{id}/participations`) | **реальный** HTTP-вызов |
| comment-service → purchase-service (`GET /internal/v1/purchases/{id}`) | **реальный** HTTP-вызов |
| События между сервисами (`purchases`, `participations`, `settlements`, `participation-commands`) | **мок Kafka** (`mocks/broker_mock`): отдельный процесс с топиками, группами потребителей и оффсетами; сами сервисы работают с ним так же, как с настоящим брокером (outbox, оффсет после обработки, DLQ) |
| notification-service → Keycloak Admin API (email получателя) | **мок Keycloak** (`mocks/keycloak_mock`) |
| Токены (JWT) | **мок Keycloak**, подпись HS256 общим секретом вместо RS256 и JWKS |
| notification-service → SMTP | **мок**: письмо печатается в лог и записывается в журнал уведомлений |
| Кэш контактов (Redis в проекте) | словарь в памяти notification-service |
| Хранилища (PostgreSQL, MongoDB в проекте) | SQLite: у каждого сервиса свой файл `data/<сервис>.db` |
| discovery-service | **не реализован** в этой работе; Gateway отвечает `501` на `/api/v1/discovery/**` |

В автотестах те же сервисы запускаются в одном процессе: HTTP-вызовы между ними идут напрямую в Flask-приложения, брокер находится в памяти (см. раздел 5).

## 2. Как воспроизвести

1. Запустить систему: `python scripts/run_local.py --fresh`.
2. Любым из способов:
   - **Postman**: импортировать `postman/group-buying.postman_collection.json` и `postman/local.postman_environment.json`, выбрать окружение, запустить папку `00` целиком, затем папки `01` и `02` через Runner (Run collection) по порядку. Задержки на ожидание событий уже встроены в pre-request скрипты;
   - **скрипт**: `python scripts/demo.py` (те же два сценария, итог `ВСЕ ПРОВЕРКИ ПРОЙДЕНЫ`);
   - **без Postman**: `node postman/run_without_postman.js` (все 82 запроса коллекции с их проверками).
3. Логи: консоль `run_local.py` и файлы `logs/<сервис>.log`.

Тестовые пользователи (пароль у всех `password`): `maria` (организатор), `ivan`, `anna`, `petr` (участники), `admin`.

## 3. Сценарий 1. Успешный: от создания закупки до завершения

Закупка «Кофе в зёрнах», шаг 0,5 кг, минимум 5 кг, оптовая цена 1250.00, со ступени 10 кг цена 1150.00. Участники записываются на 2,5 + 3 + 5 кг.

| Шаг | Запрос (через Gateway) | Что происходит | Ожидаемый результат |
| --- | --- | --- | --- |
| 1 | `POST /api/v1/purchases` (maria, Idempotency-Key) | purchase-service создаёт закупку `OPEN`, пишет событие `purchase.published` в outbox | `201`; participation, settlement получают копию данных закупки |
| 2 | `POST /api/v1/purchases/{id}/participations` ×3 (ivan, anna, petr) | participation-service проверяет шаг, лимит, дубликаты, считает счётчики, публикует `participation.changed` | `201`, у ivan `estimatedAmount` 3125.00; через доли секунды у закупки `collectedQuantity` = 10.5 |
| 3 | `GET /api/v1/purchases/{id}/progress` | прогресс из participation-service | 10.5 кг, 3 участника, минимум достигнут, цена **1150.00** (ступень), письмо организатору «Минимум набран» |
| 4 | `POST /api/v1/purchases/{id}/close-recruitment` (maria) | **сага**: `OPEN → CLOSING`, синхронный `freeze` участников, фиксация цены, событие `purchase.closing-started` | `202`, статус `CLOSING` |
| 5 | (фон) | settlement-service получает событие, синхронно запрашивает участников, создаёт 3 начисления `PRELIMINARY` и события `charges-created`, `charge-issued`; purchase-service получает `charges-created` | через ~0,3 с статус `RECRUITMENT_CLOSED`; участникам и организатору уходят письма |
| 6 | `POST /api/v1/charges/{id}/mark-paid` до заказа | сумма ещё предварительная | `409 CHARGE_NOT_FINAL` |
| 7 | `POST /api/v1/purchases/{id}/order` (доставка 600.00) | `ORDERED`, событие `purchase.ordered` → settlement распределяет доставку, начисления становятся `UNPAID` | `200`; доли доставки 285.71 + 171.43 + 142.86 = **600.00** |
| 8 | `GET /api/v1/purchases/{id}/settlement` | сводка расчётов | итого **12675.00** = 10,5 × 1150 + 600 |
| 9 | `POST /api/v1/purchases/{id}/deliver` | `DELIVERED`, участия → `READY_FOR_PICKUP`, письма «можно забирать» | `200` |
| 10 | `POST /api/v1/participations/{id}/handover` ×3, `POST /api/v1/charges/{id}/mark-paid` ×3 | события `participation.all-handed-over` и `settlement.all-paid` | `200` ×6 |
| 11 | `GET /api/v1/purchases/{id}` | purchase-service получил оба события | статус **`COMPLETED`**, организатору письмо о завершении |

Итоговые начисления (из реального прогона):

| Участник | Количество, кг | За товар | Доставка | К оплате |
| --- | --- | --- | --- | --- |
| ivan | 2.5 | 2875.00 | 142.86 | 3017.86 |
| anna | 3 | 3450.00 | 171.43 | 3621.43 |
| petr | 5 | 5750.00 | 285.71 | 6035.71 |
| Итого | 10.5 | 12075.00 | 600.00 | 12675.00 |

Фрагмент логов саги закрытия набора (один и тот же `sagaId` виден в трёх сервисах):

```
06:52:35,142 INFO [purchase-service]      Сага ed923a10-…: закупка 4f771f4e-… OPEN -> CLOSING (инициатор: MANUAL)
06:52:35,144 INFO [purchase-service]      Сага ed923a10-…: шаг 1 - фиксация участников (freeze) в participation-service
06:52:35,147 INFO [participation-service] Закупка 4f771f4e-…: участия зафиксированы (3 шт.), блокировка включена, сага ed923a10-…
06:52:35,151 INFO [purchase-service]      Сага ed923a10-…: участники зафиксированы (10.5 шт., 3 чел.), цена за единицу 1150.00; шаг 2 - расчёт начислений
06:52:35,311 INFO [settlement-service]    Сага ed923a10-…: шаг 2 - расчёт начислений, запрашиваю участников у participation-service
06:52:35,322 INFO [settlement-service]    Сага ed923a10-…: создано начислений: 3 (предварительные), общая сумма 12075.00
06:52:35,410 INFO [purchase-service]      Сага ed923a10-…: ЗАВЕРШЕНА, закупка 4f771f4e-… -> RECRUITMENT_CLOSED
06:52:35,462 INFO [notification-service]  ПИСЬМО отправлено: кому=maria@example.com тема=«Набор закрыт: «Кофе (успех)»»
```

## 4. Сценарий 2. Сбой на шаге расчёта и компенсация

Участвуют те же три сервиса. Сбой имитируется dev-эндпоинтом `POST /internal/v1/chaos` (включается переменной `CHAOS_ENABLED=1`): participation-service начинает отвечать `503` на внутренний запрос списка участников. Это та же ситуация, что и недоступность сервиса, только управляемая.

| Шаг | Что происходит | Ожидаемый результат |
| --- | --- | --- |
| 1 | Создана закупка «Чай», ivan и anna записались на 3 + 3 кг (минимум 5 набран) | закупка `OPEN` |
| 2 | Включён сбой: `POST http://127.0.0.1:8082/internal/v1/chaos {"failInternalList": true}` с токеном сервисного аккаунта | `200` |
| 3 | `POST /api/v1/purchases/{id}/close-recruitment` | `202`, `freeze` успешен, участия `FROZEN`, ушло `purchase.closing-started` |
| 4 | settlement-service пытается получить участников: 4 попытки с паузами 0,3, 0,6 и 1,2 с | все ответы `503` |
| 5 | settlement-service откатывает транзакцию (начислений нет) и публикует `settlement.charges-failed` | событие в топике `settlements` |
| 6 | **Компенсация** в purchase-service: сага `FAILED`, статус `CLOSING → OPEN`, команда `participation.unfreeze`, событие `purchase.closing-failed` | `GET /api/v1/purchases/{id}` → `OPEN`, без `finalUnitPrice` |
| 7 | participation-service выполняет команду: `FROZEN → ACTIVE`, блокировка снята | `GET .../participations` → все `ACTIVE`; запись и изменение снова работают |
| 8 | settlement-service получает `purchase.closing-failed` и запоминает сагу как отменённую (запоздавшее `closing-started` будет проигнорировано); notification-service отправляет организатору письмо «Не удалось закрыть набор» | начислений нет; письмо в журнале maria |
| 9 | Сбой выключен, организатор повторяет закрытие с новым Idempotency-Key | `202`, затем `RECRUITMENT_CLOSED`: система восстановилась |

Фрагмент логов (реальный прогон):

```
06:52:38,353 INFO    [purchase-service]      Сага 4e230e3d-…: закупка 81f49da7-… OPEN -> CLOSING (инициатор: MANUAL)
06:52:38,357 INFO    [participation-service] Закупка 81f49da7-…: участия зафиксированы (2 шт.), блокировка включена
06:52:38,546 INFO    [settlement-service]    Сага 4e230e3d-…: шаг 2 - расчёт начислений, запрашиваю участников у participation-service
06:52:40,661 ERROR   [settlement-service]    Сага 4e230e3d-…: расчёт невозможен (PARTICIPATION_UNAVAILABLE): participation-service недоступен: HTTP 503. Начисления не создаются, публикую charges-failed
06:52:40,750 ERROR   [purchase-service]      settlement-service сообщил об ошибке расчёта по саге 4e230e3d-…: PARTICIPATION_UNAVAILABLE
06:52:40,754 ERROR   [purchase-service]      Сага 4e230e3d-…: КОМПЕНСАЦИЯ (SETTLEMENT_FAILED): закупка 81f49da7-… возвращена в OPEN, отправлена команда participation.unfreeze
06:52:40,853 WARNING [participation-service] КОМПЕНСАЦИЯ: закупка 81f49da7-… разморожена (2 участий снова ACTIVE), сага 4e230e3d-…
06:52:40,865 INFO    [notification-service]  ПИСЬМО отправлено: кому=maria@example.com тема=«Не удалось закрыть набор»
06:52:40,878 WARNING [settlement-service]    КОМПЕНСАЦИЯ: сага 4e230e3d-… отменена, аннулировано начислений: 0
```

## 5. Другие проверенные сбои (автотесты)

Эти ситуации воспроизвести в Postman сложнее, поэтому они проверены интеграционными тестами (`python -m unittest discover -s tests`), где сервисы работают в одном процессе, а недоступность задаётся тестовым стендом.

| Ситуация | Ожидаемое поведение | Тест |
| --- | --- | --- |
| participation-service недоступен в момент `freeze` | `503 DEPENDENCY_UNAVAILABLE`, статус остался `OPEN`, участия `ACTIVE`; после восстановления закрытие проходит | `test_participation_down_during_freeze` |
| Набрано меньше минимума, ручное закрытие | `409 MIN_VOLUME_NOT_REACHED`, блокировки нет, запись продолжает работать | `test_min_volume_not_reached_manual` |
| Срок набора истёк, минимум не набран | закупка `CANCELLED` (`MIN_VOLUME_NOT_REACHED`), участия отменены, участникам письма | `test_deadline_without_min_volume_cancels_purchase` |
| Срок набора истёк, минимум набран | закрытие запускается автоматически | `test_deadline_with_min_volume_closes_automatically` |
| settlement-service молчит | `closing-started` повторяется 3 раза, затем компенсация `SETTLEMENT_TIMEOUT` | `test_settlement_silent_then_republish_then_timeout_compensation` |
| Начисления созданы, но сага уже откатилась | начисления аннулируются по `purchase.closing-failed`, статус закупки не меняется | `test_late_charges_created_after_compensation_are_voided` |
| purchase-service «упал» между `CLOSING` и `freeze` | фоновая проверка находит зависшую сагу и продолжает | `test_saga_recovery_after_crash_before_freeze` |
| Дубль `closing-started` | начисления создаются один раз | `test_duplicate_closing_started_creates_charges_once` |
| Повторный `freeze` с тем же `sagaId` | возвращается тот же результат | `test_freeze_is_idempotent_by_saga` |
| Отмена закупки после закрытия набора | начисления `VOIDED`, участия `CANCELLED` | `test_cancel_after_closing_voids_charges_and_participations` |
| Keycloak недоступен при отправке письма | сообщение после 3 попыток в `purchases.dlq`, закупка не пострадала | `test_keycloak_down_message_goes_to_dlq_and_business_flow_is_unaffected` |
| SMTP недоступен | уведомление `FAILED` после 3 попыток, закупка не пострадала | `test_smtp_down_marks_notification_failed_after_three_attempts` |
| Повтор запроса с тем же Idempotency-Key | возвращается первый результат (`Idempotent-Replay: true`); с другим телом - `409 IDEMPOTENCY_KEY_REUSED` | `IdempotencyTest` |

## 6. Идемпотентность: что показано в Postman (папка 03)

| Запрос | Результат |
| --- | --- |
| `POST /api/v1/purchases` дважды с одним ключом и одним телом | оба `201`, один и тот же `id`, во втором ответе заголовок `Idempotent-Replay: true`; закупка создана одна |
| тот же ключ, другое тело | `409 IDEMPOTENCY_KEY_REUSED` |
| без заголовка `Idempotency-Key` | `400 VALIDATION_ERROR`, ошибка в поле `Idempotency-Key` |
| повтор `close-recruitment` с тем же ключом | тот же ответ, сага запущена один раз |
