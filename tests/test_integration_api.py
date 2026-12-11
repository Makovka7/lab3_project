"""API-уровень: валидация и формат ошибок, права, идемпотентность, правила записи, комментарии, Gateway."""
import unittest
from datetime import timedelta

from tests.harness import Harness, iso_in


class ErrorsAndAuthTest(unittest.TestCase):
    def setUp(self):
        self.h = Harness()

    def test_problem_details_format_for_validation_error(self):
        r = self.h.call("purchase", "POST", "/api/v1/purchases", "maria", {"title": "ab", "category": "X"}, self.h.new_key())
        body = r.get_json()
        self.assertEqual((r.status_code, r.headers["Content-Type"]), (400, "application/problem+json"))
        self.assertEqual((body["code"], body["status"]), ("VALIDATION_ERROR", 400))
        self.assertTrue(body["errors"] and {"field", "message"} <= set(body["errors"][0]))
        self.assertIn("traceId", body)

    def test_business_rules_on_create(self):
        r = self.h.call("purchase", "POST", "/api/v1/purchases", "maria", {
            "title": "Чай", "category": "GROCERIES", "unit": "KG", "quantityStep": 0.5, "minTotalQuantity": 5.3,
            "retailUnitPrice": {"amount": "100.00", "currency": "RUB"}, "wholesaleUnitPrice": {"amount": "150.00", "currency": "RUB"},
            "recruitmentDeadline": iso_in(days=-1), "pickupLocation": "Склад"}, self.h.new_key())
        fields = {e["field"] for e in r.get_json()["errors"]}
        self.assertEqual(r.status_code, 400)
        self.assertEqual(fields, {"minTotalQuantity", "wholesaleUnitPrice", "recruitmentDeadline"})

    def test_401_403_404(self):
        h = self.h
        self.assertEqual(h.call("purchase", "GET", "/api/v1/purchases").status_code, 401)
        self.assertEqual(h.call("purchase", "GET", "/api/v1/purchases", headers={"Authorization": "Bearer мусор"}).status_code, 401)
        r = h.call("purchase", "POST", "/api/v1/purchases", "ivan", {}, h.new_key())   # участник не может создавать закупки
        self.assertEqual((r.status_code, r.get_json()["code"]), (403, "FORBIDDEN"))
        r = h.call("purchase", "GET", "/api/v1/purchases/00000000-0000-4000-8000-000000000000", "maria")
        self.assertEqual((r.status_code, r.get_json()["code"]), (404, "NOT_FOUND"))
        self.assertEqual(h.call("purchase", "GET", "/api/v1/purchases/не-uuid", "maria").status_code, 404)

    def test_only_owner_manages_purchase(self):
        h = self.h
        pid = h.create_purchase()["id"]
        other = h.call("purchase", "POST", f"/api/v1/purchases/{pid}/cancel", "ivan", {"comment": "чужая"})
        self.assertEqual(other.status_code, 403)       # ivan не организатор
        self.assertEqual(h.call("purchase", "PATCH", f"/api/v1/purchases/{pid}", "ivan", {"description": "x"}).status_code, 403)

    def test_internal_endpoints_need_service_token(self):
        h = self.h
        pid = h.create_purchase()["id"]
        self.assertEqual(h.call("purchase", "GET", f"/internal/v1/purchases/{pid}", "maria").status_code, 403)   # токен пользователя не подходит
        self.assertEqual(h.call("purchase", "GET", f"/internal/v1/purchases/{pid}", service_auth=True).status_code, 200)

    def test_admin_moderation(self):
        h = self.h
        pid = h.create_purchase()["id"]
        self.assertEqual(h.call("purchase", "GET", "/api/v1/admin/purchases", "maria").status_code, 403)
        listing = h.call("purchase", "GET", "/api/v1/admin/purchases", "admin").get_json()
        self.assertEqual(listing["totalElements"], 1)
        r = h.call("purchase", "POST", f"/api/v1/admin/purchases/{pid}/cancel", "admin", {"comment": "Запрещённый товар"})
        self.assertEqual((r.status_code, r.get_json()["cancelReason"]), (200, "MODERATION"))

    def test_update_purchase_deadline_only_extends(self):
        h = self.h
        pid = h.create_purchase(recruitmentDeadline=iso_in(days=5))["id"]
        bad = h.call("purchase", "PATCH", f"/api/v1/purchases/{pid}", "maria", {"recruitmentDeadline": iso_in(days=1)})
        self.assertEqual(bad.status_code, 400)
        ok = h.call("purchase", "PATCH", f"/api/v1/purchases/{pid}", "maria", {"recruitmentDeadline": iso_in(days=9), "description": "Новое"})
        self.assertEqual((ok.status_code, ok.get_json()["description"]), (200, "Новое"))
        h.pump()
        snap = h.apps["participation"].db.one("SELECT * FROM purchase_snapshots WHERE purchase_id=?", (pid,))
        self.assertTrue(snap["deadline"].startswith(iso_in(days=9)[:10]))           # снимок обновился по purchase.updated

    def test_list_pagination_and_status_filter(self):
        h = self.h
        for _ in range(3):
            h.create_purchase()
        page = h.call("purchase", "GET", "/api/v1/purchases", "ivan", params={"page": 1, "size": 2}).get_json()
        self.assertEqual((page["totalElements"], page["totalPages"], len(page["items"])), (3, 2, 1))
        self.assertEqual(h.call("purchase", "GET", "/api/v1/purchases", "ivan", params={"status": "BOGUS"}).status_code, 400)
        self.assertEqual(h.call("purchase", "GET", "/api/v1/purchases", "ivan", params={"size": 500}).status_code, 400)


