"""
sim_replay.py — Paper replay / simulation harness for seeding the learning loop.

Generates synthetic (or fixture / optional live-feed) closed trades so soft weights
and GET /learning leave cold-start before live market hours.

Marks every sim row with is_sim=1 and token_address prefix sim_ so
`python -m bot.sim_replay --wipe-sim` can clear them without deleting real paper history.

Usage (PowerShell):
  python -m bot.sim_replay
  python -m bot.sim_replay --trades 30 --seed 7
  python -m bot.sim_replay --fixture fixtures/sim_fixtures.json
  python -m bot.sim_replay --wipe-sim
"""

from __future__ import annotations

import argparse
import json
import random
import uuid
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Outcome mix: TP / SL / TIME / MANUAL with varied PnL + hold times
_OUTCOME_PROFILES = (
    {"exit_reason": "TP", "pnl_pct": (25.0, 140.0), "hold_s": (180, 3600), "weight": 3},
    {"exit_reason": "SL", "pnl_pct": (-55.0, -12.0), "hold_s": (60, 2400), "weight": 3},
    {"exit_reason": "TIME", "pnl_pct": (-18.0, 35.0), "hold_s": (1800, 14400), "weight": 2},
    {"exit_reason": "MANUAL", "pnl_pct": (-25.0, 80.0), "hold_s": (120, 7200), "weight": 1},
)

_SOURCES = (
    {"source": "pump", "weight": 4, "score": (55, 85), "alpha": None},
    {"source": "alpha", "weight": 3, "score": (60, 90), "alpha": (2.0, 8.0)},
    {"source": "copy", "weight": 2, "score": (50, 80), "alpha": None},
    {"source": "manual", "weight": 1, "score": (40, 95), "alpha": None},
)

_COPY_WALLETS = (
    "SimWalletAAA1111111111111111111111111111111",
    "SimWalletBBB2222222222222222222222222222222",
    "SimWalletCCC3333333333333333333333333333333",
)


def _weighted_choice(rng: random.Random, items: list[dict], weight_key: str = "weight") -> dict:
    weights = [float(i.get(weight_key, 1) or 1) for i in items]
    return rng.choices(items, weights=weights, k=1)[0]


def _uniform(rng: random.Random, lo: float, hi: float) -> float:
    return float(rng.uniform(lo, hi))


def load_fixture_candidates(path: str | Path) -> list[dict]:
    """Load candidate token feature dicts from a JSON file (list or {candidates: [...]})."""
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"Fixture not found: {p}")
    raw = json.loads(p.read_text(encoding="utf-8-sig"))
    if isinstance(raw, dict):
        rows = raw.get("candidates") or raw.get("tokens") or raw.get("trades") or []
    else:
        rows = raw
    if not isinstance(rows, list):
        raise ValueError("Fixture JSON must be a list or an object with candidates/tokens/trades")
    out: list[dict] = []
    for i, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        addr = str(row.get("address") or row.get("token_address") or f"sim_fixture_{i}")
        if not addr.startswith("sim_"):
            addr = f"sim_{addr}"
        out.append(
            {
                "address": addr,
                "symbol": row.get("symbol") or f"FX{i}",
                "name": row.get("name") or row.get("symbol") or f"Fixture{i}",
                "source": row.get("source") or "pump",
                "score": float(row.get("score") or row.get("filter_score") or 70),
                "filter_score": float(row.get("filter_score") or row.get("score") or 70),
                "alpha_score": row.get("alpha_score"),
                "market_cap": float(row.get("market_cap") or 12000),
                "holders": int(row.get("holders") or 40),
                "buy_tax": float(row.get("buy_tax") or 0),
                "sell_tax": float(row.get("sell_tax") or 0),
                "lp_locked": bool(row.get("lp_locked", True)),
                "liquidity": float(row.get("liquidity") or 8000),
                "curve_pct": float(row.get("curve_pct") or 0),
                "copy_wallet": row.get("copy_wallet") or row.get("wallet") or "",
                "hours_ago": float(row.get("hours_ago") or (i + 1) * 0.5),
                "outcome": row.get("outcome"),  # optional override dict
            }
        )
    return out


