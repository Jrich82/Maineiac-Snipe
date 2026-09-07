"""
trader.py — Take Profit / Stop Loss Watcher

Runs in the background, checking every open position every 10 seconds.
When a position hits your TP or SL target, it automatically sells.

Paper mode routes sells through PaperBroker (no signing).
Live sells only remove the position after a successful transaction.
"""

import asyncio
import httpx
import base64

from bot.config import (
    RPC_URL, TAKE_PROFIT_PERCENT, STOP_LOSS_PERCENT, SOL_MINT,
    JUPITER_QUOTE_URL, JUPITER_SWAP_URL, SLIPPAGE_PERCENT,
    is_paper_mode, is_live_trading,
)
from bot import state
from bot.notifications import notify_sell
from bot.database import save_trade
from bot import journal
from bot.config import NO_PRICE_STRANDED_MINUTES
from datetime import datetime, timezone

CHECK_INTERVAL = 10
# Entry vs first-observed-price ratio beyond which the trader refuses to act
FIRST_TICK_MAX_RATIO = 1000.0


async def run_trader():
    """Main trader loop. Runs forever, checking positions every CHECK_INTERVAL seconds."""
    state.log("INFO", f"Trader started. Checking positions every {CHECK_INTERVAL}s")

    while True:
        try:
            positions = state.get_positions()

            if not positions:
                await asyncio.sleep(CHECK_INTERVAL)
                continue

            tasks = [check_position(pos) for pos in positions]
            await asyncio.gather(*tasks, return_exceptions=True)

        except Exception as e:
            state.log("WARN", f"Trader loop error: {e}")

        await asyncio.sleep(CHECK_INTERVAL)


async def check_position(position: dict):
    """Check a single position's current price and decide to hold or sell."""
    address = position["address"]
    symbol  = position.get("symbol", "???")
    entry   = position.get("entry_price", 0)

    if entry <= 0:
        return

    current_price = await get_token_price(address)
    if current_price is None:
        _note_no_price(position)
        return
    if position.get("no_price_since"):
        position.pop("no_price_since", None)
        position["no_price_ticks"] = 0

    # First-tick sanity guard. A position that has never been priced and
    # whose first observed price differs from entry by >1000x is not a real
    # 10-second market move; it is a units mismatch or a fabricated fill
    # (e.g. the paper fallback price). Refuse to act rather than sell into
    # slippage and record a fictional PnL. Once a sane price has been seen,
    # normal TP/SL applies, including genuine -90% rugs.
    if not position.get("current_price"):
        ratio = current_price / entry
        if ratio > FIRST_TICK_MAX_RATIO or ratio < 1 / FIRST_TICK_MAX_RATIO:
            state.log(
                "CRITICAL",
                f"{symbol} — entry {entry:.3e} vs first price {current_price:.3e} "
                f"differ by >{FIRST_TICK_MAX_RATIO:.0f}x; refusing to act (units mismatch?)",
            )
            return

    pnl_pct = ((current_price - entry) / entry) * 100

    state.update_position(address, {
        "current_price": current_price,
        "pnl_pct": pnl_pct,
    })

    if pnl_pct >= TAKE_PROFIT_PERCENT:
        state.log("SELL", f"{symbol} hit TP! +{pnl_pct:.1f}% — selling")
        await sell_position(position, reason="TP")
        return

    if pnl_pct <= -STOP_LOSS_PERCENT:
        state.log("SELL", f"{symbol} hit SL. {pnl_pct:.1f}% — selling")
        await sell_position(position, reason="SL")
        return

    arrow = "📈" if pnl_pct >= 0 else "📉"
    print(f"[TRADER] {arrow} {symbol} | {pnl_pct:+.1f}% | price: {current_price:.8f}")