class IdempotencyTest(unittest.TestCase):
    def setUp(self):
        self.h = Harness()

    def body(self, title="Кофе"):
        return {"title": title, "category": "GROCERIES", "unit": "KG", "quantityStep": 1, "minTotalQuantity": 2,
                "retailUnitPrice": {"amount": "100.00", "currency": "RUB"}, "wholesaleUnitPrice": {"amount": "90.00", "currency": "RUB"},
                "recruitmentDeadline": iso_in(days=3), "pickupLocation": "Склад"}

    def test_same_key_same_body_returns_first_result(self):
        key = self.h.new_key()
        a = self.h.call("purchase", "POST", "/api/v1/purchases", "maria", self.body(), key)
        b = self.h.call("purchase", "POST", "/api/v1/purchases", "maria", self.body(), key)
        self.assertEqual((a.status_code, b.status_code, b.headers.get("Idempotent-Replay")), (201, 201, "true"))
        self.assertEqual(a.get_json()["id"], b.get_json()["id"])
        self.assertEqual(self.h.call("purchase", "GET", "/api/v1/purchases", "maria").get_json()["totalElements"], 1)

    def test_same_key_other_body_conflict(self):
        key = self.h.new_key()
        self.h.call("purchase", "POST", "/api/v1/purchases", "maria", self.body("Кофе А"), key)
        r = self.h.call("purchase", "POST", "/api/v1/purchases", "maria", self.body("Кофе Б"), key)
        self.assertEqual((r.status_code, r.get_json()["code"]), (409, "IDEMPOTENCY_KEY_REUSED"))

    def test_missing_or_invalid_key(self):
        r = self.h.call("purchase", "POST", "/api/v1/purchases", "maria", self.body())
        self.assertEqual((r.status_code, r.get_json()["errors"][0]["field"]), (400, "Idempotency-Key"))
        r = self.h.call("purchase", "POST", "/api/v1/purchases", "maria", self.body(), {"Idempotency-Key": "123"})
        self.assertEqual(r.status_code, 400)

    def test_join_retry_does_not_duplicate_participation(self):
        pid = self.h.create_purchase()["id"]
        key = self.h.new_key()
        for _ in range(3):
            r = self.h.call("participation", "POST", f"/api/v1/purchases/{pid}/participations", "ivan", {"quantity": 2}, key)
            self.assertEqual(r.status_code, 201)
        self.assertEqual(self.h.call("participation", "GET", "/api/v1/users/me/participations", "ivan").get_json()["totalElements"], 1)

    def test_close_recruitment_retry_returns_same_answer(self):
        h = self.h
        pid = h.create_purchase()["id"]
        h.join(pid, "ivan", 5)
        key = h.new_key()
        a = h.call("purchase", "POST", f"/api/v1/purchases/{pid}/close-recruitment", "maria", headers=key)
        b = h.call("purchase", "POST", f"/api/v1/purchases/{pid}/close-recruitment", "maria", headers=key)
        self.assertEqual((a.status_code, b.status_code), (202, 202))
        h.pump()
        self.assertEqual(h.events("purchases").count("purchase.closing-started"), 1)    # сага запущена один раз
        # новый ключ при уже закрытом наборе - конфликт состояния
        c = h.call("purchase", "POST", f"/api/v1/purchases/{pid}/close-recruitment", "maria", headers=h.new_key())
        self.assertEqual((c.status_code, c.get_json()["code"]), (409, "INVALID_STATE"))


