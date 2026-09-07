"""
Offline tests for execution idempotency and settlement (Action 4 of REVIEW.md):

  - concurrent same-mint buys open one position
  - concurrent sells of one position sell once
  - live buy: pending row before send, failure paths, confirmation, chain fill
  - live sell: chain SOL delta drives realized PnL; failure keeps the position
  - reconciler finishes `sent` / `closing_sent` positions
  - restart round-trip preserves position fields; state.load seeds dedup,
    pauses on mode mismatch
  - paper broker refuses to buy/sell with no route
  - learner / analytics exclude sim rows by default

Run:
  python -m unittest tests.test_execution -v
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ["PAPER_MODE"] = "true"
os.environ["CONFIRM_LIVE"] = ""
os.environ["TELEGRAM_BOT_TOKEN"] = ""

try:
    from solders.keypair import Keypair
    HAVE_SOLANA = True
except ImportError:  # pragma: no cover
    HAVE_SOLANA = False

BUY_SOL = 0.5
OUT_RAW = 1_000_000 * 10**6
WALLET = "Wa11et1111111111111111111111111111111111111"


class _FakeResp:
    def __init__(self, payload): self._p = payload
    def raise_for_status(self): return None
    def json(self): return self._p


class _FakeJupiter:
    """httpx.AsyncClient stand-in: quote + swap, with an optional delay to widen races."""
    delay = 0.0
    out_amount = OUT_RAW

    def __init__(self, *a, **k): pass
    async def __aenter__(self): return self
    async def __aexit__(self, *exc): return False
    async def get(self, url, params=None):
        if self.delay: await asyncio.sleep(self.delay)
        return _FakeResp({"outAmount": str(self.out_amount), "inAmount": str(int(BUY_SOL * 1e9)), "priceImpactPct": "0.5"})
    async def post(self, url, json=None):
        return _FakeResp({"swapTransaction": "AA=="})


class _FakeTx:
    @classmethod
    def from_bytes(cls, _b): return cls()
    def sign(self, _s): return None
    def __bytes__(self): return b"signed"


class ExecBase(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        import bot.database as db
        import bot.config as cfg
        db.DB_DIR = Path(self._tmpdir.name)
        db.DB_PATH = Path(self._tmpdir.name) / "exec.db"
        db.init_db()
        cfg.JOURNAL_DIR = str(Path(self._tmpdir.name) / "journal")
        cfg.MAX_POSITION_SOL = 5.0; cfg.MAX_TOTAL_EXPOSURE_SOL = 50.0; cfg.MAX_DAILY_LOSS_SOL = 50.0
        cfg.CONFIRM_TIMEOUT_SECONDS = 0.5; cfg.CONFIRM_POLL_SECONDS = 0.01
        cfg.LEARNING_INCLUDE_SIM = False  # explicit: other suites opt in and share the config module
        import bot.state as state
        import bot.sniper as sniper
        import bot.trader as trader
        import bot.settlement as settlement
        from bot import paper_broker
        state.reset_for_tests()
        paper_broker.broker.reset_for_tests()
        self.db, self.cfg, self.state, self.sniper, self.trader, self.settlement = db, cfg, state, sniper, trader, settlement
        self.broker = paper_broker.broker

    def tearDown(self):
        self.state.reset_for_tests()
        self.broker.reset_for_tests()
        self._tmpdir.cleanup()

    def _token(self, addr, **extra):
        t = {"address": addr, "symbol": "TST", "name": "Test", "score": 100, "filter_score": 100, "source": "manual"}
        t.update(extra); return t

    def _live_patches(self, *, send=None, confirm="confirmed", fill=None, keypair_ok=True):
        s = self.sniper
        patches = [
            mock.patch.object(s, "is_paper_mode", return_value=False),
            mock.patch.object(s, "is_live_trading", return_value=True),
            mock.patch.object(s, "DEVNET_MODE", False),
            mock.patch.object(s.httpx, "AsyncClient", _FakeJupiter),
            mock.patch("solders.transaction.VersionedTransaction", _FakeTx),
            mock.patch.object(s, "notify_snipe", mock.AsyncMock()),
            mock.patch.object(self.settlement, "send_signed_tx", send or mock.AsyncMock(return_value="SIG1")),
            mock.patch.object(self.settlement, "confirm_signature", mock.AsyncMock(return_value=confirm)),
            mock.patch.object(self.settlement, "get_transaction_fill", mock.AsyncMock(return_value=fill)),
        ]
        if keypair_ok and HAVE_SOLANA:
            kp = Keypair()
            patches.append(mock.patch.object(s, "_load_keypair", return_value=kp))
        else:
            fake_kp = mock.Mock(); fake_kp.pubkey.return_value = WALLET
            patches.append(mock.patch.object(s, "_load_keypair", return_value=fake_kp))
        return patches


class _Stack:
    def __init__(self, patches): self.patches = patches
    def __enter__(self):
        for p in self.patches: p.start()
        return self
    def __exit__(self, *exc):
        for p in reversed(self.patches): p.stop()
        return False


class TestConcurrency(ExecBase):
    def test_concurrent_same_mint_paper_buys_open_once(self):
        addr = "Race1111111111111111111111111111111111111111"
        self.broker.ensure_loaded(); self.broker._sol = 10.0
        async def slow_quote(_a, _b):
            await asyncio.sleep(0.05); return float(OUT_RAW)
        with mock.patch.object(self.broker, "_jupiter_buy_quote", slow_quote), \
             mock.patch.object(self.sniper, "notify_snipe", mock.AsyncMock()):
            async def both():
                return await asyncio.gather(self.sniper.execute_snipe(self._token(addr), amount_sol=BUY_SOL),
                                            self.sniper.execute_snipe(self._token(addr), amount_sol=BUY_SOL))
            r1, r2 = asyncio.run(both())
        self.assertEqual(sum(1 for r in (r1, r2) if r), 1)
        self.assertEqual(len(self.state.get_positions()), 1)
        buys = [t for t in self.db.get_all_trades() if t["side"] == "BUY"]
        self.assertEqual(len(buys), 1)
        self.assertAlmostEqual(self.broker.get_sol_balance(), 10.0 - BUY_SOL, places=9)

    def test_concurrent_paper_sells_sell_once(self):
        addr = "Sell1111111111111111111111111111111111111111"
        self.broker.ensure_loaded(); self.broker._sol = 10.0
        with mock.patch.object(self.broker, "_jupiter_buy_quote", mock.AsyncMock(return_value=float(OUT_RAW))), \
             mock.patch.object(self.sniper, "notify_snipe", mock.AsyncMock()):
            pos = asyncio.run(self.sniper.execute_snipe(self._token(addr), amount_sol=1.0))
        self.assertIsNotNone(pos)
        bal_after_buy = self.broker.get_sol_balance()
        async def slow_sell_quote(_a, tokens):
            await asyncio.sleep(0.05); return tokens * pos["entry_price"] * 0.9  # -10% mid
        with mock.patch.object(self.broker, "_jupiter_sell_quote", slow_sell_quote), \
             mock.patch.object(self.trader, "notify_sell", mock.AsyncMock()):
            async def both():
                await asyncio.wait_for(asyncio.gather(
                    self.trader.sell_position(pos, reason="SL"), self.trader.sell_position(pos, reason="MANUAL")), 5)
            asyncio.run(both())
        sells = [t for t in self.db.get_all_trades() if t["side"] == "SELL"]
        self.assertEqual(len(sells), 1)
        self.assertEqual(self.state.get_positions(), [])
        self.assertEqual(self.state._status["losses"], 1)
        # SOL credited once: balance rose by exactly one sell's proceeds
        self.assertLess(self.broker.get_sol_balance(), bal_after_buy + 1.0)
        outcomes = self.db.get_joined_closed_trades(limit=10)
        self.assertEqual(len(outcomes), 1)


@unittest.skipUnless(HAVE_SOLANA, "solders not installed")
class TestLiveBuySettlement(ExecBase):
    def test_send_failure_leaves_no_position_and_releases_claim(self):
        addr = "LiveFail111111111111111111111111111111111111"
        send = mock.AsyncMock(side_effect=RuntimeError("rpc down"))
        with _Stack(self._live_patches(send=send)):
            r = asyncio.run(self.sniper.execute_snipe(self._token(addr), amount_sol=BUY_SOL))
        self.assertIsNone(r)
        self.assertEqual(self.state.get_positions(), [])
        self.assertEqual(self.db.load_all_positions(), [])
        self.assertNotIn(addr, self.sniper._sniped)
        self.assertEqual([t for t in self.db.get_all_trades()], [])

    def test_pending_row_exists_before_send_and_fill_comes_from_chain(self):
        addr = "LiveOk11111111111111111111111111111111111111"
        seen = {}
        async def send(_bytes, **kw):
            rows = {p["address"]: p for p in self.db.load_all_positions()}
            seen["status_at_send"] = rows.get(addr, {}).get("status")
            seen["trades_at_send"] = len(self.db.get_all_trades())
            return "SIGOK"
        actual_tokens = int(OUT_RAW * 0.9)  # worse fill than quoted
        fill = {"token_delta_raw": actual_tokens, "sol_delta_lamports": -int(BUY_SOL * 1e9) - 5000, "fee_lamports": 5000}
        with _Stack(self._live_patches(send=send, confirm="confirmed", fill=fill)):
            pos = asyncio.run(self.sniper.execute_snipe(self._token(addr), amount_sol=BUY_SOL))
        self.assertEqual(seen["status_at_send"], "pending", "position row must be persisted before broadcast")
        self.assertEqual(seen["trades_at_send"], 0, "no BUY trade row before confirmation")
        self.assertIsNotNone(pos)
        self.assertEqual(pos["status"], "open")
        self.assertEqual(pos["tokens_out"], actual_tokens)
        self.assertEqual(pos["fill_source"], "chain")
        self.assertAlmostEqual(pos["entry_price"], BUY_SOL / actual_tokens, places=18)
        self.assertEqual(pos["tx_sig"], "SIGOK")
        self.assertEqual(len([t for t in self.db.get_all_trades() if t["side"] == "BUY"]), 1)
        saved = {p["address"]: p for p in self.db.load_all_positions()}[addr]
        self.assertEqual(saved["status"], "open"); self.assertEqual(saved["tokens_out"], actual_tokens)

    def test_onchain_failure_removes_position(self):
        addr = "LiveErr1111111111111111111111111111111111111"
        with _Stack(self._live_patches(confirm="failed")):
            r = asyncio.run(self.sniper.execute_snipe(self._token(addr), amount_sol=BUY_SOL))
        self.assertIsNone(r)
        self.assertEqual(self.state.get_positions(), [])
        self.assertNotIn(addr, self.sniper._sniped)
        dec = self.db.get_decisions(mint=addr)[0]
        self.assertTrue(dec["result"].startswith("failed:onchain"))

    def test_timeout_leaves_sent_and_reconciler_opens_it(self):
        addr = "LiveSent111111111111111111111111111111111111"
        with _Stack(self._live_patches(confirm="timeout")):
            r = asyncio.run(self.sniper.execute_snipe(self._token(addr), amount_sol=BUY_SOL))
        self.assertIsNone(r)
        pos = {p["address"]: p for p in self.state.get_positions()}[addr]
        self.assertEqual(pos["status"], "sent")
        self.assertIn(addr, self.sniper._sniped, "claim is kept while the tx is in flight")
        # Trader must not price or sell a `sent` position
        priced = mock.AsyncMock(return_value=1.0)
        asyncio.run(self.trader.check_position(pos, price_fn=priced))
        priced.assert_not_awaited()
        # Reconciler: cluster says confirmed → position opens with chain fill
        st = {"confirmationStatus": "confirmed", "err": None}
        fill = {"token_delta_raw": OUT_RAW, "sol_delta_lamports": -int(BUY_SOL * 1e9), "fee_lamports": 5000}
        with mock.patch.object(self.settlement, "get_signature_status", mock.AsyncMock(return_value=st)), \
             mock.patch.object(self.settlement, "get_transaction_fill", mock.AsyncMock(return_value=fill)), \
             mock.patch("bot.config.is_live_trading", return_value=True):
            rs = asyncio.run(self.settlement.reconcile_inflight())
        self.assertEqual(rs["opened"], 1)
        pos = {p["address"]: p for p in self.state.get_positions()}[addr]
        self.assertEqual(pos["status"], "open"); self.assertEqual(pos["fill_source"], "chain")
        self.assertEqual(len([t for t in self.db.get_all_trades() if t["side"] == "BUY"]), 1)

    def test_reconciler_removes_expired_unknown_send(self):
        addr = "LiveGone111111111111111111111111111111111111"
        with _Stack(self._live_patches(confirm="timeout")):
            asyncio.run(self.sniper.execute_snipe(self._token(addr), amount_sol=BUY_SOL))
        self.state._positions[addr]["created_at"] = "2000-01-01T00:00:00"
        with mock.patch.object(self.settlement, "get_signature_status", mock.AsyncMock(return_value=None)), \
             mock.patch("bot.config.is_live_trading", return_value=True):
            rs = asyncio.run(self.settlement.reconcile_inflight())
        self.assertEqual(rs["removed"], 1)
        self.assertEqual(self.state.get_positions(), [])


@unittest.skipUnless(HAVE_SOLANA, "solders not installed")
class TestLiveSellSettlement(ExecBase):
    def _open_live_position(self, addr):
        pos = {"address": addr, "symbol": "LV", "name": "Live", "amount_sol": 1.0, "tokens_out": OUT_RAW,
               "entry_price": 1.0 / OUT_RAW, "current_price": 1.0 / OUT_RAW, "pnl_pct": 0.0, "tx_sig": "BUYSIG",
               "paper": False, "status": "open", "source": "manual", "decision_id": "d1"}
        self.state._positions[addr] = pos
        self.db.save_position(pos)
        return pos

    def _sell_patches(self, *, send=None, confirm="confirmed", fill=None):
        t = self.trader
        kp = Keypair()
        return [
            mock.patch.object(t, "is_paper_mode", return_value=False),
            mock.patch.object(t, "is_live_trading", return_value=True),
            mock.patch.object(t.httpx, "AsyncClient", _FakeJupiter),
            mock.patch("solders.transaction.VersionedTransaction", _FakeTx),
            mock.patch("bot.sniper._load_keypair", return_value=kp),
            mock.patch.object(t, "notify_sell", mock.AsyncMock()),
            mock.patch.object(self.settlement, "send_signed_tx", send or mock.AsyncMock(return_value="SELLSIG")),
            mock.patch.object(self.settlement, "confirm_signature", mock.AsyncMock(return_value=confirm)),
            mock.patch.object(self.settlement, "get_transaction_fill", mock.AsyncMock(return_value=fill)),
        ]

    def test_sell_uses_chain_sol_delta_for_pnl(self):
        addr = "SellOk11111111111111111111111111111111111111"
        pos = self._open_live_position(addr)
        # Wallet gained 1.3 SOL net on a 1.0 SOL position → +0.3 SOL / +30%
        fill = {"token_delta_raw": -OUT_RAW, "sol_delta_lamports": int(1.3e9), "fee_lamports": 5000}
        with _Stack(self._sell_patches(fill=fill)):
            asyncio.run(self.trader.sell_position(pos, reason="TP"))
        sells = [t for t in self.db.get_all_trades() if t["side"] == "SELL"]
        self.assertEqual(len(sells), 1)
        self.assertAlmostEqual(sells[0]["pnl_sol"], 0.3, places=9)
        self.assertAlmostEqual(sells[0]["pnl_pct"], 30.0, places=6)
        self.assertEqual(self.state.get_positions(), [])
        self.assertEqual(self.state._status["wins"], 1)

    def test_onchain_sell_failure_keeps_position_open(self):
        addr = "SellErr1111111111111111111111111111111111111"
        pos = self._open_live_position(addr)
        with _Stack(self._sell_patches(confirm="failed")):
            asyncio.run(self.trader.sell_position(pos, reason="SL"))
        kept = {p["address"]: p for p in self.state.get_positions()}[addr]
        self.assertEqual(kept["status"], "open"); self.assertFalse(kept.get("closing"))
        self.assertEqual([t for t in self.db.get_all_trades() if t["side"] == "SELL"], [])

    def test_sell_timeout_then_reconciler_finalizes(self):
        addr = "SellWait111111111111111111111111111111111111"
        pos = self._open_live_position(addr)
        with _Stack(self._sell_patches(confirm="timeout")):
            asyncio.run(self.trader.sell_position(pos, reason="TP"))
        kept = {p["address"]: p for p in self.state.get_positions()}[addr]
        self.assertEqual(kept["status"], "closing_sent"); self.assertTrue(kept.get("closing"))
        # A second seller cannot claim it meanwhile
        self.assertIsNone(self.state.mark_closing(addr))
        st = {"confirmationStatus": "finalized", "err": None}
        fill = {"token_delta_raw": -OUT_RAW, "sol_delta_lamports": int(0.8e9), "fee_lamports": 5000}
        with mock.patch.object(self.settlement, "get_signature_status", mock.AsyncMock(return_value=st)), \
             mock.patch.object(self.settlement, "get_transaction_fill", mock.AsyncMock(return_value=fill)), \
             mock.patch("bot.config.is_live_trading", return_value=True), \
             mock.patch.object(self.trader, "notify_sell", mock.AsyncMock()):
            rs = asyncio.run(self.settlement.reconcile_inflight())
        self.assertEqual(rs["closed"], 1)
        self.assertEqual(self.state.get_positions(), [])
        sells = [t for t in self.db.get_all_trades() if t["side"] == "SELL"]
        self.assertAlmostEqual(sells[0]["pnl_sol"], -0.2, places=9)


class TestModeAndRestart(ExecBase):
    def test_sell_refuses_mode_mismatch(self):
        addr = "Mode1111111111111111111111111111111111111111"
        pos = {"address": addr, "symbol": "PM", "amount_sol": 0.5, "tokens_out": OUT_RAW, "entry_price": 1e-12,
               "paper": True, "status": "open"}
        self.state._positions[addr] = pos
        with mock.patch.object(self.trader, "is_paper_mode", return_value=False), \
             mock.patch.object(self.trader, "is_live_trading", return_value=True):
            asyncio.run(self.trader.sell_position(pos, reason="MANUAL"))
        self.assertIn(addr, {p["address"] for p in self.state.get_positions()})
        self.assertFalse(pos.get("closing"))

    def test_restart_roundtrip_preserves_fields_and_seeds_dedup(self):
        pos = {"address": "RT111111111111111111111111111111111111111111", "symbol": "RT", "name": "Round Trip",
               "amount_sol": 0.5, "tokens_out": OUT_RAW, "entry_price": 5e-13, "tx_sig": "x", "score": 77,
               "paper": True, "source": "copy", "copy_wallet": "W" * 44, "alpha_score": 3.5, "market_cap": 12345.0,
               "liquidity": 31.0, "decision_id": "dRT"}
        self.state.add_position(dict(pos))
        self.state.reset_for_tests()
        self.assertEqual(self.state.get_positions(), [])
        summary = self.state.load()
        self.assertEqual(summary["positions"], 1)
        restored = self.state.get_positions()[0]
        for k, v in pos.items():
            self.assertEqual(restored.get(k), v, k)
        self.assertEqual(restored["status"], "open")
        self.assertIn(pos["address"], self.sniper._sniped, "dedup seeded from open positions")
        # and a second buy of the held mint is refused before any network call
        r = asyncio.run(self.sniper.execute_snipe(self._token(pos["address"]), amount_sol=0.1))
        self.assertIsNone(r)

    def test_load_pauses_on_mode_mismatch(self):
        pos = {"address": "MM111111111111111111111111111111111111111111", "symbol": "MM", "amount_sol": 0.5,
               "tokens_out": 1, "entry_price": 1.0, "paper": False, "status": "open"}
        self.db.save_position(pos)
        with mock.patch("bot.state.is_paper_mode", return_value=True):
            summary = self.state.load()
        self.assertEqual(summary["mode_mismatch"], 1)
        self.assertFalse(self.state.is_active())


class TestPaperNoRoute(ExecBase):
    def test_paper_buy_refuses_without_quote(self):
        self.broker.ensure_loaded(); self.broker._sol = 10.0
        with mock.patch.object(self.broker, "_jupiter_buy_quote", mock.AsyncMock(return_value=None)):
            pos = asyncio.run(self.broker.buy(self._token("NoRoute111111111111111111111111111111111111"), amount_sol=0.5))
        self.assertIsNone(pos)
        self.assertEqual(self.broker.get_sol_balance(), 10.0)

    def test_paper_sell_with_zero_balance_refuses(self):
        self.broker.ensure_loaded()
        pos = {"address": "Zero1111111111111111111111111111111111111111", "symbol": "Z", "tokens_out": OUT_RAW,
               "entry_price": 1e-12, "amount_sol": 0.5}
        with mock.patch.object(self.broker, "_jupiter_sell_quote", mock.AsyncMock(return_value=1.0)) as q:
            r = asyncio.run(self.broker.sell(pos))
        self.assertIsNone(r)
        q.assert_not_awaited()


class TestSimExclusion(ExecBase):
    def test_learner_and_analytics_exclude_sim_by_default(self):
        from bot import sim_replay
        import random
        rng = random.Random(1)
        for c in sim_replay.generate_synthetic_candidates(6, seed=1):
            sim_replay.simulate_closed_trade(c, buy_sol=0.5, rng=rng)
        self.assertEqual(self.db.get_joined_closed_trades(limit=50), [])
        self.assertEqual(len(self.db.get_joined_closed_trades(limit=50, include_sim=True)), 6)
        self.assertEqual(self.db.get_analytics(mode="paper")["total_trades"], 0)
        self.assertEqual(self.db.get_analytics(mode="paper", include_sim=True)["total_trades"], 6)
        from bot import risk_governor
        self.assertEqual(risk_governor.evaluate()["sample_size"], 0)


class TestSchemaAutoInit(unittest.TestCase):
    def test_connection_on_fresh_path_creates_schema(self):
        import bot.database as db
        with tempfile.TemporaryDirectory() as d:
            old_dir, old_path = db.DB_DIR, db.DB_PATH
            try:
                db.DB_DIR = Path(d); db.DB_PATH = Path(d) / "fresh.db"
                conn = db._get_connection()
                tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                conn.close()
                self.assertTrue({"trades", "positions", "decisions", "candidate_path"} <= tables)
            finally:
                db.DB_DIR, db.DB_PATH = old_dir, old_path


if __name__ == "__main__":
    unittest.main()
