"""
filters.py — Token Scoring (fail-closed)

Scores each candidate 0-100 from signals that are actually present on the
token dict. A missing signal contributes nothing. This replaced a scorer that
awarded +30 for "0% buy/sell tax" and +30 for "LP locked" on fields PumpPortal
never sends (pump.fun bonding-curve tokens have no tax mechanism and no LP to
lock), which made every pump.fun token score exactly 30.

Signals currently provided by PumpPortal's newToken payload:
  market cap in SOL       → +10 if <= MAX_MARKET_CAP_SOL, -10 if above

Signals scored only when a source provides them (none do today):
  holders                 → +10 / +5 / -10 (zero holders)
  token age               → +10 / +5 / -15 (<5 min)
  top holder %            → +10 / +3 / -20 (>50%)
  deployer rug history    → +5 / -5 / -15
  buy/sell tax (explicit) → -25 (>5%), -30 (>10%); +0 for 0% (absence of tax is not a signal)

Net effect at defaults: a pump.fun token can score at most 10, so auto-snipe
(MIN_SCORE=65) cannot fire from the scanner until scoring is rebuilt on the
journal data (creator buy share, creator history, vSol, socials). That is
deliberate: see README "Status" and REVIEW.md Action 3/5.
"""

from datetime import datetime, timezone
from bot import config as cfg


def _present(v) -> bool:
    return v is not None


def score_token(token: dict) -> tuple[int, list[str]]:
    """
    Returns (score: int, reasons: list[str]). Score is 0-100.
    Only signals present on the token dict contribute.
    """
    score = 0
    reasons = []

    # ── Market cap: prefer SOL (from PumpPortal marketCapSol); USD only if that is all we have
    mc_sol = token.get("market_cap_sol")
    mc_usd = token.get("market_cap")
    if _present(mc_sol) and float(mc_sol) > 0:
        cap = float(getattr(cfg, "MAX_MARKET_CAP_SOL", 300.0))
        if float(mc_sol) <= cap:
            score += 10
            reasons.append(f"MC {float(mc_sol):.1f} SOL ✅")
        else:
            score -= 10
            reasons.append(f"MC too high ({float(mc_sol):.0f} SOL) ⚠️")
    elif _present(mc_usd) and float(mc_usd) > 0:
        cap_usd = float(getattr(cfg, "MAX_MARKET_CAP_USD", 50000))
        if float(mc_usd) <= cap_usd:
            score += 10
            reasons.append(f"MC ${float(mc_usd):.0f} ✅")
        else:
            score -= 10
            reasons.append(f"MC too high (${float(mc_usd):.0f}) ⚠️")

    # ── Holders (only when a source actually reports them)
    holders = token.get("holders")
    if _present(holders):
        holders = int(holders)
        min_h = int(getattr(cfg, "MIN_HOLDERS", 25))
        if holders >= min_h * 2:
            score += 10
            reasons.append(f"{holders} holders ✅")
        elif holders >= min_h:
            score += 5
            reasons.append(f"{holders} holders (ok)")
        elif holders == 0:
            score -= 10
            reasons.append("No holders yet ⚠️")

    # ── Token age (only when created_at / deploy_time is provided)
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

    # ── Top holder concentration (only when provided)
    top_holder_pct = token.get("top_holder_pct")
    if _present(top_holder_pct) and float(top_holder_pct) > 0:
        top_holder_pct = float(top_holder_pct)
        if top_holder_pct <= 20:
            score += 10
            reasons.append(f"Top holder {top_holder_pct:.0f}% ✅")
        elif top_holder_pct <= 50:
            score += 3
            reasons.append(f"Top holder {top_holder_pct:.0f}% (ok)")
        else:
            score -= 20
            reasons.append(f"Top holder {top_holder_pct:.0f}% ❌ whale risk")

    # ── Deployer history (only when provided)
    deployer_rugs = token.get("deployer_rug_count")
    deployer_total = token.get("deployer_token_count")
    if _present(deployer_total) and int(deployer_total) > 0:
        deployer_rugs = int(deployer_rugs or 0)
        rug_rate = deployer_rugs / int(deployer_total)
        if deployer_rugs == 0:
            score += 5
            reasons.append("Clean deployer ✅")
        elif rug_rate > 0.5:
            score -= 15
            reasons.append(f"Sketchy deployer ({deployer_rugs}/{deployer_total} rugs) ❌")
        else:
            score -= 5
            reasons.append(f"Deployer has {deployer_rugs} past rugs ⚠️")

    # ── Explicit tax data: penalties only. "0%" earns nothing, and a missing
    #    field is unknown, not zero.
    buy_tax = token.get("buy_tax")
    sell_tax = token.get("sell_tax")
    if _present(buy_tax) or _present(sell_tax):
        bt = float(buy_tax or 0)
        st = float(sell_tax or 0)
        if bt > 10 or st > 10:
            score -= 30
            reasons.append(f"Honeypot risk ❌ ({bt:g}%/{st:g}%)")
        elif bt > 5 or st > 5:
            score -= 25
            reasons.append(f"High tax ❌ ({bt:g}%/{st:g}%)")

    if token.get("lp_locked") is True:
        # Informational only. Bonding-curve tokens have no LP; post-migration
        # pump.fun burns the LP, so "locked" does not discriminate. No points.
        reasons.append("LP flag set (not scored)")

    score = max(0, min(100, score))
    return score, reasons


def is_honeypot(token: dict) -> bool:
    """
    Hard gate before sniping, separate from scoring. Only meaningful when a
    source supplies tax data; with no data it returns False (unknown).
    """
    sell_tax = token.get("sell_tax")
    buy_tax = token.get("buy_tax")
    if sell_tax is None and buy_tax is None:
        return False
    sell_tax = float(sell_tax or 0)
    buy_tax = float(buy_tax or 0)
    if sell_tax >= 90:
        return True
    if buy_tax > 25 and sell_tax > 25:
        return True
    return False


def _get_token_age_minutes(token: dict) -> float | None:
    """Minutes since creation, or None when no creation time is provided."""
    created_at = token.get("created_at") or token.get("deploy_time")
    if not created_at:
        return None
    try:
        if isinstance(created_at, str):
            created = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
        elif isinstance(created_at, (int, float)):
            created = datetime.fromtimestamp(created_at, tz=timezone.utc)
        else:
            return None
        age = (datetime.now(timezone.utc) - created).total_seconds() / 60
        return max(0, age)
    except Exception:
        return None
