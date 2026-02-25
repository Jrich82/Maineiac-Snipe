"""
filters.py — Token Safety Filters & Scoring

Scores each new token from 0-100 based on safety signals.
Higher = safer/more promising. Bot only snipes above MIN_SCORE.

Scoring breakdown:
  LP Locked      → +35 pts  (biggest rugpull protection)
  Zero buy tax   → +20 pts
  Zero sell tax  → +20 pts
  Enough holders → +15 pts
  Market cap OK  → +10 pts
  Penalties for red flags
"""

from bot.config import MAX_MARKET_CAP_USD, MIN_HOLDERS


def score_token(token: dict) -> tuple[int, list[str]]:
    """
    Returns (score: int, reasons: list[str])
    Score is 0-100. Reasons explains what added/removed points.
    """
    score = 0
    reasons = []

    # ── POSITIVE SIGNALS ───────────────────────────────────

    # LP locked = liquidity can't be pulled
    if token.get("lp_locked"):
        score += 35
        reasons.append("LP locked ✅")

    # No buy tax
    buy_tax = token.get("buy_tax", 0)
    if buy_tax == 0:
        score += 20
        reasons.append("0% buy tax ✅")
    elif buy_tax <= 3:
        score += 10
        reasons.append(f"Low buy tax ({buy_tax}%)")

    # No sell tax
    sell_tax = token.get("sell_tax", 0)
    if sell_tax == 0:
        score += 20
        reasons.append("0% sell tax ✅")
    elif sell_tax <= 3:
        score += 10
        reasons.append(f"Low sell tax ({sell_tax}%)")

    # Enough holders (reduces single-wallet pump risk)
    holders = token.get("holders", 0)
    if holders >= MIN_HOLDERS * 2:
        score += 15
        reasons.append(f"{holders} holders ✅")
    elif holders >= MIN_HOLDERS:
        score += 8
        reasons.append(f"{holders} holders (ok)")

    # Market cap not already too high
    mc = token.get("market_cap", 0)
    if 0 < mc <= MAX_MARKET_CAP_USD:
        score += 10
        reasons.append(f"MC ${mc:.0f} ✅")
    elif mc > MAX_MARKET_CAP_USD:
        score -= 10
        reasons.append(f"MC too high (${mc:.0f}) ⚠️")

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
