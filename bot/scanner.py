"""
scanner.py — Pump.fun Real-Time Token Scanner

Connects to Pump.fun's WebSocket feed and listens for new token launches.
For each new token it:
  1. Receives the token data (name, address, market cap, etc.)
  2. Passes it through filters.py to score it
  3. If score is high enough and AUTO_SNIPE is on, triggers the sniper
  4. Broadcasts the token to the dashboard via the event queue

Respects state.active — no auto buys while the bot is paused.
"""

import asyncio
import json
import websockets
from datetime import datetime

from bot.config import PUMP_WS_URL, AUTO_SNIPE, MIN_SCORE, LOG_EVERY_LAUNCH
from bot.filters import score_token
from bot import state
from bot.notifications import notify_high_score_token
from bot import journal
from bot import health
from bot import protocol_watch

async def run_scanner(snipe_callback=None):
    """
    Main scanner loop. Connects to Pump.fun WebSocket and processes
    incoming token events.

    snipe_callback: async function to call when a snipe-worthy token is found.
                    Pass in sniper.execute_snipe
    """
    print(f"[SCANNER] Connecting to Pump.fun WebSocket...")

    while True:
        try:
            async with websockets.connect(PUMP_WS_URL) as ws:
                print("[SCANNER] ✅ Connected. Listening for new tokens...")
                # A connect proves the task is alive but not that the feed is
                # delivering; only a message may refresh the liveness clock, or
                # a socket that opens and then goes quiet would read as healthy.
                health.note("scanner", "connected, awaiting first message")

                subscribe_msg = {
                    "method": "subscribeNewToken"
                }
                await ws.send(json.dumps(subscribe_msg))

                async for raw_msg in ws:
                    health.beat("scanner", "receiving")
                    try:
                        msg = json.loads(raw_msg)
                        await handle_token(msg, ws, snipe_callback)
                    except json.JSONDecodeError:
                        pass
                    except Exception as e:
                        print(f"[SCANNER] Error handling message: {e}")

        except websockets.exceptions.ConnectionClosed:
            print("[SCANNER] ⚠️  Connection dropped. Reconnecting in 3s...")
            health.note("scanner", "connection dropped, reconnecting")
            await asyncio.sleep(3)
        except Exception as e:
            print(f"[SCANNER] ⚠️  Error: {e}. Reconnecting in 5s...")
            health.note("scanner", f"error, reconnecting: {str(e)[:120]}")
            await asyncio.sleep(5)


