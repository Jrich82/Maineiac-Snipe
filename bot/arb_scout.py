"""
arb_scout.py — are there backrun crumbs left at our speed? Measure before building.

When a big swap pushes one pool's price away from another pool of the same
token, someone can buy on the cheap pool and sell on the dear one until the two
line up again. That is backrun arbitrage. It hurts nobody: it is the trade
that puts the price back. This module does NOT trade. It answers one question
from the chain itself:

    How often does a gap open that would pay after fees, tip and tx cost, and
    how many slots does it stay open before someone else closes it?

A gap that closes in the same slot was taken inside the whale's own block,
usually by a Jito bundle: unreachable for a bot reacting from home. A gap that
lives ARB_OUR_LATENCY_SLOTS or more is one we could have reached. The report
is the count of those and what they would have paid.

How it reads pools: every transaction that touches a token carries the post-
trade token balances of the pool vaults it moved. A non-signing owner holding
both the token and wrapped SOL, in a transaction run by a whitelisted
constant-product AMM, is a pool; its two vault balances are its reserves, and
quote/base is its price. Reserves change only when a transaction touches the
pool, so replaying a token's transactions in order rebuilds every pool's price
at every moment. History works the same as live data, so `arb scan <mint>`
answers the question in minutes instead of days.

Only constant-product pools are read (PumpSwap, Raydium AMM v4, Raydium CPMM).
Concentrated-liquidity pools (Meteora DLMM, Orca, Raydium CLMM) do not price
off reserves and would show fake gaps, so they are left out. Pool fees are
config defaults, not read per pool: a CPMM pool on a 1% tier would show gaps
that are not there. Gaps that live suspiciously long are flagged for that
reason. Check them by hand before believing them.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import statistics
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from bot import config as cfg
from bot.kol_parse import WSOL, account_keys, signers

PUMP_AMM = "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA"
RAYDIUM_V4 = "675kPX9MHTjS2zt1qfr1NYHuzeLXfQM9H24wFSUt1Mp8"
RAYDIUM_CPMM = "CPMMoo8L3F4NbTegBCKVNunggL7H1ZpdTHKxQB5qKP1C"
CP_AMMS = {PUMP_AMM: "pumpswap", RAYDIUM_V4: "raydium_v4", RAYDIUM_CPMM: "raydium_cpmm"}
SLOT_S = 0.4


def fee_bps(program: str) -> float:
    return {
        PUMP_AMM: cfg.ARB_FEE_BPS_PUMPSWAP,
        RAYDIUM_V4: cfg.ARB_FEE_BPS_RAYDIUM_V4,
        RAYDIUM_CPMM: cfg.ARB_FEE_BPS_RAYDIUM_CPMM,
    }.get(program, 100.0)


# ── Reading pools out of a transaction ──────────────────────────────────────

def programs_invoked(tx: dict[str, Any]) -> set[str]:
    keys = account_keys(tx)
    msg = (tx.get("transaction") or {}).get("message") or {}
    idx = [ix.get("programIdIndex") for ix in msg.get("instructions") or []]
    for inner in (tx.get("meta") or {}).get("innerInstructions") or []:
        idx += [ix.get("programIdIndex") for ix in inner.get("instructions") or []]
    return {keys[i] for i in idx if isinstance(i, int) and 0 <= i < len(keys)}


def pool_states(tx: dict[str, Any] | None, mint: str, known: dict[str, str]) -> list[dict[str, Any]]:
    """
    Post-transaction reserves of every pool of `mint` this transaction touched.

    known: base-vault address -> AMM program, learned from earlier transactions.
    A new vault is attributed only when exactly one whitelisted AMM ran in the
    transaction; in a multi-AMM route the program of a vault seen for the
    first time is ambiguous, so it waits for a cleaner transaction.
    """
    if not tx or (tx.get("meta") or {}).get("err") is not None:
        return []
    meta = tx["meta"]
    keys = account_keys(tx)
    sign = set(signers(tx))
    amms = programs_invoked(tx) & CP_AMMS.keys()
    by_owner: dict[str, dict[str, list[tuple[str, int, int]]]] = {}
    for row in meta.get("postTokenBalances") or []:
        owner, m = row.get("owner"), row.get("mint")
        if not owner or owner in sign or m not in (mint, WSOL):
            continue
        i = row.get("accountIndex")
        addr = keys[i] if isinstance(i, int) and i < len(keys) else ""
        ui = row.get("uiTokenAmount") or {}
        by_owner.setdefault(owner, {}).setdefault(m, []).append((addr, int(ui.get("amount") or 0), int(ui.get("decimals") or 0)))
    out = []
    for owner, rows in by_owner.items():
        base, quote = rows.get(mint, []), rows.get(WSOL, [])
        if len(base) != 1 or len(quote) != 1:   # shared authorities with several pools in one tx: ambiguous
            continue
        (vault, b_raw, b_dec), (_, q_raw, _) = base[0], quote[0]
        program = known.get(vault) or (next(iter(amms)) if len(amms) == 1 else None)
        if not program or b_raw <= 0 or q_raw <= 0:
            continue
        known[vault] = program
        out.append({"pool": vault, "program": program, "base": b_raw / 10 ** b_dec, "quote": q_raw / 1e9,
                    "slot": tx.get("slot"), "ts": tx.get("blockTime")})
    return out


def trigger_sol(tx: dict[str, Any]) -> float:
    """Largest SOL move by any signer in this transaction: how big the swap that moved things was."""
    meta = tx.get("meta") or {}
    keys = account_keys(tx)
    pre, post = meta.get("preBalances") or [], meta.get("postBalances") or []
    best = 0.0
    for s in signers(tx):
        try:
            i = keys.index(s)
            best = max(best, abs(int(post[i]) - int(pre[i])) / 1e9)
        except (ValueError, IndexError):
            continue
    return best


# ── Arbitrage math ──────────────────────────────────────────────────────────

def cp_out(amount_in: float, r_in: float, r_out: float, fee: float) -> float:
    a = amount_in * (1 - fee)
    return a * r_out / (r_in + a)


def best_arb(cheap: dict[str, Any], dear: dict[str, Any]) -> tuple[float, float]:
    """(SOL in, gross SOL profit) of buying on `cheap` and selling on `dear`. Profit is concave in size."""
    f1, f2 = fee_bps(cheap["program"]) / 1e4, fee_bps(dear["program"]) / 1e4

    def profit(x: float) -> float:
        toks = cp_out(x, cheap["quote"], cheap["base"], f1)
        return cp_out(toks, dear["base"], dear["quote"], f2) - x

    lo, hi = 0.0, min(cheap["quote"], dear["quote"]) * 0.5
    for _ in range(80):
        m1, m2 = lo + (hi - lo) / 3, hi - (hi - lo) / 3
        if profit(m1) < profit(m2):
            lo = m1
        else:
            hi = m2
    x = (lo + hi) / 2
    return x, profit(x)


def net_gap(pools: dict[str, dict[str, Any]]) -> tuple[float, dict[str, Any] | None]:
    """Best net SOL profit across every ordered pair of pools, after tip and tx cost."""
    cost = float(cfg.ARB_TIP_SOL) + float(cfg.ARB_TX_COST_SOL)
    best, info = -math.inf, None
    ps = [p for p in pools.values() if p["quote"] >= cfg.ARB_MIN_POOL_SOL]
    for a in ps:
        for b in ps:
            if a is b or a["quote"] / a["base"] >= b["quote"] / b["base"]:
                continue
            size, gross = best_arb(a, b)
            net = gross - cost
            if net > best:
                best, info = net, {"buy": a["pool"], "buy_amm": CP_AMMS[a["program"]],
                                   "sell": b["pool"], "sell_amm": CP_AMMS[b["program"]],
                                   "size_sol": size, "spread": (b["quote"] / b["base"]) / (a["quote"] / a["base"]) - 1}
    return best, info


# ── Gap episodes ────────────────────────────────────────────────────────────

@dataclass
class Episode:
    mint: str
    start_slot: int
    start_ts: float | None
    start_sig: str
    trigger_sol: float
    profit_path: list[tuple[int, float]] = field(default_factory=list)
    info: dict[str, Any] = field(default_factory=dict)
    end_slot: int | None = None
    end_sig: str = ""

    def profit_at(self, slot: int) -> float:
        """Net profit still on offer at `slot`, or 0 if it had closed by then."""
        if self.end_slot is not None and slot >= self.end_slot:
            return 0.0
        val = 0.0
        for s, p in self.profit_path:
            if s <= slot:
                val = p
        return val

    def row(self, latency: int) -> dict[str, Any]:
        dur = None if self.end_slot is None else self.end_slot - self.start_slot
        return {
            "mint": self.mint, "start_slot": self.start_slot, "start_ts": self.start_ts, "start_sig": self.start_sig,
            "end_slot": self.end_slot, "end_sig": self.end_sig, "duration_slots": dur,
            "trigger_sol": self.trigger_sol, "profit_open": self.profit_path[0][1],
            "profit_max": max(p for _, p in self.profit_path),
            "profit_at_latency": self.profit_at(self.start_slot + latency),
            "catchable": int(dur is None or dur > latency),
            "suspicious": int(dur is None or dur * SLOT_S > cfg.ARB_SUSPICIOUS_S),
            "info": json.dumps(self.info),
        }


class GapTracker:
    """Replays a token's transactions in order and records every gap episode."""

    def __init__(self, mint: str):
        self.mint = mint
        self.known: dict[str, str] = {}
        self.pools: dict[str, dict[str, Any]] = {}
        self.open: Episode | None = None
        self.closed: list[Episode] = []
        self.txs = 0

    def feed(self, tx: dict[str, Any] | None, sig: str = "") -> None:
        states = pool_states(tx, self.mint, self.known)
        if not states:
            return
        self.txs += 1
        for s in states:
            self.pools[s["pool"]] = s
        slot = int(tx.get("slot") or 0)
        net, info = net_gap(self.pools)
        if net > 0:
            if self.open is None:
                self.open = Episode(self.mint, slot, tx.get("blockTime"), sig, trigger_sol(tx), info=info or {})
            self.open.profit_path.append((slot, net))
        elif self.open is not None:
            self.open.end_slot, self.open.end_sig = slot, sig
            self.closed.append(self.open)
            self.open = None

    def episodes(self) -> list[Episode]:
        return self.closed + ([self.open] if self.open else [])


