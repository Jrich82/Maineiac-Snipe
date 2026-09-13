"""
Offline tests for bot/protocol_watch.py: the checks that notice pump.fun
changing, and the once-per-hour alert discipline.

Run:
  python -m unittest tests.test_protocol_watch -v
"""

from __future__ import annotations

import os
import struct
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ["PAPER_MODE"] = "true"
os.environ["CONFIRM_LIVE"] = ""

from bot import protocol_watch as pw  # noqa: E402


def _curve(v_tok=1_073_000_000 * 10**6, v_sol=30 * 10**9, r_tok=793_100_000 * 10**6, r_sol=0,
           length=151, disc=pw.BONDING_CURVE_DISCRIMINATOR, tail=b"") -> bytes:
    raw = bytearray(length)
    raw[0:8] = disc
    struct.pack_into("<QQQQQ", raw, 8, v_tok, v_sol, r_tok, r_sol, 10**15)
    if tail:
        raw[pw.CURVE_FIELDS_END:pw.CURVE_FIELDS_END + len(tail)] = tail
    return bytes(raw)


def _dec(**over):
    d = {"complete": False, "is_mayhem": False, "quote_mint": "SOL",
         "v_tokens_raw": 1_000_000_000 * 10**6, "real_tokens_raw": 720_100_000 * 10**6,
         "v_sol_lamports": 40 * 10**9, "real_sol_lamports": 10 * 10**9}
    d.update(over)
    return d


class TestChecks(unittest.TestCase):
    def test_a_normal_curve_has_no_anomalies(self):
        for n in sorted(pw.KNOWN_CURVE_LENGTHS):
            self.assertEqual(pw.account_anomalies(_curve(length=n)), [])

    def test_shape_anomalies_are_named(self):
        self.assertIn("length 160", pw.account_anomalies(_curve(length=160)))
        self.assertIn("data past byte 115", pw.account_anomalies(_curve(tail=b"\x01")))
        self.assertTrue(any(a.startswith("discriminator") for a in pw.account_anomalies(_curve(disc=bytes(8)))))

    def test_reserve_offsets(self):
        self.assertIsNone(pw.reserve_anomaly(_dec()))
        self.assertEqual(pw.reserve_anomaly(_dec(real_sol_lamports=9 * 10**9)), "sol offset")
        self.assertEqual(pw.reserve_anomaly(_dec(real_tokens_raw=1)), "token offset")
        # not a check for other kinds: they have their own reserves
        self.assertIsNone(pw.reserve_anomaly(_dec(is_mayhem=True, real_sol_lamports=1)))
        self.assertIsNone(pw.reserve_anomaly(_dec(quote_mint="USDC", real_sol_lamports=1)))
        self.assertIsNone(pw.reserve_anomaly(_dec(complete=True, real_sol_lamports=1)))

    def test_changed_only_reports_watched_keys_that_differ(self):
        base = {"pump_global": "1054:aa", "pump_program_data": "64:bb"}
        self.assertEqual(pw.changed(base, {"pump_global": "1054:aa", "pump_program_data": "64:cc", "new": "x"}),
                         ["pump_program_data 64:bb -> 64:cc"])


class TestWatch(unittest.TestCase):
    def setUp(self):
        self.clock = [1000.0]
        self.w = pw.Watch(now=lambda: self.clock[0])
        self.logged: list[str] = []
        self._p = mock.patch("bot.state.log", side_effect=lambda lvl, msg: self.logged.append(f"{lvl} {msg}"))
        self._p.start()
        mock.patch("bot.journal.emit", lambda *a, **k: None).start()
        mock.patch("bot.health.note", lambda *a, **k: None).start()

    def tearDown(self):
        mock.patch.stopall()

    def test_one_alert_per_kind_per_hour(self):
        self.assertTrue(self.w.alert("account_shape", "length 160"))
        self.assertFalse(self.w.alert("account_shape", "length 161"))
        self.assertTrue(self.w.alert("feed_fields", "x"))
        self.clock[0] += 3601
        self.assertTrue(self.w.alert("account_shape", "length 162"))
        self.assertEqual(sum("CRITICAL" in line for line in self.logged), 3)
        self.assertEqual(self.w.last["account_shape"], "length 162", "the latest detail is kept even when muted")

    def test_reserve_alert_needs_a_sample_and_a_rate(self):
        for _ in range(99):
            self.w.observe_reserves(_dec())
        self.w.observe_reserves(_dec(real_sol_lamports=1))      # 1 of 100 = 1%, not above the threshold
        self.assertNotIn("reserve_offsets", self.w.last)
        self.w.observe_reserves(_dec(real_sol_lamports=1))      # 2 of 101
        self.assertIn("reserve_offsets", self.w.last)

    def test_feed_checks(self):
        self.w.observe_message({"mint": "M", "pool": "pump", "signature": "s"})
        self.assertNotIn("feed_fields", self.w.last)
        self.w.observe_message({"mint": "M", "pool": "pump", "brandNewField": 1})
        self.assertIn("brandNewField", self.w.last["feed_fields"])
        self.w.observe_message({"mint": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v", "pool": "pump"})
        self.assertIn("feed_mint_is_quote", self.w.last)

    def test_curve_key_checks(self):
        self.w.observe_curve_key(pw.PLACEHOLDER_CURVE_KEY, "Derived")
        self.assertEqual(self.w.counts["placeholder"], 1)
        for _ in range(199):
            self.w.observe_curve_key("Derived", "Derived")
        self.w.observe_curve_key("Wrong", "Derived")             # 1 of 200 = 0.5%, not above
        self.assertNotIn("feed_curve_key", self.w.last)
        self.w.observe_curve_key("Wrong", "Derived")             # 2 of 201
        self.assertIn("feed_curve_key", self.w.last)

    def test_watched_accounts_are_deterministic_pdas(self):
        a = pw.watched_accounts()
        self.assertEqual(set(a), {"pump_global", "pump_program_data", "fee_program_data"})
        self.assertEqual(a, pw.watched_accounts())
        self.assertTrue(all(len(v) >= 32 for v in a.values()))


if __name__ == "__main__":
    unittest.main()
