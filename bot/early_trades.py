"""
early_trades.py — who was buying in the first minute.

The one structure in the journal worth chasing: 77% of the tokens that go on
to graduate are already at 1.5x thirty seconds after launch — mixed with about
seven times as many that then collapse. Price alone cannot tell the two apart.
What might is who did the buying: how many distinct wallets, how many were in
the same slot as the create (bundled with the launch, not reacting to it), how
much one wallet accounts for, and when the creator first sold.

This reads that from the chain for launches the path logger selects (an
ordinary curve at or above EARLY_TRADES_MIN_RATIO at 30–60 seconds), once
their first minute is over: the curve's signatures, then the transactions in
the window, parsed for pump's TradeEvent. One row of counts per launch in
`early_trades`. Selected launches are the cohort the question is about, so
there is no sampling problem in reading only them.

TradeEvent (discriminator bddb7fd34ee661ee, verified on-chain 2026-09-10):
mint at 8, sol_amount u64 at 40, token_amount u64 at 48, is_buy at 56, user
pubkey at 57, timestamp i64 at 89. The event grew at its end over time; nothing
past 97 is read. CreateEvent (1b72a94ddeeb6376) marks the create transaction.
"""

from __future__ import annotations

import asyncio
import base64
import struct
from datetime import datetime, timezone
from typing import Any

import httpx
from solders.pubkey import Pubkey

from bot import config as cfg
from bot import database as db
from bot import journal

TRADE_EVENT = bytes.fromhex("bddb7fd34ee661ee")
CREATE_EVENT = bytes.fromhex("1b72a94ddeeb6376")
SIGNATURE_PAGE = 100
BATCH = 25   # getTransaction requests per JSON-RPC batch


def parse_trade_event(data: bytes, mint: str) -> dict[str, Any] | None:
    """One TradeEvent for this mint, or None if the bytes are something else."""
    if len(data) < 97 or data[:8] != TRADE_EVENT:
        return None
    if str(Pubkey.from_bytes(data[8:40])) != mint:
        return None
    sol, tok = struct.unpack_from("<QQ", data, 40)
    return {
        "sol": sol / 1e9, "tokens": tok, "is_buy": bool(data[56]),
        "user": str(Pubkey.from_bytes(data[57:89])),
        "ts": struct.unpack_from("<q", data, 89)[0],
    }


def trades_in(tx: dict[str, Any], mint: str) -> tuple[list[dict[str, Any]], bool]:
    """(trade events for this mint in one transaction, whether it was the create)."""
    out, is_create = [], False
    meta = tx.get("meta") or {}
    if meta.get("err") is not None:
        return out, is_create
    for line in meta.get("logMessages") or []:
        if not line.startswith("Program data: "):
            continue
        try:
            data = base64.b64decode(line[len("Program data: "):])
        except Exception:
            continue
        if data[:8] == CREATE_EVENT:
            is_create = True
        t = parse_trade_event(data, mint)
        if t:
            t["slot"] = tx.get("slot")
            out.append(t)
    return out, is_create


def features(trades: list[dict[str, Any]], *, creator: str, launch_ts: float, create_slot: int | None,
             window_s: int) -> dict[str, Any]:
    """Reduce a launch's first-minute trades to the counts the question needs."""
    buys = [t for t in trades if t["is_buy"]]
    sells = [t for t in trades if not t["is_buy"]]
    others_buys = [t for t in buys if t["user"] != creator]
    sol_in = sum(t["sol"] for t in buys)
    by_user: dict[str, float] = {}
    for t in buys:
        by_user[t["user"]] = by_user.get(t["user"], 0.0) + t["sol"]
    dev_sells = sorted(t["ts"] for t in sells if t["user"] == creator)
    return {
        "n_trades": len(trades), "n_buys": len(buys), "n_sells": len(sells),
        "n_unique_buyers": len({t["user"] for t in buys}),
        "n_create_slot_buys": sum(1 for t in others_buys if create_slot is not None and t["slot"] == create_slot),
        "n_first_5s_buys": sum(1 for t in others_buys if t["ts"] - launch_ts <= 5),
        "sol_in": round(sol_in, 6), "sol_out": round(sum(t["sol"] for t in sells), 6),
        "top_buyer_share": round(max(by_user.values()) / sol_in, 4) if sol_in > 0 else None,
        "dev_sell_at_s": (dev_sells[0] - launch_ts) if dev_sells else None,
        "first_buy_at_s": (min(t["ts"] for t in others_buys) - launch_ts) if others_buys else None,
        "window_s": window_s,
    }


# ── RPC ─────────────────────────────────────────────────────────────────────

async def _post(client: httpx.AsyncClient, payload: Any) -> Any:
    delay = 2.0
    for attempt in range(4):
        resp = await client.post(cfg.RPC_URL, json=payload)
        if resp.status_code == 429 and attempt < 3:
            await asyncio.sleep(delay)
            delay *= 2
            continue
        if resp.status_code >= 400:
            raise RuntimeError(f"rpc HTTP {resp.status_code} from {cfg.redact_url(cfg.RPC_URL)}")
        return resp.json()
    raise RuntimeError("rpc gave up after 429s")