# ── RPC ─────────────────────────────────────────────────────────────────────

async def replay(client: httpx.AsyncClient, tracker: GapTracker, *, until: str = "",
                 max_tx: int = 1000) -> tuple[str, bool]:
    """Feed the tracker every transaction on the token since `until`, oldest first. Returns (newest sig, truncated)."""
    from bot import kol_tracker as kt
    page, truncated = await kt.signatures(client, tracker.mint, until=until, max_total=max_tx)
    ok = [p["signature"] for p in page if p.get("err") is None]
    ok.reverse()
    for sig, tx in zip(ok, await kt.transactions(client, ok)):
        tracker.feed(tx, sig)
    return (page[0]["signature"] if page else until), truncated


# ── Storage ─────────────────────────────────────────────────────────────────

_ready: set[str] = set()


def _conn():
    from bot import database as db
    conn = db._get_connection()
    if str(db.DB_PATH) not in _ready:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS arb_watch (
                mint TEXT PRIMARY KEY, label TEXT DEFAULT '', added_at REAL NOT NULL, cursor_sig TEXT DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS arb_episodes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                mint TEXT NOT NULL, start_slot INTEGER NOT NULL, start_ts REAL, start_sig TEXT,
                end_slot INTEGER, end_sig TEXT, duration_slots INTEGER, trigger_sol REAL,
                profit_open REAL, profit_max REAL, profit_at_latency REAL, catchable INTEGER,
                suspicious INTEGER, info TEXT, latency_slots INTEGER, recorded_at REAL,
                UNIQUE(mint, start_sig)
            );
        """)
        _ready.add(str(db.DB_PATH))
    return conn


def save_episodes(eps: list[Episode], latency: int) -> int:
    n = 0
    with _conn() as c:
        for e in eps:
            if e.end_slot is None:
                continue   # still open: saved once it closes
            r = e.row(latency)
            r.update({"latency_slots": latency, "recorded_at": time.time()})
            cols = ",".join(r)
            n += c.execute(f"INSERT OR IGNORE INTO arb_episodes({cols}) VALUES({','.join('?' * len(r))})",
                           tuple(r.values())).rowcount
    return n


# ── Report ──────────────────────────────────────────────────────────────────

def summarize(rows: list[dict[str, Any]], latency: int) -> dict[str, Any]:
    real = [r for r in rows if not r["suspicious"]]
    durs = [r["duration_slots"] for r in real if r["duration_slots"] is not None]
    catch = [r for r in real if r["catchable"]]
    return {
        "episodes": len(rows), "suspicious": len(rows) - len(real),
        "same_slot": sum(d == 0 for d in durs),
        "median_duration_slots": statistics.median(durs) if durs else None,
        "catchable": len(catch),
        "catchable_sol": sum(r["profit_at_latency"] for r in catch),
        "median_catchable_sol": statistics.median([r["profit_at_latency"] for r in catch]) if catch else None,
        "latency_slots": latency,
    }


def print_summary(mint: str, s: dict[str, Any], txs: int, pools: int) -> None:
    print(f"{mint[:8]}…  {txs} pool-touching tx, {pools} constant-product pools seen")
    if pools < 2:
        print("  fewer than two pools: nothing to arbitrage on this token")
        return
    med = s["median_duration_slots"]
    print(f"  gaps that paid after costs: {s['episodes']}  (closed in the same slot: {s['same_slot']}, "
          f"median life {med if med is not None else '-'} slots)")
    print(f"  reachable at {s['latency_slots']} slots: {s['catchable']} worth {s['catchable_sol']:.4f} SOL"
          + (f" (median {s['median_catchable_sol']:.4f})" if s["median_catchable_sol"] is not None else ""))
    if s["suspicious"]:
        print(f"  {s['suspicious']} gaps lived over {cfg.ARB_SUSPICIOUS_S:.0f}s: probably a fee tier or transfer tax "
              f"the model does not know. Excluded; check by hand.")


# ── Live loop ───────────────────────────────────────────────────────────────

async def run_arb_scout() -> None:
    """Background task: replay each watched token's new transactions every ARB_TICK_SECONDS. Never trades."""
    from bot import health, state
    if not cfg.ARB_ENABLED:
        state.log("INFO", "Arb scout off (ARB_ENABLED=false)")
        return
    latency = int(cfg.ARB_OUR_LATENCY_SLOTS)
    trackers: dict[str, GapTracker] = {}
    state.log("INFO", f"Arb scout started — latency assumption {latency} slots, tip {cfg.ARB_TIP_SOL} SOL")
    async with httpx.AsyncClient(timeout=20.0) as client:
        while True:
            try:
                with _conn() as c:
                    watch = [dict(r) for r in c.execute("SELECT * FROM arb_watch")]
                saved = 0
                for w in watch:
                    t = trackers.setdefault(w["mint"], GapTracker(w["mint"]))
                    before = len(t.closed)
                    newest, _ = await replay(client, t, until=w["cursor_sig"], max_tx=300)
                    saved += save_episodes(t.closed[before:], latency)
                    with _conn() as c:
                        c.execute("UPDATE arb_watch SET cursor_sig=? WHERE mint=?", (newest, w["mint"]))
                if saved:
                    state.log("INFO", f"Arb scout: {saved} gap episodes recorded")
                health.beat("arb", f"tokens={len(watch)}")
            except Exception as e:
                state.log("WARN", f"Arb scout error: {e}")
                health.note("arb", f"error: {str(e)[:120]}")
            await asyncio.sleep(float(cfg.ARB_TICK_SECONDS))


