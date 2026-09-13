"""
database.py — SQLite Persistence Layer

Stores trades, positions, wallets, and paper-trading balances so everything
survives bot restarts. Uses Python's built-in sqlite3 module.
"""

import os
import sqlite3
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv

# Where everything the bot writes lives: the database, the API token, and the
# journal's events.jsonl. Defaults to a 'data' folder next to the bot.
#
# Set DATA_DIR to move it. That matters when the repo sits inside OneDrive,
# Dropbox, or Google Drive: those sync a live SQLite file while it is being
# written, which produces conflict copies at best and a corrupt database at
# worst. A journal is only worth collecting if it survives the collecting.
# load_dotenv() here, not just in bot.config: state.py imports bot.database
# before bot.config, so at this point .env has not been read yet and a DATA_DIR
# set there would be invisible. It would silently keep writing to the default
# location — which is the OneDrive folder this setting exists to escape. Calling
# it twice is harmless, and bot.config does not import this module, so there is
# no cycle.
load_dotenv()

_env_data_dir = os.getenv("DATA_DIR", "").strip()
DB_DIR = Path(_env_data_dir).expanduser() if _env_data_dir else (Path(__file__).parent.parent / "data")
DB_PATH = DB_DIR / "maineiac.db"


_schema_ready: set[str] = set()


def _get_connection() -> sqlite3.Connection:
    """Get a database connection. Creates the DB and tables if needed."""
    if str(DB_PATH) not in _schema_ready:
        init_db()  # marks the path ready before opening its own connection
    DB_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row  # lets us access columns by name
    conn.execute("PRAGMA journal_mode=WAL")  # better concurrent access
    return conn



def _ensure_columns(cursor: sqlite3.Cursor, table: str, columns: dict[str, str]) -> None:
    """Add missing columns to an existing SQLite table (idempotent migration)."""
    existing = {row[1] for row in cursor.execute(f"PRAGMA table_info({table})").fetchall()}
    for name, decl in columns.items():
        if name not in existing:
            cursor.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")


