"""
Offline tests for bot.journal.breakdown — the "does this feature tell you
anything" instrument — and for the launchpad split in the summary.

Both exist because of what a day of real collection showed: the feed carries
two launchpads, only one of which can be priced, and creator buy share moves
outcomes monotonically while several other fields do not.

Run:
  python -m unittest tests.test_breakdown -v
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ["PAPER_MODE"] = "true"
os.environ["CONFIRM_LIVE"] = ""

from bot import database as db  # noqa: E402
from bot import journal  # noqa: E402


class TestBreakdown(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        db.DB_DIR = Path(cls._tmp.name)
        db.DB_PATH = Path(cls._tmp.name) / "bd.db"
        db._schema_ready.clear()
        db.init_db()

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def setUp(self):
        # Each test builds its own population. Without this the class shares one
        # database and an earlier test's rows quietly break a later assertion.
        conn = db._get_connection()
        conn.execute("DELETE FROM candidate_path")
        conn.execute("DELETE FROM decisions")
        conn.commit(); conn.close()

    def _candidate(self, *, dev_buy, ratio, pool="pump", priced=True):
        """One decision plus its launch and +1h path points."""
        did = uuid.uuid4().hex
        conn = db._get_connection()
        conn.execute(
            "INSERT INTO decisions (decision_id, seen_at, source, mint, symbol, mode, "
            "filter_score, score, gate, reasons, decision, block_reason, pool, "
            "bonding_curve, dev_buy_pct_of_curve, market_cap_sol, initial_buy, v_sol, curve_pct_est) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (did, "2026-09-08T00:00:00", "pump.fun", "M" + did[:8], "T", "paper",
             10, 10, 65, "[]", "SKIP_AUTO_OFF", "AUTO_SNIPE=false", pool,
             ("C" + did[:8]) if pool == "pump" else "", dev_buy, 30.0, 1e6, 30.0, 1.0))
        for cp, price in ((0, 1.0), (3600, ratio)):
            conn.execute(
                "INSERT INTO candidate_path (decision_id, checkpoint_s, observed_at, status, "
                "price_sol_per_token, complete) VALUES (?,?,?,?,?,0)",
                (did, cp, "2026-09-08T00:00:00", "ok", price if priced else None))
        conn.commit(); conn.close()
        return did

    def test_monotonic_feature_shows_lift(self):
        """A feature that predicts should move the median across buckets."""
        for i in range(200):
            self._candidate(dev_buy=float(i), ratio=2.0 - i / 200.0)
        b = journal.breakdown("dev_buy", buckets=4)
        meds = [row["ratio_median"] for row in b["buckets"]]
        self.assertEqual(len(meds), 4)
        self.assertTrue(all(a > c for a, c in zip(meds, meds[1:])),
                        f"expected a monotonic decline, got {meds}")
        self.assertGreater(b["buckets"][0]["ratio_median"], b["buckets"][-1]["ratio_median"])

    def test_uninformative_feature_returns_the_base_rate(self):
        """A feature with no relationship should repeat baseline in every bucket."""
        for i in range(200):
            self._candidate(dev_buy=float(i % 7), ratio=1.5 if i % 2 else 0.5)
        b = journal.breakdown("dev_buy", buckets=4)
        spread = max(r["ratio_median"] for r in b["buckets"]) - min(r["ratio_median"] for r in b["buckets"])
        self.assertLess(spread, 1.05, "an unrelated feature should not separate outcomes")

    def test_buckets_are_equal_count_not_equal_width(self):
        for i in range(150):
            self._candidate(dev_buy=(0.001 if i < 140 else 900.0), ratio=1.0)
        b = journal.breakdown("dev_buy", buckets=3)
        counts = [r["n"] for r in b["buckets"]]
        self.assertLessEqual(max(counts) - min(counts), 2, f"skewed feature broke bucketing: {counts}")

    def test_bonk_rows_are_excluded_by_default(self):
        for i in range(20):
            self._candidate(dev_buy=1.0, ratio=1.0, pool="pump")
        before = journal.breakdown("dev_buy")["n"]
        for i in range(40):
            self._candidate(dev_buy=1.0, ratio=1.0, pool="bonk")
        self.assertEqual(journal.breakdown("dev_buy")["n"], before,
                         "bonk launches cannot be priced and must not enter the denominator")

    def test_unpriced_candidates_are_excluded(self):
        for i in range(20):
            self._candidate(dev_buy=1.0, ratio=1.0)
        before = journal.breakdown("dev_buy")["n"]
        for i in range(30):
            self._candidate(dev_buy=2.0, ratio=1.0, priced=False)
        self.assertEqual(journal.breakdown("dev_buy")["n"], before)

    def test_unknown_field_is_refused(self):
        with self.assertRaises(ValueError):
            journal.breakdown("nonsense_field")

    def test_every_advertised_field_resolves(self):
        for i in range(20):
            self._candidate(dev_buy=float(i), ratio=1.0)
        for name in journal.BREAKDOWN_FIELDS:
            journal.breakdown(name, buckets=2)   # must not raise

    def test_summary_splits_by_launchpad(self):
        self._candidate(dev_buy=1.0, ratio=1.0, pool="pump")
        self._candidate(dev_buy=1.0, ratio=1.0, pool="bonk")
        pools = journal.summarize()["by_pool"]
        self.assertIn("pump", pools)
        self.assertIn("bonk", pools)
        self.assertEqual(pools["bonk"]["with_curve"], 0,
                         "bonk launches arrive with no bonding curve")
        self.assertGreater(pools["pump"]["with_curve"], 0)


if __name__ == "__main__":
    unittest.main()
