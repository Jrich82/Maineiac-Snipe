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
            "bonding_curve, dev_buy_pct_of_curve, market_cap_sol, initial_buy, v_sol, curve_pct_est, "
            "curve_quote, curve_mayhem) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (did, "2026-09-08T00:00:00", "pump.fun", "M" + did[:8], "T", "paper",
             10, 10, 65, "[]", "SKIP_AUTO_OFF", "AUTO_SNIPE=false", pool,
             ("C" + did[:8]) if pool == "pump" else "", dev_buy, 30.0, 1e6, 30.0, 1.0, "SOL", 0))
        for cp, price in ((0, 1.0), (3600, ratio)):
            conn.execute(
                "INSERT INTO candidate_path (decision_id, checkpoint_s, observed_at, status, "
                "price_sol_per_token, complete) VALUES (?,?,?,?,?,0)",
                (did, cp, "2026-09-08T00:00:00", "ok", price if priced else None))
        conn.commit(); conn.close()
        return did

    def test_kind_keeps_the_three_markets_apart(self):
        """Ordinary, Mayhem and other-quote curves never share a baseline unless asked."""
        self._candidate(dev_buy=1.0, ratio=1.0)
        mayhem = self._candidate(dev_buy=2.0, ratio=3.0)
        other = self._candidate(dev_buy=3.0, ratio=0.1)
        conn = db._get_connection()
        conn.execute("UPDATE decisions SET curve_mayhem = 1 WHERE decision_id = ?", (mayhem,))
        conn.execute("UPDATE decisions SET curve_quote = ? WHERE decision_id = ?",
                     ("EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v", other))
        conn.commit(); conn.close()
        self.assertEqual(journal.breakdown("dev_buy")["n"], 1)
        self.assertEqual(journal.breakdown("dev_buy", kind="mayhem")["n"], 1)
        self.assertEqual(journal.breakdown("dev_buy", kind="other_quote")["n"], 1)
        self.assertEqual(journal.breakdown("dev_buy", kind="")["n"], 3)
        self.assertEqual(journal.breakdown("dev_buy", kind="unknown")["n"], 0)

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

    def test_continuous_buckets_are_equal_count_not_equal_width(self):
        """
        A heavily skewed continuous feature: 140 values crowded near zero and
        10 far out. Equal-width bucketing would put 140 rows in one bucket;
        equal-count keeps the groups comparable.
        """
        for i in range(140):
            self._candidate(dev_buy=0.001 + i * 1e-6, ratio=1.0)
        for i in range(10):
            self._candidate(dev_buy=900.0 + i, ratio=1.0)
        b = journal.breakdown("dev_buy", buckets=3)
        counts = [r["n"] for r in b["buckets"]]
        self.assertEqual(len(counts), 3)
        self.assertLessEqual(max(counts) - min(counts), 2, f"skewed feature broke bucketing: {counts}")
        self.assertFalse(any(r["discrete"] for r in b["buckets"]),
                         "150 distinct values is continuous, not discrete")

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


class TestCreatorHistory(unittest.TestCase):
    """
    creator_nth is derived, not stored: how many launches this wallet had
    already made when this one appeared. It matters because on real data it
    separates outcomes as strongly as the raw fields do, and independently of
    them — every stored numeric field turns out to be the creator's initial buy
    rescaled (they correlate at 1.000), so the journal holds one signal, not five.
    """

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        db.DB_DIR = Path(cls._tmp.name)
        db.DB_PATH = Path(cls._tmp.name) / "ch.db"
        db._schema_ready.clear()
        db.init_db()

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def setUp(self):
        conn = db._get_connection()
        conn.execute("DELETE FROM candidate_path")
        conn.execute("DELETE FROM decisions")
        conn.commit(); conn.close()

    def _launch(self, dev, when, ratio):
        did = uuid.uuid4().hex
        conn = db._get_connection()
        conn.execute(
            "INSERT INTO decisions (decision_id, seen_at, source, mint, symbol, mode, "
            "filter_score, score, gate, reasons, decision, block_reason, pool, bonding_curve, "
            "trader_public_key, dev_buy_pct_of_curve, market_cap_sol, initial_buy, v_sol, curve_pct_est, "
            "curve_quote, curve_mayhem) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (did, when, "pump.fun", "M" + did[:8], "T", "paper", 10, 10, 65, "[]",
             "SKIP_AUTO_OFF", "AUTO_SNIPE=false", "pump", "C" + did[:8], dev,
             1.0, 30.0, 1e6, 30.0, 1.0, "SOL", 0))
        for cp, price in ((0, 1.0), (3600, ratio)):
            conn.execute(
                "INSERT INTO candidate_path (decision_id, checkpoint_s, observed_at, status, "
                "price_sol_per_token, complete) VALUES (?,?,?,?,?,0)",
                (did, cp, when, "ok", price))
        conn.commit(); conn.close()

    def test_counts_prior_launches_in_time_order(self):
        for i in range(6):
            self._launch("devA", f"2026-09-08T00:0{i}:00", 1.0)
        self._launch("devB", "2026-09-08T00:07:00", 1.0)
        rows = db.get_outcome_features()
        journal._creator_nth(rows)
        by_dev = {}
        for r in sorted(rows, key=lambda r: r["seen_at"]):
            by_dev.setdefault(r["trader_public_key"], []).append(r["creator_nth"])
        self.assertEqual(by_dev["devA"], [0, 1, 2, 3, 4, 5])
        self.assertEqual(by_dev["devB"], [0], "a different wallet starts its own count")

    def test_serial_launchers_separate_from_first_timers(self):
        for i in range(60):                      # one wallet, many launches, bad outcomes
            self._launch("serial", f"2026-09-08T01:{i:02d}:00", 0.5)
        for i in range(60):                      # sixty wallets, one launch each, flat
            self._launch(f"fresh{i}", f"2026-09-08T02:{i:02d}:00", 1.0)
        b = journal.breakdown("creator_nth", buckets=2)
        first, later = b["buckets"][0], b["buckets"][-1]
        self.assertGreater(first["ratio_median"], later["ratio_median"])
        self.assertLess(first["pct_le_0_824x"], later["pct_le_0_824x"])

    def test_creator_nth_is_offered_by_name(self):
        self._launch("devA", "2026-09-08T00:00:00", 1.0)
        self._launch("devA", "2026-09-08T00:01:00", 1.0)
        self.assertEqual(journal.breakdown("creator_nth", buckets=2)["column"], "creator_nth")