def init_db():
    """
    Create all tables if they don't exist yet.
    Called once when the bot starts up (and lazily by _get_connection).
    """
    _schema_ready.add(str(DB_PATH))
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

    # Soft-migrate older DBs that lack is_paper / is_sim
    cols = {row[1] for row in cursor.execute("PRAGMA table_info(trades)").fetchall()}
    if "is_paper" not in cols:
        cursor.execute("ALTER TABLE trades ADD COLUMN is_paper INTEGER DEFAULT 0")
    if "is_sim" not in cols:
        cursor.execute("ALTER TABLE trades ADD COLUMN is_sim INTEGER DEFAULT 0")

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
    _ensure_columns(cursor, "positions", {
        "decision_id": "TEXT DEFAULT ''",
        "source": "TEXT DEFAULT ''",
        "stranded_at": "TEXT",
        "status": "TEXT DEFAULT 'open'",      # pending | sent | open | closing_sent
        "sell_tx_sig": "TEXT DEFAULT ''",
        "extra": "TEXT DEFAULT '{}'",          # full position dict (json) for lossless reload
    })

    # ── Token metadata, fetched from the launch's uri ───────
    # Keyed by uri, not mint: several launches share one metadata document
    # (about 25% of them), and fetching it once is both faster and politer to
    # the gateways. Socials are the one entry feature with measured lift in the
    # literature that this bot was not looking at.
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS token_metadata (
            uri TEXT PRIMARY KEY,
            fetched_at TEXT NOT NULL,
            status TEXT NOT NULL,          -- ok | http_error | bad_json | unreachable
            http_status INTEGER DEFAULT 0,
            has_twitter INTEGER DEFAULT 0,
            has_telegram INTEGER DEFAULT 0,
            has_website INTEGER DEFAULT 0,
            socials INTEGER DEFAULT 0,     -- 0-3, the count of the three above
            twitter TEXT DEFAULT '',
            telegram TEXT DEFAULT '',
            website TEXT DEFAULT '',
            created_on TEXT DEFAULT '',    -- pump.fun, rapidlaunch.io, ...
            description_len INTEGER DEFAULT 0,
            error TEXT DEFAULT ''
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_token_metadata_status ON token_metadata(status)")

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


    # ── Learning: entry features, exit outcomes, adaptive weights ──
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS trade_features (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            token_address TEXT NOT NULL,
            symbol TEXT DEFAULT '',
            source TEXT DEFAULT 'unknown',
            filter_score REAL DEFAULT 0,
            alpha_score REAL,
            market_cap REAL DEFAULT 0,
            holders INTEGER DEFAULT 0,
            buy_tax REAL DEFAULT 0,
            sell_tax REAL DEFAULT 0,
            lp_locked INTEGER DEFAULT 0,
            buy_size_sol REAL DEFAULT 0,
            mode TEXT DEFAULT 'paper',
            opened_at TEXT NOT NULL,
            closed INTEGER DEFAULT 0,
            trade_buy_id INTEGER,
            hour_utc INTEGER,
            day_of_week INTEGER,
            liquidity REAL DEFAULT 0,
            curve_pct REAL DEFAULT 0,
            copy_wallet TEXT DEFAULT '',
            is_sim INTEGER DEFAULT 0
        )
    """)
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_trade_features_open
        ON trade_features(token_address, closed)
    """)
    # Migrate older DBs that predate richer entry features
    _ensure_columns(cursor, "trade_features", {
        "hour_utc": "INTEGER",
        "day_of_week": "INTEGER",
        "liquidity": "REAL DEFAULT 0",
        "curve_pct": "REAL DEFAULT 0",
        "copy_wallet": "TEXT DEFAULT ''",
        "is_sim": "INTEGER DEFAULT 0",
        "decision_id": "TEXT DEFAULT ''",
    })

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS trade_outcomes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            feature_id INTEGER NOT NULL,
            token_address TEXT NOT NULL,
            symbol TEXT DEFAULT '',
            pnl_sol REAL DEFAULT 0,
            pnl_pct REAL DEFAULT 0,
            hold_seconds REAL DEFAULT 0,
            exit_reason TEXT DEFAULT '',
            is_win INTEGER DEFAULT 0,
            closed_at TEXT NOT NULL,
            trade_sell_id INTEGER,
            FOREIGN KEY(feature_id) REFERENCES trade_features(id)
        )
    """)

    # ── Journal: one row per candidate seen, whether or not it was bought ──
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS decisions (
            decision_id TEXT PRIMARY KEY,
            seen_at TEXT NOT NULL,
            source TEXT DEFAULT '',
            mint TEXT NOT NULL,
            symbol TEXT DEFAULT '',
            name TEXT DEFAULT '',
            mode TEXT DEFAULT 'paper',
            filter_score REAL DEFAULT 0,
            score REAL DEFAULT 0,
            gate REAL DEFAULT 0,
            reasons TEXT DEFAULT '[]',
            decision TEXT NOT NULL,
            block_reason TEXT DEFAULT '',
            result TEXT DEFAULT '',
            position_opened INTEGER DEFAULT 0,
            -- raw PumpPortal newToken fields, verbatim
            signature TEXT DEFAULT '',
            trader_public_key TEXT DEFAULT '',
            bonding_curve TEXT DEFAULT '',
            pool TEXT DEFAULT '',
            uri TEXT DEFAULT '',
            initial_buy REAL,
            sol_amount REAL,
            v_sol REAL,
            v_tokens REAL,
            market_cap_sol REAL,
            -- derived at scoring
            dev_buy_pct_of_curve REAL,
            curve_pct_est REAL,
            alpha_score REAL,
            track_path INTEGER DEFAULT 0,
            path_done INTEGER DEFAULT 0
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_decisions_seen ON decisions(seen_at)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_decisions_mint ON decisions(mint)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_decisions_path ON decisions(track_path, path_done)")
    # The kind of curve the token trades on, read from its curve account by the
    # path logger (bot.journal.decode_bonding_curve). NULL = not read yet.
    _ensure_columns(cursor, "decisions", {"curve_quote": "TEXT", "curve_mayhem": "INTEGER",
                                          "feed_curve_key": "TEXT",
                                          # set when an ordinary curve is seen complete; bot.pools
                                          # then follows the PumpSwap pool until pool_done
                                          "graduated_at": "TEXT", "pool_done": "INTEGER DEFAULT 0",
                                          # bot.early_trades: NULL = not selected, due, done, error
                                          "early_trades": "TEXT",
                                          # PumpPortal's is_mayhem_mode, as sent (NULL before 2026-09-13)
                                          "feed_mayhem": "INTEGER"})
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_decisions_pool ON decisions(graduated_at, pool_done)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_decisions_early ON decisions(early_trades)")

    # Who traded a launch in its first minute, from the curve's transactions.
    # One row per selected launch (bot.early_trades); the raw trades are
    # reduced to counts because that is what the question needs.
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS early_trades (
            decision_id TEXT PRIMARY KEY,
            fetched_at TEXT NOT NULL,
            window_s INTEGER NOT NULL,
            status TEXT NOT NULL,          -- ok | error
            n_tx INTEGER,                  -- transactions read inside the window
            truncated INTEGER DEFAULT 0,   -- 1 when the window held more than we read
            create_slot INTEGER,
            n_trades INTEGER, n_buys INTEGER, n_sells INTEGER,
            n_unique_buyers INTEGER,
            n_create_slot_buys INTEGER,    -- buys by others in the create slot: bundled with the launch
            n_first_5s_buys INTEGER,
            sol_in REAL, sol_out REAL,
            top_buyer_share REAL,          -- largest buyer's share of sol_in
            dev_sell_at_s REAL,            -- first sell by the creator, seconds after launch
            first_buy_at_s REAL,           -- first buy by anyone but the creator
            error TEXT DEFAULT ''
        )
    """)

    # What a graduate does after it leaves the curve: the PumpSwap pool's
    # reserves at fixed ages after graduation. checkpoint_s counts from
    # decisions.graduated_at, not from launch.
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS graduation_path (
            decision_id TEXT NOT NULL,
            checkpoint_s INTEGER NOT NULL,
            observed_at TEXT NOT NULL,
            status TEXT NOT NULL,          -- ok | missing | error
            base_raw INTEGER,
            quote_lamports INTEGER,
            virtual_quote_lamports INTEGER,
            price_sol_per_token REAL,
            error TEXT DEFAULT '',
            PRIMARY KEY (decision_id, checkpoint_s)
        )
    """)

    # Forward price path: one row per (candidate, checkpoint), read from the
    # bonding-curve account. checkpoint_s = 0 is the PumpPortal message itself.
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS candidate_path (
            decision_id TEXT NOT NULL,
            checkpoint_s INTEGER NOT NULL,
            observed_at TEXT NOT NULL,
            status TEXT NOT NULL,          -- ok | complete | missing | error
            v_sol_lamports INTEGER,
            v_tokens_raw INTEGER,
            real_sol_lamports INTEGER,
            real_tokens_raw INTEGER,
            price_sol_per_token REAL,
            mcap_sol REAL,
            complete INTEGER DEFAULT 0,
            error TEXT DEFAULT '',
            PRIMARY KEY (decision_id, checkpoint_s)
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS learned_weights (
            key TEXT PRIMARY KEY,
            value REAL NOT NULL,
            updated_at TEXT NOT NULL,
            meta TEXT DEFAULT ''
        )
    """)

    conn.commit()
    conn.close()
    print("[DATABASE] ✅ Database initialized at", DB_PATH)


def _include_sim_default() -> bool:
    try:
        from bot import config as _cfg
        return bool(getattr(_cfg, "LEARNING_INCLUDE_SIM", False))
    except Exception:
        return False


# ── TRADE OPERATIONS ────────────────────────────────────────

