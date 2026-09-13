r"""
probe_health.py — the check that runs outside the bot.

The bot's own watchdog dies with the bot, so a crash, a hang, or a machine
that never came back from a reboot is silent. This runs every 5 minutes as its
own scheduled task ("MaineiacProbe", registered by scripts/install_task.ps1):
it asks GET /health, and while the answer is ok it pings HEALTHCHECK_PING_URL
- a healthchecks.io check, which emails you when the pings stop. When the
answer is not ok it hits the check's /fail endpoint instead, so you hear about
a hung bot as fast as a dead one. Every probe writes one line to
<data dir>\probe.log either way, so the record exists even with no URL set.

  python scripts/probe_health.py
"""

from __future__ import annotations

import datetime as dt
import sys
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import bot.config as cfg  # noqa: E402  (loads .env so DATA_DIR is honoured)
from bot import database as db  # noqa: E402


def check_bot() -> tuple[bool, str]:
    url = f"http://127.0.0.1:{getattr(cfg, 'API_PORT', 8000)}/health"
    try:
        r = httpx.get(url, timeout=10)
        body = r.json()
        return bool(body.get("ok")), f"HTTP {r.status_code} stale={body.get('stale') or []}"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"[:120]


def ping(ok: bool) -> str:
    url = cfg.HEALTHCHECK_PING_URL.strip()
    if not url:
        return "no ping url"
    try:
        httpx.get(url if ok else url.rstrip("/") + "/fail", timeout=10)
        return "pinged" if ok else "pinged /fail"
    except Exception as e:
        return f"ping failed: {type(e).__name__}"


def main() -> int:
    ok, detail = check_bot()
    pinged = ping(ok)
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    line = f"{stamp} {'OK  ' if ok else 'DOWN'} {detail}; {pinged}"
    print(line)
    db.DB_DIR.mkdir(parents=True, exist_ok=True)
    with (db.DB_DIR / "probe.log").open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
