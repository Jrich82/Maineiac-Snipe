"""
Offline unit tests for the learning-aware risk governor.
Uses a temporary SQLite DB — no network, no .env secrets.

Run:
  python -m unittest tests.test_risk_governor -v
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ["PAPER_MODE"] = "true"
os.environ["CONFIRM_LIVE"] = ""
os.environ["LEARNING_ENABLED"] = "true"
os.environ["RISK_GOVERNOR_ENABLED"] = "true"
os.environ["RISK_MAX_DRAWDOWN_SOL"] = "0.5"
os.environ["RISK_LOSS_STREAK"] = "3"
os.environ["RISK_COOLDOWN_MINUTES"] = "30"
os.environ["RISK_SIZE_MULTIPLIER_FLOOR"] = "0.25"
os.environ["RISK_MAX_OPEN_POSITIONS"] = "5"
os.environ["RISK_STRESSED_MAX_OPEN"] = "1"


class TestRiskGovernor(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._db_path = Path(self._tmpdir.name) / "test_risk.db"

        import bot.database as db
        import bot.config as cfg

        self.db = db
        self.cfg = cfg
        db.DB_DIR = Path(self._tmpdir.name)
        db.DB_PATH = self._db_path
        cfg.PAPER_STARTING_SOL = 10.0
        cfg.RISK_GOVERNOR_ENABLED = True
        cfg.RISK_MAX_DRAWDOWN_SOL = 0.5
        cfg.RISK_LOSS_STREAK = 3
        cfg.RISK_COOLDOWN_MINUTES = 30
        cfg.RISK_SIZE_MULTIPLIER_FLOOR = 0.25
        cfg.RISK_MAX_OPEN_POSITIONS = 5
        cfg.RISK_STRESSED_MAX_OPEN = 1
        cfg.LEARNING_WINDOW = 50
        cfg.LEARNING_WINDOW_DAYS = 30
        db.init_db()

        import importlib
        import bot.risk_governor as rg
        importlib.reload(rg)
        self.rg = rg
        self.rg.RISK_GOVERNOR_ENABLED = True
        self.rg.RISK_MAX_DRAWDOWN_SOL = 0.5
        self.rg.RISK_LOSS_STREAK = 3
        self.rg.RISK_COOLDOWN_MINUTES = 30
        self.rg.RISK_SIZE_MULTIPLIER_FLOOR = 0.25
        self.rg.RISK_MAX_OPEN_POSITIONS = 5
        self.rg.RISK_STRESSED_MAX_OPEN = 1
        self.rg.LEARNING_WINDOW = 50
        self.rg.LEARNING_WINDOW_DAYS = 30
        self.rg.PAPER_STARTING_SOL = 10.0

    def tearDown(self):
        self._tmpdir.cleanup()

    def _seed(self, pnls: list[float], hours_ago_start: float = 5.0):
        """Seed closed trades oldest→newest with given PnL sequence."""
        rows_meta = []
        for i, pnl in enumerate(pnls):
            hours_ago = hours_ago_start - i * 0.2
            opened = (datetime.utcnow() - timedelta(hours=hours_ago + 0.5)).isoformat()
            closed = (datetime.utcnow() - timedelta(hours=hours_ago)).isoformat()
            addr = f"risk_mint_{i}_{pnl}"
            fid = self.db.save_trade_features(
                token_address=addr,
                symbol=f"R{i}",
                source="pump",
                filter_score=70,
                alpha_score=None,
                market_cap=10000,
                holders=40,
                buy_tax=0,
                sell_tax=0,
                lp_locked=True,
                buy_size_sol=0.5,
                mode="paper",
                opened_at=opened,
            )
            self.db.save_trade_outcome(
                feature_id=fid,
                token_address=addr,
                symbol=f"R{i}",
                pnl_sol=pnl,
                pnl_pct=pnl / 0.5 * 100,
                hold_seconds=600,
                exit_reason="TP" if pnl > 0 else "SL",
                is_win=pnl > 0,
                closed_at=closed,
            )
            rows_meta.append({"pnl_sol": pnl, "is_win": pnl > 0, "closed_at": closed, "feature_id": fid})
        return rows_meta

    def test_loss_streak_triggers_size_cut_and_pause(self):
        self._seed([0.1, -0.1, -0.1, -0.1])  # streak 3
        st = self.rg.evaluate()
        self.assertTrue(st["ok"])
        self.assertTrue(st["stressed"])
        self.assertTrue(st["paused_auto"])
        self.assertEqual(st["loss_streak"], 3)
        self.assertAlmostEqual(st["size_multiplier"], 0.25)
        self.assertEqual(st["max_open_positions"], 1)
        self.assertIsNotNone(st["cooldown_until"])

        allowed, reason, mult = self.rg.check_before_buy(auto=True)
        self.assertFalse(allowed)
        self.assertIn("risk_governor", reason)
        self.assertAlmostEqual(mult, 0.25)
        self.assertAlmostEqual(self.rg.apply_size_multiplier(1.0), 0.25)

    def test_drawdown_triggers_size_cut_and_pause(self):
        # Peak at 10.4 then drop by 0.6 (>= 0.5 threshold)
        self._seed([0.2, 0.2, -0.3, -0.3])
        st = self.rg.evaluate()
        self.assertTrue(st["stressed"])
        self.assertGreaterEqual(st["drawdown_sol"], 0.5)
        self.assertTrue(st["paused_auto"])
        self.assertAlmostEqual(st["size_multiplier"], 0.25)
        self.assertEqual(st["max_open_positions"], 1)

    def test_recovery_clears_after_cooldown(self):
        self._seed([-0.1, -0.1, -0.1])  # trigger streak
        st1 = self.rg.evaluate()
        self.assertTrue(st1["paused_auto"])
        until = st1["cooldown_until"]
        self.assertIsNotNone(until)

        # Add wins so streak/drawdown recover, but freeze time inside cooldown
        self._seed([0.5, 0.5], hours_ago_start=0.5)

        # Still inside cooldown → still restricted
        st2 = self.rg.evaluate()
        self.assertTrue(st2["restricted"] or st2["paused_auto"])

        # Jump past cooldown with recovered book
        past = datetime.utcnow() + timedelta(minutes=60)
        with mock.patch.object(self.rg, "_utcnow", return_value=past):
            # Also make stored cooldown look expired by clearing via evaluate path
            st3 = self.rg.evaluate()
            self.assertFalse(st3["stressed"], msg=st3)
            self.assertFalse(st3["paused_auto"], msg=st3)
            self.assertAlmostEqual(st3["size_multiplier"], 1.0)
            self.assertEqual(st3["max_open_positions"], 5)
            self.assertIsNone(st3["cooldown_until"])

        allowed, reason, mult = self.rg.check_before_buy(auto=True)
        self.assertTrue(allowed)
        self.assertAlmostEqual(mult, 1.0)

    def test_disabled_governor_is_noop(self):
        self._seed([-0.2, -0.2, -0.2])
        self.rg.RISK_GOVERNOR_ENABLED = False
        st = self.rg.evaluate()
        self.assertFalse(st["enabled"])
        self.assertFalse(st["paused_auto"])
        self.assertAlmostEqual(st["size_multiplier"], 1.0)
        allowed, _, mult = self.rg.check_before_buy(auto=True)
        self.assertTrue(allowed)
        self.assertAlmostEqual(mult, 1.0)

    def test_compute_helpers(self):
        rows = [
            {"pnl_sol": 0.5, "is_win": True, "closed_at": "2026-01-01T01:00:00", "feature_id": 1},
            {"pnl_sol": -0.2, "is_win": False, "closed_at": "2026-01-01T02:00:00", "feature_id": 2},
            {"pnl_sol": -0.2, "is_win": False, "closed_at": "2026-01-01T03:00:00", "feature_id": 3},
        ]
        self.assertEqual(self.rg.compute_loss_streak(rows), 2)
        dd = self.rg.compute_drawdown_sol(rows, starting_equity=10.0)
        # peak 10.5, equity 10.1 → dd 0.4
        self.assertAlmostEqual(dd["drawdown_sol"], 0.4, places=5)


if __name__ == "__main__":
    unittest.main()
