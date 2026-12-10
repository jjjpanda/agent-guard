from agent_guard.core import seed

from .helpers import RepoCase


class SeedTest(RepoCase):
    def cfg(self, limit=3):
        return {"root": self.repo, "seed_tests": limit}

    def test_first_tests_force_ask(self):
        decision = seed.check(str(self.repo / "tests" / "test_a.py"), self.cfg())
        self.assertEqual(decision.action, "force_ask")
        self.assertIn("first 3 test files (it has 0)", decision.reason)

    def test_setup_file_asks_until_seeded(self):
        for name in ("conftest.py", "pytest.ini", "web/jest.config.ts", ".mocharc.json"):
            self.assertEqual(seed.check(str(self.repo / name), self.cfg()).action, "force_ask", name)

    def test_allowed_once_seeded(self):
        for name in ("test_a.py", "b_test.go", "c.spec.ts"):
            self.write(f"tests/{name}", "x\n")
        self.assertEqual(seed.check(str(self.repo / "tests" / "test_d.py"), self.cfg()).action, "allow")

    def test_existing_and_non_test_files_allowed(self):
        existing = self.write("test_a.py", "x\n")
        self.assertEqual(seed.check(str(existing), self.cfg()).action, "allow")
        self.assertEqual(seed.check(str(self.repo / "app.py"), self.cfg()).action, "allow")

    def test_zero_limit_disables(self):
        self.assertEqual(seed.check(str(self.repo / "test_a.py"), self.cfg(0)).action, "allow")