def try_pull_live_candidates(limit: int = 20, base_url: str = "http://127.0.0.1:8000") -> list[dict]:
    """
    Best-effort pull from a running API (/tokens). Returns [] if unavailable.
    Never raises; never requires secrets.
    """
    try:
        import httpx
    except ImportError:
        return []
    try:
        with httpx.Client(timeout=3.0) as client:
            resp = client.get(f"{base_url.rstrip('/')}/tokens")
            if resp.status_code != 200:
                return []
            data = resp.json()
    except Exception:
        return []

    rows = data if isinstance(data, list) else data.get("tokens") or data.get("items") or []
    out: list[dict] = []
    for i, row in enumerate(rows[:limit]):
        if not isinstance(row, dict):
            continue
        addr = str(row.get("address") or row.get("mint") or "")
        if not addr:
            continue
        out.append(
            {
                "address": f"sim_{addr[:40]}_{i}",
                "symbol": row.get("symbol") or f"LV{i}",
                "name": row.get("name") or row.get("symbol") or f"Live{i}",
                "source": row.get("source") or "pump",
                "score": float(row.get("score") or row.get("filter_score") or 65),
                "filter_score": float(row.get("filter_score") or row.get("score") or 65),
                "alpha_score": row.get("alpha_score"),
                "market_cap": float(row.get("market_cap") or row.get("mc") or 10000),
                "holders": int(row.get("holders") or 30),
                "buy_tax": float(row.get("buy_tax") or 0),
                "sell_tax": float(row.get("sell_tax") or 0),
                "lp_locked": bool(row.get("lp_locked", True)),
                "liquidity": float(row.get("liquidity") or row.get("liquidity_usd") or 5000),
                "curve_pct": float(row.get("curve_pct") or 0),
                "copy_wallet": "",
                "hours_ago": float(i + 1) * 0.35,
                "outcome": None,
            }
        )
    return out


def generate_synthetic_candidates(n: int, seed: int) -> list[dict]:
    """Build n synthetic token candidates with varied sources/features."""
    rng = random.Random(seed)
    out: list[dict] = []
    for i in range(n):
        src = _weighted_choice(rng, list(_SOURCES))
        score = _uniform(rng, src["score"][0], src["score"][1])
        alpha = None
        if src["alpha"] is not None:
            alpha = _uniform(rng, src["alpha"][0], src["alpha"][1])
        copy_wallet = ""
        if src["source"] == "copy":
            copy_wallet = rng.choice(_COPY_WALLETS)
        run_tag = uuid.uuid4().hex[:8]
        addr = f"sim_{src['source']}_{seed}_{i:04d}_{run_tag}"
        out.append(
            {
                "address": addr,
                "symbol": f"S{src['source'][:2].upper()}{i}",
                "name": f"Sim {src['source']} {i}",
                "source": src["source"],
                "score": score,
                "filter_score": score,
                "alpha_score": alpha,
                "market_cap": _uniform(rng, 3_000, 80_000),
                "holders": int(rng.randint(15, 200)),
                "buy_tax": 0.0,
                "sell_tax": float(rng.choice([0.0, 0.0, 0.0, 1.0, 2.0])),
                "lp_locked": bool(rng.random() > 0.15),
                "liquidity": _uniform(rng, 1_500, 40_000),
                "curve_pct": _uniform(rng, 0, 95),
                "copy_wallet": copy_wallet,
                "hours_ago": _uniform(rng, 0.2, 72.0),
                "outcome": None,
            }
        )
    return out


