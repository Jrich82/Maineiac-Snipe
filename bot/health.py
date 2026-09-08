"""
health.py — Loop liveness

Every background loop in this bot is written so that it cannot crash: the body
is wrapped in try/except, the exception is logged, and the loop sleeps on. That
is the right call for a process meant to run unattended for weeks, and it has
one bad consequence — a stalled loop looks exactly like a quiet market.

A PumpPortal socket that stays open but stops delivering, an RPC that begins
timing out on every call, a task wedged on an await that never returns: none of
them raise, none of them exit, and none of them would tell you. A two-to-four
week paper run can therefore collect nothing at all while reporting no error.
That is the failure this module exists to make visible.

Each loop calls `beat(name)` once per pass. `snapshot()` reports how long ago
each one last did, against a per-loop budget from config, and rolls that up
into one overall status that `GET /health` and `maineiac status` read.

This module observes. It does not trade, retry, restart, or cancel anything.
A stall is reported so a human can look at it; recovering from one is not
something to guess at automatically while money is on the table.

Ages come from `time.monotonic()`, so a system clock change cannot invent or
hide a stall. Wall-clock timestamps are recorded alongside for display only.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any

from bot import config as cfg

# Loops that matter for the paper run, and what "too long" means for each.
# Every one of these is generous relative to its real cadence: the trader ticks
# every 10s, the journal every 5s, and pump.fun launches arrive many per second,
# so these budgets flag a genuine stall rather than a slow minute.
CRITICAL_LOOPS = ("scanner", "trader", "journal")

_STARTED_MONOTONIC = time.monotonic()
_STARTED_AT = datetime.now(timezone.utc)

_beats: dict[str, dict[str, Any]] = {}


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def budget_for(loop: str) -> float:
    """Seconds a loop may go without a beat before it is considered stale."""
    return {
        "scanner": float(getattr(cfg, "HEALTH_SCANNER_STALE_SECONDS", 300)),
        "trader": float(getattr(cfg, "HEALTH_TRADER_STALE_SECONDS", 60)),
        "journal": float(getattr(cfg, "HEALTH_JOURNAL_STALE_SECONDS", 60)),
    }.get(loop, float(getattr(cfg, "HEALTH_DEFAULT_STALE_SECONDS", 900)))


def expected_loops() -> tuple[str, ...]:
    """The critical loops this configuration actually starts."""
    out = ["scanner", "trader"]
    if getattr(cfg, "JOURNAL_ENABLED", True):
        out.append("journal")
    return tuple(out)


def beat(loop: str, detail: str = "") -> None:
    """Record one completed pass of `loop`. Called from the loop itself."""
    now = time.monotonic()
    rec = _beats.get(loop)
    if rec is None:
        rec = {"beats": 0, "detail": ""}
        _beats[loop] = rec
    rec["beats"] += 1
    rec["last_monotonic"] = now
    rec["last_beat_at"] = _utcnow_iso()
    if detail:
        rec["detail"] = detail


def note(loop: str, detail: str) -> None:
    """
    Attach context to a loop without counting it as a beat.

    Used for things that prove the loop is running but not that it is doing its
    job — a scanner reconnect says the task is alive, but a socket that connects
    and then delivers nothing is the exact failure we are looking for, so a
    connect must not refresh the liveness clock.
    """
    rec = _beats.setdefault(loop, {"beats": 0, "detail": ""})
    rec["detail"] = detail


def _loop_view(loop: str, *, critical: bool) -> dict[str, Any]:
    budget = budget_for(loop)
    rec = _beats.get(loop)
    uptime = time.monotonic() - _STARTED_MONOTONIC
    if rec is None or "last_monotonic" not in rec:
        # Never beaten. Before one full budget has elapsed this is a loop that
        # has not had time to run yet, not a stalled one.
        status = "starting" if uptime < budget else "never"
        return {
            "status": status, "critical": critical, "beats": 0,
            "age_seconds": None, "last_beat_at": None,
            "stale_after_seconds": budget,
            "detail": (rec or {}).get("detail", ""),
        }
    age = time.monotonic() - rec["last_monotonic"]
    return {
        "status": "stale" if age > budget else "ok",
        "critical": critical,
        "beats": rec["beats"],
        "age_seconds": round(age, 1),
        "last_beat_at": rec["last_beat_at"],
        "stale_after_seconds": budget,
        "detail": rec.get("detail", ""),
    }


def snapshot() -> dict[str, Any]:
    """
    Current liveness of every loop, plus one overall verdict.

    Overall status is the worst of the expected critical loops:
      ok        every expected loop beat inside its budget
      starting  nothing is stale, but some loop has not had its first pass yet
      stale     at least one expected loop is past its budget, or never ran
    """
    expected = set(expected_loops())
    loops = {name: _loop_view(name, critical=name in expected)
             for name in sorted(set(_beats) | expected)}

    stale = [n for n in expected if loops[n]["status"] in ("stale", "never")]
    starting = [n for n in expected if loops[n]["status"] == "starting"]
    status = "stale" if stale else ("starting" if starting else "ok")

    return {
        "status": status,
        "ok": status == "ok",
        "stale": sorted(stale),
        "starting": sorted(starting),
        "uptime_seconds": round(time.monotonic() - _STARTED_MONOTONIC, 1),
        "started_at": _STARTED_AT.isoformat(timespec="seconds"),
        "checked_at": _utcnow_iso(),
        "loops": loops,
    }


# ── Watchdog ────────────────────────────────────────────────────────────────
# /health is passive: it answers when asked. Nobody watches a terminal for four
# weeks, so an unattended run needs the stall to come to you. This tracks the
# ok→stale edge and reports it exactly once per episode, plus once on recovery.

_watch = {"alerted": False, "since": None}


def watchdog_step() -> dict | None:
    """
    Advance the watchdog one tick. Returns an alert to send, or None.

    Only edges produce alerts: going stale, and recovering. A loop that stays
    stale for a day sends one message, not one every tick — an alert channel
    that floods is an alert channel you mute, and a muted channel is worse than
    none because you believe you are covered.
    """
    snap = snapshot()
    stale = snap["status"] == "stale"

    if stale and not _watch["alerted"]:
        _watch["alerted"] = True
        _watch["since"] = snap["checked_at"]
        names = ", ".join(snap["stale"]) or "a loop"
        worst = next((snap["loops"][n] for n in snap["stale"]), None)
        age = worst.get("age_seconds") if worst else None
        detail = worst.get("detail") if worst else ""
        lines = [f"STALLED: {names}"]
        if age is not None:
            lines.append(f"No heartbeat for {int(age // 60)}m {int(age % 60)}s.")
        if detail:
            lines.append(str(detail))
        lines.append("This run is not collecting. Restart the bot; "
                     "if it recurs, run maineiac doctor.")
        return {"kind": "stalled", "loops": snap["stale"], "text": "\n".join(lines)}

    if not stale and _watch["alerted"]:
        _watch["alerted"] = False
        since = _watch["since"]
        _watch["since"] = None
        return {"kind": "recovered", "loops": [],
                "text": f"Recovered — all loops beating again (was stalled since {since})."}

    return None


def reset_for_tests() -> None:
    """Clear every recorded beat and restart the uptime clock."""
    global _STARTED_MONOTONIC, _STARTED_AT
    _beats.clear()
    _watch.update({"alerted": False, "since": None})
    _STARTED_MONOTONIC = time.monotonic()
    _STARTED_AT = datetime.now(timezone.utc)