class ParticipationRulesTest(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.pid = self.h.create_purchase()["id"]

    def join(self, user, q):
        r = self.h.join(self.pid, user, q)
        return r.status_code, r.get_json()

    def test_step_duplicate_and_limit(self):
        self.assertEqual(self.join("ivan", 2.3)[0], 400)                         # шаг 0.5
        self.assertEqual(self.join("ivan", 0)[0], 400)
        self.assertEqual(self.join("ivan", 2.5)[0], 201)
        status, body = self.join("ivan", 1)
        self.assertEqual((status, body["code"]), (409, "PARTICIPATION_EXISTS"))
        status, body = self.join("anna", 28)                                      # 2.5 + 28 > 30
        self.assertEqual((status, body["code"]), (409, "LIMIT_EXCEEDED"))
        self.assertEqual(self.join("anna", 27.5)[0], 201)                         # ровно 30

    def test_change_cancel_and_rejoin(self):
        _, p = self.join("ivan", 2)
        ch = self.h.call("participation", "PATCH", f"/api/v1/participations/{p['id']}", "ivan", {"quantity": 4}); self.h.pump()
        self.assertEqual(ch.get_json()["quantity"], 4)
        self.assertEqual(self.h.call("participation", "GET", f"/api/v1/purchases/{self.pid}/progress", "ivan").get_json()["collectedQuantity"], 4)
        self.assertEqual(self.h.call("participation", "PATCH", f"/api/v1/participations/{p['id']}", "anna", {"quantity": 1}).status_code, 403)
        self.assertEqual(self.h.call("participation", "DELETE", f"/api/v1/participations/{p['id']}", "ivan").status_code, 204)
        self.assertEqual(self.h.call("participation", "DELETE", f"/api/v1/participations/{p['id']}", "ivan").status_code, 204)   # повтор
        self.h.pump()
        self.assertEqual(self.h.purchase(self.pid)["collectedQuantity"], 0)
        self.assertEqual(self.join("ivan", 1)[0], 201)                            # после отмены можно записаться снова

    def test_estimated_amount_follows_price_tier(self):
        _, a = self.join("ivan", 2)
        self.assertEqual(a["estimatedAmount"]["amount"], "2500.00")               # 2 x 1250
        self.join("anna", 8)
        got = self.h.call("participation", "GET", f"/api/v1/participations/{a['id']}", "ivan").get_json()
        self.assertEqual(got["estimatedAmount"]["amount"], "2300.00")             # набрано 10 -> цена 1150

    def test_progress_next_tier(self):
        self.join("ivan", 5)
        prog = self.h.call("participation", "GET", f"/api/v1/purchases/{self.pid}/progress", "ivan").get_json()
        self.assertEqual(prog["nextTier"]["fromTotalQuantity"], 10)

    def test_join_unknown_purchase(self):
        r = self.h.join("00000000-0000-4000-8000-000000000000", "ivan", 1)
        self.assertEqual(r.status_code, 404)

    def test_participants_list_only_for_organizer(self):
        self.join("ivan", 2)
        self.assertEqual(self.h.call("participation", "GET", f"/api/v1/purchases/{self.pid}/participations", "ivan").status_code, 403)
        self.assertEqual(self.h.call("participation", "GET", f"/api/v1/purchases/{self.pid}/participations", "maria").status_code, 200)

    def test_handover_requires_delivery_and_organizer(self):
        _, p = self.join("ivan", 5)
        r = self.h.call("participation", "POST", f"/api/v1/participations/{p['id']}/handover", "maria")
        self.assertEqual((r.status_code, r.get_json()["code"]), (409, "NOT_READY_FOR_PICKUP"))
        self.assertEqual(self.h.call("participation", "POST", f"/api/v1/participations/{p['id']}/handover", "ivan").status_code, 403)


class CommentsTest(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.pid = self.h.create_purchase()["id"]

    def add(self, user, text, parent=None, pid=None):
        body = {"text": text, **({"parentId": parent} if parent else {})}
        return self.h.call("comment", "POST", f"/api/v1/purchases/{pid or self.pid}/comments", user, body, self.h.new_key())

    def test_add_list_with_cursor_and_reply(self):
        first = self.add("ivan", "Помол делаете?")
        self.assertEqual((first.status_code, first.get_json()["authorName"]), (201, "ivan"))
        self.assertIn(("comment", "GET", f"/internal/v1/purchases/{self.pid}", 200), self.h.calls)    # синхронный вызов purchase-service
        reply = self.add("maria", "Нет, зерном", parent=first.get_json()["id"])
        self.assertEqual(reply.get_json()["parentId"], first.get_json()["id"])
        self.add("anna", "Беру 2 кг")
        page1 = self.h.call("comment", "GET", f"/api/v1/purchases/{self.pid}/comments", "ivan", params={"limit": 2}).get_json()
        self.assertEqual((len(page1["items"]), bool(page1["nextCursor"])), (2, True))
        page2 = self.h.call("comment", "GET", f"/api/v1/purchases/{self.pid}/comments", "ivan", params={"limit": 2, "cursor": page1["nextCursor"]}).get_json()
        self.assertEqual((len(page2["items"]), page2["nextCursor"]), (1, None))

    def test_reply_to_reply_rejected_and_unknown_purchase(self):
        c = self.add("ivan", "вопрос").get_json()
        r2 = self.add("maria", "ответ", parent=c["id"]).get_json()
        self.assertEqual(self.add("anna", "ответ на ответ", parent=r2["id"]).status_code, 400)
        self.assertEqual(self.add("ivan", "x", pid="00000000-0000-4000-8000-000000000000").status_code, 404)

    def test_purchase_service_down_add_fails_but_read_works(self):
        c = self.add("ivan", "вопрос").get_json()
        self.h.down.add("purchase")
        r = self.add("anna", "ещё вопрос")
        self.assertEqual((r.status_code, r.get_json()["code"]), (503, "DEPENDENCY_UNAVAILABLE"))
        self.assertEqual(self.h.call("comment", "GET", f"/api/v1/purchases/{self.pid}/comments", "anna").status_code, 200)

    def test_closed_for_cancelled_purchase(self):
        self.h.call("purchase", "POST", f"/api/v1/purchases/{self.pid}/cancel", "maria", {"comment": "Отмена"})
        r = self.add("ivan", "а можно?")
        self.assertEqual((r.status_code, r.get_json()["code"]), (409, "COMMENTS_CLOSED"))

    def test_edit_window_and_permissions(self):
        c = self.add("ivan", "вопрос").get_json()
        self.assertEqual(self.h.call("comment", "PATCH", f"/api/v1/comments/{c['id']}", "ivan", {"text": "уточнение"}).status_code, 200)
        self.assertEqual(self.h.call("comment", "PATCH", f"/api/v1/comments/{c['id']}", "anna", {"text": "взлом"}).status_code, 403)
        clock = self.h.apps["comment"].clock
        clock.set(clock.now() + timedelta(minutes=16))
        r = self.h.call("comment", "PATCH", f"/api/v1/comments/{c['id']}", "ivan", {"text": "поздно"})
        self.assertEqual((r.status_code, r.get_json()["code"]), (409, "EDIT_WINDOW_EXPIRED"))

    def test_delete_by_author_organizer_admin_not_by_others(self):
        c = self.add("ivan", "вопрос").get_json()
        self.assertEqual(self.h.call("comment", "DELETE", f"/api/v1/comments/{c['id']}", "anna").status_code, 403)
        self.assertEqual(self.h.call("comment", "DELETE", f"/api/v1/comments/{c['id']}", "maria").status_code, 204)   # организатор закупки
        self.assertEqual(self.h.call("comment", "DELETE", f"/api/v1/comments/{c['id']}", "ivan").status_code, 204)    # повтор
        items = self.h.call("comment", "GET", f"/api/v1/purchases/{self.pid}/comments", "ivan").get_json()["items"]
        self.assertEqual((items[0]["deleted"], items[0]["text"]), (True, "[комментарий удалён]"))


class GatewayTest(unittest.TestCase):
    def setUp(self):
        self.h = Harness()

    def test_routing_to_the_right_services(self):
        h = self.h
        r = h.via_gateway("POST", "/api/v1/purchases", "maria", {
            "title": "Чай", "category": "GROCERIES", "unit": "KG", "quantityStep": 1, "minTotalQuantity": 2,
            "retailUnitPrice": {"amount": "100.00", "currency": "RUB"}, "wholesaleUnitPrice": {"amount": "90.00", "currency": "RUB"},
            "recruitmentDeadline": iso_in(days=3), "pickupLocation": "Склад"}, h.new_key())
        self.assertEqual(r.status_code, 201)
        pid = r.get_json()["id"]
        h.pump()
        j = h.via_gateway("POST", f"/api/v1/purchases/{pid}/participations", "ivan", {"quantity": 2}, h.new_key())     # -> participation-service
        self.assertEqual((j.status_code, j.get_json()["purchaseId"]), (201, pid))
        self.assertEqual(h.via_gateway("GET", f"/api/v1/purchases/{pid}/progress", "ivan").status_code, 200)              # -> participation-service
        self.assertEqual(h.via_gateway("GET", "/api/v1/users/me/charges", "ivan").status_code, 200)                       # -> settlement-service
        self.assertEqual(h.via_gateway("GET", f"/api/v1/purchases/{pid}/comments", "ivan").status_code, 200)              # -> comment-service
        self.assertEqual(h.via_gateway("GET", "/api/v1/notification-preferences", "ivan").status_code, 200)                # -> notification-service
        self.assertEqual(h.via_gateway("GET", "/api/v1/organizers/me/purchases", "maria").get_json()["totalElements"], 1)  # -> purchase-service

    def test_idempotency_replay_header_passes_through(self):
        h = self.h
        key = h.new_key()
        body = {"title": "Чай", "category": "GROCERIES", "unit": "KG", "quantityStep": 1, "minTotalQuantity": 2,
                "retailUnitPrice": {"amount": "100.00", "currency": "RUB"}, "wholesaleUnitPrice": {"amount": "90.00", "currency": "RUB"},
                "recruitmentDeadline": iso_in(days=3), "pickupLocation": "Склад"}
        h.via_gateway("POST", "/api/v1/purchases", "maria", body, key)
        again = h.via_gateway("POST", "/api/v1/purchases", "maria", body, key)
        self.assertEqual(again.headers.get("Idempotent-Replay"), "true")

    def test_internal_paths_are_not_exposed(self):
        r = self.h.via_gateway("GET", "/internal/v1/purchases/x", "maria")
        self.assertEqual(r.status_code, 404)

    def test_auth_required_and_errors_use_problem_format(self):
        r = self.h.via_gateway("GET", "/api/v1/purchases")
        self.assertEqual((r.status_code, r.headers["Content-Type"]), (401, "application/problem+json"))

    def test_unknown_route_and_discovery(self):
        self.assertEqual(self.h.via_gateway("GET", "/api/v1/unknown", "maria").status_code, 404)
        self.assertEqual(self.h.via_gateway("GET", "/api/v1/discovery/purchases", "maria").status_code, 501)

    def test_service_down_gives_503(self):
        self.h.down.add("purchase")
        r = self.h.via_gateway("GET", "/api/v1/purchases", "maria")
        self.assertEqual((r.status_code, r.get_json()["code"]), (503, "DEPENDENCY_UNAVAILABLE"))

    def test_rate_limit(self):
        h = Harness(RATE_LIMIT_PER_MINUTE="3")
        codes = [h.via_gateway("GET", "/api/v1/purchases", "maria").status_code for _ in range(5)]
        self.assertEqual(codes, [200, 200, 200, 429, 429])
        self.assertEqual(h.via_gateway("GET", "/api/v1/purchases", "ivan").status_code, 200)   # лимит у каждого пользователя свой

    def test_request_id_is_propagated(self):
        r = self.h.via_gateway("GET", "/api/v1/purchases", "maria", headers={"X-Request-Id": "9f8e7d6c-5b4a-4321-8abc-0123456789ab"})
        self.assertEqual(r.headers["X-Request-Id"], "9f8e7d6c-5b4a-4321-8abc-0123456789ab")


if __name__ == "__main__":
    unittest.main()
