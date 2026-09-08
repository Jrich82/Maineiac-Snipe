"""
export_viz.py — snapshot the journal into a small JSON payload for the visual.

The published chart lives on claude.ai and cannot reach 127.0.0.1: an artifact's
CSP blocks fetch to every host, so the page can never poll this bot directly.
Instead the page reads one document from its own store, and this script produces
what goes in it. A scheduled task runs this and pushes the result.

  python scripts/export_viz.py                 -> writes viz.json next to the DB
  python scripts/export_viz.py --paths 300     -> smaller path sample
  python scripts/export_viz.py --stdout        -> print, write nothing

Path sampling keeps every token that cleared the take-profit threshold and a
random sample of the rest, because at true proportions (about 1%) the winners
are invisible. The page says so; the honest rate is in the stats block.
"""

from __future__ import annotations

import argparse
import json
import random
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import bot.config  # noqa: F401  (loads .env so DATA_DIR is honoured)
from bot import database as db
from bot import journal

CHECKPOINTS = [0, 30, 60, 300, 900, 3600]
TARGET = 2.35          # what a 2x TP needs after slippage on both legs
SAMPLE_SEED = 7


def build(n_paths: int = 400) -> dict:
    summary = journal.summarize()
    conn = sqlite3.connect(f"file:{db.DB_PATH}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    rows = conn.execute(
        "SELECT COUNT(*), COUNT(DISTINCT mint), MIN(seen_at), MAX(seen_at) FROM decisions"
    ).fetchone()
    total, mints, first_seen, last_seen = rows

    by_id: dict[str, dict[int, float]] = {}
    for r in conn.execute(
        "SELECT decision_id, checkpoint_s, price_sol_per_token FROM candidate_path "
        "WHERE price_sol_per_token IS NOT NULL"
    ):
        by_id.setdefault(r["decision_id"], {})[r["checkpoint_s"]] = r["price_sol_per_token"]

    full = []
    for did, pts in by_id.items():
        base = pts.get(0)
        if not base or base <= 0:
            continue
        series = [(cp, pts[cp] / base) for cp in CHECKPOINTS if cp in pts]
        if len(series) >= 5:
            full.append({"r": [[cp, round(v, 5)] for cp, v in series]})

    winners = [p for p in full if p["r"][-1][1] >= TARGET]
    rest = [p for p in full if p["r"][-1][1] < TARGET]
    random.seed(SAMPLE_SEED)
    sample = winners + random.sample(rest, min(n_paths, len(rest)))

    cps = summary["by_checkpoint"]
    return {
        "generated_at": last_seen,
        "window": {"first": first_seen, "last": last_seen, "rows": total, "mints": mints},
        "checkpoints": [
            {"t": int(k), "n": v["n"], "ge2": v["pct_ge_2x"], "ge235": v["pct_ge_2_35x"],
             "le824": v["pct_le_0_824x"], "le50": v["pct_le_0_5x"],
             "median": v["ratio_median"], "p10": v["ratio_p10"], "p90": v["ratio_p90"]}
            for k, v in cps.items()
        ],
        "tracked": len(full),
        "winners": len(winners),
        "sampled_rest": len(sample) - len(winners),
        "paths": sample,
        "best": round(max((p["r"][-1][1] for p in full), default=0), 1),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--paths", type=int, default=400, help="how many non-winners to sample")
    ap.add_argument("--stdout", action="store_true", help="print instead of writing a file")
    ap.add_argument("--out", default="", help="output path (default: <data dir>/viz.json)")
    args = ap.parse_args()

    payload = build(args.paths)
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
    stats = {k: payload[k] for k in
             ("generated_at", "window", "checkpoints", "tracked", "winners", "sampled_rest", "best")}
    paths = {"generated_at": payload["generated_at"],
             "paths": [{"r": [[t, round(v, 3)] for t, v in p_["r"]]} for p_ in payload["paths"]]}
    for name, obj in (("db_stats.json", stats), ("db_paths.json", paths)):
        f = out.parent / name
        f.write_text(json.dumps(obj, separators=(",", ":")), encoding="utf-8")
        print(f"wrote {f}  ({f.stat().st_size // 1024} KB)")
    print(f"  window   {payload['window']['first'][:16]} -> {payload['window']['last'][:16]}")
    print(f"  tracked  {payload['tracked']}  winners {payload['winners']}  best {payload['best']}x")
    last = payload["checkpoints"][-1]
    print(f"  at +1h   >=2.35x {last['ge235']}%   <=0.824x {last['le824']}%   median {last['median']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
