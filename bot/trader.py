"""
trader.py — Take Profit / Stop Loss Watcher

Runs in the background, checking every OPEN position every 10 seconds.
When a position hits your TP or SL target, it sells.

Paper mode routes sells through PaperBroker (no signing).
Live sells: claim the position (mark_closing), quote, sign, persist
`closing_sent`, broadcast, wait (bounded) for confirmation, read the actual
SOL received from the transaction, then record and remove. A sell that fails
or times out leaves the position, and the reconciler resolves it.

Test seams: HTTP_TRANSPORT, check_position(price_fn=...), and bot.settlement.
"""

import asyncio
import httpx
import base64
from datetime import datetime, timezone

from bot.config import (
    TAKE_PROFIT_PERCENT, STOP_LOSS_PERCENT, SOL_MINT,
    JUPITER_QUOTE_URL, JUPITER_SWAP_URL, SLIPPAGE_PERCENT,
    NO_PRICE_STRANDED_MINUTES, jupiter_headers,
    is_paper_mode, is_live_trading,
)
from bot import state
from bot import settlement
from bot.notifications import notify_sell
from bot.database import save_trade
from bot import journal
from bot import health

CHECK_INTERVAL = 10
# Entry vs first-observed-price ratio beyond which the trader refuses to act
FIRST_TICK_MAX_RATIO = 1000.0

# Test seam: httpx.MockTransport serving recorded Jupiter JSON
HTTP_TRANSPORT: httpx.AsyncBaseTransport | None = None


def _sellable(pos: dict) -> bool:
    return pos.get("status", "open") == "open" and not pos.get("closing")


async def run_trader():
    """Main trader loop. Runs forever, checking positions every CHECK_INTERVAL seconds."""
    state.log("INFO", f"Trader started. Checking positions every {CHECK_INTERVAL}s")

    while True:
        try:
            health.beat("trader")
            # Finish anything left mid-flight (live buys/sells awaiting confirmation)
            try:
                rs = await settlement.reconcile_inflight()
                if rs.get("checked"):
                    state.log("INFO", f"Reconciled in-flight positions: {rs}")
            except Exception as e:
                state.log("WARN", f"Reconcile error: {e}")

            positions = [p for p in state.get_positions() if _sellable(p)]
            if not positions:
                await asyncio.sleep(CHECK_INTERVAL)
                continue

            results = await asyncio.gather(*(check_position(pos) for pos in positions), return_exceptions=True)
            for pos, res in zip(positions, results):
                if isinstance(res, Exception):
                    state.log("ERROR", f"{pos.get('symbol')} ({pos['address'][:8]}) check_position raised: {res!r}")

        except Exception as e:
            state.log("WARN", f"Trader loop error: {e}")

        await asyncio.sleep(CHECK_INTERVAL)


async def check_position(position: dict, price_fn=None):
    """Check a single position's current price and decide to hold or sell."""
    address = position["address"]
    symbol  = position.get("symbol", "???")
    entry   = position.get("entry_price", 0)

    if entry <= 0 or not _sellable(position):
        return

    if price_fn is not None:
        current_price = await price_fn(address)
    elif position.get("bonding_curve"):
        current_price = await get_token_price(address, bonding_curve=position["bonding_curve"])
    else:
        current_price = await get_token_price(address)
    if current_price is None:
        _note_no_price(position)
        return
    if position.get("no_price_since"):
        position.pop("no_price_since", None)
        position["no_price_ticks"] = 0

    # First-tick sanity guard. A position that has never been priced and
    # whose first observed price differs from entry by >1000x is not a real
    # 10-second market move; it is a units mismatch or a fabricated fill.
    # Refuse to act rather than sell into slippage and record a fictional
    # PnL. Once a sane price has been seen, normal TP/SL applies, including
    # genuine -90% rugs.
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
        state.log("CRITICAL", f"{symbol} — no price for {NO_PRICE_STRANDED_MINUTES}+ min "
                              f"({position['no_price_ticks']} ticks); marking STRANDED, position kept")
        journal.emit("stranded", decision_id=position.get("decision_id"), mint=position["address"],
                     symbol=symbol, amount_sol=position.get("amount_sol"), no_price_ticks=position["no_price_ticks"],
                     no_price_since=since_iso)
        try:
            from bot.notifications import send_telegram
            asyncio.get_event_loop().create_task(send_telegram(
                f"⚠️ <b>STRANDED: {symbol}</b>\nNo price for {NO_PRICE_STRANDED_MINUTES}+ minutes. "
                f"Position kept ({position.get('amount_sol')} SOL). Check the mint on Solscan."))
        except Exception:
            pass


