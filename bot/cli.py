"""
cli.py — One entry point for everything you do with the bot

    python -m bot.cli <command>        (or: maineiac <command> via maineiac.bat / maineiac.sh)

Commands
  start        Start the bot API and the dashboard, open the browser, stop both on Ctrl+C
  api          Start only the bot API (uvicorn on 127.0.0.1:8000)
  dashboard    Start only the dashboard (npm run dev)
  doctor       Preflight: Python, packages, .env, mode, caps, live RPC call, Jupiter key, node, token, DB
  status       Ask the running bot for mode, balance, limits, risk governor, loop health, 24h journal
  summary      Journal base rate: python -m bot.journal --summary (accepts its flags)
  sweep        Exit-rule sweep: python -m bot.sweep (accepts its flags)
  verify       Live check of the bonding-curve decoder (needs RPC access)
  token        Where the API token lives; --show prints it
  restart      Exit the running bot; the scheduled task's launcher restarts it on the current code
  metadata     Backfill token metadata (socials) from each launch's uri
  telegram     Set up Telegram alerts: validates the token, finds your chat id, sends a test
  wipe-sim     Delete sim_replay rows from the journal/learner
  test         Run the offline test suite
  help         This text

See CHEATSHEET.md for the FAQ and troubleshooting.
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
API_HOST, API_PORT = "127.0.0.1", 8000
DASH_PORT = 5173
IS_WIN = os.name == "nt"


from bot.console import ensure_utf8_stdout

ensure_utf8_stdout()


def _print(line: str = "") -> None:
    print(line, flush=True)


# ── doctor ──────────────────────────────────────────────────────────────────

def _check(level: str, name: str, detail: str) -> dict:
    return {"level": level, "check": name, "detail": detail}


def _tcp_ok(host: str, port: int, timeout: float = 4.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


# Placeholder values shipped in .env.example. A URL still carrying one is the
# single most common reason a paper run silently collects no price paths.
_RPC_PLACEHOLDERS = ("your_key_here", "your-key-here", "YOUR_API_KEY", "<your")


def _rpc_probe(url: str, timeout: float = 8.0) -> tuple[str, str]:
    """
    (level, detail) from a real getSlot call.

    A TCP connect to host:443 proves only that the provider's front door is up;
    it passes just as happily with a placeholder API key, which then fails on
    every actual call. The journal reads bonding-curve accounts over this URL,
    so a key that does not work means a paper run that records candidates and
    no price paths — and nothing else in the preflight would catch it.
    """
    import httpx
    if not url.strip():
        return "FAIL", "RPC_URL is empty"
    if any(ph in url for ph in _RPC_PLACEHOLDERS):
        return "FAIL", "RPC_URL still has the .env.example placeholder key — put a real one in .env"
    try:
        r = httpx.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "getSlot", "params": []},
                       timeout=timeout)
    except Exception as e:
        return "FAIL", f"unreachable: {type(e).__name__}: {str(e)[:100]}"
    if r.status_code in (401, 403):
        return "FAIL", f"HTTP {r.status_code} — the RPC provider rejected the API key"
    if r.status_code == 429:
        return "WARN", "HTTP 429 — rate limited by the RPC provider (free tier quota?)"
    if r.status_code >= 400:
        return "FAIL", f"HTTP {r.status_code}: {r.text[:100]}"
    try:
        body = r.json()
    except Exception:
        return "FAIL", f"non-JSON response: {r.text[:100]}"
    if isinstance(body, dict) and body.get("error"):
        return "FAIL", f"rpc error: {str(body['error'])[:120]}"
    slot = (body or {}).get("result")
    if not isinstance(slot, int):
        return "FAIL", f"unexpected response: {str(body)[:120]}"
    return "PASS", f"getSlot ok — slot {slot:,}"


def doctor_checks(*, network: bool = True) -> list[dict]:
    out: list[dict] = []

    # Python
    if sys.version_info >= (3, 10):
        out.append(_check("PASS", "python", f"{sys.version.split()[0]}"))
    else:
        out.append(_check("FAIL", "python", f"{sys.version.split()[0]} — need 3.10 or newer"))

    # Packages
    missing = []
    for mod in ("fastapi", "uvicorn", "httpx", "websockets", "solders", "solana", "base58", "dotenv"):
        try:
            importlib.import_module(mod)
        except Exception:
            missing.append(mod)
    if missing:
        out.append(_check("FAIL", "packages", f"missing {', '.join(missing)} — run: pip install -r requirements.txt"))
    else:
        out.append(_check("PASS", "packages", "all imports OK"))

    # .env and config
    env_path = ROOT / ".env"
    if not env_path.exists():
        out.append(_check("WARN", ".env", "not found — copy .env.example to .env (paper mode works with defaults)"))
    else:
        out.append(_check("PASS", ".env", str(env_path)))
    try:
        from bot import config as cfg
    except Exception as e:
        out.append(_check("FAIL", "config", f"bot.config failed to import: {e}"))
        return out

    live = cfg.is_live_trading()
    mode = "LIVE (real funds)" if live else "PAPER"
    out.append(_check("WARN" if live else "PASS", "mode", mode))
    if live:
        if not cfg.PRIVATE_KEY:
            out.append(_check("FAIL", "wallet", "PAPER_MODE=false + CONFIRM_LIVE=YES but PRIVATE_KEY is empty"))
        else:
            out.append(_check("PASS", "wallet", "PRIVATE_KEY set (value not shown)"))
        if "api.mainnet-beta.solana.com" in cfg.RPC_URL:
            out.append(_check("WARN", "rpc", "using the public RPC in live mode — get a Helius/QuickNode URL"))
    elif not cfg.PAPER_MODE and cfg.CONFIRM_LIVE.strip().upper() != "YES":
        out.append(_check("WARN", "mode", "PAPER_MODE=false but CONFIRM_LIVE is not YES → staying in paper mode"))

    out.append(_check("INFO", "caps", f"per-buy {cfg.MAX_POSITION_SOL} SOL, exposure {cfg.MAX_TOTAL_EXPOSURE_SOL} SOL, "
                                      f"daily loss {cfg.MAX_DAILY_LOSS_SOL} SOL (cannot be disabled)"))
    out.append(_check("INFO", "entries", f"AUTO_SNIPE={'on' if cfg.AUTO_SNIPE else 'off'}, MIN_SCORE={cfg.MIN_SCORE}, "
                                         f"alpha={'on' if cfg.ALPHA_ENABLED else 'off'}, "
                                         f"copy={'ON (non-functional!)' if cfg.COPY_TRADING_ENABLED else 'off'}, "
                                         f"journal={'on' if cfg.JOURNAL_ENABLED else 'off'}"))
    if cfg.AUTO_SNIPE and cfg.MIN_SCORE > 10:
        out.append(_check("INFO", "scoring", f"pump.fun tokens score at most 10 today, so AUTO_SNIPE cannot fire from the "
                                             f"scanner at MIN_SCORE={cfg.MIN_SCORE} (by design; see README Status)"))
    if not cfg.JUPITER_API_KEY:
        out.append(_check("WARN", "jupiter", "JUPITER_API_KEY empty — keyless tier is 0.5 req/s (free key at portal.jup.ag)"))
    else:
        out.append(_check("PASS", "jupiter", "API key set"))
    if cfg.TELEGRAM_BOT_TOKEN and cfg.TELEGRAM_CHAT_ID:
        out.append(_check("PASS", "telegram", "configured"))
    else:
        out.append(_check("INFO", "telegram", "not configured — alerts skipped (optional)"))

    # Network
    if network:
        try:
            from urllib.parse import urlparse
            u = urlparse(cfg.RPC_URL)
            host = u.hostname or "?"
            level, detail = _rpc_probe(cfg.RPC_URL)
            out.append(_check(level, "rpc", f"{host} — {detail}"))
            if level == "FAIL":
                out.append(_check("INFO", "rpc why",
                                  "the journal reads bonding-curve prices over this URL; without it a paper "
                                  "run records candidates but no price paths, and summary/sweep have nothing"))
        except Exception as e:
            out.append(_check("WARN", "rpc", f"could not test: {e}"))
        out.append(_check("PASS" if _tcp_ok("pumpportal.fun", 443) else "WARN", "pumpportal reach", "pumpportal.fun:443"))
        out.append(_check("PASS" if _tcp_ok("api.jup.ag", 443) else "WARN", "jupiter reach", "api.jup.ag:443"))

    # Node / dashboard
    npm = shutil.which("npm.cmd" if IS_WIN else "npm") or shutil.which("npm")
    if not npm:
        out.append(_check("WARN", "node", "npm not found — install Node.js to run the dashboard (API works without it)"))
    else:
        out.append(_check("PASS", "node", npm))
        if not (ROOT / "dashboard" / "node_modules").exists():
            out.append(_check("WARN", "dashboard", "dashboard/node_modules missing — run: cd dashboard && npm install"))
        else:
            out.append(_check("PASS", "dashboard", "dependencies installed"))

    # API token
    from bot.database import DB_DIR as _dd
    token_file = _dd / "api_token"
    if cfg.API_TOKEN:
        out.append(_check("PASS", "api token", "from .env (API_TOKEN)"))
    elif token_file.exists():
        out.append(_check("PASS", "api token", f"from {token_file}"))
    else:
        out.append(_check("INFO", "api token", "none yet — generated on first start; then restart the dashboard once"))

    # Data dir: where it is, whether something is syncing it, whether it works.
    from bot.database import DB_DIR as _data_dir

    # Checked before the write probe, and outside its try: a path that is being
    # synced is worth saying so about even when it is unwritable, and a probe
    # failure must not swallow the more important warning. A live SQLite file
    # inside a syncing folder gets conflict copies at best and corruption at
    # worst — cheap to check now, expensive to discover in week three.
    _sync = next((n for n in ("OneDrive", "Dropbox", "Google Drive", "iCloudDrive")
                  if n.lower() in str(_data_dir).lower()), None)
    if _sync:
        out.append(_check("WARN", "data dir sync",
                          f"{_sync} is syncing your database — set DATA_DIR to a local path "
                          f"(e.g. DATA_DIR={Path.home() / '.maineiac' / 'data'})"))

    try:
        _data_dir.mkdir(parents=True, exist_ok=True)
        probe = _data_dir / ".write_test"
        probe.write_text("ok"); probe.unlink()
        out.append(_check("PASS", "data dir", str(_data_dir)))
    except Exception as e:
        out.append(_check("FAIL", "data dir", f"not writable: {e}"))

    return out


def cmd_doctor(args) -> int:
    checks = doctor_checks(network=not args.offline)
    if args.json:
        _print(json.dumps(checks, indent=2))
    else:
        width = max(len(c["check"]) for c in checks)
        for c in checks:
            _print(f"[{c['level']:<4}] {c['check']:<{width}}  {c['detail']}")
        fails = sum(1 for c in checks if c["level"] == "FAIL")
        warns = sum(1 for c in checks if c["level"] == "WARN")
        _print()
        _print("Ready." if not fails else f"{fails} problem(s) to fix before starting." + (f" {warns} warning(s)." if warns else ""))
    return 1 if any(c["level"] == "FAIL" for c in checks) else 0


# ── start / api / dashboard ─────────────────────────────────────────────────

def _popen(cmd: list[str], cwd: Path, new_window: bool):
    kwargs: dict = {"cwd": str(cwd)}
    if IS_WIN and new_window:
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
    return subprocess.Popen(cmd, **kwargs)


def _wait_port(host: str, port: int, timeout: float) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _tcp_ok(host, port, timeout=1.0):
            return True
        time.sleep(0.5)
    return False


def _api_cmd(port: int) -> list[str]:
    return [sys.executable, "-m", "uvicorn", "api.server:app", "--host", API_HOST, "--port", str(port)]


def _npm() -> str | None:
    return shutil.which("npm.cmd" if IS_WIN else "npm") or shutil.which("npm")


def cmd_api(args) -> int:
    _print(f"Starting bot API on http://{API_HOST}:{args.port} (Ctrl+C to stop)")
    try:
        return subprocess.call(_api_cmd(args.port), cwd=str(ROOT))
    except KeyboardInterrupt:
        return 0


def cmd_dashboard(args) -> int:
    npm = _npm()
    if not npm:
        _print("npm not found. Install Node.js, then: cd dashboard && npm install"); return 1
    if not (ROOT / "dashboard" / "node_modules").exists():
        _print("Installing dashboard dependencies (first time only)...")
        subprocess.call([npm, "install"], cwd=str(ROOT / "dashboard"))
    _print(f"Starting dashboard on http://localhost:{DASH_PORT} (Ctrl+C to stop)")
    try:
        return subprocess.call([npm, "run", "dev"], cwd=str(ROOT / "dashboard"))
    except KeyboardInterrupt:
        return 0


def cmd_start(args) -> int:
    checks = doctor_checks(network=False)
    fails = [c for c in checks if c["level"] == "FAIL"]
    if fails:
        for c in fails:
            _print(f"[FAIL] {c['check']}: {c['detail']}")
        _print("Fix the above, then run again (python -m bot.cli doctor for the full report).")
        return 1
    mode = next((c["detail"] for c in checks if c["check"] == "mode"), "?")
    _print(f"Mode: {mode}")
    if mode.startswith("LIVE") and not args.yes:
        ans = input("LIVE trading is enabled. Real SOL can be spent. Type LIVE to continue: ").strip()
        if ans != "LIVE":
            _print("Aborted."); return 1

    procs = []
    try:
        _print(f"Starting bot API on http://{API_HOST}:{args.port} ...")
        api = _popen(_api_cmd(args.port), ROOT, new_window=IS_WIN and not args.one_window)
        procs.append(api)
        if not _wait_port(API_HOST, args.port, 40):
            _print("API did not come up within 40s. Check the API window/log for the error."); return 1
        _print("API is up.")

        if not args.no_dashboard:
            npm = _npm()
            if not npm:
                _print("npm not found; skipping dashboard (API keeps running). Install Node.js to use the UI.")
            else:
                if not (ROOT / "dashboard" / "node_modules").exists():
                    _print("Installing dashboard dependencies (first time only)...")
                    subprocess.call([npm, "install"], cwd=str(ROOT / "dashboard"))
                dash = _popen([npm, "run", "dev"], ROOT / "dashboard", new_window=IS_WIN and not args.one_window)
                procs.append(dash)
                if _wait_port("127.0.0.1", DASH_PORT, 40):
                    url = f"http://localhost:{DASH_PORT}"
                    _print(f"Dashboard is up: {url}")
                    if not args.no_browser:
                        webbrowser.open(url)
                else:
                    _print("Dashboard did not come up within 40s; the API is still running.")
        _print("Running. Press Ctrl+C here to stop everything.")
        api.wait()
        return api.returncode or 0
    except KeyboardInterrupt:
        _print("\nStopping...")
        return 0
    finally:
        for p in procs:
            if p.poll() is None:
                p.terminate()
        for p in procs:
            try:
                p.wait(timeout=10)
            except Exception:
                p.kill()


# ── status / token / passthroughs ───────────────────────────────────────────

def cmd_status(args) -> int:
    import httpx
    base = f"http://{API_HOST}:{args.port}"
    try:
        with httpx.Client(timeout=5) as c:
            st = c.get(f"{base}/status").json()
            lim = c.get(f"{base}/limits").json()
            risk = c.get(f"{base}/risk").json()
            pos = c.get(f"{base}/positions").json()
            js = c.get(f"{base}/journal/summary", params={"hours": 24}).json()
            hp = c.get(f"{base}/health").json()   # 503 when stale; body is the same either way
    except Exception as e:
        _print(f"Bot API not reachable at {base} ({e}). Start it with: python -m bot.cli start"); return 1
    if args.json:
        _print(json.dumps({"status": st, "limits": lim, "risk": risk, "positions": pos,
                           "journal_24h": js, "health": hp}, indent=2, default=str))
        return 0
    _print(f"Mode:        {st.get('trading_mode', '?').upper()}   active={st.get('active')}   since {st.get('started_at')}")
    if st.get("paper_mode"):
        _print(f"Paper:       balance {st.get('paper_sol_balance')} SOL  realized {st.get('paper_realized_pnl_sol'):+} SOL  "
               f"unrealized {st.get('paper_unrealized_pnl_sol'):+} SOL")
    _print(f"Session:     trades {st.get('trades_today')}  wins {st.get('wins')}  losses {st.get('losses')}  pnl {st.get('total_pnl_sol'):+.4f} SOL")
    _print(f"Positions:   {len(pos)} open" + (": " + ", ".join(f"{p.get('symbol')}[{p.get('status', 'open')}]" for p in pos[:8]) if pos else ""))
    _print(f"Limits:      exposure {lim.get('open_exposure_sol')}/{lim.get('max_total_exposure_sol')} SOL  "
           f"day pnl {lim.get('realized_pnl_today_sol'):+} / -{lim.get('max_daily_loss_sol')} SOL"
           + ("  DAILY LOSS CAP HIT" if lim.get("daily_loss_hit") else ""))
    _print(f"Governor:    {'RESTRICTED' if risk.get('restricted') else 'normal'}  dd {risk.get('drawdown_sol')} SOL  "
           f"streak {risk.get('loss_streak')}  size x{risk.get('size_multiplier')}  {risk.get('reason')}")
    loops = hp.get("loops") or {}
    def _age(name: str) -> str:
        row = loops.get(name) or {}
        a = row.get("age_seconds")
        return f"{name} {a:.0f}s ago" if isinstance(a, (int, float)) else f"{name} {row.get('status', '?')}"
    crit = [n for n, r in loops.items() if r.get("critical")]
    _print(f"Health:      {hp.get('status', '?').upper()}   " + "  ".join(_age(n) for n in sorted(crit)))
    for name in sorted(hp.get("stale") or []):
        row = loops.get(name) or {}
        _print(f"  STALLED    {name}: no beat for {row.get('age_seconds', '?')}s "
               f"(budget {row.get('stale_after_seconds')}s) {row.get('detail', '')}")
    dec = js.get("decisions") or {}
    _print(f"Journal 24h: {sum(dec.values())} candidates seen  {dec}")
    for cp, row in (js.get("by_checkpoint") or {}).items():
        _print(f"  +{cp:>5}s  n={row['n']:<5} ≥2x {row['pct_ge_2x']:>5}%  ≤0.5x {row['pct_le_0_5x']:>5}%  "
               f"missing {row['pct_missing']:>5}%  median x{row['ratio_median']}")
    return 0


def cmd_token(args) -> int:
    from bot import config as cfg
    from bot.database import DB_DIR as _dd
    token_file = _dd / "api_token"
    if cfg.API_TOKEN:
        src, val = ".env (API_TOKEN)", cfg.API_TOKEN
    elif token_file.exists():
        src, val = str(token_file), token_file.read_text().strip()
    else:
        _print("No API token yet. It is generated when the bot starts for the first time."); return 1
    _print(f"Source: {src}")
    _print(f"Token:  {val if args.show else val[:4] + '…' + val[-4:] + '   (add --show to print it)'}")
    _print("The dashboard dev proxy reads it automatically; restart `npm run dev` after the first bot start.")
    _print(f'curl example: curl -H "Authorization: Bearer <token>" -H "Content-Type: application/json" '
           f'-X POST http://{API_HOST}:{API_PORT}/bot/toggle -d \'{{"active": true}}\'')
    return 0


def cmd_restart(args) -> int:
    """Ask the running bot to exit; the scheduled task's launcher starts it again on the current code."""
    import httpx
    from bot import config as cfg
    from bot.database import DB_DIR as _dd
    token_file = _dd / "api_token"
    token = cfg.API_TOKEN or (token_file.read_text().strip() if token_file.exists() else "")
    if not token:
        _print("No API token found; the bot has not started yet."); return 1
    base = f"http://{API_HOST}:{args.port}"
    try:
        with httpx.Client(timeout=5) as c:
            r = c.post(f"{base}/admin/exit", headers={"Authorization": f"Bearer {token}"}, json={})
    except Exception as e:
        _print(f"Bot API not reachable at {base} ({e})"); return 1
    if r.status_code != 200:
        _print(f"Restart refused: HTTP {r.status_code} {r.text[:200]}"); return 1
    _print("Exit accepted. The launcher restarts the bot in about 30 seconds; check with: maineiac status")
    return 0


