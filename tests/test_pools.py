"""
Offline tests for bot/pools.py: pool derivation and decoding, the tick that
reads a graduate's PumpSwap reserves, and picking up recent graduates at start.

Run:
  python -m unittest tests.test_pools -v
"""

from __future__ import annotations

import asyncio
import base64
import os
import struct
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ["PAPER_MODE"] = "true"
os.environ["CONFIRM_LIVE"] = ""

MINT = "WPgxtR1iE5pFY8HA2PWJvwZUHQ32BFzzCibeyGFpump"
BASE_TA = "9qH77maxwxD1ndCTKgsTMYzGaF5cGR5JetduCy7swaqu"
QUOTE_TA = "F73E1eKbabbjres5bnJxtN4FtRFSdcRLisSG7eNWprfS"


def _pool(base_mint=MINT, base_ta=BASE_TA, quote_ta=QUOTE_TA, virtual_quote=17_584_505_288) -> str:
    from solders.pubkey import Pubkey
    from bot import pools
    raw = bytearray(301)
    raw[0:8] = pools.POOL_DISCRIMINATOR
    raw[43:75] = bytes(Pubkey.from_string(base_mint))
    raw[75:107] = bytes(Pubkey.from_string(pools.WSOL))
    raw[139:171] = bytes(Pubkey.from_string(base_ta))
    raw[171:203] = bytes(Pubkey.from_string(quote_ta))
    raw[245:261] = virtual_quote.to_bytes(16, "little", signed=True)
    return base64.b64encode(bytes(raw)).decode()


def _token_account(amount: int) -> str:
    raw = bytearray(165)
    struct.pack_into("<Q", raw, 64, amount)
    return base64.b64encode(bytes(raw)).decode()


def _acct(data_b64: str, owner: str = "x") -> dict:
    return {"data": [data_b64, "base64"], "owner": owner}


class TestDerivationAndDecoding(unittest.TestCase):
    def test_pool_address_is_deterministic_and_matches_the_chain(self):
        from bot import pools
        # read on-chain 2026-09-12 for this graduate
        self.assertEqual(pools.pool_address(MINT), "GTjexaMjpU4asjdAS9KTzQMbMRw7Hdyk1ktttZ6hSudo")
        self.assertIsNone(pools.pool_address("not-a-pubkey"))

    def test_decode_pool(self):
        from bot import pools
        d = pools.decode_pool(_pool())
        self.assertEqual(d["base_mint"], MINT)
        self.assertEqual(d["quote_mint"], pools.WSOL)
        self.assertEqual((d["base_token_account"], d["quote_token_account"]), (BASE_TA, QUOTE_TA))
        self.assertEqual(d["virtual_quote_lamports"], 17_584_505_288)
        with self.assertRaises(ValueError):
            pools.decode_pool(base64.b64encode(bytes(301)).decode())     # wrong discriminator

    def test_token_amount(self):
        from bot import pools
        self.assertEqual(pools.token_amount(_token_account(198_432_901_788)), 198_432_901_788)


class PoolBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        import bot.database as db
        import bot.config as cfg
        db.DB_DIR = Path(self._tmp.name)
        db.DB_PATH = Path(self._tmp.name) / "pools.db"
        db._schema_ready.clear()
        db.init_db()
        cfg.JOURNAL_DIR = str(Path(self._tmp.name) / "journal")
        cfg.POOL_CHECKPOINTS_SECONDS = "300,900"
        cfg.POOL_GRACE_SECONDS = 300
        self.db, self.cfg = db, cfg

    def tearDown(self):
        self._tmp.cleanup()

    def _graduate(self, did: str, graduated_ago_s: float | None, *, mayhem: int = 0, quote: str = "SOL",
                  complete_ago_s: float | None = None) -> None:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        self.db.insert_decision({"decision_id": did, "seen_at": (now - timedelta(hours=2)).isoformat(),
                                 "source": "pump.fun", "mint": MINT, "symbol": did, "name": did, "mode": "paper",
                                 "filter_score": 10, "score": 10, "gate": 65, "reasons": "[]",
                                 "decision": "SKIP_AUTO_OFF", "block_reason": "", "result": "", "position_opened": 0,
                                 "bonding_curve": "C" + did, "track_path": 1, "path_done": 1,
                                 "curve_quote": quote, "curve_mayhem": mayhem,
                                 "graduated_at": (now - timedelta(seconds=graduated_ago_s)).isoformat()
                                 if graduated_ago_s is not None else None})
        if complete_ago_s is not None:
            self.db.insert_path_point({"decision_id": did, "checkpoint_s": 900,
                                       "observed_at": (now - timedelta(seconds=complete_ago_s)).isoformat(),
                                       "status": "complete", "complete": 1})


class TestPoolTick(PoolBase):
    def test_reads_reserves_at_a_due_checkpoint_and_retires_when_done(self):
        from bot import pools
        self._graduate("G", graduated_ago_s=320)
        calls = [[_acct(_pool())], [_acct(_token_account(81_955_552_501_441)), _acct(_token_account(198_432_901_788))]]
        with mock.patch.object(pools.journal, "fetch_accounts", mock.AsyncMock(side_effect=calls)) as fa:
            st = asyncio.run(pools.pool_tick())
        self.assertEqual((st["due"], st["written"], st["errors"]), (1, 1, 0))
        self.assertEqual(fa.await_args_list[0].args[0], [pools.pool_address(MINT)])
        row = self.db.get_graduation_path("G")[0]
        self.assertEqual((row["checkpoint_s"], row["status"]), (300, "ok"))
        self.assertAlmostEqual(row["price_sol_per_token"], 198.432901788 / 81_955_552.501441, places=15)
        self.assertEqual(row["virtual_quote_lamports"], 17_584_505_288)

        # Past the last checkpoint plus grace: nothing due, candidate retired
        conn = self.db._get_connection()
        conn.execute("UPDATE decisions SET graduated_at = ? WHERE decision_id = 'G'",
                     ((datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=2000)).isoformat(),))
        conn.commit(); conn.close()
        with mock.patch.object(pools.journal, "fetch_accounts", mock.AsyncMock(return_value=[])):
            st = asyncio.run(pools.pool_tick())
        self.assertEqual(st["finished"], 1)
        self.assertEqual(self.db.get_open_pool_candidates(), [])

    def test_a_missing_pool_is_recorded_not_raised(self):
        from bot import pools
        self._graduate("M", graduated_ago_s=320)
        with mock.patch.object(pools.journal, "fetch_accounts", mock.AsyncMock(side_effect=[[None], []])):
            st = asyncio.run(pools.pool_tick())
        self.assertEqual(st["written"], 1)
        self.assertEqual(self.db.get_graduation_path("M")[0]["status"], "missing")

    def test_recent_graduates_are_picked_up_at_start(self):
        self._graduate("RECENT", None, complete_ago_s=600)
        self._graduate("OLD", None, complete_ago_s=100_000)
        self._graduate("MAY", None, mayhem=1, complete_ago_s=600)
        self.assertEqual(self.db.tag_recent_graduations(max_age_s=86400), 1)
        open_ids = [c["decision_id"] for c in self.db.get_open_pool_candidates()]
        self.assertEqual(open_ids, ["RECENT"])


if __name__ == "__main__":
    unittest.main()
