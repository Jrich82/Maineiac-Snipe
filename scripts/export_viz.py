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

Path sampling oversamples tokens that cleared the take-profit threshold (up to
--winner-cap ordinary, 80 Mayhem, chosen at random) against a random sample of
the rest, because at true proportions the winners are invisible. The cap keeps
db_paths.json under the artifact store's 256 KB document limit. The page says
so; the honest rates are in the stats block.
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

# The twelve readings taken since 2026-09-13 plus launch; older tokens carry
# only the original five, which are a subset. A path is "full" at 5+ points.
CHECKPOINTS = [0, 10, 20, 30, 45, 60, 120, 180, 300, 600, 900, 1800, 3600]
TARGET = 2.35          # what a 2x TP needs after slippage on both legs
STOP = 0.824           # where a 30% stop fires after slippage
SAMPLE_SEED = 7
RECORDING_GAP_S = 600  # no launch for this long means the bot was down, not that the market was quiet
DOC_LIMIT_BYTES = 262144  # the artifact store refuses a larger document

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


def _quantiles(vals: list[float]) -> dict:
    r = sorted(vals)
    n = len(r)
    q = lambda qq: round(r[min(n - 1, int(qq * n))], 3) if n else None  # noqa: E731
    return {"median": q(0.5), "p10": q(0.10), "p90": q(0.90)}


def _after_graduation(conn: sqlite3.Connection) -> dict:
    """
    What ordinary graduates are worth after they migrate: the PumpSwap pool's
    price at fixed ages after graduation, as a multiple of the final curve
    price. Collected by bot.pools since 2026-09-13, so it starts thin.
    """
    grad = journal.GRADUATION_PRICE_SOL_PER_TOKEN
    by_cp: dict[int, dict] = {}
    for cp, status, price in conn.execute(
        "SELECT g.checkpoint_s, g.status, g.price_sol_per_token FROM graduation_path g "
        "JOIN decisions d ON d.decision_id = g.decision_id "
        "WHERE d.curve_quote = 'SOL' AND COALESCE(d.curve_mayhem, 0) = 0"
    ):
        b = by_cp.setdefault(cp, {"n": 0, "gone": 0, "ratios": []})
        b["n"] += 1
        if status == "ok" and price:
            b["ratios"].append(price / grad)
        elif status == "missing":
            b["gone"] += 1
    out = []
    for cp in sorted(by_cp):
        b = by_cp[cp]
        r = b["ratios"]
        n = len(r)
        pct = lambda f: round(100.0 * sum(1 for v in r if f(v)) / n, 1) if n else 0.0  # noqa: E731
        out.append({"t": cp, "n": b["n"], "priced": n, "gone": b["gone"], **_quantiles(r),
                    "ge2": pct(lambda v: v >= 2), "ge10": pct(lambda v: v >= 10), "le05": pct(lambda v: v <= 0.5)})
    followed = conn.execute("SELECT COUNT(*) FROM decisions WHERE graduated_at IS NOT NULL").fetchone()[0]
    return {"followed": followed, "checkpoints": out}


def _first_minute(conn: sqlite3.Connection) -> dict:
    """Who bought in the first minute of the launches selected for reading (bot.early_trades)."""
    rows = conn.execute(
        "SELECT n_unique_buyers, n_create_slot_buys, top_buyer_share, dev_sell_at_s, sol_in "
        "FROM early_trades WHERE status = 'ok'"
    ).fetchall()
    selected = conn.execute("SELECT COUNT(*) FROM decisions WHERE early_trades IS NOT NULL").fetchone()[0]
    n = len(rows)
    if not n:
        return {"n": 0, "selected": selected}
    med = lambda xs: _quantiles([float(x) for x in xs if x is not None])["median"]  # noqa: E731
    return {
        "n": n, "selected": selected,
        "median_buyers": med([r[0] for r in rows]),
        "pct_bundled": round(100.0 * sum(1 for r in rows if (r[1] or 0) > 0) / n, 1),
        "median_top_share": med([r[2] for r in rows]),
        "pct_dev_sold": round(100.0 * sum(1 for r in rows if r[3] is not None) / n, 1),
        "median_sol_in": med([r[4] for r in rows]),
    }


