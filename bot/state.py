"""
state.py — Shared State with SQLite Persistence

This is the "live database" of the bot while it's running.
The scanner writes tokens here. The trader writes positions here.
The API reads from here to send data to the dashboard.

Positions and wallets are persisted to SQLite via database.py.
"""

from collections import deque
from datetime import datetime

from bot.database import (
    init_db, save_position, delete_position, load_all_positions,
    update_position_price, save_wallet, delete_wallet, load_all_wallets,
    save_trade,
)
from bot.config import is_paper_mode, PAPER_STARTING_SOL

# ── In-memory stores. Nothing touches the database at import time; call
#    load() once at startup (api.server lifespan does) to restore persisted
#    positions and wallets. Tests call reset_for_tests().
_tokens = deque(maxlen=50)              # live token feed (last 50 seen)
_positions: dict = {}                   # {token_address: position_dict}
_logs = deque(maxlen=200)               # activity log (last 200 lines)
_watched_wallets: set = set()           # copy-trading wallets
_loaded = False


def _fresh_status() -> dict:
    return {
        "active": True,
        "started_at": datetime.utcnow().isoformat(),
        "trades_today": 0,
        "wins": 0,
        "losses": 0,
        "total_pnl_sol": 0.0,
    }


_status = _fresh_status()


def load() -> dict:
    """
    Initialize the database and restore positions + wallets. Idempotent.
    Also seeds the sniper's dedup set from open positions and refuses to
    auto-trade when a restored position's mode disagrees with the current
    mode (a paper position under live config, or the reverse).
    """
    global _loaded
    init_db()
    _positions.clear()
    for _pos in load_all_positions():
        _positions[_pos["address"]] = _pos
    _watched_wallets.clear()
    _watched_wallets.update(load_all_wallets())
    _loaded = True

    summary = {"positions": len(_positions), "wallets": len(_watched_wallets),
               "inflight": 0, "mode_mismatch": 0, "stranded": 0}
    if _positions:
        print(f"[STATE] ♻️ Restored {len(_positions)} open positions from database")
    if _watched_wallets:
        print(f"[STATE] ♻️ Restored {len(_watched_wallets)} watched wallets from database")

    try:
        from bot import sniper
        sniper.seed_sniped(_positions.keys())
    except Exception:
        pass

    paper_now = is_paper_mode()
    for pos in _positions.values():
        if pos.get("status") in ("pending", "sent", "closing_sent"):
            summary["inflight"] += 1
            log("WARN", f"{pos.get('symbol')} restored with status={pos.get('status')} — reconciler will resolve it")
        if pos.get("stranded_at"):
            summary["stranded"] += 1
        if bool(pos.get("paper", paper_now)) != paper_now:
            summary["mode_mismatch"] += 1
    if summary["mode_mismatch"]:
        _status["active"] = False
        log("CRITICAL",
            f"{summary['mode_mismatch']} restored position(s) were opened in "
            f"{'LIVE' if paper_now else 'PAPER'} mode but the bot is now in "
            f"{'PAPER' if paper_now else 'LIVE'} mode. Auto-trading PAUSED until they are closed "
            f"in their own mode or removed.")
    return summary


def reset_for_tests() -> None:
    """Clear every in-memory store (does not touch the database)."""
    global _status, _loaded
    _tokens.clear()
    _positions.clear()
    _logs.clear()
    _watched_wallets.clear()
    _status = _fresh_status()
    _loaded = False
    try:
        from bot import sniper
        sniper.reset_for_tests()
    except Exception:
        pass
    try:
        from bot import health
        health.reset_for_tests()
    except Exception:
        pass


# ── Alpha signal poll stats ────────────────────────────────
_alpha = {
    "enabled": False,
    "last_poll_at": None,
    "last_ok": None,
    "last_candidates": 0,
    "last_message": "",
    "poll_count": 0,
    "error_count": 0,
    "last_error": "",
    "total_candidates": 0,
}


# ── Token feed ─────────────────────────────────────────────
def add_token(token: dict):
    _tokens.appendleft(token)

def get_tokens() -> list:
    return list(_tokens)