_last_429_log: float | None = None  # monotonic time of the last 429 warning (None = never)


async def get_token_price(token_address: str, bonding_curve: str | None = None) -> float | None:
    """
    Current price in SOL per raw token unit.

    Tokens still on their pump.fun bonding curve are priced straight from the
    curve account (one RPC read, no Jupiter, no rate limit, and a rug shows as
    a real price instead of "no route"). Graduated tokens (curve complete) and
    tokens without a known curve fall back to a Jupiter dust quote.
    """
    if bonding_curve:
        try:
            p = await _curve_price(bonding_curve)
            if p is not None:
                return p
        except Exception:
            pass
    return await _jupiter_price(token_address)


async def _curve_price(bonding_curve: str) -> float | None:
    """SOL per raw unit from the bonding-curve reserves; None if complete or unreadable."""
    from bot import journal
    accounts = await journal.fetch_accounts([bonding_curve])
    acct = accounts[0] if accounts else None
    if not acct or not acct.get("data"):
        return None
    dec = journal.decode_bonding_curve(acct["data"][0])
    # A curve quoted in another asset (PUMP, USDC, ...) holds no SOL price in its
    # reserves; None sends the caller on to Jupiter, which quotes in SOL.
    if dec["complete"] or not dec["v_tokens_raw"] or dec["quote_mint"] not in (None, journal.QUOTE_SOL):
        return None
    return (dec["v_sol_lamports"] / 1e9) / dec["v_tokens_raw"]


async def _jupiter_price(token_address: str) -> float | None:
    """Jupiter quote for 1,000,000 raw units → SOL per raw unit. None on any failure."""
    global _last_429_log
    try:
        async with httpx.AsyncClient(timeout=5, transport=HTTP_TRANSPORT, headers=jupiter_headers()) as client:
            resp = await client.get(JUPITER_QUOTE_URL, params={
                "inputMint":   token_address,
                "outputMint":  SOL_MINT,
                "amount":      1_000_000,
                "slippageBps": 500,
            })
            if resp.status_code == 429:
                import time
                now = time.monotonic()
                # None sentinel: a fresh machine's monotonic clock can read under 60s,
                # so "0.0 = never" would suppress the first warning (seen in CI).
                if _last_429_log is None or now - _last_429_log > 60:
                    _last_429_log = now
                    state.log("WARN", "Jupiter rate limit (429) on price polls. Keyless tier is 0.5 req/s; "
                                      "set JUPITER_API_KEY. Treating as no price this tick.")
                return None
            resp.raise_for_status()
            data = resp.json()
            if "outAmount" in data:
                sol_out = int(data["outAmount"]) / 1e9
                return sol_out / 1_000_000
            return None
    except Exception:
        return None


