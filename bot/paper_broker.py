"""
paper_broker.py — Simulated trading broker for PAPER_MODE

Buys/sells without signing or sending transactions.
Uses Jupiter quotes when available; falls back to a simple price model.
Tracks virtual SOL + token balances with a slippage model.

PRIVATE_KEY is never required here.
"""

from __future__ import annotations

import httpx
from datetime import datetime

# Test seam: httpx.MockTransport serving recorded Jupiter JSON
HTTP_TRANSPORT: httpx.AsyncBaseTransport | None = None

from bot.config import (
    BUY_AMOUNT_SOL, SLIPPAGE_PERCENT, SOL_MINT,
    JUPITER_QUOTE_URL, PAPER_STARTING_SOL, is_paper_mode, jupiter_headers,
)
from bot import database as db
from bot import state


def apply_buy_slippage(quoted_tokens: float, slippage_pct: float) -> float:
    """
    Worse fill on buy: you receive fewer tokens than the mid quote.
    tokens_out = quoted * (1 - slippage/100)
    """
    if quoted_tokens <= 0:
        return 0.0
    factor = max(0.0, 1.0 - (slippage_pct / 100.0))
    return quoted_tokens * factor


def apply_sell_slippage(quoted_sol: float, slippage_pct: float) -> float:
    """
    Worse fill on sell: you receive less SOL than the mid quote.
    sol_out = quoted * (1 - slippage/100)
    """
    if quoted_sol <= 0:
        return 0.0
    factor = max(0.0, 1.0 - (slippage_pct / 100.0))
    return quoted_sol * factor


def compute_entry_price(sol_spent: float, tokens_out: float) -> float:
    """SOL per token (same units sniper/trader use)."""
    if tokens_out <= 0:
        return 0.0
    return sol_spent / tokens_out


def compute_pnl_pct(entry_price: float, exit_price: float) -> float:
    if entry_price <= 0:
        return 0.0
    return ((exit_price - entry_price) / entry_price) * 100.0


def compute_pnl_sol(amount_sol: float, pnl_pct: float) -> float:
    return amount_sol * (pnl_pct / 100.0)