async def signatures_in_window(client: httpx.AsyncClient, curve: str, launch_ts: float, window_s: int,
                               max_tx: int) -> tuple[list[str], bool]:
    """
    Signatures on the curve with blockTime inside [launch, launch + window],
    oldest first. Pages backwards from the newest until it passes the launch;
    truncated=True when the window held more than max_tx.
    """
    end = launch_ts + window_s
    found: dict[str, int] = {}
    before: str | None = None
    for _ in range(6):
        params: list[Any] = [curve, {"limit": SIGNATURE_PAGE, "commitment": "confirmed"}]
        if before:
            params[1]["before"] = before
        body = await _post(client, {"jsonrpc": "2.0", "id": 1, "method": "getSignaturesForAddress", "params": params})
        if "error" in body:
            raise RuntimeError(f"rpc error: {body['error']}")
        page = body.get("result") or []
        for s in page:
            bt = s.get("blockTime")
            if s.get("err") is None and bt is not None and launch_ts - 2 <= bt <= end:
                found[s["signature"]] = bt
        # A short page is the last one; a page that reaches back past the launch is enough.
        if len(page) < SIGNATURE_PAGE or (page[-1].get("blockTime") or 0) < launch_ts - 2:
            break
        before = page[-1]["signature"]
    ordered = sorted(found.items(), key=lambda kv: kv[1])
    return [sig for sig, _ in ordered[:max_tx]], len(ordered) > max_tx


async def transactions(client: httpx.AsyncClient, sigs: list[str]) -> list[dict[str, Any] | None]:
    out: list[dict[str, Any] | None] = []
    for i in range(0, len(sigs), BATCH):
        chunk = sigs[i:i + BATCH]
        body = await _post(client, [
            {"jsonrpc": "2.0", "id": n, "method": "getTransaction",
             "params": [s, {"encoding": "json", "maxSupportedTransactionVersion": 0, "commitment": "confirmed"}]}
            for n, s in enumerate(chunk)
        ])
        by_id = {r.get("id"): r.get("result") for r in body} if isinstance(body, list) else {}
        out.extend(by_id.get(n) for n in range(len(chunk)))
    return out


def _epoch(iso: str) -> float:
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).replace(tzinfo=timezone.utc).timestamp()


async def read_one(client: httpx.AsyncClient, cand: dict[str, Any]) -> dict[str, Any]:
    window = int(getattr(cfg, "EARLY_TRADES_WINDOW_SECONDS", 60))
    launch_ts = _epoch(cand["seen_at"])
    row: dict[str, Any] = {"decision_id": cand["decision_id"], "fetched_at": journal._iso(),
                           "window_s": window, "status": "ok", "error": ""}
    try:
        sigs, truncated = await signatures_in_window(client, cand["bonding_curve"], launch_ts, window,
                                                    int(getattr(cfg, "EARLY_TRADES_MAX_TX", 120)))
        txs = await transactions(client, sigs)
        trades: list[dict[str, Any]] = []
        create_slot = None
        for tx in txs:
            if not tx:
                continue
            found, is_create = trades_in(tx, cand["mint"])
            if is_create:
                create_slot = tx.get("slot")
            trades.extend(found)
        if create_slot is None and trades:
            create_slot = min(t["slot"] for t in trades if t.get("slot") is not None)
        row.update(features(trades, creator=cand["trader_public_key"] or "", launch_ts=launch_ts,
                            create_slot=create_slot, window_s=window))
        row.update({"n_tx": len(sigs), "truncated": 1 if truncated else 0, "create_slot": create_slot})
    except Exception as e:
        row.update({"status": "error", "error": f"{type(e).__name__}: {e}"[:200]})
    return row


async def early_trades_tick(client: httpx.AsyncClient | None = None) -> dict[str, int]:
    """One pass: read the first minute of every selected launch whose minute is over."""
    stats = {"due": 0, "written": 0, "errors": 0}
    window = int(getattr(cfg, "EARLY_TRADES_WINDOW_SECONDS", 60))
    cutoff = journal._iso(journal._utcnow() - journal.timedelta(seconds=window + 30))
    cands = db.get_early_trades_due(older_than=cutoff, limit=int(getattr(cfg, "EARLY_TRADES_PER_TICK", 6)))
    stats["due"] = len(cands)
    if not cands:
        return stats
    own = client is None
    client = client or httpx.AsyncClient(timeout=20.0)
    try:
        for cand in cands:
            row = await read_one(client, cand)
            try:
                await asyncio.to_thread(db.save_early_trades, row)
                stats["written"] += 1
                if row["status"] != "ok":
                    stats["errors"] += 1
            except Exception as e:
                stats["errors"] += 1
                journal.emit("early_trades_save_error", err=f"{type(e).__name__}: {e}"[:200])
    finally:
        if own:
            await client.aclose()
    return stats


async def run_early_trades_logger():
    """Background task: tick every EARLY_TRADES_TICK_SECONDS. Never crashes the bot."""
    from bot import health, state
    if float(getattr(cfg, "EARLY_TRADES_MIN_RATIO", 1.5)) <= 0:
        state.log("INFO", "Early trades off (EARLY_TRADES_MIN_RATIO=0)")
        return
    tick = max(5, int(getattr(cfg, "EARLY_TRADES_TICK_SECONDS", 15)))
    state.log("INFO", f"Early trades started — launches >= {cfg.EARLY_TRADES_MIN_RATIO}x at "
                      f"{cfg.EARLY_TRADES_AT_CHECKPOINTS}s get their first {cfg.EARLY_TRADES_WINDOW_SECONDS}s read")
    async with httpx.AsyncClient(timeout=20.0) as client:
        while True:
            try:
                st = await early_trades_tick(client)
                if st["errors"]:
                    state.log("WARN", f"Early trades tick: {st}")
                health.beat("early_trades", f"due={st['due']} written={st['written']}")
            except Exception as e:
                state.log("WARN", f"Early trades error: {e}")
                health.note("early_trades", f"error: {str(e)[:120]}")
            await asyncio.sleep(tick)
