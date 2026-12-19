"""
Offline tests for bot/arb_scout.py: reading pool reserves out of transactions,
the two-pool arbitrage math, and gap episodes replayed from a faked token tape.

Run:
  python -m unittest tests.test_arb_scout -v
"""

from __future__ import annotations

import asyncio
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

from bot import arb_scout as arb  # noqa: E402
from bot import config as cfg  # noqa: E402
from bot import database as db  # noqa: E402
from bot.kol_parse import WSOL  # noqa: E402
from tests.test_kol import FakeRPC  # noqa: E402

MINT = "Mint1111111111111111111111111111111111111pump"
TRADER = "Trdr111111111111111111111111111111111111111"
P1_OWNER, P1_BASE, P1_QUOTE = "PoolA11111111111111111111111111111111111111", "VbA1", "VqA1"
P2_OWNER, P2_BASE, P2_QUOTE = "RayAuth1111111111111111111111111111111111111", "VbB1", "VqB1"
POOLS = {"A": (P1_OWNER, P1_BASE, P1_QUOTE, arb.PUMP_AMM), "B": (P2_OWNER, P2_BASE, P2_QUOTE, arb.RAYDIUM_V4)}


def tx(sig, slot, reserves: dict[str, tuple[float, float]], trader_sol=1.0, dec=6):
    """A transaction touching the given pools; reserves = {pool: (tokens, sol)} after it."""
    keys = [TRADER]
    post = []
    progs = []
    for name, (base, sol) in reserves.items():
        owner, vb, vq, prog = POOLS[name]
        for vault, mint, amt, d in ((vb, MINT, int(base * 10 ** dec), dec), (vq, WSOL, int(sol * 1e9), 9)):
            keys.append(vault)
            post.append({"accountIndex": len(keys) - 1, "mint": mint, "owner": owner,
                         "uiTokenAmount": {"amount": str(amt), "decimals": d}})
        if prog not in keys:
            keys.append(prog)
        progs.append(keys.index(prog))
    # The trader's own token account is in the balances too and must be ignored.
    keys.append("TraderATA")
    post.append({"accountIndex": len(keys) - 1, "mint": MINT, "owner": TRADER,
                 "uiTokenAmount": {"amount": "5", "decimals": dec}})
    n = len(keys)
    return {"slot": slot, "blockTime": 1000 + slot * 0.4,
            "transaction": {"signatures": [sig], "message": {
                "header": {"numRequiredSignatures": 1}, "accountKeys": keys,
                "instructions": [{"programIdIndex": i} for i in progs]}},
            "meta": {"err": None, "preBalances": [10 ** 10] + [0] * (n - 1),
                     "postBalances": [10 ** 10 - int(trader_sol * 1e9)] + [0] * (n - 1),
                     "preTokenBalances": [], "postTokenBalances": post, "innerInstructions": []}}


class ArbCase(unittest.TestCase):
    def setUp(self):
        self._cfg = {k: getattr(cfg, k) for k in ("ARB_MIN_POOL_SOL", "ARB_TIP_SOL", "ARB_TX_COST_SOL", "ARB_SUSPICIOUS_S")}
        cfg.ARB_MIN_POOL_SOL, cfg.ARB_TIP_SOL, cfg.ARB_TX_COST_SOL, cfg.ARB_SUSPICIOUS_S = 5, 0.0005, 0.00002, 30

    def tearDown(self):
        for k, v in self._cfg.items():
            setattr(cfg, k, v)


