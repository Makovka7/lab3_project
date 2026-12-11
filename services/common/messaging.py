"""Обмен сообщениями: брокер (мок Kafka), transactional outbox, потребитель с дедупликацией и dead letter queue.

Семантика как у Kafka: топики, ключ партиции, группы потребителей, оффсеты. Сообщение доставляется минимум один раз;
оффсет фиксируется только после обработки; сообщение, которое не удалось обработать за max_attempts попыток,
уходит в топик <topic>.dlq.
"""
import json
import logging
import threading
import time
import uuid
from datetime import datetime, timezone

import requests

from .logging_setup import request_id_var


class InMemoryBroker:
    """Брокер в памяти процесса. Используется самим мок-брокером и в тестах."""
    def __init__(self):
        self.topics = {}
        self.offsets = {}
        self.lock = threading.RLock()

    def publish(self, topic, key, message) -> int:
        with self.lock:
            log = self.topics.setdefault(topic, [])
            log.append({"key": key, "message": message})
            return len(log) - 1

    def fetch(self, topic, group, max_records=50):
        with self.lock:
            start = self.offsets.get((topic, group), 0)
            log = self.topics.get(topic, [])
            return [(i, log[i]["message"]) for i in range(start, min(len(log), start + max_records))]

    def commit(self, topic, group, next_offset):
        with self.lock:
            self.offsets[(topic, group)] = max(next_offset, self.offsets.get((topic, group), 0))

    def log(self, topic):
        with self.lock:
            return list(self.topics.get(topic, []))


class HttpBroker:
    """Клиент мок-брокера по HTTP (mocks/broker_mock)."""
    def __init__(self, base_url, timeout=2.0):
        self.base, self.timeout = base_url.rstrip("/"), timeout

    def publish(self, topic, key, message):
        r = requests.post(f"{self.base}/topics/{topic}/messages", json={"key": key, "message": message}, timeout=self.timeout)
        r.raise_for_status()
        return r.json()["offset"]

    def fetch(self, topic, group, max_records=50):
        r = requests.get(f"{self.base}/topics/{topic}/messages", params={"group": group, "max": max_records}, timeout=self.timeout)
        r.raise_for_status()
        return [(m["offset"], m["message"]) for m in r.json()["records"]]

    def commit(self, topic, group, next_offset):
        r = requests.post(f"{self.base}/topics/{topic}/commit", json={"group": group, "offset": next_offset}, timeout=self.timeout)
        r.raise_for_status()


