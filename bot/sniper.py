"""
sniper.py — Buy Execution Engine

When the scanner finds a good token, this module:
  1. (Paper) Simulates the buy via PaperBroker — no signing
  2. (Live) Gets a Jupiter quote, builds and signs the swap, persists a
     `pending` position, broadcasts, waits (bounded) for confirmation, reads
     the real fill from the transaction, then opens the position.

Live trading requires PAPER_MODE=false AND CONFIRM_LIVE=YES.
PRIVATE_KEY is only required for live trading.

Test seams: HTTP_TRANSPORT (httpx.MockTransport for Jupiter), and
bot.settlement.send_signed_tx / confirm_signature / get_transaction_fill.
"""

import httpx
import base64
import base58 as b58

from bot.config import (
    PRIVATE_KEY, BUY_AMOUNT_SOL,
    SLIPPAGE_PERCENT, SOL_MINT,
    JUPITER_QUOTE_URL, JUPITER_SWAP_URL, jupiter_headers,
    is_paper_mode, is_live_trading,
)
from bot.filters import is_honeypot
from bot.paper_broker import compute_entry_price
from bot import state
from bot import settlement
from bot.notifications import notify_snipe
from bot import journal

# Test seam: httpx.MockTransport serving recorded Jupiter JSON
HTTP_TRANSPORT: httpx.AsyncBaseTransport | None = None

# Tokens claimed for buying this session. Seeded from open positions at
# startup (state.load) and claimed BEFORE the first await in execute_snipe,
# so concurrent callers for the same mint cannot both buy.
_sniped: set = set()


def seed_sniped(addresses) -> None:
    _sniped.update(a for a in addresses if a)


def reset_for_tests() -> None:
    _sniped.clear()


def _load_keypair():
    """Load wallet from private key in .env (live mode only)."""
    from solders.keypair import Keypair
    if not PRIVATE_KEY:
        raise ValueError(
            "PRIVATE_KEY is required for live trading. "
            "Set PAPER_MODE=true for paper trading without a key."
        )
    try:
        key_bytes = b58.b58decode(PRIVATE_KEY)
        return Keypair.from_bytes(key_bytes)
    except Exception as e:
        raise ValueError(f"Could not load wallet keypair: {e}\nCheck PRIVATE_KEY in your .env file.")


def _position_from_token(token: dict, *, amount_sol: float, tokens_out, entry_price: float,
                         tx_sig: str, paper: bool, decision_id: str | None) -> dict:
    return {
        "address":     token["address"],
        "symbol":      token.get("symbol", "???"),
        "name":        token.get("name", token.get("symbol", "???")),
        "amount_sol":  amount_sol,
        "tokens_out":  tokens_out,
        "entry_price": entry_price,
        "tx_sig":      tx_sig,
        "score":       token.get("score", 0),
        "paper":       paper,
        "source":      token.get("source", "pump.fun"),
        "alpha_score": token.get("alpha_score"),
        "market_cap":  token.get("market_cap", 0),
        "holders":     token.get("holders", 0),
        "buy_tax":     token.get("buy_tax", 0),
        "sell_tax":    token.get("sell_tax", 0),
        "lp_locked":   bool(token.get("lp_locked")),
        "filter_score": token.get("filter_score", token.get("score", 0)),
        "liquidity": float(token.get("liquidity") or 0),
        "curve_pct": float(token.get("curve_pct") or 0),
        "wallet": token.get("wallet") or token.get("copy_wallet") or "",
        "copy_wallet": token.get("copy_wallet") or token.get("wallet") or "",
        "bonding_curve": token.get("bonding_curve") or "",
        "market_cap_sol": token.get("market_cap_sol"),
        "decision_id": decision_id,
    }