def _record_sell(position: dict, *, reason: str, pct: float, tx_sig: str, pnl_pct: float, pnl_sol: float,
                 tokens_amount, price, is_paper: bool, **journal_fields) -> None:
    """Common tail: trade row, remove position, session stats, journal, Telegram."""
    address = position["address"]
    symbol = position.get("symbol", "???")
    won = pnl_sol > 0
    save_trade(
        token_address=address,
        symbol=symbol,
        name=position.get("name", ""),
        side="SELL",
        amount_sol=position.get("amount_sol", 0),
        tokens_amount=tokens_amount,
        price=price,
        tx_sig=tx_sig,
        score=position.get("score", 0),
        reason=reason,
        pnl_sol=pnl_sol,
        pnl_pct=pnl_pct,
        is_paper=is_paper,
    )
    state.remove_position(address)
    state.record_trade(won=won, pnl_sol=pnl_sol)
    journal.emit("sell", decision_id=position.get("decision_id"), mint=address, symbol=symbol,
                 mode="paper" if is_paper else "live", reason=reason, pct=pct, pnl_pct=pnl_pct,
                 pnl_sol=pnl_sol, tx_sig=tx_sig, **journal_fields)
    state.log("SELL", f"[{'PAPER' if is_paper else 'LIVE'}] {symbol} {reason} — {pnl_pct:+.1f}% | {pnl_sol:+.3f} SOL"
                      + ("" if is_paper else f" | tx: {tx_sig[:16]}..."))
    position["pnl_pct"] = pnl_pct


async def sell_position(position: dict, reason: str = "MANUAL", pct: float = 100):
    """
    Sell a position. pct=100 sells everything, pct=50 sells half.

    Exactly one seller wins the claim (state.mark_closing); the trader loop
    and POST /positions/{addr}/close can no longer both sell the same position.
    A position is sold only in the mode it was opened in.
    """
    symbol  = position.get("symbol", "???")
    address = position["address"]

    paper_now = is_paper_mode()
    if bool(position.get("paper", paper_now)) != paper_now:
        state.log("WARN", f"{symbol} — opened in {'PAPER' if position.get('paper') else 'LIVE'} mode but bot is in "
                          f"{'PAPER' if paper_now else 'LIVE'} mode; refusing to sell (keeping position)")
        return

    claimed = state.mark_closing(address)
    if claimed is None:
        state.log("INFO", f"{symbol} — sell already in progress or position not open; skipping duplicate sell")
        return
    position = claimed

    # ── Paper path ─────────────────────────────────────────
    if paper_now:
        from bot.paper_broker import get_broker
        try:
            result = await get_broker().sell(position, pct=pct)
            if not result:
                state.log("WARN", f"[PAPER] {symbol} — sell failed, keeping position")
                return
            _record_sell(position, reason=reason, pct=pct, tx_sig=result.get("tx_sig", "paper_simulated"),
                         pnl_pct=result["pnl_pct"], pnl_sol=result["pnl_sol"],
                         tokens_amount=result.get("tokens_sold", position.get("tokens_out", 0)),
                         price=result.get("exit_price", position.get("current_price", 0)), is_paper=True,
                         sol_out=result.get("sol_out"), exit_price=result.get("exit_price"))
            await notify_sell(position, reason)
        except Exception as e:
            state.log("ERROR", f"[PAPER] {symbol} — sell error: {e} (keeping position)")
            journal.emit("sell_failed", decision_id=position.get("decision_id"), mint=address, symbol=symbol,
                         reason=reason, err=str(e))
        finally:
            state.clear_closing(address)
        return

    # ── Live path ──────────────────────────────────────────
    if not is_live_trading():
        state.clear_closing(address)
        state.log("WARN", "Live sell blocked — dual confirmation not set; keeping position")
        return

    try:
        from solders.transaction import VersionedTransaction
        from bot.sniper import _load_keypair

        keypair = _load_keypair()
        wallet_address = str(keypair.pubkey())

        tokens_to_sell = int(position.get("tokens_out", 0) * (pct / 100))
        if tokens_to_sell <= 0:
            state.log("WARN", f"{symbol} — no tokens to sell")
            state.clear_closing(address)
            return

        slippage_bps = int(SLIPPAGE_PERCENT * 100)

        async with httpx.AsyncClient(timeout=10, transport=HTTP_TRANSPORT, headers=jupiter_headers()) as client:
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
                state.clear_closing(address)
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
                state.clear_closing(address)
                return

        tx = VersionedTransaction.from_bytes(base64.b64decode(swap_data["swapTransaction"]))
        tx.sign([keypair])
        signed = bytes(tx)

        now = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
        try:
            tx_sig = await settlement.send_signed_tx(signed)
        except Exception as e:
            state.log("WARN", f"{symbol} — sell send failed: {e} (keeping position)")
            journal.emit("sell_failed", decision_id=position.get("decision_id"), mint=address, symbol=symbol,
                         reason=reason, err=f"send:{e}")
            state.clear_closing(address)
            return
        state.update_position(address, {"status": "closing_sent", "sell_tx_sig": tx_sig, "sell_reason": reason,
                                        "sell_pct": pct, "closing_sent_at": now, "wallet_pubkey": wallet_address,
                                        "sell_quote_out": quote.get("outAmount"),
                                        "sell_price_impact_pct": quote.get("priceImpactPct")})
        journal.emit("sell_sent", decision_id=position.get("decision_id"), mint=address, tx_sig=tx_sig,
                     reason=reason, tokens_to_sell=tokens_to_sell, quote_out=quote.get("outAmount"))

        outcome = await settlement.confirm_signature(tx_sig)
        if outcome == "failed":
            state.update_position(address, {"status": "open", "sell_tx_sig": ""})
            state.clear_closing(address)
            state.log("WARN", f"{symbol} — sell tx failed on-chain ({tx_sig[:16]}...); position kept")
            journal.emit("sell_failed", decision_id=position.get("decision_id"), mint=address, symbol=symbol,
                         reason=reason, err="onchain", tx_sig=tx_sig)
            return
        if outcome == "timeout":
            state.log("WARN", f"{symbol} — sell not confirmed within timeout; left as CLOSING_SENT for reconciliation")
            return  # closing flag stays set; reconciler resolves

        fill = await settlement.get_transaction_fill(tx_sig, wallet_address, address)
        await finalize_live_sell(position, reason=reason, pct=pct, tx_sig=tx_sig, fill=fill)

    except Exception as e:
        # Never drop a live position on an execution error
        if state._positions.get(address, {}).get("status") != "closing_sent":
            state.clear_closing(address)
        state.log("WARN", f"{symbol} — sell execution error: {e} (keeping position)")
        journal.emit("sell_failed", decision_id=position.get("decision_id"), mint=address, symbol=symbol,
                     reason=reason, err=str(e))


