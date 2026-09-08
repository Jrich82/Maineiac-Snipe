"""
console.py — Make stdout survive being redirected on Windows.

The bot's log lines contain emoji. When stdout is a Windows console that can
handle them, everything is fine; when it is redirected to a file or a pipe,
Python picks the ANSI code page (cp1252 here) instead, and the first emoji
raises UnicodeEncodeError.

That is not cosmetic. `print("[DATABASE] OK ...")` runs inside init_db(), which
runs inside the FastAPI lifespan, so the exception aborts application startup:

    UnicodeEncodeError: 'charmap' codec can't encode character '\\u2705'
    ERROR:    Application startup failed. Exiting.

So the bot works interactively and dies the moment you run it headless with a
log file — which is precisely how an unattended multi-week collection run is
started. CI never sees it either, because CI is Linux and defaults to UTF-8.

Call ensure_utf8_stdout() at every entry point. errors="replace" rather than
"strict" so that a stream which genuinely cannot represent a character
substitutes it instead of taking the process down: a log line is never worth
more than the run it is describing.
"""

from __future__ import annotations

import sys


def ensure_utf8_stdout() -> None:
    """Reconfigure stdout/stderr to UTF-8, replacing anything unencodable."""
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue  # already-wrapped or unusual stream; leave it alone
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            # Never let logging setup break startup. A mangled character is a
            # cosmetic problem; a bot that will not boot is not.
            pass