async def execute_snipe(token: dict, amount_sol: float = None) -> dict | None:
    """
    Main snipe function. Call this with a token dict from the scanner.
    Returns the position dict if a position was opened, None otherwise.
    """
    address = token["address"]
    symbol  = token.get("symbol", "???")
    # Manual / copy callers have no decision row yet; mint one so the whole
    # life of this attempt shares a decision_id in the journal.
    if not token.get("decision_id"):
        journal.record_candidate(token, decision="SNIPE", gate=0)
    decision_id = token.get("decision_id")

    def _blocked(result: str) -> None:
        journal.record_result(decision_id, result, False, mint=address)
        return None

    # ── Synchronous claims and checks (no await above this line) ──
    if address in _sniped or address in state._positions:
        print(f"[SNIPER] Already sniped/holding {symbol}, skipping.")
        return _blocked("blocked:already_sniped")
    _sniped.add(address)  # claim now; released on any failure below

    def _fail(result: str) -> None:
        _sniped.discard(address)
        journal.record_result(decision_id, result, False, mint=address)
        return None

    if is_honeypot(token):
        state.log("WARN", f"{symbol} failed honeypot check — skipping")
        return _fail("blocked:honeypot")

    buy_sol = amount_sol or BUY_AMOUNT_SOL

    # Risk governor: size cut + max-open (auto pause is enforced by callers;
    # execute_snipe still respects max open and size multiplier for all paths).
    try:
        from bot.risk_governor import check_before_buy, apply_size_multiplier
        _gov_allow, _gov_reason, _ = check_before_buy(auto=False)
        if not _gov_allow:
            state.log("WARN", f"Risk governor blocked snipe — {_gov_reason}")
            return _fail(f"blocked:governor:{_gov_reason}")
        buy_sol = apply_size_multiplier(buy_sol)
    except Exception:
        pass

    # Hard limits: per-buy size, total open exposure, daily realized loss.
    # Applies to every entry path in every mode and fails closed on error.
    try:
        from bot.limits import check_buy
        _lim_ok, _lim_reason = check_buy(buy_sol)
    except Exception as e:
        _lim_ok, _lim_reason = False, f"limits check error: {e}"
    if not _lim_ok:
        state.log("WARN", f"{symbol} — blocked by hard limits: {_lim_reason}")
        return _fail(f"blocked:limits:{_lim_reason}")

    # ── Paper path (default) ───────────────────────────────
    if is_paper_mode():
        from bot.paper_broker import get_broker
        broker = get_broker()
        state.log("SNIPE", f"[PAPER] Attempting to snipe {symbol} — {buy_sol} SOL")
        try:
            position = await broker.buy(token, amount_sol=buy_sol)
        except Exception as e:
            state.log("WARN", f"[PAPER] {symbol} — buy error: {e}")
            return _fail(f"failed:paper_buy:{e}")
        if not position:
            return _fail("failed:paper_buy")
        position["decision_id"] = decision_id
        state.add_position(position)
        journal.record_result(decision_id, "opened:paper", True, mint=address, amount_sol=buy_sol,
                              tokens_out=position.get("tokens_out"), entry_price=position.get("entry_price"))
        await notify_snipe(position)
        return position

    # ── Live path — dual confirmation already enforced by is_paper_mode() ──
    if not is_live_trading():
        state.log("WARN", "Live trading blocked — set PAPER_MODE=false and CONFIRM_LIVE=YES")
        return _fail("blocked:live_gate")

    lamports = int(buy_sol * 1_000_000_000)
    slippage_bps = int(SLIPPAGE_PERCENT * 100)
    state.log("SNIPE", f"[LIVE] Attempting to snipe {symbol} — {buy_sol} SOL")

    pending_written = False
    try:
        from solders.transaction import VersionedTransaction

        keypair = _load_keypair()
        wallet_address = str(keypair.pubkey())

        async with httpx.AsyncClient(timeout=10, transport=HTTP_TRANSPORT, headers=jupiter_headers()) as client:
            quote_resp = await client.get(JUPITER_QUOTE_URL, params={
                "inputMint":   SOL_MINT,
                "outputMint":  address,
                "amount":      lamports,
                "slippageBps": slippage_bps,
            })
            quote_resp.raise_for_status()
            quote = quote_resp.json()
            if "error" in quote:
                state.log("WARN", f"{symbol} — Jupiter quote failed: {quote['error']}")
                return _fail(f"failed:quote:{quote['error']}")

            out_amount = int(quote.get("outAmount", 0))
            if out_amount <= 0:
                return _fail("failed:quote:zero_out")
            print(f"[SNIPER] Quote: {buy_sol} SOL → {out_amount} {symbol} tokens")

            swap_resp = await client.post(JUPITER_SWAP_URL, json={
                "quoteResponse":         quote,
                "userPublicKey":         wallet_address,
                "wrapAndUnwrapSol":      True,
                "prioritizationFeeLamports": 50000,
            })
            swap_resp.raise_for_status()
            swap_data = swap_resp.json()
            if "swapTransaction" not in swap_data:
                state.log("WARN", f"{symbol} — Could not build swap transaction")
                return _fail("failed:swap_build")

        tx_bytes = base64.b64decode(swap_data["swapTransaction"])
        tx = VersionedTransaction.from_bytes(tx_bytes)
        tx.sign([keypair])
        signed = bytes(tx)

        # Persist intent BEFORE broadcasting, so a crash between send and
        # record leaves a row the reconciler can resolve instead of tokens
        # nobody is watching.
        position = _position_from_token(token, amount_sol=buy_sol, tokens_out=out_amount,
                                        entry_price=compute_entry_price(buy_sol, out_amount),
                                        tx_sig="", paper=False, decision_id=decision_id)
        position.update({"wallet_pubkey": wallet_address, "slippage_bps": slippage_bps,
                         "quote_out": quote.get("outAmount"), "quote_in": quote.get("inAmount"),
                         "price_impact_pct": quote.get("priceImpactPct"), "fill_source": "quote"})
        state.add_pending(position)
        pending_written = True

        try:
            tx_sig = await settlement.send_signed_tx(signed)
        except Exception as e:
            state.remove_position(address)
            state.log("WARN", f"{symbol} — send failed: {e}")
            return _fail(f"failed:send:{e}")
        state.update_position(address, {"tx_sig": tx_sig, "status": "sent"})
        journal.emit("buy_sent", decision_id=decision_id, mint=address, tx_sig=tx_sig, amount_sol=buy_sol,
                     quote_out=out_amount, slippage_bps=slippage_bps)

        outcome = await settlement.confirm_signature(tx_sig)
        if outcome == "failed":
            state.remove_position(address)
            state.log("WARN", f"{symbol} — buy tx failed on-chain: {tx_sig[:16]}...")
            return _fail(f"failed:onchain:{tx_sig}")
        if outcome == "timeout":
            # Leave it as `sent`; the reconciler (trader tick / startup) finishes it.
            state.log("WARN", f"{symbol} — buy not confirmed within timeout; left as SENT for reconciliation "
                              f"({tx_sig[:16]}...)")
            journal.record_result(decision_id, "sent:unconfirmed", None, mint=address, tx_sig=tx_sig)
            return None

        fill = await settlement.get_transaction_fill(tx_sig, wallet_address, address)
        updates = settlement._fill_to_updates(fill, position)
        state.finalize_pending(address, updates)
        journal.record_result(decision_id, "opened:live_confirmed", True, mint=address, amount_sol=buy_sol,
                              tokens_out=position.get("tokens_out"), entry_price=position.get("entry_price"),
                              tx_sig=tx_sig, fill_source=position.get("fill_source"),
                              sol_spent_actual=position.get("sol_spent_actual"), quote_out=out_amount)
        state.log("BUY", f"[LIVE] {symbol} — {buy_sol} SOL | tx: {tx_sig[:16]}... | fill: {position.get('fill_source')}")
        await notify_snipe(position)
        return position

    except httpx.HTTPStatusError as e:
        if pending_written and address in state._positions and state._positions[address].get("status") == "pending":
            state.remove_position(address)
        if e.response is not None and e.response.status_code == 429:
            state.log("WARN", f"{symbol} — Jupiter rate limit (429). Keyless tier is 0.5 req/s; set JUPITER_API_KEY.")
            return _fail("failed:jupiter_429")
        state.log("WARN", f"{symbol} — Jupiter HTTP error during snipe: {e}")
        return _fail(f"failed:http:{e}")
    except httpx.HTTPError as e:
        if pending_written and address in state._positions and state._positions[address].get("status") == "pending":
            state.remove_position(address)
        state.log("WARN", f"{symbol} — Network error during snipe: {e}")
        return _fail(f"failed:network:{e}")
    except Exception as e:
        if pending_written and address in state._positions and state._positions[address].get("status") == "pending":
            state.remove_position(address)
        state.log("WARN", f"{symbol} — Snipe failed: {e}")
        return _fail(f"failed:{e}")