def _recorded_hours(conn: sqlite3.Connection) -> float:
    """Hours actually collected: the window minus every silence longer than RECORDING_GAP_S."""
    total, prev = 0.0, None
    for (seen,) in conn.execute("SELECT seen_at FROM decisions ORDER BY seen_at"):
        t = datetime.fromisoformat(seen)
        if prev is not None and (t - prev).total_seconds() < RECORDING_GAP_S:
            total += (t - prev).total_seconds()
        prev = t
    return round(total / 3600, 1)


def build(n_paths: int = 400, n_mayhem: int = 160, mayhem_winner_cap: int = 80,
          winner_cap: int | None = 500) -> dict:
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
    sol, sol_paths = _group(full["sol"], based["sol"], n_paths, winner_cap, rng)
    mayhem, mayhem_paths = _group(full["mayhem"], based["mayhem"], n_mayhem, mayhem_winner_cap, rng)
    recorded = _recorded_hours(conn)
    graduation = _after_graduation(conn)
    early = _first_minute(conn)
    conn.close()

    return {
        "generated_at": last_seen,
        "window": {"first": first_seen, "last": last_seen, "rows": total, "mints": mints,
                   "recorded_hours": recorded},
        "groups": {"sol": sol, "mayhem": mayhem},
        "graduation": graduation,
        "early": early,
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
    ap.add_argument("--winner-cap", type=int, default=500,
                    help="most ordinary winners to draw (0 = all); keeps db_paths.json under the store's limit")
    ap.add_argument("--stdout", action="store_true", help="print instead of writing a file")
    ap.add_argument("--out", default="", help="output path (default: <data dir>/viz.json)")
    args = ap.parse_args()

    payload = build(args.paths, args.mayhem_paths, winner_cap=args.winner_cap or None)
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
    stats = {k: payload[k] for k in ("generated_at", "window", "groups", "graduation", "early", "excluded",
                                     "untagged_tracked", "checkpoints", "tracked", "winners", "sampled_rest", "best")}
    paths = {"generated_at": payload["generated_at"],
             "paths": [{"g": p_["g"], "r": [[t, round(v, 3)] for t, v in p_["r"]]} for p_ in payload["paths"]]}
    for name, obj in (("db_stats.json", stats), ("db_paths.json", paths)):
        f = out.parent / name
        f.write_text(json.dumps(obj, separators=(",", ":")), encoding="utf-8")
        print(f"wrote {f}  ({f.stat().st_size // 1024} KB)")
        if f.stat().st_size > DOC_LIMIT_BYTES:
            print(f"  WARNING {name} is over the artifact store's {DOC_LIMIT_BYTES // 1024} KB document limit "
                  f"and will be rejected; lower --paths or --winner-cap")
    w = payload["window"]
    print(f"  window   {w['first'][:16]} -> {w['last'][:16]}  ({w['recorded_hours']}h recorded)")
    for label, g in (("ordinary", payload["groups"]["sol"]), ("mayhem", payload["groups"]["mayhem"])):
        last = g["checkpoints"][-1]
        print(f"  {label:9}tracked {g['tracked']}  winners {g['winners']}  best {g['best']}x   "
              f"at +1h >=2.35x {last['ge235']}%  <=0.824x {last['le824']}%  median {last['median']}")
    g, e = payload["graduation"], payload["early"]
    print(f"  after graduation: {g['followed']} followed; " +
          ", ".join(f"+{c['t']}s n={c['priced']} median {c['median']}x" for c in g["checkpoints"]))
    print(f"  first minute: {e['n']} read of {e['selected']} selected" +
          (f"; median buyers {e['median_buyers']}, bundled {e['pct_bundled']}%, dev sold {e['pct_dev_sold']}%" if e["n"] else ""))
    print(f"  excluded {payload['excluded']['other_quote']} tokens quoted in another asset, "
          f"{payload['excluded']['instant_graduations']} that graduated before their first reading; "
          f"{payload['untagged_tracked']} tracked tokens untagged (scripts/backfill_curve_kind.py tags them)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
