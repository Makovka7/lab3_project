"""Контракт-first: каждая операция из api/*.yaml реализована в сервисе, и наоборот - в сервисе нет публичных маршрутов вне контракта."""
import re
import unittest

from services.common.contract import load_spec
from tests.harness import Harness

IMPLEMENTED = {"purchase": "purchase-service", "participation": "participation-service", "settlement": "settlement-service",
               "comment": "comment-service", "notification": "notification-service"}
TECHNICAL = {"/health", "/internal/v1/chaos"}   # служебные маршруты вне контракта


def flask_rules(app):
    out = set()
    for rule in app.url_map.iter_rules():
        path = re.sub(r"<(?:[a-z_]+:)?([a-z_]+)>", r"{\1}", rule.rule)
        for m in rule.methods - {"HEAD", "OPTIONS"}:
            out.add((m, re.sub(r"\{[a-z_]+\}", "{}", path)))
    return out


def spec_operations(service_file):
    out = set()
    for path, item in load_spec(service_file)["paths"].items():
        for method in item:
            if method != "parameters":
                out.add((method.upper(), re.sub(r"\{[A-Za-z]+\}", "{}", path)))
    return out


class ContractCoverageTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.h = Harness()

    def test_every_operation_of_the_contract_is_implemented(self):
        for key, spec in IMPLEMENTED.items():
            missing = spec_operations(spec) - flask_rules(self.h.apps[key])
            self.assertEqual(missing, set(), f"{spec}: не реализовано {sorted(missing)}")

    def test_no_public_routes_outside_the_contract(self):
        for key, spec in IMPLEMENTED.items():
            extra = {r for r in flask_rules(self.h.apps[key]) if r[1] not in {re.sub(r"\{[a-z_]+\}", "{}", t) for t in TECHNICAL}} - spec_operations(spec)
            self.assertEqual(extra, set(), f"{spec}: маршруты вне контракта {sorted(extra)}")

    def test_operation_count(self):
        total = sum(len(spec_operations(s)) for s in IMPLEMENTED.values())
        self.assertEqual(total, 35)   # 12 + 10 + 6 + 4 + 3; discovery-service (3 операции) в ЛР4 не реализован


if __name__ == "__main__":
    unittest.main()