# ── Positions (persisted to SQLite) ─────────────────────────
# Position status: "open" (default; paper and confirmed live), "pending"
# (live row written before the send), "sent" (broadcast, awaiting
# confirmation), "closing_sent" (sell broadcast, awaiting confirmation).
# The trader only prices/sells positions whose status is "open".

def _write_open_position(position: dict) -> None:
    """One transaction: position row + BUY trade row + entry features."""
    from bot.database import _get_connection
    from bot.learner import record_entry_from_position
    conn = _get_connection()
    try:
        save_position(position, conn=conn)
        save_trade(
            token_address=position["address"],
            symbol=position.get("symbol", "???"),
            name=position.get("name", ""),
            side="BUY",
            amount_sol=position.get("amount_sol", 0),
            tokens_amount=position.get("tokens_out", 0),
            price=position.get("entry_price", 0),
            tx_sig=position.get("tx_sig", ""),
            score=position.get("score", 0),
            is_paper=bool(position.get("paper")),
            conn=conn,
        )
        try:
            record_entry_from_position(position, conn=conn)
        except Exception:
            pass
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def add_position(position: dict):
    """Add a new OPEN position to memory and, atomically, to the database."""
    addr = position["address"]
    position.setdefault("created_at", datetime.utcnow().isoformat())
    if "paper" not in position:
        position["paper"] = is_paper_mode()
    position["status"] = "open"
    _positions[addr] = position
    _write_open_position(position)
    mode = "PAPER" if position.get("paper") else "LIVE"
    log("BUY", f"[{mode}] {position['symbol']} — {position['amount_sol']} SOL @ {position['entry_price']:.8f}")


def add_pending(position: dict):
    """Persist a live buy intent BEFORE the transaction is sent (no trade row yet)."""
    addr = position["address"]
    position.setdefault("created_at", datetime.utcnow().isoformat())
    position["paper"] = False
    position["status"] = "pending"
    _positions[addr] = position
    save_position(position)


def finalize_pending(address: str, updates: dict):
    """A pending/sent live buy confirmed: apply the real fill and write the trade + features."""
    pos = _positions.get(address)
    if pos is None:
        return None
    pos.update(updates)
    pos["status"] = "open"
    _write_open_position(pos)
    log("BUY", f"[LIVE] {pos.get('symbol')} — {pos.get('amount_sol')} SOL @ {float(pos.get('entry_price') or 0):.8f} "
               f"(fill: {pos.get('fill_source', 'quote')})")
    return pos


def mark_closing(address: str):
    """
    Claim a position for selling. Returns the position, or None if it is
    absent, already being closed, or not in a sellable state. Synchronous so
    two concurrent sellers cannot both pass.
    """
    pos = _positions.get(address)
    if pos is None or pos.get("closing") or pos.get("status", "open") != "open":
        return None
    pos["closing"] = True
    return pos


def clear_closing(address: str):
    pos = _positions.get(address)
    if pos is not None:
        pos.pop("closing", None)


def update_position(address: str, updates: dict):
    """Update a position in memory AND database."""
    if address in _positions:
        _positions[address].update(updates)
        if any(k in updates for k in ("stranded_at", "status", "tx_sig", "sell_tx_sig", "tokens_out", "entry_price")):
            save_position(_positions[address])
        if "current_price" in updates:
            update_position_price(
                address,
                updates.get("current_price", 0),
                updates.get("pnl_pct", 0),
            )

def remove_position(address: str):
    """Remove a position from memory AND database."""
    pos = _positions.pop(address, None)
    delete_position(address)
    return pos

def get_positions() -> list:
    return list(_positions.values())


# ── Logs ───────────────────────────────────────────────────
def log(log_type: str, message: str):
    """Add a line to the activity log."""
    entry = {
        "time": datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"),
        "type": log_type.upper(),
        "msg": message,
    }
    _logs.appendleft(entry)
    print(f"[{entry['time']}] [{entry['type']}] {entry['msg']}")

def get_logs() -> list:
    return list(_logs)


