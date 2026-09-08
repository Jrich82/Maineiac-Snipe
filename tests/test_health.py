"""
Offline tests for loop liveness (bot/health.py), GET /health, and the doctor
RPC probe (bot/cli.py).

The behaviour under test is the one the background loops cannot report on
themselves: they never crash, so a stall is silent. These tests pin the parts
that make it loud — that a beat counts, that a bare reconnect does not, that a
loop which stops beating goes stale on schedule, and that /health answers 503
so an uptime monitor sees it.

Run:
  python -m unittest tests.test_health -v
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

from bot import health  # noqa: E402

try:
    from fastapi.testclient import TestClient
    HAVE_FASTAPI = True
except ImportError:  # pragma: no cover
    HAVE_FASTAPI = False


def _age_out(loop: str, seconds: float) -> None:
    """Backdate a loop's last beat, so staleness is tested without sleeping."""
    health._beats[loop]["last_monotonic"] -= seconds


class TestHeartbeats(unittest.TestCase):
    def setUp(self):
        health.reset_for_tests()

    def test_beat_registers_and_reads_back_fresh(self):
        health.beat("trader")
        snap = health.snapshot()
        row = snap["loops"]["trader"]
        self.assertEqual(row["status"], "ok")
        self.assertEqual(row["beats"], 1)
        self.assertLess(row["age_seconds"], 5)
        self.assertTrue(row["critical"])

    def test_beats_accumulate(self):
        for _ in range(4):
            health.beat("journal")
        self.assertEqual(health.snapshot()["loops"]["journal"]["beats"], 4)

    def test_loop_goes_stale_past_its_budget(self):
        health.beat("trader")
        _age_out("trader", health.budget_for("trader") + 5)
        snap = health.snapshot()
        self.assertEqual(snap["loops"]["trader"]["status"], "stale")
        self.assertEqual(snap["status"], "stale")
        self.assertFalse(snap["ok"])
        self.assertIn("trader", snap["stale"])

    def test_loop_inside_its_budget_is_ok(self):
        health.beat("scanner")
        _age_out("scanner", health.budget_for("scanner") - 5)
        self.assertEqual(health.snapshot()["loops"]["scanner"]["status"], "ok")

    def test_note_does_not_refresh_the_liveness_clock(self):
        """
        The scanner-reconnect case, and the whole point of a separate note():
        a socket that opens and then delivers nothing must still read as stale.
        """
        health.beat("scanner")
        _age_out("scanner", health.budget_for("scanner") + 30)
        health.note("scanner", "connected, awaiting first message")
        snap = health.snapshot()
        self.assertEqual(snap["loops"]["scanner"]["status"], "stale")
        self.assertEqual(snap["loops"]["scanner"]["detail"], "connected, awaiting first message")
        self.assertEqual(snap["loops"]["scanner"]["beats"], 1)

    def test_note_before_any_beat_does_not_fabricate_liveness(self):
        health.note("scanner", "connected")
        row = health.snapshot()["loops"]["scanner"]
        self.assertEqual(row["beats"], 0)
        self.assertIsNone(row["age_seconds"])

    def test_unbeaten_loop_is_starting_then_never(self):
        snap = health.snapshot()
        self.assertEqual(snap["loops"]["trader"]["status"], "starting")
        self.assertEqual(snap["status"], "starting")
        self.assertTrue(snap["ok"] is False)

        health._STARTED_MONOTONIC -= health.budget_for("trader") + 5
        snap = health.snapshot()
        self.assertEqual(snap["loops"]["trader"]["status"], "never")
        self.assertEqual(snap["status"], "stale")

    def test_all_expected_loops_beating_is_overall_ok(self):
        for name in health.expected_loops():
            health.beat(name)
        snap = health.snapshot()
        self.assertEqual(snap["status"], "ok")
        self.assertTrue(snap["ok"])
        self.assertEqual(snap["stale"], [])

    def test_journal_not_expected_when_disabled(self):
        import bot.config as cfg
        old = cfg.JOURNAL_ENABLED
        try:
            cfg.JOURNAL_ENABLED = False
            self.assertNotIn("journal", health.expected_loops())
            health.beat("scanner")
            health.beat("trader")
            self.assertEqual(health.snapshot()["status"], "ok")
        finally:
            cfg.JOURNAL_ENABLED = old

    def test_non_critical_loop_is_reported_but_does_not_fail_health(self):
        for name in health.expected_loops():
            health.beat(name)
        health.beat("digest")
        _age_out("digest", health.budget_for("digest") + 60)
        snap = health.snapshot()
        self.assertEqual(snap["loops"]["digest"]["status"], "stale")
        self.assertFalse(snap["loops"]["digest"]["critical"])
        self.assertEqual(snap["status"], "ok")

    def test_budgets_are_configurable(self):
        import bot.config as cfg
        old = cfg.HEALTH_TRADER_STALE_SECONDS
        try:
            cfg.HEALTH_TRADER_STALE_SECONDS = 11
            self.assertEqual(health.budget_for("trader"), 11.0)
        finally:
            cfg.HEALTH_TRADER_STALE_SECONDS = old


