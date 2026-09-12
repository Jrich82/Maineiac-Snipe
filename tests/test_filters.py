"""
Offline tests for the fail-closed scorer (bot/filters.py), curve pricing,
Jupiter headers, and Telegram escaping.

Run:
  python -m unittest tests.test_filters -v
"""

from __future__ import annotations

import asyncio
import base64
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

PUMP_MSG = {
    "signature": "s", "mint": "Mint1111111111111111111111111111111111111111", "traderPublicKey": "Dev",
    "txType": "create", "initialBuy": 30_000_000.0, "solAmount": 1.0, "bondingCurveKey": "Curve1",
    "vTokensInBondingCurve": 1_043_000_000.0, "vSolInBondingCurve": 31.0, "marketCapSol": 29.7,
    "name": "Tok", "symbol": "TOK", "uri": "https://x/m.json", "pool": "pump",
}


class TestFailClosedScorer(unittest.TestCase):
    def setUp(self):
        import bot.config as cfg
        cfg.MAX_MARKET_CAP_SOL = 300.0
        cfg.MIN_HOLDERS = 25
        from bot.filters import score_token, is_honeypot
        self.score_token, self.is_honeypot = score_token, is_honeypot

    def test_pumpportal_fields_only_score_market_cap(self):
        """A real PumpPortal message yields exactly one signal: market cap in SOL."""
        import bot.scanner as scanner
        import bot.state as state
        state.reset_for_tests()
        captured = {}
        async def cb(token, **kw):
            captured["t"] = token
        with mock.patch.object(scanner, "AUTO_SNIPE", True), mock.patch.object(scanner, "MIN_SCORE", 5), \
             mock.patch.object(scanner, "notify_high_score_token", mock.AsyncMock()), \
             mock.patch("bot.journal.record_candidate", side_effect=lambda t, **k: t.setdefault("decision_id", "d")):
            asyncio.run(scanner.handle_token(PUMP_MSG, None, cb))
        t = captured["t"]
        self.assertEqual(t["filter_score"], 10)
        self.assertEqual(t["market_cap_sol"], 29.7)
        self.assertIsNone(t["holders"]); self.assertIsNone(t["buy_tax"]); self.assertIsNone(t["lp_locked"])
        self.assertEqual(t["bonding_curve"], "Curve1")
        self.assertAlmostEqual(t["curve_pct"], (1 - 1_043_000_000 / 1_073_000_000) * 100, places=6)
        self.assertNotIn("market_cap", t, "no hard-coded USD conversion")
        state.reset_for_tests()

    def test_missing_tax_and_lp_award_nothing(self):
        score, reasons = self.score_token({"market_cap_sol": 30.0})
        self.assertEqual(score, 10)
        self.assertFalse(any("tax" in r.lower() or "LP locked" in r for r in reasons), reasons)
        # Explicit zeros also earn nothing (absence of tax is not a signal)
        self.assertEqual(self.score_token({"market_cap_sol": 30.0, "buy_tax": 0, "sell_tax": 0})[0], 10)
        # lp_locked True is informational, not points
        self.assertEqual(self.score_token({"market_cap_sol": 30.0, "lp_locked": True})[0], 10)

    def test_explicit_tax_data_still_penalizes(self):
        self.assertEqual(self.score_token({"market_cap_sol": 30.0, "sell_tax": 8})[0], 0)   # 10 - 25 → clamp
        s, r = self.score_token({"market_cap_sol": 30.0, "holders": 100, "sell_tax": 12})
        self.assertEqual(s, 0)  # 10 + 10 - 30
        self.assertTrue(any("Honeypot" in x for x in r))

    def test_market_cap_in_sol_gates_and_usd_is_legacy_only(self):
        self.assertEqual(self.score_token({"market_cap_sol": 301.0})[0], 0)   # -10 → clamp
        self.assertEqual(self.score_token({"market_cap": 20_000})[0], 10)      # legacy USD path
        self.assertEqual(self.score_token({"market_cap_sol": 30.0, "market_cap": 9_999_999})[0], 10)  # SOL wins

    def test_holders_scored_only_when_reported(self):
        self.assertEqual(self.score_token({"market_cap_sol": 30.0, "holders": 0})[0], 0)   # reported zero → -10
        self.assertEqual(self.score_token({"market_cap_sol": 30.0, "holders": 60})[0], 20)
        self.assertEqual(self.score_token({"market_cap_sol": 30.0, "holders": None})[0], 10)

    def test_pump_token_cannot_reach_default_gate(self):
        best = self.score_token({"market_cap_sol": 10.0, "holders": None, "buy_tax": None, "sell_tax": None,
                                 "lp_locked": None})[0]
        self.assertLess(best, 65)

    def test_honeypot_unknown_when_no_data(self):
        self.assertFalse(self.is_honeypot({}))
        self.assertFalse(self.is_honeypot({"buy_tax": None, "sell_tax": None}))
        self.assertTrue(self.is_honeypot({"sell_tax": 95}))
        self.assertTrue(self.is_honeypot({"buy_tax": 30, "sell_tax": 30}))