# ── Status ─────────────────────────────────────────────────
def get_status() -> dict:
    status = _status.copy()
    paper = is_paper_mode()
    status["paper_mode"] = paper
    status["trading_mode"] = "paper" if paper else "live"

    if paper:
        try:
            from bot.paper_broker import get_broker
            snap = get_broker().get_snapshot()
            unrealized = get_broker().get_unrealized_pnl_sol(get_positions())
            status["paper_sol_balance"] = snap["sol_balance"]
            status["paper_starting_sol"] = snap["starting_sol"]
            status["paper_realized_pnl_sol"] = snap["realized_pnl_sol"]
            status["paper_unrealized_pnl_sol"] = round(unrealized, 6)
            status["paper_pnl_sol"] = round(snap["realized_pnl_sol"] + unrealized, 6)
        except Exception:
            status["paper_sol_balance"] = PAPER_STARTING_SOL
            status["paper_starting_sol"] = PAPER_STARTING_SOL
            status["paper_realized_pnl_sol"] = 0.0
            status["paper_unrealized_pnl_sol"] = 0.0
            status["paper_pnl_sol"] = 0.0
    else:
        status["paper_sol_balance"] = None
        status["paper_starting_sol"] = None
        status["paper_realized_pnl_sol"] = None
        status["paper_unrealized_pnl_sol"] = None
        status["paper_pnl_sol"] = None

    status["alpha"] = get_alpha_status()
    # The dashboard needs these to stop presenting dead features as live ones:
    # copy trading is non-functional and off, and every pump.fun token scores at
    # most 10 against MIN_SCORE, so a scanner buying nothing is correct.
    from bot.config import COPY_TRADING_ENABLED, AUTO_SNIPE, MIN_SCORE
    status["copy_trading_enabled"] = COPY_TRADING_ENABLED
    status["auto_snipe"] = AUTO_SNIPE
    status["min_score"] = MIN_SCORE
    return status

def set_active(active: bool):
    _status["active"] = active
    log("INFO", f"Bot {'ACTIVATED' if active else 'PAUSED'}")

def is_active() -> bool:
    return bool(_status.get("active", True))

def record_trade(won: bool, pnl_sol: float):
    _status["trades_today"] += 1
    _status["total_pnl_sol"] += pnl_sol
    if won:
        _status["wins"] += 1
    else:
        _status["losses"] += 1


# ── Watched wallets (now persisted to SQLite) ──────────────
def watch_wallet(address: str):
    """Add a wallet to watch list in memory AND database."""
    _watched_wallets.add(address)
    save_wallet(address)
    log("INFO", f"Now watching wallet: {address[:8]}...")

def unwatch_wallet(address: str):
    """Remove a wallet from watch list in memory AND database."""
    _watched_wallets.discard(address)
    delete_wallet(address)

def get_watched_wallets() -> list:
    return list(_watched_wallets)


# ── Alpha poll stats ───────────────────────────────────────
def record_alpha_poll(ok: bool, candidates: int, message: str = "", extra: dict | None = None):
    """Update last alpha poll result for /status and dashboard."""
    from bot.config import ALPHA_ENABLED
    _alpha["enabled"] = bool(ALPHA_ENABLED)
    _alpha["last_poll_at"] = datetime.utcnow().isoformat()
    _alpha["last_ok"] = bool(ok)
    _alpha["last_candidates"] = int(candidates)
    _alpha["last_message"] = message or ""
    _alpha["poll_count"] += 1
    _alpha["total_candidates"] += int(candidates)
    if extra:
        _alpha["last_stats"] = extra
    if not ok:
        _alpha["error_count"] += 1
        _alpha["last_error"] = message or "unknown"


def record_alpha_poll_error(message: str):
    """Soft error for a single endpoint during a poll cycle."""
    _alpha["last_error"] = message
    _alpha["error_count"] += 1


def get_alpha_status() -> dict:
    from bot.config import (
        ALPHA_ENABLED, ALPHA_BASE_URL, ALPHA_POLL_SECONDS, ALPHA_MIN_SCORE,
    )
    snap = _alpha.copy()
    snap["enabled"] = bool(ALPHA_ENABLED)
    snap["base_url"] = ALPHA_BASE_URL
    snap["poll_seconds"] = ALPHA_POLL_SECONDS
    snap["min_score"] = ALPHA_MIN_SCORE
    return snap
