"""Сбои и компенсации саги «закрытие набора», срок набора, повторная доставка, DLQ."""
import unittest
from datetime import timedelta

from tests.harness import Harness, iso_in


class SagaFailureTest(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.pid = self.h.create_purchase()["id"]
        for user, q in (("ivan", 2.5), ("anna", 3)):
            self.assertEqual(self.h.join(self.pid, user, q).status_code, 201)

    def close(self):
        return self.h.call("purchase", "POST", f"/api/v1/purchases/{self.pid}/close-recruitment", "maria", headers=self.h.new_key())

    def participations(self):
        return [p["status"] for p in self.h.call("participation", "GET", f"/api/v1/purchases/{self.pid}/participations", "maria").get_json()["items"]]

    def charges(self):
        return self.h.call("settlement", "GET", f"/api/v1/purchases/{self.pid}/charges", "maria").get_json()["items"]

    def test_settlement_cannot_read_participants_saga_is_compensated(self):
        """Сбой на шаге расчёта: participation-service не отдаёт список участников -> откат всей саги."""
        h = self.h
        h.apps["participation"].chaos.flags["failInternalList"] = True
        self.assertEqual(self.close().status_code, 202)
        h.pump()
        self.assertEqual(h.purchase(self.pid)["status"], "OPEN")                 # статус возвращён
        self.assertEqual(set(self.participations()), {"ACTIVE"})                 # участники разморожены
        self.assertEqual(self.charges(), [])                                     # начислений нет
        types = h.events("purchases") + h.events("settlements") + h.events("participation-commands")
        for t in ("purchase.closing-started", "settlement.charges-failed", "participation.unfreeze", "purchase.closing-failed"):
            self.assertIn(t, types)
        self.assertNotIn("purchase.recruitment-closed", types)
        subjects = [m["subject"] for m in h.apps["notification"].smtp.sent]
        self.assertTrue(any("Не удалось закрыть набор" in s for s in subjects))
        # запись снова возможна, закрытие можно повторить и оно проходит
        self.assertEqual(h.join(self.pid, "petr", 5).status_code, 201)
        h.apps["participation"].chaos.flags["failInternalList"] = False
        self.assertEqual(self.close().status_code, 202)
        h.pump()
        self.assertEqual(h.purchase(self.pid)["status"], "RECRUITMENT_CLOSED")
        self.assertEqual(len(self.charges()), 3)

    def test_participation_down_during_freeze(self):
        h = self.h
        h.down.add("participation")
        r = self.close()
        self.assertEqual((r.status_code, r.get_json()["code"]), (503, "DEPENDENCY_UNAVAILABLE"))
        h.down.discard("participation")
        h.pump()
        self.assertEqual(h.purchase(self.pid)["status"], "OPEN")
        self.assertEqual(set(self.participations()), {"ACTIVE"})
        self.assertEqual(self.close().status_code, 202)   # после восстановления закрытие проходит

    def test_min_volume_not_reached_manual(self):
        h = self.h
        h.call("participation", "PATCH", f"/api/v1/participations/{self._pid_of('ivan')}", "ivan", {"quantity": 0.5}); h.pump()
        h.call("participation", "PATCH", f"/api/v1/participations/{self._pid_of('anna')}", "anna", {"quantity": 0.5}); h.pump()
        r = self.close()
        self.assertEqual((r.status_code, r.get_json()["code"]), (409, "MIN_VOLUME_NOT_REACHED"))
        h.pump()
        self.assertEqual(h.purchase(self.pid)["status"], "OPEN")
        self.assertEqual(set(self.participations()), {"ACTIVE"})
        self.assertEqual(h.join(self.pid, "petr", 1).status_code, 201)   # блокировки нет

    def _pid_of(self, user):
        return self.h.call("participation", "GET", "/api/v1/users/me/participations", user).get_json()["items"][0]["id"]

    def test_deadline_without_min_volume_cancels_purchase(self):
        h = self.h
        pid = h.create_purchase(recruitmentDeadline=iso_in(hours=1))["id"]
        h.join(pid, "petr", 1)
        h.apps["purchase"].clock.set(h.apps["purchase"].clock.now() + timedelta(hours=2))
        h.apps["purchase"].svc.maintenance()
        h.pump()
        card = h.purchase(pid)
        self.assertEqual((card["status"], card["cancelReason"]), ("CANCELLED", "MIN_VOLUME_NOT_REACHED"))
        mine = h.call("participation", "GET", "/api/v1/users/me/participations", "petr").get_json()["items"]
        self.assertEqual([p["status"] for p in mine if p["purchaseId"] == pid], ["CANCELLED"])
        self.assertTrue(any("отменена" in m["subject"] and m["to"] == "petr@example.com" for m in h.apps["notification"].smtp.sent))

    def test_deadline_with_min_volume_closes_automatically(self):
        h = self.h
        pid = h.create_purchase(recruitmentDeadline=iso_in(hours=1))["id"]
        h.join(pid, "petr", 5)
        h.apps["purchase"].clock.set(h.apps["purchase"].clock.now() + timedelta(hours=2))
        h.apps["purchase"].svc.maintenance()
        h.pump()
        self.assertEqual(h.purchase(pid)["status"], "RECRUITMENT_CLOSED")

    def test_settlement_silent_then_republish_then_timeout_compensation(self):
        """settlement-service молчит: closing-started повторяется 3 раза, затем компенсация; запоздавшие начисления аннулируются."""
        h = self.h
        h.paused.add("settlement")                       # settlement «не обрабатывает» сообщения
        self.assertEqual(self.close().status_code, 202)
        h.pump()
        clock, svc = h.apps["purchase"].clock, h.apps["purchase"].svc
        for i in range(3):
            clock.set(clock.now() + timedelta(minutes=11))
            svc.maintenance(); h.pump()
            self.assertEqual(h.purchase(self.pid)["status"], "CLOSING", f"повтор {i + 1}")
        self.assertEqual(h.events("purchases").count("purchase.closing-started"), 4)   # исходное + 3 повтора
        clock.set(clock.now() + timedelta(minutes=11))
        svc.maintenance(); h.pump()
        self.assertEqual(h.purchase(self.pid)["status"], "OPEN")
        self.assertEqual(set(self.participations()), {"ACTIVE"})
        self.assertIn("purchase.closing-failed", h.events("purchases"))
        # settlement «оживает» и обрабатывает всю накопленную очередь: дубли closing-started, затем closing-failed
        h.paused.discard("settlement")
        h.pump()
        self.assertEqual(h.purchase(self.pid)["status"], "OPEN")      # запоздавшие ответы settlement проигнорированы
        self.assertEqual(self.charges(), [])                           # участники уже разморожены - расчёт отклонён, начислений нет

    def test_late_charges_created_after_compensation_are_voided(self):
        """Начисления успели создаться, но purchase-service уже откатил сагу по таймауту: начисления аннулируются, статус не меняется."""
        h = self.h
        h.paused.add("purchase")                         # purchase-service не видит ответов settlement-service
        self.assertEqual(self.close().status_code, 202)
        h.pump()
        created = self.charges()
        self.assertEqual((len(created), {c["status"] for c in created}), (2, {"PRELIMINARY"}))   # settlement своё дело сделал
        clock, svc = h.apps["purchase"].clock, h.apps["purchase"].svc
        for _ in range(4):                                # 3 повтора и компенсация
            clock.set(clock.now() + timedelta(minutes=11))
            svc.maintenance(); h.pump()
        self.assertEqual(h.purchase(self.pid)["status"], "OPEN")
        self.assertTrue(created and all(c["status"] == "VOIDED" for c in self.charges()))        # по purchase.closing-failed
        h.paused.discard("purchase")
        h.pump()                                          # запоздавшие charges-created доходят до purchase-service
        self.assertEqual(h.purchase(self.pid)["status"], "OPEN")                                  # и игнорируются
        self.assertEqual(set(self.participations()), {"ACTIVE"})

    def test_saga_recovery_after_crash_before_freeze(self):
        """purchase-service «упал» между CLOSING и freeze: фоновая проверка находит зависшую сагу и продолжает."""
        h = self.h
        svc = h.apps["purchase"].svc
        with svc.db.tx():
            saga_id = svc._begin_saga(self.pid, "MANUAL")
        self.assertEqual(h.purchase(self.pid)["status"], "CLOSING")
        clock = h.apps["purchase"].clock
        clock.set(clock.now() + timedelta(minutes=5))
        svc.maintenance(); h.pump()
        self.assertEqual(h.purchase(self.pid)["status"], "RECRUITMENT_CLOSED")
        self.assertEqual(len(self.charges()), 2)

    def test_freeze_is_idempotent_by_saga(self):
        h = self.h
        saga = "5d2c7a10-3b9e-4f6a-8c11-2e7f90ab1c3d"
        body = {"sagaId": saga, "minTotalQuantity": 5}
        a = h.call("participation", "POST", f"/internal/v1/purchases/{self.pid}/freeze", json=body, headers={"Idempotency-Key": saga}, service_auth=True)
        b = h.call("participation", "POST", f"/internal/v1/purchases/{self.pid}/freeze", json=body, headers={"Idempotency-Key": saga}, service_auth=True)
        self.assertEqual((a.status_code, b.status_code, a.get_json()), (200, 200, b.get_json()))
        other = "11111111-3b9e-4f6a-8c11-2e7f90ab1c3d"
        c = h.call("participation", "POST", f"/internal/v1/purchases/{self.pid}/freeze", json={**body, "sagaId": other}, headers={"Idempotency-Key": other}, service_auth=True)
        self.assertEqual(c.status_code, 409)   # закупка уже зафиксирована другой сагой

    def test_duplicate_closing_started_creates_charges_once(self):
        h = self.h
        self.close(); h.pump()
        first = h.broker.log("purchases")
        started = [e["message"] for e in first if e["message"]["eventType"] == "purchase.closing-started"][0]
        h.broker.publish("purchases", self.pid, {**started, "eventId": "00000000-0000-4000-8000-000000000001"})  # дубль с другим eventId
        h.pump()
        self.assertEqual(len(self.charges()), 2)
        self.assertEqual(h.purchase(self.pid)["status"], "RECRUITMENT_CLOSED")

    def test_cancel_after_closing_voids_charges_and_participations(self):
        h = self.h
        self.close(); h.pump()
        r = h.call("purchase", "POST", f"/api/v1/purchases/{self.pid}/cancel", "maria", {"comment": "Поставщик отказался"})
        self.assertEqual(r.status_code, 200)
        h.pump()
        self.assertTrue(all(c["status"] == "VOIDED" for c in self.charges()))
        self.assertEqual(set(self.participations()), {"CANCELLED"})
        again = h.call("purchase", "POST", f"/api/v1/purchases/{self.pid}/cancel", "maria", {"comment": "ещё раз"})
        self.assertEqual(again.status_code, 409)


class NotificationFailureTest(unittest.TestCase):
    def test_keycloak_down_message_goes_to_dlq_and_business_flow_is_unaffected(self):
        h = Harness()
        h.down.add("keycloak")
        pid = h.create_purchase()["id"]
        h.join(pid, "ivan", 5)             # даёт purchase.min-volume-reached -> письмо организатору
        self.assertEqual(h.purchase(pid)["status"], "OPEN")              # бизнес-процесс не пострадал
        self.assertTrue(h.broker.log("purchases.dlq"))                    # письмо не отправлено, сообщение в DLQ
        self.assertEqual(h.apps["notification"].smtp.sent, [])

    def test_smtp_down_marks_notification_failed_after_three_attempts(self):
        h = Harness(SMTP_MODE="fail")
        pid = h.create_purchase()["id"]
        h.join(pid, "ivan", 5)
        items = h.call("notification", "GET", "/api/v1/users/me/notifications", "maria").get_json()["items"]
        self.assertEqual([(i["type"], i["status"], i["attempts"]) for i in items], [("MIN_VOLUME_REACHED", "FAILED", 3)])
        self.assertEqual(h.purchase(pid)["status"], "OPEN")

    def test_preferences_skip_messages(self):
        h = Harness()
        r = h.call("notification", "PUT", "/api/v1/notification-preferences", "maria", {"emailEnabled": True, "participantMessages": True, "organizerMessages": False})
        self.assertEqual(r.status_code, 200)
        pid = h.create_purchase()["id"]
        h.join(pid, "ivan", 5)
        items = h.call("notification", "GET", "/api/v1/users/me/notifications", "maria").get_json()["items"]
        self.assertEqual([i["status"] for i in items], ["SKIPPED"])
        self.assertEqual(h.apps["notification"].smtp.sent, [])


if __name__ == "__main__":
    unittest.main()
