"""
copier.py — Copy Trading Engine

Watches wallets you specify and copies their buy transactions.
When a watched wallet buys a token, we buy too (with a small delay).

Respects state.active — no copy buys while the bot is paused.
"""

import asyncio
import json
import websockets

from bot.config import RPC_URL
from bot import state
from bot.filters import is_honeypot

COPY_DELAY_SECONDS = 0.5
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
            ws_url = RPC_URL.replace("https://", "wss://").replace("http://", "ws://")

            async with websockets.connect(ws_url) as ws:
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
    result = msg.get("params", {}).get("result", {})
    value  = result.get("value", {})
    logs   = value.get("logs", [])

    if not logs:
        return

    is_swap = any(
        any(kw in log for kw in ["Instruction: Swap", "Program: Jupiter", "ray_log"])
        for log in logs
    )

    if not is_swap:
        return

    wallet = value.get("accountKeys", [None])[0]
    if not wallet or wallet not in state.get_watched_wallets():
        return

    token_address = extract_token_from_logs(logs)
    if not token_address:
        return

    if not state.is_active():
        state.log("INFO", f"Bot paused — skipping copy of {token_address[:8]}...")
        return

    state.log("INFO", f"Wallet {wallet[:8]}... bought token {token_address[:8]}... — copying in {COPY_DELAY_SECONDS}s")

    # Toxic-source cooldown: pause auto copy entries while source=copy is cooled
    try:
        from bot.learner import should_allow_auto_entry, apply_source_adjustment
        if not should_allow_auto_entry("copy"):
            state.log("WARN", "Copy source on learning cooldown — skipping auto copy entry")
            return
    except Exception:
        apply_source_adjustment = None  # type: ignore

    # Risk governor: drawdown / streak pause + max-open gate
    try:
        from bot.risk_governor import check_before_buy
        _gov_allow, _gov_reason, _ = check_before_buy(auto=True)
        if not _gov_allow:
            state.log("WARN", f"Risk governor blocked copy entry — {_gov_reason}")
            return
    except Exception:
        pass

    await asyncio.sleep(COPY_DELAY_SECONDS)

    base_score = 70
    try:
        from bot.learner import apply_source_adjustment as _asa
        score = _asa(base_score, "copy", wallet=wallet)
    except Exception:
        score = base_score

    token = {
        "address": token_address,
        "symbol": "COPY",
        "name": "Copy Trade",
        "source": "copy",
        "score": score,
        "filter_score": base_score,
        "wallet": wallet,
        "copy_wallet": wallet,
    }

    if is_honeypot(token):
        state.log("WARN", f"Copy trade target failed honeypot check — skipping")
        return

    if snipe_callback:
        await snipe_callback(token, amount_sol=COPY_BUY_SOL)


def extract_token_from_logs(logs: list[str]) -> str | None:
    """
    Try to find a token mint address from transaction logs.
    """
    for log in logs:
        if "outputMint" in log:
            parts = log.split("outputMint")
            if len(parts) > 1:
                addr = parts[1].strip().strip(":").strip().split()[0]
                if len(addr) >= 32:
                    return addr
    return None