# ── CLI: maineiac arb ... ───────────────────────────────────────────────────

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="maineiac arb", description="Arb scout: measure backrun gaps (never trades)")
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("scan", help="replay a token's recent history and report its gaps")
    p.add_argument("mints", nargs="+"); p.add_argument("--tx", type=int, default=1000)
    p.add_argument("--latency", type=int, default=None, help="slots our bot needs to land (default ARB_OUR_LATENCY_SLOTS)")
    p.add_argument("--save", action="store_true", help="also store the episodes")
    p = sub.add_parser("add", help="watch a token live"); p.add_argument("mint"); p.add_argument("label", nargs="?", default="")
    p = sub.add_parser("remove", help="stop watching a token"); p.add_argument("mint")
    sub.add_parser("list", help="watched tokens")
    sub.add_parser("watch", help="run the live scout in the foreground")
    p = sub.add_parser("report", help="summary of stored episodes"); p.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    latency = int(getattr(args, "latency", None) or cfg.ARB_OUR_LATENCY_SLOTS)

    if args.cmd == "scan":
        async def _scan():
            async with httpx.AsyncClient(timeout=30.0) as client:
                for m in args.mints:
                    t = GapTracker(m)
                    try:
                        _, truncated = await replay(client, t, max_tx=args.tx)
                    except Exception as e:
                        print(f"{m[:8]}…  could not read: {type(e).__name__}: {e}"[:200]); continue
                    rows = [e.row(latency) for e in t.episodes()]
                    print_summary(m, summarize(rows, latency), t.txs, len(t.pools))
                    if truncated:
                        print(f"  (read the newest {args.tx} transactions; raise --tx for more history)")
                    if args.save:
                        save_episodes(t.episodes(), latency)
        asyncio.run(_scan()); return 0
    if args.cmd == "add":
        with _conn() as c:
            c.execute("INSERT OR REPLACE INTO arb_watch(mint, label, added_at) VALUES(?,?,?)", (args.mint, args.label, time.time()))
        print(f"watching {args.label or args.mint}"); return 0
    if args.cmd == "remove":
        with _conn() as c:
            print("removed" if c.execute("DELETE FROM arb_watch WHERE mint=?", (args.mint,)).rowcount else "not watched")
        return 0
    if args.cmd == "list":
        with _conn() as c:
            for r in c.execute("SELECT mint, label FROM arb_watch"):
                print(f"{r['mint']}  {r['label']}")
        return 0
    if args.cmd == "watch":
        cfg.ARB_ENABLED = True
        try:
            asyncio.run(run_arb_scout())
        except KeyboardInterrupt:
            pass
        return 0
    if args.cmd == "report":
        with _conn() as c:
            rows = [dict(r) for r in c.execute("SELECT * FROM arb_episodes")]
        by: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            by.setdefault(r["mint"], []).append(r)
        out = {m: summarize(rs, latency) for m, rs in by.items()}
        if args.json:
            print(json.dumps(out, indent=2))
        else:
            if not out:
                print("no episodes stored yet: try `maineiac arb scan <mint> --save` or `maineiac arb watch`")
            for m, s in out.items():
                print_summary(m, s, 0, 2)
        return 0
    ap.print_help()
    return 0