def save_trade(
    token_address: str, symbol: str, name: str, side: str,
    amount_sol: float, tokens_amount: float = 0, price: float = 0,
    tx_sig: str = "", score: int = 0, reason: str = "",
    pnl_sol: float = 0, pnl_pct: float = 0, is_paper: bool = False,
    is_sim: bool = False,
    conn: sqlite3.Connection | None = None,
) -> int:
    """Save a completed trade (buy or sell) to history. Returns trade id.

    On SELL, also records learning outcome + refreshes adaptive weights
    (via bot.learner) without requiring trader.py changes.
    """
    own = conn is None
    conn = conn or _get_connection()
    # Ensure is_sim column exists on older DBs opened without re-init
    cols = {row[1] for row in conn.execute("PRAGMA table_info(trades)").fetchall()}
    if "is_sim" not in cols:
        conn.execute("ALTER TABLE trades ADD COLUMN is_sim INTEGER DEFAULT 0")
    cur = conn.execute(
        """INSERT INTO trades
           (token_address, symbol, name, side, amount_sol, tokens_amount,
            price, tx_sig, score, reason, pnl_sol, pnl_pct, created_at, is_paper, is_sim)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (token_address, symbol, name, side, amount_sol, tokens_amount,
         price, tx_sig, score, reason, pnl_sol, pnl_pct,
         datetime.utcnow().isoformat(), 1 if is_paper else 0, 1 if is_sim else 0)
    )
    trade_id = cur.lastrowid
    if own:
        conn.commit()
        conn.close()

    if str(side).upper() == "SELL":
        try:
            from bot.learner import record_exit_from_sell
            record_exit_from_sell(
                token_address=token_address,
                symbol=symbol,
                pnl_sol=pnl_sol,
                pnl_pct=pnl_pct,
                exit_reason=reason,
                trade_sell_id=trade_id,
            )
        except Exception:
            pass
    return int(trade_id)


def get_all_trades(limit: int = 100) -> list[dict]:
    """Get recent trades, newest first."""
    conn = _get_connection()
    rows = conn.execute(
        "SELECT * FROM trades ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()
    conn.close()
    return [dict(row) for row in rows]


# ── POSITION OPERATIONS ────────────────────────────────────

# Keys that are runtime-only and must not be persisted in `extra`
_TRANSIENT_POSITION_KEYS = {"closing", "no_price_ticks", "no_price_since"}


def save_position(position: dict, conn: sqlite3.Connection | None = None):
    """Save or update a position row. Pass `conn` to join a larger transaction."""
    import json as _json
    own = conn is None
    conn = conn or _get_connection()
    extra = {k: v for k, v in position.items() if k not in _TRANSIENT_POSITION_KEYS}
    try:
        extra_json = _json.dumps(extra, default=str)
    except Exception:
        extra_json = "{}"
    conn.execute(
        """INSERT OR REPLACE INTO positions
           (token_address, symbol, name, amount_sol, tokens_out,
            entry_price, current_price, pnl_pct, tx_sig, score, created_at, is_paper,
            decision_id, source, stranded_at, status, sell_tx_sig, extra)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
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
            position.get("decision_id") or "",
            position.get("source") or "",
            position.get("stranded_at"),
            position.get("status") or "open",
            position.get("sell_tx_sig") or "",
            extra_json,
        )
    )
    if own:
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
    import json as _json
    positions = []
    for row in rows:
        keys = row.keys()
        base: dict = {}
        if "extra" in keys and row["extra"]:
            try:
                base = dict(_json.loads(row["extra"]) or {})
            except Exception:
                base = {}
        base.update({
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
            "paper": bool(row["is_paper"]) if "is_paper" in keys else False,
            "decision_id": (row["decision_id"] if "decision_id" in keys else "") or "",
            "source": (row["source"] if "source" in keys else "") or "",
            "stranded_at": row["stranded_at"] if "stranded_at" in keys else None,
            "status": (row["status"] if "status" in keys else "open") or "open",
            "sell_tx_sig": (row["sell_tx_sig"] if "sell_tx_sig" in keys else "") or "",
        })
        positions.append(base)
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

# Entry features joined to the outcome they produced, for bot.journal --by.
# Only pool='pump' by default: the feed also carries bonk launches, and those
# arrive with no bonding_curve key, so nothing prices them and they would
# otherwise sit in every denominator as permanent no-data.
OUTCOME_FEATURE_COLUMNS = (
    "dev_buy_pct_of_curve", "market_cap_sol", "initial_buy", "v_sol", "curve_pct_est",
)
# Joined in from token_metadata rather than stored on the decision.
OUTCOME_METADATA_COLUMNS = ("socials", "has_twitter", "has_telegram", "has_website")

# decisions.curve_quote for an ordinary SOL-quoted curve.
QUOTE_SOL = "SOL"
# One WHERE fragment per curve kind. Mirrors bot.journal.curve_kind, which
# explains the kinds; untagged rows count as "sol" there and here.
CURVE_KIND_SQL = {
    "sol": "d.curve_quote = 'SOL' AND COALESCE(d.curve_mayhem, 0) = 0",
    "mayhem": "d.curve_quote = 'SOL' AND d.curve_mayhem = 1",
    "other_quote": "d.curve_quote IS NOT NULL AND d.curve_quote != 'SOL'",
    "unknown": "d.curve_quote IS NULL",
}


