"""
kol_tracker.py — watch KOL wallets and record what a follower would have seen.

For every wallet in `kol_wallets`:

  1. Every swap it makes, on any venue, goes into `kol_trades` (kol_parse reads
     balance changes, so pump.fun curve, PumpSwap and routers all count).
  2. For each *live* buy (seen while it happened, not backfilled), the token's
     price is sampled from its own tape at KOL_CHECKPOINTS seconds after the
     buy, into `kol_samples`. A sample that cannot be taken on time is marked
     `missed`, never recorded late at the wrong price.
  3. Once KOL_FLOW_WINDOW_S has passed, every swap of the token in that window
     is read into `kol_flow`: how many other wallets bought, how much SOL came
     in behind the KOL, and whether the KOL sold into it.
  4. When the KOL sells, a `mirror` sample is scheduled KOL_COPY_DELAY_S after
     the sell: the price a copier who mirrors exits would have sold at.

Wake-ups come from a Helius websocket (logsSubscribe, one per wallet). The
notification only says "this wallet did something"; the transaction itself is
then fetched by signature. Every wallet is also polled every KOL_POLL_SECONDS,
so a dropped socket costs latency (missed early samples), not trades.

This module never trades. bot/kol_score.py turns these tables into verdicts.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Iterable

import httpx

from bot import config as cfg
from bot import database as db
from bot.kol_parse import swaps

SIG_PAGE = 100
BATCH = 25

# ── Schema ──────────────────────────────────────────────────────────────────

_ready: set[str] = set()


def _conn():
    conn = db._get_connection()
    if str(db.DB_PATH) not in _ready:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS kol_wallets (
                address TEXT PRIMARY KEY,
                label TEXT DEFAULT '',
                added_at REAL NOT NULL,
                cursor_sig TEXT DEFAULT '',
                last_polled_at REAL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS kol_trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                wallet TEXT NOT NULL,
                sig TEXT NOT NULL,
                slot INTEGER,
                ts REAL,
                mint TEXT NOT NULL,
                side TEXT NOT NULL,
                sol REAL NOT NULL,
                tokens REAL NOT NULL,
                price REAL NOT NULL,
                seen_at REAL NOT NULL,
                live INTEGER NOT NULL DEFAULT 0,
                UNIQUE(sig, wallet, mint)
            );
            CREATE INDEX IF NOT EXISTS ix_kol_trades_wallet ON kol_trades(wallet, mint, ts);
            CREATE TABLE IF NOT EXISTS kol_samples (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                trade_id INTEGER NOT NULL,
                mint TEXT NOT NULL,
                kind TEXT NOT NULL,            -- 'cp' (after buy) or 'mirror' (after the KOL's sell)
                offset_s REAL NOT NULL,
                ref_ts REAL NOT NULL,          -- buy ts for cp, sell ts for mirror
                due_ts REAL NOT NULL,
                status TEXT NOT NULL,          -- due | ok | missed | empty | error
                price REAL,
                sample_ts REAL,                -- blockTime of the trade the price came from
                sampled_at REAL,
                note TEXT DEFAULT '',
                UNIQUE(trade_id, kind, offset_s)
            );
            CREATE INDEX IF NOT EXISTS ix_kol_samples_due ON kol_samples(status, due_ts);
            CREATE TABLE IF NOT EXISTS kol_flow (
                trade_id INTEGER PRIMARY KEY,
                mint TEXT NOT NULL,
                wallet TEXT NOT NULL,
                sig TEXT NOT NULL,
                ts REAL NOT NULL,
                due_ts REAL NOT NULL,
                status TEXT NOT NULL,          -- due | ok | error
                n_tx INTEGER DEFAULT 0,
                truncated INTEGER DEFAULT 0,
                buyers INTEGER DEFAULT 0,
                buy_sol REAL DEFAULT 0,
                sell_sol REAL DEFAULT 0,
                kol_sold_sol REAL DEFAULT 0,
                note TEXT DEFAULT ''
            );
        """)
        _ready.add(str(db.DB_PATH))
    return conn


def checkpoints() -> list[int]:
    out = sorted({int(x) for x in str(cfg.KOL_CHECKPOINTS).split(",") if x.strip()})
    return out


