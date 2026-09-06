"""
Offline unit tests for continuous learning / history-based improvement.
Uses a temporary SQLite DB — no network, no .env secrets.

Run:
  python -m unittest tests.test_learner -v
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Force paper + learning before bot imports
os.environ["PAPER_MODE"] = "true"
os.environ["CONFIRM_LIVE"] = ""
os.environ["LEARNING_ENABLED"] = "true"
os.environ["LEARNING_MIN_TRADES"] = "5"
os.environ["LEARNING_WINDOW"] = "50"
os.environ["LEARNING_WINDOW_DAYS"] = "30"
os.environ["LEARNING_MAX_SOFT_ADJUST"] = "8"


class TestLearner(unittest.TestCase):
    def setUp(self):
        # Isolate DB to a temp file for every test
        self._tmpdir = tempfile.TemporaryDirectory()
        self._db_path = Path(self._tmpdir.name) / "test_learn.db"

        import bot.database as db
        import bot.config as cfg

        self.db = db
        self.cfg = cfg
        db.DB_DIR = Path(self._tmpdir.name)
        db.DB_PATH = self._db_path
        cfg.LEARNING_ENABLED = True
        cfg.LEARNING_MIN_TRADES = 5
        cfg.LEARNING_WINDOW = 50
        cfg.LEARNING_WINDOW_DAYS = 30
        cfg.LEARNING_MAX_SOFT_ADJUST = 8.0
        db.init_db()

        # Fresh import of learner against patched DB
        import importlib
        import bot.learner as learner
        importlib.reload(learner)
        self.learner = learner

    def tearDown(self):
        self._tmpdir.cleanup()

    def _seed_closed(
        self,
        source: str,
        filter_score: float,
        pnl_sol: float,
        n: int = 1,
        alpha_score: float | None = None,
        hours_ago: float = 1.0,
    ):
        for i in range(n):
            opened = (datetime.utcnow() - timedelta(hours=hours_ago + i)).isoformat()
            closed = (datetime.utcnow() - timedelta(hours=hours_ago / 2 + i * 0.1)).isoformat()
            fid = self.db.save_trade_features(
                token_address=f"mint_{source}_{i}_{pnl_sol}",
                symbol=f"{source.upper()}{i}",
                source=source,
                filter_score=filter_score,
                alpha_score=alpha_score,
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
                token_address=f"mint_{source}_{i}_{pnl_sol}",
                symbol=f"{source.upper()}{i}",
                pnl_sol=pnl_sol,
                pnl_pct=pnl_sol / 0.5 * 100,
                hold_seconds=3600,
                exit_reason="TP" if pnl_sol > 0 else "SL",
                is_win=pnl_sol > 0,
                closed_at=closed,
            )

    def test_cold_start_keeps_zero_adjustments(self):
        """Fewer than LEARNING_MIN_TRADES → no source boosts/penalties."""
        self._seed_closed("pump", 70, 0.1, n=2)
        self._seed_closed("alpha", 80, -0.1, n=2)
        result = self.learner.update_from_history()
        self.assertTrue(result["ok"])
        self.assertTrue(result["cold_start"])
        for src, adj in result["source_adjustments"].items():
            self.assertEqual(adj, 0.0, f"expected 0 adj for {src} on cold start")
        # apply_source_adjustment is identity-ish (0 adj)
        self.assertEqual(self.learner.apply_source_adjustment(70, "pump"), 70)

    def test_winning_source_gets_positive_adjustment(self):
        """After enough sample, winning alpha should get boost vs losing pump."""
        # 6 alpha wins, 6 pump losses — clears MIN_TRADES=5
        self._seed_closed("alpha", 75, 0.2, n=6, alpha_score=5.0)
        self._seed_closed("pump", 70, -0.15, n=6)
        result = self.learner.update_from_history()
        self.assertTrue(result["ok"])
        self.assertFalse(result["cold_start"])
        self.assertGreaterEqual(result["sample_size"], 10)

        alpha_adj = result["source_adjustments"].get("alpha", 0)
        pump_adj = result["source_adjustments"].get("pump", 0)
        self.assertGreater(alpha_adj, pump_adj)
        self.assertGreater(alpha_adj, 0)
        self.assertLess(pump_adj, 0)

        # Soft apply moves score in expected direction
        boosted = self.learner.apply_source_adjustment(70, "alpha")
        penalized = self.learner.apply_source_adjustment(70, "pump")
        self.assertGreater(boosted, 70)
        self.assertLess(penalized, 70)

    def test_weights_persist_and_summary_exposes_recommendations(self):
        self._seed_closed("alpha", 80, 0.25, n=5, alpha_score=6.0)
        self._seed_closed("pump", 60, -0.2, n=5)
        summary = self.learner.get_learning_summary()
        self.assertTrue(summary.get("ok"))
        self.assertIn("recommendations", summary)
        self.assertIn("min_score", summary["recommendations"])
        self.assertIn("alpha_min_score", summary["recommendations"])
        self.assertFalse(summary["recommendations"]["rewrites_env"])
        self.assertIn("disclaimer", summary)
        # Weights table populated
        weights = self.db.get_all_learned_weights()
        self.assertIn("source_adj:alpha", weights)
        self.assertIn("source_adj:pump", weights)

    def test_normalize_source_aliases(self):
        self.assertEqual(self.learner.normalize_source("pump.fun"), "pump")
        self.assertEqual(self.learner.normalize_source("maineiac-alpha"), "alpha")
        self.assertEqual(self.learner.normalize_source("COPY"), "copy")

    def test_entry_exit_hooks_via_save_trade(self):
        """Position open → features; SELL save_trade → outcome + weight refresh."""
        from bot.learner import record_entry_from_position

        pos = {
            "address": "HookMint111",
            "symbol": "HOOK",
            "score": 72,
            "source": "pump.fun",
            "market_cap": 8000,
            "holders": 30,
            "buy_tax": 0,
            "sell_tax": 0,
            "lp_locked": True,
            "amount_sol": 0.5,
            "paper": True,
            "created_at": datetime.utcnow().isoformat(),
        }
        fid = record_entry_from_position(pos)
        self.assertIsNotNone(fid)
        open_feat = self.db.find_open_feature("HookMint111")
        self.assertIsNotNone(open_feat)
        self.assertEqual(open_feat["source"], "pump")

        # Enough prior history so refresh isn't a no-op cold wall
        self._seed_closed("alpha", 80, 0.3, n=5, alpha_score=4.0)
        self._seed_closed("pump", 65, -0.2, n=4)

        trade_id = self.db.save_trade(
            token_address="HookMint111",
            symbol="HOOK",
            name="Hook",
            side="SELL",
            amount_sol=0.5,
            reason="TP",
            pnl_sol=0.4,
            pnl_pct=80,
            is_paper=True,
        )
        self.assertGreater(trade_id, 0)
        # Feature should now be closed
        self.assertIsNone(self.db.find_open_feature("HookMint111"))
        closed = self.db.get_joined_closed_trades(limit=20)
        self.assertTrue(any(r["token_address"] == "HookMint111" for r in closed))

    def test_disabled_learning_is_noop(self):
        self.cfg.LEARNING_ENABLED = False
        import importlib
        importlib.reload(self.learner)
        # reload resets module-level imports of config constants — patch again
        self.learner.LEARNING_ENABLED = False
        result = self.learner.update_from_history()
        self.assertTrue(result["ok"])
        self.assertFalse(result["enabled"])
        self.assertEqual(self.learner.apply_source_adjustment(65, "alpha"), 65)


if __name__ == "__main__":
    unittest.main()