def _pick_outcome(rng: random.Random, override: dict | None = None) -> dict:
    if override:
        reason = str(override.get("exit_reason") or override.get("reason") or "TP")
        pnl_pct = float(override.get("pnl_pct") if override.get("pnl_pct") is not None else 20.0)
        hold_s = float(override.get("hold_seconds") or override.get("hold_s") or 600)
        return {"exit_reason": reason, "pnl_pct": pnl_pct, "hold_s": hold_s}
    profile = _weighted_choice(rng, list(_OUTCOME_PROFILES))
    return {
        "exit_reason": profile["exit_reason"],
        "pnl_pct": _uniform(rng, profile["pnl_pct"][0], profile["pnl_pct"][1]),
        "hold_s": _uniform(rng, profile["hold_s"][0], profile["hold_s"][1]),
    }


def simulate_closed_trade(
    candidate: dict,
    *,
    buy_sol: float,
    rng: random.Random,
    refresh_each: bool = False,
) -> dict[str, Any]:
    """
    Simulate one entry + exit through the same DB / learner paths as paper trades:

      1) save_trade(BUY, is_sim=True)
      2) save_trade_features(..., is_sim=True)  # same store as state.add_position
      3) save_trade(SELL, is_sim=True)          # hooks record_exit_from_sell + refresh

    opened_at is set to (now - hold_seconds) so the SELL hook's hold math matches
    the profiled TP/SL/TIME duration.
    """
    from bot import database as db
    from bot.learner import normalize_source, on_trade_closed

    addr = candidate["address"]
    if not str(addr).startswith("sim_"):
        addr = f"sim_{addr}"
    symbol = candidate.get("symbol") or "SIM"
    source = normalize_source(candidate.get("source"))
    buy_sol = float(buy_sol)
    hours_ago = float(candidate.get("hours_ago") or 1.0)
    outcome = _pick_outcome(rng, candidate.get("outcome"))
    hold_s = float(outcome["hold_s"])

    # SELL hook computes hold as (utcnow - opened_at). Set opened_at = now - hold_s
    # so profiled TP/SL/TIME durations stick. Shift further back by hours_ago so
    # closed trades spread across the learning window (hold grows by hours_ago*3600;
    # outcome still carries the intended exit_reason / pnl).
    opened_dt = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=hold_s, hours=hours_ago)

    entry_price = 0.00001 * max(0.1, rng.random())
    tokens_out = (buy_sol / entry_price) if entry_price > 0 else buy_sol * 100_000
    pnl_pct = float(outcome["pnl_pct"])
    pnl_sol = buy_sol * (pnl_pct / 100.0)
    exit_price = entry_price * (1.0 + pnl_pct / 100.0)
    is_win = pnl_sol > 0
    exit_reason = str(outcome["exit_reason"])

    buy_id = db.save_trade(
        token_address=addr,
        symbol=symbol,
        name=candidate.get("name") or symbol,
        side="BUY",
        amount_sol=buy_sol,
        tokens_amount=tokens_out,
        price=entry_price,
        tx_sig=f"sim_buy_{addr}",
        score=int(float(candidate.get("score") or 0)),
        reason="SIM_ENTRY",
        is_paper=True,
        is_sim=True,
    )

    alpha = candidate.get("alpha_score")
    fid = db.save_trade_features(
        token_address=addr,
        symbol=symbol,
        source=source,
        filter_score=float(candidate.get("filter_score") or candidate.get("score") or 0),
        alpha_score=None if alpha is None else float(alpha),
        market_cap=float(candidate.get("market_cap") or 0),
        holders=int(candidate.get("holders") or 0),
        buy_tax=float(candidate.get("buy_tax") or 0),
        sell_tax=float(candidate.get("sell_tax") or 0),
        lp_locked=bool(candidate.get("lp_locked", True)),
        buy_size_sol=buy_sol,
        mode="paper",
        opened_at=opened_dt.isoformat(),
        trade_buy_id=buy_id,
        hour_utc=int(opened_dt.hour),
        day_of_week=int(opened_dt.weekday()),
        liquidity=float(candidate.get("liquidity") or 0),
        curve_pct=float(candidate.get("curve_pct") or 0),
        copy_wallet=str(candidate.get("copy_wallet") or ""),
        is_sim=True,
    )

    # Same exit path as trader.py paper sells: SELL save_trade → record_exit_from_sell
    sell_id = db.save_trade(
        token_address=addr,
        symbol=symbol,
        name=candidate.get("name") or symbol,
        side="SELL",
        amount_sol=buy_sol,
        tokens_amount=tokens_out,
        price=exit_price,
        tx_sig=f"sim_sell_{addr}",
        score=int(float(candidate.get("score") or 0)),
        reason=exit_reason,
        pnl_sol=pnl_sol,
        pnl_pct=pnl_pct,
        is_paper=True,
        is_sim=True,
    )

    # Optional extra refresh (batch run_replay also refreshes once at the end)
    if refresh_each:
        on_trade_closed()

    return {
        "feature_id": fid,
        "buy_id": buy_id,
        "sell_id": sell_id,
        "token_address": addr,
        "symbol": symbol,
        "source": source,
        "pnl_sol": round(pnl_sol, 6),
        "pnl_pct": round(pnl_pct, 2),
        "exit_reason": exit_reason,
        "hold_seconds": round(hold_s, 1),
        "is_win": is_win,
    }



