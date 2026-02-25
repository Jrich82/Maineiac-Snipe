"""
state.py — Shared In-Memory State

This is the "live database" of the bot while it's running.
The scanner writes tokens here. The trader writes positions here.
The API reads from here to send data to the dashboard.

Think of it like a shared whiteboard all the pieces can read/write.
"""

from collections import deque
from datetime import datetime

# ── Live token feed (last 50 tokens seen) ──────────────────
_tokens = deque(maxlen=50)

# ── Open positions {token_address: position_dict} ──────────
_positions = {}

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

# ── Copy trading watched wallets ───────────────────────────
_watched_wallets = set()


# ── Token feed ─────────────────────────────────────────────
def add_token(token: dict):
    _tokens.appendleft(token)

def get_tokens() -> list:
    return list(_tokens)


# ── Positions ──────────────────────────────────────────────
def add_position(position: dict):
    addr = position["address"]
    _positions[addr] = position
    log("BUY", f"{position['symbol']} — {position['amount_sol']} SOL @ ${position['entry_price']:.6f}")

def update_position(address: str, updates: dict):
    if address in _positions:
        _positions[address].update(updates)

def remove_position(address: str):
    return _positions.pop(address, None)

def get_positions() -> list:
    return list(_positions.values())


# ── Logs ───────────────────────────────────────────────────
def log(log_type: str, message: str):
    """Add a line to the activity log."""
    entry = {
        "time": datetime.utcnow().strftime("%H:%M:%S"),
        "type": log_type.upper(),  # BUY, SELL, SNIPE, WARN, INFO
        "msg": message,
    }
    _logs.appendleft(entry)
    print(f"[{entry['time']}] [{entry['type']}] {entry['msg']}")

def get_logs() -> list:
    return list(_logs)


# ── Status ─────────────────────────────────────────────────
def get_status() -> dict:
    return _status.copy()

def set_active(active: bool):
    _status["active"] = active
    log("INFO", f"Bot {'ACTIVATED' if active else 'PAUSED'}")

def record_trade(won: bool, pnl_sol: float):
    _status["trades_today"] += 1
    _status["total_pnl_sol"] += pnl_sol
    if won:
        _status["wins"] += 1
    else:
        _status["losses"] += 1


# ── Watched wallets ────────────────────────────────────────
def watch_wallet(address: str):
    _watched_wallets.add(address)
    log("INFO", f"Now watching wallet: {address[:8]}...")

def unwatch_wallet(address: str):
    _watched_wallets.discard(address)

def get_watched_wallets() -> list:
    return list(_watched_wallets)
