"""
protocol_watch.py — notice pump.fun changing under us.

Three things changed in the week this was written, none announced in advance:
Mayhem mode, curves quoted in assets other than SOL, and a feed that sends the
wrong account for one launch in eight. Each was found by hand, days late, from
numbers that had already been published. The docs are not the place to watch
(Custom Pairs shipped with no IDL change and no Telegram post); the chain is.

Three checks, cheap enough to run on every read the bot already makes:
  account shape    the discriminator, length and unused bytes of every curve read
  reserve offsets  an ordinary curve always holds exactly 30 SOL and 279.9M tokens
                   more virtual than real; the program's math makes that so
  feed integrity   the key the feed sent vs the one derived from the mint, mints
                   that are really quote assets, fields appearing in the message
plus one poll every ten minutes of the accounts a protocol change has to touch:
the pump program's Global config and the upgrade record of both programs.

Anything off goes out as one CRITICAL log line per kind per hour (Telegram,
once that is configured), a protocol_drift event, and a note on the "protocol"
loop in GET /health. It never raises and never changes what the bot does.
"""

from __future__ import annotations

import base64
import hashlib
import json
import time
from collections import Counter
from pathlib import Path
from typing import Any

from solders.pubkey import Pubkey

from bot import config as cfg

PUMP_PROGRAM = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
FEE_PROGRAM = "pfeeUxB6jkeY1Hxd7CsFCAjcbHA9rWtchMGdZ6VojVZ"
UPGRADEABLE_LOADER = "BPFLoaderUpgradeab1e11111111111111111111111"
BONDING_CURVE_DISCRIMINATOR = bytes.fromhex("17b7f83760d8ac60")
PLACEHOLDER_CURVE_KEY = "BwWK17cbHxwWBKZkUYvzxLcNQ1YVyaFezduWbtm2de6s"  # the Mayhem program's sol-vault

KNOWN_CURVE_LENGTHS = {115, 124, 125, 150, 151}   # 125 appeared 2026-09-13, three quarters of new curves
CURVE_FIELDS_END = 115                       # quote_mint ends here; nothing is defined past it
TOKEN_OFFSET_RAW = 279_900_000 * 10**6       # virtual - real tokens, every curve kind
SOL_OFFSET_LAMPORTS = 30 * 10**9             # virtual - real SOL, ordinary curves only

# What PumpPortal's newToken message carried when this was written.
KNOWN_MESSAGE_KEYS = {
    "signature", "mint", "traderPublicKey", "txType", "initialBuy", "solAmount",
    "bondingCurveKey", "vTokensInBondingCurve", "vSolInBondingCurve", "marketCapSol",
    "name", "symbol", "uri", "pool",
    "is_mayhem_mode",   # first seen 2026-09-13, caught by this watcher on its first run
}
# Assets the feed has put in the mint field instead of the token.
QUOTE_ASSETS = {
    "So11111111111111111111111111111111111111112",   # WSOL
    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",  # USDC
    "pumpCmXqMfrsAkQ5r49WcJnRayYRqmXz6ae8H7H9Dfn",   # PUMP
}

ALERT_EVERY_S = 3600
RESERVE_MIN_N, RESERVE_MAX_RATE = 100, 0.01
MISMATCH_MIN_N, MISMATCH_MAX_RATE = 200, 0.005


def account_anomalies(raw: bytes) -> list[str]:
    """What is unexpected about the bytes of one curve account. Empty = nothing."""
    out = []
    if raw[:8] != BONDING_CURVE_DISCRIMINATOR:
        out.append(f"discriminator {raw[:8].hex()}")
    if len(raw) not in KNOWN_CURVE_LENGTHS:
        out.append(f"length {len(raw)}")
    if any(raw[CURVE_FIELDS_END:]):
        out.append(f"data past byte {CURVE_FIELDS_END}")
    return out


def reserve_anomaly(dec: dict[str, Any]) -> str | None:
    """
    The offsets between virtual and real reserves on an ordinary, still-open
    SOL curve are constants of the program. A miss means the math changed, or
    what we read is not the curve we think it is.
    """
    if dec["complete"] or dec["is_mayhem"] or dec["quote_mint"] != "SOL":
        return None
    if dec["v_tokens_raw"] - dec["real_tokens_raw"] != TOKEN_OFFSET_RAW:
        return "token offset"
    if dec["v_sol_lamports"] - dec["real_sol_lamports"] != SOL_OFFSET_LAMPORTS:
        return "sol offset"
    return None


