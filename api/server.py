"""
api/server.py — FastAPI Backend Server

This is the bridge between the Python bot and your React dashboard.
The dashboard makes HTTP requests here to get live data and send commands.

Endpoints:
  GET  /status          → bot status, P&L, trade count, paper vs live
  GET  /health          → loop liveness; 503 when a loop has stalled
  GET  /risk            → risk governor: drawdown, streak, size, cooldown
  GET  /limits          → hard caps: per-buy, total exposure, daily loss
  GET  /decisions       → journal: every candidate seen, with decision + raw fields
  GET  /decisions/{id}  → one decision + its forward price path
  GET  /journal/summary → base rate: price(t)/price(0) distribution per checkpoint
  GET  /tokens          → live pump.fun token feed
  GET  /positions       → open positions
  GET  /logs            → activity log
  POST /bot/toggle      → pause or resume the bot
  POST /snipe           → manually snipe a token by address
  POST /wallets/watch   → add a wallet to copy trade
  DELETE /wallets/{addr}→ stop watching a wallet
  POST /learning/digest → send Telegram learning/risk digest

Run with:
  uvicorn api.server:app --host 127.0.0.1 --port 8000

Every POST/DELETE requires `Authorization: Bearer <API_TOKEN>` and JSON
(see api/security.py). GET /limits shows the hard loss caps.
"""

import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from bot.console import ensure_utf8_stdout
ensure_utf8_stdout()  # before anything can print an emoji into a redirected stream

