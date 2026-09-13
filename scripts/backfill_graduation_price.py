"""
backfill_graduation_price.py — price the graduations already in the journal.

A bonding curve is zeroed the moment it completes, so a checkpoint that catches
a graduated token reads every reserve as 0 and was stored with no price. Every
analysis drops rows with no price, so those tokens — the ones that made it —
silently left the outcome rates, which understated the ordinary +1h >=2.35x rate
by roughly 4.5x.

bot/journal.py now prices a graduation at the final curve price as it is read.
This does the same for the rows collected before that, for ordinary SOL curves
only: Mayhem and non-SOL curves start from different reserves, so the constant
does not apply to them.

  python scripts/backfill_graduation_price.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import bot.config  # noqa: E402,F401  (loads .env so DATA_DIR is honoured)
from bot import database as db  # noqa: E402
from bot.journal import GRADUATION_PRICE_SOL_PER_TOKEN  # noqa: E402


def main() -> int:
    n = db.set_graduation_prices(GRADUATION_PRICE_SOL_PER_TOKEN)
    print(f"priced {n} graduation checkpoints at {GRADUATION_PRICE_SOL_PER_TOKEN:.6e} SOL/token")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