class TestPoolStates(ArbCase):
    def test_reads_reserves_and_ignores_signer(self):
        known = {}
        (s,) = arb.pool_states(tx("t", 5, {"A": (1_000_000, 100)}), MINT, known)
        self.assertEqual((s["pool"], s["program"]), (P1_BASE, arb.PUMP_AMM))
        self.assertAlmostEqual(s["quote"] / s["base"], 1e-4)
        self.assertEqual(known, {P1_BASE: arb.PUMP_AMM})

    def test_new_vault_in_multi_amm_route_waits(self):
        known = {}
        both = tx("t", 5, {"A": (1e6, 100), "B": (1e6, 100)})
        self.assertEqual(arb.pool_states(both, MINT, known), [])
        arb.pool_states(tx("a", 1, {"A": (1e6, 100)}), MINT, known)
        arb.pool_states(tx("b", 2, {"B": (1e6, 100)}), MINT, known)
        self.assertEqual(len(arb.pool_states(both, MINT, known)), 2)

    def test_non_amm_and_failed_tx(self):
        t = tx("t", 5, {"A": (1e6, 100)})
        t["transaction"]["message"]["instructions"] = []
        self.assertEqual(arb.pool_states(t, MINT, {}), [])
        t = tx("t", 5, {"A": (1e6, 100)})
        t["meta"]["err"] = {"x": 1}
        self.assertEqual(arb.pool_states(t, MINT, {}), [])


class TestMath(ArbCase):
    def _p(self, base, sol, prog=arb.PUMP_AMM, name="x"):
        return {"pool": name, "program": prog, "base": base, "quote": sol}

    def test_equal_prices_lose_to_fees(self):
        _, gross = arb.best_arb(self._p(1e6, 100), self._p(1e6, 100, arb.RAYDIUM_V4))
        self.assertLessEqual(gross, 1e-9)

    def test_spread_pays_and_size_is_interior(self):
        size, gross = arb.best_arb(self._p(1e6, 100, name="cheap"), self._p(0.8e6, 125, arb.RAYDIUM_V4, "dear"))
        self.assertGreater(gross, 0.5)
        self.assertTrue(0 < size < 50)

    def test_thin_pools_ignored(self):
        net, _ = arb.net_gap({"a": self._p(1e6, 1), "b": self._p(0.5e6, 2, name="b")})
        self.assertEqual(net, float("-inf"))


class TestEpisodes(ArbCase):
    def tape(self):
        rpc = FakeRPC()
        seq = [
            tx("s1", 1, {"A": (1_000_000, 100)}),
            tx("s2", 2, {"B": (1_000_000, 100)}),
            tx("w1", 10, {"A": (900_000, 111.1)}, trader_sol=11.1),     # whale buy: A now ~23% dear
            tx("x1", 10, {"A": (950_000, 105.3), "B": (950_000, 105.3)}),  # closed in the same slot
            tx("w2", 20, {"B": (850_000, 117.7)}, trader_sol=12.4),     # whale buy on B
            tx("x2", 30, {"A": (900_000, 111.0), "B": (900_000, 111.0)}),  # closed 10 slots later
        ]
        for t in seq:
            rpc.add(t, MINT)
        return rpc

    def test_same_slot_and_reachable_gaps(self):
        t = arb.GapTracker(MINT)
        asyncio.run(arb.replay(self.tape(), t, max_tx=100))
        eps = t.episodes()
        self.assertEqual(len(eps), 2)
        r1, r2 = (e.row(latency=3) for e in eps)
        self.assertEqual((r1["duration_slots"], r1["catchable"]), (0, 0))
        self.assertAlmostEqual(r1["trigger_sol"], 11.1, places=3)
        self.assertEqual((r2["duration_slots"], r2["catchable"]), (10, 1))
        self.assertGreater(r2["profit_at_latency"], 0)
        s = arb.summarize([r1, r2], 3)
        self.assertEqual((s["episodes"], s["same_slot"], s["catchable"]), (2, 1, 1))

    def test_storage_roundtrip(self):
        tmp = tempfile.TemporaryDirectory()
        old = db.DB_PATH
        try:
            db.DB_PATH = Path(tmp.name) / "arb.db"
            db._schema_ready.clear(); arb._ready.clear()
            t = arb.GapTracker(MINT)
            asyncio.run(arb.replay(self.tape(), t, max_tx=100))
            self.assertEqual(arb.save_episodes(t.episodes(), 3), 2)
            self.assertEqual(arb.save_episodes(t.episodes(), 3), 0)   # idempotent
        finally:
            db.DB_PATH = old
            db._schema_ready.clear(); arb._ready.clear()
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
