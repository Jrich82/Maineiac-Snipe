"""
limits.py — Hard loss limits

Three caps enforced on every buy, in every mode, from every entry path
(scanner auto-snipe, alpha, copier, manual /snipe), *before* the paper/live
branch in sniper.execute_snipe:

  MAX_POSITION_SOL        — a single buy may not exceed this
  MAX_TOTAL_EXPOSURE_SOL  — open positions (same mode) + this buy may not exceed this
  MAX_DAILY_LOSS_SOL      — once realized SELL PnL for the UTC day is at or below
                            -MAX_DAILY_LOSS_SOL, no more buys until the day rolls over

Unlike the risk governor these are not soft, not learning-driven, and cannot
be turned off by env (see config._positive_float). The daily key is the
trades table itself, so the cap survives restarts. Sim rows are excluded.
"""

from __future__ import annotations

from datetime import datetime, timezone

from bot import config as cfg


def _today_prefix() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def open_exposure_sol(positions: list[dict] | None = None, is_paper: bool | None = None) -> float:
    """Sum of amount_sol across open positions in the given mode."""
    from bot import state
    paper = cfg.is_paper_mode() if is_paper is None else is_paper
    rows = state.get_positions() if positions is None else positions
    return float(sum(
        float(p.get("amount_sol") or 0)
        for p in rows
        if bool(p.get("paper", paper)) == paper
    ))


def realized_pnl_today_sol(is_paper: bool | None = None) -> float:
    from bot import database as db
    paper = cfg.is_paper_mode() if is_paper is None else is_paper
    return db.get_realized_pnl_for_day(_today_prefix(), is_paper=paper)


def check_buy(amount_sol: float, *, positions: list[dict] | None = None, is_paper: bool | None = None) -> tuple[bool, str]:
    """
    Return (allowed, reason). Reason is a short human-readable string; when
    allowed it summarizes remaining headroom.
    """
    paper = cfg.is_paper_mode() if is_paper is None else is_paper
    try:
        amount = float(amount_sol)
    except (TypeError, ValueError):
        return False, f"invalid buy amount {amount_sol!r}"
    if not (amount > 0):
        return False, f"buy amount must be positive (got {amount})"

    if amount > cfg.MAX_POSITION_SOL:
        return False, f"buy {amount:.4f} SOL exceeds MAX_POSITION_SOL={cfg.MAX_POSITION_SOL}"

    exposure = open_exposure_sol(positions, is_paper=paper)
    if exposure + amount > cfg.MAX_TOTAL_EXPOSURE_SOL:
        return False, (
            f"open exposure {exposure:.4f} + buy {amount:.4f} SOL exceeds "
            f"MAX_TOTAL_EXPOSURE_SOL={cfg.MAX_TOTAL_EXPOSURE_SOL}"
        )

    pnl_today = realized_pnl_today_sol(is_paper=paper)
    if pnl_today <= -cfg.MAX_DAILY_LOSS_SOL:
        return False, (
            f"realized loss today {pnl_today:.4f} SOL hit MAX_DAILY_LOSS_SOL={cfg.MAX_DAILY_LOSS_SOL}; "
            f"no more buys until 00:00 UTC"
        )

    return True, (
        f"ok: exposure {exposure + amount:.4f}/{cfg.MAX_TOTAL_EXPOSURE_SOL} SOL, "
        f"day pnl {pnl_today:+.4f}/-{cfg.MAX_DAILY_LOSS_SOL} SOL"
    )


def get_state() -> dict:
    """Payload for GET /limits."""
    paper = cfg.is_paper_mode()
    exposure = open_exposure_sol(is_paper=paper)
    pnl_today = realized_pnl_today_sol(is_paper=paper)
    return {
        "mode": "paper" if paper else "live",
        "max_position_sol": cfg.MAX_POSITION_SOL,
        "max_total_exposure_sol": cfg.MAX_TOTAL_EXPOSURE_SOL,
        "max_daily_loss_sol": cfg.MAX_DAILY_LOSS_SOL,
        "open_exposure_sol": round(exposure, 6),
        "exposure_headroom_sol": round(max(0.0, cfg.MAX_TOTAL_EXPOSURE_SOL - exposure), 6),
        "realized_pnl_today_sol": round(pnl_today, 6),
        "daily_loss_headroom_sol": round(max(0.0, cfg.MAX_DAILY_LOSS_SOL + pnl_today), 6),
        "daily_loss_hit": pnl_today <= -cfg.MAX_DAILY_LOSS_SOL,
        "utc_day": _today_prefix(),
    }
