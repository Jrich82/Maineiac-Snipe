r"""
backup_db.py — nightly copy of the journal, verified, compressed, with retention.

The journal is the only thing this run produces, and until now there was no
copy of it. This uses SQLite's own backup API, which copies a consistent
snapshot while the bot keeps writing (WAL mode), then checks the copy with
PRAGMA quick_check before keeping it. A copy that fails the check is deleted,
not kept: a corrupt backup is worse than none because it looks like one.

Backups go to BACKUP_DIR (default: <data dir>\..\backups, so beside the data
folder and outside OneDrive), as maineiac-YYYYMMDD.db.gz. Retention keeps
BACKUP_KEEP_DAILY days of daily copies and BACKUP_KEEP_WEEKLY Sundays.

Registered as the "MaineiacBackup" task by scripts/install_task.ps1; also fine
to run by hand:

  python scripts/backup_db.py
"""

from __future__ import annotations

import datetime as dt
import gzip
import shutil
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import bot.config as cfg  # noqa: E402  (loads .env so DATA_DIR is honoured)
from bot import database as db  # noqa: E402

NAME = "maineiac-{:%Y%m%d}.db.gz"


def _log(out_dir: Path, line: str) -> None:
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    print(line)
    with (out_dir / "backup.log").open("a", encoding="utf-8") as fh:
        fh.write(f"{stamp} {line}\n")


def backup(out_dir: Path, today: dt.date) -> Path:
    tmp = out_dir / f"maineiac-{today:%Y%m%d}.db"
    src = sqlite3.connect(f"file:{db.DB_PATH}?mode=ro", uri=True)
    dst = sqlite3.connect(tmp)
    try:
        src.backup(dst, pages=4096)
        check = dst.execute("PRAGMA quick_check").fetchone()[0]
    finally:
        src.close()
        dst.close()
    if check != "ok":
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"quick_check failed on the copy: {check}")
    gz = out_dir / NAME.format(today)
    with tmp.open("rb") as f, gzip.open(gz, "wb", compresslevel=6) as g:
        shutil.copyfileobj(f, g)
    tmp.unlink()
    return gz


def prune(out_dir: Path, today: dt.date) -> list[Path]:
    """Drop copies older than the daily window unless they are a Sunday inside the weekly window."""
    daily_from = today - dt.timedelta(days=cfg.BACKUP_KEEP_DAILY)
    weekly_from = today - dt.timedelta(weeks=cfg.BACKUP_KEEP_WEEKLY)
    gone = []
    for f in out_dir.glob("maineiac-*.db.gz"):
        try:
            d = dt.datetime.strptime(f.name[9:17], "%Y%m%d").date()
        except ValueError:
            continue
        if d >= daily_from or (d.weekday() == 6 and d >= weekly_from):
            continue
        f.unlink()
        gone.append(f)
    return gone


def main() -> int:
    out_dir = Path(cfg.BACKUP_DIR).expanduser() if cfg.BACKUP_DIR else db.DB_DIR.parent / "backups"
    out_dir.mkdir(parents=True, exist_ok=True)
    today = dt.date.today()
    try:
        gz = backup(out_dir, today)
    except Exception as e:
        _log(out_dir, f"FAILED {type(e).__name__}: {e}")
        return 1
    gone = prune(out_dir, today)
    _log(out_dir, f"ok {gz.name} {gz.stat().st_size // 1024} KB"
                  + (f"; pruned {', '.join(g.name for g in gone)}" if gone else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
