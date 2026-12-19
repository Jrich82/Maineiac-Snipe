"""
kol_score.py — which KOLs a follower can actually make money behind.

Two different numbers per wallet, and the gap between them is the point:

  KOL P&L     what the wallet itself made, from its own buys and sells
              (average-cost per token, an episode closes when it is ~flat).
  Copy return what a follower would have made: in at the price sampled
              KOL_COPY_DELAY_S after the KOL's buy, out at the price sampled
              KOL_COPY_DELAY_S after the KOL's first sell (or at the horizon if
              they held), less fee and slippage on both legs.

A KOL who makes money while their copiers lose it is selling to their copiers.
The `farmed` rate counts that directly: buys the KOL sold out of within
KOL_FARM_WINDOW_S while other wallets were net buying in the flow window.

Ranked on median and p10, never mean: memecoin returns are fat-tailed and the
mean is one lucky path (same rule as REVIEW.md §4). Below KOL_MIN_SAMPLES
complete copy trades the verdict is NEED DATA, whatever the numbers look like.
"""

from __future__ import annotations

import argparse
import json
import statistics
import time
from typing import Any

from bot import config as cfg


def _q(xs: list[float], q: float) -> float | None:
    if not xs:
        return None
    s = sorted(xs)
    k = (len(s) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


# ── KOL's own P&L ───────────────────────────────────────────────────────────

def kol_episodes(trades: list[dict[str, Any]], flat_frac: float = 0.01) -> list[dict[str, Any]]:
    """
    Closed positions from one wallet's trades. Average cost per token; a sell
    realizes its share of cost. Closes when holdings fall under flat_frac of
    what was bought in the episode. Sells with no buy on record (bought before
    the history we have) are ignored rather than counted as free money.
    """
    out: list[dict[str, Any]] = []
    open_: dict[str, dict[str, float]] = {}
    for t in sorted(trades, key=lambda t: (t.get("ts") or 0, t.get("slot") or 0)):
        m = t["mint"]
        if t["side"] == "BUY":
            e = open_.setdefault(m, {"cost": 0.0, "held": 0.0, "bought": 0.0, "proceeds": 0.0,
                                     "basis_sold": 0.0, "opened": t.get("ts") or 0})
            e["cost"] += t["sol"]
            e["held"] += t["tokens"]
            e["bought"] += t["tokens"]
            continue
        e = open_.get(m)
        if not e or e["held"] <= 0:
            continue
        qty = min(t["tokens"], e["held"])
        basis = e["cost"] * qty / e["held"]
        e["cost"] -= basis
        e["held"] -= qty
        e["basis_sold"] += basis
        e["proceeds"] += t["sol"] * qty / t["tokens"] if t["tokens"] else 0.0
        if e["held"] <= flat_frac * e["bought"]:
            out.append({"mint": m, "cost": e["basis_sold"], "proceeds": e["proceeds"],
                        "pnl": e["proceeds"] - e["basis_sold"],
                        "roi": e["proceeds"] / e["basis_sold"] - 1 if e["basis_sold"] else 0.0,
                        "hold_s": (t.get("ts") or 0) - e["opened"]})
            del open_[m]
    return out


# ── Copy simulation ─────────────────────────────────────────────────────────

def net_return(entry: float, exit_: float, fee_pct: float, slip_pct: float) -> float:
    leg = (fee_pct + slip_pct) / 100.0
    return (exit_ * (1 - leg)) / (entry * (1 + leg)) - 1


def copy_trades(buys: list[dict[str, Any]], samples: list[dict[str, Any]], flows: list[dict[str, Any]],
                *, delay: int, horizon: int, fee_pct: float, slip_pct: float, farm_window: int,
                now: float | None = None) -> dict[str, Any]:
    """
    One follower outcome per live KOL buy. Returns complete trades plus counts
    of buys still pending (horizon not reached) and buys that cannot be scored
    (the entry sample or the exit sample was missed or empty).
    """
    now = time.time() if now is None else now
    by_trade: dict[int, dict[tuple[str, float], dict[str, Any]]] = {}
    for s in samples:
        by_trade.setdefault(s["trade_id"], {})[(s["kind"], float(s["offset_s"]))] = s
    flow_by = {f["trade_id"]: f for f in flows}
    done, pending, unscorable, farmed, flow_n = [], 0, 0, 0, 0
    for b in buys:
        ss = by_trade.get(b["id"], {})
        entry = ss.get(("cp", float(delay)))
        mirror = ss.get(("mirror", float(delay)))
        sold_in_time = mirror is not None and mirror["ref_ts"] <= b["ts"] + horizon
        exit_s = mirror if sold_in_time else ss.get(("cp", float(horizon)))
        if entry is None or entry["status"] in ("missed", "empty", "error"):
            unscorable += 1   # no fair entry price: never scored, whatever happened after
            continue
        if exit_s is None or exit_s["status"] == "due" or (entry and entry["status"] == "due"):
            if b["ts"] + horizon + 60 > now or (exit_s is not None and exit_s["status"] == "due"):
                pending += 1
            else:
                unscorable += 1
            continue
        if not entry or entry["status"] != "ok" or exit_s["status"] != "ok" or not entry["price"] or not exit_s["price"]:
            unscorable += 1
            continue
        r = net_return(entry["price"], exit_s["price"], fee_pct, slip_pct)
        f = flow_by.get(b["id"])
        was_farmed = False
        if f and f["status"] == "ok":
            flow_n += 1
            quick_sell = sold_in_time and mirror["ref_ts"] - b["ts"] <= farm_window
            was_farmed = bool(quick_sell and f["buy_sol"] > f["sell_sol"])
            farmed += was_farmed
        done.append({"trade_id": b["id"], "mint": b["mint"], "ret": r,
                     "kol_entry": b["price"], "copy_entry": entry["price"], "copy_exit": exit_s["price"],
                     "exit": "mirror" if sold_in_time else "horizon", "farmed": was_farmed})
    return {"trades": done, "pending": pending, "unscorable": unscorable,
            "farmed": farmed, "flow_n": flow_n}


def verdict(n: int, med: float | None, farm_rate: float | None, min_samples: int) -> str:
    if n < min_samples or med is None:
        return f"NEED DATA ({n}/{min_samples})"
    if med > 0:
        return "COPY"
    if farm_rate is not None and farm_rate >= 0.4:
        return "FADE"   # their buys are where followers become exit liquidity
    return "SKIP"


def wallet_report(w: dict[str, Any], trades: list[dict[str, Any]], samples: list[dict[str, Any]],
                  flows: list[dict[str, Any]], *, now: float | None = None) -> dict[str, Any]:
    eps = kol_episodes(trades)
    rois = [e["roi"] for e in eps]
    live_buys = [t for t in trades if t["side"] == "BUY" and t.get("live")]
    sim = copy_trades(live_buys, samples, flows, delay=int(cfg.KOL_COPY_DELAY_S),
                      horizon=int(cfg.KOL_COPY_HORIZON_S), fee_pct=float(cfg.KOL_COPY_FEE_PCT),
                      slip_pct=float(cfg.KOL_COPY_SLIPPAGE_PCT), farm_window=int(cfg.KOL_FARM_WINDOW_S), now=now)
    rets = [t["ret"] for t in sim["trades"]]
    # How much worse a copier's entry was than the KOL's own fill.
    gaps = [t["copy_entry"] / t["kol_entry"] - 1 for t in sim["trades"] if t["kol_entry"]]
    farm_rate = sim["farmed"] / sim["flow_n"] if sim["flow_n"] else None
    med = _q(rets, 0.5)
    return {
        "address": w["address"], "label": w.get("label") or "",
        "kol_closed": len(eps),
        "kol_win_rate": sum(r > 0 for r in rois) / len(rois) if rois else None,
        "kol_median_roi": _q(rois, 0.5),
        "kol_pnl_sol": sum(e["pnl"] for e in eps),
        "kol_median_hold_s": _q([e["hold_s"] for e in eps], 0.5),
        "live_buys": len(live_buys),
        "copy_n": len(rets), "copy_pending": sim["pending"], "copy_unscorable": sim["unscorable"],
        "copy_median": med, "copy_p10": _q(rets, 0.1), "copy_win_rate": (sum(r > 0 for r in rets) / len(rets)) if rets else None,
        "entry_gap_median": _q(gaps, 0.5),
        "farm_rate": farm_rate,
        "verdict": verdict(len(rets), med, farm_rate, int(cfg.KOL_MIN_SAMPLES)),
    }


def build_report(now: float | None = None) -> dict[str, Any]:
    from bot import kol_tracker as kt
    rows = []
    with kt._conn() as c:
        ws = [dict(r) for r in c.execute("SELECT * FROM kol_wallets")]
        for w in ws:
            trades = [dict(r) for r in c.execute("SELECT * FROM kol_trades WHERE wallet=?", (w["address"],))]
            ids = [t["id"] for t in trades]
            samples, flows = [], []
            if ids:
                q = ",".join("?" * len(ids))
                samples = [dict(r) for r in c.execute(f"SELECT * FROM kol_samples WHERE trade_id IN ({q})", ids)]
                flows = [dict(r) for r in c.execute(f"SELECT * FROM kol_flow WHERE trade_id IN ({q})", ids)]
            rows.append(wallet_report(w, trades, samples, flows, now=now))
        miss = dict(c.execute("SELECT status, COUNT(*) FROM kol_samples GROUP BY status").fetchall())
    order = {"COPY": 0, "FADE": 1, "SKIP": 2}
    rows.sort(key=lambda r: (order.get(r["verdict"], 3), -(r["copy_median"] if r["copy_median"] is not None else -9),
                             -(r["copy_p10"] if r["copy_p10"] is not None else -9)))
    return {
        "assumptions": {"copy_delay_s": cfg.KOL_COPY_DELAY_S, "fee_pct_per_side": cfg.KOL_COPY_FEE_PCT,
                        "slippage_pct_per_side": cfg.KOL_COPY_SLIPPAGE_PCT, "horizon_s": cfg.KOL_COPY_HORIZON_S,
                        "min_samples": cfg.KOL_MIN_SAMPLES, "farm_window_s": cfg.KOL_FARM_WINDOW_S},
        "sample_status": miss,
        "wallets": rows,
    }


# ── Printing ────────────────────────────────────────────────────────────────

def _pct(x: float | None) -> str:
    return "   -  " if x is None else f"{x * 100:+6.1f}%"


def print_report(rep: dict[str, Any]) -> None:
    a = rep["assumptions"]
    print(f"Copier: in {a['copy_delay_s']}s after the KOL, out {a['copy_delay_s']}s after their first sell "
          f"(or {a['horizon_s'] // 60}m), {a['fee_pct_per_side']}% fee + {a['slippage_pct_per_side']}% slippage per side.")
    st = rep["sample_status"]
    if st:
        total = sum(st.values())
        print(f"Samples: {st.get('ok', 0)} ok, {st.get('missed', 0)} missed, {st.get('empty', 0)} empty, "
              f"{st.get('due', 0)} due of {total}" + ("  <- many missed: is the websocket up?" if st.get("missed", 0) > total / 3 else ""))
    print()
    hdr = f"{'wallet':<16} {'verdict':<16} {'KOL med':>8} {'KOL win':>8} {'KOL SOL':>8}  {'copy n':>6} {'copy med':>8} {'copy p10':>8} {'gap':>8} {'farmed':>7}"
    print(hdr)
    print("-" * len(hdr))
    for r in rep["wallets"]:
        name = (r["label"] or r["address"][:8] + "…")[:16]
        print(f"{name:<16} {r['verdict']:<16} {_pct(r['kol_median_roi']):>8} {_pct(r['kol_win_rate']):>8} "
              f"{r['kol_pnl_sol']:>8.2f}  {r['copy_n']:>6} {_pct(r['copy_median']):>8} {_pct(r['copy_p10']):>8} "
              f"{_pct(r['entry_gap_median']):>8} {_pct(r['farm_rate']):>7}")
    print()
    print("KOL = the wallet's own closed positions. copy = what a follower got. gap = how much higher the")
    print("follower's entry was than the KOL's fill. farmed = quick KOL exits into net follower buying.")


# ── CLI: maineiac kol ... ───────────────────────────────────────────────────

def main(argv: list[str] | None = None) -> int:
    import asyncio
    import httpx
    from bot import kol_tracker as kt

    ap = argparse.ArgumentParser(prog="maineiac kol", description="KOL tracker + scorer (measurement only)")
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("add", help="track a wallet"); p.add_argument("address"); p.add_argument("label", nargs="?", default="")
    p = sub.add_parser("remove", help="stop tracking a wallet"); p.add_argument("address")
    sub.add_parser("list", help="tracked wallets")
    p = sub.add_parser("backfill", help="read wallets' past swaps (KOL P&L only, no copy samples)")
    p.add_argument("address", nargs="?"); p.add_argument("--max-tx", type=int, default=None)
    p = sub.add_parser("report", help="verdict per wallet"); p.add_argument("--json", action="store_true")
    sub.add_parser("watch", help="run the tracker in the foreground (KOL_ENABLED not needed)")
    args = ap.parse_args(argv)

    if args.cmd == "add":
        kt.add_wallet(args.address, args.label); print(f"tracking {args.label or args.address}"); return 0
    if args.cmd == "remove":
        print("removed" if kt.remove_wallet(args.address) else "not tracked"); return 0
    if args.cmd == "list":
        for w in kt.wallets():
            print(f"{w['address']}  {w['label']}")
        return 0
    if args.cmd == "backfill":
        targets = [args.address] if args.address else [w["address"] for w in kt.wallets()]

        async def _bf():
            async with httpx.AsyncClient(timeout=30.0) as client:
                for a in targets:
                    st = await kt.backfill_wallet(client, a, args.max_tx)
                    print(f"{a[:8]}…  read {st['tx_read']} tx, {st['inserted']} swaps"
                          + ("  (more history exists; raise --max-tx)" if st["truncated"] else ""))
        asyncio.run(_bf()); return 0
    if args.cmd == "report":
        rep = build_report()
        print(json.dumps(rep, indent=2)) if args.json else print_report(rep)
        return 0
    if args.cmd == "watch":
        cfg.KOL_ENABLED = True
        try:
            asyncio.run(kt.run_kol_tracker())
        except KeyboardInterrupt:
            pass
        return 0
    ap.print_help()
    return 0