def _note_no_price(position: dict) -> None:
    """
    Track how long a position has had no price. After NO_PRICE_STRANDED_MINUTES
    mark it STRANDED once: CRITICAL log, journal event, Telegram, persisted
    stranded_at. The position is kept (nothing to sell into), but it stops
    being an invisible hold. A rug with no route looks exactly like this.
    """
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    position["no_price_ticks"] = int(position.get("no_price_ticks") or 0) + 1
    since_iso = position.get("no_price_since")
    if not since_iso:
        position["no_price_since"] = now.isoformat()
        return
    if position.get("stranded_at"):
        return
    try:
        since = datetime.fromisoformat(str(since_iso))
    except Exception:
        position["no_price_since"] = now.isoformat()
        return
    if (now - since).total_seconds() >= NO_PRICE_STRANDED_MINUTES * 60:
        symbol = position.get("symbol", "???")
        state.update_position(position["address"], {"stranded_at": now.isoformat()})
        try:
            from bot.database import save_position
            save_position(position)
        except Exception:
            pass
        state.log("CRITICAL", f"{symbol} — no price for {NO_PRICE_STRANDED_MINUTES}+ min "
                              f"({position['no_price_ticks']} ticks); marking STRANDED, position kept")
        journal.emit("stranded", decision_id=position.get("decision_id"), mint=position["address"],
                     symbol=symbol, amount_sol=position.get("amount_sol"), no_price_ticks=position["no_price_ticks"],
                     no_price_since=since_iso)
        try:
            import asyncio
            from bot.notifications import send_telegram
            asyncio.get_event_loop().create_task(send_telegram(
                f"⚠️ <b>STRANDED: {symbol}</b>\nNo price for {NO_PRICE_STRANDED_MINUTES}+ minutes. "
                f"Position kept ({position.get('amount_sol')} SOL). Check the mint on Solscan."))
        except Exception:
            pass


async def get_token_price(token_address: str) -> float | None:
    """Get current token price in SOL using Jupiter's quote API."""
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            resp = await client.get(JUPITER_QUOTE_URL, params={
                "inputMint":   token_address,
                "outputMint":  SOL_MINT,
                "amount":      1_000_000,
                "slippageBps": 500,
            })
            resp.raise_for_status()
            data = resp.json()

            if "outAmount" in data:
                sol_out = int(data["outAmount"]) / 1e9
                return sol_out / 1_000_000
            return None

    except Exception:
        return None


