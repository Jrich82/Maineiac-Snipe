"""
filters.py — Token Safety Filters & Scoring

Scores each new token from 0-100 based on safety signals.
Higher = safer/more promising. Bot only snipes above MIN_SCORE.

Scoring breakdown (v2 — improved):
  LP Locked         → +30 pts  (biggest rugpull protection)
  Zero buy tax      → +15 pts
  Zero sell tax     → +15 pts
  Enough holders    → +10 pts
  Market cap OK     → +10 pts
  Token age OK      → +10 pts  (NEW: not too young)
  Low top-holder %  → +10 pts  (NEW: no whale domination)

  Penalties:
  High taxes        → -25 pts
  Honeypot risk     → -30 pts
  No holders        → -10 pts
  Top holder >50%   → -20 pts  (NEW)
  Token age <5min   → -15 pts  (NEW)
  Sketchy deployer  → -15 pts  (NEW)
"""

from datetime import datetime, timezone
from bot.config import MAX_MARKET_CAP_USD, MIN_HOLDERS


def score_token(token: dict) -> tuple[int, list[str]]:
    """
    Returns (score: int, reasons: list[str])
    Score is 0-100. Reasons explains what added/removed points.
    """
    score = 0
    reasons = []

    # ── POSITIVE SIGNALS ───────────────────────────────────

    # LP locked = liquidity can't be pulled (strongest safety signal)
    if token.get("lp_locked"):
        score += 30
        reasons.append("LP locked ✅")

    # No buy tax
    buy_tax = token.get("buy_tax", 0)
    if buy_tax == 0:
        score += 15
        reasons.append("0% buy tax ✅")
    elif buy_tax <= 3:
        score += 8
        reasons.append(f"Low buy tax ({buy_tax}%)")

    # No sell tax
    sell_tax = token.get("sell_tax", 0)
    if sell_tax == 0:
        score += 15
        reasons.append("0% sell tax ✅")
    elif sell_tax <= 3:
        score += 8
        reasons.append(f"Low sell tax ({sell_tax}%)")

    # Enough holders (reduces single-wallet pump risk)
    holders = token.get("holders", 0)
    if holders >= MIN_HOLDERS * 2:
        score += 10
        reasons.append(f"{holders} holders ✅")
    elif holders >= MIN_HOLDERS:
        score += 5
        reasons.append(f"{holders} holders (ok)")

    # Market cap not already too high
    mc = token.get("market_cap", 0)
    if 0 < mc <= MAX_MARKET_CAP_USD:
        score += 10
        reasons.append(f"MC ${mc:.0f} ✅")
    elif mc > MAX_MARKET_CAP_USD:
        score -= 10
        reasons.append(f"MC too high (${mc:.0f}) ⚠️")

    # ── NEW: Token age check ───────────────────────────────
    # Tokens less than 5 minutes old are higher risk (could be
    # a quick pump-and-dump that hasn't shown its true colors yet)
    token_age_minutes = _get_token_age_minutes(token)
    if token_age_minutes is not None:
        if token_age_minutes >= 10:
            score += 10
            reasons.append(f"Age {token_age_minutes:.0f}m ✅")
        elif token_age_minutes >= 5:
            score += 5
            reasons.append(f"Age {token_age_minutes:.0f}m (ok)")
        else:
            score -= 15
            reasons.append(f"Very new ({token_age_minutes:.0f}m) ⚠️")

    # ── NEW: Top holder concentration check ────────────────
    # If one wallet holds >50% of supply, they can dump and crash the price
    top_holder_pct = token.get("top_holder_pct", 0)
    if top_holder_pct > 0:
        if top_holder_pct <= 20:
            score += 10
            reasons.append(f"Top holder {top_holder_pct:.0f}% ✅")
        elif top_holder_pct <= 50:
            score += 3
            reasons.append(f"Top holder {top_holder_pct:.0f}% (ok)")
        else:
            score -= 20
            reasons.append(f"Top holder {top_holder_pct:.0f}% ❌ whale risk")

    # ── NEW: Deployer history check ────────────────────────
    # If the deployer has launched many tokens that all went to zero,
    # that's a red flag (serial rugger)
    deployer_rugs = token.get("deployer_rug_count", 0)
    deployer_total = token.get("deployer_token_count", 0)
    if deployer_total > 0:
        rug_rate = deployer_rugs / deployer_total
        if deployer_rugs == 0:
            score += 5
            reasons.append("Clean deployer ✅")
        elif rug_rate > 0.5:
            score -= 15
            reasons.append(f"Sketchy deployer ({deployer_rugs}/{deployer_total} rugs) ❌")
        elif deployer_rugs > 0:
            score -= 5
            reasons.append(f"Deployer has {deployer_rugs} past rugs ⚠️")

    # ── NEGATIVE SIGNALS (PENALTIES) ───────────────────────

    # High taxes are classic honeypot signal
    if buy_tax > 5 or sell_tax > 5:
        score -= 25
        reasons.append(f"High tax ❌ ({buy_tax}%/{sell_tax}%)")

    # Extremely high taxes = almost certainly a honeypot
    if buy_tax > 10 or sell_tax > 10:
        score -= 30
        reasons.append("Honeypot risk ❌")

    # Zero holders = brand new, higher risk
    if holders == 0:
        score -= 10
        reasons.append("No holders yet ⚠️")

    # Clamp score to 0-100
    score = max(0, min(100, score))

    return score, reasons


def is_honeypot(token: dict) -> bool:
    """
    Quick honeypot check. Returns True if token looks like a honeypot.
    Used as a hard gate before sniping (separate from scoring).
    """
    sell_tax = token.get("sell_tax", 0)
    buy_tax = token.get("buy_tax", 0)

    # If you literally can't sell, it's a honeypot
    if sell_tax >= 90:
        return True

    # Both taxes extremely high
    if buy_tax > 25 and sell_tax > 25:
        return True

    return False


def _get_token_age_minutes(token: dict) -> float | None:
    """
    Calculate how old a token is in minutes.
    Returns None if we don't have creation time data.
    """
    # Check if the token has a creation timestamp
    created_at = token.get("created_at") or token.get("deploy_time")
    if not created_at:
        return None

    try:
        if isinstance(created_at, str):
            # Parse ISO format timestamp
            created = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
        elif isinstance(created_at, (int, float)):
            # Unix timestamp
            created = datetime.fromtimestamp(created_at, tz=timezone.utc)
        else:
            return None

        now = datetime.now(timezone.utc)
        age = (now - created).total_seconds() / 60  # convert to minutes
        return max(0, age)
    except Exception:
        return None
