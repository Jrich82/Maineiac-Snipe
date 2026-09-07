"""
learner.py — Continuous learning from closed trade history

Interpretable v2+ (no ML frameworks):
  - Aggregates win rate / expectancy by source, score buckets, hour_utc, day_of_week
  - Per-wallet stats for copy trades + soft wallet score adjustments
  - Toxic source cooldown: pause auto-entries when expectancy is too low
  - Updates soft source score adjustments (boost/penalty in filter points)
  - Exposes recommendations for MIN_SCORE / ALPHA_MIN_SCORE
  - Optional capped auto-apply of those thresholds at runtime (never rewrites .env)
  - Equity curve from closed-trade PnL for the dashboard
  - Cold-start safe: fewer than LEARNING_MIN_TRADES → keep config defaults

Soft adjustments are applied at scoring time (see apply_source_adjustment /
apply_wallet_adjustment). Threshold recommendations never rewrite .env;
auto-apply only nudges runtime effective gates within LEARNING_AUTO_APPLY_CAP.
"""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any

from bot.config import (
    LEARNING_ENABLED,
    LEARNING_MIN_TRADES,
    LEARNING_WINDOW,
    LEARNING_WINDOW_DAYS,
    LEARNING_MAX_SOFT_ADJUST,
    LEARNING_AUTO_APPLY_THRESHOLDS,
    LEARNING_AUTO_APPLY_CAP,
    LEARNING_SOURCE_COOLDOWN_MINUTES,
    LEARNING_SOURCE_TOXIC_EXPECTANCY,
    LEARNING_SOURCE_TOXIC_MIN_TRADES,
    LEARNING_WALLET_MIN_TRADES,
    LEARNING_MAX_WALLET_SOFT_ADJUST,
    MIN_SCORE,
    ALPHA_MIN_SCORE,
    PAPER_STARTING_SOL,
)


# Normalize known source labels
_SOURCE_ALIASES = {
    "pump.fun": "pump",
    "pump": "pump",
    "maineiac-alpha": "alpha",
    "alpha": "alpha",
    "copy": "copy",
    "manual": "manual",
    "unknown": "unknown",
}


def normalize_source(source: str | None) -> str:
    raw = (source or "unknown").strip().lower()
    return _SOURCE_ALIASES.get(raw, raw or "unknown")


def normalize_wallet(wallet: str | None) -> str:
    """Normalize copy-trade wallet address for keys/stats."""
    return (wallet or "").strip()


def _wallet_from_row(row: dict) -> str:
    """Prefer copy_wallet column; fall back to legacy feature keys."""
    return normalize_wallet(
        row.get("copy_wallet")
        or row.get("wallet")
        or row.get("copy_source_wallet")
    )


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
    """Apply rolling window: last LEARNING_WINDOW trades AND within LEARNING_WINDOW_DAYS."""
    if not rows:
        return []
    cutoff = datetime.utcnow() - timedelta(days=max(1, LEARNING_WINDOW_DAYS))
    filtered = []
    for r in rows:
        closed = _parse_iso(r.get("closed_at"))
        if closed is not None and closed < cutoff:
            continue
        filtered.append(r)
    return filtered[: max(1, LEARNING_WINDOW)]


def _stats_for(rows: list[dict]) -> dict[str, Any]:
    n = len(rows)
    if n == 0:
        return {
            "trades": 0,
            "wins": 0,
            "losses": 0,
            "win_rate": 0.0,
            "expectancy_sol": 0.0,
            "avg_pnl_pct": 0.0,
            "total_pnl_sol": 0.0,
        }
    wins = sum(1 for r in rows if r.get("is_win") or (r.get("pnl_sol") or 0) > 0)
    losses = n - wins
    total_pnl = sum(float(r.get("pnl_sol") or 0) for r in rows)
    avg_pct = sum(float(r.get("pnl_pct") or 0) for r in rows) / n
    return {
        "trades": n,
        "wins": wins,
        "losses": losses,
        "win_rate": round(wins / n * 100.0, 1),
        "expectancy_sol": round(total_pnl / n, 6),
        "avg_pnl_pct": round(avg_pct, 2),
        "total_pnl_sol": round(total_pnl, 6),
    }