def run_replay(
    trades: int | None = None,
    seed: int | None = None,
    buy_sol: float | None = None,
    fixture: str | Path | None = None,
    pull_tokens: bool = False,
    refresh: bool = True,
) -> dict[str, Any]:
    """
    Generate/load candidates, simulate closed trades, optionally refresh learner.
    Idempotent markers: is_sim + sim_ token prefix.
    """
    from bot import database as db
    from bot.config import (
        SIM_REPLAY_TRADES,
        SIM_SEED,
        SIM_REPLAY_BUY_SOL,
        SIM_FIXTURE_PATH,
        LEARNING_ENABLED,
        is_paper_mode,
    )
    from bot.learner import update_from_history, get_learning_summary

    db.init_db()

    n = int(trades if trades is not None else SIM_REPLAY_TRADES)
    seed_v = int(seed if seed is not None else SIM_SEED)
    buy = float(buy_sol if buy_sol is not None else SIM_REPLAY_BUY_SOL)
    rng = random.Random(seed_v)

    candidates: list[dict] = []
    source_label = "synthetic"

    if fixture:
        # Empty string / True-ish → default SIM_FIXTURE_PATH
        fp = Path(str(fixture if str(fixture).strip() not in ("", "1", "true") else SIM_FIXTURE_PATH))
        candidates = load_fixture_candidates(fp)
        source_label = f"fixture:{fp}"
    elif pull_tokens:
        candidates = try_pull_live_candidates(limit=n)
        source_label = "live_/tokens" if candidates else "synthetic_fallback"
        if len(candidates) < n:
            need = n - len(candidates)
            candidates.extend(generate_synthetic_candidates(need, seed_v + 99))
    else:
        candidates = generate_synthetic_candidates(n, seed_v)
        source_label = "synthetic"

    if len(candidates) > n:
        candidates = candidates[:n]
    elif len(candidates) < n and source_label.startswith("fixture"):
        # Pad fixture with synthetic so --trades is honored
        pad = generate_synthetic_candidates(n - len(candidates), seed_v + 7)
        candidates.extend(pad)

    results = [
        simulate_closed_trade(c, buy_sol=buy, rng=rng, refresh_each=False)
        for c in candidates
    ]

    learning: dict[str, Any] = {}
    if refresh and LEARNING_ENABLED:
        learning = update_from_history()
    elif refresh:
        learning = {"ok": True, "enabled": False, "note": "LEARNING_ENABLED=false"}

    summary = get_learning_summary() if LEARNING_ENABLED else {}

    return {
        "ok": True,
        "mode_hint": "paper" if is_paper_mode() else "live",
        "seed": seed_v,
        "candidate_source": source_label,
        "trades_simulated": len(results),
        "wins": sum(1 for r in results if r["is_win"]),
        "losses": sum(1 for r in results if not r["is_win"]),
        "results": results,
        "learning_refresh": learning,
        "learning_summary": {
            "sample_size": summary.get("sample_size"),
            "cold_start": summary.get("cold_start"),
            "source_adjustments": summary.get("source_adjustments"),
            "enabled": summary.get("enabled", LEARNING_ENABLED),
        },
    }


