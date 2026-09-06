"""
database.py — SQLite Persistence Layer

Stores trades, positions, wallets, and paper-trading balances so everything
survives bot restarts. Uses Python's built-in sqlite3 module.
"""

import sqlite3
from datetime import datetime
from pathlib import Path

# Database file path — stored in a 'data' folder next to the bot
DB_DIR = Path(__file__).parent.parent / "data"
DB_PATH = DB_DIR / "maineiac.db"


def _get_connection() -> sqlite3.Connection:
    """Get a database connection. Creates the DB and tables if needed."""
    DB_DIR.mkdir(exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row  # lets us access columns by name
    conn.execute("PRAGMA journal_mode=WAL")  # better concurrent access
    return conn


def init_db():
    """
    Create all tables if they don't exist yet.
    Called once when the bot starts up.
    """
    conn = _get_connection()
    cursor = conn.cursor()

    # ── Trades table: every buy and sell the bot has made ────
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            token_address TEXT NOT NULL,
            symbol TEXT NOT NULL,
            name TEXT DEFAULT '',
            side TEXT NOT NULL,           -- 'BUY' or 'SELL'
            amount_sol REAL NOT NULL,
            tokens_amount REAL DEFAULT 0,
            price REAL DEFAULT 0,
            tx_sig TEXT DEFAULT '',
            score INTEGER DEFAULT 0,
            reason TEXT DEFAULT '',       -- why we sold: 'TP', 'SL', 'MANUAL'
            pnl_sol REAL DEFAULT 0,
            pnl_pct REAL DEFAULT 0,
            created_at TEXT NOT NULL,
            is_paper INTEGER DEFAULT 0
        )
    """)

    # Soft-migrate older DBs that lack is_paper
    cols = {row[1] for row in cursor.execute("PRAGMA table_info(trades)").fetchall()}
    if "is_paper" not in cols:
        cursor.execute("ALTER TABLE trades ADD COLUMN is_paper INTEGER DEFAULT 0")

    # ── Open positions: tokens we currently hold ────────────
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS positions (
            token_address TEXT PRIMARY KEY,
            symbol TEXT NOT NULL,
            name TEXT DEFAULT '',
            amount_sol REAL NOT NULL,
            tokens_out REAL DEFAULT 0,
            entry_price REAL DEFAULT 0,
            current_price REAL DEFAULT 0,
            pnl_pct REAL DEFAULT 0,
            tx_sig TEXT DEFAULT '',
            score INTEGER DEFAULT 0,
            created_at TEXT NOT NULL,
            is_paper INTEGER DEFAULT 0
        )
    """)
    cols = {row[1] for row in cursor.execute("PRAGMA table_info(positions)").fetchall()}
    if "is_paper" not in cols:
        cursor.execute("ALTER TABLE positions ADD COLUMN is_paper INTEGER DEFAULT 0")

    # ── Watched wallets for copy trading ────────────────────
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS wallets (
            address TEXT PRIMARY KEY,
            label TEXT DEFAULT '',
            added_at TEXT NOT NULL
        )
    """)

    # ── Paper trading account (single row) ──────────────────
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS paper_account (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            sol_balance REAL NOT NULL,
            starting_sol REAL NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS paper_token_balances (
            token_address TEXT PRIMARY KEY,
            symbol TEXT DEFAULT '',
            balance REAL NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)

    conn.commit()
    conn.close()
    print("[DATABASE] ✅ Database initialized at", DB_PATH)


# ── TRADE OPERATIONS ────────────────────────────────────────

def save_trade(
    token_address: str, symbol: str, name: str, side: str,
    amount_sol: float, tokens_amount: float = 0, price: float = 0,
    tx_sig: str = "", score: int = 0, reason: str = "",
    pnl_sol: float = 0, pnl_pct: float = 0, is_paper: bool = False
):
    """Save a completed trade (buy or sell) to history."""
    conn = _get_connection()
    conn.execute(
        """INSERT INTO trades
           (token_address, symbol, name, side, amount_sol, tokens_amount,
            price, tx_sig, score, reason, pnl_sol, pnl_pct, created_at, is_paper)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (token_address, symbol, name, side, amount_sol, tokens_amount,
         price, tx_sig, score, reason, pnl_sol, pnl_pct,
         datetime.utcnow().isoformat(), 1 if is_paper else 0)
    )
    conn.commit()
    conn.close()