def cmd_summary(args) -> int:
    from bot.journal import main
    return main(args.rest)


def cmd_kol(args) -> int:
    from bot.kol_score import main
    return main(args.rest)


def cmd_arb(args) -> int:
    from bot.arb_scout import main
    return main(args.rest)


def cmd_sweep(args) -> int:
    from bot.sweep import main
    return main(args.rest)


def cmd_metadata(args) -> int:
    """Backfill token metadata: open each launch's uri and record its socials."""
    import asyncio
    from bot import database as db
    from bot import metadata

    st = db.get_metadata_stats()
    seen = st.pop("_uris_seen", 0)
    done = sum(st.values())
    _print(f"metadata: {done} of {seen} distinct uris fetched  {st or ''}")
    if args.stats:
        return 0

    remaining = args.limit
    total = {"fetched": 0, "ok": 0, "failed": 0, "rate_limited": 0}
    while remaining > 0:
        batch = db.get_metadata_pending(limit=min(50, remaining),
                                        retry_failed=args.retry_failed, order=args.order)
        if not batch:
            break
        r = asyncio.run(metadata.fetch_batch(batch))
        for k in total:
            total[k] += r[k]
        remaining -= len(batch)
        _print(f"  +{r['fetched']:>3}  ok {r['ok']:>3}  rate-limited {r['rate_limited']:>3}  "
               f"failed {r['failed']:>3}   (total ok {total['ok']})")
        if r["rate_limited"] and not r["ok"]:
            _print("  the gateways are throttling; stopping here so they stay willing. "
                   "Rate-limited uris stay in the queue and the background loop will pick "
                   "them up slowly.")
            break
    _print(f"done: {total}")
    return 0


