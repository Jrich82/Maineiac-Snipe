"""
scanner.py — Pump.fun Real-Time Token Scanner

Connects to Pump.fun's WebSocket feed and listens for new token launches.
For each new token it:
  1. Receives the token data (name, address, market cap, etc.)
  2. Passes it through filters.py to score it
  3. If score is high enough and AUTO_SNIPE is on, triggers the sniper
  4. Broadcasts the token to the dashboard via the event queue

How to run standalone (for testing):
  python bot/scanner.py
"""

import asyncio
import json
import websockets
from datetime import datetime

from bot.config import PUMP_WS_URL, AUTO_SNIPE, MIN_SCORE
from bot.filters import score_token
from bot import state  # shared state so the API can read live data
from bot.notifications import notify_high_score_token

async def run_scanner(snipe_callback=None):
    """
    Main scanner loop. Connects to Pump.fun WebSocket and processes
    incoming token events.

    snipe_callback: async function to call when a snipe-worthy token is found.
                    Pass in sniper.execute_snipe
    """
    print(f"[SCANNER] Connecting to Pump.fun WebSocket...")

    while True:  # outer loop — reconnects if connection drops
        try:
            async with websockets.connect(PUMP_WS_URL) as ws:
                print("[SCANNER] ✅ Connected. Listening for new tokens...")

                # Tell pump.fun what events we want
                subscribe_msg = {
                    "method": "subscribeNewToken"
                }
                await ws.send(json.dumps(subscribe_msg))

                async for raw_msg in ws:
                    try:
                        msg = json.loads(raw_msg)
                        await handle_token(msg, ws, snipe_callback)
                    except json.JSONDecodeError:
                        pass  # ignore bad messages
                    except Exception as e:
                        print(f"[SCANNER] Error handling message: {e}")

        except websockets.exceptions.ConnectionClosed:
            print("[SCANNER] ⚠️  Connection dropped. Reconnecting in 3s...")
            await asyncio.sleep(3)
        except Exception as e:
            print(f"[SCANNER] ⚠️  Error: {e}. Reconnecting in 5s...")
            await asyncio.sleep(5)


async def handle_token(msg: dict, ws, snipe_callback):
    """
    Processes a single token event from the WebSocket.
    Scores it and decides whether to snipe.
    """
    # Pump.fun sends different message types — we only care about new tokens
    if "mint" not in msg:
        return

    token = {
        "address":  msg.get("mint", ""),
        "name":     msg.get("name", "UNKNOWN"),
        "symbol":   msg.get("symbol", "???"),
        "market_cap": msg.get("marketCapSol", 0) * 150,  # rough USD conversion
        "holders":  msg.get("holderCount", 0),
        "lp_locked": msg.get("lpLocked", False),
        "buy_tax":  msg.get("buyTax", 0),
        "sell_tax": msg.get("sellTax", 0),
        "curve_pct": msg.get("vTokensInBondingCurve", 0),
        "timestamp": datetime.utcnow().isoformat(),
        "source":   "pump.fun",
    }

    # Score the token (0-100)
    score, reasons = score_token(token)
    token["score"] = score
    token["score_reasons"] = reasons

    # Log it
    flag = "🔥" if score >= 80 else "✅" if score >= MIN_SCORE else "❌"
    print(f"[SCANNER] {flag} {token['symbol']} | Score: {score} | MC: ${token['market_cap']:.0f} | {', '.join(reasons)}")

    # Add to live feed for dashboard
    state.add_token(token)

    # Notify on high-score tokens (even if not auto-sniped)
    if score >= 85:
        await notify_high_score_token(token)

    # Auto-snipe if enabled and score is high enough
    if AUTO_SNIPE and score >= MIN_SCORE and snipe_callback:
        print(f"[SCANNER] ⚡ Auto-sniping {token['symbol']} (score {score})")
        await snipe_callback(token)


# ── Run standalone for testing ─────────────────────────────
if __name__ == "__main__":
    async def dummy_snipe(token):
        print(f"[TEST] Would snipe: {token['symbol']}")

    asyncio.run(run_scanner(snipe_callback=dummy_snipe))
