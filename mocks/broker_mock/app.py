"""Мок Apache Kafka: отдельный HTTP-процесс с топиками, ключами, группами потребителей и оффсетами.

Сервисы подключаются к нему клиентом HttpBroker (services/common/messaging.py). Семантика совпадает с Kafka в нужной части:
сообщения хранятся в журнале, потребитель читает с последнего зафиксированного оффсета своей группы (at-least-once),
оффсет фиксируется после обработки. Для демонстрации есть отладочные эндпоинты /debug/*.
"""
import logging

from flask import Flask, jsonify, request

from services.common.config import Settings
from services.common.logging_setup import setup_logging
from services.common.messaging import InMemoryBroker

SERVICE = "broker-mock"


def create_app(overrides=None):
    settings = Settings(overrides)
    setup_logging(SERVICE, settings["LOG_LEVEL"], settings["LOG_DIR"])
    log = logging.getLogger(SERVICE)
    app = Flask(SERVICE)
    app.json.ensure_ascii = False
    app.json.sort_keys = False
    broker = InMemoryBroker()
    app.broker = broker

    @app.post("/topics/<topic>/messages")
    def publish(topic):
        body = request.get_json(force=True)
        offset = broker.publish(topic, body["key"], body["message"])
        m = body["message"]
        log.info("publish %s offset=%s key=%s type=%s eventId=%s", topic, offset, body["key"], m.get("eventType", "?"), str(m.get("eventId", ""))[:8])
        return jsonify({"offset": offset})

    @app.get("/topics/<topic>/messages")
    def fetch(topic):
        group = request.args["group"]
        records = broker.fetch(topic, group, int(request.args.get("max", 50)))
        return jsonify({"records": [{"offset": o, "message": m} for o, m in records]})

    @app.post("/topics/<topic>/commit")
    def commit(topic):
        body = request.get_json(force=True)
        broker.commit(topic, body["group"], int(body["offset"]))
        return jsonify({"ok": True})

    @app.get("/debug/topics")
    def topics():
        return jsonify({t: {"messages": len(msgs), "offsets": {g: o for (tt, g), o in broker.offsets.items() if tt == t}} for t, msgs in broker.topics.items()})

    @app.get("/debug/topics/<topic>")
    def topic_log(topic):
        items = [{"offset": i, "key": e["key"], "eventType": e["message"].get("eventType"), "eventId": e["message"].get("eventId"),
                  "correlationId": e["message"].get("correlationId"), "payload": e["message"].get("payload", e["message"])}
                 for i, e in enumerate(broker.log(topic))]
        return jsonify({"topic": topic, "count": len(items), "messages": items})

    @app.get("/health")
    def health():
        return jsonify({"status": "UP", "service": SERVICE})

    return app


if __name__ == "__main__":
    import os
    create_app().run(host="0.0.0.0", port=int(os.environ.get("PORT", 9099)), threaded=True, use_reloader=False)
