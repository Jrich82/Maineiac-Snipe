"""
copier.py — Copy Trading Engine

Watches wallets you specify and copies their buy transactions.
When a watched wallet buys a token, we buy too (with a small delay).

How it works:
  1. Subscribe to Solana transaction logs for each watched wallet
  2. When we see a swap transaction (buy), parse what they bought
  3. Run it through filters — if it passes, we buy too
  4. Apply our own TP/SL via trader.py
"""

import asyncio
import json
import websockets

from bot.config import RPC_URL, TAKE_PROFIT_PERCENT, STOP_LOSS_PERCENT
from bot import state
from bot.filters import score_token, is_honeypot

# Delay before copying a trade (ms → seconds)
# Small delay lets you verify the tx is real before jumping in
COPY_DELAY_SECONDS = 0.5

# Copy buy amount (can be different from snipe amount)
COPY_BUY_SOL = 0.5


async def run_copier(snipe_callback=None):
    """
    Main copy trading loop. Monitors watched wallets via Solana WebSocket.
    Calls snipe_callback when a copy trade should execute.
    """
    state.log("INFO", "Copy trader started. Watching for wallet activity...")

    while True:
        wallets = state.get_watched_wallets()

        if not wallets:
            await asyncio.sleep(5)
            continue

        try:
            # Use Solana's WebSocket RPC to watch transactions
            ws_url = RPC_URL.replace("https://", "wss://").replace("http://", "ws://")

            async with websockets.connect(ws_url) as ws:
                # Subscribe to logs for each watched wallet
                for i, wallet in enumerate(wallets):
                    subscribe_msg = {
                        "jsonrpc": "2.0",
                        "id": i + 1,
                        "method": "logsSubscribe",
                        "params": [
                            {"mentions": [wallet]},
                            {"commitment": "confirmed"}
                        ]
                    }
                    await ws.send(json.dumps(subscribe_msg))
                    state.log("INFO", f"Watching wallet: {wallet[:8]}...{wallet[-4:]}")

                async for raw_msg in ws:
                    try:
                        msg = json.loads(raw_msg)
                        await handle_wallet_tx(msg, snipe_callback)
                    except Exception as e:
                        print(f"[COPIER] Error handling tx: {e}")

        except Exception as e:
            state.log("WARN", f"Copier connection error: {e}. Retrying in 5s...")
            await asyncio.sleep(5)


async def handle_wallet_tx(msg: dict, snipe_callback):
    """
    Parse a transaction log event. If it looks like a token buy, copy it.
    """
    # Solana WebSocket sends nested result structure
    result = msg.get("params", {}).get("result", {})
    value  = result.get("value", {})
    logs   = value.get("logs", [])

    if not logs:
        return

    # Look for swap-related log entries (Jupiter, Raydium, Orca all leave these)
    is_swap = any(
        any(kw in log for kw in ["Instruction: Swap", "Program: Jupiter", "ray_log"])
        for log in logs
    )

    if not is_swap:
        return

    # Extract the wallet address that made the trade
    wallet = value.get("accountKeys", [None])[0]
    if not wallet or wallet not in state.get_watched_wallets():
        return

    # Parse what token they bought from the logs
    token_address = extract_token_from_logs(logs)
    if not token_address:
        return

    state.log("INFO", f"Wallet {wallet[:8]}... bought token {token_address[:8]}... — copying in {COPY_DELAY_SECONDS}s")

    # Wait before copying (let the tx confirm)
    await asyncio.sleep(COPY_DELAY_SECONDS)

    # Build a minimal token dict for the filters
    token = {"address": token_address, "symbol": "COPY", "name": "Copy Trade"}

    # Still run honeypot check before copying
    if is_honeypot(token):
        state.log("WARN", f"Copy trade target failed honeypot check — skipping")
        return

    if snipe_callback:
        await snipe_callback(token, amount_sol=COPY_BUY_SOL)


def extract_token_from_logs(logs: list[str]) -> str | None:
    """
    Try to find a token mint address from transaction logs.
    This is heuristic — looks for base58 strings in swap-related logs.
    A more robust approach would parse the full transaction accounts.
    """
    for log in logs:
        # Jupiter logs often contain "outputMint: <address>"
        if "outputMint" in log:
            parts = log.split("outputMint")
            if len(parts) > 1:
                addr = parts[1].strip().strip(":").strip().split()[0]
                if len(addr) >= 32:
                    return addr
    return None