@unittest.skipUnless(HAVE_FASTAPI, "fastapi not installed")
class TestHealthEndpoint(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.TemporaryDirectory()
        import bot.database as db
        db.DB_DIR = Path(cls._tmpdir.name)
        db.DB_PATH = Path(cls._tmpdir.name) / "test_health.db"
        db.init_db()
        from api import server
        cls.client = TestClient(server.app, base_url="http://localhost:8000")

    @classmethod
    def tearDownClass(cls):
        cls._tmpdir.cleanup()

    def setUp(self):
        health.reset_for_tests()

    def test_200_and_ok_when_every_loop_beats(self):
        for name in health.expected_loops():
            health.beat(name)
        r = self.client.get("/health")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["status"], "ok")
        self.assertTrue(body["ok"])

    def test_503_when_a_critical_loop_stalls(self):
        """`curl -fsS` / an uptime monitor must see the stall without parsing JSON."""
        for name in health.expected_loops():
            health.beat(name)
        _age_out("scanner", health.budget_for("scanner") + 60)
        r = self.client.get("/health")
        self.assertEqual(r.status_code, 503)
        self.assertEqual(r.json()["status"], "stale")
        self.assertIn("scanner", r.json()["stale"])

    def test_503_body_still_carries_the_detail(self):
        for name in health.expected_loops():
            health.beat(name)
        _age_out("journal", health.budget_for("journal") + 10)
        body = self.client.get("/health").json()
        row = body["loops"]["journal"]
        self.assertEqual(row["status"], "stale")
        self.assertGreater(row["age_seconds"], row["stale_after_seconds"])

    def test_200_while_starting_up(self):
        r = self.client.get("/health")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "starting")

    def test_health_needs_no_token(self):
        self.assertEqual(self.client.get("/health").status_code, 200)


class TestDoctorRpcProbe(unittest.TestCase):
    """
    The old check was a TCP connect to host:443, which passes with a placeholder
    API key and then fails on every real call — a green preflight in front of a
    paper run that records no price paths.
    """

    def setUp(self):
        from bot import cli
        self.cli = cli

    def _with_post(self, fake):
        import httpx
        real = httpx.post
        httpx.post = fake
        self.addCleanup(lambda: setattr(httpx, "post", real))

    def test_placeholder_key_fails_without_a_network_call(self):
        def boom(*a, **k):  # must not be reached
            raise AssertionError("placeholder should be caught before any request")
        self._with_post(boom)
        level, detail = self.cli._rpc_probe("https://mainnet.helius-rpc.com/?api-key=your_key_here")
        self.assertEqual(level, "FAIL")
        self.assertIn("placeholder", detail)

    def test_empty_url_fails(self):
        self.assertEqual(self.cli._rpc_probe("")[0], "FAIL")

    def test_good_getslot_passes(self):
        import httpx
        self._with_post(lambda *a, **k: httpx.Response(
            200, json={"jsonrpc": "2.0", "id": 1, "result": 371234567},
            request=httpx.Request("POST", "http://x")))
        level, detail = self.cli._rpc_probe("https://rpc.example/?api-key=real")
        self.assertEqual(level, "PASS")
        self.assertIn("371,234,567", detail)

    def test_rejected_api_key_fails(self):
        import httpx
        self._with_post(lambda *a, **k: httpx.Response(
            401, text="unauthorized", request=httpx.Request("POST", "http://x")))
        level, detail = self.cli._rpc_probe("https://rpc.example/?api-key=bad")
        self.assertEqual(level, "FAIL")
        self.assertIn("401", detail)

    def test_rate_limited_is_a_warning_not_a_failure(self):
        import httpx
        self._with_post(lambda *a, **k: httpx.Response(
            429, text="slow down", request=httpx.Request("POST", "http://x")))
        self.assertEqual(self.cli._rpc_probe("https://rpc.example/?api-key=real")[0], "WARN")

    def test_jsonrpc_error_body_fails(self):
        import httpx
        self._with_post(lambda *a, **k: httpx.Response(
            200, json={"jsonrpc": "2.0", "id": 1, "error": {"code": -32601, "message": "Method not found"}},
            request=httpx.Request("POST", "http://x")))
        level, detail = self.cli._rpc_probe("https://rpc.example/?api-key=real")
        self.assertEqual(level, "FAIL")
        self.assertIn("Method not found", detail)

    def test_unreachable_host_fails(self):
        def boom(*a, **k):
            raise OSError("no route to host")
        self._with_post(boom)
        self.assertEqual(self.cli._rpc_probe("https://rpc.example/?api-key=real")[0], "FAIL")

    def test_non_json_response_fails(self):
        import httpx
        self._with_post(lambda *a, **k: httpx.Response(
            200, text="<html>cloudflare</html>", request=httpx.Request("POST", "http://x")))
        self.assertEqual(self.cli._rpc_probe("https://rpc.example/?api-key=real")[0], "FAIL")


