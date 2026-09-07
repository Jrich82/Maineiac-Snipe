"""
Offline tests for paper replay / simulation harness.

Run:
  python -m unittest tests.test_sim_replay -v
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
os.environ["LEARNING_ENABLED"] = "true"
os.environ["LEARNING_MIN_TRADES"] = "5"
os.environ["LEARNING_WINDOW"] = "50"
os.environ["LEARNING_WINDOW_DAYS"] = "30"
os.environ["LEARNING_MAX_SOFT_ADJUST"] = "8"
os.environ["LEARNING_AUTO_APPLY_THRESHOLDS"] = "false"
os.environ["LEARNING_AUTO_APPLY_CAP"] = "5"
os.environ["LEARNING_SOURCE_COOLDOWN_MINUTES"] = "60"
os.environ["LEARNING_SOURCE_TOXIC_EXPECTANCY"] = "-0.05"
os.environ["LEARNING_SOURCE_TOXIC_MIN_TRADES"] = "5"
os.environ["LEARNING_WALLET_MIN_TRADES"] = "3"
os.environ["LEARNING_MAX_WALLET_SOFT_ADJUST"] = "8"
os.environ["SIM_REPLAY_TRADES"] = "12"
os.environ["SIM_SEED"] = "99"
os.environ["SIM_REPLAY_BUY_SOL"] = "0.5"
# This suite exercises sim rows as learner input, which is opt-in since Action 4
os.environ["LEARNING_INCLUDE_SIM"] = "true"


class TestSimReplay(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._db_path = Path(self._tmpdir.name) / "test_sim.db"

        import bot.database as db
        import bot.config as cfg
        cfg.LEARNING_INCLUDE_SIM = True  # opt in: this suite tests sim rows as learner input

        self.db = db
        self.cfg = cfg
        db.DB_DIR = Path(self._tmpdir.name)
        db.DB_PATH = self._db_path
        cfg.LEARNING_ENABLED = True
        cfg.LEARNING_MIN_TRADES = 5
        cfg.LEARNING_WINDOW = 50
        cfg.LEARNING_WINDOW_DAYS = 30
        cfg.LEARNING_MAX_SOFT_ADJUST = 8.0
        cfg.LEARNING_AUTO_APPLY_THRESHOLDS = False
        cfg.LEARNING_AUTO_APPLY_CAP = 5.0
        cfg.SIM_REPLAY_TRADES = 12
        cfg.SIM_SEED = 99
        cfg.SIM_REPLAY_BUY_SOL = 0.5
        cfg.PAPER_STARTING_SOL = 10.0
        cfg.MIN_SCORE = 65
        cfg.ALPHA_MIN_SCORE = 2.0
        db.init_db()

        import importlib
        import bot.learner as learner
        import bot.sim_replay as sim_replay

        importlib.reload(learner)
        importlib.reload(sim_replay)
        self.learner = learner
        self.sim = sim_replay
        self.learner.LEARNING_ENABLED = True
        self.learner.LEARNING_MIN_TRADES = 5
        self.learner.LEARNING_WINDOW = 50
        self.learner.LEARNING_WINDOW_DAYS = 30
        self.learner.LEARNING_MAX_SOFT_ADJUST = 8.0

    def tearDown(self):
        self._tmpdir.cleanup()

    def test_generate_outcomes_and_learner_sees_them(self):
        result = self.sim.run_replay(trades=12, seed=99, refresh=True)
        self.assertTrue(result["ok"])
        self.assertEqual(result["trades_simulated"], 12)
        self.assertGreater(result["wins"] + result["losses"], 0)

        closed = self.db.get_joined_closed_trades(limit=50)
        self.assertGreaterEqual(len(closed), 12)
        self.assertTrue(all(str(r["token_address"]).startswith("sim_") for r in closed[:12]))

        # Features marked sim
        conn = self.db._get_connection()
        n_sim = conn.execute(
            "SELECT COUNT(*) AS n FROM trade_features WHERE is_sim = 1"
        ).fetchone()["n"]
        conn.close()
        self.assertGreaterEqual(n_sim, 12)

        ls = result["learning_summary"]
        self.assertFalse(ls.get("cold_start"), f"expected non-cold-start, got {ls}")
        self.assertGreaterEqual(ls.get("sample_size") or 0, 5)
        # Soft weights should have moved for at least one source
        adjs = ls.get("source_adjustments") or {}
        self.assertTrue(
            any(abs(float(v)) > 0 for v in adjs.values()),
            f"expected non-zero source adjustments, got {adjs}",
        )

    def test_wipe_sim_preserves_real_paper(self):
        # Real (non-sim) paper closed trade
        fid = self.db.save_trade_features(
            token_address="RealMintPaper111",
            symbol="REAL",
            source="pump",
            filter_score=70,
            buy_size_sol=0.5,
            mode="paper",
            is_sim=False,
        )
        self.db.save_trade_outcome(
            feature_id=fid,
            token_address="RealMintPaper111",
            symbol="REAL",
            pnl_sol=0.1,
            pnl_pct=20,
            hold_seconds=100,
            exit_reason="TP",
            is_win=True,
        )
        self.db.save_trade(
            token_address="RealMintPaper111",
            symbol="REAL",
            name="Real",
            side="SELL",
            amount_sol=0.5,
            reason="TP",
            pnl_sol=0.1,
            pnl_pct=20,
            is_paper=True,
            is_sim=False,
        )

        self.sim.run_replay(trades=8, seed=1, refresh=False)
        wiped = self.sim.wipe_sim(refresh=True)
        self.assertGreaterEqual(wiped["features_deleted"], 8)

        closed = self.db.get_joined_closed_trades(limit=50)
        self.assertTrue(any(r["token_address"] == "RealMintPaper111" for r in closed))
        self.assertFalse(any(str(r["token_address"]).startswith("sim_") for r in closed))
        self.assertEqual(self.db.count_sim_features(), 0)

    def test_fixture_load(self):
        fixture = ROOT / "fixtures" / "sim_fixtures.json"
        self.assertTrue(fixture.is_file())
        result = self.sim.run_replay(
            trades=3, seed=2, fixture=str(fixture), refresh=True
        )
        self.assertEqual(result["trades_simulated"], 3)
        self.assertIn("fixture", result["candidate_source"])
        reasons = {r["exit_reason"] for r in result["results"]}
        self.assertTrue(reasons & {"TP", "SL", "TIME", "MANUAL"})

    def test_cli_wipe_and_run(self):
        code = self.sim.main(["--trades", "6", "--seed", "3", "--no-refresh"])
        self.assertEqual(code, 0)
        self.assertGreaterEqual(self.db.count_sim_features(), 6)
        code = self.sim.main(["--wipe-sim", "--no-refresh"])
        self.assertEqual(code, 0)
        self.assertEqual(self.db.count_sim_features(), 0)


if __name__ == "__main__":
    unittest.main()