def wipe_sim(refresh: bool = True) -> dict[str, Any]:
    """Remove all sim-marked trades/features/outcomes; optionally recompute weights."""
    from bot import database as db
    from bot.config import LEARNING_ENABLED
    from bot.learner import update_from_history

    db.init_db()
    wiped = db.wipe_sim_trades()
    learning: dict[str, Any] = {}
    if refresh and LEARNING_ENABLED:
        learning = update_from_history()
    wiped["learning_refresh"] = learning
    return wiped


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m bot.sim_replay",
        description="Paper replay sim: seed learning with synthetic/fixture closed trades.",
    )
    p.add_argument("--trades", type=int, default=None, help="Number of closed trades to simulate")
    p.add_argument("--seed", type=int, default=None, help="RNG seed (SIM_SEED)")
    p.add_argument("--buy-sol", type=float, default=None, help="Per-trade buy size in SOL")
    p.add_argument(
        "--fixture",
        nargs="?",
        const="",
        default=None,
        help="Load candidates from JSON (default path: SIM_FIXTURE_PATH / fixtures/sim_fixtures.json)",
    )
    p.add_argument(
        "--pull-tokens",
        action="store_true",
        help="Try GET http://127.0.0.1:8000/tokens for candidate features (optional)",
    )
    p.add_argument("--wipe-sim", action="store_true", help="Delete sim trades only, then refresh learner")
    p.add_argument("--no-refresh", action="store_true", help="Skip learner.refresh after run/wipe")
    p.add_argument("--json", action="store_true", help="Print full JSON result")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    refresh = not args.no_refresh

    if args.wipe_sim:
        result = wipe_sim(refresh=refresh)
        if args.json:
            print(json.dumps(result, indent=2, default=str))
        else:
            print(
                f"[sim_replay] wiped features={result.get('features_deleted')} "
                f"outcomes={result.get('outcomes_deleted')} "
                f"trades={result.get('trades_deleted')}"
            )
            lr = result.get("learning_refresh") or {}
            if lr:
                print(
                    f"[sim_replay] learner refresh sample={lr.get('sample_size')} "
                    f"cold_start={lr.get('cold_start')}"
                )
        return 0

    fixture_arg = args.fixture
    if fixture_arg is not None and str(fixture_arg).strip() == "":
        from bot.config import SIM_FIXTURE_PATH
        fixture_arg = SIM_FIXTURE_PATH

    result = run_replay(
        trades=args.trades,
        seed=args.seed,
        buy_sol=args.buy_sol,
        fixture=fixture_arg,
        pull_tokens=args.pull_tokens,
        refresh=refresh,
    )
    if args.json:
        print(json.dumps(result, indent=2, default=str))
    else:
        ls = result.get("learning_summary") or {}
        print(
            f"[sim_replay] simulated={result['trades_simulated']} "
            f"wins={result['wins']} losses={result['losses']} "
            f"source={result['candidate_source']} seed={result['seed']}"
        )
        print(
            f"[sim_replay] learning sample={ls.get('sample_size')} "
            f"cold_start={ls.get('cold_start')} "
            f"source_adjustments={ls.get('source_adjustments')}"
        )
        from bot import config as _cfg
        if not getattr(_cfg, "LEARNING_INCLUDE_SIM", False):
            print("[sim_replay] note: sim rows are EXCLUDED from the learner, risk governor, digest and "
                  "analytics by default (LEARNING_INCLUDE_SIM=false). They remain useful as test fixtures.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
