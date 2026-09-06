"""
Offline unit tests for paper broker math — no network, no PRIVATE_KEY.
Run:  python -m pytest tests/test_paper_broker.py -q
  or: python -m unittest tests.test_paper_broker -v
"""

import os
import sys
import unittest
from pathlib import Path

# Ensure project root is on path
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Force paper mode before importing bot modules
os.environ.setdefault("PAPER_MODE", "true")
os.environ.setdefault("CONFIRM_LIVE", "")
os.environ.setdefault("PAPER_STARTING_SOL", "10")

from bot.paper_broker import (
    apply_buy_slippage,
    apply_sell_slippage,
    compute_entry_price,
    compute_pnl_pct,
    compute_pnl_sol,
)


class TestSlippageMath(unittest.TestCase):
    def test_buy_slippage_reduces_tokens(self):
        quoted = 1_000_000.0
        out = apply_buy_slippage(quoted, 10)
        self.assertAlmostEqual(out, 900_000.0)

    def test_buy_slippage_zero(self):
        self.assertAlmostEqual(apply_buy_slippage(5000, 0), 5000)

    def test_buy_slippage_full(self):
        self.assertAlmostEqual(apply_buy_slippage(5000, 100), 0.0)

    def test_buy_negative_tokens(self):
        self.assertEqual(apply_buy_slippage(0, 15), 0.0)
        self.assertEqual(apply_buy_slippage(-1, 15), 0.0)

    def test_sell_slippage_reduces_sol(self):
        self.assertAlmostEqual(apply_sell_slippage(1.0, 15), 0.85)

    def test_sell_slippage_zero(self):
        self.assertAlmostEqual(apply_sell_slippage(2.5, 0), 2.5)


class TestPnLMath(unittest.TestCase):
    def test_entry_price(self):
        self.assertAlmostEqual(compute_entry_price(0.5, 1_000_000), 0.5 / 1_000_000)

    def test_entry_price_zero_tokens(self):
        self.assertEqual(compute_entry_price(0.5, 0), 0.0)

    def test_pnl_pct_double(self):
        self.assertAlmostEqual(compute_pnl_pct(1.0, 2.0), 100.0)

    def test_pnl_pct_loss(self):
        self.assertAlmostEqual(compute_pnl_pct(1.0, 0.7), -30.0)

    def test_pnl_pct_zero_entry(self):
        self.assertEqual(compute_pnl_pct(0, 1.0), 0.0)

    def test_pnl_sol(self):
        self.assertAlmostEqual(compute_pnl_sol(0.5, 100), 0.5)
        self.assertAlmostEqual(compute_pnl_sol(1.0, -30), -0.3)


class TestRoundTripMath(unittest.TestCase):
    """Simulate a paper buy+sell fill without touching the network."""

    def test_breakeven_after_symmetric_slippage_is_negative(self):
        # Buy: spend 1 SOL, mid-quote 1e6 tokens, 10% slip → 900k tokens
        buy_sol = 1.0
        mid_tokens = 1_000_000.0
        tokens = apply_buy_slippage(mid_tokens, 10)
        entry = compute_entry_price(buy_sol, tokens)

        # Sell at same mid price (tokens * entry before buy slip) with 10% sell slip
        # Mid SOL for those tokens at original mid rate: tokens / 1e6
        mid_sol = tokens / 1_000_000.0
        sol_out = apply_sell_slippage(mid_sol, 10)
        exit_price = sol_out / tokens
        pnl_pct = compute_pnl_pct(entry, exit_price)
        pnl_sol = compute_pnl_sol(buy_sol, pnl_pct)

        # Round-trip with slippage both ways must lose money at flat market
        self.assertLess(pnl_sol, 0)
        self.assertLess(sol_out, buy_sol)

    def test_profit_when_price_doubles_enough(self):
        buy_sol = 1.0
        tokens = apply_buy_slippage(1_000_000.0, 10)  # 900k
        entry = compute_entry_price(buy_sol, tokens)
        # Mid sell quote as if price 2.5x (2.5 SOL for original 1e6 tokens scale)
        mid_sol = (tokens / 1_000_000.0) * 2.5
        sol_out = apply_sell_slippage(mid_sol, 10)
        exit_price = sol_out / tokens
        pnl_pct = compute_pnl_pct(entry, exit_price)
        self.assertGreater(pnl_pct, 0)
        self.assertGreater(compute_pnl_sol(buy_sol, pnl_pct), 0)


class TestLiveGate(unittest.TestCase):
    def test_paper_default(self):
        from bot.config import is_paper_mode, is_live_trading
        # env forced paper above
        self.assertTrue(is_paper_mode())
        self.assertFalse(is_live_trading())


if __name__ == "__main__":
    unittest.main()
