"""
journal.py — Decision record and forward price path (the instrument)

Two questions this module exists to answer, weeks from now, with zero SOL spent:

  1. "What did the bot see at 2:13am, what did it decide, and why?"
     → one `decisions` row per candidate (bought or not) with the raw PumpPortal
       fields, the score arithmetic, the gate, and the decision; plus a JSON-lines
       event stream at data/journal/events.jsonl carrying the same decision_id
       through buy, sell, and stranded events.

  2. "What happened to the price of every launch we saw, whether or not we bought?"
     → `candidate_path`: the bonding-curve reserves at +30s, +1m, +5m, +15m, +60m
       (PATH_CHECKPOINTS_SECONDS), read straight from the curve account with one
       getMultipleAccounts call per tick. Checkpoint 0 is the WebSocket message
       itself. This turns every launch into a labelled example, so any entry or
       exit rule can be evaluated against the base rate without trading it.

Nothing here changes a trading decision. It only records.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import struct
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import base58
import httpx
from solders.pubkey import Pubkey

from bot import config as cfg
from bot import database as db
from bot import protocol_watch

# ── Config (read lazily so tests can monkeypatch bot.config) ───────────────

def _enabled() -> bool:
    return bool(getattr(cfg, "JOURNAL_ENABLED", True))


def checkpoints() -> list[int]:
    raw = getattr(cfg, "PATH_CHECKPOINTS_SECONDS", "30,60,300,900,3600")
    out = []
    for part in str(raw).split(","):
        part = part.strip()
        if part:
            try:
                v = int(float(part))
                if v > 0:
                    out.append(v)
            except ValueError:
                pass
    return sorted(set(out)) or [30, 60, 300, 900, 3600]


def _sample_rate() -> float:
    try:
        return max(0.0, min(1.0, float(getattr(cfg, "PATH_LOG_SAMPLE_RATE", 1.0))))
    except (TypeError, ValueError):
        return 1.0


def journal_dir() -> Path:
    return Path(getattr(cfg, "JOURNAL_DIR", "") or (Path(db.DB_DIR) / "journal"))


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _iso(dt: datetime | None = None) -> str:
    return (dt or _utcnow()).isoformat()


def new_decision_id() -> str:
    return uuid.uuid4().hex


# ── JSON-lines event stream ─────────────────────────────────────────────────

def emit(kind: str, **fields: Any) -> None:
    """Append one event to data/journal/events.jsonl. Never raises."""
    if not _enabled():
        return
    try:
        d = journal_dir()
        d.mkdir(parents=True, exist_ok=True)
        rec = {"ts": _iso(), "kind": kind}
        rec.update({k: v for k, v in fields.items() if v is not None})
        with (d / "events.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, default=str, separators=(",", ":")) + "\n")
    except Exception:
        pass


# ── Candidate decision record ───────────────────────────────────────────────

_RAW_KEYS = {
    "signature": "signature",
    "traderPublicKey": "trader_public_key",
    "bondingCurveKey": "bonding_curve",
    "pool": "pool",
    "uri": "uri",
}
_RAW_NUM = {
    "initialBuy": "initial_buy",
    "solAmount": "sol_amount",
    "vSolInBondingCurve": "v_sol",
    "vTokensInBondingCurve": "v_tokens",
    "marketCapSol": "market_cap_sol",
}
PUMP_INITIAL_VIRTUAL_TOKENS = 1_073_000_000.0  # pump.fun initial virtual token reserves (whole tokens)


def _num(v) -> float | None:
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


def record_candidate(
    token: dict,
    *,
    decision: str,
    block_reason: str = "",
    gate: float | int | None = None,
    raw: dict | None = None,
) -> str:
    """
    Persist a decision row for a candidate at the moment it is scored. Returns
    the decision_id (also written onto token["decision_id"]). Never raises.

    decision ∈ SNIPE | SKIP_BELOW_GATE | SKIP_AUTO_OFF | SKIP_PAUSED |
               SKIP_COOLDOWN | SKIP_GOVERNOR | SKIP_NO_CALLBACK
    """
    decision_id = token.get("decision_id") or new_decision_id()
    token["decision_id"] = decision_id
    if not _enabled():
        return decision_id
    try:
        raw = raw or {}
        row: dict[str, Any] = {
            "decision_id": decision_id,
            "seen_at": _iso(),
            "source": str(token.get("source") or ""),
            "mint": str(token.get("address") or raw.get("mint") or ""),
            "symbol": str(token.get("symbol") or "")[:32],
            "name": str(token.get("name") or "")[:128],
            "mode": "paper" if cfg.is_paper_mode() else "live",
            "filter_score": _num(token.get("filter_score")) or 0.0,
            "score": _num(token.get("score")) or 0.0,
            "gate": _num(gate) or 0.0,
            "reasons": json.dumps(list(token.get("score_reasons") or []), default=str),
            "decision": decision,
            "block_reason": block_reason or "",
            "result": "",
            "position_opened": 0,
            "alpha_score": _num(token.get("alpha_score")),
        }
        for k, col in _RAW_KEYS.items():
            row[col] = str(raw.get(k) or "")[:256]
        for k, col in _RAW_NUM.items():
            row[col] = _num(raw.get(k))
        # The feed started carrying the Mayhem flag on 2026-09-13; kept as sent,
        # beside the flag read from the curve, so the two can be compared.
        row["feed_mayhem"] = None if raw.get("is_mayhem_mode") is None else int(bool(raw["is_mayhem_mode"]))
        # The feed's bondingCurveKey is wrong for about 12% of pump launches, so
        # derive the curve from the mint and keep what the feed sent beside it.
        row["feed_curve_key"] = row["bonding_curve"]
        if row["pool"] == "pump" and row["mint"]:
            derived = curve_address(row["mint"])
            protocol_watch.watch.observe_curve_key(row["feed_curve_key"], derived)
            if derived:
                row["bonding_curve"] = derived
        v_sol, v_tok, sol_amt = row.get("v_sol"), row.get("v_tokens"), row.get("sol_amount")
        row["dev_buy_pct_of_curve"] = (sol_amt / v_sol * 100.0) if (sol_amt and v_sol) else None
        row["curve_pct_est"] = (
            max(0.0, min(100.0, (1.0 - v_tok / PUMP_INITIAL_VIRTUAL_TOKENS) * 100.0)) if v_tok else None
        )
        # Track the forward path for sniped candidates always, others by sample rate
        import random
        row["track_path"] = 1 if (decision == "SNIPE" or random.random() < _sample_rate()) else 0
        row["path_done"] = 0 if row["bonding_curve"] else 1
        db.insert_decision(row)

        # Checkpoint 0 from the message itself (SOL and whole tokens → lamports / raw)
        if row["track_path"] and v_sol is not None and v_tok:
            price = (v_sol) / (v_tok) if v_tok else None  # SOL per whole token
            db.insert_path_point({
                "decision_id": decision_id,
                "checkpoint_s": 0,
                "observed_at": row["seen_at"],
                "status": "ok",
                "v_sol_lamports": int(v_sol * 1e9),
                "v_tokens_raw": int(v_tok * 1e6),
                "real_sol_lamports": None,
                "real_tokens_raw": None,
                "price_sol_per_token": price,
                "mcap_sol": row.get("market_cap_sol"),
                "complete": 0,
                "error": "",
            })
        emit("candidate", decision_id=decision_id, mint=row["mint"], symbol=row["symbol"],
             source=row["source"], score=row["score"], filter_score=row["filter_score"],
             gate=row["gate"], decision=decision, block_reason=block_reason or None,
             v_sol=v_sol, dev_buy_pct=row["dev_buy_pct_of_curve"])
    except Exception as e:  # journaling must never break the scanner
        emit("journal_error", where="record_candidate", err=str(e))
    return decision_id


def record_result(decision_id: str | None, result: str, position_opened: bool | None = None, **fields) -> None:
    """Attach the outcome of a snipe attempt to its decision row + event stream."""
    if not decision_id or not _enabled():
        return
    try:
        db.update_decision_result(decision_id, result, position_opened)
    except Exception:
        pass
    emit("snipe_result", decision_id=decision_id, result=result, position_opened=position_opened, **fields)


# ── Bonding-curve account decoding ──────────────────────────────────────────

# Pump program BondingCurve account, per the public IDL (idl/pump.json):
#   8-byte discriminator, then virtual_token_reserves u64, virtual_quote_reserves
#   u64, real_token_reserves u64, real_quote_reserves u64, token_total_supply u64,
#   complete bool @48, creator pubkey @49, is_mayhem_mode bool @81,
#   is_cashback_coin bool @82, quote_mint pubkey @83..115.
# "quote" was called "sol" until 2026-05-15, and the field names here still are:
# for a SOL curve they are lamports. For any other quote_mint they are raw units
# of that asset, so the account holds no SOL price at all. All-zero = SOL.
# Account lengths seen in the wild: 115, 124, 150, 151 — length says nothing
# about the kind, so only the discriminator identifies a curve.
PUMP_PROGRAM = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
BONDING_CURVE_DISCRIMINATOR = bytes.fromhex("17b7f83760d8ac60")
BONDING_CURVE_MIN_LEN = 115
TOKEN_DECIMALS = 6
CURVE_MAYHEM_OFFSET = 81
CURVE_CASHBACK_OFFSET = 82
CURVE_QUOTE_MINT_OFFSET = 83
QUOTE_SOL = db.QUOTE_SOL
# A graduating SOL curve is zeroed on completion, so its last on-curve price is
# not readable afterwards: it is fixed at 115.005 virtual SOL over the 279.9M
# virtual tokens that remain (30 SOL initial + 85.005 SOL raised). Without this
# a graduation reads as "no price" and the token silently leaves every outcome
# rate — which understated the ordinary +1h >=2.35x rate by about 4.5x.
# Mayhem and non-SOL curves start from different reserves, so it is SOL-only.
GRADUATION_PRICE_SOL_PER_TOKEN = 115.005 / 279_900_000
# SQLite stores signed 64-bit integers; a reserve above this (nothing real, but
# an account that is not a curve could decode to one) would fail the insert.
SQLITE_MAX_INT = 2**63 - 1


def curve_address(mint: str) -> str | None:
    """
    The token's bonding-curve account, derived from the mint. PumpPortal sends
    the Mayhem program's sol-vault instead of the curve for about 12% of
    launches, so the mint is the only input worth trusting. None if the mint is
    not a pubkey (the feed also puts quote mints in that field).
    """
    try:
        pda, _bump = Pubkey.find_program_address(
            [b"bonding-curve", bytes(Pubkey.from_string(mint))], Pubkey.from_string(PUMP_PROGRAM)
        )
        return str(pda)
    except Exception:
        return None


def decode_bonding_curve(data_b64: str) -> dict[str, Any]:
    raw = base64.b64decode(data_b64)
    if len(raw) < BONDING_CURVE_MIN_LEN:
        raise ValueError(f"bonding curve account too short: {len(raw)} bytes")
    if raw[:8] != BONDING_CURVE_DISCRIMINATOR:
        raise ValueError(f"not a bonding curve account: discriminator {raw[:8].hex()}")
    v_tok, v_sol, r_tok, r_sol, supply = struct.unpack_from("<QQQQQ", raw, 8)
    complete = bool(raw[48])
    is_mayhem = bool(raw[CURVE_MAYHEM_OFFSET])
    is_cashback = bool(raw[CURVE_CASHBACK_OFFSET])
    q = raw[CURVE_QUOTE_MINT_OFFSET:CURVE_QUOTE_MINT_OFFSET + 32]
    quote_mint = QUOTE_SOL if q == bytes(32) else base58.b58encode(q).decode()
    sol_quoted = quote_mint == QUOTE_SOL
    price = (v_sol / 1e9) / (v_tok / 10**TOKEN_DECIMALS) if (v_tok > 0 and sol_quoted) else None
    if complete and sol_quoted and not is_mayhem:
        price = GRADUATION_PRICE_SOL_PER_TOKEN
    mcap = price * (supply / 10**TOKEN_DECIMALS) if (price is not None and supply) else None
    return {
        "v_tokens_raw": v_tok,
        "v_sol_lamports": v_sol,
        "real_tokens_raw": r_tok,
        "real_sol_lamports": r_sol,
        "token_total_supply_raw": supply,
        "complete": complete,
        "price_sol_per_token": price,
        "mcap_sol": mcap,
        "is_mayhem": is_mayhem,
        "is_cashback": is_cashback,
        "quote_mint": quote_mint,
    }


class RpcRateLimited(RuntimeError):
    """The RPC answered 429. Distinguished so the caller can back off rather
    than retry at full rate, which is what turned one throttled request into a
    nine-hour outage: every tick re-sent the same ~420 keys and was rejected."""


async def fetch_accounts(keys: list[str], client: httpx.AsyncClient | None = None,
                         data_slice: tuple[int, int] | None = None) -> list[dict | None]:
    """
    getMultipleAccounts (base64) via plain JSON-RPC. Returns one entry per key
    (None if missing). data_slice=(offset, length) fetches only that part of
    each account's data.
    """
    if not keys:
        return []
    own = client is None
    client = client or httpx.AsyncClient(timeout=10.0)
    opts: dict[str, Any] = {"encoding": "base64", "commitment": "confirmed"}
    if data_slice:
        opts["dataSlice"] = {"offset": data_slice[0], "length": data_slice[1]}
    try:
        out: list[dict | None] = []
        for i in range(0, len(keys), 100):  # RPC limit per call
            chunk = keys[i:i + 100]
            resp = await client.post(cfg.RPC_URL, json={
                "jsonrpc": "2.0", "id": 1, "method": "getMultipleAccounts",
                "params": [chunk, opts],
            })
            # Not raise_for_status(): httpx puts the full URL, API key and all,
            # into the message, and this exception is written to events.jsonl
            # and surfaced at GET /logs and GET /health.
            if resp.status_code >= 400:
                msg = f"rpc HTTP {resp.status_code} from {cfg.redact_url(cfg.RPC_URL)}"
                if resp.status_code == 429:
                    raise RpcRateLimited(msg)
                raise RuntimeError(msg)
            body = resp.json()
            if "error" in body:
                raise RuntimeError(f"rpc error: {body['error']}")
            values = (body.get("result") or {}).get("value") or [None] * len(chunk)
            out.extend(values)
        return out
    finally:
        if own:
            await client.aclose()


# ── Path scheduler ──────────────────────────────────────────────────────────

def due_work(candidates: list[dict], now: datetime | None = None, *, cps: list[int] | None = None,
             grace: int | None = None, at_field: str = "seen_at") -> tuple[list[tuple[dict, int]], list[str]]:
    """
    Given open candidates (with at_field, done_checkpoints), return
    (work, finished) where work = [(candidate, checkpoint_s)] for checkpoints
    that are due and unrecorded, and finished = decision_ids with nothing left.
    A checkpoint missed by more than the grace is skipped, not back-filled, so
    the observation time stays honest. Defaults are the curve schedule;
    bot.pools passes its own, clocked from graduation instead of launch.
    """
    now = now or _utcnow()
    cps = cps or checkpoints()
    grace = int(getattr(cfg, "PATH_GRACE_SECONDS", 120)) if grace is None else grace
    work: list[tuple[dict, int]] = []
    finished: list[str] = []
    for c in candidates:
        try:
            seen = datetime.fromisoformat(str(c[at_field]).replace("Z", "+00:00").replace("+00:00", ""))
        except Exception:
            finished.append(c["decision_id"]); continue
        age = (now - seen).total_seconds()
        done = set(c.get("done_checkpoints") or [])
        remaining = [cp for cp in cps if cp not in done]
        if not remaining:
            finished.append(c["decision_id"]); continue
        for cp in remaining:
            if cp <= age <= cp + grace:
                work.append((c, cp))
        if age > cps[-1] + grace:
            finished.append(c["decision_id"])  # last checkpoint passed (recorded or missed)
    return work, finished


async def path_tick(client: httpx.AsyncClient | None = None) -> dict[str, int]:
    """One scheduler pass: fetch due curve accounts, write points, retire finished."""
    stats = {"due": 0, "written": 0, "finished": 0, "errors": 0}
    candidates = db.get_open_path_candidates(limit=int(getattr(cfg, "PATH_LOG_MAX_OPEN", 2000)))
    work, finished = due_work(candidates)
    stats["due"] = len(work)
    if work:
        keys = [c["bonding_curve"] for c, _ in work]
        observed_at = _iso()
        try:
            accounts = await fetch_accounts(keys, client=client)
        except Exception as e:
            stats["errors"] += 1
            emit("path_fetch_error", err=str(e), n=len(keys))
            accounts = None
        if accounts is not None:
            kinds: dict[str, tuple[str, bool | None]] = {}
            graduated: list[tuple[str, str]] = []
            early: list[str] = []
            early_ratio = float(getattr(cfg, "EARLY_TRADES_MIN_RATIO", 1.5))
            early_cps = {int(x) for x in str(getattr(cfg, "EARLY_TRADES_AT_CHECKPOINTS", "30,45,60")).split(",") if x.strip()}
            rows: list[dict[str, Any]] = []
            for (c, cp), acct in zip(work, accounts):
                row: dict[str, Any] = {
                    "decision_id": c["decision_id"], "checkpoint_s": cp, "observed_at": observed_at,
                    "status": "missing", "v_sol_lamports": None, "v_tokens_raw": None,
                    "real_sol_lamports": None, "real_tokens_raw": None,
                    "price_sol_per_token": None, "mcap_sol": None, "complete": 0, "error": "",
                }
                if acct and acct.get("data"):
                    try:
                        owner = acct.get("owner")
                        if owner is not None and owner != PUMP_PROGRAM:
                            raise ValueError(f"account not owned by the pump program: {owner}")
                        protocol_watch.watch.observe_account(base64.b64decode(acct["data"][0]))
                        dec = decode_bonding_curve(acct["data"][0])
                        protocol_watch.watch.observe_reserves(dec)
                        if max(dec["v_sol_lamports"], dec["v_tokens_raw"],
                               dec["real_sol_lamports"], dec["real_tokens_raw"]) > SQLITE_MAX_INT:
                            raise ValueError("reserve exceeds a signed 64-bit integer")
                        row.update({
                            "status": "complete" if dec["complete"] else "ok",
                            "v_sol_lamports": dec["v_sol_lamports"], "v_tokens_raw": dec["v_tokens_raw"],
                            "real_sol_lamports": dec["real_sol_lamports"], "real_tokens_raw": dec["real_tokens_raw"],
                            "price_sol_per_token": dec["price_sol_per_token"], "mcap_sol": dec["mcap_sol"],
                            "complete": 1 if dec["complete"] else 0,
                        })
                        # Quote mint and Mayhem flag are fixed at creation: record them once.
                        if c.get("curve_quote") is None and dec["quote_mint"] is not None:
                            kinds[c["decision_id"]] = (dec["quote_mint"], dec["is_mayhem"])
                        # An ordinary curve that completed has a PumpSwap pool now;
                        # bot.pools follows it from here (see mark_graduated).
                        if dec["complete"] and dec["quote_mint"] == QUOTE_SOL and not dec["is_mayhem"]:
                            graduated.append((observed_at, c["decision_id"]))
                        # An ordinary launch already well up in its first minute: the
                        # cohort that holds most eventual graduates and seven times as
                        # many dumps. bot.early_trades reads who was buying.
                        if (cp in early_cps and c.get("early_trades") is None and early_ratio > 0
                                and dec["price_sol_per_token"] and c.get("launch_price")
                                and dec["quote_mint"] == QUOTE_SOL and not dec["is_mayhem"]
                                and dec["price_sol_per_token"] / c["launch_price"] >= early_ratio):
                            early.append(c["decision_id"])
                    except Exception as e:
                        row["status"] = "error"; row["error"] = str(e)[:200]
                rows.append(row)
            # One transaction, off the event loop. A connection per row on the
            # loop was what a tick used to cost, and the feed stalled under it.
            try:
                await asyncio.to_thread(db.insert_path_points, rows)
                stats["written"] += len(rows)
            except Exception as e:
                stats["errors"] += 1
                emit("path_insert_error", err=f"{type(e).__name__}: {e}"[:200], n=len(rows))
            if kinds:
                try:
                    await asyncio.to_thread(db.set_curve_kinds, kinds)
                except Exception as e:
                    stats["errors"] += 1
                    emit("path_tag_error", err=f"{type(e).__name__}: {e}"[:200], n=len(kinds))
            if graduated:
                try:
                    await asyncio.to_thread(db.mark_graduated, graduated)
                except Exception as e:
                    stats["errors"] += 1
                    emit("path_graduation_error", err=f"{type(e).__name__}: {e}"[:200], n=len(graduated))
            if early:
                try:
                    await asyncio.to_thread(db.mark_early_trades_due, early)
                except Exception as e:
                    stats["errors"] += 1
                    emit("path_early_mark_error", err=f"{type(e).__name__}: {e}"[:200], n=len(early))
    if finished:
        db.mark_path_done(finished)
        stats["finished"] = len(finished)
    return stats


def tick_alive(st: dict[str, int]) -> bool:
    """
    Did this tick prove the journal is doing its job? Yes if it wrote points,
    or had none due. A tick with work that wrote nothing is the failure the
    watchdog exists for. Any other error in a tick that still wrote is logged,
    not treated as a stall: that treatment produced a CRITICAL alert every time
    one row out of a dozen failed.
    """
    return st["written"] > 0 or st["due"] == 0


def backoff_delay(fails: int, tick: float, ceiling: float) -> float:
    """
    Seconds to wait before the next tick. Normal cadence while healthy, then
    doubling from there to `ceiling`. A throttled RPC answers 429 to every
    request it refuses, so retrying at full rate both fails and keeps the
    limiter saturated; nine hours of that cost ~33,500 rejected requests and
    recovered nothing.
    """
    if fails <= 0:
        return float(tick)
    return float(min(ceiling, tick * (2 ** min(fails, 16))))


async def run_path_logger():
    """Background task: tick every PATH_TICK_SECONDS. Never crashes the bot."""
    from bot import state
    from bot import health
    if not _enabled():
        state.log("INFO", "Journal disabled (JOURNAL_ENABLED=false)")
        return
    tick = max(2, int(getattr(cfg, "PATH_TICK_SECONDS", 5)))
    state.log("INFO", f"Journal path logger started — checkpoints {checkpoints()} s, tick {tick}s, "
                      f"events at {journal_dir() / 'events.jsonl'}")
    ceiling = max(tick, int(getattr(cfg, "PATH_BACKOFF_MAX_SECONDS", 300)))
    fails = 0
    async with httpx.AsyncClient(timeout=10.0) as client:
        while True:
            try:
                st = await path_tick(client=client)
                if st["errors"]:
                    state.log("WARN", f"Journal path tick: {st}")
                if tick_alive(st):
                    if fails:
                        state.log("INFO", f"Journal path logger recovered after {fails} failed tick(s)")
                    fails = 0
                    health.beat("journal", f"due={st['due']} written={st['written']}")
                else:
                    # Had work, wrote nothing — almost always a dead or throttled
                    # RPC. Deliberately not a beat: a journal that cannot read
                    # the chain must surface as stale.
                    fails += 1
                    health.note("journal", f"tick wrote nothing: {st}")
            except Exception as e:
                fails += 1
                state.log("WARN", f"Journal path logger error: {e}")
                health.note("journal", f"error: {str(e)[:120]}")
            delay = backoff_delay(fails, tick, ceiling)
            if fails == 1 or (fails > 1 and delay >= ceiling and backoff_delay(fails - 1, tick, ceiling) < ceiling):
                # Once on the way down and once on hitting the floor. Retrying a
                # throttled RPC every tick is what keeps it throttled.
                state.log("WARN", f"Journal path logger backing off to {delay:.0f}s after {fails} failed tick(s)")
            await asyncio.sleep(delay)


# ── Summary (the first analysis: unconditional path distribution) ───────────

RATIO_BUCKETS = (("ge_1_5x", 1.5), ("ge_2x", 2.0), ("ge_2_35x", 2.35))
DRAWDOWN_BUCKETS = (("le_0_824x", 0.824), ("le_0_5x", 0.5), ("le_0_2x", 0.2))


# The kinds of bonding curve a pump.fun token can trade on, read from its curve
# account (see decode_bonding_curve). Only "sol" is the ordinary market.
CURVE_KINDS = ("sol", "mayhem", "other_quote", "unknown")


def curve_kind(quote_mint: str | None, is_mayhem: int | bool | None) -> str:
    """
    "sol": an ordinary SOL-quoted curve, the only ordinary market. "mayhem":
    SOL-quoted with Mayhem mode on, so an AI agent trades the token for its
    first 24 hours; those curves hold almost no real SOL, so their prices are
    quoted but not realisable. "other_quote": priced in another asset, whose
    reserves hold no SOL price. "unknown": the curve has not been read yet, so
    the kind is not known — counted apart rather than folded into "sol", because
    most untagged rows turned out to be Mayhem launches hiding behind the feed's
    placeholder key. Mirrors database.CURVE_KIND_SQL.
    """
    if quote_mint is None:
        return "unknown"
    if quote_mint != QUOTE_SOL:
        return "other_quote"
    return "mayhem" if is_mayhem else "sol"


def is_instant_graduation(cps: dict[int, dict]) -> bool:
    """
    True when the curve had already graduated at its first reading. About 1,240
    of these exist: a dev buy large enough to complete the curve in the create
    transaction. They are not launches anyone could have traded, so they are
    counted apart from the outcome rates.
    """
    after_launch = sorted(cp for cp in cps if cp > 0)
    return bool(after_launch) and cps[after_launch[0]].get("status") == "complete"


def summarize(since_hours: float | None = None) -> dict[str, Any]:
    """
    For every candidate with a checkpoint-0 price, the ratio price(t)/price(0)
    at each later checkpoint, bucketed. 2.35x and 0.824x are the mid-price
    moves the current TP/SL actually require after the 15% slippage haircut
    (see review/agents/03-quant.md F2). Also counts of decisions by kind.

    by_checkpoint covers ordinary SOL curves only. Mayhem-mode curves are
    reported beside it, and curves quoted in another asset are left out.
    """
    since = _iso(_utcnow() - timedelta(hours=since_hours)) if since_hours else None
    # Every row, not the 20k newest: the default limit silently cut the summary
    # down to the last couple of hours.
    rows = db.get_path_matrix(since=since, limit=10_000_000)
    by_kind: dict[str, dict[str, dict[int, dict]]] = {k: {} for k in CURVE_KINDS}
    for r in rows:
        kind = curve_kind(r.get("curve_quote"), r.get("curve_mayhem"))
        by_kind[kind].setdefault(r["decision_id"], {})[int(r["checkpoint_s"])] = r
    instant = {k: {d: cps for d, cps in by_id.items() if is_instant_graduation(cps)}
               for k, by_id in by_kind.items()}
    for k, by_id in by_kind.items():
        for did in instant[k]:
            by_id.pop(did, None)

    def with_t0(by_id: dict[str, dict[int, dict]]) -> int:
        return sum(1 for cps in by_id.values() if (cps.get(0) or {}).get("price_sol_per_token"))

    return {
        "since": since,
        "candidates_with_t0": with_t0(by_kind["sol"]),
        "instant_graduations": {k: len(v) for k, v in instant.items()},
        "checkpoints_s": checkpoints(),
        "by_checkpoint": _checkpoint_table(by_kind["sol"]),
        "by_checkpoint_mayhem": _checkpoint_table(by_kind["mayhem"]),
        "curve_kinds": {k: with_t0(v) for k, v in by_kind.items()},
        "decisions": db.count_decisions_by("decision", since=since),
        "block_reasons": db.count_decisions_by("block_reason", since=since),
        "sources": db.count_decisions_by("source", since=since),
        # The feed is not one launchpad. bonk launches arrive with no
        # bonding_curve key, so nothing ever prices them; counting them beside
        # pump.fun overstates how much of this window is actually measurable.
        "by_pool": db.get_decision_counts_by_pool(since=since),
        "note": "ratio = curve price at checkpoint / curve price at the newToken message. "
                "2.35x and 0.824x are what the default TP/SL need after the 15% slippage haircut. "
                "by_checkpoint is ordinary SOL curves; Mayhem-mode curves are by_checkpoint_mayhem "
                "and their prices are quoted but not realisable (those curves hold almost no real "
                "SOL); curves quoted in another asset (PUMP, USDC, tokenized stocks) and curves not "
                "yet read are excluded. A graduation counts as an outcome at the final curve price.",
    }


def _checkpoint_table(by_id: dict[str, dict[int, dict]]) -> dict[str, dict[str, Any]]:
    """Per checkpoint: price(t)/price(0) bucketed, over candidates with a launch price."""
    per_cp: dict[int, dict[str, Any]] = {}
    for cps in by_id.values():
        p0 = (cps.get(0) or {}).get("price_sol_per_token")
        if not p0:
            continue
        for cp, r in cps.items():
            if cp == 0:
                continue
            agg = per_cp.setdefault(cp, {"n": 0, "missing": 0, "complete": 0, "error": 0,
                                         **{k: 0 for k, _ in RATIO_BUCKETS}, **{k: 0 for k, _ in DRAWDOWN_BUCKETS},
                                         "ratios": []})
            agg["n"] += 1
            if r["status"] == "missing":
                agg["missing"] += 1; continue
            if r["status"] == "error":
                agg["error"] += 1; continue
            if r.get("complete"):
                agg["complete"] += 1
            p = r.get("price_sol_per_token")
            if not p:
                continue
            ratio = p / p0
            agg["ratios"].append(ratio)
            for k, thr in RATIO_BUCKETS:
                if ratio >= thr: agg[k] += 1
            for k, thr in DRAWDOWN_BUCKETS:
                if ratio <= thr: agg[k] += 1
    out_cp = {}
    for cp, agg in sorted(per_cp.items()):
        rs = sorted(agg.pop("ratios"))
        n_priced = len(rs)
        def pct(x): return round(100.0 * x / agg["n"], 1) if agg["n"] else 0.0
        def q(qq): return round(rs[min(n_priced - 1, int(qq * n_priced))], 6) if n_priced else None
        out_cp[str(cp)] = {
            "n": agg["n"], "n_priced": n_priced,
            "pct_missing": pct(agg["missing"]), "pct_complete": pct(agg["complete"]),
            **{f"pct_{k}": pct(agg[k]) for k, _ in RATIO_BUCKETS},
            **{f"pct_{k}": pct(agg[k]) for k, _ in DRAWDOWN_BUCKETS},
            "ratio_p10": q(0.10), "ratio_median": q(0.50), "ratio_p90": q(0.90),
        }
    return out_cp


# Fields worth splitting outcomes by. Short names for the CLI; the value is the
# decisions column. market_cap_sol and initial_buy correlate at about 0.89 on
# real data, so they are near-duplicates rather than two independent signals.
BREAKDOWN_FIELDS = {
    "socials": "socials",
    "twitter": "has_twitter",
    "dev_buy": "dev_buy_pct_of_curve",
    "market_cap": "market_cap_sol",
    "initial_buy": "initial_buy",
    "v_sol": "v_sol",
    "curve_pct": "curve_pct_est",
}


# Derived, not a stored column: how many launches this creator had already made
# in the journal when this one appeared. Independent of how much they bought,
# and on real data a larger separator than any of the raw fields.
DERIVED_FIELDS = {"creator_nth"}


def _creator_nth(rows: list[dict]) -> None:
    """Annotate each row (oldest first) with the creator's prior launch count."""
    seen: dict[str, int] = {}
    for r in rows:
        dev = r.get("trader_public_key") or ""
        r["creator_nth"] = seen.get(dev, 0) if dev else None
        if dev:
            seen[dev] = seen.get(dev, 0) + 1


