"""
risk_governor.py — Learning-aware risk governor

Uses closed-trade history (equity curve / PnL) to tighten risk when
drawdowns or losing streaks appear:

  - Rolling peak-to-trough drawdown from the equity curve
  - Consecutive losing-streak count (most recent closed trades)
  - When thresholds hit: cut buy-size multiplier, reduce effective max
    open positions, and pause auto-snipe until a cooldown expires
  - Recovery (metrics below thresholds AND cooldown cleared) restores
    normal limits

Respects paper mode; never bypasses the dual live gate
(PAPER_MODE=false + CONFIRM_LIVE=YES). Soft limits only — does not
rewrite .env.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from bot.config import (
    RISK_GOVERNOR_ENABLED,
    RISK_MAX_DRAWDOWN_SOL,
    RISK_LOSS_STREAK,
    RISK_COOLDOWN_MINUTES,
    RISK_SIZE_MULTIPLIER_FLOOR,
    RISK_MAX_OPEN_POSITIONS,
    RISK_STRESSED_MAX_OPEN,
    LEARNING_WINDOW,
    LEARNING_WINDOW_DAYS,
    PAPER_STARTING_SOL,
)

_COOLDOWN_KEY = "risk_gov_cooldown_until"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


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


def _filter_window(rows: list[dict]) -> list[dict]:
    if not rows:
        return []
    cutoff = _utcnow() - timedelta(days=max(1, LEARNING_WINDOW_DAYS))
    filtered = []
    for r in rows:
        closed = _parse_iso(r.get("closed_at"))
        if closed is not None and closed < cutoff:
            continue
        filtered.append(r)
    return filtered[: max(1, LEARNING_WINDOW)]


def compute_drawdown_sol(rows: list[dict], starting_equity: float | None = None) -> dict[str, float]:
    """
    Peak-to-trough drawdown from cumulative closed-trade equity.
    Returns current_drawdown_sol, peak_equity_sol, equity_sol.
    """
    start = float(PAPER_STARTING_SOL if starting_equity is None else starting_equity)
    if not rows:
        return {
            "drawdown_sol": 0.0,
            "peak_equity_sol": round(start, 6),
            "equity_sol": round(start, 6),
        }
    ordered = sorted(
        rows,
        key=lambda r: (_parse_iso(r.get("closed_at")) or datetime.min, r.get("feature_id") or 0),
    )
    equity = start
    peak = start
    max_dd = 0.0
    for r in ordered:
        equity += float(r.get("pnl_sol") or 0)
        if equity > peak:
            peak = equity
        dd = peak - equity
        if dd > max_dd:
            max_dd = dd
    current_dd = max(0.0, peak - equity)
    return {
        "drawdown_sol": round(current_dd, 6),
        "peak_drawdown_sol": round(max_dd, 6),
        "peak_equity_sol": round(peak, 6),
        "equity_sol": round(equity, 6),
    }


def compute_loss_streak(rows: list[dict]) -> int:
    """Consecutive losses counting backward from the most recent closed trade."""
    if not rows:
        return 0
    ordered = sorted(
        rows,
        key=lambda r: (_parse_iso(r.get("closed_at")) or datetime.min, r.get("feature_id") or 0),
    )
    streak = 0
    for r in reversed(ordered):
        is_loss = (not r.get("is_win")) and float(r.get("pnl_sol") or 0) <= 0
        if is_loss:
            streak += 1
        else:
            break
    return streak


def _get_cooldown_until() -> datetime | None:
    try:
        from bot import database as db
        ts = float(db.get_learned_weight(_COOLDOWN_KEY, 0.0) or 0.0)
        if ts <= 0:
            return None
        return datetime.fromtimestamp(ts, tz=timezone.utc).replace(tzinfo=None)
    except Exception:
        return None


def _set_cooldown_until(until: datetime | None) -> None:
    try:
        from bot import database as db
        if until is None:
            db.upsert_learned_weight(_COOLDOWN_KEY, 0.0, meta="risk_governor")
            return
        aware = until if until.tzinfo else until.replace(tzinfo=timezone.utc)
        db.upsert_learned_weight(
            _COOLDOWN_KEY,
            float(aware.timestamp()),
            meta="risk_governor",
        )
    except Exception:
        pass


def _load_rows() -> list[dict]:
    try:
        from bot import database as db
        from bot import config as _cfg
        raw = db.get_joined_closed_trades(
            limit=max(LEARNING_WINDOW * 3, 200),
            mode="paper" if _cfg.is_paper_mode() else "live",
            include_sim=bool(getattr(_cfg, "LEARNING_INCLUDE_SIM", False)),
        )
        return _filter_window(raw)
    except Exception:
        return []


def evaluate(rows: list[dict] | None = None) -> dict[str, Any]:
    """
    Recompute governor state from closed trades.
    Persists cooldown timestamp when newly triggered.
    """
    if not RISK_GOVERNOR_ENABLED:
        return {
            "ok": True,
            "enabled": False,
            "stressed": False,
            "paused_auto": False,
            "size_multiplier": 1.0,
            "max_open_positions": int(RISK_MAX_OPEN_POSITIONS),
            "drawdown_sol": 0.0,
            "loss_streak": 0,
            "cooldown_until": None,
            "cooldown_remaining_minutes": 0,
            "reason": "disabled",
        }

    trade_rows = rows if rows is not None else _load_rows()
    dd_info = compute_drawdown_sol(trade_rows)
    streak = compute_loss_streak(trade_rows)
    drawdown = float(dd_info["drawdown_sol"])

    dd_hit = drawdown >= float(RISK_MAX_DRAWDOWN_SOL) and float(RISK_MAX_DRAWDOWN_SOL) > 0
    streak_hit = streak >= int(RISK_LOSS_STREAK) and int(RISK_LOSS_STREAK) > 0
    stressed = dd_hit or streak_hit

    reasons: list[str] = []
    if dd_hit:
        reasons.append(f"drawdown {drawdown:.4f} >= {RISK_MAX_DRAWDOWN_SOL}")
    if streak_hit:
        reasons.append(f"loss streak {streak} >= {RISK_LOSS_STREAK}")

    now = _utcnow()
    until = _get_cooldown_until()
    in_cooldown = bool(until and until > now)

    if stressed and not in_cooldown:
        until = now + timedelta(minutes=max(1, int(RISK_COOLDOWN_MINUTES)))
        _set_cooldown_until(until)
        in_cooldown = True
    elif not stressed and until and until <= now:
        _set_cooldown_until(None)
        until = None
        in_cooldown = False

    # Restricted while stressed OR still inside an active cooldown window
    restricted = stressed or in_cooldown
    floor = max(0.0, min(1.0, float(RISK_SIZE_MULTIPLIER_FLOOR)))
    size_mult = floor if restricted else 1.0
    max_open = (
        max(1, int(RISK_STRESSED_MAX_OPEN))
        if restricted
        else max(1, int(RISK_MAX_OPEN_POSITIONS))
    )
    paused_auto = restricted

    remaining = 0
    if in_cooldown and until:
        remaining = max(0, int((until - now).total_seconds() // 60))

    return {
        "ok": True,
        "enabled": True,
        "stressed": stressed,
        "restricted": restricted,
        "paused_auto": paused_auto,
        "size_multiplier": round(size_mult, 4),
        "max_open_positions": max_open,
        "base_max_open_positions": int(RISK_MAX_OPEN_POSITIONS),
        "stressed_max_open_positions": int(RISK_STRESSED_MAX_OPEN),
        "drawdown_sol": drawdown,
        "peak_drawdown_sol": float(dd_info.get("peak_drawdown_sol") or drawdown),
        "equity_sol": float(dd_info["equity_sol"]),
        "peak_equity_sol": float(dd_info["peak_equity_sol"]),
        "loss_streak": streak,
        "thresholds": {
            "max_drawdown_sol": float(RISK_MAX_DRAWDOWN_SOL),
            "loss_streak": int(RISK_LOSS_STREAK),
            "cooldown_minutes": int(RISK_COOLDOWN_MINUTES),
            "size_multiplier_floor": floor,
        },
        "cooldown_until": until.isoformat() if (in_cooldown and until) else None,
        "cooldown_remaining_minutes": remaining,
        "reason": "; ".join(reasons) if reasons else ("cooldown" if in_cooldown else "ok"),
        "sample_size": len(trade_rows),
        "updated_at": now.isoformat(),
    }


def get_state() -> dict[str, Any]:
    """API payload for GET /risk (and embedded in /learning)."""
    try:
        return evaluate()
    except Exception as e:
        return {
            "ok": False,
            "enabled": RISK_GOVERNOR_ENABLED,
            "error": str(e),
            "paused_auto": False,
            "size_multiplier": 1.0,
            "max_open_positions": int(RISK_MAX_OPEN_POSITIONS),
            "drawdown_sol": 0.0,
            "loss_streak": 0,
            "cooldown_until": None,
        }


def get_size_multiplier() -> float:
    if not RISK_GOVERNOR_ENABLED:
        return 1.0
    try:
        return float(evaluate().get("size_multiplier") or 1.0)
    except Exception:
        return 1.0


def apply_size_multiplier(amount_sol: float) -> float:
    """Scale a buy size by the governor multiplier (never below a tiny epsilon)."""
    try:
        mult = get_size_multiplier()
        out = float(amount_sol) * mult
        return max(0.0, round(out, 9))
    except Exception:
        return float(amount_sol)


def get_max_open_positions() -> int:
    if not RISK_GOVERNOR_ENABLED:
        return max(1, int(RISK_MAX_OPEN_POSITIONS))
    try:
        return int(evaluate().get("max_open_positions") or RISK_MAX_OPEN_POSITIONS)
    except Exception:
        return max(1, int(RISK_MAX_OPEN_POSITIONS))


def open_position_count() -> int:
    try:
        from bot import state
        return len(state.get_positions())
    except Exception:
        return 0


def can_open_new_position() -> bool:
    """False when open positions already at/above effective max."""
    if not RISK_GOVERNOR_ENABLED:
        return True
    try:
        return open_position_count() < get_max_open_positions()
    except Exception:
        return True


def should_allow_auto_snipe() -> bool:
    """
    False when governor has paused auto entries (drawdown/streak/cooldown).
    Manual snipes are not blocked by this flag (callers decide).
    """
    if not RISK_GOVERNOR_ENABLED:
        return True
    try:
        st = evaluate()
        if st.get("paused_auto"):
            return False
        return can_open_new_position()
    except Exception:
        return True


def check_before_buy(auto: bool = True) -> tuple[bool, str, float]:
    """
    Pre-buy gate used by scanner/alpha/copier/sniper.

    Returns (allowed, reason, size_multiplier).
    Never inspects or bypasses live/paper dual gate — callers keep that.
    """
    if not RISK_GOVERNOR_ENABLED:
        return True, "governor_disabled", 1.0
    try:
        st = evaluate()
        mult = float(st.get("size_multiplier") or 1.0)
        if auto and st.get("paused_auto"):
            return False, f"risk_governor_paused: {st.get('reason')}", mult
        if not can_open_new_position():
            return (
                False,
                f"max_open_positions={st.get('max_open_positions')} reached",
                mult,
            )
        return True, st.get("reason") or "ok", mult
    except Exception as e:
        return True, f"governor_error:{e}", 1.0


def on_trade_closed() -> None:
    """Refresh after a closed trade. Never raises."""
    if not RISK_GOVERNOR_ENABLED:
        return
    try:
        evaluate()
    except Exception:
        pass
