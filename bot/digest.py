"""
digest.py — Periodic Telegram digest: is it collecting, and is it alive?

Builds a compact HTML summary from journal liveness / learner / risk_governor
/ paper stats and sends it via existing notifications.send_telegram.

The journal block leads, because for a bot in measurement mode the trading
figures are all zero and say nothing. A digest reporting "0 trades, 0 PnL,
governor normal" was technically true for two weeks while the path logger
died for nine hours and nobody knew. Liveness and volume are what a
collection run actually has to report.

Deliberately cheap: this runs on the event loop, and the base rate is a
one-time finding rather than a daily number — `maineiac summary` answers that.

Does not block trading. Skips send (and logs once) when Telegram is unset.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from bot.config import (
    LEARNING_DIGEST_ENABLED,
    LEARNING_DIGEST_HOURS,
    PAPER_STARTING_SOL,
    is_paper_mode,
)

# Log "Telegram not configured" at most once per process
_telegram_skip_logged = False


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00").replace("+00:00", ""))
    except Exception:
        try:
            return datetime.fromisoformat(ts[:19])
        except Exception:
            return None


def trades_closed_in_window(
    rows: list[dict],
    window_hours: float,
    now: datetime | None = None,
) -> list[dict]:
    """Filter closed-trade rows to those closed within the last window_hours."""
    now = now or datetime.utcnow()
    cutoff = now - timedelta(hours=max(0.01, float(window_hours)))
    out: list[dict] = []
    for r in rows:
        closed = _parse_iso(r.get("closed_at"))
        if closed is None:
            continue
        if closed >= cutoff:
            out.append(r)
    return out


def window_trade_stats(rows: list[dict]) -> dict[str, Any]:
    n = len(rows)
    if n == 0:
        return {
            "trades": 0,
            "wins": 0,
            "losses": 0,
            "win_rate": 0.0,
            "total_pnl_sol": 0.0,
        }
    wins = sum(1 for r in rows if r.get("is_win") or float(r.get("pnl_sol") or 0) > 0)
    total_pnl = sum(float(r.get("pnl_sol") or 0) for r in rows)
    return {
        "trades": n,
        "wins": wins,
        "losses": n - wins,
        "win_rate": round(wins / n * 100.0, 1),
        "total_pnl_sol": round(total_pnl, 6),
    }


def top_source_adjustments(
    adjustments: dict[str, float] | None,
    limit: int = 4,
) -> list[tuple[str, float]]:
    """Largest absolute soft adjustments first (skip zeros)."""
    items = [(k, float(v)) for k, v in (adjustments or {}).items() if abs(float(v)) > 1e-9]
    items.sort(key=lambda kv: abs(kv[1]), reverse=True)
    return items[: max(0, int(limit))]


def active_cooldowns(cooldowns: dict[str, Any] | None) -> list[dict[str, Any]]:
    out = []
    for src, info in sorted((cooldowns or {}).items()):
        if isinstance(info, dict) and info.get("active"):
            out.append({"source": src, **info})
    return out


def collect_paper_snapshot() -> dict[str, Any]:
    """Paper equity / PnL snapshot. Safe when not in paper mode."""
    base = {
        "paper_mode": is_paper_mode(),
        "sol_balance": None,
        "starting_sol": float(PAPER_STARTING_SOL),
        "realized_pnl_sol": None,
        "unrealized_pnl_sol": None,
        "equity_pnl_sol": None,
    }
    if not is_paper_mode():
        return base
    try:
        from bot.paper_broker import get_broker
        from bot import state

        broker = get_broker()
        snap = broker.get_snapshot()
        unrealized = broker.get_unrealized_pnl_sol(state.get_positions())
        realized = float(snap.get("realized_pnl_sol") or 0)
        base.update({
            "sol_balance": float(snap.get("sol_balance") or 0),
            "starting_sol": float(snap.get("starting_sol") or PAPER_STARTING_SOL),
            "realized_pnl_sol": realized,
            "unrealized_pnl_sol": round(float(unrealized), 6),
            "equity_pnl_sol": round(realized + float(unrealized), 6),
        })
    except Exception as e:
        base["error"] = str(e)
    return base


def collect_journal_snapshot(
    hours: float,
    now: datetime | None = None,
    *,
    health_snapshot: dict[str, Any] | None = None,
    counts: dict[str, int] | None = None,
) -> dict[str, Any]:
    """
    Liveness and collection volume. Pure when health_snapshot/counts are passed.

    Only two questions, both cheap to answer: are the loops beating, and did
    anything get recorded in the window. A stalled journal and a silent feed
    look identical in the trading figures, which is why neither was noticed.
    """
    out: dict[str, Any] = {"status": "unknown", "stale": [], "loops": {}, "candidates": None}
    try:
        if health_snapshot is None:
            from bot import health
            health_snapshot = health.snapshot()
        out["status"] = health_snapshot.get("status", "unknown")
        out["stale"] = list(health_snapshot.get("stale") or [])
        out["loops"] = {
            name: {"status": v.get("status"), "age_seconds": v.get("age_seconds")}
            for name, v in (health_snapshot.get("loops") or {}).items()
        }
        out["uptime_seconds"] = health_snapshot.get("uptime_seconds")
    except Exception as e:
        out["error"] = str(e)[:120]

    try:
        if counts is None:
            from bot import database as db
            from bot import journal as _journal
            since = _journal._iso((now or datetime.utcnow()) - timedelta(hours=hours))
            counts = db.count_decisions_by("decision", since=since)
        out["candidates"] = int(sum((counts or {}).values()))
    except Exception as e:
        out.setdefault("error", str(e)[:120])
    return out


def build_digest_payload(
    *,
    learning: dict[str, Any] | None = None,
    risk: dict[str, Any] | None = None,
    paper: dict[str, Any] | None = None,
    closed_rows: list[dict] | None = None,
    journal: dict[str, Any] | None = None,
    window_hours: float | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """
    Assemble digest fields. Pure when learning/risk/paper/closed_rows are passed;
    otherwise gathers from live modules (for API / scheduler).
    """
    hours = float(LEARNING_DIGEST_HOURS if window_hours is None else window_hours)
    now = now or datetime.utcnow()

    if learning is None:
        try:
            from bot.learner import get_learning_summary
            learning = get_learning_summary()
        except Exception as e:
            learning = {"ok": False, "error": str(e)}

    if risk is None:
        risk = (learning or {}).get("risk_governor")
        if risk is None:
            try:
                from bot.risk_governor import get_state
                risk = get_state()
            except Exception as e:
                risk = {"ok": False, "error": str(e)}

    if paper is None:
        paper = collect_paper_snapshot()

    if closed_rows is None:
        try:
            from bot import database as db
            from bot import config as _cfg
            closed_rows = db.get_joined_closed_trades(
                limit=500,
                mode="paper" if _cfg.is_paper_mode() else "live",
                include_sim=bool(getattr(_cfg, "LEARNING_INCLUDE_SIM", False)),
            )
        except Exception:
            closed_rows = []

    if journal is None:
        journal = collect_journal_snapshot(hours, now=now)

    window_rows = trades_closed_in_window(closed_rows or [], hours, now=now)
    window_stats = window_trade_stats(window_rows)

    adjustments = (learning or {}).get("source_adjustments") or {}
    cooldowns = active_cooldowns((learning or {}).get("source_cooldowns") or {})
    recs = (learning or {}).get("recommendations") or {}
    effective = (learning or {}).get("effective_thresholds") or {}

    equity_sol = None
    if isinstance(risk, dict) and risk.get("equity_sol") is not None:
        equity_sol = float(risk["equity_sol"])
    elif paper.get("sol_balance") is not None:
        equity_sol = float(paper["sol_balance"]) + float(paper.get("unrealized_pnl_sol") or 0)

    return {
        "ok": True,
        "enabled": bool(LEARNING_DIGEST_ENABLED),
        "window_hours": hours,
        "generated_at": now.isoformat(),
        "paper": paper,
        "equity_sol": equity_sol,
        "window_stats": window_stats,
        "journal": journal or {},
        "top_adjustments": top_source_adjustments(adjustments),
        "active_cooldowns": cooldowns,
        "risk": risk or {},
        "recommendations": {
            "min_score": recs.get("min_score"),
            "alpha_min_score": recs.get("alpha_min_score"),
        },
        "effective_thresholds": {
            "min_score": effective.get("min_score"),
            "alpha_min_score": effective.get("alpha_min_score"),
            "auto_apply": effective.get("auto_apply"),
        },
        "learning_cold_start": bool((learning or {}).get("cold_start")),
        "learning_sample_size": int((learning or {}).get("sample_size") or 0),
    }


def build_digest_message(payload: dict[str, Any] | None = None, **kwargs) -> str:
    """
    Compact HTML Telegram message from a digest payload.
    Pure when payload (or kwargs for build_digest_payload) is supplied with fixtures.
    """
    data = payload if payload is not None else build_digest_payload(**kwargs)
    hours = data.get("window_hours", LEARNING_DIGEST_HOURS)
    paper = data.get("paper") or {}
    ws = data.get("window_stats") or {}
    risk = data.get("risk") or {}
    recs = data.get("recommendations") or {}
    eff = data.get("effective_thresholds") or {}

    equity = data.get("equity_sol")
    if equity is None and paper.get("sol_balance") is not None:
        equity = paper["sol_balance"]
    pnl = paper.get("equity_pnl_sol")
    if pnl is None:
        pnl = paper.get("realized_pnl_sol")
    equity_s = f"{equity:.4f} SOL" if equity is not None else "n/a"
    if pnl is not None:
        pnl_s = f"{pnl:+.4f} SOL"
    else:
        pnl_s = "n/a"
    mode = "paper" if paper.get("paper_mode", True) else "live"

    if risk.get("enabled") is False:
        risk_state = "DISABLED"
    elif risk.get("stressed") or risk.get("restricted") or risk.get("paused_auto"):
        risk_state = "STRESSED"
    else:
        risk_state = "NORMAL"
    dd = risk.get("drawdown_sol")
    streak = risk.get("loss_streak")
    size_m = risk.get("size_multiplier")
    dd_s = f"{float(dd):.4f}" if dd is not None else "?"
    streak_s = str(streak) if streak is not None else "?"
    size_s = f"{float(size_m):.2f}x" if size_m is not None else "?"
    cd_rem = risk.get("cooldown_remaining_minutes") or 0

    top = data.get("top_adjustments") or []
    if top:
        adj_s = ", ".join(f"{src} {adj:+.1f}" for src, adj in top)
    else:
        adj_s = "none"

    cds = data.get("active_cooldowns") or []
    if cds:
        cd_s = ", ".join(
            f"{c.get('source')} ({c.get('remaining_minutes', '?')}m)"
            for c in cds
        )
    else:
        cd_s = "none"

    rec_min = recs.get("min_score")
    rec_alpha = recs.get("alpha_min_score")
    eff_min = eff.get("min_score")
    eff_alpha = eff.get("alpha_min_score")
    rec_min_s = str(rec_min) if rec_min is not None else "?"
    rec_alpha_s = f"{float(rec_alpha):.2f}" if rec_alpha is not None else "?"
    eff_part = ""
    if eff.get("auto_apply") and (eff_min is not None or eff_alpha is not None):
        eff_part = f" | effective {eff_min}/{eff_alpha}"

    cold = " (cold-start)" if data.get("learning_cold_start") else ""
    sample = data.get("learning_sample_size") or 0

    j = data.get("journal") or {}
    j_status = str(j.get("status") or "unknown")
    if j_status == "stale":
        stale = ", ".join(j.get("stale") or []) or "?"
        ages = j.get("loops") or {}
        detail = []
        for name in (j.get("stale") or []):
            age = (ages.get(name) or {}).get("age_seconds")
            detail.append(f"{name} {age/3600:.1f}h" if isinstance(age, (int, float)) and age >= 3600
                          else f"{name} {age:.0f}s" if isinstance(age, (int, float)) else name)
        journal_line = f"⚠️ <b>STALE</b>: {', '.join(detail) or stale} — not collecting"
    elif j_status == "ok":
        journal_line = "Loops: ok"
    else:
        journal_line = f"Loops: {j_status}"
    cands = j.get("candidates")
    if cands is not None:
        journal_line += f" | candidates {cands}"
        if cands == 0:
            journal_line += " (nothing recorded)"

    lines = [
        f"<b>Maineiac Digest</b> ({hours:g}h){cold}",
        journal_line,
        f"Equity ({mode}): {equity_s} | PnL: {pnl_s}",
        f"Closed: {ws.get('trades', 0)} | WR: {ws.get('win_rate', 0)}% | "
        f"PnL: {float(ws.get('total_pnl_sol') or 0):+.4f} SOL",
        f"Top adj: {adj_s}",
        f"Source CD: {cd_s}",
        f"Risk: {risk_state} | DD {dd_s} | streak {streak_s} | size {size_s}"
        + (f" | gov CD {cd_rem}m" if cd_rem else ""),
        f"Advisory: MIN_SCORE={rec_min_s} ALPHA_MIN={rec_alpha_s}{eff_part}",
        f"Sample: {sample}",
    ]
    return "\n".join(lines)


async def send_learning_digest(
    *,
    force: bool = False,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Build + send digest via Telegram.
    Returns status dict; never raises to callers.
    force=True sends even when LEARNING_DIGEST_ENABLED is false (manual API).
    """
    global _telegram_skip_logged
    try:
        from bot.notifications import send_telegram, telegram_configured

        if not force and not LEARNING_DIGEST_ENABLED:
            return {"ok": True, "sent": False, "skipped": "disabled"}

        data = payload if payload is not None else build_digest_payload()
        message = build_digest_message(data)

        if not telegram_configured():
            if not _telegram_skip_logged:
                print(
                    "[DIGEST] Telegram not configured "
                    "(TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID) — digest send skipped"
                )
                _telegram_skip_logged = True
            return {
                "ok": True,
                "sent": False,
                "skipped": "telegram_not_configured",
                "message": message,
                "payload": data,
            }

        sent = await send_telegram(message)
        return {
            "ok": True,
            "sent": bool(sent),
            "message": message,
            "payload": data,
        }
    except Exception as e:
        return {"ok": False, "sent": False, "error": str(e)}


def digest_interval_seconds() -> float:
    """Schedule period: INTERVAL_MINUTES override, else HOURS * 3600."""
    from bot.config import LEARNING_DIGEST_INTERVAL_MINUTES

    if LEARNING_DIGEST_INTERVAL_MINUTES and LEARNING_DIGEST_INTERVAL_MINUTES > 0:
        return float(LEARNING_DIGEST_INTERVAL_MINUTES) * 60.0
    hours = max(0.01, float(LEARNING_DIGEST_HOURS or 24))
    return hours * 3600.0