def _quantile(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return float("nan")
    i = min(len(sorted_vals) - 1, max(0, int(round(q * (len(sorted_vals) - 1)))))
    return sorted_vals[i]


def breakdown(field: str, *, checkpoint_s: int = 3600, buckets: int = 5,
              since_hours: float | None = None, pool: str = "pump", kind: str = "sol") -> dict[str, Any]:
    """
    Split outcomes by an entry feature: does knowing this before the buy tell
    you anything about what happens after it?

    Equal-count buckets (not equal-width) so a skewed feature still yields
    comparable groups. Reported per bucket: the feature's range, the median
    outcome, and the two rates the default exit rule actually turns on.
    A feature with lift moves those numbers monotonically across buckets;
    a feature without lift returns the base rate five times.

    kind picks one kind of curve (see curve_kind); "" mixes them, which blends
    three different markets into one baseline.
    """
    col = BREAKDOWN_FIELDS.get(field, field)
    if (col not in db.OUTCOME_FEATURE_COLUMNS
            and col not in db.OUTCOME_METADATA_COLUMNS
            and col not in DERIVED_FIELDS):
        raise ValueError(f"unknown field {field!r}; try one of: "
                         + ", ".join(list(BREAKDOWN_FIELDS) + sorted(DERIVED_FIELDS)))
    since = _iso(_utcnow() - timedelta(hours=since_hours)) if since_hours else None
    rows = db.get_outcome_features(checkpoint_s=checkpoint_s, since=since, pool=pool, kind=kind)
    if col in DERIVED_FIELDS:
        _creator_nth(rows)

    pairs = [(r[col], r["ratio"]) for r in rows
             if isinstance(r.get(col), (int, float)) and r.get("ratio") is not None]
    pairs.sort(key=lambda t: t[0])

    # A discrete feature must be grouped by value, not sliced into equal counts.
    # socials is 0-3; quantile slicing puts identical values in different buckets
    # and prints two rows both labelled "0 - 0" with different medians, which
    # reads as a finding and is purely an artefact of where the tie was cut.
    distinct = {v for v, _ in pairs}
    chunks: list[list[tuple[float, float]]] = []
    if pairs and len(distinct) <= max(buckets, 12):
        by_value: dict[float, list[tuple[float, float]]] = {}
        for v, o in pairs:
            by_value.setdefault(v, []).append((v, o))
        chunks = [by_value[v] for v in sorted(by_value)]
    elif pairs:
        size = max(1, len(pairs) // buckets)
        chunks = [pairs[i * size:] if i == buckets - 1 else pairs[i * size:(i + 1) * size]
                  for i in range(buckets)]

    out_buckets = []
    if pairs:
        for i, chunk in enumerate(chunks):
            if not chunk:
                continue
            outcomes = sorted(o for _, o in chunk)
            n = len(outcomes)
            lo, hi = chunk[0][0], chunk[-1][0]
            out_buckets.append({
                "bucket": i + 1,
                "range": [round(lo, 6), round(hi, 6)],
                "discrete": lo == hi,
                "n": n,
                "ratio_median": round(_quantile(outcomes, 0.5), 6),
                "ratio_p10": round(_quantile(outcomes, 0.10), 6),
                "pct_ge_2_35x": round(100 * sum(1 for o in outcomes if o >= 2.35) / n, 1),
                "pct_le_0_824x": round(100 * sum(1 for o in outcomes if o <= 0.824) / n, 1),
            })

    all_out = sorted(o for _, o in pairs)
    return {
        "field": field, "column": col, "checkpoint_s": checkpoint_s, "pool": pool, "kind": kind,
        "n": len(pairs), "n_rows_available": len(rows),
        "baseline": {
            "ratio_median": round(_quantile(all_out, 0.5), 6) if all_out else None,
            "pct_ge_2_35x": round(100 * sum(1 for o in all_out if o >= 2.35) / len(all_out), 1) if all_out else None,
            "pct_le_0_824x": round(100 * sum(1 for o in all_out if o <= 0.824) / len(all_out), 1) if all_out else None,
        },
        "buckets": out_buckets,
        "note": "Equal-count buckets. Compare each bucket against baseline: a feature with "
                "lift moves the numbers monotonically, one without repeats the base rate.",
    }


def _print_breakdown(b: dict[str, Any]) -> None:
    base = b["baseline"]
    print(f"{b['field']}  ({b['column']})   pool={b['pool']}  kind={b['kind'] or 'all'}  "
          f"at +{b['checkpoint_s']}s   n={b['n']}")
    print(f"  baseline: median {base['ratio_median']}  >=2.35x {base['pct_ge_2_35x']}%  "
          f"<=0.824x {base['pct_le_0_824x']}%")
    print()
    print("  %-24s %7s %9s %9s %10s" % ("range", "n", "median", ">=2.35x", "<=0.824x"))
    for row in b["buckets"]:
        lo, hi = row["range"]
        label = f"{lo:.4g}" if row.get("discrete") else f"{lo:.4g} - {hi:.4g}"
        print("  %-24s %7d %9.3f %8.1f%% %9.1f%%" % (
            label, row["n"], row["ratio_median"],
            row["pct_ge_2_35x"], row["pct_le_0_824x"]))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Maineiac-Snipe journal tools")
    ap.add_argument("--summary", action="store_true", help="print the path distribution summary")
    ap.add_argument("--hours", type=float, default=None, help="restrict to the last N hours")
    ap.add_argument("--export", metavar="CSV", help="write the (decision, checkpoint, price) matrix to CSV")
    ap.add_argument("--by", metavar="FIELD",
                    help="split outcomes by an entry feature: "
                         + ", ".join(list(BREAKDOWN_FIELDS) + sorted(DERIVED_FIELDS)))
    ap.add_argument("--at", type=int, default=3600, metavar="SECONDS",
                    help="checkpoint to measure the outcome at (default 3600)")
    ap.add_argument("--buckets", type=int, default=5, help="how many equal-count buckets (default 5)")
    ap.add_argument("--pool", default="pump", help="launchpad to include (default pump; '' for all)")
    ap.add_argument("--kind", default="sol", choices=["sol", "mayhem", "other_quote", ""],
                    help="curve kind for --by: sol (ordinary, default), mayhem, other_quote, '' for all")
    ap.add_argument("--json", action="store_true", help="print --by output as JSON")
    args = ap.parse_args(argv)
    if args.by:
        b = breakdown(args.by, checkpoint_s=args.at, buckets=args.buckets,
                      since_hours=args.hours, pool=args.pool, kind=args.kind)
        if args.json:
            print(json.dumps(b, indent=2))
        else:
            _print_breakdown(b)
        return 0
    if args.export:
        import csv
        rows = db.get_path_matrix(since=_iso(_utcnow() - timedelta(hours=args.hours)) if args.hours else None,
                                  limit=10_000_000)
        with open(args.export, "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()) if rows else
                               ["decision_id", "checkpoint_s", "status", "price_sol_per_token", "complete",
                                "decision", "source", "seen_at"])
            w.writeheader(); w.writerows(rows)
        print(f"wrote {len(rows)} rows to {args.export}")
    if args.summary or not args.export:
        print(json.dumps(summarize(args.hours), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