def cmd_telegram(args) -> int:
    """Finish Telegram setup: validate the token, find the chat id, send a test."""
    return subprocess.call([sys.executable, str(ROOT / "scripts" / "setup_telegram.py")] + list(args.rest),
                           cwd=str(ROOT), env=dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8"))


def cmd_verify(args) -> int:
    import asyncio
    sys.path.insert(0, str(ROOT / "scripts"))
    import verify_curve_decode as v
    return asyncio.run(v.main(args.rest))


def cmd_wipe_sim(args) -> int:
    from bot.sim_replay import main
    return main(["--wipe-sim"])


def cmd_test(args) -> int:
    # The suite's log lines contain emoji. A stock Windows console is cp1252,
    # so without this the child dies on print() and reports dozens of bogus
    # UnicodeEncodeError failures in tests that are actually fine. CI runs on
    # Linux, where UTF-8 is the default, so it never sees this.
    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    return subprocess.call([sys.executable, "-m", "unittest", "discover", "-s", "tests"] + (["-v"] if args.verbose else []),
                           cwd=str(ROOT), env=env)


def cmd_help(args) -> int:
    _print(__doc__.strip()); return 0


# ── parser ──────────────────────────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="maineiac", description="Maineiac-Snipe command line", add_help=True)
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("start", help="start API + dashboard, open browser, Ctrl+C stops both")
    p.add_argument("--port", type=int, default=API_PORT)
    p.add_argument("--no-dashboard", action="store_true")
    p.add_argument("--no-browser", action="store_true")
    p.add_argument("--one-window", action="store_true", help="Windows: keep everything in this console")
    p.add_argument("--yes", action="store_true", help="skip the LIVE confirmation prompt")
    p.set_defaults(fn=cmd_start)

    p = sub.add_parser("api", help="start only the bot API"); p.add_argument("--port", type=int, default=API_PORT); p.set_defaults(fn=cmd_api)
    p = sub.add_parser("dashboard", help="start only the dashboard"); p.set_defaults(fn=cmd_dashboard)

    p = sub.add_parser("doctor", help="preflight checks")
    p.add_argument("--json", action="store_true"); p.add_argument("--offline", action="store_true", help="skip network reachability checks")
    p.set_defaults(fn=cmd_doctor)

    p = sub.add_parser("status", help="ask the running bot for its state")
    p.add_argument("--port", type=int, default=API_PORT); p.add_argument("--json", action="store_true"); p.set_defaults(fn=cmd_status)

    p = sub.add_parser("token", help="where the API token lives"); p.add_argument("--show", action="store_true"); p.set_defaults(fn=cmd_token)
    p = sub.add_parser("restart", help="exit the running bot so its launcher restarts it on the current code")
    p.add_argument("--port", type=int, default=API_PORT); p.set_defaults(fn=cmd_restart)
    p = sub.add_parser("summary", help="journal base rate (flags pass through)"); p.set_defaults(fn=cmd_summary, passthrough=True)
    p = sub.add_parser("sweep", help="exit-rule sweep (flags pass through)"); p.set_defaults(fn=cmd_sweep, passthrough=True)
    p = sub.add_parser("kol", help="KOL tracker + scorer: add/list/backfill/report/watch"); p.set_defaults(fn=cmd_kol, passthrough=True)
    p = sub.add_parser("arb", help="arb scout: scan/add/list/watch/report backrun gaps (never trades)"); p.set_defaults(fn=cmd_arb, passthrough=True)
    p = sub.add_parser("verify", help="live check of the curve decoder"); p.set_defaults(fn=cmd_verify, passthrough=True)
    p = sub.add_parser("metadata", help="backfill token metadata (socials) from each launch's uri")
    p.add_argument("--limit", type=int, default=500, help="how many uris to fetch this run")
    p.add_argument("--stats", action="store_true", help="just report coverage")
    p.add_argument("--retry-failed", action="store_true", help="also re-try uris that failed before")
    p.add_argument("--order", default="spread", choices=("spread", "newest", "oldest"),
                   help="spread (default) samples across the whole window; newest keeps up with live")
    p.set_defaults(fn=cmd_metadata)
    p = sub.add_parser("telegram", help="set up Telegram alerts (finds your chat id)"); p.set_defaults(fn=cmd_telegram, passthrough=True)
    p = sub.add_parser("wipe-sim", help="delete sim_replay rows"); p.set_defaults(fn=cmd_wipe_sim)
    p = sub.add_parser("test", help="run the offline tests"); p.add_argument("-v", "--verbose", action="store_true"); p.set_defaults(fn=cmd_test)
    p = sub.add_parser("help"); p.set_defaults(fn=cmd_help)
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args, extra = ap.parse_known_args(argv)
    if not args.cmd:
        return cmd_help(args)
    if getattr(args, "passthrough", False):
        # summary/sweep/verify forward every remaining flag to the underlying tool;
        # both `maineiac sweep --size 0.5` and `maineiac sweep -- --size 0.5` work.
        args.rest = [a for a in extra if a != "--"]
    elif extra:
        ap.error(f"unrecognized arguments: {' '.join(extra)}")
    return int(args.fn(args) or 0)


if __name__ == "__main__":
    sys.exit(main())