class PaperBroker:
    """
    In-memory paper account backed by SQLite via database.py.
    Singleton — import `broker` from this module.
    """

    def __init__(self):
        self._sol: float = PAPER_STARTING_SOL
        self._tokens: dict[str, dict] = {}  # address -> {symbol, balance}
        self._starting_sol: float = PAPER_STARTING_SOL
        self._loaded = False

    def ensure_loaded(self):
        if self._loaded:
            return
        acct = db.load_paper_account()
        if acct:
            self._sol = float(acct["sol_balance"])
            self._starting_sol = float(acct["starting_sol"])
        else:
            self._sol = PAPER_STARTING_SOL
            self._starting_sol = PAPER_STARTING_SOL
            db.save_paper_account(self._sol, self._starting_sol)
        for row in db.load_paper_token_balances():
            self._tokens[row["token_address"]] = {
                "symbol": row["symbol"],
                "balance": float(row["balance"]),
            }
        self._loaded = True

    def _persist(self):
        db.save_paper_account(self._sol, self._starting_sol)
        for addr, info in list(self._tokens.items()):
            if info["balance"] <= 0:
                db.delete_paper_token_balance(addr)
                self._tokens.pop(addr, None)
            else:
                db.save_paper_token_balance(addr, info["symbol"], info["balance"])

    # ── Quotes ─────────────────────────────────────────────

    async def _jupiter_buy_quote(self, token_address: str, amount_sol: float) -> float | None:
        """Return mid-quote token amount for spending amount_sol. None on failure."""
        lamports = int(amount_sol * 1_000_000_000)
        if lamports <= 0:
            return None
        slippage_bps = int(SLIPPAGE_PERCENT * 100)
        try:
            async with httpx.AsyncClient(timeout=8, transport=HTTP_TRANSPORT, headers=jupiter_headers()) as client:
                resp = await client.get(JUPITER_QUOTE_URL, params={
                    "inputMint": SOL_MINT,
                    "outputMint": token_address,
                    "amount": lamports,
                    "slippageBps": slippage_bps,
                })
                resp.raise_for_status()
                data = resp.json()
                if "error" in data:
                    return None
                return float(int(data.get("outAmount", 0)))
        except Exception:
            return None

    async def _jupiter_sell_quote(self, token_address: str, tokens_amount: float) -> float | None:
        """Return mid-quote SOL for selling tokens_amount. None on failure."""
        amount = int(tokens_amount)
        if amount <= 0:
            return None
        slippage_bps = int(SLIPPAGE_PERCENT * 100)
        try:
            async with httpx.AsyncClient(timeout=8, transport=HTTP_TRANSPORT, headers=jupiter_headers()) as client:
                resp = await client.get(JUPITER_QUOTE_URL, params={
                    "inputMint": token_address,
                    "outputMint": SOL_MINT,
                    "amount": amount,
                    "slippageBps": slippage_bps,
                })
                resp.raise_for_status()
                data = resp.json()
                if "error" in data or "outAmount" not in data:
                    return None
                return int(data["outAmount"]) / 1e9
        except Exception:
            return None

    # ── Trading ────────────────────────────────────────────

    async def buy(self, token: dict, amount_sol: float | None = None) -> dict | None:
        """
        Simulate a buy. Returns a position dict or None on failure.
        Never signs or sends a transaction.
        """
        self.ensure_loaded()
        address = token["address"]
        symbol = token.get("symbol", "???")
        buy_sol = amount_sol if amount_sol is not None else BUY_AMOUNT_SOL

        if buy_sol <= 0:
            state.log("WARN", f"[PAPER] {symbol} — invalid buy amount")
            return None
        if buy_sol > self._sol:
            state.log("WARN", f"[PAPER] {symbol} — insufficient paper SOL ({self._sol:.4f} < {buy_sol})")
            return None

        quoted = await self._jupiter_buy_quote(address, buy_sol)
        if quoted is None or quoted <= 0:
            # No route = no trade. (The old fallback invented a fill at 1e6 tokens/SOL,
            # which then read as -100% on the first real quote and poisoned learning.)
            state.log("WARN", f"[PAPER] {symbol} — no Jupiter route/quote; refusing paper buy")
            return None
        used_fallback = False

        tokens_out = apply_buy_slippage(float(quoted), SLIPPAGE_PERCENT)
        if tokens_out <= 0:
            state.log("WARN", f"[PAPER] {symbol} — zero tokens after slippage")
            return None

        self._sol -= buy_sol
        prev = self._tokens.get(address, {"symbol": symbol, "balance": 0.0})
        prev["symbol"] = symbol
        prev["balance"] = float(prev["balance"]) + tokens_out
        self._tokens[address] = prev
        self._persist()

        entry_price = compute_entry_price(buy_sol, tokens_out)
        position = {
            "address": address,
            "symbol": symbol,
            "name": token.get("name", symbol),
            "amount_sol": buy_sol,
            "tokens_out": tokens_out,
            "entry_price": entry_price,
            "tx_sig": "paper_simulated",
            "score": token.get("score", 0),
            "paper": True,
            "quote_fallback": used_fallback,
            # Learning / history features
            "source": token.get("source", "pump.fun"),
            "alpha_score": token.get("alpha_score"),
            "market_cap": token.get("market_cap", 0),
            "holders": token.get("holders", 0),
            "buy_tax": token.get("buy_tax", 0),
            "sell_tax": token.get("sell_tax", 0),
            "lp_locked": bool(token.get("lp_locked")),
            "filter_score": token.get("filter_score", token.get("score", 0)),
            "liquidity": float(token.get("liquidity") or 0),
            "curve_pct": float(token.get("curve_pct") or 0),
            "wallet": token.get("wallet") or token.get("copy_wallet") or "",
            "copy_wallet": token.get("copy_wallet") or token.get("wallet") or "",
            "bonding_curve": token.get("bonding_curve") or "",
            "market_cap_sol": token.get("market_cap_sol"),
        }
        state.log(
            "BUY",
            f"[PAPER] {symbol} — {buy_sol} SOL → {tokens_out:.0f} tokens | bal {self._sol:.4f} SOL",
        )
        return position

    async def sell(self, position: dict, pct: float = 100) -> dict | None:
        """
        Simulate a sell. Returns result dict with pnl, or None on failure.
        Does NOT remove the position — caller decides after success.
        """
        self.ensure_loaded()
        address = position["address"]
        symbol = position.get("symbol", "???")
        # Balance is the only source of truth: a zero balance means nothing to
        # sell, never "sell what the position says" (that re-sold closed positions).
        held = float(self._tokens.get(address, {}).get("balance", 0) or 0)
        tokens_to_sell = int(held * (pct / 100.0)) if held >= 1 else held * (pct / 100.0)
        if tokens_to_sell <= 0:
            state.log("WARN", f"[PAPER] {symbol} — no paper tokens to sell")
            return None

        quoted_sol = await self._jupiter_sell_quote(address, tokens_to_sell)
        if quoted_sol is None:
            state.log("WARN", f"[PAPER] {symbol} — no Jupiter sell route/quote; keeping position")
            return None
        used_fallback = False

        sol_out = apply_sell_slippage(float(quoted_sol), SLIPPAGE_PERCENT)
        exit_price = sol_out / tokens_to_sell if tokens_to_sell > 0 else 0.0
        entry = float(position.get("entry_price", 0) or 0)
        pnl_pct = compute_pnl_pct(entry, exit_price)
        amount_sol = float(position.get("amount_sol", 0) or 0) * (pct / 100.0)
        pnl_sol = compute_pnl_sol(amount_sol, pnl_pct)

        self._sol += sol_out
        if address in self._tokens:
            self._tokens[address]["balance"] = max(
                0.0, float(self._tokens[address]["balance"]) - tokens_to_sell
            )
        self._persist()

        state.log(
            "SELL",
            f"[PAPER] {symbol} — +{sol_out:.4f} SOL ({pnl_pct:+.1f}%) | bal {self._sol:.4f} SOL",
        )
        return {
            "sol_out": sol_out,
            "tokens_sold": tokens_to_sell,
            "exit_price": exit_price,
            "pnl_pct": pnl_pct,
            "pnl_sol": pnl_sol,
            "tx_sig": "paper_simulated",
            "quote_fallback": used_fallback,
            "won": pnl_sol > 0,
        }

    def reset_for_tests(self):
        """Forget in-memory balances so the next call reloads from the (test) DB."""
        self._sol = PAPER_STARTING_SOL
        self._starting_sol = PAPER_STARTING_SOL
        self._tokens = {}
        self._loaded = False

    # ── Account views ──────────────────────────────────────

    def get_sol_balance(self) -> float:
        self.ensure_loaded()
        return self._sol

    def get_starting_sol(self) -> float:
        self.ensure_loaded()
        return self._starting_sol

    def get_token_balances(self) -> dict:
        self.ensure_loaded()
        return {k: dict(v) for k, v in self._tokens.items()}

    def get_unrealized_pnl_sol(self, positions: list[dict] | None = None) -> float:
        """Rough unrealized PnL from open positions' pnl_pct fields."""
        self.ensure_loaded()
        positions = positions if positions is not None else state.get_positions()
        total = 0.0
        for p in positions:
            total += compute_pnl_sol(
                float(p.get("amount_sol", 0) or 0),
                float(p.get("pnl_pct", 0) or 0),
            )
        return total

    def get_snapshot(self) -> dict:
        self.ensure_loaded()
        realized = self._sol - self._starting_sol
        # token notionals are tracked via positions PnL; SOL delta is primary realized figure
        return {
            "paper_mode": True,
            "sol_balance": round(self._sol, 6),
            "starting_sol": round(self._starting_sol, 6),
            "realized_pnl_sol": round(realized, 6),
            "token_balances": self.get_token_balances(),
        }


# Module-level singleton (lazy-loaded on first use)
broker = PaperBroker()


def get_broker() -> PaperBroker:
    if is_paper_mode():
        broker.ensure_loaded()
    return broker
