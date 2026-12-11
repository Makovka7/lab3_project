"""Сквозной сценарий (happy path): создание закупки -> запись -> закрытие набора (сага) -> заказ -> доставка -> выдача и оплата -> завершение.
Проверяются взаимодействия трёх сервисов, письма и соответствие всех ответов и событий OpenAPI-контрактам."""
import unittest
from decimal import Decimal

from services.common.contract import Contract, load_spec
from tests.harness import Harness, iso_in


def all_event_schemas():
    m = {}
    for f in ("purchase-service", "participation-service", "settlement-service"):
        for x in load_spec(f).get("x-async-messages", []):
            m[x["eventType"]] = (f, x["schema"]["$ref"].split("/")[-1])
    return m


class HappyPathTest(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.p = self.h.create_purchase()
        self.pid = self.p["id"]
        for user, q in (("ivan", 2.5), ("anna", 3), ("petr", 5)):
            r = self.h.join(self.pid, user, q)
            self.assertEqual(r.status_code, 201, r.get_json())

    def charges(self, user="maria", **params):
        return self.h.call("settlement", "GET", f"/api/v1/purchases/{self.pid}/charges", user, params=params).get_json()["items"]

    def close(self):
        r = self.h.call("purchase", "POST", f"/api/v1/purchases/{self.pid}/close-recruitment", "maria", headers=self.h.new_key())
        self.assertEqual(r.status_code, 202, r.get_json())
        return r

    def test_progress_and_counters(self):
        prog = self.h.call("participation", "GET", f"/api/v1/purchases/{self.pid}/progress", "ivan").get_json()
        self.assertEqual((prog["collectedQuantity"], prog["participantsCount"], prog["minVolumeReached"]), (10.5, 3, True))
        self.assertEqual(prog["currentUnitPrice"]["amount"], "1150.00")  # ступень цены с 10 кг
        card = self.h.purchase(self.pid)
        self.assertEqual((card["collectedQuantity"], card["participantsCount"]), (10.5, 3))   # копия счётчиков по событию
        self.assertEqual(self.h.events("purchases").count("purchase.min-volume-reached"), 1)  # ровно одно событие

    def test_full_lifecycle(self):
        h, pid = self.h, self.pid
        # --- закрытие набора: сага purchase + participation + settlement ---
        r = self.close()
        self.assertEqual(r.get_json()["status"], "CLOSING")          # сразу после 202 сага ещё идёт
        h.pump()
        card = h.purchase(pid)
        self.assertEqual(card["status"], "RECRUITMENT_CLOSED")
        self.assertEqual(card["finalUnitPrice"]["amount"], "1150.00")
        self.assertIn(("purchase", "POST", f"/internal/v1/purchases/{pid}/freeze", 200), h.calls)
        self.assertIn(("settlement", "GET", f"/internal/v1/purchases/{pid}/participations", 200), h.calls)
        charges = {c["userId"]: c for c in self.charges()}
        self.assertEqual(len(charges), 3)
        ivan = charges[h.uid("ivan")]
        self.assertEqual((ivan["status"], ivan["itemsAmount"]["amount"], ivan["totalAmount"]["amount"]), ("PRELIMINARY", "2875.00", "2875.00"))
        # участие заморожено, изменить нельзя
        mine = h.call("participation", "GET", "/api/v1/users/me/participations", "ivan").get_json()["items"][0]
        self.assertEqual(mine["status"], "FROZEN")
        locked = h.call("participation", "PATCH", f"/api/v1/participations/{mine['id']}", "ivan", {"quantity": 1})
        self.assertEqual((locked.status_code, locked.get_json()["code"]), (409, "PURCHASE_LOCKED"))
        # оплату предварительного начисления отметить нельзя
        early = h.call("settlement", "POST", f"/api/v1/charges/{ivan['id']}/mark-paid", "maria", json={})
        self.assertEqual((early.status_code, early.get_json()["code"]), (409, "CHARGE_NOT_FINAL"))

        # --- заказ у поставщика: доставка делится пропорционально ---
        order = h.call("purchase", "POST", f"/api/v1/purchases/{pid}/order", "maria",
                       {"supplierName": "ООО «Зерно и кофе»", "deliveryCost": {"amount": "600.00", "currency": "RUB"}}, h.new_key())
        self.assertEqual(order.status_code, 200)
        h.pump()
        final = self.charges()
        self.assertTrue(all(c["status"] == "UNPAID" for c in final))
        self.assertEqual(sum(Decimal(c["deliveryShare"]["amount"]) for c in final), Decimal("600.00"))
        summary = h.call("settlement", "GET", f"/api/v1/purchases/{pid}/settlement", "maria").get_json()
        self.assertEqual((summary["stage"], summary["totalAmount"]["amount"]), ("FINAL", "12675.00"))  # 10.5 x 1150 + 600

        # --- доставка, выдача, оплата, завершение ---
        self.assertEqual(h.call("purchase", "POST", f"/api/v1/purchases/{pid}/deliver", "maria").status_code, 200)
        h.pump()
        ready = h.call("participation", "GET", f"/api/v1/purchases/{pid}/participations", "maria").get_json()["items"]
        self.assertTrue(all(p["status"] == "READY_FOR_PICKUP" for p in ready))
        for p in ready:
            self.assertEqual(h.call("participation", "POST", f"/api/v1/participations/{p['id']}/handover", "maria").status_code, 200)
        for c in final:
            self.assertEqual(h.call("settlement", "POST", f"/api/v1/charges/{c['id']}/mark-paid", "maria", json={"note": "СБП"}).status_code, 200)
        h.pump()
        self.assertEqual(h.purchase(pid)["status"], "COMPLETED")
        self.assertEqual(h.events("purchases")[-1], "purchase.completed")

        # --- письма ---
        subjects = [m["subject"] for m in h.apps["notification"].smtp.sent]
        self.assertEqual(sum("ваша сумма" in s for s in subjects), 3)      # набор закрыт, предварительная сумма
        self.assertEqual(sum("Окончательная сумма" in s for s in subjects), 3)
        self.assertEqual(sum("Можно забирать" in s for s in subjects), 3)
        self.assertTrue(any("Минимум набран" in s for s in subjects) and any("Закупка завершена" in s for s in subjects))
        journal = h.call("notification", "GET", "/api/v1/users/me/notifications", "ivan").get_json()
        self.assertEqual({n["status"] for n in journal["items"]}, {"SENT"})

    def test_all_events_and_responses_match_openapi_contracts(self):
        h, pid = self.h, self.pid
        self.close(); h.pump()
        h.call("purchase", "POST", f"/api/v1/purchases/{pid}/order", "maria",
               {"supplierName": "Поставщик", "deliveryCost": {"amount": "600.00", "currency": "RUB"}}, h.new_key()); h.pump()
        h.call("purchase", "POST", f"/api/v1/purchases/{pid}/deliver", "maria"); h.pump()
        schemas = all_event_schemas()
        seen = set()
        for topic in ("purchases", "participations", "settlements", "participation-commands"):
            for entry in h.broker.log(topic):
                msg = entry["message"]
                f, name = schemas[msg["eventType"]]
                self.assertEqual(Contract(f).validate(name, msg), [], f"{msg['eventType']}: {msg}")
                seen.add(msg["eventType"])
        for must in ("purchase.published", "purchase.closing-started", "purchase.recruitment-closed", "purchase.ordered", "purchase.delivered",
                     "participation.changed", "participation.pickup-ready", "settlement.charges-created", "settlement.charge-issued", "settlement.charge-finalized"):
            self.assertIn(must, seen)
        checks = [
            ("purchase", f"/api/v1/purchases/{pid}", "Purchase", "maria"),
            ("purchase", "/api/v1/purchases", "PurchasePage", "maria"),
            ("purchase", "/api/v1/organizers/me/purchases", "PurchasePage", "maria"),
            ("participation", f"/api/v1/purchases/{pid}/progress", "PurchaseProgress", "ivan"),
            ("participation", f"/api/v1/purchases/{pid}/participations", "ParticipationPage", "maria"),
            ("participation", "/api/v1/users/me/participations", "ParticipationPage", "ivan"),
            ("settlement", f"/api/v1/purchases/{pid}/charges", "ChargePage", "maria"),
            ("settlement", f"/api/v1/purchases/{pid}/settlement", "SettlementSummary", "maria"),
            ("settlement", "/api/v1/users/me/charges", "ChargePage", "ivan"),
            ("notification", "/api/v1/users/me/notifications", "NotificationPage", "ivan"),
            ("notification", "/api/v1/notification-preferences", "NotificationPreferences", "ivan"),
        ]
        for service, path, schema, user in checks:
            r = h.call(service, "GET", path, user)
            self.assertEqual(r.status_code, 200, path)
            self.assertEqual(Contract(f"{service}-service").validate(schema, r.get_json()), [], f"{path}: {r.get_json()}")


if __name__ == "__main__":
    unittest.main()
