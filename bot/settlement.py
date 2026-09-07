"""
settlement.py — Send, confirm, and read back live transactions

Plain JSON-RPC over httpx (no solana-py surface beyond signing), so the
behaviour does not drift with the `solana` package version.

  send_signed_tx(bytes)         -> signature      (sendTransaction, skipPreflight, maxRetries)
  confirm_signature(sig)        -> "confirmed" | "failed" | "timeout"   bounded wait
  get_transaction_fill(sig, wallet, mint) -> actual token delta and SOL delta from the
                                             confirmed transaction's pre/post balances
  reconcile_inflight()          -> resolves positions left in `sent` / `closing_sent`
                                   after a timeout or restart

A live position's lifecycle is now:  pending -> sent -> open -> closing_sent -> (removed)
and every transition is persisted before the next network call, so a crash
between two steps leaves a row the reconciler can finish, not a tx nobody knows about.

HTTP_TRANSPORT is an injection seam for tests (httpx.MockTransport).
"""

from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timezone
from typing import Any

import httpx

from bot import config as cfg

HTTP_TRANSPORT: httpx.AsyncBaseTransport | None = None


def _timeout() -> float:
    return float(getattr(cfg, "CONFIRM_TIMEOUT_SECONDS", 30))


def _poll() -> float:
    return float(getattr(cfg, "CONFIRM_POLL_SECONDS", 1.0))