async def sell_position(position: dict, reason: str = "MANUAL", pct: float = 100):
    """
    Sell a position. pct=100 sells everything, pct=50 sells half.

    Paper: PaperBroker simulation (always closes on success).
    Live: Jupiter swap; position is ONLY removed after a successful send.
    """
    symbol  = position.get("symbol", "???")
    address = position["address"]
    pnl     = position.get("pnl_pct", 0)
    amount_sol = position.get("amount_sol", 0)

    # ── Paper path ─────────────────────────────────────────
    if is_paper_mode():
        from bot.paper_broker import get_broker
        result = await get_broker().sell(position, pct=pct)
        if not result:
            state.log("WARN", f"[PAPER] {symbol} — sell failed, keeping position")
            return

        pnl = result["pnl_pct"]
        pnl_sol = result["pnl_sol"]
        won = result["won"]
        tx_sig = result.get("tx_sig", "paper_simulated")

        save_trade(
            token_address=address,
            symbol=symbol,
            name=position.get("name", ""),
            side="SELL",
            amount_sol=amount_sol,
            tokens_amount=result.get("tokens_sold", position.get("tokens_out", 0)),
            price=result.get("exit_price", position.get("current_price", 0)),
            tx_sig=tx_sig,
            score=position.get("score", 0),
            reason=reason,
            pnl_sol=pnl_sol,
            pnl_pct=pnl,
            is_paper=True,
        )
        state.remove_position(address)
        state.record_trade(won=won, pnl_sol=pnl_sol)
        journal.emit("sell", decision_id=position.get("decision_id"), mint=address, symbol=symbol, mode="paper",
                     reason=reason, pct=pct, pnl_pct=pnl, pnl_sol=pnl_sol, sol_out=result.get("sol_out"),
                     exit_price=result.get("exit_price"), quote_fallback=result.get("quote_fallback"))
        state.log("SELL", f"[PAPER] {symbol} {reason} — {pnl:+.1f}% | {pnl_sol:+.3f} SOL")
        await notify_sell(position, reason)
        return

    # ── Live path ──────────────────────────────────────────
    if not is_live_trading():
        state.log("WARN", "Live sell blocked — dual confirmation not set; keeping position")
        return

    try:
        from solders.transaction import VersionedTransaction
        from solana.rpc.async_api import AsyncClient
        try:
            from solana.rpc.types import TxOpts  # solana-py < 0.40
        except ImportError:  # solana-py >= 0.40 moved it
            from solana.rpc.models import TxOpts
        from bot.sniper import _load_keypair

        keypair = _load_keypair()
        wallet_address = str(keypair.pubkey())

        tokens_to_sell = int(position.get("tokens_out", 0) * (pct / 100))
        if tokens_to_sell <= 0:
            state.log("WARN", f"{symbol} — no tokens to sell")
            return

        slippage_bps = int(SLIPPAGE_PERCENT * 100)

        async with httpx.AsyncClient(timeout=10) as client:
            quote_resp = await client.get(JUPITER_QUOTE_URL, params={
                "inputMint":   address,
                "outputMint":  SOL_MINT,
                "amount":      tokens_to_sell,
                "slippageBps": slippage_bps,
            })
            quote_resp.raise_for_status()
            quote = quote_resp.json()

            if "error" in quote:
                state.log("WARN", f"{symbol} — sell quote failed: {quote['error']} (keeping position)")
                return

            swap_resp = await client.post(JUPITER_SWAP_URL, json={
                "quoteResponse":             quote,
                "userPublicKey":             wallet_address,
                "wrapAndUnwrapSol":          True,
                "prioritizationFeeLamports": 50000,
            })
            swap_resp.raise_for_status()
            swap_data = swap_resp.json()

            if "swapTransaction" not in swap_data:
                state.log("WARN", f"{symbol} — could not build sell transaction (keeping position)")
                return

            tx_bytes = base64.b64decode(swap_data["swapTransaction"])
            tx = VersionedTransaction.from_bytes(tx_bytes)
            tx.sign([keypair])

            async with AsyncClient(RPC_URL) as rpc:
                result = await rpc.send_raw_transaction(
                    bytes(tx),
                    opts=TxOpts(skip_preflight=True, max_retries=3)
                )
                tx_sig = str(result.value)

        pnl_sol = amount_sol * (pnl / 100)
        won = pnl > 0

        save_trade(
            token_address=address,
            symbol=symbol,
            name=position.get("name", ""),
            side="SELL",
            amount_sol=amount_sol,
            tokens_amount=position.get("tokens_out", 0),
            price=position.get("current_price", 0),
            tx_sig=tx_sig,
            score=position.get("score", 0),
            reason=reason,
            pnl_sol=pnl_sol,
            pnl_pct=pnl,
            is_paper=False,
        )
        state.remove_position(address)
        state.record_trade(won=won, pnl_sol=pnl_sol)
        journal.emit("sell", decision_id=position.get("decision_id"), mint=address, symbol=symbol, mode="live",
                     reason=reason, pct=pct, pnl_pct=pnl, pnl_sol=pnl_sol, tx_sig=tx_sig,
                     tokens_to_sell=tokens_to_sell, quote_out=quote.get("outAmount"),
                     price_impact_pct=quote.get("priceImpactPct"), slippage_bps=slippage_bps)
        state.log("SELL", f"[LIVE] {symbol} {reason} — {pnl:+.1f}% | {pnl_sol:+.3f} SOL | tx: {tx_sig[:16]}...")
        await notify_sell(position, reason)

    except Exception as e:
        # CRITICAL FIX: do NOT drop the position on failed live sells
        state.log("WARN", f"{symbol} — sell execution error: {e} (keeping position)")
        journal.emit("sell_failed", decision_id=position.get("decision_id"), mint=address, symbol=symbol,
                     reason=reason, err=str(e))
