"""
Offline tests for bot/metadata.py — opening the uri each launch carries and
recording whether it declares socials.

The document shapes here follow four real gateways observed in this session
(ipfs.io, metadata.j7tracker.io, m.rapidlaunch.io and one bare host), not a
guess at the schema: `website` is frequently present but empty, `twitter` is as
often a link to a single tweet as to a profile, and `createdOn` is not always
pump.fun.

Run:
  python -m unittest tests.test_metadata -v
"""

from __future__ import annotations

import asyncio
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

import httpx  # noqa: E402

from bot import database as db  # noqa: E402
from bot import journal  # noqa: E402
from bot import metadata  # noqa: E402


async def _fetch(uri, handler):
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        return await metadata.fetch_one(uri, c)


class TestFetchOne(unittest.TestCase):
    def test_full_document_records_every_social(self):
        doc = {"name": "T", "symbol": "T", "description": "hello",
               "image": "ipfs://x", "createdOn": "https://pump.fun",
               "twitter": "https://x.com/someone", "telegram": "https://t.me/c",
               "website": "https://example.com"}
        row = asyncio.run(_fetch("https://ipfs.io/ipfs/a", lambda r: httpx.Response(200, json=doc)))
        self.assertEqual(row["status"], "ok")
        self.assertEqual(row["socials"], 3)
        self.assertEqual((row["has_twitter"], row["has_telegram"], row["has_website"]), (1, 1, 1))
        self.assertEqual(row["created_on"], "https://pump.fun")
        self.assertEqual(row["description_len"], 5)

    def test_empty_string_social_does_not_count(self):
        """Observed on real documents: website is often present but blank."""
        doc = {"name": "T", "website": "", "twitter": "   ", "createdOn": "pump.fun"}
        row = asyncio.run(_fetch("https://x/y", lambda r: httpx.Response(200, json=doc)))
        self.assertEqual(row["socials"], 0)
        self.assertEqual(row["has_website"], 0)
        self.assertEqual(row["has_twitter"], 0)

    def test_no_socials_at_all(self):
        doc = {"name": "T", "symbol": "T", "description": "", "image": "i", "createdOn": "pump.fun"}
        row = asyncio.run(_fetch("https://x/y", lambda r: httpx.Response(200, json=doc)))
        self.assertEqual(row["status"], "ok")
        self.assertEqual(row["socials"], 0)

    def test_third_party_launcher_is_kept(self):
        doc = {"name": "T", "createdOn": "https://rapidlaunch.io", "twitter": "https://x.com/a"}
        row = asyncio.run(_fetch("https://x/y", lambda r: httpx.Response(200, json=doc)))
        self.assertEqual(row["created_on"], "https://rapidlaunch.io")

    def test_http_error_is_recorded_not_raised(self):
        row = asyncio.run(_fetch("https://x/y", lambda r: httpx.Response(404, text="nope")))
        self.assertEqual(row["status"], "http_error")
        self.assertEqual(row["http_status"], 404)
        self.assertEqual(row["socials"], 0)

    def test_non_json_body_is_recorded_not_raised(self):
        row = asyncio.run(_fetch("https://x/y", lambda r: httpx.Response(200, text="<html>gw</html>")))
        self.assertEqual(row["status"], "bad_json")

    def test_json_array_is_not_a_document(self):
        row = asyncio.run(_fetch("https://x/y", lambda r: httpx.Response(200, json=[1, 2, 3])))
        self.assertEqual(row["status"], "bad_json")

    def test_unreachable_host_is_recorded_not_raised(self):
        def boom(request):
            raise httpx.ConnectError("no route", request=request)
        row = asyncio.run(_fetch("https://x/y", boom))
        self.assertEqual(row["status"], "unreachable")
        self.assertIn("ConnectError", row["error"])

    def test_absurd_field_is_truncated(self):
        doc = {"twitter": "https://x.com/" + "a" * 5000}
        row = asyncio.run(_fetch("https://x/y", lambda r: httpx.Response(200, json=doc)))
        self.assertLessEqual(len(row["twitter"]), metadata.MAX_FIELD)