def grace_for(offset_s: float) -> float:
    return max(float(cfg.KOL_SAMPLE_GRACE_S), 0.1 * offset_s)


# ── Wallets ─────────────────────────────────────────────────────────────────

def add_wallet(address: str, label: str = "") -> None:
    with _conn() as c:
        c.execute("INSERT INTO kol_wallets(address, label, added_at) VALUES(?,?,?) "
                  "ON CONFLICT(address) DO UPDATE SET label=excluded.label", (address, label, time.time()))


def remove_wallet(address: str) -> bool:
    with _conn() as c:
        return c.execute("DELETE FROM kol_wallets WHERE address=?", (address,)).rowcount > 0


def wallets() -> list[dict[str, Any]]:
    with _conn() as c:
        return [dict(r) for r in c.execute("SELECT * FROM kol_wallets ORDER BY label, address")]


def _set_cursor(address: str, sig: str) -> None:
    with _conn() as c:
        c.execute("UPDATE kol_wallets SET cursor_sig=?, last_polled_at=? WHERE address=?", (sig, time.time(), address))


# ── Recording ───────────────────────────────────────────────────────────────

def record_swaps(wallet: str, found: Iterable[dict[str, Any]], *, live: bool, now: float | None = None) -> dict[str, int]:
    """
    Insert swaps; for live ones schedule the follow-up reads.

    Live buys get one cp sample per checkpoint and a flow read. Live sells get a
    mirror sample for each earlier live buy of the same token that has none yet.
    Anything already due by more than its grace is written as missed.
    """
    now = time.time() if now is None else now
    stats = {"inserted": 0, "buys": 0, "sells": 0, "missed": 0}
    delay = float(cfg.KOL_COPY_DELAY_S)
    with _conn() as c:
        for s in sorted(found, key=lambda s: (s.get("slot") or 0)):
            ts = float(s.get("ts") or now)
            cur = c.execute(
                "INSERT OR IGNORE INTO kol_trades(wallet, sig, slot, ts, mint, side, sol, tokens, price, seen_at, live) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (wallet, s["sig"], s.get("slot"), ts, s["mint"], s["side"], s["sol"], s["tokens"], s["price"], now,
                 1 if live else 0))
            if cur.rowcount == 0:
                continue
            stats["inserted"] += 1
            tid = cur.lastrowid
            if not live:
                continue
            if s["side"] == "BUY":
                stats["buys"] += 1
                for off in checkpoints():
                    due = ts + off
                    status = "missed" if now - due > grace_for(off) else "due"
                    stats["missed"] += status == "missed"
                    c.execute("INSERT OR IGNORE INTO kol_samples(trade_id, mint, kind, offset_s, ref_ts, due_ts, status) "
                              "VALUES(?,?,?,?,?,?,?)", (tid, s["mint"], "cp", off, ts, due, status))
                c.execute("INSERT OR IGNORE INTO kol_flow(trade_id, mint, wallet, sig, ts, due_ts, status) "
                          "VALUES(?,?,?,?,?,?,?)",
                          (tid, s["mint"], wallet, s["sig"], ts, ts + cfg.KOL_FLOW_WINDOW_S + 2, "due"))
            else:
                stats["sells"] += 1
                open_buys = c.execute(
                    "SELECT t.id FROM kol_trades t WHERE t.wallet=? AND t.mint=? AND t.side='BUY' AND t.live=1 "
                    "AND t.ts<=? AND NOT EXISTS (SELECT 1 FROM kol_samples m WHERE m.trade_id=t.id AND m.kind='mirror')",
                    (wallet, s["mint"], ts)).fetchall()
                due = ts + delay
                status = "missed" if now - due > grace_for(delay) else "due"
                for (bid,) in open_buys:
                    stats["missed"] += status == "missed"
                    c.execute("INSERT OR IGNORE INTO kol_samples(trade_id, mint, kind, offset_s, ref_ts, due_ts, status) "
                              "VALUES(?,?,?,?,?,?,?)", (bid, s["mint"], "mirror", delay, ts, due, status))
    return stats


# ── RPC ─────────────────────────────────────────────────────────────────────

async def _post(client: httpx.AsyncClient, payload: Any) -> Any:
    delay = 1.0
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


