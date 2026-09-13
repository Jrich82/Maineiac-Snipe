"""
Offline tests for bot/early_trades.py: TradeEvent parsing, the feature
reduction, the read of one launch against a faked RPC, and the path logger's
selection of launches worth reading.

Run:
  python -m unittest tests.test_early_trades -v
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

from solders.pubkey import Pubkey  # noqa: E402

from bot import early_trades as et  # noqa: E402

MINT = "DrmeHpYSqMSMqo5tF1hVu7mQwhYfqYwdubtY3aZcpump"
DEV = "9sHpTfmVTU4ZQ2u8GyZi5D5f1x5ZC5wa7iZqSg2Jyq9L"
A = "4UKLdTBiVYeJ9nC5ap3sfy8nJz2ZEbb5eL2Fhy2pQmqs"
B = "74fHCK8rVt8MpUvV4xX1P1kGGqM9DkHnHCwZVtB4NwG3"


def _event(user: str, sol: float, buy: bool, ts: int, mint: str = MINT) -> bytes:
    raw = bytearray(200)
    raw[0:8] = et.TRADE_EVENT
    raw[8:40] = bytes(Pubkey.from_string(mint))
    struct.pack_into("<QQ", raw, 40, int(sol * 1e9), 1_000_000)
    raw[56] = 1 if buy else 0
    raw[57:89] = bytes(Pubkey.from_string(user))
    struct.pack_into("<q", raw, 89, ts)
    return bytes(raw)


def _tx(slot: int, events: list[bytes], create: bool = False, err=None) -> dict:
    logs = ["Program data: " + base64.b64encode(e).decode() for e in events]
    if create:
        logs.insert(0, "Program data: " + base64.b64encode(et.CREATE_EVENT + bytes(40)).decode())
    return {"slot": slot, "meta": {"err": err, "logMessages": logs}}


class TestParsing(unittest.TestCase):
    def test_trade_event_fields(self):
        t = et.parse_trade_event(_event(A, 0.25, True, 1_700_000_010), MINT)
        self.assertEqual((t["user"], t["sol"], t["is_buy"], t["ts"]), (A, 0.25, True, 1_700_000_010))
        self.assertIsNone(et.parse_trade_event(_event(A, 0.25, True, 1, mint=DEV), MINT), "another token's event")
        self.assertIsNone(et.parse_trade_event(bytes(20), MINT))

    def test_failed_transactions_are_ignored(self):
        trades, _ = et.trades_in(_tx(5, [_event(A, 1, True, 1)], err={"InstructionError": [0, "x"]}), MINT)
        self.assertEqual(trades, [])

    def test_features(self):
        t0 = 1_700_000_000
        trades = [dict(et.parse_trade_event(e, MINT), slot=s) for s, e in (
            (100, _event(DEV, 1.0, True, t0)),        # the creator's own buy, in the create slot
            (100, _event(A, 0.5, True, t0)),          # bundled with the launch
            (101, _event(B, 0.3, True, t0 + 2)),
            (110, _event(A, 0.2, True, t0 + 20)),
            (115, _event(DEV, 0.9, False, t0 + 30)),  # creator sells
            (120, _event(B, 0.1, False, t0 + 40)),
        )]
        f = et.features(trades, creator=DEV, launch_ts=t0, create_slot=100, window_s=60)
        self.assertEqual((f["n_trades"], f["n_buys"], f["n_sells"], f["n_unique_buyers"]), (6, 4, 2, 3))
        self.assertEqual(f["n_create_slot_buys"], 1)
        self.assertEqual(f["n_first_5s_buys"], 2)
        self.assertAlmostEqual(f["sol_in"], 2.0)
        self.assertAlmostEqual(f["sol_out"], 1.0)
        self.assertAlmostEqual(f["top_buyer_share"], 0.5)
        self.assertEqual(f["dev_sell_at_s"], 30)
        self.assertEqual(f["first_buy_at_s"], 0)

    def test_features_with_nothing(self):
        f = et.features([], creator=DEV, launch_ts=0, create_slot=None, window_s=60)
        self.assertEqual(f["n_trades"], 0)
        self.assertIsNone(f["top_buyer_share"])
        self.assertIsNone(f["dev_sell_at_s"])


class EarlyBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        import bot.database as db
        import bot.config as cfg
        db.DB_DIR = Path(self._tmp.name)
        db.DB_PATH = Path(self._tmp.name) / "early.db"
        db._schema_ready.clear()
        db.init_db()
        cfg.JOURNAL_DIR = str(Path(self._tmp.name) / "journal")
        cfg.EARLY_TRADES_MIN_RATIO = 1.5
        cfg.EARLY_TRADES_AT_CHECKPOINTS = "30,45,60"
        cfg.PATH_CHECKPOINTS_SECONDS = "30,60,300"
        cfg.PATH_LOG_SAMPLE_RATE = 1.0
        cfg.PATH_GRACE_SECONDS = 120
        self.db, self.cfg = db, cfg

    def tearDown(self):
        self._tmp.cleanup()

    def _launch(self, did: str, ago_s: float, launch_price: float = 30 / 1_073_000_000) -> None:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        self.db.insert_decision({"decision_id": did, "seen_at": (now - timedelta(seconds=ago_s)).isoformat(),
                                 "source": "pump.fun", "mint": MINT, "symbol": did, "name": did, "mode": "paper",
                                 "filter_score": 10, "score": 10, "gate": 65, "reasons": "[]",
                                 "decision": "SKIP_AUTO_OFF", "block_reason": "", "result": "", "position_opened": 0,
                                 "bonding_curve": "Curve" + did, "trader_public_key": DEV,
                                 "track_path": 1, "path_done": 0, "curve_quote": "SOL", "curve_mayhem": 0})
        self.db.insert_path_point({"decision_id": did, "checkpoint_s": 0, "observed_at": "x", "status": "ok",
                                   "price_sol_per_token": launch_price, "complete": 0})


class TestSelection(EarlyBase):
    def _curve(self, v_sol_lamports: int) -> dict:
        from tests.test_journal import _curve_account
        return {"data": [_curve_account(1_073_000_000 * 10**6, v_sol_lamports), "base64"], "owner": None}

    def test_a_launch_at_1_5x_at_30s_is_selected_and_one_at_1_2x_is_not(self):
        from bot import journal
        self._launch("UP", ago_s=40)
        self._launch("FLAT", ago_s=40)
        # 30 SOL launch: 45 SOL of virtual reserves is 1.5x, 36 SOL is 1.2x
        accts = {"CurveUP": self._curve(45 * 10**9), "CurveFLAT": self._curve(36 * 10**9)}
        async def fake(keys, client=None, data_slice=None):
            return [accts[k] for k in keys]
        with mock.patch.object(journal, "fetch_accounts", fake):
            asyncio.run(journal.path_tick())
        self.assertEqual(self.db.get_decision("UP")["early_trades"], "due")
        self.assertIsNone(self.db.get_decision("FLAT")["early_trades"])


class TestReadOne(EarlyBase):
    def test_reads_the_window_and_saves_the_counts(self):
        self._launch("R", ago_s=120)
        cand = self.db.get_early_trades_due(older_than="9999", limit=5)
        self.assertEqual(cand, [], "not marked due yet")
        self.db.mark_early_trades_due(["R"])
        cand = self.db.get_early_trades_due(older_than="9999", limit=5)[0]
        t0 = int(et._epoch(cand["seen_at"]))
        sigs = [{"signature": "s3", "blockTime": t0 + 200, "err": None},     # after the window
                {"signature": "s2", "blockTime": t0 + 10, "err": None},
                {"signature": "s1", "blockTime": t0, "err": None}]
        txs = {"s1": _tx(500, [_event(DEV, 1.0, True, t0), _event(A, 0.4, True, t0)], create=True),
               "s2": _tx(505, [_event(B, 0.6, True, t0 + 10)])}

        async def post(client, payload):
            if isinstance(payload, list):
                return [{"id": p["id"], "result": txs.get(p["params"][0])} for p in payload]
            return {"result": sigs}

        with mock.patch.object(et, "_post", post):
            st = asyncio.run(et.early_trades_tick(client=mock.MagicMock()))
        self.assertEqual((st["due"], st["written"], st["errors"]), (1, 1, 0))
        row = self.db.get_early_trades("R")
        self.assertEqual(row["status"], "ok")
        self.assertEqual((row["n_tx"], row["n_trades"], row["n_unique_buyers"]), (2, 3, 3))
        self.assertEqual((row["create_slot"], row["n_create_slot_buys"]), (500, 1))
        self.assertAlmostEqual(row["sol_in"], 2.0)
        self.assertEqual(self.db.get_decision("R")["early_trades"], "done")
        self.assertEqual(self.db.get_early_trades_due(older_than="9999"), [])


if __name__ == "__main__":
    unittest.main()