class TestStoreAndQueue(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        db.DB_DIR = Path(cls._tmp.name)
        db.DB_PATH = Path(cls._tmp.name) / "md.db"
        db._schema_ready.clear()
        db.init_db()

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def setUp(self):
        conn = db._get_connection()
        for t in ("token_metadata", "candidate_path", "decisions"):
            conn.execute("DELETE FROM " + t)
        conn.commit()
        conn.close()

    def _decision(self, uri, seen_at="2026-09-08T00:00:00", ratio=1.0, socials=None):
        did = uuid.uuid4().hex
        conn = db._get_connection()
        conn.execute(
            "INSERT INTO decisions (decision_id, seen_at, source, mint, symbol, mode, "
            "filter_score, score, gate, reasons, decision, block_reason, pool, "
            "bonding_curve, uri, dev_buy_pct_of_curve, market_cap_sol, initial_buy, "
            "v_sol, curve_pct_est, curve_quote, curve_mayhem) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (did, seen_at, "pump.fun", "M" + did[:8], "T", "paper", 10, 10, 65, "[]",
             "SKIP_AUTO_OFF", "AUTO_SNIPE=false", "pump", "C" + did[:8], uri,
             1.0, 30.0, 1e6, 30.0, 1.0, "SOL", 0))
        for cp, price in ((0, 1.0), (3600, ratio)):
            conn.execute(
                "INSERT INTO candidate_path (decision_id, checkpoint_s, observed_at, status, "
                "price_sol_per_token, complete) VALUES (?,?,?,?,?,0)",
                (did, cp, seen_at, "ok", price))
        conn.commit()
        conn.close()
        if socials is not None:
            db.save_metadata(metadata._row(uri, "ok", http_status=200, doc={
                "twitter": "https://x.com/a" if socials >= 1 else "",
                "telegram": "https://t.me/a" if socials >= 2 else "",
                "website": "https://a.io" if socials >= 3 else "",
            }))
        return did

    def test_pending_excludes_what_is_already_fetched(self):
        self._decision("https://a/1")
        self._decision("https://a/2")
        self.assertEqual(len(db.get_metadata_pending()), 2)
        db.save_metadata(metadata._row("https://a/1", "ok", http_status=200, doc={}))
        self.assertEqual(db.get_metadata_pending(), ["https://a/2"])

    def test_failures_are_not_requeued_unless_asked(self):
        self._decision("https://a/dead")
        db.save_metadata(metadata._row("https://a/dead", "http_error", http_status=404))
        self.assertEqual(db.get_metadata_pending(), [])
        self.assertEqual(db.get_metadata_pending(retry_failed=True), ["https://a/dead"])

    def test_one_uri_shared_by_many_launches_is_fetched_once(self):
        for _ in range(4):
            self._decision("https://a/shared")
        self.assertEqual(db.get_metadata_pending(), ["https://a/shared"])

    def test_save_is_idempotent(self):
        self._decision("https://a/1")
        for _ in range(3):
            db.save_metadata(metadata._row("https://a/1", "ok", http_status=200,
                                           doc={"twitter": "https://x.com/a"}))
        self.assertEqual(db.get_metadata_stats().get("ok"), 1)

    def test_ordering_modes(self):
        self._decision("https://a/old", seen_at="2026-09-01T00:00:00")
        self._decision("https://a/new", seen_at="2026-09-09T00:00:00")
        self.assertEqual(db.get_metadata_pending(order="newest")[0], "https://a/new")
        self.assertEqual(db.get_metadata_pending(order="oldest")[0], "https://a/old")
        with self.assertRaises(ValueError):
            db.get_metadata_pending(order="sideways")

    def test_unfetched_launches_still_appear_in_other_breakdowns(self):
        """The metadata join is a LEFT JOIN: a backlog narrows one analysis, not all."""
        for i in range(30):
            self._decision("https://a/" + str(i), ratio=1.0)
        self.assertEqual(journal.breakdown("dev_buy", buckets=2)["n"], 30)
        self.assertEqual(journal.breakdown("socials", buckets=2)["n"], 0)

    def test_discrete_feature_groups_by_value_not_quantile(self):
        """
        Regression: socials is 0-3, and equal-count slicing split ties across
        buckets, printing two rows both labelled "0 - 0" with different medians.
        That reads as a finding and is purely an artefact of where the tie fell.
        """
        for i in range(40):
            self._decision("https://s0/" + str(i), ratio=0.5, socials=0)
        for i in range(40):
            self._decision("https://s1/" + str(i), ratio=1.5, socials=1)
        b = journal.breakdown("socials", buckets=5)
        self.assertEqual(len(b["buckets"]), 2, "one bucket per distinct value")
        self.assertTrue(all(row["discrete"] for row in b["buckets"]))
        self.assertEqual([row["range"][0] for row in b["buckets"]], [0, 1])
        self.assertEqual([row["n"] for row in b["buckets"]], [40, 40])


if __name__ == "__main__":
    unittest.main()


class TestGateway(unittest.TestCase):
    def test_ipfs_documents_are_fetched_from_the_configured_gateway(self):
        from bot import config as cfg
        from bot import metadata
        old = getattr(cfg, "METADATA_IPFS_GATEWAY", "")
        cfg.METADATA_IPFS_GATEWAY = "https://pump.mypinata.cloud/ipfs"
        try:
            self.assertEqual(metadata.fetch_url("https://ipfs.io/ipfs/QmAbc123"),
                             "https://pump.mypinata.cloud/ipfs/QmAbc123")
            self.assertEqual(metadata.fetch_url("https://gateway.pinata.cloud/ipfs/bafy1/meta.json"),
                             "https://pump.mypinata.cloud/ipfs/bafy1/meta.json")
            # other hosts, and non-IPFS paths, are left alone
            self.assertEqual(metadata.fetch_url("https://arweave.net/xyz"), "https://arweave.net/xyz")
            self.assertEqual(metadata.fetch_url("https://ipfs.io/api/v0"), "https://ipfs.io/api/v0")
            cfg.METADATA_IPFS_GATEWAY = ""
            self.assertEqual(metadata.fetch_url("https://ipfs.io/ipfs/QmAbc123"), "https://ipfs.io/ipfs/QmAbc123")
        finally:
            cfg.METADATA_IPFS_GATEWAY = old


