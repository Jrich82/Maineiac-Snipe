"""
Offline tests for the hard loss limits (bot/limits.py).

Run:
  python -m unittest tests.test_limits -v
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ["PAPER_MODE"] = "true"
os.environ["CONFIRM_LIVE"] = ""


class TestLimits(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        import bot.database as db
        import bot.config as cfg
        db.DB_DIR = Path(self._tmpdir.name)
        db.DB_PATH = Path(self._tmpdir.name) / "test_limits.db"
        db.init_db()
        self.db, self.cfg = db, cfg
        cfg.MAX_POSITION_SOL = 1.0
        cfg.MAX_TOTAL_EXPOSURE_SOL = 2.0
        cfg.MAX_DAILY_LOSS_SOL = 1.0
        import bot.state as state
        state._positions.clear()
        self.state = state
        from bot import limits
        self.limits = limits

    def tearDown(self):
        self.state._positions.clear()
        self._tmpdir.cleanup()

    def _open(self, addr, amount, paper=True):
        self.state._positions[addr] = {"address": addr, "symbol": addr[:4], "amount_sol": amount, "paper": paper}

    def test_per_buy_cap(self):
        ok, reason = self.limits.check_buy(1.5, is_paper=True)
        self.assertFalse(ok); self.assertIn("MAX_POSITION_SOL", reason)
        ok, _ = self.limits.check_buy(1.0, is_paper=True)
        self.assertTrue(ok)

    def test_rejects_non_positive_and_garbage(self):
        for bad in (0, -0.1, "abc", None):
            ok, _ = self.limits.check_buy(bad, is_paper=True)
            self.assertFalse(ok, bad)

    def test_total_exposure_cap_counts_same_mode_only(self):
        self._open("A" * 44, 0.9, paper=True)
        self._open("B" * 44, 0.9, paper=True)
        self._open("C" * 44, 5.0, paper=False)  # live position: ignored in paper mode
        ok, reason = self.limits.check_buy(0.5, is_paper=True)
        self.assertFalse(ok); self.assertIn("MAX_TOTAL_EXPOSURE_SOL", reason)
        ok, _ = self.limits.check_buy(0.2, is_paper=True)
        self.assertTrue(ok)

    def test_daily_loss_cap_persists_via_trades_table(self):
        # Two losing paper sells today totalling -1.0 SOL
        for i in range(2):
            self.db.save_trade(token_address=f"L{i}" * 22, symbol="L", name="", side="SELL",
                               amount_sol=0.5, pnl_sol=-0.5, pnl_pct=-100, is_paper=True)
        ok, reason = self.limits.check_buy(0.1, is_paper=True)
        self.assertFalse(ok); self.assertIn("MAX_DAILY_LOSS_SOL", reason)
        # Live mode is a separate ledger
        ok, _ = self.limits.check_buy(0.1, is_paper=False)
        self.assertTrue(ok)
        # A new process sees the same cap (nothing in memory)
        self.assertLessEqual(self.limits.realized_pnl_today_sol(is_paper=True), -1.0)

    def test_daily_loss_ignores_sim_rows_and_buys(self):
        self.db.save_trade(token_address="sim_x", symbol="S", name="", side="SELL",
                           amount_sol=0.5, pnl_sol=-5.0, is_paper=True, is_sim=True)
        self.db.save_trade(token_address="B" * 44, symbol="B", name="", side="BUY",
                           amount_sol=0.5, pnl_sol=-5.0, is_paper=True)
        ok, _ = self.limits.check_buy(0.1, is_paper=True)
        self.assertTrue(ok)

    def test_yesterdays_losses_do_not_count(self):
        conn = self.db._get_connection()
        conn.execute(
            "INSERT INTO trades (token_address, symbol, side, amount_sol, pnl_sol, created_at, is_paper) "
            "VALUES (?, ?, 'SELL', 0.5, -3.0, ?, 1)",
            ("Y" * 44, "Y", "2000-01-01T12:00:00"),
        )
        conn.commit(); conn.close()
        ok, _ = self.limits.check_buy(0.1, is_paper=True)
        self.assertTrue(ok)

    def test_env_cannot_disable_caps(self):
        from bot.config import _positive_float
        with mock.patch.dict(os.environ, {"MAX_DAILY_LOSS_SOL": "0"}):
            self.assertEqual(_positive_float("MAX_DAILY_LOSS_SOL", 1.0), 1.0)
        with mock.patch.dict(os.environ, {"MAX_DAILY_LOSS_SOL": "-4"}):
            self.assertEqual(_positive_float("MAX_DAILY_LOSS_SOL", 1.0), 1.0)
        with mock.patch.dict(os.environ, {"MAX_DAILY_LOSS_SOL": "nope"}):
            self.assertEqual(_positive_float("MAX_DAILY_LOSS_SOL", 1.0), 1.0)
        with mock.patch.dict(os.environ, {"MAX_DAILY_LOSS_SOL": "0.25"}):
            self.assertEqual(_positive_float("MAX_DAILY_LOSS_SOL", 1.0), 0.25)

    def test_execute_snipe_is_gated_in_paper_mode(self):
        """The cap is enforced inside execute_snipe, i.e. for every caller."""
        import asyncio
        import bot.sniper as sniper
        sniper._sniped.clear()
        self.cfg.MAX_POSITION_SOL = 0.2
        token = {"address": "G" * 44, "symbol": "GATE", "name": "Gate", "score": 100, "source": "manual"}
        with mock.patch.object(sniper, "is_paper_mode", return_value=True), \
             mock.patch.object(sniper, "notify_snipe", mock.AsyncMock()):
            result = asyncio.run(sniper.execute_snipe(token, amount_sol=0.5))
        self.assertIsNone(result)
        self.assertEqual(self.state.get_positions(), [])

    def test_state_payload(self):
        self._open("A" * 44, 0.5, paper=True)
        st = self.limits.get_state()
        self.assertEqual(st["open_exposure_sol"], 0.5)
        self.assertEqual(st["exposure_headroom_sol"], 1.5)
        self.assertFalse(st["daily_loss_hit"])


if __name__ == "__main__":
    unittest.main()
