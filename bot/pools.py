"""
pools.py — what a graduate is worth after it leaves the curve.

A token that fills its bonding curve migrates to a PumpSwap pool, and the curve
account is wiped the moment it does. The journal scores that moment at the
final curve price and then loses sight of the token, which is the wrong place
to stop looking: the only tokens that ever pay are graduates, and whether the
tail is worth anything depends entirely on what happens next. The first two
pools read by hand were at 5.9x and 104x their graduation price.

So: for every ordinary curve seen complete, derive its pool, and read the
pool's reserves at fixed ages after graduation (POOL_CHECKPOINTS_SECONDS,
default 5m, 15m, 1h, 4h, 24h). One row each in `graduation_path`.

Pool derivation, verified on-chain 2026-09-12: the pump program creates the
pool under authority PDA ["pool-authority", mint], and PumpSwap keys the pool
as ["pool", index u16 = 0, that authority, base mint, quote mint (WSOL)].
Pool account layout (301 bytes, discriminator f19a6d0411b16dbc): base_mint at
43, quote_mint at 75, base and quote token accounts at 139 and 171, an i128
"virtual quote" at 245 that PumpSwap added in 2026-07. Price here is the real
reserves only, quote/base; the virtual figure is stored beside it so the
question of whether it belongs in the price can be settled later without a
re-collection. Graduates that are not on an ordinary SOL curve are not
followed: a Mayhem or non-SOL pool is a different market again.
"""

from __future__ import annotations

import asyncio
import base64
import struct
from typing import Any

import httpx
from solders.pubkey import Pubkey

from bot import config as cfg
from bot import database as db
from bot import journal

PUMP_AMM = "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA"
WSOL = "So11111111111111111111111111111111111111112"
POOL_DISCRIMINATOR = bytes.fromhex("f19a6d0411b16dbc")
POOL_MIN_LEN = 261
TOKEN_ACCOUNT_AMOUNT_OFFSET = 64   # SPL token account: mint 0..32, owner 32..64, amount u64


def checkpoints() -> list[int]:
    raw = getattr(cfg, "POOL_CHECKPOINTS_SECONDS", "300,900,3600,14400,86400")
    out = sorted({int(float(p)) for p in str(raw).split(",") if p.strip() and int(float(p)) > 0})
    return out or [300, 900, 3600, 14400, 86400]


def pool_address(mint: str) -> str | None:
    """The PumpSwap pool a pump.fun graduate migrates into. None if the mint is not a pubkey."""
    try:
        m = Pubkey.from_string(mint)
        authority, _ = Pubkey.find_program_address([b"pool-authority", bytes(m)], Pubkey.from_string(journal.PUMP_PROGRAM))
        pool, _ = Pubkey.find_program_address(
            [b"pool", (0).to_bytes(2, "little"), bytes(authority), bytes(m), bytes(Pubkey.from_string(WSOL))],
            Pubkey.from_string(PUMP_AMM),
        )
        return str(pool)
    except Exception:
        return None


def decode_pool(data_b64: str) -> dict[str, Any]:
    raw = base64.b64decode(data_b64)
    if len(raw) < POOL_MIN_LEN:
        raise ValueError(f"pool account too short: {len(raw)} bytes")
    if raw[:8] != POOL_DISCRIMINATOR:
        raise ValueError(f"not a PumpSwap pool: discriminator {raw[:8].hex()}")
    key = lambda off: str(Pubkey.from_bytes(raw[off:off + 32]))  # noqa: E731
    return {
        "base_mint": key(43), "quote_mint": key(75),
        "base_token_account": key(139), "quote_token_account": key(171),
        "virtual_quote_lamports": int.from_bytes(raw[245:261], "little", signed=True),
    }


def token_amount(data_b64: str) -> int:
    raw = base64.b64decode(data_b64)
    if len(raw) < TOKEN_ACCOUNT_AMOUNT_OFFSET + 8:
        raise ValueError(f"token account too short: {len(raw)} bytes")
    return struct.unpack_from("<Q", raw, TOKEN_ACCOUNT_AMOUNT_OFFSET)[0]


