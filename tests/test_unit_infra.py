"""Unit-тесты инфраструктурных частей: валидатор контракта, Problem Details, JWT, outbox, дедупликация, DLQ."""
import unittest

from services.common.auth import make_token, decode_token
from services.common.contract import Contract
from services.common.db import Database
from services.common.messaging import Messaging, InMemoryBroker
from services.common.problem import ApiError


class ContractValidatorTest(unittest.TestCase):
    c = Contract("purchase-service")

    def test_valid_money(self):
        self.assertEqual(self.c.validate("Money", {"amount": "10.00", "currency": "RUB"}), [])

    def test_money_bad_format(self):
        errs = self.c.validate("Money", {"amount": "10", "currency": "RUB"})
        self.assertEqual(errs[0]["field"], "amount")

    def test_required_and_enum(self):
        errs = self.c.validate("CreatePurchaseRequest", {"title": "ab", "category": "X"})
        fields = {e["field"] for e in errs}
        self.assertIn("unit", fields)
        self.assertIn("category", fields)
        self.assertIn("title", fields)  # minLength 3

    def test_nested_array_path(self):
        errs = self.c.validate("PurchasePage", {"page": 0, "size": 1, "totalElements": 0, "totalPages": 0, "items": [{"id": 5}]})
        self.assertTrue(any(e["field"].startswith("items[0]") for e in errs))

    def test_exclusive_minimum(self):
        self.assertTrue(Contract("participation-service").validate("JoinRequest", {"quantity": 0}))
        self.assertEqual(Contract("participation-service").validate("JoinRequest", {"quantity": 2.5}), [])

    def test_event_const(self):
        errs = self.c.validate("PurchaseCancelledEvent", {"eventId": "x", "eventType": "wrong", "schemaVersion": 1, "occurredAt": "2026-01-01T00:00:00Z",
                                                          "correlationId": "x", "payload": {}})
        self.assertTrue(any(e["field"] == "eventType" for e in errs))


class AuthTest(unittest.TestCase):
    def test_roundtrip(self):
        t = make_token("s", "user-1", ["ORGANIZER"], name="maria")
        p = decode_token("s", t)
        self.assertEqual((p.user_id, p.name, p.roles), ("user-1", "maria", ["ORGANIZER"]))

    def test_wrong_secret_rejected(self):
        with self.assertRaises(ApiError) as cm:
            decode_token("other", make_token("s", "u", []))
        self.assertEqual(cm.exception.status, 401)

    def test_expired_rejected(self):
        with self.assertRaises(ApiError) as cm:
            decode_token("s", make_token("s", "u", [], ttl=-10))
        self.assertEqual(cm.exception.status, 401)


class MessagingTest(unittest.TestCase):
    def setUp(self):
        self.broker = InMemoryBroker()
        self.pub_db, self.sub_db = Database(), Database()
        self.received = []
        self.pub = Messaging("pub", self.pub_db, self.broker, [], {})
        self.sub = Messaging("sub", self.sub_db, self.broker, ["t"], {"x.happened": lambda m: self.received.append(m["payload"])})

    def test_outbox_is_published_once(self):
        with self.pub_db.tx():
            self.pub.emit("t", "k1", "x.happened", {"n": 1})
        self.assertEqual(self.broker.log("t"), [])        # пока только в outbox
        self.assertEqual(self.pub.flush(), 1)
        self.assertEqual(self.pub.flush(), 0)              # повторно не публикуется
        self.assertEqual(self.broker.log("t")[0]["message"]["eventType"], "x.happened")

    def test_rollback_drops_event(self):
        with self.assertRaises(RuntimeError):
            with self.pub_db.tx():
                self.pub.emit("t", "k", "x.happened", {"n": 1})
                raise RuntimeError("откат")
        self.assertEqual(self.pub.flush(), 0)

    def test_duplicate_delivery_processed_once(self):
        with self.pub_db.tx():
            self.pub.emit("t", "k", "x.happened", {"n": 1})
        self.pub.flush()
        msg = self.broker.log("t")[0]["message"]
        self.broker.publish("t", "k", msg)                 # брокер доставил то же сообщение второй раз
        self.sub.poll_once()
        self.assertEqual(self.received, [{"n": 1}])

    def test_failed_handler_goes_to_dlq_after_three_attempts(self):
        calls = []
        def bad(m):
            calls.append(1)
            raise ValueError("не получилось")
        sub = Messaging("sub2", Database(), self.broker, ["t"], {"x.happened": bad}, max_attempts=3)
        with self.pub_db.tx():
            self.pub.emit("t", "k", "x.happened", {"n": 1})
        self.pub.flush()
        sub.poll_once()
        self.assertEqual(len(calls), 3)
        dlq = self.broker.log("t.dlq")
        self.assertEqual(len(dlq), 1)
        self.assertEqual(dlq[0]["message"]["attempts"], 3)
        sub.poll_once()                                    # оффсет сдвинут, зацикливания нет
        self.assertEqual(len(calls), 3)

    def test_broker_down_keeps_event_in_outbox(self):
        class Down:
            def publish(self, *a, **k):
                raise ConnectionError("нет связи")
        m = Messaging("p", Database(), Down(), [], {})
        with m.db.tx():
            m.emit("t", "k", "x.happened", {})
        self.assertEqual(m.flush(), 0)
        self.assertEqual(m.db.one("SELECT COUNT(*) AS c FROM outbox WHERE published=0")["c"], 1)


if __name__ == "__main__":
    unittest.main()
