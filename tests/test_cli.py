"""
Offline tests for the command-line entry point (bot/cli.py).

Run:
  python -m unittest tests.test_cli -v
"""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ["PAPER_MODE"] = "true"
os.environ["CONFIRM_LIVE"] = ""


class TestDoctor(unittest.TestCase):
    def test_offline_doctor_has_core_checks_and_no_network_rows(self):
        from bot import cli
        with mock.patch.object(cli, "ROOT", Path(tempfile.mkdtemp())):
            checks = cli.doctor_checks(network=False)
        names = {c["check"] for c in checks}
        for expected in ("python", "packages", "mode", "caps", "entries", "jupiter", "api token", "data dir"):
            self.assertIn(expected, names)
        self.assertNotIn("rpc reach", names)
        levels = {c["level"] for c in checks}
        self.assertTrue(levels <= {"PASS", "WARN", "INFO", "FAIL"})
        mode = next(c for c in checks if c["check"] == "mode")
        self.assertEqual(mode["detail"], "PAPER")

    def test_live_mode_without_key_is_a_fail(self):
        from bot import cli
        import bot.config as cfg
        with mock.patch.object(cfg, "is_live_trading", return_value=True), \
             mock.patch.object(cfg, "PRIVATE_KEY", ""), \
             mock.patch.object(cli, "ROOT", Path(tempfile.mkdtemp())):
            checks = cli.doctor_checks(network=False)
        wallet = next(c for c in checks if c["check"] == "wallet")
        self.assertEqual(wallet["level"], "FAIL")

    def test_doctor_command_json_and_exit_code(self):
        from bot import cli
        buf = io.StringIO()
        with mock.patch.object(cli, "ROOT", Path(tempfile.mkdtemp())), redirect_stdout(buf):
            rc = cli.main(["doctor", "--offline", "--json"])
        data = json.loads(buf.getvalue())
        self.assertIsInstance(data, list)
        self.assertEqual(rc, 0 if not any(c["level"] == "FAIL" for c in data) else 1)


class TestDispatch(unittest.TestCase):
    def test_no_command_prints_help(self):
        from bot import cli
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main([])
        self.assertEqual(rc, 0)
        self.assertIn("doctor", buf.getvalue()); self.assertIn("CHEATSHEET.md", buf.getvalue())

    def test_summary_and_sweep_pass_flags_through(self):
        from bot import cli
        with mock.patch("bot.journal.main", return_value=0) as jm, mock.patch("bot.sweep.main", return_value=0) as sm:
            self.assertEqual(cli.main(["summary", "--", "--hours", "24"]), 0)
            self.assertEqual(cli.main(["sweep", "--size", "0.5"]), 0)
        jm.assert_called_once_with(["--hours", "24"])
        sm.assert_called_once_with(["--size", "0.5"])

    def test_status_when_api_down_is_friendly(self):
        from bot import cli
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main(["status", "--port", "1"])  # nothing listens on port 1
        self.assertEqual(rc, 1)
        self.assertIn("not reachable", buf.getvalue())

    def test_start_refuses_on_fail_without_launching(self):
        from bot import cli
        fail = [{"level": "FAIL", "check": "packages", "detail": "missing x"}]
        buf = io.StringIO()
        with mock.patch.object(cli, "doctor_checks", return_value=fail), \
             mock.patch.object(cli, "_popen") as popen, redirect_stdout(buf):
            rc = cli.main(["start", "--no-browser"])
        self.assertEqual(rc, 1)
        popen.assert_not_called()
        self.assertIn("missing x", buf.getvalue())

    def test_start_live_requires_typed_confirmation(self):
        from bot import cli
        checks = [{"level": "WARN", "check": "mode", "detail": "LIVE (real funds)"}]
        with mock.patch.object(cli, "doctor_checks", return_value=checks), \
             mock.patch.object(cli, "_popen") as popen, \
             mock.patch("builtins.input", return_value="no"), redirect_stdout(io.StringIO()):
            rc = cli.main(["start", "--no-browser"])
        self.assertEqual(rc, 1)
        popen.assert_not_called()

    def test_token_command_masks_by_default(self):
        from bot import cli
        import bot.config as cfg
        buf = io.StringIO()
        with mock.patch.object(cfg, "API_TOKEN", "abcd1234efgh5678"), redirect_stdout(buf):
            rc = cli.main(["token"])
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertNotIn("abcd1234efgh5678", out); self.assertIn("abcd…5678", out)
        buf = io.StringIO()
        with mock.patch.object(cfg, "API_TOKEN", "abcd1234efgh5678"), redirect_stdout(buf):
            cli.main(["token", "--show"])
        self.assertIn("abcd1234efgh5678", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