async def rpc_call(method: str, params: list, client: httpx.AsyncClient | None = None) -> Any:
    own = client is None
    client = client or httpx.AsyncClient(timeout=10.0, transport=HTTP_TRANSPORT)
    try:
        resp = await client.post(cfg.RPC_URL, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        # Not raise_for_status(): its message embeds the full URL including the
        # API key, and this exception is logged and shown in the dashboard.
        if resp.status_code >= 400:
            raise RuntimeError(f"rpc {method} HTTP {resp.status_code} from {cfg.redact_url(cfg.RPC_URL)}")
        body = resp.json()
        if "error" in body:
            raise RuntimeError(f"rpc {method} error: {body['error']}")
        return body.get("result")
    finally:
        if own:
            await client.aclose()


async def send_signed_tx(tx_bytes: bytes, *, skip_preflight: bool = True, max_retries: int = 3) -> str:
    """Broadcast a signed transaction. Returns the signature string. Raises on RPC error."""
    sig = await rpc_call("sendTransaction", [
        base64.b64encode(tx_bytes).decode(),
        {"encoding": "base64", "skipPreflight": skip_preflight, "maxRetries": max_retries,
         "preflightCommitment": "confirmed"},
    ])
    if not sig or not isinstance(sig, str):
        raise RuntimeError(f"sendTransaction returned no signature: {sig!r}")
    return sig


async def get_signature_status(sig: str, search_history: bool = False) -> dict | None:
    """One entry of getSignatureStatuses, or None if the cluster does not know the signature."""
    res = await rpc_call("getSignatureStatuses", [[sig], {"searchTransactionHistory": search_history}])
    values = (res or {}).get("value") or [None]
    return values[0]


async def confirm_signature(sig: str, timeout: float | None = None) -> str:
    """
    Poll until the signature is confirmed/finalized ("confirmed"), has an
    on-chain error ("failed"), or the bounded wait expires ("timeout").
    """
    deadline = asyncio.get_event_loop().time() + (timeout if timeout is not None else _timeout())
    while True:
        try:
            st = await get_signature_status(sig)
        except Exception:
            st = None
        if st:
            if st.get("err") is not None:
                return "failed"
            if st.get("confirmationStatus") in ("confirmed", "finalized"):
                return "confirmed"
        if asyncio.get_event_loop().time() >= deadline:
            return "timeout"
        await asyncio.sleep(_poll())


async def get_transaction_fill(sig: str, wallet: str, mint: str) -> dict | None:
    """
    Read the actual fill from a confirmed transaction:
      token_delta_raw   = post - pre token balance for (owner=wallet, mint)   (raw units)
      sol_delta_lamports= post - pre lamports of the wallet (negative when spending; includes fee)
      fee_lamports
    Returns None if the transaction cannot be fetched or parsed.
    """
    try:
        tx = await rpc_call("getTransaction", [sig, {"encoding": "jsonParsed", "commitment": "confirmed",
                                                     "maxSupportedTransactionVersion": 0}])
    except Exception:
        return None
    if not tx or not tx.get("meta"):
        return None
    meta = tx["meta"]
    if meta.get("err") is not None:
        return {"err": meta["err"]}

    def _tok(balances):
        total = 0
        for b in balances or []:
            if b.get("owner") == wallet and b.get("mint") == mint:
                amt = (b.get("uiTokenAmount") or {}).get("amount")
                try:
                    total += int(amt)
                except (TypeError, ValueError):
                    pass
        return total

    token_delta = _tok(meta.get("postTokenBalances")) - _tok(meta.get("preTokenBalances"))
    sol_delta = None
    try:
        keys = ((tx.get("transaction") or {}).get("message") or {}).get("accountKeys") or []
        for i, k in enumerate(keys):
            pk = k.get("pubkey") if isinstance(k, dict) else k
            if pk == wallet:
                sol_delta = int(meta["postBalances"][i]) - int(meta["preBalances"][i])
                break
    except Exception:
        sol_delta = None
    return {
        "token_delta_raw": token_delta,
        "sol_delta_lamports": sol_delta,
        "fee_lamports": meta.get("fee"),
        "slot": tx.get("slot"),
        "block_time": tx.get("blockTime"),
    }


# ── Reconciliation of in-flight positions ──────────────────────────────────

def _age_minutes(iso: str | None) -> float:
    if not iso:
        return 0.0
    try:
        t = datetime.fromisoformat(str(iso).replace("Z", "+00:00").replace("+00:00", ""))
    except Exception:
        return 0.0
    return (datetime.now(timezone.utc).replace(tzinfo=None) - t).total_seconds() / 60.0


async def reconcile_inflight() -> dict[str, int]:
    """
    Resolve live positions left mid-flight (status `sent` after a buy, or
    `closing_sent` after a sell) by asking the cluster what happened.
    Safe to call every trader tick; no-op when nothing is in flight.
    """
    from bot import state, journal
    from bot.config import is_live_trading

    stats = {"checked": 0, "opened": 0, "removed": 0, "closed": 0, "reopened": 0, "pending": 0}
    inflight = [p for p in state.get_positions()
                if p.get("status") in ("sent", "closing_sent", "pending") and not p.get("paper")]
    if not inflight:
        return stats
    if not is_live_trading():
        return stats
    give_up_min = float(getattr(cfg, "RECONCILE_GIVE_UP_MINUTES", 10))

    for pos in inflight:
        addr = pos["address"]
        stats["checked"] += 1
        status = pos.get("status")

        if status == "pending":
            # Row written but the send never returned a signature: nothing is on chain.
            if _age_minutes(pos.get("created_at")) >= give_up_min:
                state.remove_position(addr)
                journal.emit("reconcile", decision_id=pos.get("decision_id"), mint=addr, outcome="pending_removed")
                stats["removed"] += 1
            continue

        sig = pos.get("tx_sig") if status == "sent" else pos.get("sell_tx_sig")
        if not sig:
            continue
        try:
            st = await get_signature_status(sig, search_history=True)
        except Exception as e:
            state.log("WARN", f"reconcile {addr[:8]}: status lookup failed: {e}")
            continue

        if status == "sent":
            if st and st.get("err") is None and st.get("confirmationStatus") in ("confirmed", "finalized"):
                fill = await get_transaction_fill(sig, pos.get("wallet_pubkey") or "", addr)
                updates = _fill_to_updates(fill, pos)
                state.finalize_pending(addr, updates)
                journal.emit("reconcile", decision_id=pos.get("decision_id"), mint=addr, outcome="buy_confirmed", **updates)
                stats["opened"] += 1
            elif (st and st.get("err") is not None) or _age_minutes(pos.get("created_at")) >= give_up_min:
                state.remove_position(addr)
                journal.record_result(pos.get("decision_id"), "failed:onchain_or_expired", False, mint=addr, tx_sig=sig)
                stats["removed"] += 1
            else:
                stats["pending"] += 1

        elif status == "closing_sent":
            if st and st.get("err") is None and st.get("confirmationStatus") in ("confirmed", "finalized"):
                from bot.trader import finalize_live_sell
                fill = await get_transaction_fill(sig, pos.get("wallet_pubkey") or "", addr)
                await finalize_live_sell(pos, reason=pos.get("sell_reason") or "MANUAL",
                                         pct=float(pos.get("sell_pct") or 100), tx_sig=sig, fill=fill)
                stats["closed"] += 1
            elif (st and st.get("err") is not None) or _age_minutes(pos.get("closing_sent_at")) >= give_up_min:
                state.update_position(addr, {"status": "open", "sell_tx_sig": "", "closing": False})
                journal.emit("sell_failed", decision_id=pos.get("decision_id"), mint=addr,
                             reason=pos.get("sell_reason"), err="onchain_error_or_expired", tx_sig=sig)
                stats["reopened"] += 1
            else:
                stats["pending"] += 1
    return stats


def _fill_to_updates(fill: dict | None, pos: dict) -> dict:
    """Turn a get_transaction_fill result into position updates (falls back to quoted values)."""
    from bot.paper_broker import compute_entry_price
    updates: dict[str, Any] = {"status": "open"}
    if fill and not fill.get("err") and (fill.get("token_delta_raw") or 0) > 0:
        tokens = int(fill["token_delta_raw"])
        updates["tokens_out"] = tokens
        updates["entry_price"] = compute_entry_price(float(pos.get("amount_sol") or 0), tokens)
        updates["fill_source"] = "chain"
        if fill.get("sol_delta_lamports") is not None:
            updates["sol_spent_actual"] = -fill["sol_delta_lamports"] / 1e9
        if fill.get("fee_lamports") is not None:
            updates["fee_lamports"] = fill["fee_lamports"]
    else:
        updates["fill_source"] = "quote"
    return updates