if __name__ == "__main__":
    unittest.main()


class TestWatchdog(unittest.TestCase):
    """
    /health only answers when asked. Nobody watches a terminal for four weeks,
    so the stall has to come to you — once, not every tick.
    """

    def setUp(self):
        health.reset_for_tests()
        for name in health.expected_loops():
            health.beat(name)

    def test_no_alert_while_healthy(self):
        self.assertIsNone(health.watchdog_step())

    def test_alerts_once_when_a_loop_goes_stale(self):
        _age_out("scanner", health.budget_for("scanner") + 120)
        a = health.watchdog_step()
        self.assertIsNotNone(a)
        self.assertEqual(a["kind"], "stalled")
        self.assertIn("scanner", a["loops"])
        self.assertIn("STALLED", a["text"])

    def test_does_not_repeat_while_still_stale(self):
        """An alert channel that floods is one you mute, which is worse than none."""
        _age_out("journal", health.budget_for("journal") + 60)
        self.assertIsNotNone(health.watchdog_step())
        for _ in range(5):
            self.assertIsNone(health.watchdog_step())

    def test_alerts_on_recovery(self):
        _age_out("trader", health.budget_for("trader") + 60)
        self.assertEqual(health.watchdog_step()["kind"], "stalled")
        health.beat("trader")
        a = health.watchdog_step()
        self.assertEqual(a["kind"], "recovered")
        self.assertIsNone(health.watchdog_step())

    def test_re_arms_for_a_second_episode(self):
        _age_out("scanner", health.budget_for("scanner") + 60)
        self.assertEqual(health.watchdog_step()["kind"], "stalled")
        health.beat("scanner")
        self.assertEqual(health.watchdog_step()["kind"], "recovered")
        _age_out("scanner", health.budget_for("scanner") + 60)
        self.assertEqual(health.watchdog_step()["kind"], "stalled")

    def test_alert_names_the_loop_and_the_age(self):
        _age_out("journal", health.budget_for("journal") + 185)
        text = health.watchdog_step()["text"]
        self.assertIn("journal", text)
        self.assertRegex(text, r"\d+m \d+s")
        self.assertIn("not collecting", text)


class TestDataDirOverride(unittest.TestCase):
    """
    A live SQLite file inside OneDrive/Dropbox gets conflict copies at best and
    corruption at worst, and it would take the whole paper run with it.
    """

    def test_defaults_next_to_the_repo(self):
        import importlib, bot.database
        os.environ.pop("DATA_DIR", None)
        db = importlib.reload(bot.database)
        self.assertEqual(db.DB_DIR.name, "data")
        self.assertEqual(db.DB_PATH.name, "maineiac.db")

    def test_env_override_moves_db_token_and_journal(self):
        import importlib, tempfile, bot.database, bot.config as cfg
        # journal_dir() prefers an explicit JOURNAL_DIR over DB_DIR, which is
        # correct, and another test in this suite sets one. Clear it so this
        # test measures the DATA_DIR default rather than test ordering.
        old_journal_dir = getattr(cfg, "JOURNAL_DIR", "")
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "nested" / "data"
            os.environ["DATA_DIR"] = str(target)
            cfg.JOURNAL_DIR = ""
            try:
                db = importlib.reload(bot.database)
                self.assertEqual(db.DB_DIR, target)
                self.assertEqual(db.DB_PATH, target / "maineiac.db")
                db.init_db()
                self.assertTrue(db.DB_PATH.exists(), "nested DATA_DIR should be created")
                import bot.journal as journal
                importlib.reload(journal)
                self.assertEqual(journal.journal_dir(), target / "journal")
                from api.security import Path as _P  # token follows DB_DIR too
                importlib.reload(importlib.import_module("api.security"))
                self.assertEqual(importlib.import_module("api.security").TOKEN_FILE,
                                 target / "api_token")
            finally:
                os.environ.pop("DATA_DIR", None)
                cfg.JOURNAL_DIR = old_journal_dir
                importlib.reload(bot.database)
                importlib.reload(importlib.import_module("bot.journal"))
                importlib.reload(importlib.import_module("api.security"))

    def test_doctor_warns_when_the_data_dir_is_cloud_synced(self):
        from bot import cli
        import bot.database as db
        old = db.DB_DIR
        try:
            db.DB_DIR = Path(r"C:\Users\x\OneDrive\Documents\GitHub\Maineiac-Snipe\data")
            checks = cli.doctor_checks(network=False)
            sync = [c for c in checks if c["check"] == "data dir sync"]
            self.assertTrue(sync, "doctor should warn about a synced data dir")
            self.assertEqual(sync[0]["level"], "WARN")
            self.assertIn("OneDrive", sync[0]["detail"])
        finally:
            db.DB_DIR = old

    def test_doctor_silent_when_data_dir_is_local(self):
        from bot import cli
        import bot.database as db
        old = db.DB_DIR
        try:
            db.DB_DIR = Path(r"C:\Users\x\.maineiac\data")
            checks = cli.doctor_checks(network=False)
            self.assertFalse([c for c in checks if c["check"] == "data dir sync"])
        finally:
            db.DB_DIR = old