class TestCurvePricing(unittest.TestCase):
    @staticmethod
    def _curve(v_tok, v_sol, complete=False):
        raw = bytearray(151)
        raw[0:8] = bytes.fromhex("17b7f83760d8ac60")   # the BondingCurve discriminator
        struct.pack_into("<QQQQQ", raw, 8, v_tok, v_sol, 0, 0, 10**15)
        raw[48] = 1 if complete else 0
        return {"data": [base64.b64encode(bytes(raw)).decode(), "base64"]}

    def test_curve_price_used_when_available(self):
        import bot.trader as trader
        acct = self._curve(1_073_000_000 * 10**6, 30 * 10**9)
        with mock.patch("bot.journal.fetch_accounts", mock.AsyncMock(return_value=[acct])), \
             mock.patch.object(trader, "_jupiter_price", mock.AsyncMock(return_value=999.0)) as jup:
            p = asyncio.run(trader.get_token_price("Mint", bonding_curve="Curve1"))
        self.assertAlmostEqual(p, 30 / (1_073_000_000 * 10**6), places=24)  # SOL per raw unit (6 decimals)
        jup.assert_not_awaited()

    def test_completed_curve_falls_back_to_jupiter(self):
        import bot.trader as trader
        acct = self._curve(1_073_000_000 * 10**6, 30 * 10**9, complete=True)
        with mock.patch("bot.journal.fetch_accounts", mock.AsyncMock(return_value=[acct])), \
             mock.patch.object(trader, "_jupiter_price", mock.AsyncMock(return_value=1.5e-12)):
            p = asyncio.run(trader.get_token_price("Mint", bonding_curve="Curve1"))
        self.assertEqual(p, 1.5e-12)

    def test_missing_curve_falls_back_and_no_curve_skips_rpc(self):
        import bot.trader as trader
        with mock.patch("bot.journal.fetch_accounts", mock.AsyncMock(return_value=[None])) as fa, \
             mock.patch.object(trader, "_jupiter_price", mock.AsyncMock(return_value=None)):
            self.assertIsNone(asyncio.run(trader.get_token_price("Mint", bonding_curve="Curve1")))
            fa.assert_awaited_once()
            fa.reset_mock()
            asyncio.run(trader.get_token_price("Mint"))
            fa.assert_not_awaited()

    def test_price_units_match_paper_entry(self):
        """Curve price (SOL/raw) must be the same unit as compute_entry_price, or TP/SL are wrong."""
        from bot.paper_broker import compute_entry_price
        v_tok, v_sol = 1_000_000 * 10**6, int(0.5 * 1e9)  # 0.5 SOL buys 1M tokens at the curve mid
        curve_price = (v_sol / 1e9) / v_tok
        self.assertAlmostEqual(curve_price / compute_entry_price(0.5, v_tok), 1.0, places=9)


class TestJupiterHeadersAnd429(unittest.TestCase):
    def test_headers_only_when_key_set(self):
        import bot.config as cfg
        with mock.patch.object(cfg, "JUPITER_API_KEY", ""):
            self.assertEqual(cfg.jupiter_headers(), {})
        with mock.patch.object(cfg, "JUPITER_API_KEY", "k123"):
            self.assertEqual(cfg.jupiter_headers(), {"x-api-key": "k123"})

    def test_429_on_price_poll_returns_none_and_logs_once(self):
        import httpx
        import bot.trader as trader
        import bot.state as state
        trader._last_429_log = None
        transport = httpx.MockTransport(lambda req: httpx.Response(429, json={"error": "[API Gateway] Too many requests"}))
        state._logs.clear()
        with mock.patch.object(trader, "HTTP_TRANSPORT", transport), mock.patch("time.monotonic", return_value=5.0):
            self.assertIsNone(asyncio.run(trader._jupiter_price("Mint")))
            self.assertIsNone(asyncio.run(trader._jupiter_price("Mint")))
        warns = [l for l in state.get_logs() if "429" in l["msg"]]
        self.assertEqual(len(warns), 1)


class TestTelegramEscaping(unittest.TestCase):
    def test_deployer_controlled_symbol_is_escaped(self):
        from bot import notifications
        sent = {}
        async def fake_send(msg):
            sent["msg"] = msg; return True
        token = {"symbol": '<a href="https://evil.example">Claim</a>', "score": 90, "market_cap_sol": 12.5,
                 "address": "Mint<script>", "score_reasons": ["MC 12.5 SOL ✅", "<b>x</b>"]}
        with mock.patch.object(notifications, "send_telegram", fake_send):
            asyncio.run(notifications.notify_high_score_token(token))
        self.assertNotIn('<a href="https://evil.example">', sent["msg"])
        self.assertIn("&lt;a href=", sent["msg"])
        self.assertIn("&lt;b&gt;x&lt;/b&gt;", sent["msg"])
        self.assertIn("12.5 SOL", sent["msg"])
        # Our own markup survives
        self.assertIn("<b>HIGH SCORE TOKEN:", sent["msg"])


if __name__ == "__main__":
    unittest.main()
