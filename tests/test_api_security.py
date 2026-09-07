"""
Offline tests for the API request gate (api/security.py) using FastAPI's
TestClient. The app's lifespan (background bot tasks) is NOT started.

Run:
  python -m unittest tests.test_api_security -v
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ["PAPER_MODE"] = "true"
os.environ["CONFIRM_LIVE"] = ""
os.environ["API_TOKEN"] = "test-token-123"

try:
    from fastapi.testclient import TestClient
    HAVE_FASTAPI = True
except ImportError:  # pragma: no cover
    HAVE_FASTAPI = False


@unittest.skipUnless(HAVE_FASTAPI, "fastapi not installed")
class TestApiSecurity(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.TemporaryDirectory()
        import bot.database as db
        db.DB_DIR = Path(cls._tmpdir.name)
        db.DB_PATH = Path(cls._tmpdir.name) / "test_api.db"
        db.init_db()
        import bot.config as cfg
        cfg.API_TOKEN = "test-token-123"
        from api import server
        cls.app = server.app
        cls.client = TestClient(cls.app, base_url="http://localhost:8000")
        cls.token = cls.app.state.api_token
        cls.auth = {"Authorization": f"Bearer {cls.token}"}

    @classmethod
    def tearDownClass(cls):
        cls._tmpdir.cleanup()

    def test_token_from_env_and_never_in_status(self):
        self.assertEqual(self.token, "test-token-123")
        r = self.client.get("/status")
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("test-token-123", r.text)

    def test_get_routes_open_on_loopback(self):
        for path in ("/status", "/positions", "/limits", "/risk"):
            r = self.client.get(path)
            self.assertEqual(r.status_code, 200, path)

    def test_form_post_csrf_is_refused_before_handler(self):
        """A cross-origin <form> post has no preflight; it must die at the gate."""
        r = self.client.post(
            "/positions/SomeMint1111111111111111111111111111111/close",
            data={"x": "1"},
            headers={"Origin": "https://evil.example"},
        )
        self.assertEqual(r.status_code, 415)
        r = self.client.post("/learning/sim-replay", data={}, headers={"Origin": "https://evil.example"})
        self.assertEqual(r.status_code, 415)

    def test_json_post_without_token_is_401(self):
        r = self.client.post("/bot/toggle", json={"active": False})
        self.assertEqual(r.status_code, 401)
        r = self.client.post("/bot/toggle", json={"active": False},
                             headers={"Authorization": "Bearer wrong"})
        self.assertEqual(r.status_code, 401)
        # Bot must still be active: the handler never ran
        self.assertTrue(self.client.get("/status").json()["active"])

    def test_delete_requires_token(self):
        r = self.client.delete("/wallets/abc")
        self.assertEqual(r.status_code, 401)
        r = self.client.delete("/wallets/abc", headers=self.auth)
        self.assertEqual(r.status_code, 200)

    def test_valid_token_reaches_handler(self):
        r = self.client.post("/positions/NoSuchMint/close", json={}, headers=self.auth)
        self.assertEqual(r.status_code, 404)  # gate passed; handler said "not found"

    def test_bad_host_is_421_even_for_get(self):
        r = self.client.get("/status", headers={"Host": "attacker.example:8000"})
        self.assertEqual(r.status_code, 421)
        r = self.client.get("/status", headers={"Host": "127.0.0.1:8000"})
        self.assertEqual(r.status_code, 200)
        r = self.client.get("/status", headers={"Host": "[::1]:8000"})
        self.assertEqual(r.status_code, 200)

    def test_snipe_rejects_oversize_amount_before_executing(self):
        import bot.config as cfg
        from api import server
        r = self.client.post("/snipe", json={"address": "M" * 44, "amount_sol": server.MAX_POSITION_SOL * 100},
                             headers=self.auth)
        self.assertEqual(r.status_code, 400)
        self.assertIn("MAX_POSITION_SOL", r.json()["detail"])
        r = self.client.post("/snipe", json={"address": "M" * 44, "amount_sol": -1}, headers=self.auth)
        self.assertEqual(r.status_code, 400)

    def test_cors_preflight_still_answered(self):
        r = self.client.options(
            "/snipe",
            headers={"Origin": "http://localhost:5173",
                     "Access-Control-Request-Method": "POST",
                     "Access-Control-Request-Headers": "content-type,authorization"},
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers.get("access-control-allow-origin"), "http://localhost:5173")


class TestHostName(unittest.TestCase):
    def test_host_parsing(self):
        from api.security import host_name
        self.assertEqual(host_name("localhost:8000"), "localhost")
        self.assertEqual(host_name("127.0.0.1"), "127.0.0.1")
        self.assertEqual(host_name("[::1]:8000"), "::1")
        self.assertEqual(host_name("Attacker.Example:8000"), "attacker.example")
        self.assertEqual(host_name(""), "")


if __name__ == "__main__":
    unittest.main()
