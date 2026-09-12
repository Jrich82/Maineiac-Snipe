"""
sweep.py — Exit-rule sweep over journaled price paths

The second analysis from the review (review/agents/03-quant.md §4): for every
candidate the journal has followed, simulate an entry of SIZE_SOL at the first
checkpoint using the bonding curve's own constant-product math (so price
impact and the pump.fun fee are real, not a flat haircut), then run a grid of
exit rules over the later checkpoints and report realized PnL per rule.

Rank by median and 10th percentile, not mean: memecoin returns are fat-tailed
and the mean is one lucky path.

Limits, stated plainly:
  - Paths are sparse (default checkpoints +30s, +1m, +5m, +15m, +60m). Rules
    are evaluated only at those points, so both TP hits and SL hits between
    checkpoints are missed. Treat results as a lower bound on how often rules
    trigger, not a backtest tick-by-tick.
  - A checkpoint with status `missing` (curve account gone) is treated as a
    total loss at that checkpoint. `complete` (graduated) checkpoints keep
    their curve price; post-graduation prices are not tracked.
  - Entry is at the first checkpoint after the newToken message (+30s by
    default), not at the message itself: a Python bot cannot fill in the same
    slot as the create. Change with --entry-cp.

Run:
  python -m bot.sweep                      # default grid, table output
  python -m bot.sweep --size 0.5 --hours 72
  python -m bot.sweep --json
  python -m bot.sweep --export sweep.csv
  python -m bot.sweep --kind mayhem        # Mayhem-mode curves instead of ordinary ones
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from itertools import product
from typing import Any

from bot import config as cfg
from bot import database as db
from bot import journal

TOKEN_DECIMALS = 6
LAMPORTS = 1_000_000_000


# ── Curve math ──────────────────────────────────────────────────────────────

def _fee_bps() -> int:
    return int(getattr(cfg, "PUMP_FEE_BPS", 125))  # 0.95% protocol + 0.30% creator


def _tx_cost_sol() -> float:
    # base fee + the fixed priority fee the bot sends (50,000 lamports) + a tip, per leg
    return float(getattr(cfg, "SWEEP_TX_COST_SOL", 0.000055)) + float(getattr(cfg, "SWEEP_TIP_SOL", 0.001))


def _rent_sol() -> float:
    # the buy has to create a token account; its rent is not recovered here
    return float(getattr(cfg, "SWEEP_TOKEN_ACCOUNT_RENT_SOL", 0.00203928))


def curve_buy(v_sol: int, v_tok: int, sol_in: float) -> tuple[int, int, int]:
    """
    Buy with sol_in SOL against virtual reserves (lamports, raw tokens).
    Returns (tokens_out_raw, new_v_sol, new_v_tok). Fee is taken from SOL in.
    """
    if v_sol <= 0 or v_tok <= 0 or sol_in <= 0:
        return 0, v_sol, v_tok
    lam_in = int(sol_in * LAMPORTS)
    lam_net = lam_in * (10_000 - _fee_bps()) // 10_000
    k = v_sol * v_tok
    new_v_sol = v_sol + lam_net
    new_v_tok = k // new_v_sol
    tokens_out = v_tok - new_v_tok
    return max(0, tokens_out), new_v_sol, new_v_tok


def curve_sell(v_sol: int, v_tok: int, tokens_in: int) -> tuple[float, int, int]:
    """Sell tokens_in raw tokens into the curve. Returns (sol_out, new_v_sol, new_v_tok), fee on SOL out."""
    if v_sol <= 0 or v_tok <= 0 or tokens_in <= 0:
        return 0.0, v_sol, v_tok
    k = v_sol * v_tok
    new_v_tok = v_tok + tokens_in
    new_v_sol = k // new_v_tok
    lam_out = v_sol - new_v_sol
    lam_net = lam_out * (10_000 - _fee_bps()) // 10_000
    return max(0, lam_net) / LAMPORTS, new_v_sol, new_v_tok


# ── Rules ───────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Rule:
    tp_pct: float | None          # take profit on mid price, e.g. 100 = 2x
    sl_pct: float | None          # stop loss on mid price, e.g. 30
    trail_pct: float | None       # trailing stop from the running high, e.g. 25
    time_stop_s: int | None       # exit at first checkpoint >= this many seconds
    partial_pct: float            # fraction (0-100) sold at TP; remainder rides on SL/trail/time

    def label(self) -> str:
        parts = []
        parts.append(f"TP{self.tp_pct:g}" if self.tp_pct is not None else "TP-")
        parts.append(f"SL{self.sl_pct:g}" if self.sl_pct is not None else "SL-")
        if self.trail_pct is not None:
            parts.append(f"TR{self.trail_pct:g}")
        if self.time_stop_s is not None:
            parts.append(f"T{self.time_stop_s}s")
        if self.partial_pct < 100:
            parts.append(f"P{self.partial_pct:g}")
        return " ".join(parts)


def default_grid() -> list[Rule]:
    rules: list[Rule] = []
    for tp, sl, trail, ts, part in product(
        (None, 50.0, 100.0, 200.0),
        (None, 20.0, 30.0, 50.0),
        (None, 25.0, 40.0),
        (None, 300, 900, 3600),
        (100.0, 50.0),
    ):
        if tp is None and sl is None and trail is None and ts is None:
            continue
        if part < 100 and tp is None:
            continue
        rules.append(Rule(tp, sl, trail, ts, part))
    # baseline: hold to the last checkpoint
    rules.append(Rule(None, None, None, 10**9, 100.0))
    return rules


# ── Simulation ──────────────────────────────────────────────────────────────

@dataclass
class Path:
    decision_id: str
    mint: str
    symbol: str
    seen_at: str
    points: list[dict] = field(default_factory=list)  # sorted by checkpoint_s, each with v_sol/v_tok/status


def load_paths(since_hours: float | None = None, kind: str = "sol") -> list[Path]:
    """Journaled paths for one kind of curve (bot.journal.curve_kind); kind="" loads every kind."""
    since = None
    if since_hours:
        since = (datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=since_hours)).isoformat()
    rows = db.get_path_matrix(since=since, limit=10_000_000)
    by_id: dict[str, Path] = {}
    for r in rows:
        if kind and journal.curve_kind(r.get("curve_quote"), r.get("curve_mayhem")) != kind:
            continue
        p = by_id.get(r["decision_id"])
        if p is None:
            p = Path(r["decision_id"], r.get("mint") or "", r.get("symbol") or "", r.get("seen_at") or "")
            by_id[r["decision_id"]] = p
        p.points.append(r)
    out = []
    for p in by_id.values():
        p.points.sort(key=lambda x: int(x["checkpoint_s"]))
        out.append(p)
    out.sort(key=lambda p: p.seen_at)
    return out


def simulate(path: Path, rule: Rule, size_sol: float, entry_cp: int) -> dict | None:
    """
    Enter at the first checkpoint >= entry_cp with usable reserves; evaluate the
    rule at each later checkpoint. Returns a trade result or None if the path
    has no usable entry or nothing after it.
    """
    pts = [pt for pt in path.points if pt.get("v_sol_lamports") and pt.get("v_tokens_raw")]
    entry = next((pt for pt in pts if int(pt["checkpoint_s"]) >= entry_cp and pt["status"] in ("ok", "complete")), None)
    if entry is None:
        return None
    later = [pt for pt in path.points if int(pt["checkpoint_s"]) > int(entry["checkpoint_s"])]
    if not later:
        return None

    v_sol, v_tok = int(entry["v_sol_lamports"]), int(entry["v_tokens_raw"])
    tokens, v_sol_after, v_tok_after = curve_buy(v_sol, v_tok, size_sol)
    if tokens <= 0:
        return None
    entry_mid = (v_sol / LAMPORTS) / v_tok  # SOL per raw unit before our buy
    # What our own buy put into the curve and took out of it. The journal's later
    # reserves are the market without us, so fold these back in before selling —
    # otherwise the sell pays the price impact our buy already paid.
    lam_added, tok_taken = v_sol_after - v_sol, v_tok - v_tok_after
    cost = size_sol + _tx_cost_sol() + _rent_sol()
    remaining = tokens
    realized = 0.0
    high = entry_mid
    exit_reason = None
    exit_cp = None

    for pt in later:
        cp = int(pt["checkpoint_s"])
        if pt["status"] == "complete" and pt.get("price_sol_per_token"):
            # Graduated to PumpSwap: the curve stops here, at its final price. What
            # the token does after migration is not tracked, so this is the exit.
            gross = (remaining / 10**TOKEN_DECIMALS) * float(pt["price_sol_per_token"])
            realized += gross * (10_000 - _fee_bps()) / 10_000 - _tx_cost_sol()
            remaining = 0
            exit_reason, exit_cp = "GRADUATED", cp
            break
        if pt["status"] == "missing" or not pt.get("v_sol_lamports") or not pt.get("v_tokens_raw"):
            # curve gone: treat as total loss of what is still held
            exit_reason, exit_cp = "MISSING", cp
            remaining = 0
            break
        ps, ptk = int(pt["v_sol_lamports"]), int(pt["v_tokens_raw"])
        mid = (ps / LAMPORTS) / ptk
        high = max(high, mid)
        chg = (mid / entry_mid - 1.0) * 100.0
        dd_from_high = (mid / high - 1.0) * 100.0

        def _sell(frac: float) -> None:
            nonlocal remaining, realized
            n = int(remaining * frac)
            if n <= 0:
                return
            sol_out, _, _ = curve_sell(ps + lam_added, ptk - tok_taken, n)
            realized += sol_out - _tx_cost_sol()
            remaining -= n

        # Stop conditions first (conservative), then profit taking
        if rule.sl_pct is not None and chg <= -rule.sl_pct:
            _sell(1.0); exit_reason, exit_cp = "SL", cp; break
        if rule.trail_pct is not None and high > entry_mid and dd_from_high <= -rule.trail_pct:
            _sell(1.0); exit_reason, exit_cp = "TRAIL", cp; break
        if rule.tp_pct is not None and chg >= rule.tp_pct and remaining == tokens:
            _sell(rule.partial_pct / 100.0)
            if remaining == 0:
                exit_reason, exit_cp = "TP", cp; break
        if rule.time_stop_s is not None and cp >= rule.time_stop_s:
            _sell(1.0); exit_reason, exit_cp = "TIME", cp; break

    if remaining > 0:
        # Still holding at the last checkpoint: mark at the last usable curve state
        last = next((pt for pt in reversed(later) if pt.get("v_sol_lamports") and pt.get("v_tokens_raw")), None)
        if last is not None:
            sol_out, _, _ = curve_sell(int(last["v_sol_lamports"]) + lam_added,
                                       int(last["v_tokens_raw"]) - tok_taken, remaining)
            realized += sol_out - _tx_cost_sol()
            exit_reason = exit_reason or "END"
            exit_cp = exit_cp or int(last["checkpoint_s"])
        remaining = 0

    pnl = realized - cost
    return {"decision_id": path.decision_id, "mint": path.mint, "symbol": path.symbol, "seen_at": path.seen_at,
            "entry_cp": int(entry["checkpoint_s"]), "exit_cp": exit_cp, "exit_reason": exit_reason,
            "cost_sol": cost, "realized_sol": realized, "pnl_sol": pnl, "pnl_pct": pnl / cost * 100.0}


def _quantile(xs: list[float], q: float) -> float | None:
    if not xs:
        return None
    ys = sorted(xs)
    return ys[min(len(ys) - 1, int(q * len(ys)))]


def evaluate(rules: list[Rule], paths: list[Path], size_sol: float, entry_cp: int) -> list[dict]:
    results = []
    for rule in rules:
        trades = [t for t in (simulate(p, rule, size_sol, entry_cp) for p in paths) if t]
        if not trades:
            continue
        pnls = [t["pnl_sol"] for t in trades]
        equity, peak, max_dd = 0.0, 0.0, 0.0
        for x in pnls:  # trades are in seen_at order
            equity += x
            peak = max(peak, equity)
            max_dd = max(max_dd, peak - equity)
        reasons: dict[str, int] = {}
        for t in trades:
            reasons[t["exit_reason"] or "?"] = reasons.get(t["exit_reason"] or "?", 0) + 1
        results.append({
            "rule": rule.label(), "n": len(trades),
            "win_rate_pct": round(100.0 * sum(1 for x in pnls if x > 0) / len(pnls), 1),
            "total_pnl_sol": round(sum(pnls), 4),
            "mean_pnl_sol": round(statistics.fmean(pnls), 5),
            "median_pnl_sol": round(statistics.median(pnls), 5),
            "p10_pnl_sol": round(_quantile(pnls, 0.10), 5),
            "p90_pnl_sol": round(_quantile(pnls, 0.90), 5),
            "max_drawdown_sol": round(max_dd, 4),
            "exits": reasons,
        })
    results.sort(key=lambda r: (r["median_pnl_sol"], r["p10_pnl_sol"]), reverse=True)
    return results


def run(size_sol: float | None = None, since_hours: float | None = None, entry_cp: int = 30,
        rules: list[Rule] | None = None, kind: str = "sol") -> dict[str, Any]:
    size = float(size_sol if size_sol is not None else getattr(cfg, "BUY_AMOUNT_SOL", 0.5))
    paths = load_paths(since_hours, kind=kind)
    usable = [p for p in paths if len(p.points) >= 2]
    table = evaluate(rules or default_grid(), usable, size, entry_cp)
    return {
        "kind": kind,
        "paths_total": len(paths), "paths_usable": len(usable), "size_sol": size, "entry_checkpoint_s": entry_cp,
        "fee_bps": _fee_bps(), "tx_cost_sol_per_leg": _tx_cost_sol(), "token_account_rent_sol": _rent_sol(),
        "assumptions": [
            "entry at the first checkpoint >= entry_checkpoint_s using constant-product curve math (impact + fee)",
            "our own buy is folded into the reserves before selling, so its impact is charged once",
            "rules evaluated only at journal checkpoints; intra-checkpoint TP/SL hits are missed",
            "status=missing checkpoint counts as total loss of what is still held",
            "a graduation exits at the final curve price; what happens after migration is not tracked",
            "ranked by median then p10 PnL; ignore the mean",
        ],
        "rules": table,
    }


def _print_table(res: dict[str, Any], top: int = 25) -> None:
    print(f"kind={res['kind'] or 'all'}  paths={res['paths_usable']}/{res['paths_total']} usable  size={res['size_sol']} SOL  "
          f"entry=+{res['entry_checkpoint_s']}s  fee={res['fee_bps']}bps  tx={res['tx_cost_sol_per_leg']} SOL/leg")
    if not res["rules"]:
        print("No usable paths yet. Run the bot in paper mode so the journal collects checkpoints.")
        return
    hdr = f"{'rule':<28}{'n':>5}{'win%':>7}{'median':>10}{'p10':>10}{'p90':>10}{'total':>10}{'maxDD':>9}  exits"
    print(hdr); print("-" * len(hdr))
    for r in res["rules"][:top]:
        print(f"{r['rule']:<28}{r['n']:>5}{r['win_rate_pct']:>7.1f}{r['median_pnl_sol']:>10.4f}{r['p10_pnl_sol']:>10.4f}"
              f"{r['p90_pnl_sol']:>10.4f}{r['total_pnl_sol']:>10.3f}{r['max_drawdown_sol']:>9.3f}  {r['exits']}")
    print("\nAssumptions:"); [print(f"  - {a}") for a in res["assumptions"]]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Exit-rule sweep over journaled price paths")
    ap.add_argument("--size", type=float, default=None, help="entry size in SOL (default BUY_AMOUNT_SOL)")
    ap.add_argument("--hours", type=float, default=None, help="only candidates seen in the last N hours")
    ap.add_argument("--entry-cp", type=int, default=30, help="enter at the first checkpoint >= this many seconds")
    ap.add_argument("--top", type=int, default=25)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--export", metavar="CSV", help="write every rule row to CSV")
    ap.add_argument("--kind", default="sol", choices=["sol", "mayhem", "other_quote", ""],
                    help="curve kind: sol (ordinary, default), mayhem, other_quote, '' for all")
    args = ap.parse_args(argv)
    res = run(size_sol=args.size, since_hours=args.hours, entry_cp=args.entry_cp, kind=args.kind)
    if args.export:
        import csv
        with open(args.export, "w", newline="", encoding="utf-8") as fh:
            cols = ["rule", "n", "win_rate_pct", "median_pnl_sol", "p10_pnl_sol", "p90_pnl_sol", "mean_pnl_sol",
                    "total_pnl_sol", "max_drawdown_sol", "exits"]
            w = csv.DictWriter(fh, fieldnames=cols); w.writeheader()
            for r in res["rules"]:
                w.writerow({c: (json.dumps(r[c]) if c == "exits" else r[c]) for c in cols})
        print(f"wrote {len(res['rules'])} rule rows to {args.export}")
    if args.json:
        print(json.dumps(res, indent=2, default=str))
    elif not args.export:
        _print_table(res, top=args.top)
    return 0


if __name__ == "__main__":
    sys.exit(main())
