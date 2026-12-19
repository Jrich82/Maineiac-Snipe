"""
Offline tests for the KOL tracker and scorer: balance-delta swap parsing,
scheduling of follow-up samples, the tracker against a faked RPC, and the
copy-vs-KOL report.

Run:
  python -m unittest tests.test_kol -v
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

from bot import config as cfg  # noqa: E402
from bot import database as db  # noqa: E402
from bot import kol_parse as kp  # noqa: E402
from bot import kol_score as ks  # noqa: E402
from bot import kol_tracker as kt  # noqa: E402

KOL = "KoL1111111111111111111111111111111111111111"
FAN = "Fan1111111111111111111111111111111111111111"
FAN2 = "Fan2222222222222222222222222222222222222222"
CURVE = "Curve11111111111111111111111111111111111111"
MINT = "Mint1111111111111111111111111111111111111pump"
OTHER = "Othr111111111111111111111111111111111111pump"
USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
RENT = kp.TOKEN_ACCOUNT_RENT


def make_tx(sig, *, slot, ts, trader, sol, tokens, buy, mint=MINT, opened=False, closed=False, err=None,
            extra_post=None, decimals=6):
    """A curve swap: trader signs; the curve PDA is the (non-signing) counterparty."""
    lam = int(sol * 1e9)
    raw = int(tokens * 10 ** decimals)
    fee = 5000
    if buy:
        t_pre, t_post = (0 if opened else 1000), (raw + (0 if opened else 1000))
        tr_post = 10_000_000_000 - lam - fee - (RENT if opened else 0)
        c_pre_tok, c_post_tok = 10 ** 15, 10 ** 15 - raw
        c_post_lam = 5_000_000_000 + lam
    else:
        t_pre, t_post = raw, 0
        tr_post = 10_000_000_000 + lam - fee + (RENT if closed else 0)
        c_pre_tok, c_post_tok = 10 ** 15, 10 ** 15 + raw
        c_post_lam = 5_000_000_000 - lam
    pre_tok = [{"accountIndex": 3, "mint": mint, "owner": CURVE, "uiTokenAmount": {"amount": str(c_pre_tok), "decimals": decimals}}]
    post_tok = [{"accountIndex": 3, "mint": mint, "owner": CURVE, "uiTokenAmount": {"amount": str(c_post_tok), "decimals": decimals}}]
    if not (buy and opened):
        pre_tok.append({"accountIndex": 2, "mint": mint, "owner": trader, "uiTokenAmount": {"amount": str(t_pre), "decimals": decimals}})
    if not (not buy and closed):
        post_tok.append({"accountIndex": 2, "mint": mint, "owner": trader, "uiTokenAmount": {"amount": str(t_post), "decimals": decimals}})
    post_tok += extra_post or []
    return {
        "slot": slot, "blockTime": ts,
        "transaction": {"signatures": [sig], "message": {
            "header": {"numRequiredSignatures": 1},
            "accountKeys": [trader, CURVE, "TA" + trader[:40], "TC" + CURVE[:40], mint]}},
        "meta": {"err": err, "fee": fee,
                 "preBalances": [10_000_000_000, 5_000_000_000, 0, 0, 0],
                 "postBalances": [tr_post, c_post_lam, 0, 0, 0],
                 "preTokenBalances": pre_tok, "postTokenBalances": post_tok},
    }


class TestParse(unittest.TestCase):
    def test_buy_opening_account_prices_without_rent(self):
        (s,) = kp.swaps(make_tx("s1", slot=1, ts=100, trader=KOL, sol=1.0, tokens=1_000_000, buy=True, opened=True))
        self.assertEqual((s["owner"], s["side"], s["mint"]), (KOL, "BUY", MINT))
        self.assertAlmostEqual(s["sol"], 1.000005, places=6)   # network fee is a real cost; rent is not
        self.assertAlmostEqual(s["tokens"], 1_000_000)
        self.assertAlmostEqual(s["price"], 1.000005e-6, places=12)

    def test_counterparty_curve_is_not_a_trade(self):
        found = kp.swaps(make_tx("s1", slot=1, ts=100, trader=KOL, sol=1.0, tokens=1_000_000, buy=True))
        self.assertEqual([s["owner"] for s in found], [KOL])

    def test_sell_closing_account(self):
        (s,) = kp.swaps(make_tx("s2", slot=2, ts=200, trader=KOL, sol=2.0, tokens=1_000_000, buy=False, closed=True))
        self.assertEqual(s["side"], "SELL")
        self.assertAlmostEqual(s["sol"], 1.999995, places=6)

    def test_filters(self):
        tx = make_tx("s1", slot=1, ts=100, trader=KOL, sol=1.0, tokens=10, buy=True)
        self.assertEqual(kp.swaps(tx, owner=FAN), [])
        self.assertEqual(kp.swaps(tx, mint=OTHER), [])
        self.assertEqual(kp.swaps(make_tx("e", slot=1, ts=1, trader=KOL, sol=1, tokens=10, buy=True, err={"x": 1})), [])
        self.assertEqual(kp.swaps(None), [])

    def test_usdc_and_multi_token_skipped(self):
        usdc = make_tx("u", slot=1, ts=1, trader=KOL, sol=1.0, tokens=5, buy=True, mint=USDC)
        self.assertEqual(kp.swaps(usdc), [])
        extra = [{"accountIndex": 4, "mint": OTHER, "owner": KOL, "uiTokenAmount": {"amount": "500", "decimals": 6}}]
        multi = make_tx("m", slot=1, ts=1, trader=KOL, sol=1.0, tokens=5, buy=True, extra_post=extra)
        self.assertEqual(kp.swaps(multi), [])

    def test_jsonparsed_keys_and_loaded_addresses(self):
        tx = make_tx("s1", slot=1, ts=100, trader=KOL, sol=1.0, tokens=10, buy=True)
        keys = tx["transaction"]["message"]["accountKeys"]
        tx["transaction"]["message"]["accountKeys"] = [{"pubkey": k, "signer": i == 0} for i, k in enumerate(keys)]
        self.assertEqual(len(kp.swaps(tx)), 1)
        tx["meta"]["loadedAddresses"] = {"writable": ["W"], "readonly": ["R"]}
        self.assertEqual(kp.account_keys(tx)[-2:], ["W", "R"])


class TestEpisodesAndMath(unittest.TestCase):
    def test_average_cost_episode(self):
        trades = [
            {"mint": MINT, "side": "BUY", "sol": 1.0, "tokens": 100, "ts": 1},
            {"mint": MINT, "side": "BUY", "sol": 3.0, "tokens": 100, "ts": 2},
            {"mint": MINT, "side": "SELL", "sol": 3.0, "tokens": 100, "ts": 3},
            {"mint": MINT, "side": "SELL", "sol": 1.0, "tokens": 100, "ts": 10},
            {"mint": OTHER, "side": "SELL", "sol": 9.0, "tokens": 100, "ts": 11},   # no buy on record: ignored
        ]
        (e,) = ks.kol_episodes(trades)
        self.assertAlmostEqual(e["cost"], 4.0)
        self.assertAlmostEqual(e["pnl"], 0.0)
        self.assertEqual(e["hold_s"], 9)

    def test_net_return_costs_both_legs(self):
        self.assertAlmostEqual(ks.net_return(1.0, 1.0, 0.5, 1.0), 0.985 / 1.015 - 1)
        self.assertGreater(ks.net_return(1.0, 2.0, 0.5, 1.0), 0.9)

    def test_verdicts(self):
        self.assertTrue(ks.verdict(5, 0.5, 0.0, 20).startswith("NEED DATA"))
        self.assertEqual(ks.verdict(25, 0.05, 0.1, 20), "COPY")
        self.assertEqual(ks.verdict(25, -0.2, 0.6, 20), "FADE")
        self.assertEqual(ks.verdict(25, -0.2, 0.1, 20), "SKIP")


class DBCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old = db.DB_PATH
        db.DB_PATH = Path(self._tmp.name) / "kol.db"
        db._schema_ready.clear()
        kt._ready.clear()
        self._cfg = {k: getattr(cfg, k) for k in ("KOL_CHECKPOINTS", "KOL_COPY_DELAY_S", "KOL_COPY_HORIZON_S",
                                                  "KOL_MIN_SAMPLES", "KOL_SAMPLE_GRACE_S")}
        cfg.KOL_CHECKPOINTS = "2,10,60"
        cfg.KOL_COPY_DELAY_S = 10
        cfg.KOL_COPY_HORIZON_S = 60
        cfg.KOL_MIN_SAMPLES = 1
        cfg.KOL_SAMPLE_GRACE_S = 4

    def tearDown(self):
        for k, v in self._cfg.items():
            setattr(cfg, k, v)
        db.DB_PATH = self._old
        db._schema_ready.clear()
        kt._ready.clear()
        self._tmp.cleanup()


def _swap(sig, side, ts, sol=1.0, tokens=100.0, mint=MINT, slot=None):
    return {"sig": sig, "slot": slot or ts, "ts": ts, "owner": KOL, "mint": mint, "side": side,
            "sol": sol, "tokens": tokens, "price": sol / tokens}


class TestRecording(DBCase):
    def test_live_buy_schedules_samples_and_flow(self):
        st = kt.record_swaps(KOL, [_swap("b1", "BUY", 1000)], live=True, now=1001)
        self.assertEqual((st["buys"], st["missed"]), (1, 0))
        with kt._conn() as c:
            rows = c.execute("SELECT offset_s, status FROM kol_samples ORDER BY offset_s").fetchall()
            flow = c.execute("SELECT due_ts FROM kol_flow").fetchone()
        self.assertEqual([tuple(r) for r in rows], [(2, "due"), (10, "due"), (60, "due")])
        self.assertEqual(flow[0], 1000 + cfg.KOL_FLOW_WINDOW_S + 2)

    def test_late_detection_marks_early_checkpoints_missed(self):
        st = kt.record_swaps(KOL, [_swap("b1", "BUY", 1000)], live=True, now=1030)
        self.assertEqual(st["missed"], 2)    # +2s and +10s are gone; +60s is still ahead

    def test_backfill_has_no_samples_and_dedups(self):
        kt.record_swaps(KOL, [_swap("b1", "BUY", 1000)], live=False)
        st = kt.record_swaps(KOL, [_swap("b1", "BUY", 1000)], live=True)
        self.assertEqual(st["inserted"], 0)
        with kt._conn() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM kol_samples").fetchone()[0], 0)

    def test_sell_schedules_one_mirror_per_open_buy(self):
        kt.record_swaps(KOL, [_swap("b1", "BUY", 1000), _swap("b2", "BUY", 1005)], live=True, now=1006)
        kt.record_swaps(KOL, [_swap("s1", "SELL", 1020)], live=True, now=1021)
        kt.record_swaps(KOL, [_swap("s2", "SELL", 1025)], live=True, now=1026)   # second sell: no new mirrors
        with kt._conn() as c:
            m = c.execute("SELECT ref_ts, due_ts FROM kol_samples WHERE kind='mirror'").fetchall()
        self.assertEqual([tuple(r) for r in m], [(1020, 1030), (1020, 1030)])


class FakeResp:
    def __init__(self, body, status=200):
        self._b, self.status_code = body, status

    def json(self):
        return self._b


class FakeRPC:
    """Serves getSignaturesForAddress / getTransaction from an in-memory chain."""

    def __init__(self):
        self.txs: dict[str, dict] = {}
        self.by_addr: dict[str, list[str]] = {}   # newest first

    def add(self, tx, *addrs):
        sig = tx["transaction"]["signatures"][0]
        self.txs[sig] = tx
        for a in addrs:
            self.by_addr.setdefault(a, []).insert(0, sig)

    def _one(self, req):
        if req["method"] == "getSignaturesForAddress":
            addr, opts = req["params"]
            sigs = self.by_addr.get(addr, [])
            if opts.get("before"):
                sigs = sigs[sigs.index(opts["before"]) + 1:]
            if opts.get("until") and opts["until"] in sigs:
                sigs = sigs[:sigs.index(opts["until"])]
            sigs = sigs[:opts["limit"]]
            return {"id": req["id"], "result": [{"signature": s, "err": None,
                                                 "blockTime": self.txs[s]["blockTime"]} for s in sigs]}
        return {"id": req["id"], "result": self.txs.get(req["params"][0])}

    async def post(self, url, json=None):
        if isinstance(json, list):
            return FakeResp([self._one(r) for r in json])
        return FakeResp(self._one(json))


class TestTrackerEndToEnd(DBCase):
    def test_kol_wins_follower_loses_is_farmed(self):
        rpc = FakeRPC()
        kt.add_wallet(KOL, "dumper")
        rpc.add(make_tx("old", slot=1, ts=900, trader=KOL, sol=0.1, tokens=10, buy=True, mint=OTHER), KOL, OTHER)
        w = kt.wallets()[0]
        asyncio.run(kt.poll_wallet(rpc, w, now=900))      # first poll only sets the cursor
        self.assertEqual(kt.wallets()[0]["cursor_sig"], "old")

        # KOL buys at 1e-6 SOL/token at t=1000; seen by the next poll at t=1001.
        rpc.add(make_tx("kb", slot=10, ts=1000, trader=KOL, sol=1.0, tokens=1_000_000, buy=True), KOL, MINT)
        st = asyncio.run(kt.poll_wallet(rpc, kt.wallets()[0], now=1001))
        self.assertEqual(st["buys"], 1)

        # Followers pile in; the tape at +10s is 3x the KOL's price.
        rpc.add(make_tx("f1", slot=11, ts=1003, trader=FAN, sol=3.0, tokens=1_000_000, buy=True), MINT)
        rpc.add(make_tx("f2", slot=12, ts=1009, trader=FAN2, sol=3.0, tokens=1_000_000, buy=True), MINT)
        asyncio.run(kt.sample_tick(rpc, now=1010))
        # KOL dumps at 2.5x at t=1020; the tape is at 1x by the mirror exit at t=1030.
        rpc.add(make_tx("ks", slot=13, ts=1020, trader=KOL, sol=2.5, tokens=1_000_000, buy=False), KOL, MINT)
        asyncio.run(kt.poll_wallet(rpc, kt.wallets()[0], now=1021))
        rpc.add(make_tx("f3", slot=14, ts=1029, trader=FAN, sol=1.0, tokens=1_000_000, buy=False), MINT)
        asyncio.run(kt.sample_tick(rpc, now=1030))
        asyncio.run(kt.sample_tick(rpc, now=1060))
        fl = asyncio.run(kt.flow_tick(rpc, now=1063))
        self.assertEqual(fl["ok"], 1)

        with kt._conn() as c:
            f = dict(c.execute("SELECT * FROM kol_flow").fetchone())
        self.assertEqual(f["buyers"], 2)
        self.assertAlmostEqual(f["buy_sol"], 6.0, places=3)
        self.assertAlmostEqual(f["kol_sold_sol"], 2.5, places=3)

        rep = ks.build_report(now=2000)
        (r,) = rep["wallets"]
        self.assertEqual(r["kol_closed"], 1)
        self.assertGreater(r["kol_median_roi"], 1.4)          # the KOL made ~150%
        self.assertEqual(r["copy_n"], 1)
        self.assertLess(r["copy_median"], -0.6)               # the follower lost ~68%
        self.assertGreater(r["entry_gap_median"], 1.9)        # and got in at ~3x the KOL's fill
        self.assertEqual(r["farm_rate"], 1.0)
        self.assertEqual(r["verdict"], "FADE")

    def test_missed_entry_is_unscorable_not_counted(self):
        kt.record_swaps(KOL, [_swap("b1", "BUY", 1000)], live=True, now=1030)   # +10s already missed
        kt.add_wallet(KOL, "k")
        r = ks.build_report(now=5000)["wallets"][0]
        self.assertEqual((r["copy_n"], r["copy_unscorable"]), (0, 1))


if __name__ == "__main__":
    unittest.main()
