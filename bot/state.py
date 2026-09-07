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

# ── Initialize the database on import ──────────────────────
init_db()

# ── Live token feed (last 50 tokens seen) ──────────────────
_tokens = deque(maxlen=50)

# ── Open positions {token_address: position_dict} ──────────
_positions = {}
for _pos in load_all_positions():
    _positions[_pos["address"]] = _pos

# ── Activity log (last 200 log lines) ──────────────────────
_logs = deque(maxlen=200)

# ── Bot status ─────────────────────────────────────────────
_status = {
    "active": True,
    "started_at": datetime.utcnow().isoformat(),
    "trades_today": 0,
    "wins": 0,
    "losses": 0,
    "total_pnl_sol": 0.0,
}

# ── Copy trading watched wallets (loaded from DB) ──────────
_watched_wallets = set(load_all_wallets())

if _positions:
    print(f"[STATE] ♻️ Restored {len(_positions)} open positions from database")
if _watched_wallets:
    print(f"[STATE] ♻️ Restored {len(_watched_wallets)} watched wallets from database")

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


# ── Positions (now persisted to SQLite) ────────────────────
def add_position(position: dict):
    """Add a new position to memory AND save to database."""
    addr = position["address"]
    position["created_at"] = datetime.utcnow().isoformat()
    if "paper" not in position:
        position["paper"] = is_paper_mode()
    _positions[addr] = position
    save_position(position)

    save_trade(
        token_address=addr,
        symbol=position.get("symbol", "???"),
        name=position.get("name", ""),
        side="BUY",
        amount_sol=position.get("amount_sol", 0),
        tokens_amount=position.get("tokens_out", 0),
        price=position.get("entry_price", 0),
        tx_sig=position.get("tx_sig", ""),
        score=position.get("score", 0),
        is_paper=bool(position.get("paper")),
    )

    # Persist structured entry features for the learning loop
    try:
        from bot.learner import record_entry_from_position
        record_entry_from_position(position)
    except Exception:
        pass

    mode = "PAPER" if position.get("paper") else "LIVE"
    log("BUY", f"[{mode}] {position['symbol']} — {position['amount_sol']} SOL @ {position['entry_price']:.8f}")

def update_position(address: str, updates: dict):
    """Update a position in memory AND database."""
    if address in _positions:
        _positions[address].update(updates)
        if "stranded_at" in updates:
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
        "time": datetime.utcnow().strftime("%H:%M:%S"),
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
