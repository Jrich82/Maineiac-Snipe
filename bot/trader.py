"""
trader.py — Take Profit / Stop Loss Watcher

Runs in the background, checking every open position every 10 seconds.
When a position hits your TP or SL target, it automatically sells.

Think of it as a price alert system that also presses the sell button.
"""

import asyncio
import httpx

from bot.config import (
    RPC_URL, TAKE_PROFIT_PERCENT, STOP_LOSS_PERCENT, SOL_MINT,
    JUPITER_QUOTE_URL
)
from bot import state
from bot.notifications import notify_sell
from bot.database import save_trade

# How often to check prices (seconds)
CHECK_INTERVAL = 10


async def run_trader():
    """
    Main trader loop. Runs forever, checking positions every CHECK_INTERVAL seconds.
    """
    state.log("INFO", f"Trader started. Checking positions every {CHECK_INTERVAL}s")

    while True:
        try:
            positions = state.get_positions()

            if not positions:
                await asyncio.sleep(CHECK_INTERVAL)
                continue

            # Check each open position
            tasks = [check_position(pos) for pos in positions]
            await asyncio.gather(*tasks, return_exceptions=True)

        except Exception as e:
            state.log("WARN", f"Trader loop error: {e}")

        await asyncio.sleep(CHECK_INTERVAL)


async def check_position(position: dict):
    """
    Check a single position's current price and decide to hold or sell.
    """
    address = position["address"]
    symbol  = position.get("symbol", "???")
    entry   = position.get("entry_price", 0)

    if entry <= 0:
        return

    # Get current price via Jupiter quote (1 token → SOL)
    current_price = await get_token_price(address)
    if current_price is None:
        return

    # Calculate profit/loss percentage
    pnl_pct = ((current_price - entry) / entry) * 100

    # Update position in state with latest price
    state.update_position(address, {
        "current_price": current_price,
        "pnl_pct": pnl_pct,
    })

    # Check take profit
    if pnl_pct >= TAKE_PROFIT_PERCENT:
        state.log("SELL", f"{symbol} hit TP! +{pnl_pct:.1f}% — selling")
        await sell_position(position, reason="TP")
        return

    # Check stop loss
    if pnl_pct <= -STOP_LOSS_PERCENT:
        state.log("SELL", f"{symbol} hit SL. {pnl_pct:.1f}% — selling")
        await sell_position(position, reason="SL")
        return

    # Just log the current status
    arrow = "📈" if pnl_pct >= 0 else "📉"
    print(f"[TRADER] {arrow} {symbol} | {pnl_pct:+.1f}% | price: {current_price:.8f}")


async def get_token_price(token_address: str) -> float | None:
    """
    Get current token price in SOL using Jupiter's quote API.
    We ask: "how much SOL would I get for 1 million tokens?"
    Then divide by 1 million to get price per token.
    """
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            # Quote 1,000,000 tokens → SOL
            resp = await client.get(JUPITER_QUOTE_URL, params={
                "inputMint":   token_address,
                "outputMint":  SOL_MINT,
                "amount":      1_000_000,
                "slippageBps": 500,
            })
            resp.raise_for_status()
            data = resp.json()

            if "outAmount" in data:
                # outAmount is in lamports — convert to SOL, divide by 1M tokens
                sol_out = int(data["outAmount"]) / 1e9
                return sol_out / 1_000_000
            return None

    except Exception:
        return None


async def sell_position(position: dict, reason: str = "MANUAL", pct: float = 100):
    """
    Sell a position. pct=100 sells everything, pct=50 sells half.

    In production this calls Jupiter swap (token → SOL).
    For now it logs the sell and removes the position.
    """
    symbol  = position.get("symbol", "???")
    address = position["address"]
    pnl     = position.get("pnl_pct", 0)
    won     = pnl > 0
    pnl_sol = position["amount_sol"] * (pnl / 100)

    try:
        import httpx, base64
        from solders.keypair import Keypair
        from solders.transaction import VersionedTransaction
        from solana.rpc.async_api import AsyncClient
        from solana.rpc.types import TxOpts
        from bot.sniper import _load_keypair
        from bot.config import JUPITER_QUOTE_URL, JUPITER_SWAP_URL, SOL_MINT, SLIPPAGE_PERCENT

        keypair = _load_keypair()
        wallet_address = str(keypair.pubkey())

        # How many tokens do we have? Use pct to calculate partial sells
        tokens_to_sell = int(position.get("tokens_out", 0) * (pct / 100))
        if tokens_to_sell <= 0:
            state.log("WARN", f"{symbol} — no tokens to sell")
            return

        slippage_bps = int(SLIPPAGE_PERCENT * 100)

        async with httpx.AsyncClient(timeout=10) as client:
            # Get quote: token → SOL (reversed from sniper)
            quote_resp = await client.get(JUPITER_QUOTE_URL, params={
                "inputMint":   address,       # token we're selling
                "outputMint":  SOL_MINT,      # we want SOL back
                "amount":      tokens_to_sell,
                "slippageBps": slippage_bps,
            })
            quote_resp.raise_for_status()
            quote = quote_resp.json()

            if "error" in quote:
                state.log("WARN", f"{symbol} — sell quote failed: {quote['error']}")
                return

            # Build swap transaction
            swap_resp = await client.post(JUPITER_SWAP_URL, json={
                "quoteResponse":             quote,
                "userPublicKey":             wallet_address,
                "wrapAndUnwrapSol":          True,
                "prioritizationFeeLamports": 50000,
            })
            swap_resp.raise_for_status()
            swap_data = swap_resp.json()

            if "swapTransaction" not in swap_data:
                state.log("WARN", f"{symbol} — could not build sell transaction")
                return

            # Sign and send
            tx_bytes = base64.b64decode(swap_data["swapTransaction"])
            tx = VersionedTransaction.from_bytes(tx_bytes)
            tx.sign([keypair])

            async with AsyncClient(RPC_URL) as rpc:
                result = await rpc.send_raw_transaction(
                    bytes(tx),
                    opts=TxOpts(skip_preflight=True, max_retries=3)
                )
                tx_sig = str(result.value)

        state.log("SELL", f"{symbol} {reason} — {pnl:+.1f}% | {pnl_sol:+.3f} SOL | tx: {tx_sig[:16]}...")

    except Exception as e:
        state.log("WARN", f"{symbol} — sell execution error: {e}")

    finally:
        # Always remove position and record trade regardless of tx success
        # Save sell trade to history database
        save_trade(
            token_address=address,
            symbol=symbol,
            name=position.get("name", ""),
            side="SELL",
            amount_sol=position.get("amount_sol", 0),
            tokens_amount=position.get("tokens_out", 0),
            price=position.get("current_price", 0),
            tx_sig="",
            score=position.get("score", 0),
            reason=reason,
            pnl_sol=pnl_sol,
            pnl_pct=pnl,
        )
        state.remove_position(address)
        state.record_trade(won=won, pnl_sol=pnl_sol)
        await notify_sell(position, reason)  # Send Telegram alert