def get_outcome_features(checkpoint_s: int = 3600, since: str | None = None,
                         pool: str = "pump", limit: int = 5_000_000, kind: str = "sol") -> list[dict]:
    """
    One row per tracked candidate that has both a launch price and a price at
    `checkpoint_s`: its entry features and the ratio between the two.
    """
    cols = ", ".join(f"d.{c}" for c in OUTCOME_FEATURE_COLUMNS)
    # LEFT JOIN, not JOIN: a launch whose metadata has not been fetched yet must
    # still appear in every other breakdown. Socials-based fields drop the NULLs
    # themselves, so an unfetched backlog narrows that one analysis and no other.
    sql = f"""
        SELECT d.mint, d.seen_at, d.uri, d.trader_public_key, {cols},
               m.socials, m.has_twitter, m.has_telegram, m.has_website, m.created_on,
               p1.price_sol_per_token / p0.price_sol_per_token AS ratio
        FROM decisions d
        JOIN candidate_path p0 ON p0.decision_id = d.decision_id AND p0.checkpoint_s = 0
        JOIN candidate_path p1 ON p1.decision_id = d.decision_id AND p1.checkpoint_s = ?
        LEFT JOIN token_metadata m ON m.uri = d.uri AND m.status = 'ok'
        WHERE p0.price_sol_per_token > 0 AND p1.price_sol_per_token IS NOT NULL
    """
    params: list = [checkpoint_s]
    if pool:
        sql += " AND d.pool = ?"; params.append(pool)
    if kind:
        sql += " AND " + CURVE_KIND_SQL[kind]
    if since:
        sql += " AND d.seen_at >= ?"; params.append(since)
    sql += " ORDER BY d.seen_at LIMIT ?"; params.append(limit)
    conn = _get_connection()
    try:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def get_decision_counts_by_pool(since: str | None = None) -> dict[str, dict[str, int]]:
    """Per launchpad: how many were seen, and how many could actually be priced."""
    sql = """
        SELECT d.pool,
               COUNT(*) AS seen,
               SUM(CASE WHEN d.bonding_curve IS NOT NULL AND d.bonding_curve != '' THEN 1 ELSE 0 END) AS with_curve
        FROM decisions d
    """
    params: list = []
    if since:
        sql += " WHERE d.seen_at >= ?"; params.append(since)
    sql += " GROUP BY d.pool ORDER BY seen DESC"
    conn = _get_connection()
    try:
        return {(r["pool"] or "unknown"): {"seen": r["seen"], "with_curve": r["with_curve"] or 0}
                for r in conn.execute(sql, params).fetchall()}
    finally:
        conn.close()


def get_metadata_pending(limit: int = 200, retry_failed: bool = False,
                         order: str = "newest") -> list[str]:
    """
    Distinct launch metadata URIs with no row yet.

    `order` matters more than it looks. "newest" keeps the live loop current,
    but a backlog drained newest-first makes the fetched set a recent slice of
    the window rather than a sample of it, and any analysis run against it
    inherits that bias — the sub-sample's own base rate drifts away from the
    journal's. "spread" draws at random across the whole window instead, which
    is what a backfill wants.

    Failures are kept rather than retried by default: a gateway that 404s or
    times out generally keeps doing so, and re-queuing them forever would starve
    new launches behind a growing wall of dead links. `rate_limited` is the
    exception and is always re-offered — a 429 says the document is fine and we
    asked too fast, which is a statement about us, not about the document.
    """
    ordering = {"newest": "newest DESC", "oldest": "newest ASC", "spread": "RANDOM()"}
    if order not in ordering:
        raise ValueError(f"order must be one of {sorted(ordering)}")
    sql = """
        SELECT d.uri, MAX(d.seen_at) AS newest
        FROM decisions d
        LEFT JOIN token_metadata m ON m.uri = d.uri
        WHERE d.uri IS NOT NULL AND d.uri != ''
          AND (m.uri IS NULL OR m.status = 'rate_limited' {retry})
        GROUP BY d.uri ORDER BY {order} LIMIT ?
    """.format(retry=" OR m.status != 'ok'" if retry_failed else "",
               order=ordering[order])
    conn = _get_connection()
    try:
        return [r["uri"] for r in conn.execute(sql, (limit,)).fetchall()]
    finally:
        conn.close()


def save_metadata(row: dict) -> None:
    """Upsert one metadata result. Idempotent on uri."""
    conn = _get_connection()
    try:
        conn.execute("""
            INSERT INTO token_metadata
              (uri, fetched_at, status, http_status, has_twitter, has_telegram,
               has_website, socials, twitter, telegram, website, created_on,
               description_len, error)
            VALUES (:uri,:fetched_at,:status,:http_status,:has_twitter,:has_telegram,
                    :has_website,:socials,:twitter,:telegram,:website,:created_on,
                    :description_len,:error)
            ON CONFLICT(uri) DO UPDATE SET
              fetched_at=excluded.fetched_at, status=excluded.status,
              http_status=excluded.http_status, has_twitter=excluded.has_twitter,
              has_telegram=excluded.has_telegram, has_website=excluded.has_website,
              socials=excluded.socials, twitter=excluded.twitter,
              telegram=excluded.telegram, website=excluded.website,
              created_on=excluded.created_on, description_len=excluded.description_len,
              error=excluded.error
        """, row)
        conn.commit()
    finally:
        conn.close()


def get_metadata_stats() -> dict[str, int]:
    conn = _get_connection()
    try:
        have = {r["status"]: r["n"] for r in conn.execute(
            "SELECT status, COUNT(*) n FROM token_metadata GROUP BY status")}
        total = conn.execute(
            "SELECT COUNT(DISTINCT uri) n FROM decisions WHERE uri IS NOT NULL AND uri != ''"
        ).fetchone()["n"]
        have["_uris_seen"] = total
        return have
    finally:
        conn.close()


