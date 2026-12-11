"""Unit-тесты бизнес-логики расчётов: деньги, ступени цены, распределение доставки."""
import unittest
from decimal import Decimal

from services.common.money import D, distribute_delivery, tier_price, next_tier, is_multiple, round_money, money, qty_json

WHOLESALE = {"amount": "1250.00", "currency": "RUB"}
TIERS = [{"fromTotalQuantity": 10, "unitPrice": {"amount": "1150.00", "currency": "RUB"}},
         {"fromTotalQuantity": 20, "unitPrice": {"amount": "1050.00", "currency": "RUB"}}]


class DeliveryDistributionTest(unittest.TestCase):
    def test_sum_of_shares_equals_delivery(self):
        shares = distribute_delivery("600.00", [2.5, 3, 1, 4])
        self.assertEqual(sum(shares), Decimal("600.00"))

    def test_proportional_to_quantity(self):
        self.assertEqual(distribute_delivery("100.00", [1, 1, 2]), [Decimal("25.00"), Decimal("25.00"), Decimal("50.00")])

    def test_remainder_kopecks_go_to_largest_remainders(self):
        shares = distribute_delivery("100.00", [1, 1, 1])
        self.assertEqual(sorted(shares), [Decimal("33.33"), Decimal("33.33"), Decimal("33.34")])
        self.assertEqual(sum(shares), Decimal("100.00"))

    def test_many_random_cases_keep_invariant(self):
        import random
        rnd = random.Random(7)
        for _ in range(200):
            q = [rnd.choice([0.5, 1, 1.5, 2, 3, 7]) for _ in range(rnd.randint(1, 12))]
            delivery = Decimal(rnd.randint(1, 500000)) / 100
            self.assertEqual(sum(distribute_delivery(delivery, q)), round_money(delivery))

    def test_zero_delivery(self):
        self.assertEqual(distribute_delivery("0.00", [1, 2]), [Decimal("0.00"), Decimal("0.00")])

    def test_empty_list(self):
        self.assertEqual(distribute_delivery("50.00", []), [])


class TierPriceTest(unittest.TestCase):
    def test_base_price_below_first_tier(self):
        self.assertEqual(tier_price(D(9.5), WHOLESALE, TIERS)["amount"], "1250.00")

    def test_tier_boundary_inclusive(self):
        self.assertEqual(tier_price(D(10), WHOLESALE, TIERS)["amount"], "1150.00")

    def test_highest_matching_tier(self):
        self.assertEqual(tier_price(D(25), WHOLESALE, TIERS)["amount"], "1050.00")

    def test_without_tiers(self):
        self.assertEqual(tier_price(D(100), WHOLESALE, [])["amount"], "1250.00")

    def test_next_tier(self):
        self.assertEqual(next_tier(D(12), TIERS)["fromTotalQuantity"], 20)
        self.assertIsNone(next_tier(D(25), TIERS))


class MoneyTest(unittest.TestCase):
    def test_half_up_rounding(self):
        self.assertEqual(round_money(D("2.675")), Decimal("2.68"))
        self.assertEqual(round_money(D("2.674")), Decimal("2.67"))

    def test_money_format(self):
        self.assertEqual(money(D("1150")), {"amount": "1150.00", "currency": "RUB"})

    def test_multiple_of_step(self):
        self.assertTrue(is_multiple(D("2.5"), D("0.5")))
        self.assertFalse(is_multiple(D("2.3"), D("0.5")))

    def test_quantity_json(self):
        self.assertEqual(qty_json(D("7")), 7)
        self.assertEqual(qty_json(D("2.5")), 2.5)

    def test_items_amount_for_participant(self):
        self.assertEqual(round_money(D(2.5) * D("1150.00")), Decimal("2875.00"))


if __name__ == "__main__":
    unittest.main()