class TestRateLimiting(unittest.TestCase):
    """
    A 429 is a statement about us, not about the document. Storing it as a
    terminal failure marked 1,158 perfectly good ipfs.io documents permanently
    dead in one impatient backfill, and the default queue would never have
    offered them again.
    """

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        db.DB_DIR = Path(cls._tmp.name)
        db.DB_PATH = Path(cls._tmp.name) / "rl.db"
        db._schema_ready.clear()
        db.init_db()
        # These tests are about hosts as named; the gateway rewrite is tested on its own.
        from bot import config as cfg
        cls._gateway = getattr(cfg, "METADATA_IPFS_GATEWAY", "")
        cfg.METADATA_IPFS_GATEWAY = ""

    @classmethod
    def tearDownClass(cls):
        from bot import config as cfg
        cfg.METADATA_IPFS_GATEWAY = cls._gateway
        cls._tmp.cleanup()

    def setUp(self):
        conn = db._get_connection()
        for t in ("token_metadata", "candidate_path", "decisions"):
            conn.execute("DELETE FROM " + t)
        conn.commit()
        conn.close()

    def _decision(self, uri):
        did = uuid.uuid4().hex
        conn = db._get_connection()
        conn.execute(
            "INSERT INTO decisions (decision_id, seen_at, source, mint, symbol, mode, "
            "filter_score, score, gate, reasons, decision, block_reason, pool, uri) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (did, "2026-09-08T00:00:00", "pump.fun", "M" + did[:8], "T", "paper",
             10, 10, 65, "[]", "SKIP_AUTO_OFF", "AUTO_SNIPE=false", "pump", uri))
        conn.commit()
        conn.close()

    def test_429_is_transient_not_a_failure(self):
        row = asyncio.run(_fetch("https://ipfs.io/ipfs/a", lambda r: httpx.Response(429)))
        self.assertEqual(row["status"], metadata.TRANSIENT)

    def test_5xx_is_transient(self):
        for code in (500, 502, 503):
            row = asyncio.run(_fetch("https://x/y", lambda r, c=code: httpx.Response(c)))
            self.assertEqual(row["status"], metadata.TRANSIENT, f"HTTP {code}")

    def test_404_stays_terminal(self):
        row = asyncio.run(_fetch("https://x/y", lambda r: httpx.Response(404)))
        self.assertEqual(row["status"], "http_error")

    def test_rate_limited_rows_are_re_offered_by_default(self):
        self._decision("https://ipfs.io/ipfs/a")
        db.save_metadata(metadata._row("https://ipfs.io/ipfs/a", metadata.TRANSIENT, http_status=429))
        self.assertEqual(db.get_metadata_pending(), ["https://ipfs.io/ipfs/a"],
                         "a 429 must go back in the queue without --retry-failed")

    def test_terminal_failures_are_still_not_re_offered(self):
        self._decision("https://x/dead")
        db.save_metadata(metadata._row("https://x/dead", "http_error", http_status=404))
        self.assertEqual(db.get_metadata_pending(), [])

    def test_a_host_that_429s_is_dropped_for_the_rest_of_the_batch(self):
        """One 429 should stop the batch pestering that host, not trigger 49 more."""
        calls = {"n": 0}

        def handler(request):
            calls["n"] += 1
            return httpx.Response(429)

        metadata.HTTP_TRANSPORT = httpx.MockTransport(handler)
        try:
            uris = [f"https://ipfs.io/ipfs/{i}" for i in range(25)]
            st = asyncio.run(metadata.fetch_batch(uris, concurrency=2))
        finally:
            metadata.HTTP_TRANSPORT = None
        self.assertGreaterEqual(st["rate_limited"], 1)
        self.assertLess(calls["n"], 10, f"kept hammering a rate-limited host: {calls['n']} calls")

    def test_one_bad_host_does_not_block_another(self):
        def handler(request):
            if "ipfs.io" in str(request.url):
                return httpx.Response(429)
            return httpx.Response(200, json={"twitter": "https://x.com/a"})

        metadata.HTTP_TRANSPORT = httpx.MockTransport(handler)
        try:
            uris = ([f"https://ipfs.io/ipfs/{i}" for i in range(10)]
                    + [f"https://good.example/{i}" for i in range(10)])
            st = asyncio.run(metadata.fetch_batch(uris, concurrency=4))
        finally:
            metadata.HTTP_TRANSPORT = None
        self.assertEqual(st["ok"], 10, "the healthy host should still be fetched in full")