async def signatures(client: httpx.AsyncClient, address: str, *, until: str = "", limit: int = SIG_PAGE,
                     max_total: int = SIG_PAGE) -> tuple[list[dict[str, Any]], bool]:
    """Newest-first signatures for address, back to `until` (exclusive). truncated=True if capped."""
    out: list[dict[str, Any]] = []
    before = None
    while len(out) < max_total:
        opts: dict[str, Any] = {"limit": min(limit, max_total - len(out)), "commitment": "confirmed"}
        if until:
            opts["until"] = until
        if before:
            opts["before"] = before
        body = await _post(client, {"jsonrpc": "2.0", "id": 1, "method": "getSignaturesForAddress",
                                    "params": [address, opts]})
        if "error" in body:
            raise RuntimeError(f"rpc error: {body['error']}")
        page = body.get("result") or []
        out.extend(page)
        if len(page) < opts["limit"]:
            return out, False
        before = page[-1]["signature"]
    return out, True


async def transactions(client: httpx.AsyncClient, sigs: list[str]) -> list[dict[str, Any] | None]:
    out: list[dict[str, Any] | None] = []
    for i in range(0, len(sigs), BATCH):
        chunk = sigs[i:i + BATCH]
        body = await _post(client, [
            {"jsonrpc": "2.0", "id": n, "method": "getTransaction",
             "params": [s, {"encoding": "json", "maxSupportedTransactionVersion": 0, "commitment": "confirmed"}]}
            for n, s in enumerate(chunk)])
        by_id = {r.get("id"): r.get("result") for r in body} if isinstance(body, list) else {}
        out.extend(by_id.get(n) for n in range(len(chunk)))
    return out


# ── Wallet polling ──────────────────────────────────────────────────────────

async def poll_wallet(client: httpx.AsyncClient, w: dict[str, Any], *, now: float | None = None) -> dict[str, int]:
    """New swaps since the wallet's cursor. A wallet with no cursor starts live from now."""
    addr = w["address"]
    if not w.get("cursor_sig"):
        page, _ = await signatures(client, addr, limit=1, max_total=1)
        _set_cursor(addr, page[0]["signature"] if page else "")
        return {"inserted": 0, "buys": 0, "sells": 0, "missed": 0}
    page, truncated = await signatures(client, addr, until=w["cursor_sig"], max_total=SIG_PAGE * 3)
    ok = [p["signature"] for p in page if p.get("err") is None]
    found: list[dict[str, Any]] = []
    for tx in await transactions(client, ok):
        found.extend(swaps(tx, owner=addr))
    stats = record_swaps(addr, found, live=not truncated, now=now)
    if page:
        _set_cursor(addr, page[0]["signature"])
    return stats


async def backfill_wallet(client: httpx.AsyncClient, address: str, max_tx: int | None = None) -> dict[str, int]:
    """Read up to max_tx past transactions; their swaps are history (no samples). Sets the cursor to now."""
    max_tx = int(max_tx or cfg.KOL_BACKFILL_TX)
    page, truncated = await signatures(client, address, max_total=max_tx)
    ok = [p["signature"] for p in page if p.get("err") is None]
    found: list[dict[str, Any]] = []
    for tx in await transactions(client, ok):
        found.extend(swaps(tx, owner=address))
    stats = record_swaps(address, found, live=False)
    stats.update({"tx_read": len(ok), "truncated": int(truncated)})
    if page:
        _set_cursor(address, page[0]["signature"])
    return stats


# ── Price samples ───────────────────────────────────────────────────────────

async def tape_price(client: httpx.AsyncClient, mint: str) -> tuple[float | None, float | None]:
    """(price, blockTime) of the most recent signed swap of this token."""
    page, _ = await signatures(client, mint, limit=int(cfg.KOL_TAPE_SIGS), max_total=int(cfg.KOL_TAPE_SIGS))
    ok = [p["signature"] for p in page if p.get("err") is None]
    best: dict[str, Any] | None = None
    for tx in await transactions(client, ok):
        for s in swaps(tx, mint=mint):
            if best is None or (s.get("slot") or 0) > (best.get("slot") or 0):
                best = s
    return (best["price"], best["ts"]) if best else (None, None)


