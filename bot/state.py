"""
state.py — Shared State with SQLite Persistence

This is the "live database" of the bot while it's running.
The scanner writes tokens here. The trader writes positions here.
The API reads from here to send data to the dashboard.

NEW: Positions and wallets are now persisted to SQLite via database.py.
This means your open positions survive bot restarts! 🎉

Think of it like a shared whiteboard all the pieces can read/write,
but with a backup copy saved to disk.
"""

from collections import deque
from datetime import datetime

from bot.database import (
    init_db, save_position, delete_position, load_all_positions,
    update_position_price, save_wallet, delete_wallet, load_all_wallets,
    save_trade,
)

# ── Initialize the database on import ──────────────────────
init_db()

# ── Live token feed (last 50 tokens seen) ──────────────────
_tokens = deque(maxlen=50)

# ── Open positions {token_address: position_dict} ──────────
# Load any positions that were open when the bot last shut down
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

# Log how many positions/wallets were restored
if _positions:
    print(f"[STATE] ♻️ Restored {len(_positions)} open positions from database")
if _watched_wallets:
    print(f"[STATE] ♻️ Restored {len(_watched_wallets)} watched wallets from database")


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
    _positions[addr] = position
    save_position(position)  # persist to disk

    # Also save the buy trade to history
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
    )

    log("BUY", f"{position['symbol']} — {position['amount_sol']} SOL @ ${position['entry_price']:.6f}")

def update_position(address: str, updates: dict):
    """Update a position in memory AND database."""
    if address in _positions:
        _positions[address].update(updates)
        # Sync price to database
        if "current_price" in updates:
            update_position_price(
                address,
                updates.get("current_price", 0),
                updates.get("pnl_pct", 0),
            )

def remove_position(address: str):
    """Remove a position from memory AND database."""
    pos = _positions.pop(address, None)
    delete_position(address)  # remove from disk
    return pos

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


# ── Watched wallets (now persisted to SQLite) ──────────────
def watch_wallet(address: str):
    """Add a wallet to watch list in memory AND database."""
    _watched_wallets.add(address)
    save_wallet(address)  # persist to disk
    log("INFO", f"Now watching wallet: {address[:8]}...")

def unwatch_wallet(address: str):
    """Remove a wallet from watch list in memory AND database."""
    _watched_wallets.discard(address)
    delete_wallet(address)  # remove from disk

def get_watched_wallets() -> list:
    return list(_watched_wallets)