from bot import state
from bot import health
from bot.scanner import run_scanner
from bot.trader  import run_trader
from bot.copier  import run_copier
from bot.sniper  import execute_snipe
from bot.database import get_analytics, get_all_trades
from bot.notifications import notify_bot_started, notify_bot_stopped
from bot.config import is_paper_mode, PAPER_STARTING_SOL, ALPHA_ENABLED, MAX_POSITION_SOL, COPY_TRADING_ENABLED
from api.security import install_security
from bot.alpha_source import run_alpha_source


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Start background tasks when the server boots."""
    mode = "PAPER" if is_paper_mode() else "LIVE"
    state.log("INFO", f"Server starting up... trading mode={mode}")
    restored = state.load()
    state.log("INFO", f"State loaded — positions={restored['positions']} wallets={restored['wallets']} "
                      f"inflight={restored['inflight']} stranded={restored['stranded']}")
    if restored.get("inflight"):
        from bot.settlement import reconcile_inflight
        try:
            state.log("INFO", f"Startup reconcile: {await reconcile_inflight()}")
        except Exception as e:
            state.log("WARN", f"Startup reconcile failed: {e}")
    if is_paper_mode():
        from bot.paper_broker import get_broker
        bal = get_broker().get_sol_balance()
        state.log("INFO", f"Paper account loaded — {bal:.4f} SOL (start {PAPER_STARTING_SOL})")
    else:
        state.log("WARN", "LIVE TRADING ENABLED — real funds at risk")

    tasks = [
        asyncio.create_task(run_scanner(snipe_callback=execute_snipe), name="scanner"),
        asyncio.create_task(run_trader(), name="trader"),
    ]
    if COPY_TRADING_ENABLED:
        tasks.append(asyncio.create_task(run_copier(snipe_callback=execute_snipe), name="copier"))
        state.log("WARN", "Copy trading ENABLED — this path is known non-functional and unbudgeted (see README Status)")
    else:
        state.log("INFO", "Copy trading off (COPY_TRADING_ENABLED=false; non-functional, see README Status)")
    if ALPHA_ENABLED:
        tasks.append(asyncio.create_task(run_alpha_source(snipe_callback=execute_snipe), name="alpha"))
        state.log("INFO", "Alpha signal source task started")
    else:
        state.log("INFO", "Alpha signal source off (set ALPHA_ENABLED=true to enable)")

    tasks.append(asyncio.create_task(run_learning_loop(), name="learning"))
    state.log("INFO", "Learning loop task started")


    tasks.append(asyncio.create_task(run_digest_loop(), name="digest"))
    state.log("INFO", "Learning digest loop task started")

    from bot.journal import run_path_logger
    tasks.append(asyncio.create_task(run_path_logger(), name="journal"))

    tasks.append(asyncio.create_task(run_health_watchdog(), name="watchdog"))

    from bot.metadata import run_metadata_logger
    tasks.append(asyncio.create_task(run_metadata_logger(), name="metadata"))

    from bot.protocol_watch import run_protocol_watch
    tasks.append(asyncio.create_task(run_protocol_watch(), name="protocol"))

    from bot.pools import run_pool_logger
    tasks.append(asyncio.create_task(run_pool_logger(), name="pools"))

    from bot.early_trades import run_early_trades_logger
    tasks.append(asyncio.create_task(run_early_trades_logger(), name="early_trades"))

    from bot.kol_tracker import run_kol_tracker
    tasks.append(asyncio.create_task(run_kol_tracker(), name="kol"))
    from bot.arb_scout import run_arb_scout
    tasks.append(asyncio.create_task(run_arb_scout(), name="arb"))
    app.state.tasks = tasks

    from bot.limits import get_state as _limits_state
    _lim = _limits_state()
    state.log("INFO", f"Hard limits — per-buy {_lim['max_position_sol']} SOL, exposure {_lim['max_total_exposure_sol']} SOL, daily loss {_lim['max_daily_loss_sol']} SOL")
    state.log("INFO", f"API token source: {app.state.api_token_source} (mutating requests require Authorization: Bearer)")
    state.log("INFO", "All bot tasks running ✅")
    await notify_bot_started()
    yield
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    await notify_bot_stopped()
    state.log("INFO", "Server shutting down.")



HEALTH_WATCHDOG_SECONDS = 30  # how often to check for a stall edge


async def run_health_watchdog():
    """
    Turn a stall into a message. /health only answers when asked, and nobody
    watches a terminal for four weeks; without this the run can die on a
    Tuesday and you find out when you go looking for the data.

    Alerts on edges only — once when a loop goes stale, once when it recovers.
    Never raises: a broken watchdog must not take the bot down with it.
    """
    from bot import health as _health
    from bot.notifications import send_telegram, telegram_configured
    if telegram_configured():
        state.log("INFO", f"Health watchdog started — Telegram alert on stall, checked every {HEALTH_WATCHDOG_SECONDS}s")
    else:
        state.log("INFO", "Health watchdog started — stalls logged CRITICAL (set TELEGRAM_* for alerts)")
    while True:
        try:
            alert = _health.watchdog_step()
            if alert:
                level = "CRITICAL" if alert["kind"] == "stalled" else "INFO"
                state.log(level, f"Health watchdog: {alert['text'].splitlines()[0]}")
                if telegram_configured():
                    icon = "🛑" if alert["kind"] == "stalled" else "✅"
                    header = f"{icon} <b>Maineiac Snipe</b>"
                    await send_telegram(header + "\n" + alert["text"])
        except Exception as e:
            state.log("WARN", f"Health watchdog error: {e}")
        await asyncio.sleep(HEALTH_WATCHDOG_SECONDS)


LEARNING_REFRESH_SECONDS = 300  # periodic weight refresh (also runs on each closed trade)


async def run_learning_loop():
    """Periodic learner refresh — cold-start safe, never crashes the bot."""
    from bot.config import LEARNING_ENABLED
    from bot.learner import update_from_history
    # Initial pass so API has weights even before first close
    try:
        update_from_history()
    except Exception:
        pass
    while True:
        await asyncio.sleep(LEARNING_REFRESH_SECONDS)
        if not LEARNING_ENABLED:
            continue
        try:
            result = update_from_history()
            if result.get("ok") and not result.get("cold_start"):
                state.log(
                    "INFO",
                    f"Learning updated — sample={result.get('sample_size', 0)} "
                    f"adj={result.get('source_adjustments', {})}",
                )
        except Exception as e:
            state.log("WARN", f"Learning loop error: {e}")



async def run_digest_loop():
    """Periodic Telegram learning digest — never blocks trading tasks."""
    from bot.config import LEARNING_DIGEST_ENABLED
    from bot.digest import digest_interval_seconds, send_learning_digest
    # Wait one interval before first auto-send (manual POST still available immediately)
    while True:
        try:
            interval = max(60.0, float(digest_interval_seconds()))
        except Exception:
            interval = 24 * 3600.0
        await asyncio.sleep(interval)
        if not LEARNING_DIGEST_ENABLED:
            continue
        try:
            result = await send_learning_digest(force=False)
            if result.get("sent"):
                state.log("INFO", "Learning digest sent to Telegram")
            elif result.get("skipped"):
                state.log("INFO", f"Learning digest skipped: {result.get('skipped')}")
            elif not result.get("ok"):
                state.log("WARN", f"Learning digest error: {result.get('error')}")
        except Exception as e:
            state.log("WARN", f"Learning digest loop error: {e}")


app = FastAPI(title="Maineiac Snipe API", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://localhost:3000"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# Host allow-list, JSON-only mutations, bearer token on POST/DELETE.
# Added after CORS so it is the outermost layer.
install_security(app)


class SnipeRequest(BaseModel):
    address: str
    symbol: str = "MANUAL"
    name: str = "Manual Snipe"
    amount_sol: float | None = None

class WalletRequest(BaseModel):
    address: str

class BotToggle(BaseModel):
    active: bool


@app.get("/status")
def get_status():
    """Overall bot status, paper vs live, and performance stats."""
    return state.get_status()


@app.get("/health")
def get_health():
    """
    Loop liveness. The one endpoint worth polling from outside the process.

    Returns 200 while every expected loop is beating (or still starting up) and
    503 once any of them is past its staleness budget, so an ordinary uptime
    monitor or `curl -fsS` catches a stall with no extra glue. The body carries
    the same verdict in `status` either way, so the dashboard can read it
    without treating 503 as "API down".
    """
    snap = health.snapshot()
    return JSONResponse(snap, status_code=503 if snap["status"] == "stale" else 200)


@app.get("/tokens")
def get_tokens():
    """Live token feed from pump.fun scanner."""
    return state.get_tokens()


@app.get("/positions")
def get_positions():
    """All open trading positions."""
    return state.get_positions()


@app.get("/logs")
def get_logs():
    """Recent activity log entries."""
    return state.get_logs()


@app.post("/bot/toggle")
def toggle_bot(body: BotToggle):
    """Pause or resume the bot (blocks auto-snipes and copy buys when paused)."""
    state.set_active(body.active)
    return {"active": body.active}


@app.post("/admin/exit")
async def admin_exit():
    """
    Exit the process. The launcher (scripts/install_task.ps1) starts it again
    30 seconds later on whatever code is on disk, which is how a deploy happens
    without an elevated shell: the task runs under S4U, and nothing short of an
    administrator can stop its processes from outside.
    """
    import os
    state.log("WARN", "Exit requested via API; the launcher restarts the bot in 30s")
    asyncio.get_running_loop().call_later(0.5, os._exit, 0)
    return {"exiting": True}


@app.post("/snipe")
async def manual_snipe(body: SnipeRequest):
    """Manually trigger a snipe for a specific token address."""
    if not state.is_active():
        raise HTTPException(status_code=400, detail="Bot is paused — resume before sniping")
    if body.amount_sol is not None and not (0 < body.amount_sol <= MAX_POSITION_SOL):
        raise HTTPException(
            status_code=400,
            detail=f"amount_sol must be in (0, {MAX_POSITION_SOL}] (MAX_POSITION_SOL)",
        )
    token = {
        "address": body.address,
        "symbol":  body.symbol,
        "name":    body.name,
        "score":   100,
        "source":  "manual",
        "filter_score": 100,
    }
    position = await execute_snipe(token, amount_sol=body.amount_sol)
    if position:
        return {"success": True, "position": position, "paper_mode": is_paper_mode()}
    raise HTTPException(status_code=400, detail="Snipe failed — check logs")


@app.post("/wallets/watch")
def add_watched_wallet(body: WalletRequest):
    """Add a wallet address to copy trade."""
    state.watch_wallet(body.address)
    return {"watching": state.get_watched_wallets()}


@app.delete("/wallets/{address}")
def remove_watched_wallet(address: str):
    """Stop watching a wallet."""
    state.unwatch_wallet(address)
    return {"watching": state.get_watched_wallets()}


@app.get("/wallets")
def get_wallets():
    """List all currently watched wallets."""
    return {"wallets": state.get_watched_wallets()}


@app.post("/positions/{address}/close")
async def close_position(address: str):
    """Manually close an open position."""
    from bot.trader import sell_position
    positions = {p["address"]: p for p in state.get_positions()}
    if address not in positions:
        raise HTTPException(status_code=404, detail="Position not found")
    await sell_position(positions[address], reason="MANUAL")
    return {"success": True}


@app.get("/analytics")
def get_analytics_endpoint():
    """Trading analytics for the current mode (paper or live), sim rows excluded."""
    return get_analytics(mode="paper" if is_paper_mode() else "live")


@app.get("/trades")
def get_trades(limit: int = 100):
    """Recent trade history (buys and sells)."""
    return get_all_trades(limit=limit)


@app.get("/alpha")
def get_alpha():
    """Last alpha poll stats (enabled, candidates, errors)."""
    return state.get_alpha_status()




@app.get("/risk")
@app.get("/stats/risk")
def get_risk():
    """
    Risk governor state: drawdown, loss streak, size multiplier,
    effective max open positions, auto-snipe pause / cooldown.
    """
    from bot.risk_governor import get_state
    return get_state()


@app.get("/limits")
def get_limits():
    """Hard loss caps and current headroom (per-buy, total exposure, daily loss)."""
    from bot.limits import get_state
    return get_state()


@app.get("/decisions")
def list_decisions(limit: int = 100, mint: str | None = None, decision: str | None = None):
    """Journal: recent candidates (bought or not) with score arithmetic, decision, raw PumpPortal fields."""
    from bot.database import get_decisions
    return get_decisions(limit=min(max(1, limit), 2000), mint=mint, decision=decision)


@app.get("/decisions/{decision_id}")
def get_decision_detail(decision_id: str):
    """One decision row plus its candidate_path checkpoints."""
    from bot.database import get_decision, get_path
    row = get_decision(decision_id)
    if not row:
        raise HTTPException(status_code=404, detail="decision not found")
    row["path"] = get_path(decision_id)
    return row


@app.get("/journal/summary")
def journal_summary(hours: float | None = None):
    """Unconditional path distribution: what fraction of launches reach 1.5x/2x/2.35x or fall to 0.5x by each checkpoint."""
    from bot.journal import summarize
    return summarize(since_hours=hours)


@app.get("/kol")
def kol_report():
    """KOL scorer: per-wallet KOL P&L vs simulated copier return, and a verdict. Measurement only."""
    from bot.kol_score import build_report
    return build_report()


@app.get("/learning")
@app.get("/stats/learning")
def get_learning():
    """
    Continuous-learning summary: per-source / per_wallet / hour / DOW stats, soft weights, source_cooldowns,
    advisory MIN_SCORE / ALPHA_MIN_SCORE recommendations, effective_thresholds,
    and equity_curve points [{t, equity_sol}] from closed trades.
    Soft adjustments + optional capped auto-apply never rewrite .env.
    """
    from bot.learner import get_learning_summary
    return get_learning_summary()


@app.post("/learning/refresh")
def refresh_learning():
    """Force a learner recompute from the current trade window (+ risk governor)."""
    from bot.learner import update_from_history
    result = update_from_history()
    try:
        from bot.risk_governor import get_state
        result["risk_governor"] = get_state()
    except Exception as e:
        result["risk_governor"] = {"ok": False, "error": str(e)}
    return result


class SimReplayRequest(BaseModel):
    trades: int | None = None
    seed: int | None = None
    buy_sol: float | None = None
    fixture: str | None = None
    pull_tokens: bool = False
    wipe: bool = False



@app.post("/learning/digest")
async def post_learning_digest():
    """
    Manually build + send a learning/risk Telegram digest.
    Returns the message even when Telegram is not configured (sent=false).
    Does not require LEARNING_DIGEST_ENABLED (force=True).
    """
    from bot.digest import send_learning_digest
    result = await send_learning_digest(force=True)
    return result


@app.post("/learning/sim-replay")
def learning_sim_replay(body: SimReplayRequest | None = None):
    """
    Paper-only: seed (or wipe) simulation trades for the learning loop.
    Blocked when not in paper mode so live history cannot be polluted via API.
    """
    if not is_paper_mode():
        raise HTTPException(
            status_code=403,
            detail="sim-replay is paper-only; set PAPER_MODE=true",
        )
    from bot.sim_replay import run_replay, wipe_sim

    req = body or SimReplayRequest()
    if req.wipe:
        return wipe_sim(refresh=True)
    return run_replay(
        trades=req.trades,
        seed=req.seed,
        buy_sol=req.buy_sol,
        fixture=req.fixture,
        pull_tokens=req.pull_tokens,
        refresh=True,
    )


@app.get("/")
def root():
    return {
        "status": "ok",
        "bot": "Maineiac Snipe",
        "trading_mode": "paper" if is_paper_mode() else "live",
    }