async def finalize_live_sell(position: dict, *, reason: str, pct: float, tx_sig: str, fill: dict | None) -> None:
    """A live sell confirmed: realized PnL from the chain when available, else from the quote."""
    amount_sol = float(position.get("amount_sol") or 0) * (pct / 100.0)
    if fill and not fill.get("err") and fill.get("sol_delta_lamports") is not None:
        sol_received = fill["sol_delta_lamports"] / 1e9  # positive: wallet gained SOL (net of fee)
        pnl_sol = sol_received - amount_sol
        pnl_pct = (pnl_sol / amount_sol * 100.0) if amount_sol > 0 else 0.0
        fill_source = "chain"
        exit_price = (sol_received / abs(fill["token_delta_raw"])) if fill.get("token_delta_raw") else position.get("current_price", 0)
    else:
        sol_out = None
        try:
            sol_out = int(position.get("sell_quote_out") or 0) / 1e9
        except (TypeError, ValueError):
            pass
        if sol_out:
            pnl_sol = sol_out - amount_sol
            pnl_pct = (pnl_sol / amount_sol * 100.0) if amount_sol > 0 else 0.0
        else:
            pnl_pct = float(position.get("pnl_pct") or 0)
            pnl_sol = amount_sol * (pnl_pct / 100.0)
        fill_source = "quote"
        exit_price = position.get("current_price", 0)
    try:
        _record_sell(position, reason=reason, pct=pct, tx_sig=tx_sig, pnl_pct=pnl_pct, pnl_sol=pnl_sol,
                     tokens_amount=int(position.get("tokens_out", 0) * (pct / 100)), price=exit_price,
                     is_paper=False, fill_source=fill_source,
                     sol_received=(fill or {}).get("sol_delta_lamports"), fee_lamports=(fill or {}).get("fee_lamports"))
        await notify_sell(position, reason)
    finally:
        state.clear_closing(position["address"])
