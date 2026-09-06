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
os.environ["LEARNING_AUTO_APPLY_THRESHOLDS"] = "false"
os.environ["LEARNING_AUTO_APPLY_CAP"] = "5"
os.environ["LEARNING_SOURCE_COOLDOWN_MINUTES"] = "60"
os.environ["LEARNING_SOURCE_TOXIC_EXPECTANCY"] = "-0.05"
os.environ["LEARNING_SOURCE_TOXIC_MIN_TRADES"] = "5"
os.environ["LEARNING_WALLET_MIN_TRADES"] = "3"
os.environ["LEARNING_MAX_WALLET_SOFT_ADJUST"] = "8"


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
        cfg.LEARNING_AUTO_APPLY_THRESHOLDS = False
        cfg.LEARNING_AUTO_APPLY_CAP = 5.0
        cfg.LEARNING_SOURCE_COOLDOWN_MINUTES = 60
        cfg.LEARNING_SOURCE_TOXIC_EXPECTANCY = -0.05
        cfg.LEARNING_SOURCE_TOXIC_MIN_TRADES = 5
        cfg.LEARNING_WALLET_MIN_TRADES = 3
        cfg.LEARNING_MAX_WALLET_SOFT_ADJUST = 8.0
        cfg.MIN_SCORE = 65
        cfg.ALPHA_MIN_SCORE = 2.0
        cfg.PAPER_STARTING_SOL = 10.0
        db.init_db()

        # Fresh import of learner against patched DB
        import importlib
        import bot.learner as learner
        importlib.reload(learner)
        self.learner = learner
        # Keep learner module constants in sync with patched config
        self.learner.LEARNING_ENABLED = cfg.LEARNING_ENABLED
        self.learner.LEARNING_MIN_TRADES = cfg.LEARNING_MIN_TRADES
        self.learner.LEARNING_WINDOW = cfg.LEARNING_WINDOW
        self.learner.LEARNING_WINDOW_DAYS = cfg.LEARNING_WINDOW_DAYS
        self.learner.LEARNING_MAX_SOFT_ADJUST = cfg.LEARNING_MAX_SOFT_ADJUST
        self.learner.LEARNING_AUTO_APPLY_THRESHOLDS = cfg.LEARNING_AUTO_APPLY_THRESHOLDS
        self.learner.LEARNING_AUTO_APPLY_CAP = cfg.LEARNING_AUTO_APPLY_CAP
        self.learner.LEARNING_SOURCE_COOLDOWN_MINUTES = cfg.LEARNING_SOURCE_COOLDOWN_MINUTES
        self.learner.LEARNING_SOURCE_TOXIC_EXPECTANCY = cfg.LEARNING_SOURCE_TOXIC_EXPECTANCY
        self.learner.LEARNING_SOURCE_TOXIC_MIN_TRADES = cfg.LEARNING_SOURCE_TOXIC_MIN_TRADES
        self.learner.LEARNING_WALLET_MIN_TRADES = cfg.LEARNING_WALLET_MIN_TRADES
        self.learner.LEARNING_MAX_WALLET_SOFT_ADJUST = cfg.LEARNING_MAX_WALLET_SOFT_ADJUST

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
        hour_utc: int | None = None,
        day_of_week: int | None = None,
        liquidity: float = 0,
        market_cap: float = 10000,
        copy_wallet: str = "",
    ):
        for i in range(n):
            opened = (datetime.utcnow() - timedelta(hours=hours_ago + i)).isoformat()
            closed = (datetime.utcnow() - timedelta(hours=hours_ago / 2 + i * 0.1)).isoformat()
            fid = self.db.save_trade_features(
                token_address=f"mint_{source}_{i}_{pnl_sol}_{hours_ago}_{copy_wallet[:6]}",
                symbol=f"{source.upper()}{i}",
                source=source,
                filter_score=filter_score,
                alpha_score=alpha_score,
                market_cap=market_cap,
                holders=40,
                buy_tax=0,
                sell_tax=0,
                lp_locked=True,
                buy_size_sol=0.5,
                mode="paper",
                opened_at=opened,
                hour_utc=hour_utc,
                day_of_week=day_of_week,
                liquidity=liquidity,
                copy_wallet=copy_wallet,
            )
            self.db.save_trade_outcome(
                feature_id=fid,
                token_address=f"mint_{source}_{i}_{pnl_sol}_{hours_ago}_{copy_wallet[:6]}",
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


    def test_richer_feature_persistence(self):
        """hour_utc / day_of_week / liquidity persist and appear in joined rows + slices."""
        opened = datetime(2026, 9, 6, 15, 30, 0)  # Sunday=6 in weekday()? Sep 6 2026 is Sunday ? weekday 6
        pos = {
            "address": "RichMint001",
            "symbol": "RICH",
            "score": 77,
            "filter_score": 70,
            "source": "pump.fun",
            "market_cap": 12000,
            "holders": 55,
            "buy_tax": 0,
            "sell_tax": 0,
            "lp_locked": True,
            "amount_sol": 0.5,
            "paper": True,
            "liquidity": 42.5,
            "curve_pct": 12.0,
            "created_at": opened.isoformat(),
        }
        fid = self.learner.record_entry_from_position(pos)
        self.assertIsNotNone(fid)
        feat = self.db.find_open_feature("RichMint001")
        self.assertIsNotNone(feat)
        self.assertEqual(feat["hour_utc"], 15)
        self.assertEqual(feat["day_of_week"], opened.weekday())
        self.assertAlmostEqual(float(feat["liquidity"]), 42.5)
        self.assertAlmostEqual(float(feat["curve_pct"]), 12.0)

        self.db.save_trade_outcome(
            feature_id=fid,
            token_address="RichMint001",
            symbol="RICH",
            pnl_sol=0.1,
            pnl_pct=20,
            hold_seconds=100,
            exit_reason="TP",
            is_win=True,
        )
        # Seed enough for non-cold summary
        self._seed_closed("alpha", 80, 0.2, n=5, hour_utc=10, day_of_week=1, liquidity=80)
        summary = self.learner.get_learning_summary()
        self.assertIn("per_hour", summary)
        self.assertIn("per_day_of_week", summary)
        self.assertIn("per_liquidity", summary)
        joined = self.db.get_joined_closed_trades(limit=50)
        rich = next(r for r in joined if r["token_address"] == "RichMint001")
        self.assertEqual(rich["hour_utc"], 15)
        self.assertAlmostEqual(float(rich["liquidity"]), 42.5)

    def test_auto_apply_caps_never_exceed_cap(self):
        """When auto-apply on, effective score stays within base +/- cap."""
        self.cfg.LEARNING_AUTO_APPLY_THRESHOLDS = True
        self.cfg.LEARNING_AUTO_APPLY_CAP = 5.0
        self.cfg.MIN_SCORE = 65
        self.cfg.ALPHA_MIN_SCORE = 2.0
        # Reload learner constants
        self.learner.LEARNING_AUTO_APPLY_THRESHOLDS = True
        self.learner.LEARNING_AUTO_APPLY_CAP = 5.0
        self.learner.MIN_SCORE = 65
        self.learner.ALPHA_MIN_SCORE = 2.0
        self.learner.LEARNING_MIN_TRADES = 5

        # Enough sample; force extreme recommendations via direct weight upsert after update
        self._seed_closed("alpha", 90, 0.3, n=6, alpha_score=6.0)
        self._seed_closed("pump", 55, -0.2, n=6)
        result = self.learner.update_from_history()
        self.assertFalse(result["cold_start"])

        # Manually set wild recommendations beyond cap
        self.db.upsert_learned_weight("rec_min_score", 100.0)
        self.db.upsert_learned_weight("rec_alpha_min_score", 50.0)
        self.db.upsert_learned_weight("sample_size", 20.0)

        eff_min = self.learner.get_effective_min_score()
        eff_alpha = self.learner.get_effective_alpha_min_score()
        self.assertEqual(eff_min, 70)  # 65 + 5
        self.assertAlmostEqual(eff_alpha, 7.0)  # 2 + 5

        # Downside cap
        self.db.upsert_learned_weight("rec_min_score", 10.0)
        self.db.upsert_learned_weight("rec_alpha_min_score", 0.0)
        self.assertEqual(self.learner.get_effective_min_score(), 60)  # 65 - 5
        self.assertAlmostEqual(self.learner.get_effective_alpha_min_score(), 0.0)  # 2 - 5 = -3? wait clamp to 2-5=-3
        # alpha base 2, cap 5 ? lo = -3; target 0 ? 0
        self.assertAlmostEqual(self.learner.get_effective_alpha_min_score(), 0.0)

        # Disabled auto-apply returns config defaults
        self.cfg.LEARNING_AUTO_APPLY_THRESHOLDS = False
        self.learner.LEARNING_AUTO_APPLY_THRESHOLDS = False
        self.assertEqual(self.learner.get_effective_min_score(), 65)
        self.assertAlmostEqual(self.learner.get_effective_alpha_min_score(), 2.0)

    def test_equity_curve_math(self):
        """Equity starts at PAPER_STARTING_SOL and accumulates pnl chronologically."""
        self.learner.PAPER_STARTING_SOL = 10.0
        rows = [
            {"closed_at": "2026-09-01T12:00:00", "pnl_sol": 0.5, "feature_id": 1},
            {"closed_at": "2026-09-02T12:00:00", "pnl_sol": -0.2, "feature_id": 2},
            {"closed_at": "2026-09-03T12:00:00", "pnl_sol": 0.1, "feature_id": 3},
        ]
        # Feed out of order to ensure sort
        shuffled = [rows[1], rows[2], rows[0]]
        curve = self.learner.build_equity_curve(shuffled, starting_equity=10.0)
        self.assertEqual(len(curve), 3)
        self.assertEqual(curve[0]["t"], "2026-09-01T12:00:00")
        self.assertAlmostEqual(curve[0]["equity_sol"], 10.5)
        self.assertAlmostEqual(curve[1]["equity_sol"], 10.3)
        self.assertAlmostEqual(curve[2]["equity_sol"], 10.4)

        # Empty ? []
        self.assertEqual(self.learner.build_equity_curve([], starting_equity=10.0), [])

        # Summary includes equity_curve after real closes
        self._seed_closed("alpha", 80, 0.25, n=3, hours_ago=2)
        self._seed_closed("pump", 70, -0.1, n=3, hours_ago=1)
        summary = self.learner.get_learning_summary()
        self.assertIn("equity_curve", summary)
        self.assertGreaterEqual(len(summary["equity_curve"]), 6)
        # Monotonic timestamps
        ts = [p["t"] for p in summary["equity_curve"]]
        self.assertEqual(ts, sorted(ts))



    def test_per_wallet_stats_and_adjustment(self):
        """Copy trades with wallets produce per_wallet stats + soft wallet adj."""
        good = "GoodWallet1111111111111111111111111111111"
        bad = "BadWallet22222222222222222222222222222222"
        # Enough overall sample to leave cold start; wallet min = 3
        self._seed_closed("copy", 70, 0.25, n=4, copy_wallet=good)
        self._seed_closed("copy", 70, -0.2, n=4, copy_wallet=bad)
        self._seed_closed("pump", 65, 0.05, n=2)  # filler for overall sample
        result = self.learner.update_from_history()
        self.assertTrue(result["ok"])
        self.assertFalse(result["cold_start"])
        self.assertIn("per_wallet", result)
        self.assertIn(good, result["per_wallet"])
        self.assertIn(bad, result["per_wallet"])
        self.assertGreater(result["per_wallet"][good]["expectancy_sol"], result["per_wallet"][bad]["expectancy_sol"])
        good_adj = result["wallet_adjustments"].get(good, 0)
        bad_adj = result["wallet_adjustments"].get(bad, 0)
        self.assertGreater(good_adj, bad_adj)
        boosted = self.learner.apply_source_adjustment(70, "copy", wallet=good)
        penalized = self.learner.apply_source_adjustment(70, "copy", wallet=bad)
        self.assertGreaterEqual(boosted, penalized)
        # Persistence on entry
        pos = {
            "address": "CopyMintPersist",
            "symbol": "CPY",
            "score": 70,
            "source": "copy",
            "copy_wallet": good,
            "wallet": good,
            "market_cap": 5000,
            "holders": 20,
            "amount_sol": 0.5,
            "paper": True,
            "created_at": datetime.utcnow().isoformat(),
        }
        fid = self.learner.record_entry_from_position(pos)
        self.assertIsNotNone(fid)
        feat = self.db.find_open_feature("CopyMintPersist")
        self.assertEqual(feat["copy_wallet"], good)

    def test_toxic_source_cooldown_and_recovery(self):
        """Toxic expectancy starts cooldown; recovery clears it; auto-entry gated."""
        self.learner.LEARNING_SOURCE_COOLDOWN_MINUTES = 60
        self.learner.LEARNING_SOURCE_TOXIC_EXPECTANCY = -0.05
        self.learner.LEARNING_SOURCE_TOXIC_MIN_TRADES = 5
        self.learner.LEARNING_MIN_TRADES = 5
        self.cfg.LEARNING_SOURCE_COOLDOWN_MINUTES = 60
        self.cfg.LEARNING_SOURCE_TOXIC_EXPECTANCY = -0.05
        self.cfg.LEARNING_SOURCE_TOXIC_MIN_TRADES = 5

        # Toxic pump: 6 losses at -0.2 each → expectancy -0.2
        self._seed_closed("pump", 70, -0.2, n=6)
        # Healthy alpha so overall isn't empty-only
        self._seed_closed("alpha", 80, 0.15, n=5, alpha_score=4.0)
        result = self.learner.update_from_history()
        self.assertFalse(result["cold_start"])
        cds = result["source_cooldowns"]
        self.assertIn("pump", cds)
        self.assertTrue(cds["pump"]["active"], msg=cds["pump"])
        self.assertGreater(cds["pump"]["remaining_minutes"], 0)
        self.assertTrue(self.learner.is_source_on_cooldown("pump"))
        self.assertFalse(self.learner.should_allow_auto_entry("pump"))
        # Alpha should not be cooled (healthy)
        self.assertFalse(self.learner.is_source_on_cooldown("alpha"))

        # Recovery: add strong pump wins so expectancy recovers above threshold
        self._seed_closed("pump", 75, 0.5, n=8, hours_ago=0.2)
        result2 = self.learner.update_from_history()
        pump2 = result2["source_cooldowns"]["pump"]
        # Either cleared immediately or no longer toxic; allow_auto should pass when not toxic
        if result2["per_source"]["pump"]["expectancy_sol"] >= -0.05:
            self.assertFalse(pump2["active"], msg=pump2)
            self.assertTrue(self.learner.should_allow_auto_entry("pump"))

        summary = self.learner.get_learning_summary()
        self.assertIn("source_cooldowns", summary)
        self.assertIn("per_wallet", summary)
        self.assertIn("cooldown_config", summary)



if __name__ == "__main__":
    unittest.main()
