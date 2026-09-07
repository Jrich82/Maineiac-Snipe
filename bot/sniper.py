"""
sniper.py — Buy Execution Engine

When the scanner finds a good token, this module:
  1. (Paper) Simulates the buy via PaperBroker — no signing
  2. (Live) Gets a Jupiter quote, builds/signs/sends the swap

Live trading requires PAPER_MODE=false AND CONFIRM_LIVE=YES.
PRIVATE_KEY is only required for live trading.
"""

import httpx
import base64
import base58 as b58

from bot.config import (
    PRIVATE_KEY, RPC_URL, BUY_AMOUNT_SOL,
    SLIPPAGE_PERCENT, SOL_MINT,
    JUPITER_QUOTE_URL, JUPITER_SWAP_URL, DEVNET_MODE,
    is_paper_mode, is_live_trading,
)
from bot.filters import is_honeypot
from bot.paper_broker import compute_entry_price
from bot import state
from bot.notifications import notify_snipe
from bot import journal

# Tracks tokens we've already sniped this session (avoid double-buying)
_sniped = set()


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


async def execute_snipe(token: dict, amount_sol: float = None) -> dict | None:
    """
    Main snipe function. Call this with a token dict from the scanner.
    Returns the position dict if successful, None if failed.
    """
    address = token["address"]
    symbol  = token.get("symbol", "???")
    # Manual / copy callers have no decision row yet; mint one so the whole
    # life of this attempt shares a decision_id in the journal.
    if not token.get("decision_id"):
        journal.record_candidate(token, decision="SNIPE", gate=0)
    decision_id = token.get("decision_id")

    if address in _sniped:
        print(f"[SNIPER] Already sniped {symbol}, skipping.")
        journal.record_result(decision_id, "blocked:already_sniped", False, mint=address)
        return None

    if is_honeypot(token):
        state.log("WARN", f"{symbol} failed honeypot check — skipping")
        journal.record_result(decision_id, "blocked:honeypot", False, mint=address)
        return None

    buy_sol = amount_sol or BUY_AMOUNT_SOL

    # Risk governor: size cut + max-open (auto pause is enforced by callers;
    # execute_snipe still respects max open and size multiplier for all paths).
    # Never bypasses is_paper_mode / is_live_trading dual live gate below.
    try:
        from bot.risk_governor import check_before_buy, apply_size_multiplier
        _gov_allow, _gov_reason, _ = check_before_buy(auto=False)
        if not _gov_allow:
            state.log("WARN", f"Risk governor blocked snipe — {_gov_reason}")
            journal.record_result(decision_id, f"blocked:governor:{_gov_reason}", False, mint=address)
            return None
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
        journal.record_result(decision_id, f"blocked:limits:{_lim_reason}", False, mint=address)
        return None

    # ── Paper path (default) ───────────────────────────────
    if is_paper_mode():
        from bot.paper_broker import get_broker
        broker = get_broker()
        state.log("SNIPE", f"[PAPER] Attempting to snipe {symbol} — {buy_sol} SOL")
        position = await broker.buy(token, amount_sol=buy_sol)
        if not position:
            journal.record_result(decision_id, "failed:paper_buy", False, mint=address)
            return None
        position["decision_id"] = decision_id
        _sniped.add(address)
        state.add_position(position)
        journal.record_result(decision_id, "opened:paper", True, mint=address, amount_sol=buy_sol,
                              tokens_out=position.get("tokens_out"), entry_price=position.get("entry_price"),
                              quote_fallback=position.get("quote_fallback"))
        await notify_snipe(position)
        return position

    # ── Live path — dual confirmation already enforced by is_paper_mode() ──
    if not is_live_trading():
        state.log("WARN", "Live trading blocked — set PAPER_MODE=false and CONFIRM_LIVE=YES")
        return None

    if DEVNET_MODE:
        state.log("SNIPE", f"[DEVNET] Would snipe {symbol} — {buy_sol} SOL (dry run)")
        position = {
            "address": address, "symbol": symbol, "name": token.get("name", symbol),
            "amount_sol": buy_sol, "tokens_out": 1_000_000, "entry_price": buy_sol / 1_000_000,
            "tx_sig": "devnet_simulated", "score": token.get("score", 0), "paper": False,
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
            "decision_id": decision_id,
        }
        _sniped.add(address)
        state.add_position(position)
        journal.record_result(decision_id, "opened:devnet_dry_run", True, mint=address)
        await notify_snipe(position)
        return position

    lamports = int(buy_sol * 1_000_000_000)
    slippage_bps = int(SLIPPAGE_PERCENT * 100)

    state.log("SNIPE", f"[LIVE] Attempting to snipe {symbol} — {buy_sol} SOL")

    try:
        from solders.transaction import VersionedTransaction
        from solana.rpc.async_api import AsyncClient
        try:
            from solana.rpc.types import TxOpts  # solana-py < 0.40
        except ImportError:  # solana-py >= 0.40 moved it
            from solana.rpc.models import TxOpts

        keypair = _load_keypair()
        wallet_address = str(keypair.pubkey())

        async with httpx.AsyncClient(timeout=10) as client:
            quote_params = {
                "inputMint":   SOL_MINT,
                "outputMint":  address,
                "amount":      lamports,
                "slippageBps": slippage_bps,
            }
            quote_resp = await client.get(JUPITER_QUOTE_URL, params=quote_params)
            quote_resp.raise_for_status()
            quote = quote_resp.json()

            if "error" in quote:
                state.log("WARN", f"{symbol} — Jupiter quote failed: {quote['error']}")
                return None

            out_amount = int(quote.get("outAmount", 0))
            print(f"[SNIPER] Quote: {buy_sol} SOL → {out_amount} {symbol} tokens")

            swap_payload = {
                "quoteResponse":         quote,
                "userPublicKey":         wallet_address,
                "wrapAndUnwrapSol":      True,
                "prioritizationFeeLamports": 50000,
            }
            swap_resp = await client.post(JUPITER_SWAP_URL, json=swap_payload)
            swap_resp.raise_for_status()
            swap_data = swap_resp.json()

            if "swapTransaction" not in swap_data:
                state.log("WARN", f"{symbol} — Could not build swap transaction")
                return None

            tx_bytes = base64.b64decode(swap_data["swapTransaction"])
            tx = VersionedTransaction.from_bytes(tx_bytes)
            tx.sign([keypair])

            async with AsyncClient(RPC_URL) as rpc:
                result = await rpc.send_raw_transaction(
                    bytes(tx),
                    opts=TxOpts(skip_preflight=True, max_retries=3)
                )
                tx_sig = str(result.value)

        # SOL per raw token unit: the same unit paper_broker stores and
        # trader.get_token_price returns. (Previously lamports per raw unit,
        # 1e9x too large, which made every live position read -100% on its
        # first tick and stop-loss immediately.)
        entry_price = compute_entry_price(buy_sol, out_amount)
        position = {
            "address":     address,
            "symbol":      symbol,
            "name":        token.get("name", symbol),
            "amount_sol":  buy_sol,
            "tokens_out":  out_amount,
            "entry_price": entry_price,
            "tx_sig":      tx_sig,
            "score":       token.get("score", 0),
            "paper":       False,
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
            "decision_id": decision_id,
        }

        _sniped.add(address)
        state.add_position(position)
        journal.record_result(decision_id, "opened:live_sent", True, mint=address, amount_sol=buy_sol,
                              tokens_out=out_amount, entry_price=entry_price, tx_sig=tx_sig,
                              slippage_bps=slippage_bps, quote_in=quote.get("inAmount"),
                              quote_out=quote.get("outAmount"), price_impact_pct=quote.get("priceImpactPct"))
        state.log("BUY", f"[LIVE] {symbol} — {buy_sol} SOL | tx: {tx_sig[:16]}...")
        await notify_snipe(position)

        return position

    except httpx.HTTPError as e:
        state.log("WARN", f"{symbol} — Network error during snipe: {e}")
        journal.record_result(decision_id, f"failed:network:{e}", False, mint=address)
        return None
    except Exception as e:
        state.log("WARN", f"{symbol} — Snipe failed: {e}")
        journal.record_result(decision_id, f"failed:{e}", False, mint=address)
        return None
