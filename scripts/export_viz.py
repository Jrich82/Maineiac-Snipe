"""
export_viz.py — snapshot the journal into a small JSON payload for the visual.

The published chart lives on claude.ai and cannot reach 127.0.0.1: an artifact's
CSP blocks fetch to every host, so the page can never poll this bot directly.
Instead the page reads documents from its own store, and this script produces
what goes in them. A scheduled task runs this and pushes the result.

  python scripts/export_viz.py                 -> writes viz.json next to the DB
  python scripts/export_viz.py --paths 300     -> smaller path sample
  python scripts/export_viz.py --stdout        -> print, write nothing

A graduation counts as an outcome at the final curve price, launches that had
already graduated at their first reading are set aside, and curves not yet read
are left out rather than counted as ordinary.

Launches are split by the kind of curve they trade on (bot.journal.curve_kind).
Ordinary SOL curves are the headline. Mayhem-mode curves, where an AI agent
trades the token for its first 24 hours, are real prices from a different
market and get their own block. Curves quoted in another asset (PUMP, USDC,
tokenized stocks) are left out: their reserves are not SOL, so a ratio against
the SOL launch price means nothing.

Path sampling keeps every ordinary token that cleared the take-profit threshold
and a random sample of the rest, because at true proportions the winners are
invisible. Mayhem has too many winners to keep them all, so those are sampled
as well. The page says so; the honest rates are in the stats block.
"""

from __future__ import annotations

import argparse
import json
import random
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import bot.config  # noqa: F401  (loads .env so DATA_DIR is honoured)
from bot import database as db
from bot import journal

CHECKPOINTS = [0, 30, 60, 300, 900, 3600]
TARGET = 2.35          # what a 2x TP needs after slippage on both legs
STOP = 0.824           # where a 30% stop fires after slippage
SAMPLE_SEED = 7
RECORDING_GAP_S = 600  # no launch for this long means the bot was down, not that the market was quiet

Series = list[tuple[int, float]]


def _checkpoint_table(series: list[Series]) -> list[dict]:
    at: dict[int, list[float]] = {cp: [] for cp in CHECKPOINTS[1:]}
    for s in series:
        for cp, v in s:
            if cp in at:
                at[cp].append(v)
    out = []
    for cp, vals in at.items():
        vals.sort()
        n = len(vals)
        def pct(thr: float, above: bool) -> float:
            hits = sum(1 for v in vals if (v >= thr if above else v <= thr))
            return round(100.0 * hits / n, 1) if n else 0.0
        def q(qq: float) -> float | None:
            return round(vals[min(n - 1, int(qq * n))], 6) if n else None
        out.append({"t": cp, "n": n, "ge2": pct(2.0, True), "ge235": pct(TARGET, True),
                    "le824": pct(STOP, False), "le50": pct(0.5, False),
                    "median": q(0.5), "p10": q(0.10), "p90": q(0.90)})
    return out


def _group(full: list[Series], based: list[Series], n_rest: int, winner_cap: int | None,
           rng: random.Random) -> tuple[dict, list[Series]]:
    """Stats for one curve kind, plus the paths drawn for it."""
    winners = [s for s in full if s[-1][1] >= TARGET]
    rest = [s for s in full if s[-1][1] < TARGET]
    kept = winners if winner_cap is None or len(winners) <= winner_cap else rng.sample(winners, winner_cap)
    sample = kept + rng.sample(rest, min(n_rest, len(rest)))
    return {
        "tracked": len(full),
        "winners": len(winners),
        "sampled_winners": len(kept),
        "sampled_rest": len(sample) - len(kept),
        "best": round(max((s[-1][1] for s in full), default=0), 1),
        "checkpoints": _checkpoint_table(based),
    }, sample


def _recorded_hours(conn: sqlite3.Connection) -> float:
    """Hours actually collected: the window minus every silence longer than RECORDING_GAP_S."""
    total, prev = 0.0, None
    for (seen,) in conn.execute("SELECT seen_at FROM decisions ORDER BY seen_at"):
        t = datetime.fromisoformat(seen)
        if prev is not None and (t - prev).total_seconds() < RECORDING_GAP_S:
            total += (t - prev).total_seconds()
        prev = t
    return round(total / 3600, 1)