async def pool_tick(client: httpx.AsyncClient | None = None) -> dict[str, int]:
    """One pass: read the pools whose checkpoints are due, write points, retire finished."""
    stats = {"due": 0, "written": 0, "finished": 0, "errors": 0}
    candidates = db.get_open_pool_candidates(limit=int(getattr(cfg, "POOL_LOG_MAX_OPEN", 2000)))
    work, finished = journal.due_work(candidates, cps=checkpoints(),
                                      grace=int(getattr(cfg, "POOL_GRACE_SECONDS", 300)),
                                      at_field="graduated_at")
    stats["due"] = len(work)
    if work:
        observed_at = journal._iso()
        mints = list(dict.fromkeys(c["mint"] for c, _ in work))
        pools = {m: pool_address(m) for m in mints}
        rows: list[dict[str, Any]] = []
        try:
            pool_accts = await journal.fetch_accounts([pools[m] or "" for m in mints], client=client)
            decoded: dict[str, dict[str, Any] | str] = {}
            for m, acct in zip(mints, pool_accts):
                if not (acct and acct.get("data")):
                    decoded[m] = "missing"; continue
                try:
                    decoded[m] = decode_pool(acct["data"][0])
                except Exception as e:
                    decoded[m] = f"error: {str(e)[:150]}"
            vaults = [d[k] for d in decoded.values() if isinstance(d, dict) for k in ("base_token_account", "quote_token_account")]
            amounts: dict[str, int | str] = {}
            for k, acct in zip(vaults, await journal.fetch_accounts(vaults, client=client) if vaults else []):
                try:
                    amounts[k] = token_amount(acct["data"][0]) if acct and acct.get("data") else "missing"
                except Exception as e:
                    amounts[k] = f"error: {str(e)[:150]}"
        except Exception as e:
            stats["errors"] += 1
            journal.emit("pool_fetch_error", err=str(e), n=len(mints))
            return stats
        for c, cp in work:
            row: dict[str, Any] = {"decision_id": c["decision_id"], "checkpoint_s": cp, "observed_at": observed_at,
                                   "status": "missing", "base_raw": None, "quote_lamports": None,
                                   "virtual_quote_lamports": None, "price_sol_per_token": None, "error": ""}
            d = decoded.get(c["mint"], "missing")
            if isinstance(d, str):
                if d != "missing":
                    row["status"], row["error"] = "error", d
            else:
                base, quote = amounts.get(d["base_token_account"]), amounts.get(d["quote_token_account"])
                if isinstance(base, int) and isinstance(quote, int):
                    row.update({"status": "ok", "base_raw": base, "quote_lamports": quote,
                                "virtual_quote_lamports": d["virtual_quote_lamports"],
                                "price_sol_per_token": (quote / 1e9) / (base / 10**journal.TOKEN_DECIMALS) if base else None})
                else:
                    bad = base if not isinstance(base, int) else quote
                    if bad != "missing":
                        row["status"], row["error"] = "error", str(bad)
            rows.append(row)
        try:
            await asyncio.to_thread(db.insert_pool_points, rows)
            stats["written"] += len(rows)
        except Exception as e:
            stats["errors"] += 1
            journal.emit("pool_insert_error", err=f"{type(e).__name__}: {e}"[:200], n=len(rows))
    if finished:
        await asyncio.to_thread(db.mark_pool_done, finished)
        stats["finished"] = len(finished)
    return stats


async def run_pool_logger():
    """Background task: tick every POOL_TICK_SECONDS. Never crashes the bot."""
    from bot import health, state
    tick = max(5, int(getattr(cfg, "POOL_TICK_SECONDS", 15)))
    # Off the loop: this scans every ordinary decision once, about a minute on
    # a week of data, and blocked startup (and the port) the first time it ran.
    tagged = await asyncio.to_thread(db.tag_recent_graduations, checkpoints()[-1])
    state.log("INFO", f"Pool logger started — graduates read at {checkpoints()} s after graduation, "
                      f"tick {tick}s; {tagged} recent graduates picked up")
    async with httpx.AsyncClient(timeout=10.0) as client:
        while True:
            try:
                st = await pool_tick(client=client)
                if st["errors"]:
                    state.log("WARN", f"Pool tick: {st}")
                health.beat("pools", f"due={st['due']} written={st['written']}")
            except Exception as e:
                state.log("WARN", f"Pool logger error: {e}")
                health.note("pools", f"error: {str(e)[:120]}")
            await asyncio.sleep(tick)
