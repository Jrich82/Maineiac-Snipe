"""
Offline tests for the money path: sniper -> state -> trader.

These exercise execute_snipe (paper and live) and check_position with the
network fully faked (Jupiter HTTP, Solana RPC, transaction signing). They
never sign or send anything and never read a real .env key.

The live-path test pins the entry-price unit convention: sniper must store
entry_price in the same unit (SOL per raw token unit) that trader.get_token_price
returns, or every live position stop-losses on its first tick.

Run:
  python -m unittest tests.test_trading_core -v
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Import-time safety: never let these tests see a live configuration.
os.environ["PAPER_MODE"] = "true"
os.environ["CONFIRM_LIVE"] = ""
os.environ["TELEGRAM_BOT_TOKEN"] = ""
os.environ["TELEGRAM_CHAT_ID"] = ""

try:  # solders/solana are in requirements.txt but the live-path test skips cleanly without them
    from solders.keypair import Keypair  # noqa: F401
    HAVE_SOLANA = True
except ImportError:  # pragma: no cover
    HAVE_SOLANA = False


BUY_SOL = 0.5
# A 6-decimal token: 1,000,000 whole tokens = 1e12 raw units for 0.5 SOL.
OUT_RAW = 1_000_000 * 10**6
TRUE_SOL_PER_RAW = BUY_SOL / OUT_RAW


def _trader_price_for(sol_per_raw: float) -> float:
    """Mirror trader.get_token_price's conversion for a 1_000_000-raw-unit quote."""
    out_amount_lamports = int(1_000_000 * sol_per_raw * 1e9)
    return (out_amount_lamports / 1e9) / 1_000_000


class _FakeResp:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


class _FakeJupiterClient:
    """Stands in for httpx.AsyncClient inside bot.sniper."""

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, params=None):
        return _FakeResp({"outAmount": str(OUT_RAW), "inAmount": str(int(BUY_SOL * 1e9))})

    async def post(self, url, json=None):
        return _FakeResp({"swapTransaction": "AA=="})


class _FakeVersionedTransaction:
    @classmethod
    def from_bytes(cls, _raw):
        return cls()

    def sign(self, _signers):
        return None

    def __bytes__(self):
        return b"fake-signed-tx"


class _FakeRpcClient:
    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def send_raw_transaction(self, _tx_bytes, opts=None):
        return SimpleNamespace(value="FAKE_SIGNATURE_1111111111111111111111111111")