class Watch:
    """Counts what it sees; raises one alert per kind per hour when a threshold trips."""

    def __init__(self, now=time.monotonic):
        self._now = now
        self._alerted: dict[str, float] = {}
        self._hour_start = now()
        self.counts: Counter[str] = Counter()
        self.last: dict[str, str] = {}

    def _roll(self) -> None:
        if self._now() - self._hour_start >= 3600:
            self._hour_start = self._now()
            self.counts.clear()

    def alert(self, kind: str, detail: str) -> bool:
        """Log, emit and note the drift; at most once per kind per hour. Returns whether it fired."""
        self.last[kind] = detail
        now = self._now()
        if now - self._alerted.get(kind, float("-inf")) < ALERT_EVERY_S:
            return False
        self._alerted[kind] = now
        try:
            from bot import health, journal, state
            state.log("CRITICAL", f"Protocol drift [{kind}]: {detail}")
            journal.emit("protocol_drift", kind=kind, detail=detail)
            health.note("protocol", f"{kind}: {detail}")
        except Exception:
            pass
        return True

    def observe_account(self, raw: bytes) -> None:
        self._roll()
        self.counts["reads"] += 1
        for a in account_anomalies(raw):
            self.counts["account_anomalies"] += 1
            self.alert("account_shape", a)

    def observe_reserves(self, dec: dict[str, Any]) -> None:
        self._roll()
        if dec["complete"] or dec["is_mayhem"] or dec["quote_mint"] != "SOL":
            return
        self.counts["reserve_checked"] += 1
        r = reserve_anomaly(dec)
        if r:
            self.counts["reserve_off"] += 1
        n, off = self.counts["reserve_checked"], self.counts["reserve_off"]
        if r and n >= RESERVE_MIN_N and off / n > RESERVE_MAX_RATE:
            self.alert("reserve_offsets", f"{off} of {n} ordinary curves this hour miss the {r}")

    def observe_message(self, msg: dict[str, Any]) -> None:
        """The raw newToken message, before the scanner drops what it does not know."""
        self._roll()
        self.counts["launches"] += 1
        extra = sorted(set(msg) - KNOWN_MESSAGE_KEYS)
        if extra:
            self.alert("feed_fields", f"newToken carries unknown fields {extra}")
        if msg.get("mint") in QUOTE_ASSETS:
            self.counts["mint_is_quote"] += 1
            self.alert("feed_mint_is_quote", f"mint field holds a quote asset ({msg.get('mint')}) pool={msg.get('pool')}")

    def observe_curve_key(self, feed_key: str, derived_key: str | None) -> None:
        """The feed's bondingCurveKey against the one derived from the mint."""
        self._roll()
        if not derived_key:
            return
        if feed_key == PLACEHOLDER_CURVE_KEY:
            self.counts["placeholder"] += 1
            return
        self.counts["keys_checked"] += 1
        if feed_key != derived_key:
            self.counts["key_mismatch"] += 1
            n, bad = self.counts["keys_checked"], self.counts["key_mismatch"]
            if n >= MISMATCH_MIN_N and bad / n > MISMATCH_MAX_RATE:
                self.alert("feed_curve_key", f"{bad} of {n} feed keys this hour are neither the curve nor the placeholder")

    def snapshot(self) -> dict[str, Any]:
        return {"counts": dict(self.counts), "last": dict(self.last)}


watch = Watch()


# ── The accounts a protocol change has to touch ────────────────────────────

def watched_accounts() -> dict[str, str]:
    pump, fee, loader = (Pubkey.from_string(k) for k in (PUMP_PROGRAM, FEE_PROGRAM, UPGRADEABLE_LOADER))
    return {
        "pump_global": str(Pubkey.find_program_address([b"global"], pump)[0]),
        "pump_program_data": str(Pubkey.find_program_address([bytes(pump)], loader)[0]),
        "fee_program_data": str(Pubkey.find_program_address([bytes(fee)], loader)[0]),
    }


def fingerprint(acct: dict | None) -> str:
    """Length and a hash of the bytes fetched. ProgramData is read as a 64-byte
    slice: the deploy slot and upgrade authority live there, and the program
    binary behind them is hundreds of KB we do not need every ten minutes."""
    if not acct or not acct.get("data"):
        return "missing"
    raw = base64.b64decode(acct["data"][0])
    return f"{len(raw)}:{hashlib.sha256(raw).hexdigest()[:16]}"


def changed(baseline: dict[str, str], current: dict[str, str]) -> list[str]:
    return [f"{k} {baseline[k]} -> {v}" for k, v in current.items() if k in baseline and baseline[k] != v]


def _baseline_path() -> Path:
    from bot import database as db
    return db.DB_DIR / "protocol_baseline.json"


async def poll_once(client=None) -> dict[str, str]:
    """Fetch the watched accounts, compare with the saved baseline, alert on any change."""
    from bot import journal
    names = watched_accounts()
    # Global in full (its fee and reserve parameters sit past byte 64); the two
    # ProgramData records as a slice.
    glob = await journal.fetch_accounts([names["pump_global"]], client=client)
    progs = await journal.fetch_accounts([names["pump_program_data"], names["fee_program_data"]],
                                         client=client, data_slice=(0, 64))
    current = {"pump_global": fingerprint(glob[0]),
               "pump_program_data": fingerprint(progs[0]),
               "fee_program_data": fingerprint(progs[1])}
    path = _baseline_path()
    try:
        baseline = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except Exception:
        baseline = {}
    diffs = changed(baseline, current)
    for d in diffs:
        watch.alert("program_change", d)
    if diffs or set(current) - set(baseline):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(current, indent=1), encoding="utf-8")
    return current


async def run_protocol_watch():
    """Background task: poll every PROTOCOL_POLL_SECONDS. Never crashes the bot."""
    import asyncio

    import httpx

    from bot import health, state
    every = max(60, int(getattr(cfg, "PROTOCOL_POLL_SECONDS", 600)))
    state.log("INFO", f"Protocol watch started — Global and program upgrades polled every {every}s")
    async with httpx.AsyncClient(timeout=10.0) as client:
        while True:
            try:
                await poll_once(client)
                health.beat("protocol", json.dumps(watch.snapshot()["counts"]))
            except Exception as e:
                health.note("protocol", f"poll error: {str(e)[:120]}")
            await asyncio.sleep(every)