async def handle_token(msg: dict, ws, snipe_callback):
    """
    Processes a single token event from the WebSocket.
    Scores it and decides whether to snipe.
    """
    if "mint" not in msg:
        return
    protocol_watch.watch.observe_message(msg)

    v_tokens = float(msg.get("vTokensInBondingCurve") or 0)
    v_sol = float(msg.get("vSolInBondingCurve") or msg.get("liquidity") or 0)
    token = {
        "address":  msg.get("mint", ""),
        "name":     msg.get("name", "UNKNOWN"),
        "symbol":   msg.get("symbol", "???"),
        # PumpPortal reports market cap in SOL; scored against MAX_MARKET_CAP_SOL (no USD conversion)
        "market_cap_sol": float(msg.get("marketCapSol") or 0),
        # Fields below are only set when the feed actually provides them. PumpPortal's
        # newToken payload has none of them; a missing value is unknown, not zero.
        "holders":  msg.get("holderCount"),
        "lp_locked": msg.get("lpLocked"),
        "buy_tax":  msg.get("buyTax"),
        "sell_tax": msg.get("sellTax"),
        # Bonding-curve progress in percent (1.073e9 virtual tokens at launch)
        "curve_pct": max(0.0, min(100.0, (1.0 - v_tokens / 1_073_000_000.0) * 100.0)) if v_tokens else 0.0,
        "liquidity": v_sol,  # SOL in the bonding curve
        "bonding_curve": msg.get("bondingCurveKey") or "",
        "creator": msg.get("traderPublicKey") or "",
        "dev_buy_sol": float(msg.get("solAmount") or 0),
        "timestamp": datetime.utcnow().isoformat(),
        "source":   "pump.fun",
    }
    # Raw PumpPortal fields, kept verbatim for the journal (the scorer ignores them today)
    raw = {k: msg.get(k) for k in (
        "signature", "mint", "traderPublicKey", "txType", "initialBuy", "solAmount",
        "bondingCurveKey", "vTokensInBondingCurve", "vSolInBondingCurve", "marketCapSol",
        "uri", "pool", "is_mayhem_mode",
    )}

    score, reasons = score_token(token)
    token["filter_score"] = score
    # Soft learned boost/penalty by source (does not rewrite .env)
    try:
        from bot.learner import apply_source_adjustment, get_source_adjustment
        adj = get_source_adjustment(token.get("source"))
        score = apply_source_adjustment(score, token.get("source"))
        if adj:
            reasons = list(reasons) + [f"learn {adj:+.1f}"]
    except Exception:
        pass
    token["score"] = score
    token["score_reasons"] = reasons

    try:
        from bot.learner import get_effective_min_score
        gate = get_effective_min_score(MIN_SCORE)
    except Exception:
        gate = MIN_SCORE
    # One line per launch was three quarters of bot.log; off unless asked for.
    if LOG_EVERY_LAUNCH:
        flag = "🔥" if score >= 80 else "✅" if score >= gate else "❌"
        print(f"[SCANNER] {flag} {token['symbol']} | Score: {score} | MC: {token['market_cap_sol']:.1f} SOL | {', '.join(reasons)}")

    state.add_token(token)

    if score >= 85:
        await notify_high_score_token(token)

    # Auto-snipe only when enabled, score high enough, AND bot is active
    # gate uses optional capped learning auto-apply (never rewrites .env)
    # Toxic-source cooldown pauses auto-entries for this source
        # Toxic-source cooldown + risk governor (drawdown / streak)
    try:
        from bot.learner import should_allow_auto_entry
        _allow = should_allow_auto_entry(token.get("source"))
    except Exception:
        _allow = True
    _gov_allow, _gov_reason, _ = (True, "ok", 1.0)
    try:
        from bot.risk_governor import check_before_buy
        _gov_allow, _gov_reason, _ = check_before_buy(auto=True)
    except Exception:
        pass
    # Decide, then journal the decision with the raw message before acting.
    if not _allow:
        decision, why = "SKIP_COOLDOWN", f"source {token.get('source')} on learning cooldown"
    elif not _gov_allow:
        decision, why = "SKIP_GOVERNOR", _gov_reason
    elif not AUTO_SNIPE:
        decision, why = "SKIP_AUTO_OFF", "AUTO_SNIPE=false"
    elif score < gate:
        decision, why = "SKIP_BELOW_GATE", f"score {score} < gate {gate}"
    elif not snipe_callback:
        decision, why = "SKIP_NO_CALLBACK", "no snipe callback"
    elif not state.is_active():
        decision, why = "SKIP_PAUSED", "bot paused"
    else:
        decision, why = "SNIPE", ""
    # Off the event loop: the record is two SQLite writes, and at ~25 launches a
    # minute doing them on the loop is what stalled the feed.
    await asyncio.to_thread(journal.record_candidate, token, decision=decision, block_reason=why, gate=gate, raw=raw)

    if decision == "SNIPE":
        print(f"[SCANNER] Auto-sniping {token['symbol']} (score {score})")
        await snipe_callback(token)
    elif decision in ("SKIP_COOLDOWN", "SKIP_GOVERNOR", "SKIP_PAUSED"):
        print(f"[SCANNER] Auto-snipe skipped — {why}")


if __name__ == "__main__":
    async def dummy_snipe(token):
        print(f"[TEST] Would snipe: {token['symbol']}")

    asyncio.run(run_scanner(snipe_callback=dummy_snipe))