class TradingCoreBase(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        import bot.database as db
        db.DB_DIR = Path(self._tmpdir.name)
        db.DB_PATH = Path(self._tmpdir.name) / "test_trading_core.db"
        db.init_db()

        import bot.state as state
        import bot.sniper as sniper
        import bot.trader as trader
        self.state, self.sniper, self.trader = state, sniper, trader
        state._positions.clear()
        sniper._sniped.clear()

    def tearDown(self):
        self.state._positions.clear()
        self.sniper._sniped.clear()
        self._tmpdir.cleanup()

    def _token(self, addr: str) -> dict:
        return {"address": addr, "symbol": "TEST", "name": "Test Token",
                "score": 100, "filter_score": 100, "source": "manual"}


@unittest.skipUnless(HAVE_SOLANA, "solders/solana not installed")
class TestLiveEntryPriceUnits(TradingCoreBase):
    def test_live_buy_then_first_tick_reads_flat_pnl(self):
        """Live entry price must be in the unit trader compares against.

        Before the fix, sniper stored lamports/raw-unit while trader priced in
        SOL/raw-unit; at an unchanged price the first tick read -100% and SL fired.
        """
        from solders.keypair import Keypair
        sniper, trader, state = self.sniper, self.trader, self.state
        token = self._token("LiveMint1111111111111111111111111111111111")

        with mock.patch.object(sniper, "is_paper_mode", return_value=False), \
             mock.patch.object(sniper, "is_live_trading", return_value=True), \
             mock.patch.object(sniper, "DEVNET_MODE", False), \
             mock.patch.object(sniper, "_load_keypair", return_value=Keypair()), \
             mock.patch.object(sniper.httpx, "AsyncClient", _FakeJupiterClient), \
             mock.patch("solders.transaction.VersionedTransaction", _FakeVersionedTransaction), \
             mock.patch("solana.rpc.async_api.AsyncClient", _FakeRpcClient), \
             mock.patch.object(sniper, "notify_snipe", mock.AsyncMock()):
            position = asyncio.run(sniper.execute_snipe(token, amount_sol=BUY_SOL))

        self.assertIsNotNone(position, "live snipe should produce a position with the network faked")
        self.assertEqual(position["tokens_out"], OUT_RAW)
        self.assertFalse(position["paper"])

        # Market did not move: trader observes exactly the fill price.
        async def unchanged_price(_addr):
            return _trader_price_for(TRUE_SOL_PER_RAW)

        sell = mock.AsyncMock()
        with mock.patch.object(trader, "get_token_price", unchanged_price), \
             mock.patch.object(trader, "sell_position", sell):
            asyncio.run(trader.check_position(position))

        pos = {p["address"]: p for p in state.get_positions()}[token["address"]]
        # The tick must have been accepted and priced (the first-tick guard
        # refusing to act would also mean the units are wrong).
        self.assertIn("pnl_pct", pos, "first tick was rejected: entry/current units disagree")
        self.assertLess(abs(pos["pnl_pct"]), 1.0,
                        f"unchanged price should read ~0% PnL, got {pos['pnl_pct']}")
        sell.assert_not_awaited()


class TestPaperEntryPriceUnits(TradingCoreBase):
    def test_paper_buy_then_first_tick_reads_flat_pnl(self):
        """Paper path parity: same fill, same unit, same flat PnL at unchanged price."""
        sniper, trader, state = self.sniper, self.trader, self.state
        from bot import paper_broker
        token = self._token("PaperMint111111111111111111111111111111111")
        broker = paper_broker.get_broker()
        broker.ensure_loaded()
        broker._sol = 10.0

        with mock.patch.object(sniper, "is_paper_mode", return_value=True), \
             mock.patch.object(broker, "_jupiter_buy_quote", mock.AsyncMock(return_value=float(OUT_RAW))), \
             mock.patch.object(sniper, "notify_snipe", mock.AsyncMock()):
            position = asyncio.run(sniper.execute_snipe(token, amount_sol=BUY_SOL))

        self.assertIsNotNone(position)
        entry = position["entry_price"]

        async def unchanged_price(_addr):
            return _trader_price_for(entry)

        sell = mock.AsyncMock()
        with mock.patch.object(trader, "get_token_price", unchanged_price), \
             mock.patch.object(trader, "sell_position", sell):
            asyncio.run(trader.check_position(position))

        pos = {p["address"]: p for p in state.get_positions()}[token["address"]]
        self.assertIn("pnl_pct", pos)
        self.assertLess(abs(pos["pnl_pct"]), 1.0)
        sell.assert_not_awaited()


class TestFirstTickSanityGuard(TradingCoreBase):
    def test_absurd_first_price_freezes_instead_of_selling(self):
        """A >1000x gap between entry and the first observed price is a units
        or data error, not a 10-second market move. The trader must refuse to
        act rather than sell into 15% slippage."""
        trader, state = self.trader, self.state
        addr = "GuardMint111111111111111111111111111111111"
        position = {"address": addr, "symbol": "GUARD", "name": "Guard", "amount_sol": BUY_SOL,
                    "tokens_out": OUT_RAW, "entry_price": TRUE_SOL_PER_RAW * 1e9,  # wrong unit
                    "tx_sig": "x", "score": 100, "paper": True, "source": "manual"}
        state._positions[addr] = position  # bypass add_position: no trade rows needed

        async def real_price(_addr):
            return _trader_price_for(TRUE_SOL_PER_RAW)

        sell = mock.AsyncMock()
        with mock.patch.object(trader, "get_token_price", real_price), \
             mock.patch.object(trader, "sell_position", sell):
            asyncio.run(trader.check_position(position))

        sell.assert_not_awaited()
        self.assertNotIn("pnl_pct", position, "a rejected first tick must not record a fictional PnL")
        self.assertIn(addr, {p["address"] for p in state.get_positions()}, "position must stay open")

    def test_real_stop_loss_still_fires_after_first_tick(self):
        """The guard applies only before any price has been observed. A genuine
        -40% move on a position that already has a price must still sell."""
        trader, state = self.trader, self.state
        addr = "SLMint1111111111111111111111111111111111111"
        position = {"address": addr, "symbol": "SL", "name": "SL", "amount_sol": BUY_SOL,
                    "tokens_out": OUT_RAW, "entry_price": TRUE_SOL_PER_RAW,
                    "current_price": TRUE_SOL_PER_RAW, "pnl_pct": 0.0,
                    "tx_sig": "x", "score": 100, "paper": True, "source": "manual"}
        state._positions[addr] = position

        async def dumped_price(_addr):
            return _trader_price_for(TRUE_SOL_PER_RAW * 0.6)

        sell = mock.AsyncMock()
        with mock.patch.object(trader, "get_token_price", dumped_price), \
             mock.patch.object(trader, "sell_position", sell):
            asyncio.run(trader.check_position(position))

        sell.assert_awaited_once()
        self.assertEqual(sell.await_args.kwargs.get("reason"), "SL")


class TestEntryPriceFormula(unittest.TestCase):
    def test_paper_formula_matches_trader_unit(self):
        from bot.paper_broker import compute_entry_price
        entry = compute_entry_price(BUY_SOL, OUT_RAW)
        observed = _trader_price_for(entry)
        self.assertAlmostEqual(observed / entry, 1.0, places=6)


if __name__ == "__main__":
    unittest.main()