SCHEMA = """
CREATE TABLE IF NOT EXISTS outbox (
  id INTEGER PRIMARY KEY AUTOINCREMENT, topic TEXT NOT NULL, msg_key TEXT NOT NULL, body TEXT NOT NULL,
  created_at TEXT NOT NULL, published INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS processed_events (
  event_id TEXT NOT NULL, consumer TEXT NOT NULL, processed_at TEXT NOT NULL, PRIMARY KEY (event_id, consumer)
);
"""


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Messaging:
    def __init__(self, service, db, broker, topics, handlers, max_attempts=3, retry_backoff=0.0):
        self.service, self.db, self.broker = service, db, broker
        self.topics, self.handlers = list(topics), handlers
        self.max_attempts, self.retry_backoff = max_attempts, retry_backoff
        self.log = logging.getLogger(f"{service}.messaging")
        self._stop = threading.Event()
        self._threads = []
        db.init(SCHEMA)

    # ---- публикация (transactional outbox) ----
    def emit(self, topic, key, event_type, payload, correlation_id=None) -> str:
        """Записывает событие в outbox. Вызывать внутри db.tx() вместе с изменением данных."""
        event_id = str(uuid.uuid4())
        current = request_id_var.get()
        corr = correlation_id or (current if current != "-" else str(uuid.uuid4()))
        envelope = {"eventId": event_id, "eventType": event_type, "schemaVersion": 1, "occurredAt": _now(),
                    "correlationId": corr, "payload": payload}
        self.db.execute("INSERT INTO outbox(topic, msg_key, body, created_at) VALUES (?,?,?,?)",
                        (topic, str(key), json.dumps(envelope, ensure_ascii=False), _now()))
        self.log.info("В outbox записано событие %s (eventId=%s, topic=%s, key=%s)", event_type, event_id, topic, key)
        return event_id

    def flush(self) -> int:
        """Переносит неопубликованные записи outbox в брокер. При недоступности брокера остановится и повторит позже."""
        rows = self.db.query("SELECT * FROM outbox WHERE published=0 ORDER BY id LIMIT 100")
        sent = 0
        for row in rows:
            try:
                self.broker.publish(row["topic"], row["msg_key"], json.loads(row["body"]))
            except Exception as e:  # брокер недоступен - событие остаётся в outbox
                self.log.warning("Брокер недоступен, публикация отложена (%s)", e)
                break
            self.db.execute("UPDATE outbox SET published=1 WHERE id=?", (row["id"],))
            sent += 1
            self.log.info("Опубликовано событие %s в топик %s", json.loads(row["body"])["eventType"], row["topic"])
        return sent

    # ---- потребление ----
    def poll_once(self) -> int:
        handled = 0
        for topic in self.topics:
            try:
                records = self.broker.fetch(topic, self.service)
            except Exception as e:
                self.log.warning("Не удалось прочитать топик %s (%s)", topic, e)
                continue
            for offset, msg in records:
                self._process(topic, msg)
                self.broker.commit(topic, self.service, offset + 1)
                handled += 1
        return handled

    def _process(self, topic, msg):
        event_id, etype = msg.get("eventId"), msg.get("eventType")
        handler = self.handlers.get(etype)
        if handler is None:
            return
        token = request_id_var.set(str(msg.get("correlationId", "-")))
        try:
            if self.db.one("SELECT 1 AS x FROM processed_events WHERE event_id=? AND consumer=?", (event_id, self.service)):
                self.log.info("Событие %s (eventId=%s) уже обработано, пропуск", etype, event_id)
                return
            last_error = None
            for attempt in range(1, self.max_attempts + 1):
                try:
                    self.log.info("Обработка события %s (eventId=%s), попытка %s", etype, event_id, attempt)
                    handler(msg)
                    self.db.execute("INSERT OR IGNORE INTO processed_events(event_id, consumer, processed_at) VALUES (?,?,?)",
                                    (event_id, self.service, _now()))
                    return
                except Exception as e:
                    last_error = e
                    self.log.warning("Ошибка обработки %s (попытка %s из %s): %s", etype, attempt, self.max_attempts, e)
                    if self.retry_backoff and attempt < self.max_attempts:
                        time.sleep(self.retry_backoff * 2 ** (attempt - 1))
            self.log.error("Событие %s (eventId=%s) не обработано, отправляю в %s.dlq", etype, event_id, topic)
            try:
                self.broker.publish(topic + ".dlq", str(event_id), {"original": msg, "error": str(last_error), "attempts": self.max_attempts,
                                                                    "consumer": self.service, "failedAt": _now()})
            except Exception as e:
                self.log.error("Не удалось записать в DLQ: %s", e)
        finally:
            request_id_var.reset(token)

    # ---- фоновые потоки ----
    def start(self, interval=0.1):
        def loop(fn, name):
            while not self._stop.is_set():
                try:
                    fn()
                except Exception:
                    self.log.exception("Ошибка фонового цикла %s", name)
                self._stop.wait(interval)
        for fn, name in ((self.flush, "outbox-relay"), (self.poll_once, "consumer")):
            t = threading.Thread(target=loop, args=(fn, name), daemon=True, name=f"{self.service}-{name}")
            t.start()
            self._threads.append(t)
        self.log.info("Запущены фоновые потоки: outbox-relay и consumer (топики: %s)", ", ".join(self.topics) or "нет")

    def stop(self):
        self._stop.set()
