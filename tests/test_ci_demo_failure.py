"""Тест для демонстрации неуспешного прогона CI.

Обычно пропускается. Падает только если задана переменная окружения CI_DEMO_FAIL=1; в пайплайне это делает флажок
demo_failure при ручном запуске (Actions -> CI/CD -> Run workflow). Так можно показать, как пайплайн реагирует на красный тест,
не ломая настоящий код.
"""
import os
import unittest


@unittest.skipUnless(os.environ.get("CI_DEMO_FAIL") == "1", "демонстрация падения пайплайна включается переменной CI_DEMO_FAIL=1")
class CiDemoFailureTest(unittest.TestCase):
    def test_pipeline_must_fail_on_red_test(self):
        self.fail("Намеренно упавший тест: так выглядит неуспешный прогон CI, дальнейшие этапы (образы, публикация, деплой) не выполняются")
