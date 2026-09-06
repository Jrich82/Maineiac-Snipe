"""
Offline unit tests for the learning digest message builder.
Uses fixtures only â€” no real Telegram, no network.

Run:
  python -m unittest tests.test_digest -v
"""

from __future__ import annotations

import os
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ["PAPER_MODE"] = "true"
os.environ["CONFIRM_LIVE"] = ""
os.environ["LEARNING_DIGEST_ENABLED"] = "true"
os.environ["LEARNING_DIGEST_HOURS"] = "24"
os.environ["TELEGRAM_BOT_TOKEN"] = ""
os.environ["TELEGRAM_CHAT_ID"] = ""


class TestDigestBuilder(unittest.TestCase):
    def setUp(self):
        import bot.config as cfg
        cfg.LEARNING_DIGEST_ENABLED = True
        cfg.LEARNING_DIGEST_HOURS = 24
        cfg.LEARNING_DIGEST_INTERVAL_MINUTES = 0
        cfg.PAPER_STARTING_SOL = 10.0
        cfg.TELEGRAM_BOT_TOKEN = ""
        cfg.TELEGRAM_CHAT_ID = ""

        import importlib
        import bot.digest as digest
        importlib.reload(digest)
        self.digest = digest
        self.digest.LEARNING_DIGEST_ENABLED = True
        self.digest.LEARNING_DIGEST_HOURS = 24
        self.digest.PAPER_STARTING_SOL = 10.0
        self.digest._telegram_skip_logged = False

    def _fixture_learning(self):
        return {
            "ok": True,
            "cold_start": False,
            "sample_size": 42,
            "source_adjustments": {
                "alpha": 3.5,
                "pump": -1.2,
                "copy": 0.0,
                "manual": 0.8,
            },
            "source_cooldowns": {
                "copy": {
                    "active": True,
                    "remaining_minutes": 45,
                    "reason": "toxic expectancy",
                },
                "pump": {"active": False, "remaining_minutes": 0},
            },
            "recommendations": {"min_score": 70, "alpha_min_score": 2.5},
            "effective_thresholds": {
                "min_score": 65,
                "alpha_min_score": 2.0,
                "auto_apply": False,
            },
        }

    def _fixture_risk(self, stressed=False):
        return {
            "ok": True,
            "enabled": True,
            "stressed": stressed,
            "restricted": stressed,
            "paused_auto": stressed,
            "drawdown_sol": 0.85 if stressed else 0.12,
            "loss_streak": 4 if stressed else 0,
            "size_multiplier": 0.25 if stressed else 1.0,
            "equity_sol": 9.15 if stressed else 10.25,
            "cooldown_remaining_minutes": 20 if stressed else 0,
        }

    def _fixture_paper(self):
        return {
            "paper_mode": True,
            "sol_balance": 10.25,
            "starting_sol": 10.0,
            "realized_pnl_sol": 0.25,
            "unrealized_pnl_sol": 0.0,
            "equity_pnl_sol": 0.25,
        }

    def _fixture_rows(self, now=None):
        now = now or datetime.utcnow()
        return [
            {
                "closed_at": (now - timedelta(hours=2)).isoformat(),
                "pnl_sol": 0.1,
                "is_win": True,
            },
            {
                "closed_at": (now - timedelta(hours=5)).isoformat(),
                "pnl_sol": -0.05,
                "is_win": False,
            },
            {
                "closed_at": (now - timedelta(hours=30)).isoformat(),
                "pnl_sol": 0.2,
                "is_win": True,
            },
        ]

    def test_window_filters_old_trades(self):
        now = datetime(2026, 9, 6, 16, 0, 0)
        rows = self._fixture_rows(now)
        in_win = self.digest.trades_closed_in_window(rows, 24, now=now)
        self.assertEqual(len(in_win), 2)
        stats = self.digest.window_trade_stats(in_win)
        self.assertEqual(stats["trades"], 2)
        self.assertEqual(stats["wins"], 1)
        self.assertEqual(stats["win_rate"], 50.0)
        self.assertAlmostEqual(stats["total_pnl_sol"], 0.05)

    def test_top_adjustments_sorted(self):
        top = self.digest.top_source_adjustments(
            {"alpha": 3.5, "pump": -1.2, "copy": 0.0, "manual": 0.8}
        )
        self.assertEqual(top[0][0], "alpha")
        self.assertEqual(top[1][0], "pump")
        self.assertNotIn(("copy", 0.0), top)

    def test_build_message_normal(self):
        now = datetime(2026, 9, 6, 16, 0, 0)
        payload = self.digest.build_digest_payload(
            learning=self._fixture_learning(),
            risk=self._fixture_risk(stressed=False),
            paper=self._fixture_paper(),
            closed_rows=self._fixture_rows(now),
            window_hours=24,
            now=now,
        )
        msg = self.digest.build_digest_message(payload)
        self.assertIn("Learning Digest", msg)
        self.assertIn("NORMAL", msg)
        self.assertIn("10.2500 SOL", msg)
        self.assertIn("+0.2500 SOL", msg)
        self.assertIn("Closed: 2", msg)
        self.assertIn("WR: 50.0%", msg)
        self.assertIn("alpha +3.5", msg)
        self.assertIn("copy (45m)", msg)
        self.assertIn("MIN_SCORE=70", msg)
        self.assertIn("ALPHA_MIN=2.50", msg)
        self.assertIn("Sample: 42", msg)

    def test_build_message_stressed(self):
        now = datetime(2026, 9, 6, 16, 0, 0)
        payload = self.digest.build_digest_payload(
            learning=self._fixture_learning(),
            risk=self._fixture_risk(stressed=True),
            paper=self._fixture_paper(),
            closed_rows=self._fixture_rows(now),
            window_hours=24,
            now=now,
        )
        msg = self.digest.build_digest_message(payload)
        self.assertIn("STRESSED", msg)
        self.assertIn("gov CD 20m", msg)
        self.assertIn("0.25x", msg)

    def test_empty_window(self):
        now = datetime(2026, 9, 6, 16, 0, 0)
        payload = self.digest.build_digest_payload(
            learning={**self._fixture_learning(), "cold_start": True, "sample_size": 2},
            risk=self._fixture_risk(),
            paper=self._fixture_paper(),
            closed_rows=[],
            window_hours=24,
            now=now,
        )
        msg = self.digest.build_digest_message(payload)
        self.assertIn("Closed: 0", msg)
        self.assertIn("cold-start", msg)
        self.assertIn("Top adj: alpha +3.5", msg)

    def test_digest_interval_hours_default(self):
        self.assertEqual(self.digest.digest_interval_seconds(), 24 * 3600)

    def test_digest_interval_minutes_override(self):
        import bot.config as cfg
        cfg.LEARNING_DIGEST_INTERVAL_MINUTES = 30
        self.assertEqual(self.digest.digest_interval_seconds(), 1800)
        cfg.LEARNING_DIGEST_INTERVAL_MINUTES = 0

    def test_send_skips_without_telegram(self):
        import asyncio

        async def _run():
            now = datetime(2026, 9, 6, 16, 0, 0)
            payload = self.digest.build_digest_payload(
                learning=self._fixture_learning(),
                risk=self._fixture_risk(),
                paper=self._fixture_paper(),
                closed_rows=self._fixture_rows(now),
                window_hours=24,
                now=now,
            )
            with mock.patch("bot.notifications.telegram_configured", return_value=False):
                result = await self.digest.send_learning_digest(force=True, payload=payload)
            return result

        result = asyncio.run(_run())
        self.assertTrue(result["ok"])
        self.assertFalse(result["sent"])
        self.assertEqual(result["skipped"], "telegram_not_configured")
        self.assertIn("Learning Digest", result["message"])


if __name__ == "__main__":
    unittest.main()