async def sample_tick(client: httpx.AsyncClient, now: float | None = None) -> dict[str, int]:
    """Take every sample that is due: one tape read per token, shared by all rows due for it."""
    now = time.time() if now is None else now
    stats = {"due": 0, "ok": 0, "missed": 0, "empty": 0, "error": 0}
    with _conn() as c:
        rows = [dict(r) for r in c.execute("SELECT id, mint, offset_s, due_ts FROM kol_samples "
                                           "WHERE status='due' AND due_ts<=? ORDER BY due_ts LIMIT 200", (now,))]
    if not rows:
        return stats
    stats["due"] = len(rows)
    by_mint: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        if now - r["due_ts"] > grace_for(r["offset_s"]):
            _finish_sample(r["id"], "missed", now=now)
            stats["missed"] += 1
        else:
            by_mint.setdefault(r["mint"], []).append(r)
    for mint, group in by_mint.items():
        try:
            price, sts = await tape_price(client, mint)
            status = "ok" if price else "empty"
        except Exception as e:
            price, sts, status = None, None, "error"
            note = f"{type(e).__name__}: {e}"[:200]
        for r in group:
            _finish_sample(r["id"], status, price=price, sample_ts=sts, now=now,
                           note=note if status == "error" else "")
            stats[status] += 1
    return stats


def _finish_sample(sid: int, status: str, *, price=None, sample_ts=None, now: float, note: str = "") -> None:
    with _conn() as c:
        c.execute("UPDATE kol_samples SET status=?, price=?, sample_ts=?, sampled_at=?, note=? WHERE id=?",
                  (status, price, sample_ts, now, note, sid))


# ── Follower flow ───────────────────────────────────────────────────────────

def flow_features(found: list[dict[str, Any]], *, wallet: str, ts: float, window_s: float) -> dict[str, Any]:
    """Reduce the swaps in [ts, ts + window] to who followed and who sold into them."""
    inwin = [s for s in found if s.get("ts") is not None and ts <= s["ts"] <= ts + window_s]
    others = [s for s in inwin if s["owner"] != wallet]
    return {
        "buyers": len({s["owner"] for s in others if s["side"] == "BUY"}),
        "buy_sol": sum(s["sol"] for s in others if s["side"] == "BUY"),
        "sell_sol": sum(s["sol"] for s in others if s["side"] == "SELL"),
        "kol_sold_sol": sum(s["sol"] for s in inwin if s["owner"] == wallet and s["side"] == "SELL"),
    }


async def flow_tick(client: httpx.AsyncClient, now: float | None = None, limit: int = 5) -> dict[str, int]:
    now = time.time() if now is None else now
    stats = {"due": 0, "ok": 0, "error": 0}
    with _conn() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM kol_flow WHERE status='due' AND due_ts<=? "
                                           "ORDER BY due_ts LIMIT ?", (now, limit))]
    stats["due"] = len(rows)
    for r in rows:
        upd: dict[str, Any] = {"status": "ok", "note": ""}
        try:
            page, truncated = await signatures(client, r["mint"], until=r["sig"], max_total=int(cfg.KOL_FLOW_MAX_TX))
            ok = [p["signature"] for p in page if p.get("err") is None]
            found: list[dict[str, Any]] = []
            for tx in await transactions(client, ok):
                found.extend(swaps(tx, mint=r["mint"]))
            upd.update(flow_features(found, wallet=r["wallet"], ts=r["ts"], window_s=cfg.KOL_FLOW_WINDOW_S))
            upd.update({"n_tx": len(ok), "truncated": int(truncated)})
        except Exception as e:
            upd = {"status": "error", "note": f"{type(e).__name__}: {e}"[:200]}
        stats[upd["status"]] += 1
        cols = ", ".join(f"{k}=?" for k in upd)
        with _conn() as c:
            c.execute(f"UPDATE kol_flow SET {cols} WHERE trade_id=?", (*upd.values(), r["trade_id"]))
    return stats


# ── Websocket wake-ups ──────────────────────────────────────────────────────

def ws_url() -> str:
    if cfg.KOL_WS_URL:
        return cfg.KOL_WS_URL
    u = cfg.RPC_URL
    return "wss://" + u[len("https://"):] if u.startswith("https://") else u.replace("http://", "ws://", 1)