def get_analytics(mode: str | None = None, include_sim: bool | None = None) -> dict:
    """
    Calculate trading analytics from the trade history.
    Returns win rate, avg profit, best/worst trade, PnL over time, etc.

    mode: "paper" / "live" to restrict to one ledger. Sim rows excluded unless include_sim.
    """
    if include_sim is None:
        include_sim = _include_sim_default()
    conn = _get_connection()
    cols = {row[1] for row in conn.execute("PRAGMA table_info(trades)").fetchall()}
    where = []
    args: list = []
    if not include_sim and "is_sim" in cols:
        where.append("COALESCE(is_sim, 0) = 0")
    if mode in ("paper", "live"):
        where.append("is_paper = ?"); args.append(1 if mode == "paper" else 0)
    extra = (" AND " + " AND ".join(where)) if where else ""

    sells = conn.execute(
        f"SELECT * FROM trades WHERE side = 'SELL'{extra} ORDER BY id DESC", args
    ).fetchall()

    buys = conn.execute(
        f"SELECT * FROM trades WHERE side = 'BUY'{extra} ORDER BY id DESC", args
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


def get_realized_pnl_for_day(day_prefix: str, is_paper: bool) -> float:
    """
    Sum of pnl_sol over SELL rows created on a given UTC day (ISO prefix
    'YYYY-MM-DD'), for one trading mode, excluding simulation rows.
    Used by bot.limits for the daily loss cap; the trades table is the
    persisted day key, so the cap survives restarts.
    """
    conn = _get_connection()
    cols = {row[1] for row in conn.execute("PRAGMA table_info(trades)").fetchall()}
    sim_clause = "AND COALESCE(is_sim, 0) = 0" if "is_sim" in cols else ""
    row = conn.execute(
        f"""SELECT COALESCE(SUM(pnl_sol), 0) AS pnl FROM trades
            WHERE side = 'SELL' AND is_paper = ? AND created_at LIKE ? {sim_clause}""",
        (1 if is_paper else 0, f"{day_prefix}%"),
    ).fetchone()
    conn.close()
    return float(row["pnl"] if row and row["pnl"] is not None else 0.0)


# ── LEARNING / FEATURE STORE ───────────────────────────────

def save_trade_features(
    token_address: str,
    symbol: str = "",
    source: str = "unknown",
    filter_score: float = 0,
    alpha_score: float | None = None,
    market_cap: float = 0,
    holders: int = 0,
    buy_tax: float = 0,
    sell_tax: float = 0,
    lp_locked: bool = False,
    buy_size_sol: float = 0,
    mode: str = "paper",
    opened_at: str | None = None,
    trade_buy_id: int | None = None,
    hour_utc: int | None = None,
    day_of_week: int | None = None,
    liquidity: float = 0,
    curve_pct: float = 0,
    copy_wallet: str = "",
    is_sim: bool = False,
    decision_id: str = "",
    conn: sqlite3.Connection | None = None,
) -> int:
    """Persist structured entry features for a newly opened trade. Returns feature id."""
    opened = opened_at or datetime.utcnow().isoformat()
    # Derive time features when not supplied
    if hour_utc is None or day_of_week is None:
        try:
            dt = datetime.fromisoformat(str(opened).replace("Z", "+00:00").replace("+00:00", ""))
            if hour_utc is None:
                hour_utc = int(dt.hour)
            if day_of_week is None:
                day_of_week = int(dt.weekday())  # Mon=0 .. Sun=6
        except Exception:
            hour_utc = hour_utc if hour_utc is not None else None
            day_of_week = day_of_week if day_of_week is not None else None
    own = conn is None
    conn = conn or _get_connection()
    cols = {row[1] for row in conn.execute("PRAGMA table_info(trade_features)").fetchall()}
    if "is_sim" not in cols:
        conn.execute("ALTER TABLE trade_features ADD COLUMN is_sim INTEGER DEFAULT 0")
    if "decision_id" not in cols:
        conn.execute("ALTER TABLE trade_features ADD COLUMN decision_id TEXT DEFAULT ''")
    cur = conn.execute(
        """INSERT INTO trade_features
           (token_address, symbol, source, filter_score, alpha_score, market_cap,
            holders, buy_tax, sell_tax, lp_locked, buy_size_sol, mode, opened_at,
            closed, trade_buy_id, hour_utc, day_of_week, liquidity, curve_pct, copy_wallet, is_sim,
            decision_id)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            token_address,
            symbol,
            source or "unknown",
            float(filter_score or 0),
            None if alpha_score is None else float(alpha_score),
            float(market_cap or 0),
            int(holders or 0),
            float(buy_tax or 0),
            float(sell_tax or 0),
            1 if lp_locked else 0,
            float(buy_size_sol or 0),
            mode or "paper",
            opened,
            trade_buy_id,
            hour_utc,
            day_of_week,
            float(liquidity or 0),
            float(curve_pct or 0),
            (copy_wallet or "").strip(),
            1 if is_sim else 0,
            (decision_id or "").strip(),
        ),
    )
    feature_id = cur.lastrowid
    if own:
        conn.commit()
        conn.close()
    return int(feature_id)


def find_open_feature(token_address: str) -> dict | None:
    """Most recent open (unclosed) feature row for a token."""
    conn = _get_connection()
    row = conn.execute(
        """SELECT * FROM trade_features
           WHERE token_address = ? AND closed = 0
           ORDER BY id DESC LIMIT 1""",
        (token_address,),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def save_trade_outcome(
    feature_id: int,
    token_address: str,
    symbol: str = "",
    pnl_sol: float = 0,
    pnl_pct: float = 0,
    hold_seconds: float = 0,
    exit_reason: str = "",
    is_win: bool = False,
    closed_at: str | None = None,
    trade_sell_id: int | None = None,
) -> int:
    """Record exit outcome and mark the feature closed. Returns outcome id."""
    conn = _get_connection()
    cur = conn.execute(
        """INSERT INTO trade_outcomes
           (feature_id, token_address, symbol, pnl_sol, pnl_pct, hold_seconds,
            exit_reason, is_win, closed_at, trade_sell_id)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            feature_id,
            token_address,
            symbol,
            float(pnl_sol or 0),
            float(pnl_pct or 0),
            float(hold_seconds or 0),
            exit_reason or "",
            1 if is_win else 0,
            closed_at or datetime.utcnow().isoformat(),
            trade_sell_id,
        ),
    )
    outcome_id = cur.lastrowid
    conn.execute(
        "UPDATE trade_features SET closed = 1 WHERE id = ?",
        (feature_id,),
    )
    conn.commit()
    conn.close()
    return int(outcome_id)


