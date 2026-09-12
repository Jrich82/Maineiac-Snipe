"""
backfill_curve_kind.py — tag journaled tokens with the kind of curve they trade on.

The path logger reads each token's quote mint and Mayhem flag from its curve
account and stores them on the decision (bot/journal.py). Tokens journaled
before that existed have neither, so this reads their curve accounts once and
fills them in. Both fields are fixed when the token is created, so reading the
account today gives the answer it would have given at launch.

Only untagged decisions whose curve was read at least once are fetched, so it
is safe to stop and re-run. One RPC stream with backoff: the bot shares the
same RPC key, and two sweeps at once get rate-limited (HTTP 429).

  python scripts/backfill_curve_kind.py
  python scripts/backfill_curve_kind.py --limit 500
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402

import bot.config  # noqa: E402,F401  (loads .env so DATA_DIR and RPC_URL are honoured)
from bot import database as db  # noqa: E402
from bot import journal  # noqa: E402

BATCH = 100  # getMultipleAccounts limit


async def _fetch(keys: list[str], client: httpx.AsyncClient, attempts: int = 6) -> list[dict | None]:
    delay = 2.0
    for attempt in range(attempts):
        try:
            return await journal.fetch_accounts(keys, client=client)
        except Exception as e:  # fetch_accounts redacts the RPC key from its errors
            if attempt == attempts - 1:
                raise
            print(f"  fetch failed ({e}); retrying in {delay:.0f}s")
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30.0)
    return []


async def run(limit: int, pace: float) -> int:
    rows = db.get_untagged_curves(limit=limit)
    by_curve: dict[str, list[str]] = {}
    derived_pairs: list[tuple[str, str]] = []
    for r in rows:
        # The feed sent the wrong account for about 12% of launches, so prefer the
        # curve derived from the mint and record that we moved the row onto it.
        key = journal.curve_address(r["mint"] or "") or r["bonding_curve"]
        if key != r["bonding_curve"]:
            derived_pairs.append((key, r["decision_id"]))
        by_curve.setdefault(key, []).append(r["decision_id"])
    db.set_derived_curves(derived_pairs)
    curves = list(by_curve)
    print(f"{len(rows)} untagged decisions on {len(curves)} curves "
          f"({len(derived_pairs)} moved onto the curve derived from their mint)")

    counts = {k: 0 for k in journal.CURVE_KINDS} | {"unreadable": 0}
    async with httpx.AsyncClient(timeout=20.0) as client:
        for i in range(0, len(curves), BATCH):
            chunk = curves[i:i + BATCH]
            kinds: dict[str, tuple[str, bool | None]] = {}
            for curve, acct in zip(chunk, await _fetch(chunk, client)):
                try:
                    dec = journal.decode_bonding_curve(acct["data"][0]) if acct and acct.get("data") else None
                except ValueError:
                    dec = None
                ids = by_curve[curve]
                if not dec or dec["quote_mint"] is None:
                    counts["unreadable"] += len(ids)
                    continue
                counts[journal.curve_kind(dec["quote_mint"], dec["is_mayhem"])] += len(ids)
                kinds.update({did: (dec["quote_mint"], dec["is_mayhem"]) for did in ids})
            db.set_curve_kinds(kinds)
            done = i + len(chunk)
            if done % 5000 < BATCH or done == len(curves):
                print(f"  {done}/{len(curves)} curves  {counts}")
            await asyncio.sleep(pace)
    print(f"done  {counts}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--limit", type=int, default=1_000_000, help="most decisions to tag in this run")
    ap.add_argument("--pace", type=float, default=0.3, help="seconds between RPC calls (default 0.3)")
    args = ap.parse_args()
    return asyncio.run(run(args.limit, args.pace))


if __name__ == "__main__":
    raise SystemExit(main())