async def run_ws(dirty: set[str], wake: asyncio.Event) -> None:
    """logsSubscribe per wallet; any notification marks that wallet dirty. Reconnects forever."""
    import websockets
    from bot import state
    backoff = 2.0
    while True:
        addrs = [w["address"] for w in await asyncio.to_thread(wallets)]
        if not addrs:
            await asyncio.sleep(30)
            continue
        try:
            async with websockets.connect(ws_url(), ping_interval=20, max_size=2**22) as ws:
                pending = {}
                for n, a in enumerate(addrs, 1):
                    pending[n] = a
                    await ws.send(json.dumps({"jsonrpc": "2.0", "id": n, "method": "logsSubscribe",
                                              "params": [{"mentions": [a]}, {"commitment": "confirmed"}]}))
                subs: dict[int, str] = {}
                backoff = 2.0
                state.log("INFO", f"KOL websocket up — {len(addrs)} wallets")
                async for raw in ws:
                    msg = json.loads(raw)
                    if "id" in msg and msg.get("id") in pending and "result" in msg:
                        subs[msg["result"]] = pending.pop(msg["id"])
                        continue
                    if msg.get("method") == "logsNotification":
                        params = msg.get("params") or {}
                        val = ((params.get("result") or {}).get("value") or {})
                        a = subs.get(params.get("subscription"))
                        if a and val.get("err") is None:
                            dirty.add(a)
                            wake.set()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            state.log("WARN", f"KOL websocket dropped ({type(e).__name__}); polling continues, retry in {backoff:.0f}s")
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 120)


# ── Main loop ───────────────────────────────────────────────────────────────

async def tracker_tick(client: httpx.AsyncClient, dirty: set[str], last_full: float, now: float) -> tuple[dict, float]:
    stats: dict[str, Any] = {"polled": 0, "buys": 0, "sells": 0}
    ws = await asyncio.to_thread(wallets)
    full = now - last_full >= cfg.KOL_POLL_SECONDS
    todo = ws if full else [w for w in ws if w["address"] in dirty]
    dirty.difference_update(w["address"] for w in todo)
    for w in todo:
        st = await poll_wallet(client, w, now=time.time())
        stats["polled"] += 1
        stats["buys"] += st["buys"]
        stats["sells"] += st["sells"]
    stats["samples"] = await sample_tick(client, now=time.time())
    stats["flow"] = await flow_tick(client, now=time.time())
    return stats, (now if full else last_full)


async def run_kol_tracker() -> None:
    """Background task. Never crashes the bot; never trades."""
    from bot import health, state
    if not cfg.KOL_ENABLED:
        state.log("INFO", "KOL tracker off (KOL_ENABLED=false)")
        return
    if cfg.KOL_COPY_DELAY_S not in checkpoints():
        state.log("WARN", f"KOL_COPY_DELAY_S={cfg.KOL_COPY_DELAY_S} is not in KOL_CHECKPOINTS; copy sims will be empty")
    dirty: set[str] = set()
    wake = asyncio.Event()
    ws_task = asyncio.create_task(run_ws(dirty, wake), name="kol_ws")
    state.log("INFO", f"KOL tracker started — {len(await asyncio.to_thread(wallets))} wallets, "
                      f"checkpoints {cfg.KOL_CHECKPOINTS}s, copy delay {cfg.KOL_COPY_DELAY_S}s")
    last_full = 0.0
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            while True:
                try:
                    st, last_full = await tracker_tick(client, dirty, last_full, time.time())
                    if st["buys"] or st["sells"]:
                        state.log("INFO", f"KOL: {st['buys']} buys, {st['sells']} sells recorded")
                    health.beat("kol", f"polled={st['polled']} samples={st['samples']['ok']}")
                except Exception as e:
                    state.log("WARN", f"KOL tracker error: {e}")
                    health.note("kol", f"error: {str(e)[:120]}")
                wake.clear()
                try:
                    await asyncio.wait_for(wake.wait(), timeout=float(cfg.KOL_TICK_SECONDS))
                except asyncio.TimeoutError:
                    pass
    finally:
        ws_task.cancel()