def _score_bucket(score: float) -> str:
    s = float(score or 0)
    if s < 50:
        return "0-49"
    if s < 65:
        return "50-64"
    if s < 75:
        return "65-74"
    if s < 85:
        return "75-84"
    return "85-100"




def _hour_bucket(hour) -> str:
    try:
        h = int(hour)
    except Exception:
        return "unknown"
    if h < 0 or h > 23:
        return "unknown"
    # 4-hour blocks for interpretable slices
    start = (h // 4) * 4
    return f"{start:02d}-{start + 3:02d}"


def _dow_name(dow) -> str:
    names = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
    try:
        i = int(dow)
        if 0 <= i <= 6:
            return names[i]
    except Exception:
        pass
    return "unknown"


def _liquidity_bucket(liq: float, mc: float = 0) -> str:
    """Prefer explicit liquidity; fall back to market_cap magnitude."""
    try:
        v = float(liq or 0)
    except Exception:
        v = 0.0
    if v <= 0:
        try:
            v = float(mc or 0)
        except Exception:
            v = 0.0
        if v <= 0:
            return "unknown"
        # treat MC as proxy buckets (USD)
        if v < 5_000:
            return "mc_<5k"
        if v < 20_000:
            return "mc_5k-20k"
        if v < 50_000:
            return "mc_20k-50k"
        return "mc_50k+"
    if v < 10:
        return "liq_<10"
    if v < 50:
        return "liq_10-50"
    if v < 200:
        return "liq_50-200"
    return "liq_200+"


def build_equity_curve(
    rows: list[dict],
    starting_equity: float | None = None,
) -> list[dict[str, Any]]:
    """
    Cumulative equity series from closed trades (oldest → newest).
    Each point: {t: closed_at ISO, equity_sol: float}.
    """
    start = float(PAPER_STARTING_SOL if starting_equity is None else starting_equity)
    if not rows:
        return []
    ordered = sorted(
        rows,
        key=lambda r: (_parse_iso(r.get("closed_at")) or datetime.min, r.get("feature_id") or 0),
    )
    equity = start
    points: list[dict[str, Any]] = []
    for r in ordered:
        equity += float(r.get("pnl_sol") or 0)
        t = r.get("closed_at") or ""
        points.append({"t": t, "equity_sol": round(equity, 6)})
    return points


def _clamp_toward(base: float, target: float, cap: float) -> float:
    """Move base toward target but never more than +/- cap from base."""
    cap = abs(float(cap))
    lo, hi = float(base) - cap, float(base) + cap
    return max(lo, min(hi, float(target)))


def get_effective_min_score(base: int | float | None = None) -> int:
    """
    Runtime MIN_SCORE used for auto-snipe gating.
    When LEARNING_AUTO_APPLY_THRESHOLDS is false (default), returns config/base MIN_SCORE.
    When true, softly nudges toward the stored recommendation within +/- CAP.
    Never rewrites .env.

    Optional ``base`` lets callers pass their module-level MIN_SCORE (for tests).
    """
    from bot import config as cfg
    b = int(cfg.MIN_SCORE if base is None else base)
    if not cfg.LEARNING_ENABLED or not cfg.LEARNING_AUTO_APPLY_THRESHOLDS:
        return b
    try:
        from bot import database as db
        sample = float(db.get_learned_weight("sample_size", 0) or 0)
        if sample < cfg.LEARNING_MIN_TRADES:
            return b
        rec = float(db.get_learned_weight("rec_min_score", b))
        return int(round(_clamp_toward(b, rec, cfg.LEARNING_AUTO_APPLY_CAP)))
    except Exception:
        return b


def get_effective_alpha_min_score(base: float | None = None) -> float:
    """Runtime ALPHA_MIN_SCORE with optional capped auto-apply. Never rewrites .env."""
    from bot import config as cfg
    b = float(cfg.ALPHA_MIN_SCORE if base is None else base)
    if not cfg.LEARNING_ENABLED or not cfg.LEARNING_AUTO_APPLY_THRESHOLDS:
        return b
    try:
        from bot import database as db
        sample = float(db.get_learned_weight("sample_size", 0) or 0)
        if sample < cfg.LEARNING_MIN_TRADES:
            return b
        rec = float(db.get_learned_weight("rec_alpha_min_score", b))
        return round(_clamp_toward(b, rec, cfg.LEARNING_AUTO_APPLY_CAP), 4)
    except Exception:
        return b


def update_from_history() -> dict[str, Any]:
    """
    Recompute weights + recommendations from the rolling closed-trade window.
    Safe on cold start / empty DB. Never raises to callers (returns status dict).
    """
    try:
        return _update_from_history_inner()
    except Exception as e:
        return {
            "ok": False,
            "error": str(e),
            "enabled": LEARNING_ENABLED,
            "sample_size": 0,
            "cold_start": True,
        }


def _update_from_history_inner() -> dict[str, Any]:
    from bot import database as db

    if not LEARNING_ENABLED:
        return {
            "ok": True,
            "enabled": False,
            "sample_size": 0,
            "cold_start": True,
            "message": "Learning disabled (LEARNING_ENABLED=false)",
        }

    # Fetch more than window so day filter can shrink
    from bot import config as _cfg
    raw = db.get_joined_closed_trades(
        limit=max(LEARNING_WINDOW * 3, 200),
        mode="paper" if _cfg.is_paper_mode() else "live",
        include_sim=bool(getattr(_cfg, "LEARNING_INCLUDE_SIM", False)),
    )
    rows = _filter_window(raw)
    sample = len(rows)
    cold = sample < LEARNING_MIN_TRADES

    by_source: dict[str, list] = defaultdict(list)
    by_bucket: dict[str, list] = defaultdict(list)
    by_hour: dict[str, list] = defaultdict(list)
    by_dow: dict[str, list] = defaultdict(list)
    by_liq: dict[str, list] = defaultdict(list)
    by_wallet: dict[str, list] = defaultdict(list)
    for r in rows:
        src = normalize_source(r.get("source"))
        by_source[src].append(r)
        by_bucket[_score_bucket(r.get("filter_score"))].append(r)
        hour = r.get("hour_utc")
        if hour is None:
            opened = _parse_iso(r.get("opened_at"))
            hour = opened.hour if opened else None
        by_hour[_hour_bucket(hour)].append(r)
        dow = r.get("day_of_week")
        if dow is None:
            opened = _parse_iso(r.get("opened_at"))
            dow = opened.weekday() if opened else None
        by_dow[_dow_name(dow)].append(r)
        by_liq[_liquidity_bucket(r.get("liquidity"), r.get("market_cap"))].append(r)
        # Wallet-level stats for copy trades (and any row that carried a wallet)
        w = _wallet_from_row(r)
        if w and src == "copy":
            by_wallet[w].append(r)

    overall = _stats_for(rows)
    per_source = {s: _stats_for(rs) for s, rs in sorted(by_source.items())}
    per_bucket = {b: _stats_for(rs) for b, rs in sorted(by_bucket.items())}
    per_hour = {h: _stats_for(rs) for h, rs in sorted(by_hour.items())}
    per_day_of_week = {d: _stats_for(rs) for d, rs in sorted(by_dow.items())}
    per_liquidity = {k: _stats_for(rs) for k, rs in sorted(by_liq.items())}
    per_wallet = {w: _stats_for(rs) for w, rs in sorted(by_wallet.items())}

    # Soft source adjustments: relative to overall expectancy
    # Positive expectancy sources get a small boost; losers get a penalty.
    max_adj = abs(float(LEARNING_MAX_SOFT_ADJUST))
    source_adjustments: dict[str, float] = {}
    baseline = overall["expectancy_sol"] if sample else 0.0

    for src, st in per_source.items():
        if cold or st["trades"] < max(3, LEARNING_MIN_TRADES // 3):
            source_adjustments[src] = 0.0
            continue
        # Map expectancy delta → soft points (scale ~0.05 SOL ≈ 1 point)
        delta = st["expectancy_sol"] - baseline
        # Also nudge by win-rate vs overall
        wr_delta = (st["win_rate"] - overall["win_rate"]) / 100.0
        raw_adj = (delta / 0.05) + (wr_delta * 4.0)
        adj = max(-max_adj, min(max_adj, round(raw_adj, 2)))
        source_adjustments[src] = adj

    # Ensure known sources exist
    for src in ("pump", "alpha", "copy", "manual"):
        source_adjustments.setdefault(src, 0.0)

    # Per-wallet soft adjustments (copy trades only)
    max_w_adj = abs(float(LEARNING_MAX_WALLET_SOFT_ADJUST))
    wallet_adjustments: dict[str, float] = {}
    min_w = max(1, int(LEARNING_WALLET_MIN_TRADES))
    for w, st in per_wallet.items():
        if cold or st["trades"] < min_w:
            wallet_adjustments[w] = 0.0
            continue
        delta = st["expectancy_sol"] - baseline
        wr_delta = (st["win_rate"] - overall["win_rate"]) / 100.0
        raw_adj = (delta / 0.05) + (wr_delta * 4.0)
        wallet_adjustments[w] = max(-max_w_adj, min(max_w_adj, round(raw_adj, 2)))

    recommendations = _build_recommendations(per_source, per_bucket, overall, cold)

    # Persist weights (never overwrite .env)
    now_meta = json.dumps({
        "sample_size": sample,
        "cold_start": cold,
        "overall_expectancy": overall["expectancy_sol"],
    })
    for src, adj in source_adjustments.items():
        db.upsert_learned_weight(f"source_adj:{src}", adj, meta=now_meta)

    for w, adj in wallet_adjustments.items():
        db.upsert_learned_weight(f"wallet_adj:{w}", adj, meta=now_meta)

    # Toxic source cooldowns — pause auto-entries while active
    source_cooldowns = _update_source_cooldowns(db, per_source, cold, now_meta)

    db.upsert_learned_weight(
        "rec_min_score",
        float(recommendations["min_score"]),
        meta=now_meta,
    )
    db.upsert_learned_weight(
        "rec_alpha_min_score",
        float(recommendations["alpha_min_score"]),
        meta=now_meta,
    )
    db.upsert_learned_weight("sample_size", float(sample), meta=now_meta)

    equity_curve = build_equity_curve(rows)
    effective = {
        "min_score": get_effective_min_score(),
        "alpha_min_score": get_effective_alpha_min_score(),
        "auto_apply": bool(LEARNING_AUTO_APPLY_THRESHOLDS),
        "auto_apply_cap": float(LEARNING_AUTO_APPLY_CAP),
        "config_min_score": int(MIN_SCORE),
        "config_alpha_min_score": float(ALPHA_MIN_SCORE),
        "rewrites_env": False,
    }
    # Persist effective snapshot for transparency (still not .env)
    db.upsert_learned_weight("effective_min_score", float(effective["min_score"]), meta=now_meta)
    db.upsert_learned_weight(
        "effective_alpha_min_score", float(effective["alpha_min_score"]), meta=now_meta
    )

    return {
        "ok": True,
        "enabled": True,
        "sample_size": sample,
        "cold_start": cold,
        "min_trades": LEARNING_MIN_TRADES,
        "window": LEARNING_WINDOW,
        "window_days": LEARNING_WINDOW_DAYS,
        "overall": overall,
        "per_source": per_source,
        "per_score_bucket": per_bucket,
        "per_hour": per_hour,
        "per_day_of_week": per_day_of_week,
        "per_liquidity": per_liquidity,
        "per_wallet": per_wallet,
        "wallet_adjustments": wallet_adjustments,
        "source_adjustments": source_adjustments,
        "source_cooldowns": source_cooldowns,
        "cooldown_config": {
            "minutes": int(LEARNING_SOURCE_COOLDOWN_MINUTES),
            "toxic_expectancy": float(LEARNING_SOURCE_TOXIC_EXPECTANCY),
            "toxic_min_trades": int(LEARNING_SOURCE_TOXIC_MIN_TRADES),
            "wallet_min_trades": int(LEARNING_WALLET_MIN_TRADES),
        },
        "recommendations": recommendations,
        "effective_thresholds": effective,
        "equity_curve": equity_curve,
        "updated_at": datetime.utcnow().isoformat(),
    }


def _build_recommendations(
    per_source: dict,
    per_bucket: dict,
    overall: dict,
    cold: bool,
) -> dict[str, Any]:
    """Recommend thresholds from score-bucket expectancy. Does not apply them."""
    rec_min = int(MIN_SCORE)
    rec_alpha = float(ALPHA_MIN_SCORE)
    notes = []

    if cold:
        notes.append(
            f"Cold start: need {LEARNING_MIN_TRADES} closed trades "
            f"(have {overall.get('trades', 0)}). Using config defaults."
        )
        return {
            "min_score": rec_min,
            "alpha_min_score": rec_alpha,
            "notes": notes,
            "applied_soft_adjustments": True,
            "rewrites_env": False,
            "auto_apply_enabled": bool(LEARNING_AUTO_APPLY_THRESHOLDS),
            "auto_apply_cap": float(LEARNING_AUTO_APPLY_CAP),
        }

    # Prefer the lowest bucket with non-negative expectancy and >= 3 trades
    bucket_order = ["50-64", "65-74", "75-84", "85-100", "0-49"]
    floor_map = {"0-49": 50, "50-64": 55, "65-74": 65, "75-84": 75, "85-100": 85}
    chosen = None
    for b in bucket_order:
        st = per_bucket.get(b)
        if not st or st["trades"] < 3:
            continue
        if st["expectancy_sol"] >= 0 and st["win_rate"] >= 40:
            chosen = b
            break
    if chosen:
        rec_min = floor_map.get(chosen, int(MIN_SCORE))
        notes.append(
            f"Score bucket {chosen} looks viable "
            f"(expectancy {per_bucket[chosen]['expectancy_sol']:+.4f} SOL) "
            f"→ recommend MIN_SCORE={rec_min}."
        )
    else:
        notes.append("No clear winning score bucket yet — keep current MIN_SCORE.")

    # Alpha: if alpha source underperforms badly, suggest raising gate
    alpha = per_source.get("alpha")
    if alpha and alpha["trades"] >= 3:
        if alpha["expectancy_sol"] < 0 and alpha["win_rate"] < 40:
            rec_alpha = min(10.0, max(float(ALPHA_MIN_SCORE), float(ALPHA_MIN_SCORE) + 0.5))
            notes.append(
                f"Alpha source weak (WR {alpha['win_rate']}%) "
                f"→ recommend ALPHA_MIN_SCORE={rec_alpha}."
            )
        elif alpha["expectancy_sol"] > 0 and alpha["win_rate"] >= 50:
            rec_alpha = max(1.0, min(float(ALPHA_MIN_SCORE), float(ALPHA_MIN_SCORE)))
            notes.append("Alpha source healthy — keep / slightly ease ALPHA_MIN_SCORE.")

    if LEARNING_AUTO_APPLY_THRESHOLDS:
        notes.append(
            f"LEARNING_AUTO_APPLY_THRESHOLDS=true: runtime gates nudge toward "
            f"recommendations within ±{LEARNING_AUTO_APPLY_CAP} (never rewrites .env)."
        )
    else:
        notes.append(
            "Soft source boosts/penalties are applied at scoring time; "
            "threshold recommendations are advisory only (not written to .env). "
            "Set LEARNING_AUTO_APPLY_THRESHOLDS=true to soft-nudge runtime gates."
        )
    return {
        "min_score": rec_min,
        "alpha_min_score": rec_alpha,
        "notes": notes,
        "applied_soft_adjustments": True,
        "rewrites_env": False,
        "auto_apply_enabled": bool(LEARNING_AUTO_APPLY_THRESHOLDS),
        "auto_apply_cap": float(LEARNING_AUTO_APPLY_CAP),
    }



def _update_source_cooldowns(db, per_source: dict, cold: bool, now_meta: str) -> dict[str, Any]:
    """
    If a source expectancy is below LEARNING_SOURCE_TOXIC_EXPECTANCY over
    >= LEARNING_SOURCE_TOXIC_MIN_TRADES, start/refresh a cooldown lasting
    LEARNING_SOURCE_COOLDOWN_MINUTES. Clear when refreshed stats recover
    (or cooldown naturally expires).
    Persists until-epoch in learned_weights as source_cooldown_until:{src}.
    """
    now = datetime.utcnow()
    cooldown_secs = max(0, int(LEARNING_SOURCE_COOLDOWN_MINUTES)) * 60
    toxic_exp = float(LEARNING_SOURCE_TOXIC_EXPECTANCY)
    toxic_n = max(1, int(LEARNING_SOURCE_TOXIC_MIN_TRADES))
    out: dict[str, Any] = {}

    known = set(per_source.keys()) | {"pump", "alpha", "copy", "manual"}
    for src in sorted(known):
        key = f"source_cooldown_until:{src}"
        st = per_source.get(src) or {"trades": 0, "expectancy_sol": 0.0, "win_rate": 0.0}
        prev_until = float(db.get_learned_weight(key, 0.0) or 0.0)
        prev_dt = datetime.utcfromtimestamp(prev_until) if prev_until > 0 else None
        still_active = prev_dt is not None and prev_dt > now

        is_toxic = (
            not cold
            and int(st.get("trades") or 0) >= toxic_n
            and float(st.get("expectancy_sol") or 0) < toxic_exp
        )
        recovered = (
            int(st.get("trades") or 0) >= toxic_n
            and float(st.get("expectancy_sol") or 0) >= toxic_exp
        )

        until_dt = None
        reason = ""
        if is_toxic and cooldown_secs > 0:
            # Start or refresh cooldown from now
            until_dt = now + timedelta(seconds=cooldown_secs)
            reason = (
                f"expectancy {st['expectancy_sol']:+.4f} < {toxic_exp} "
                f"over {st['trades']} trades"
            )
            db.upsert_learned_weight(
                key,
                until_dt.timestamp(),
                meta=json.dumps({"reason": reason, **json.loads(now_meta)}),
            )
        elif recovered or (prev_until > 0 and not still_active):
            # Stats recovered or natural expiry → clear
            db.upsert_learned_weight(key, 0.0, meta=now_meta)
            until_dt = None
            reason = "cleared" if recovered else "expired"
        elif still_active:
            until_dt = prev_dt
            # Keep prior reason from meta if available
            try:
                weights = db.get_all_learned_weights()
                meta_raw = (weights.get(key) or {}).get("meta") or "{}"
                reason = json.loads(meta_raw).get("reason", "active cooldown")
            except Exception:
                reason = "active cooldown"

        active = until_dt is not None and until_dt > now
        remaining = 0
        if active and until_dt is not None:
            remaining = max(0, int((until_dt - now).total_seconds() // 60))
        out[src] = {
            "active": active,
            "until": until_dt.isoformat() if active and until_dt else None,
            "remaining_minutes": remaining if active else 0,
            "reason": reason if active else (reason if reason in ("cleared", "expired") else ""),
            "trades": int(st.get("trades") or 0),
            "expectancy_sol": float(st.get("expectancy_sol") or 0),
        }
    return out


def is_source_on_cooldown(source: str | None) -> bool:
    """True when toxic-source cooldown is active for this source."""
    if not LEARNING_ENABLED:
        return False
    try:
        from bot import database as db
        src = normalize_source(source)
        until = float(db.get_learned_weight(f"source_cooldown_until:{src}", 0.0) or 0.0)
        if until <= 0:
            return False
        return datetime.utcfromtimestamp(until) > datetime.utcnow()
    except Exception:
        return False


def get_source_cooldown_info(source: str | None = None) -> dict[str, Any]:
    """Active cooldowns map (all sources, or one if source given)."""
    try:
        summary = get_learning_summary()
        cds = summary.get("source_cooldowns") or {}
        if source is None:
            return {k: v for k, v in cds.items() if v.get("active")}
        src = normalize_source(source)
        info = cds.get(src) or {"active": False}
        return info
    except Exception:
        return {} if source is None else {"active": False}


def should_allow_auto_entry(source: str | None) -> bool:
    """False when learning has paused auto-entries for this source (cooldown)."""
    return not is_source_on_cooldown(source)


def get_wallet_adjustment(wallet: str | None) -> float:
    """Soft filter-score points for a copy wallet. 0 on cold/disabled/error."""
    if not LEARNING_ENABLED:
        return 0.0
    w = normalize_wallet(wallet)
    if not w:
        return 0.0
    try:
        from bot import database as db
        adj = db.get_learned_weight(f"wallet_adj:{w}", 0.0)
        max_adj = abs(float(LEARNING_MAX_WALLET_SOFT_ADJUST))
        return max(-max_adj, min(max_adj, float(adj)))
    except Exception:
        return 0.0


def apply_wallet_adjustment(score: int | float, wallet: str | None) -> int:
    """Apply soft learned boost/penalty for a copy-trade wallet (0-100)."""
    try:
        base = float(score or 0)
        adj = get_wallet_adjustment(wallet)
        return int(max(0, min(100, round(base + adj))))
    except Exception:
        return int(score or 0)


def get_source_adjustment(source: str | None) -> float:
    """Soft filter-score points for a source. 0 on cold start / disabled / error."""
    if not LEARNING_ENABLED:
        return 0.0
    try:
        from bot import database as db
        key = f"source_adj:{normalize_source(source)}"
        adj = db.get_learned_weight(key, 0.0)
        max_adj = abs(float(LEARNING_MAX_SOFT_ADJUST))
        return max(-max_adj, min(max_adj, float(adj)))
    except Exception:
        return 0.0


def apply_source_adjustment(
    score: int | float,
    source: str | None,
    wallet: str | None = None,
) -> int:
    """
    Apply soft learned boost/penalty to a filter score (0-100).
    For copy trades, also applies per-wallet adjustment when wallet is set.
    Documented behavior: does NOT change MIN_SCORE env; only nudges the score
    used for auto-snipe gating and display.
    """
    try:
        base = float(score or 0)
        adj = get_source_adjustment(source)
        if normalize_source(source) == "copy":
            adj += get_wallet_adjustment(wallet)
            max_total = abs(float(LEARNING_MAX_SOFT_ADJUST)) + abs(float(LEARNING_MAX_WALLET_SOFT_ADJUST))
            adj = max(-max_total, min(max_total, adj))
        return int(max(0, min(100, round(base + adj))))
    except Exception:
        return int(score or 0)


def get_learning_summary() -> dict[str, Any]:
    """API payload: summary, per-source stats, weights, recommendations."""
    try:
        result = update_from_history()
        from bot import database as db
        weights = db.get_all_learned_weights()
        result["weights"] = {
            k: v["value"] for k, v in weights.items()
        }
        result.setdefault("equity_curve", [])
        result.setdefault("per_wallet", {})
        result.setdefault("wallet_adjustments", {})
        result.setdefault("source_cooldowns", {})
        result.setdefault("effective_thresholds", {
            "min_score": get_effective_min_score(),
            "alpha_min_score": get_effective_alpha_min_score(),
            "auto_apply": bool(LEARNING_AUTO_APPLY_THRESHOLDS),
            "auto_apply_cap": float(LEARNING_AUTO_APPLY_CAP),
            "config_min_score": int(MIN_SCORE),
            "config_alpha_min_score": float(ALPHA_MIN_SCORE),
            "rewrites_env": False,
        })
        try:
            from bot.risk_governor import get_state as _risk_state
            result["risk_governor"] = _risk_state()
        except Exception as _re:
            result["risk_governor"] = {"ok": False, "error": str(_re)}
        result["disclaimer"] = (
            "Not financial advice. Learned weights need adequate sample size "
            "and can overfit noise. Soft adjustments are capped; "
            "threshold recommendations never rewrite .env. "
            "Optional LEARNING_AUTO_APPLY_THRESHOLDS only nudges runtime gates "
            f"within ±{LEARNING_AUTO_APPLY_CAP}."
        )
        return result
    except Exception as e:
        return {
            "ok": False,
            "enabled": LEARNING_ENABLED,
            "error": str(e),
            "cold_start": True,
            "sample_size": 0,
            "disclaimer": "Not financial advice.",
        }


def on_trade_closed() -> None:
    """Hook after each closed trade — refresh weights + risk governor. Never raises."""
    if LEARNING_ENABLED:
        try:
            update_from_history()
        except Exception:
            pass
    try:
        from bot.risk_governor import on_trade_closed as _risk_on_close
        _risk_on_close()
    except Exception:
        pass


def record_entry_from_position(position: dict, conn=None) -> int | None:
    """Save trade_features from an opened position dict. Returns feature id."""
    if not LEARNING_ENABLED:
        return None
    try:
        from bot import database as db
        from bot.config import is_paper_mode

        mode = "paper" if position.get("paper", is_paper_mode()) else "live"
        alpha = position.get("alpha_score")
        opened_at = position.get("created_at") or datetime.utcnow().isoformat()
        # liquidity: prefer explicit fields already on token/position dicts
        liq = (
            position.get("liquidity")
            if position.get("liquidity") is not None
            else position.get("liquidity_usd")
            if position.get("liquidity_usd") is not None
            else position.get("vSolInBondingCurve")
            if position.get("vSolInBondingCurve") is not None
            else 0
        )
        hour_utc = position.get("hour_utc")
        day_of_week = position.get("day_of_week")
        if hour_utc is None or day_of_week is None:
            opened = _parse_iso(opened_at) or datetime.utcnow()
            if hour_utc is None:
                hour_utc = int(opened.hour)
            if day_of_week is None:
                day_of_week = int(opened.weekday())
        copy_wallet = normalize_wallet(
            position.get("copy_wallet")
            or position.get("wallet")
            or position.get("copy_source_wallet")
        )
        return db.save_trade_features(
            token_address=position["address"],
            symbol=position.get("symbol", ""),
            source=normalize_source(position.get("source")),
            filter_score=float(
                position.get("filter_score")
                if position.get("filter_score") is not None
                else position.get("score")
                or 0
            ),
            alpha_score=None if alpha is None else float(alpha),
            market_cap=float(position.get("market_cap") or 0),
            holders=int(position.get("holders") or 0),
            buy_tax=float(position.get("buy_tax") or 0),
            sell_tax=float(position.get("sell_tax") or 0),
            lp_locked=bool(position.get("lp_locked")),
            buy_size_sol=float(position.get("amount_sol") or 0),
            mode=mode,
            opened_at=opened_at,
            hour_utc=int(hour_utc) if hour_utc is not None else None,
            day_of_week=int(day_of_week) if day_of_week is not None else None,
            liquidity=float(liq or 0),
            curve_pct=float(position.get("curve_pct") or 0),
            copy_wallet=copy_wallet,
            is_sim=bool(position.get("is_sim") or position.get("sim")),
            decision_id=str(position.get("decision_id") or ""),
            conn=conn,
        )
    except Exception:
        return None


def record_exit_from_sell(
    token_address: str,
    symbol: str = "",
    pnl_sol: float = 0,
    pnl_pct: float = 0,
    exit_reason: str = "",
    trade_sell_id: int | None = None,
) -> None:
    """
    Match an open feature to this sell, store outcome, refresh learner.
    Called from database.save_trade on SELL — avoids touching trader.py.
    """
    if not LEARNING_ENABLED:
        return
    try:
        from bot import database as db

        feat = db.find_open_feature(token_address)
        if not feat:
            # No entry features (legacy trade) — skip quietly
            return

        opened = _parse_iso(feat.get("opened_at"))
        hold = 0.0
        if opened:
            hold = max(0.0, (datetime.utcnow() - opened).total_seconds())

        is_win = float(pnl_sol or 0) > 0
        db.save_trade_outcome(
            feature_id=int(feat["id"]),
            token_address=token_address,
            symbol=symbol or feat.get("symbol") or "",
            pnl_sol=float(pnl_sol or 0),
            pnl_pct=float(pnl_pct or 0),
            hold_seconds=hold,
            exit_reason=exit_reason or "",
            is_win=is_win,
            trade_sell_id=trade_sell_id,
        )
        on_trade_closed()
    except Exception:
        pass