class TestConsoleEncoding(unittest.TestCase):
    """
    The bot prints emoji. Redirected to a file on Windows, Python picks the ANSI
    code page and the first emoji raises inside init_db() -> lifespan, which
    aborts application startup. It works interactively and dies headless, which
    is exactly how an unattended run is started. CI is Linux and never sees it.
    """

    def test_reconfigures_a_cp1252_stream_to_utf8(self):
        import io
        from bot.console import ensure_utf8_stdout
        real_out, real_err = sys.stdout, sys.stderr
        try:
            sys.stdout = io.TextIOWrapper(io.BytesIO(), encoding="cp1252", errors="strict")
            sys.stderr = io.TextIOWrapper(io.BytesIO(), encoding="cp1252", errors="strict")
            with self.assertRaises(UnicodeEncodeError):
                sys.stdout.write("✅"); sys.stdout.flush()

            ensure_utf8_stdout()
            self.assertEqual(sys.stdout.encoding.lower().replace("-", ""), "utf8")
            sys.stdout.write("[DATABASE] ✅ ok"); sys.stdout.flush()
        finally:
            sys.stdout, sys.stderr = real_out, real_err

    def test_survives_a_stream_without_reconfigure(self):
        """Some wrapped streams have no reconfigure; that must not raise."""
        import io
        from bot.console import ensure_utf8_stdout
        real_out = sys.stdout
        try:
            sys.stdout = io.StringIO()   # no .reconfigure
            ensure_utf8_stdout()          # must be a no-op, not an error
        finally:
            sys.stdout = real_out

    def test_entry_points_call_it(self):
        for mod in ("api/server.py", "bot/cli.py"):
            src = (ROOT / mod).read_text(encoding="utf-8")
            self.assertIn("ensure_utf8_stdout()", src, f"{mod} must harden stdout")


class TestDataDirFromDotEnv(unittest.TestCase):
    """
    Regression: DATA_DIR set in .env was ignored.

    state.py imports bot.database before bot.config, so bot.database read
    os.getenv("DATA_DIR") before load_dotenv() had run. Setting it as a shell
    variable worked; setting it in .env — the way anyone actually would — did
    not, and the bot silently kept writing to the OneDrive folder the setting
    exists to escape.

    Run in a subprocess with a real .env so the true import order is exercised;
    reloading modules in-process would not reproduce it.
    """

    def test_dotenv_data_dir_is_honoured_under_real_import_order(self):
        import subprocess, tempfile, textwrap
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "chosen"
            (Path(tmp) / ".env").write_text(
                f"PAPER_MODE=true\nCONFIRM_LIVE=\nDATA_DIR={target}\n", encoding="utf-8")
            code = textwrap.dedent("""
                import bot.state                      # forces database-before-config
                from bot.database import DB_DIR
                print(DB_DIR)
            """)
            env = dict(os.environ)
            env.pop("DATA_DIR", None)                 # must come from .env, not the shell
            env["PYTHONPATH"] = str(ROOT)
            env["PYTHONUTF8"] = "1"
            r = subprocess.run([sys.executable, "-c", code], cwd=tmp, env=env,
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(r.stdout.strip().splitlines()[-1], str(target))