def build(n_paths: int = 400, n_mayhem: int = 160, mayhem_winner_cap: int = 80) -> dict:
    conn = sqlite3.connect(f"file:{db.DB_PATH}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    total, mints, first_seen, last_seen = conn.execute(
        "SELECT COUNT(*), COUNT(DISTINCT mint), MIN(seen_at), MAX(seen_at) FROM decisions"
    ).fetchone()

    kind_of: dict[str, str] = {}
    untagged: set[str] = set()
    for r in conn.execute("SELECT decision_id, curve_quote, curve_mayhem FROM decisions"):
        kind_of[r["decision_id"]] = journal.curve_kind(r["curve_quote"], r["curve_mayhem"])
        if r["curve_quote"] is None:
            untagged.add(r["decision_id"])

    by_id: dict[str, dict[int, float]] = {}
    for r in conn.execute(
        "SELECT decision_id, checkpoint_s, price_sol_per_token FROM candidate_path "
        "WHERE price_sol_per_token IS NOT NULL"
    ):
        by_id.setdefault(r["decision_id"], {})[r["checkpoint_s"]] = r["price_sol_per_token"]

    # A curve that had already graduated at its first reading was never a launch
    # anyone could trade: the dev buy completed it in the create transaction.
    instant, seen = set(), set()
    for r in conn.execute(
        "SELECT decision_id, status FROM candidate_path WHERE checkpoint_s > 0 ORDER BY checkpoint_s"
    ):
        if r["decision_id"] in seen:
            continue
        seen.add(r["decision_id"])
        if r["status"] == "complete":
            instant.add(r["decision_id"])

    full: dict[str, list[Series]] = {k: [] for k in journal.CURVE_KINDS}
    based: dict[str, list[Series]] = {k: [] for k in journal.CURVE_KINDS}
    untagged_tracked = instant_tracked = 0
    for did, pts in by_id.items():
        base = pts.get(0)
        if not base or base <= 0:
            continue
        if did in instant:
            instant_tracked += 1
            continue
        kind = kind_of.get(did, "unknown")
        series = [(cp, pts[cp] / base) for cp in CHECKPOINTS if cp in pts]
        based[kind].append(series)
        if len(series) >= 5:
            full[kind].append(series)
            if did in untagged:
                untagged_tracked += 1

    rng = random.Random(SAMPLE_SEED)
    sol, sol_paths = _group(full["sol"], based["sol"], n_paths, None, rng)
    mayhem, mayhem_paths = _group(full["mayhem"], based["mayhem"], n_mayhem, mayhem_winner_cap, rng)
    recorded = _recorded_hours(conn)
    conn.close()

    return {
        "generated_at": last_seen,
        "window": {"first": first_seen, "last": last_seen, "rows": total, "mints": mints,
                   "recorded_hours": recorded},
        "groups": {"sol": sol, "mayhem": mayhem},
        "excluded": {"other_quote": sum(1 for k in kind_of.values() if k == "other_quote"),
                     "instant_graduations": instant_tracked},
        "untagged_tracked": untagged_tracked,
        # The fields a page from before the split reads, equal to the ordinary
        # group, so an old page still shows correct numbers.
        **{k: sol[k] for k in ("checkpoints", "tracked", "winners", "sampled_rest", "best")},
        "paths": [{"g": "sol", "r": [[cp, round(v, 5)] for cp, v in s]} for s in sol_paths]
                 + [{"g": "mayhem", "r": [[cp, round(v, 5)] for cp, v in s]} for s in mayhem_paths],
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--paths", type=int, default=400, help="how many ordinary non-winners to sample")
    ap.add_argument("--mayhem-paths", type=int, default=160, help="how many Mayhem non-winners to sample")
    ap.add_argument("--stdout", action="store_true", help="print instead of writing a file")
    ap.add_argument("--out", default="", help="output path (default: <data dir>/viz.json)")
    args = ap.parse_args()

    payload = build(args.paths, args.mayhem_paths)
    text = json.dumps(payload, separators=(",", ":"))

    if args.stdout:
        print(text)
        return 0

    out = Path(args.out) if args.out else (db.DB_DIR / "viz.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    print(f"wrote {out}  ({len(text) // 1024} KB)")

    # Split for the artifact's document store: stats is tiny and carries every
    # number on the page, paths is the drawn sample. Two documents rather than
    # one so a large path sample can never push the stats over a size limit.
    # Ratios go to 3dp — more precision than the chart can resolve.
    stats = {k: payload[k] for k in ("generated_at", "window", "groups", "excluded", "untagged_tracked",
                                     "checkpoints", "tracked", "winners", "sampled_rest", "best")}
    paths = {"generated_at": payload["generated_at"],
             "paths": [{"g": p_["g"], "r": [[t, round(v, 3)] for t, v in p_["r"]]} for p_ in payload["paths"]]}
    for name, obj in (("db_stats.json", stats), ("db_paths.json", paths)):
        f = out.parent / name
        f.write_text(json.dumps(obj, separators=(",", ":")), encoding="utf-8")
        print(f"wrote {f}  ({f.stat().st_size // 1024} KB)")
    w = payload["window"]
    print(f"  window   {w['first'][:16]} -> {w['last'][:16]}  ({w['recorded_hours']}h recorded)")
    for label, g in (("ordinary", payload["groups"]["sol"]), ("mayhem", payload["groups"]["mayhem"])):
        last = g["checkpoints"][-1]
        print(f"  {label:9}tracked {g['tracked']}  winners {g['winners']}  best {g['best']}x   "
              f"at +1h >=2.35x {last['ge235']}%  <=0.824x {last['le824']}%  median {last['median']}")
    print(f"  excluded {payload['excluded']['other_quote']} tokens quoted in another asset, "
          f"{payload['excluded']['instant_graduations']} that graduated before their first reading; "
          f"{payload['untagged_tracked']} tracked tokens untagged (scripts/backfill_curve_kind.py tags them)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