def get_all_trades(limit: int = 100) -> list[dict]:
    """Get recent trades, newest first."""
    conn = _get_connection()
    rows = conn.execute(
        "SELECT * FROM trades ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()
    conn.close()
    return [dict(row) for row in rows]


# ── POSITION OPERATIONS ────────────────────────────────────

def save_position(position: dict):
    """Save or update an open position in the database."""
    conn = _get_connection()
    conn.execute(
        """INSERT OR REPLACE INTO positions
           (token_address, symbol, name, amount_sol, tokens_out,
            entry_price, current_price, pnl_pct, tx_sig, score, created_at, is_paper)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            position["address"],
            position.get("symbol", "???"),
            position.get("name", ""),
            position.get("amount_sol", 0),
            position.get("tokens_out", 0),
            position.get("entry_price", 0),
            position.get("current_price", 0),
            position.get("pnl_pct", 0),
            position.get("tx_sig", ""),
            position.get("score", 0),
            position.get("created_at", datetime.utcnow().isoformat()),
            1 if position.get("paper") or position.get("is_paper") else 0,
        )
    )
    conn.commit()
    conn.close()


def delete_position(token_address: str):
    """Remove a position from the database (when sold)."""
    conn = _get_connection()
    conn.execute("DELETE FROM positions WHERE token_address = ?", (token_address,))
    conn.commit()
    conn.close()


def load_all_positions() -> list[dict]:
    """Load all open positions from the database. Used on startup."""
    conn = _get_connection()
    rows = conn.execute("SELECT * FROM positions").fetchall()
    conn.close()
    positions = []
    for row in rows:
        positions.append({
            "address": row["token_address"],
            "symbol": row["symbol"],
            "name": row["name"],
            "amount_sol": row["amount_sol"],
            "tokens_out": row["tokens_out"],
            "entry_price": row["entry_price"],
            "current_price": row["current_price"],
            "pnl_pct": row["pnl_pct"],
            "tx_sig": row["tx_sig"],
            "score": row["score"],
            "created_at": row["created_at"],
            "paper": bool(row["is_paper"]) if "is_paper" in row.keys() else False,
        })
    return positions


def update_position_price(token_address: str, current_price: float, pnl_pct: float):
    """Update the current price of a position in the database."""
    conn = _get_connection()
    conn.execute(
        "UPDATE positions SET current_price = ?, pnl_pct = ? WHERE token_address = ?",
        (current_price, pnl_pct, token_address)
    )
    conn.commit()
    conn.close()


# ── WALLET OPERATIONS ──────────────────────────────────────

def save_wallet(address: str, label: str = ""):
    """Save a watched wallet to the database."""
    conn = _get_connection()
    conn.execute(
        "INSERT OR IGNORE INTO wallets (address, label, added_at) VALUES (?, ?, ?)",
        (address, label, datetime.utcnow().isoformat())
    )
    conn.commit()
    conn.close()


def delete_wallet(address: str):
    """Remove a watched wallet from the database."""
    conn = _get_connection()
    conn.execute("DELETE FROM wallets WHERE address = ?", (address,))
    conn.commit()
    conn.close()


def load_all_wallets() -> list[str]:
    """Load all watched wallet addresses. Used on startup."""
    conn = _get_connection()
    rows = conn.execute("SELECT address FROM wallets").fetchall()
    conn.close()
    return [row["address"] for row in rows]


# ── PAPER ACCOUNT OPERATIONS ───────────────────────────────

def save_paper_account(sol_balance: float, starting_sol: float):
    conn = _get_connection()
    conn.execute(
        """INSERT OR REPLACE INTO paper_account (id, sol_balance, starting_sol, updated_at)
           VALUES (1, ?, ?, ?)""",
        (sol_balance, starting_sol, datetime.utcnow().isoformat())
    )
    conn.commit()
    conn.close()


def load_paper_account() -> dict | None:
    conn = _get_connection()
    row = conn.execute("SELECT * FROM paper_account WHERE id = 1").fetchone()
    conn.close()
    return dict(row) if row else None


def save_paper_token_balance(token_address: str, symbol: str, balance: float):
    conn = _get_connection()
    conn.execute(
        """INSERT OR REPLACE INTO paper_token_balances
           (token_address, symbol, balance, updated_at)
           VALUES (?, ?, ?, ?)""",
        (token_address, symbol, balance, datetime.utcnow().isoformat())
    )
    conn.commit()
    conn.close()


def delete_paper_token_balance(token_address: str):
    conn = _get_connection()
    conn.execute(
        "DELETE FROM paper_token_balances WHERE token_address = ?",
        (token_address,)
    )
    conn.commit()
    conn.close()


def load_paper_token_balances() -> list[dict]:
    conn = _get_connection()
    rows = conn.execute("SELECT * FROM paper_token_balances").fetchall()
    conn.close()
    return [dict(row) for row in rows]


# ── ANALYTICS QUERIES ──────────────────────────────────────

def get_analytics() -> dict:
    """
    Calculate trading analytics from the trade history.
    Returns win rate, avg profit, best/worst trade, PnL over time, etc.
    """
    conn = _get_connection()

    sells = conn.execute(
        "SELECT * FROM trades WHERE side = 'SELL' ORDER BY id DESC"
    ).fetchall()

    buys = conn.execute(
        "SELECT * FROM trades WHERE side = 'BUY' ORDER BY id DESC"
    ).fetchall()

    total_trades = len(sells)
    wins = sum(1 for s in sells if s["pnl_sol"] > 0)
    losses = sum(1 for s in sells if s["pnl_sol"] <= 0)
    win_rate = (wins / total_trades * 100) if total_trades > 0 else 0

    total_pnl = sum(s["pnl_sol"] for s in sells)
    avg_profit = total_pnl / total_trades if total_trades > 0 else 0

    best_trade = max(sells, key=lambda s: s["pnl_sol"]) if sells else None
    worst_trade = min(sells, key=lambda s: s["pnl_sol"]) if sells else None

    daily_pnl = {}
    for s in sells:
        day = s["created_at"][:10]
        daily_pnl[day] = daily_pnl.get(day, 0) + s["pnl_sol"]

    pnl_over_time = [
        {"date": day, "pnl_sol": pnl}
        for day, pnl in sorted(daily_pnl.items())
    ]

    cumulative = 0
    for entry in pnl_over_time:
        cumulative += entry["pnl_sol"]
        entry["cumulative_pnl"] = round(cumulative, 4)

    conn.close()

    return {
        "total_trades": total_trades,
        "total_buys": len(buys),
        "wins": wins,
        "losses": losses,
        "win_rate": round(win_rate, 1),
        "total_pnl_sol": round(total_pnl, 4),
        "avg_profit_sol": round(avg_profit, 4),
        "best_trade": {
            "symbol": best_trade["symbol"],
            "pnl_sol": round(best_trade["pnl_sol"], 4),
            "pnl_pct": round(best_trade["pnl_pct"], 1),
        } if best_trade else None,
        "worst_trade": {
            "symbol": worst_trade["symbol"],
            "pnl_sol": round(worst_trade["pnl_sol"], 4),
            "pnl_pct": round(worst_trade["pnl_pct"], 1),
        } if worst_trade else None,
        "pnl_over_time": pnl_over_time,
    }