def get_joined_closed_trades(limit: int = 500, mode: str | None = None, include_sim: bool | None = None) -> list[dict]:
    """
    Closed trades with entry features + outcomes, newest first.

    mode: "paper" / "live" to restrict to one ledger (None = both).
    include_sim: sim_replay rows are excluded unless True (None = follow
    config.LEARNING_INCLUDE_SIM, default false), so synthetic outcomes never
    steer the learner, governor, or digest unless deliberately enabled.
    """
    if include_sim is None:
        include_sim = _include_sim_default()
    conn = _get_connection()
    where = []
    args: list = []
    if not include_sim:
        where.append("COALESCE(f.is_sim, 0) = 0")
    if mode:
        where.append("f.mode = ?"); args.append(mode)
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""
    rows = conn.execute(
        f"""SELECT f.id AS feature_id, f.token_address, f.symbol, f.source,
                  f.filter_score, f.alpha_score, f.market_cap, f.holders,
                  f.buy_tax, f.sell_tax, f.lp_locked, f.buy_size_sol, f.mode,
                  f.opened_at, f.hour_utc, f.day_of_week, f.liquidity, f.curve_pct,
                  f.copy_wallet,
                  o.pnl_sol, o.pnl_pct, o.hold_seconds, o.exit_reason,
                  o.is_win, o.closed_at
           FROM trade_outcomes o
           JOIN trade_features f ON f.id = o.feature_id
           {where_sql}
           ORDER BY o.id DESC
           LIMIT ?""",
        (*args, limit),
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ── JOURNAL: decisions + forward price path ────────────────

def insert_decision(row: dict) -> None:
    """Insert one candidate decision row (see bot.journal.record_candidate)."""
    cols = list(row.keys())
    conn = _get_connection()
    conn.execute(
        f"INSERT OR REPLACE INTO decisions ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
        [row[c] for c in cols],
    )
    conn.commit()
    conn.close()


def update_decision_result(decision_id: str, result: str, position_opened: bool | None = None) -> None:
    conn = _get_connection()
    if position_opened is None:
        conn.execute("UPDATE decisions SET result = ? WHERE decision_id = ?", (result, decision_id))
    else:
        conn.execute(
            "UPDATE decisions SET result = ?, position_opened = ?, track_path = 1 WHERE decision_id = ?",
            (result, 1 if position_opened else 0, decision_id),
        )
    conn.commit()
    conn.close()


def get_decision(decision_id: str) -> dict | None:
    conn = _get_connection()
    row = conn.execute("SELECT * FROM decisions WHERE decision_id = ?", (decision_id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def get_decisions(limit: int = 100, mint: str | None = None, decision: str | None = None) -> list[dict]:
    conn = _get_connection()
    where, args = [], []
    if mint:
        where.append("mint = ?"); args.append(mint)
    if decision:
        where.append("decision = ?"); args.append(decision)
    sql = "SELECT * FROM decisions"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY seen_at DESC LIMIT ?"
    args.append(int(limit))
    rows = conn.execute(sql, args).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def insert_path_point(row: dict) -> None:
    cols = list(row.keys())
    conn = _get_connection()
    conn.execute(
        f"INSERT OR REPLACE INTO candidate_path ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
        [row[c] for c in cols],
    )
    conn.commit()
    conn.close()


def insert_path_points(rows: list[dict]) -> None:
    """Insert one tick's path points in a single transaction (see bot.journal.path_tick)."""
    if not rows:
        return
    cols = list(rows[0].keys())
    conn = _get_connection()
    conn.executemany(
        f"INSERT OR REPLACE INTO candidate_path ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
        [[r[c] for c in cols] for r in rows],
    )
    conn.commit()
    conn.close()


def get_path(decision_id: str) -> list[dict]:
    conn = _get_connection()
    rows = conn.execute(
        "SELECT * FROM candidate_path WHERE decision_id = ? ORDER BY checkpoint_s", (decision_id,)
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_open_path_candidates(limit: int = 500) -> list[dict]:
    """Candidates still being tracked, with the checkpoints already recorded."""
    conn = _get_connection()
    rows = conn.execute(
        """SELECT decision_id, mint, bonding_curve, seen_at, curve_quote, curve_mayhem, early_trades,
                  (SELECT price_sol_per_token FROM candidate_path p
                   WHERE p.decision_id = decisions.decision_id AND p.checkpoint_s = 0) AS launch_price
           FROM decisions
           WHERE track_path = 1 AND path_done = 0 AND bonding_curve != ''
           ORDER BY seen_at ASC LIMIT ?""",
        (int(limit),),
    ).fetchall()
    out = [dict(r) for r in rows]
    if out:
        ids = [r["decision_id"] for r in out]
        placeholders = ",".join("?" * len(ids))
        done = conn.execute(
            f"SELECT decision_id, checkpoint_s FROM candidate_path WHERE decision_id IN ({placeholders})",
            ids,
        ).fetchall()
        by_id: dict[str, set[int]] = {}
        for d in done:
            by_id.setdefault(d["decision_id"], set()).add(int(d["checkpoint_s"]))
        for r in out:
            r["done_checkpoints"] = sorted(by_id.get(r["decision_id"], set()))
    conn.close()
    return out


def mark_path_done(decision_ids: list[str]) -> None:
    if not decision_ids:
        return
    conn = _get_connection()
    placeholders = ",".join("?" * len(decision_ids))
    conn.execute(f"UPDATE decisions SET path_done = 1 WHERE decision_id IN ({placeholders})", decision_ids)
    conn.commit()
    conn.close()


def set_curve_kinds(kinds: dict[str, tuple[str, bool | None]]) -> None:
    """Tag decisions with {decision_id: (quote_mint, is_mayhem)}. Fills only untagged rows."""
    if not kinds:
        return
    conn = _get_connection()
    conn.executemany(
        "UPDATE decisions SET curve_quote = ?, curve_mayhem = ? WHERE decision_id = ? AND curve_quote IS NULL",
        [(q, None if m is None else int(bool(m)), did) for did, (q, m) in kinds.items()],
    )
    conn.commit()
    conn.close()


def get_untagged_curves(limit: int = 1_000_000) -> list[dict]:
    """
    Untagged decisions whose curve the path logger tried to read (see
    scripts/backfill_curve_kind.py). Rows whose every read failed are included:
    those are the launches the feed pointed at the wrong account, and the curve
    derived from their mint is readable.
    """
    conn = _get_connection()
    rows = conn.execute(
        """SELECT d.decision_id, d.bonding_curve, d.mint FROM decisions d
           WHERE d.curve_quote IS NULL AND d.bonding_curve != ''
             AND EXISTS (SELECT 1 FROM candidate_path p WHERE p.decision_id = d.decision_id
                         AND p.checkpoint_s > 0)
           LIMIT ?""",
        (int(limit),),
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def set_derived_curves(pairs: list[tuple[str, str]]) -> None:
    """Point decisions at the curve derived from their mint, keeping the feed's key."""
    if not pairs:
        return
    conn = _get_connection()
    conn.executemany(
        "UPDATE decisions SET feed_curve_key = COALESCE(feed_curve_key, bonding_curve), "
        "bonding_curve = ? WHERE decision_id = ?",
        pairs,
    )
    conn.commit()
    conn.close()


# ── Graduates: the PumpSwap pool after the curve ───────────

def mark_graduated(pairs: list[tuple[str, str]]) -> None:
    """(observed_at, decision_id): the first reading that found the curve complete."""
    if not pairs:
        return
    conn = _get_connection()
    conn.executemany("UPDATE decisions SET graduated_at = ? WHERE decision_id = ? AND graduated_at IS NULL", pairs)
    conn.commit()
    conn.close()


def tag_recent_graduations(max_age_s: int) -> int:
    """
    Give ordinary graduates already in the journal a graduated_at, when their
    first complete reading is recent enough that pool checkpoints still lie
    ahead. Run once at startup so a restart, or the first deploy of bot.pools,
    does not lose the graduates of the last day. Returns how many were tagged.
    """
    conn = _get_connection()
    cur = conn.execute(
        """UPDATE decisions SET graduated_at = (
               SELECT MIN(p.observed_at) FROM candidate_path p
               WHERE p.decision_id = decisions.decision_id AND p.status = 'complete' AND p.checkpoint_s > 0)
           WHERE graduated_at IS NULL AND curve_quote = 'SOL' AND COALESCE(curve_mayhem, 0) = 0
             AND (SELECT MIN(p.observed_at) FROM candidate_path p
                  WHERE p.decision_id = decisions.decision_id AND p.status = 'complete' AND p.checkpoint_s > 0)
                 >= strftime('%Y-%m-%dT%H:%M:%f', 'now', ?)""",
        (f"-{int(max_age_s)} seconds",),
    )
    n = cur.rowcount
    conn.commit()
    conn.close()
    return n


def get_open_pool_candidates(limit: int = 2000) -> list[dict]:
    """Graduates still being followed, with the pool checkpoints already recorded."""
    conn = _get_connection()
    rows = conn.execute(
        """SELECT decision_id, mint, graduated_at FROM decisions
           WHERE graduated_at IS NOT NULL AND pool_done = 0
           ORDER BY graduated_at ASC LIMIT ?""",
        (int(limit),),
    ).fetchall()
    out = [dict(r) for r in rows]
    if out:
        ids = [r["decision_id"] for r in out]
        placeholders = ",".join("?" * len(ids))
        done = conn.execute(
            f"SELECT decision_id, checkpoint_s FROM graduation_path WHERE decision_id IN ({placeholders})", ids,
        ).fetchall()
        by_id: dict[str, set[int]] = {}
        for d in done:
            by_id.setdefault(d["decision_id"], set()).add(int(d["checkpoint_s"]))
        for r in out:
            r["done_checkpoints"] = sorted(by_id.get(r["decision_id"], set()))
    conn.close()
    return out


def insert_pool_points(rows: list[dict]) -> None:
    if not rows:
        return
    cols = list(rows[0].keys())
    conn = _get_connection()
    conn.executemany(
        f"INSERT OR REPLACE INTO graduation_path ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
        [[r[c] for c in cols] for r in rows],
    )
    conn.commit()
    conn.close()


def mark_pool_done(decision_ids: list[str]) -> None:
    if not decision_ids:
        return
    conn = _get_connection()
    placeholders = ",".join("?" * len(decision_ids))
    conn.execute(f"UPDATE decisions SET pool_done = 1 WHERE decision_id IN ({placeholders})", decision_ids)
    conn.commit()
    conn.close()


def get_graduation_path(decision_id: str) -> list[dict]:
    conn = _get_connection()
    rows = conn.execute(
        "SELECT * FROM graduation_path WHERE decision_id = ? ORDER BY checkpoint_s", (decision_id,)
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ── Early trades: the first minute, from the chain ─────────

def mark_early_trades_due(decision_ids: list[str]) -> None:
    if not decision_ids:
        return
    conn = _get_connection()
    placeholders = ",".join("?" * len(decision_ids))
    conn.execute(f"UPDATE decisions SET early_trades = 'due' WHERE decision_id IN ({placeholders}) "
                 "AND early_trades IS NULL", decision_ids)
    conn.commit()
    conn.close()


def get_early_trades_due(older_than: str, limit: int = 10) -> list[dict]:
    """Selected launches old enough that their first minute is complete."""
    conn = _get_connection()
    rows = conn.execute(
        """SELECT decision_id, mint, bonding_curve, seen_at, trader_public_key FROM decisions
           WHERE early_trades = 'due' AND seen_at <= ? ORDER BY seen_at ASC LIMIT ?""",
        (older_than, int(limit)),
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def save_early_trades(row: dict) -> None:
    cols = list(row.keys())
    conn = _get_connection()
    conn.execute(
        f"INSERT OR REPLACE INTO early_trades ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
        [row[c] for c in cols],
    )
    conn.execute("UPDATE decisions SET early_trades = ? WHERE decision_id = ?",
                 ("done" if row["status"] == "ok" else "error", row["decision_id"]))
    conn.commit()
    conn.close()


def get_early_trades(decision_id: str) -> dict | None:
    conn = _get_connection()
    row = conn.execute("SELECT * FROM early_trades WHERE decision_id = ?", (decision_id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def set_graduation_prices(price: float) -> int:
    """
    Give every ordinary SOL graduation its final curve price. A completed curve
    is zeroed on chain, so these rows were stored with no price and dropped out
    of every outcome rate. Returns how many rows were filled.
    """
    conn = _get_connection()
    cur = conn.execute(
        """UPDATE candidate_path SET price_sol_per_token = ?
           WHERE status = 'complete' AND price_sol_per_token IS NULL
             AND decision_id IN (SELECT decision_id FROM decisions
                                 WHERE curve_quote = 'SOL' AND COALESCE(curve_mayhem, 0) = 0)""",
        (price,),
    )
    n = cur.rowcount
    conn.commit()
    conn.close()
    return n


def get_path_matrix(since: str | None = None, limit: int = 20000) -> list[dict]:
    """Rows of (decision_id, checkpoint_s, status, price, complete) for analysis."""
    conn = _get_connection()
    sql = """SELECT p.decision_id, p.checkpoint_s, p.status, p.price_sol_per_token, p.complete,
                    p.v_sol_lamports, p.v_tokens_raw, p.observed_at,
                    d.decision, d.source, d.seen_at, d.mint, d.symbol, d.dev_buy_pct_of_curve,
                    d.curve_quote, d.curve_mayhem
             FROM candidate_path p JOIN decisions d ON d.decision_id = p.decision_id"""
    args: list = []
    if since:
        sql += " WHERE d.seen_at >= ?"; args.append(since)
    sql += " ORDER BY d.seen_at DESC, p.checkpoint_s LIMIT ?"
    args.append(int(limit))
    rows = conn.execute(sql, args).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def count_decisions_by(column: str = "decision", since: str | None = None) -> dict[str, int]:
    assert column in {"decision", "source", "block_reason", "result"}
    conn = _get_connection()
    sql = f"SELECT {column} AS k, COUNT(*) AS n FROM decisions"
    args: list = []
    if since:
        sql += " WHERE seen_at >= ?"; args.append(since)
    sql += f" GROUP BY {column}"
    rows = conn.execute(sql, args).fetchall()
    conn.close()
    return {str(r["k"] or ""): int(r["n"]) for r in rows}


def upsert_learned_weight(key: str, value: float, meta: str = ""):
    conn = _get_connection()
    conn.execute(
        """INSERT OR REPLACE INTO learned_weights (key, value, updated_at, meta)
           VALUES (?, ?, ?, ?)""",
        (key, float(value), datetime.utcnow().isoformat(), meta or ""),
    )
    conn.commit()
    conn.close()


def get_all_learned_weights() -> dict[str, dict]:
    conn = _get_connection()
    rows = conn.execute("SELECT * FROM learned_weights").fetchall()
    conn.close()
    out = {}
    for r in rows:
        out[r["key"]] = {
            "value": r["value"],
            "updated_at": r["updated_at"],
            "meta": r["meta"] or "",
        }
    return out


def get_learned_weight(key: str, default: float = 0.0) -> float:
    conn = _get_connection()
    row = conn.execute(
        "SELECT value FROM learned_weights WHERE key = ?", (key,)
    ).fetchone()
    conn.close()
    return float(row["value"]) if row else default


def count_sim_features() -> int:
    """How many sim-marked entry feature rows exist."""
    conn = _get_connection()
    cols = {row[1] for row in conn.execute("PRAGMA table_info(trade_features)").fetchall()}
    if "is_sim" not in cols:
        conn.close()
        return 0
    row = conn.execute(
        """SELECT COUNT(*) AS n FROM trade_features
           WHERE is_sim = 1 OR token_address LIKE 'sim_%' OR source LIKE 'sim_%'"""
    ).fetchone()
    conn.close()
    return int(row["n"] if row else 0)


def wipe_sim_trades() -> dict:
    """
    Delete simulation / paper-replay trades without touching real paper/live history.

    Matches:
      - trade_features.is_sim = 1
      - token_address prefix sim_
      - source prefix sim_
      - trades.is_sim = 1 or tx_sig / token_address sim_ markers
    """
    conn = _get_connection()
    # Soft-migrate columns if needed
    feat_cols = {row[1] for row in conn.execute("PRAGMA table_info(trade_features)").fetchall()}
    if "is_sim" not in feat_cols:
        conn.execute("ALTER TABLE trade_features ADD COLUMN is_sim INTEGER DEFAULT 0")
    trade_cols = {row[1] for row in conn.execute("PRAGMA table_info(trades)").fetchall()}
    if "is_sim" not in trade_cols:
        conn.execute("ALTER TABLE trades ADD COLUMN is_sim INTEGER DEFAULT 0")

    feat_ids = [
        int(r["id"])
        for r in conn.execute(
            """SELECT id FROM trade_features
               WHERE is_sim = 1 OR token_address LIKE 'sim_%' OR source LIKE 'sim_%'"""
        ).fetchall()
    ]

    outcomes_deleted = 0
    if feat_ids:
        placeholders = ",".join("?" * len(feat_ids))
        cur = conn.execute(
            f"DELETE FROM trade_outcomes WHERE feature_id IN ({placeholders})",
            feat_ids,
        )
        outcomes_deleted = cur.rowcount if cur.rowcount is not None else 0
        # Also delete any outcomes keyed only by sim token address
        cur2 = conn.execute(
            "DELETE FROM trade_outcomes WHERE token_address LIKE 'sim_%'"
        )
        outcomes_deleted += cur2.rowcount if cur2.rowcount is not None else 0

    cur_f = conn.execute(
        """DELETE FROM trade_features
           WHERE is_sim = 1 OR token_address LIKE 'sim_%' OR source LIKE 'sim_%'"""
    )
    features_deleted = cur_f.rowcount if cur_f.rowcount is not None else 0

    cur_t = conn.execute(
        """DELETE FROM trades
           WHERE is_sim = 1
              OR token_address LIKE 'sim_%'
              OR tx_sig LIKE 'sim_%'
              OR reason LIKE 'SIM_%'"""
    )
    trades_deleted = cur_t.rowcount if cur_t.rowcount is not None else 0

    conn.commit()
    conn.close()
    return {
        "ok": True,
        "features_deleted": int(features_deleted),
        "outcomes_deleted": int(outcomes_deleted),
        "trades_deleted": int(trades_deleted),
        "feature_ids": feat_ids,
    }

