"""
config.py — Loads all settings from .env
Every other file imports from here instead of reading .env directly.
"""

import os
from dotenv import load_dotenv

load_dotenv()

# Wallet (optional in paper mode)
PRIVATE_KEY = os.getenv("PRIVATE_KEY", "")

# Solana RPC (use a Helius/QuickNode endpoint; the public one is rate-limited)
RPC_URL = os.getenv("RPC_URL", "https://api.mainnet-beta.solana.com")


def redact_url(url: str) -> str:
    """
    Scheme and host only — safe to print, log, or write to a file.

    RPC providers carry the API key in the URL: Helius and Alchemy put it in the
    query string, QuickNode in the path. So neither the query nor the path can
    be shown, and httpx puts the whole URL into the message that
    `raise_for_status()` raises, which is how a 401 or 429 ends up in
    events.jsonl and GET /logs.
    """
    from urllib.parse import urlparse
    try:
        u = urlparse(url)
        if not u.hostname:
            return "<malformed RPC_URL>"
        host = u.hostname + (f":{u.port}" if u.port else "")
        return f"{u.scheme}://{host}" if u.scheme else host
    except Exception:
        return "<unparseable RPC_URL>"

# Paper trading (default ON — no real funds at risk)
PAPER_MODE = os.getenv("PAPER_MODE", "true").lower() == "true"
PAPER_STARTING_SOL = float(os.getenv("PAPER_STARTING_SOL", "10"))
CONFIRM_LIVE = os.getenv("CONFIRM_LIVE", "")


def is_live_trading() -> bool:
    """
    Live trading requires BOTH:
      PAPER_MODE=false
      CONFIRM_LIVE=YES
    Anything else stays in paper mode (safe default).
    """
    return (not PAPER_MODE) and CONFIRM_LIVE.strip().upper() == "YES"


def is_paper_mode() -> bool:
    """True unless dual live confirmation is set."""
    return not is_live_trading()


# Trading
BUY_AMOUNT_SOL     = float(os.getenv("BUY_AMOUNT_SOL", "0.5"))
SLIPPAGE_PERCENT   = float(os.getenv("SLIPPAGE_PERCENT", "15"))
TAKE_PROFIT_PERCENT = float(os.getenv("TAKE_PROFIT_PERCENT", "100"))
STOP_LOSS_PERCENT  = float(os.getenv("STOP_LOSS_PERCENT", "30"))

# Filters
MIN_SCORE          = int(os.getenv("MIN_SCORE", "65"))
AUTO_SNIPE         = os.getenv("AUTO_SNIPE", "true").lower() == "true"
MAX_MARKET_CAP_USD = int(os.getenv("MAX_MARKET_CAP_USD", "50000"))  # legacy, used only when a source gives USD
MAX_MARKET_CAP_SOL = float(os.getenv("MAX_MARKET_CAP_SOL", "300"))  # PumpPortal reports marketCapSol; no USD conversion
MIN_HOLDERS        = int(os.getenv("MIN_HOLDERS", "25"))

# Pump.fun WebSocket
PUMP_WS_URL = "wss://pumpportal.fun/api/data"

# Jupiter swap API. /swap/v1 is marked unmaintained by Jupiter and keyless
# requests are throttled to 0.5 req/s. Set JUPITER_API_KEY (free tier at
# portal.jup.ag) and, if you move to Swap V2, override the two URLs.
JUPITER_QUOTE_URL = os.getenv("JUPITER_QUOTE_URL", "https://api.jup.ag/swap/v1/quote")
JUPITER_SWAP_URL  = os.getenv("JUPITER_SWAP_URL", "https://api.jup.ag/swap/v1/swap")
JUPITER_API_KEY   = os.getenv("JUPITER_API_KEY", "").strip()


def jupiter_headers() -> dict:
    """Headers for every Jupiter call: x-api-key when configured."""
    return {"x-api-key": JUPITER_API_KEY} if JUPITER_API_KEY else {}


# Copy trading is non-functional (see README Status) and stays off unless
# explicitly enabled. The /wallets endpoints still work for bookkeeping.
COPY_TRADING_ENABLED = os.getenv("COPY_TRADING_ENABLED", "false").lower() == "true"

# Telegram notifications (optional — leave blank to disable)
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID   = os.getenv("TELEGRAM_CHAT_ID", "")

# SOL mint address (always the same)
SOL_MINT = "So11111111111111111111111111111111111111112"

# Maineiac Alpha signal source (optional discovery feed)
# Alpha runs as a separate service (default http://127.0.0.1:3005).
# When enabled, Snipe polls /new-tokens, /trending, /feed for Solana mints.
ALPHA_ENABLED = os.getenv("ALPHA_ENABLED", "false").lower() == "true"
ALPHA_BASE_URL = os.getenv("ALPHA_BASE_URL", "http://127.0.0.1:3005").rstrip("/")
ALPHA_POLL_SECONDS = int(os.getenv("ALPHA_POLL_SECONDS", "30"))
ALPHA_MIN_SCORE = float(os.getenv("ALPHA_MIN_SCORE", "2.0"))  # alpha scale 1-10; 6.0 was too high for live alpha (~1-2.5)
# Multiplier: alpha_score * boost is added to filter score (0-100)
ALPHA_SCORE_BOOST = float(os.getenv("ALPHA_SCORE_BOOST", "5"))


# Continuous learning from trade history (stdlib stats — no ML deps)
LEARNING_ENABLED = os.getenv("LEARNING_ENABLED", "true").lower() == "true"
LEARNING_MIN_TRADES = int(os.getenv("LEARNING_MIN_TRADES", "10"))
LEARNING_WINDOW = int(os.getenv("LEARNING_WINDOW", "100"))  # last N closed trades
LEARNING_WINDOW_DAYS = int(os.getenv("LEARNING_WINDOW_DAYS", "30"))  # or last N days (whichever filters more)
# Soft score adjustment clamp (filter-score points added/subtracted by source)
LEARNING_MAX_SOFT_ADJUST = float(os.getenv("LEARNING_MAX_SOFT_ADJUST", "8"))
# Optional: softly nudge runtime effective MIN_SCORE / ALPHA_MIN_SCORE toward
# learner recommendations within +/- LEARNING_AUTO_APPLY_CAP. Never rewrites .env.
LEARNING_AUTO_APPLY_THRESHOLDS = os.getenv("LEARNING_AUTO_APPLY_THRESHOLDS", "false").lower() == "true"
LEARNING_AUTO_APPLY_CAP = float(os.getenv("LEARNING_AUTO_APPLY_CAP", "5"))

# Toxic source cooldown: pause auto-entries when a source's expectancy is below
# LEARNING_SOURCE_TOXIC_EXPECTANCY over >= LEARNING_SOURCE_TOXIC_MIN_TRADES in window.
# Cooldown lasts LEARNING_SOURCE_COOLDOWN_MINUTES; cleared when refreshed stats recover.
LEARNING_SOURCE_COOLDOWN_MINUTES = int(os.getenv("LEARNING_SOURCE_COOLDOWN_MINUTES", "60"))
LEARNING_SOURCE_TOXIC_EXPECTANCY = float(os.getenv("LEARNING_SOURCE_TOXIC_EXPECTANCY", "-0.05"))
LEARNING_SOURCE_TOXIC_MIN_TRADES = int(os.getenv("LEARNING_SOURCE_TOXIC_MIN_TRADES", "5"))
# Per-wallet copy-trade soft adjustments (filter-score points)
LEARNING_WALLET_MIN_TRADES = int(os.getenv("LEARNING_WALLET_MIN_TRADES", "3"))
LEARNING_MAX_WALLET_SOFT_ADJUST = float(os.getenv("LEARNING_MAX_WALLET_SOFT_ADJUST", str(os.getenv("LEARNING_MAX_SOFT_ADJUST", "8"))))

# Paper replay / simulation harness (seed learning before live hours)
SIM_REPLAY_TRADES = int(os.getenv("SIM_REPLAY_TRADES", "20"))
SIM_SEED = int(os.getenv("SIM_SEED", "42"))
SIM_REPLAY_BUY_SOL = float(os.getenv("SIM_REPLAY_BUY_SOL", str(os.getenv("BUY_AMOUNT_SOL", "0.5"))))
SIM_FIXTURE_PATH = os.getenv("SIM_FIXTURE_PATH", "fixtures/sim_fixtures.json")

# Learning-aware risk governor (tighten risk on drawdown / losing streaks)
RISK_GOVERNOR_ENABLED = os.getenv("RISK_GOVERNOR_ENABLED", "true").lower() == "true"
RISK_MAX_DRAWDOWN_SOL = float(os.getenv("RISK_MAX_DRAWDOWN_SOL", "1.0"))
RISK_LOSS_STREAK = int(os.getenv("RISK_LOSS_STREAK", "3"))
RISK_COOLDOWN_MINUTES = int(os.getenv("RISK_COOLDOWN_MINUTES", "30"))
RISK_SIZE_MULTIPLIER_FLOOR = float(os.getenv("RISK_SIZE_MULTIPLIER_FLOOR", "0.25"))
RISK_MAX_OPEN_POSITIONS = int(os.getenv("RISK_MAX_OPEN_POSITIONS", "5"))
RISK_STRESSED_MAX_OPEN = int(os.getenv("RISK_STRESSED_MAX_OPEN", "1"))

# Hard loss limits — enforced in sniper.execute_snipe for every entry path
# (auto, alpha, copy, manual) before the paper/live branch. These cannot be
# disabled: a missing, zero, or negative value falls back to the default.
def _positive_float(name: str, default: float) -> float:
    raw = os.getenv(name, "")
    try:
        val = float(raw) if raw.strip() else default
    except ValueError:
        val = default
    if val <= 0:
        print(f"[CONFIG] {name}={raw!r} is not a positive number; using default {default}")
        val = default
    return val

MAX_POSITION_SOL       = _positive_float("MAX_POSITION_SOL", 1.0)   # per single buy
MAX_TOTAL_EXPOSURE_SOL = _positive_float("MAX_TOTAL_EXPOSURE_SOL", 2.0)  # sum of open positions + new buy
MAX_DAILY_LOSS_SOL     = _positive_float("MAX_DAILY_LOSS_SOL", 1.0)  # realized loss per UTC day

# API security. Token is required on every mutating request. Leave blank to
# have the server generate one into data/api_token on first run.
API_TOKEN = os.getenv("API_TOKEN", "").strip()
API_ALLOWED_HOSTS = [
    h.strip().lower() for h in os.getenv("API_ALLOWED_HOSTS", "localhost,127.0.0.1,::1").split(",") if h.strip()
]

# Journal: decision record for every candidate + forward price path from the
# bonding-curve account (see bot/journal.py). Records only; never trades.
JOURNAL_ENABLED = os.getenv("JOURNAL_ENABLED", "true").lower() == "true"
JOURNAL_DIR = os.getenv("JOURNAL_DIR", "")  # default: data/journal
# Twelve readings in the first hour. The original five (30, 60, 300, 900, 3600)
# are a subset, so older tokens and the published chart line up. By 5 minutes
# 84% of the hour's losers are already below the stop; 75% of curves see no
# trade after 15 minutes. Calls do not scale with readings: one
# getMultipleAccounts per tick covers every checkpoint due.
PATH_CHECKPOINTS_SECONDS = os.getenv("PATH_CHECKPOINTS_SECONDS", "10,20,30,45,60,120,180,300,600,900,1800,3600")
PATH_LOG_SAMPLE_RATE = float(os.getenv("PATH_LOG_SAMPLE_RATE", "1.0"))  # fraction of non-sniped candidates tracked
PATH_TICK_SECONDS = int(os.getenv("PATH_TICK_SECONDS", "5"))
PATH_GRACE_SECONDS = int(os.getenv("PATH_GRACE_SECONDS", "120"))
# A tick that reads nothing backs off exponentially from PATH_TICK_SECONDS to
# this ceiling, so a throttled or dead RPC is retried on a sane cadence rather
# than every tick. Without it a 9-hour outage cost ~33,500 rejected requests.
PATH_BACKOFF_MAX_SECONDS = int(os.getenv("PATH_BACKOFF_MAX_SECONDS", "300"))
# Open candidates considered per tick, oldest first so a launch always retires.
# Peak open count seen is 1,840; a cap below that starves the NEWEST launches of
# their early readings, which are the ones that matter.
PATH_LOG_MAX_OPEN = int(os.getenv("PATH_LOG_MAX_OPEN", "6000"))
# One log line per launch seen. Off by default: it was three quarters of bot.log.
LOG_EVERY_LAUNCH = os.getenv("LOG_EVERY_LAUNCH", "false").lower() == "true"

# bot/pools.py: a graduate's PumpSwap pool is read at these ages after
# graduation. Grace is wider than the curve's because the checkpoints are
# hours apart and a 15-second tick has nothing to gain from being strict.
POOL_CHECKPOINTS_SECONDS = os.getenv("POOL_CHECKPOINTS_SECONDS", "300,900,3600,14400,86400")
POOL_TICK_SECONDS = int(os.getenv("POOL_TICK_SECONDS", "15"))
POOL_GRACE_SECONDS = int(os.getenv("POOL_GRACE_SECONDS", "300"))
POOL_LOG_MAX_OPEN = int(os.getenv("POOL_LOG_MAX_OPEN", "2000"))

# bot/early_trades.py: which launches get their first minute of trades read
# from the chain, and how much of it. Selection: an ordinary launch at or above
# EARLY_TRADES_MIN_RATIO times its launch price at one of these checkpoints
# (0 disables). About 5% of launches qualify; each costs one signature call and
# up to EARLY_TRADES_MAX_TX transaction reads.
EARLY_TRADES_MIN_RATIO = float(os.getenv("EARLY_TRADES_MIN_RATIO", "1.5"))
EARLY_TRADES_AT_CHECKPOINTS = os.getenv("EARLY_TRADES_AT_CHECKPOINTS", "30,45,60")
EARLY_TRADES_WINDOW_SECONDS = int(os.getenv("EARLY_TRADES_WINDOW_SECONDS", "60"))
EARLY_TRADES_MAX_TX = int(os.getenv("EARLY_TRADES_MAX_TX", "120"))
EARLY_TRADES_PER_TICK = int(os.getenv("EARLY_TRADES_PER_TICK", "6"))
EARLY_TRADES_TICK_SECONDS = int(os.getenv("EARLY_TRADES_TICK_SECONDS", "15"))

# bot/protocol_watch.py: how often to re-read the pump Global config and both
# programs' upgrade records. Drift on any read the bot already makes is checked
# for free; this is only for changes that show up nowhere else.
PROTOCOL_POLL_SECONDS = int(os.getenv("PROTOCOL_POLL_SECONDS", "600"))

# Ops tasks registered by scripts/install_task.ps1.
# scripts/probe_health.py runs every 5 minutes and, while GET /health says ok,
# pings this URL (a healthchecks.io check): when the pings stop, they email you.
# Empty = the probe only writes <data dir>\probe.log.
HEALTHCHECK_PING_URL = os.getenv("HEALTHCHECK_PING_URL", "")
# scripts/backup_db.py runs nightly: backups go to BACKUP_DIR (default: the
# `backups` folder beside the data dir), keeping this many daily and weekly copies.
BACKUP_DIR = os.getenv("BACKUP_DIR", "")
BACKUP_KEEP_DAILY = int(os.getenv("BACKUP_KEEP_DAILY", "7"))
BACKUP_KEEP_WEEKLY = int(os.getenv("BACKUP_KEEP_WEEKLY", "4"))
# Trader: after this many minutes with no price for an open position, mark it
# STRANDED (logged CRITICAL + Telegram). The position is kept, not sold.
NO_PRICE_STRANDED_MINUTES = int(os.getenv("NO_PRICE_STRANDED_MINUTES", "30"))

# Loop liveness (bot/health.py). The background loops cannot crash, so a stall
# is silent; these are the budgets after which GET /health calls a loop stale.
# Each is generous next to its real cadence (trader 10s, journal 5s, and
# pump.fun launches arrive many per second).
HEALTH_SCANNER_STALE_SECONDS = int(os.getenv("HEALTH_SCANNER_STALE_SECONDS", "300"))
HEALTH_TRADER_STALE_SECONDS = int(os.getenv("HEALTH_TRADER_STALE_SECONDS", "60"))
HEALTH_JOURNAL_STALE_SECONDS = int(os.getenv("HEALTH_JOURNAL_STALE_SECONDS", "60"))
HEALTH_DEFAULT_STALE_SECONDS = int(os.getenv("HEALTH_DEFAULT_STALE_SECONDS", "900"))

# Token metadata (bot/metadata.py): open the uri each launch carries and record
# whether it declares socials. Records only; never gates a trade. Deliberately
# slow — nothing waits on it, and the gateways serving these are free public
# infrastructure.
METADATA_ENABLED = os.getenv("METADATA_ENABLED", "true").lower() == "true"
METADATA_TICK_SECONDS = int(os.getenv("METADATA_TICK_SECONDS", "30"))
METADATA_BATCH = int(os.getenv("METADATA_BATCH", "25"))
METADATA_CONCURRENCY = int(os.getenv("METADATA_CONCURRENCY", "4"))
# Two thirds of these documents live on ipfs.io, so an overall limit is not a
# limit at all. Per-host is the one that keeps us welcome.
METADATA_PER_HOST = int(os.getenv("METADATA_PER_HOST", "2"))
METADATA_HOST_DELAY_SECONDS = float(os.getenv("METADATA_HOST_DELAY_SECONDS", "0.35"))
METADATA_TIMEOUT_SECONDS = float(os.getenv("METADATA_TIMEOUT_SECONDS", "12"))
# IPFS documents are fetched from here instead of the public gateway the launch
# names (ipfs.io rate-limits half of everything). Empty = fetch the uri as given.
METADATA_IPFS_GATEWAY = os.getenv("METADATA_IPFS_GATEWAY", "https://pump.mypinata.cloud/ipfs")

# Live execution settlement (bot/settlement.py)
CONFIRM_TIMEOUT_SECONDS = float(os.getenv("CONFIRM_TIMEOUT_SECONDS", "30"))   # bounded wait per tx
CONFIRM_POLL_SECONDS = float(os.getenv("CONFIRM_POLL_SECONDS", "1.0"))
RECONCILE_GIVE_UP_MINUTES = float(os.getenv("RECONCILE_GIVE_UP_MINUTES", "10"))  # unknown sig this old = dropped

# sim_replay rows are excluded from the learner, risk governor, digest, and
# analytics unless this is true. Keep false unless you deliberately want
# synthetic outcomes to steer live thresholds.
LEARNING_INCLUDE_SIM = os.getenv("LEARNING_INCLUDE_SIM", "false").lower() == "true"

# Exit-rule sweep over journaled paths (bot/sweep.py). Curve fills use the
# pump.fun fee and a per-leg tx cost; both are assumptions, both are printed.
# 1.25% on the curve: 95 bps protocol + 30 bps creator, read from the on-chain
# FeeConfig account and confirmed at pump.fun/docs/fees. It was 100 bps until
# the 2025-09 dynamic-fee change.
PUMP_FEE_BPS = int(os.getenv("PUMP_FEE_BPS", "125"))
SWEEP_TX_COST_SOL = float(os.getenv("SWEEP_TX_COST_SOL", "0.000055"))
# A transaction that has to compete to land pays a tip as well, and the buy has
# to create a token account whose rent it does not get back here.
SWEEP_TIP_SOL = float(os.getenv("SWEEP_TIP_SOL", "0.001"))
SWEEP_TOKEN_ACCOUNT_RENT_SOL = float(os.getenv("SWEEP_TOKEN_ACCOUNT_RENT_SOL", "0.00203928"))

# Periodic Telegram learning digest (reuses TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID)
LEARNING_DIGEST_ENABLED = os.getenv("LEARNING_DIGEST_ENABLED", "true").lower() == "true"
LEARNING_DIGEST_HOURS = float(os.getenv("LEARNING_DIGEST_HOURS", "24"))  # stats window + default cadence
# Optional schedule override in minutes (0 = use LEARNING_DIGEST_HOURS)
LEARNING_DIGEST_INTERVAL_MINUTES = int(os.getenv("LEARNING_DIGEST_INTERVAL_MINUTES", "0"))




# ── KOL tracker + scorer (bot/kol_tracker.py, bot/kol_score.py) ──────────────
# Watches a curated list of KOL wallets, records every swap they make on any
# venue, then measures what a follower would actually have got: price sampled
# at fixed delays after each live buy, the follower flow in the first minute,
# and a mirror exit when the KOL sells. Measurement only: it never trades.
KOL_ENABLED = os.getenv("KOL_ENABLED", "false").lower() == "true"
# Websocket for wake-ups. Empty = derived from RPC_URL (https -> wss), which is
# right for Helius. Polling still runs as a fallback if the socket drops.
KOL_WS_URL = os.getenv("KOL_WS_URL", "")
KOL_POLL_SECONDS = int(os.getenv("KOL_POLL_SECONDS", "60"))
KOL_TICK_SECONDS = float(os.getenv("KOL_TICK_SECONDS", "1"))
# Seconds after a KOL buy at which the token's price is sampled from its tape.
KOL_CHECKPOINTS = os.getenv("KOL_CHECKPOINTS", "2,10,30,60,300,900,3600")
# A sample taken later than max(KOL_SAMPLE_GRACE_S, 10% of its offset) after it
# was due is marked missed instead of recorded at the wrong time.
KOL_SAMPLE_GRACE_S = float(os.getenv("KOL_SAMPLE_GRACE_S", "4"))
KOL_TAPE_SIGS = int(os.getenv("KOL_TAPE_SIGS", "15"))
# Follower flow: every swap of the token in this window after the KOL's buy.
KOL_FLOW_WINDOW_S = int(os.getenv("KOL_FLOW_WINDOW_S", "60"))
KOL_FLOW_MAX_TX = int(os.getenv("KOL_FLOW_MAX_TX", "300"))
KOL_BACKFILL_TX = int(os.getenv("KOL_BACKFILL_TX", "1000"))
# The copier being simulated: how late it gets in, what it pays per side, and
# how long it holds if the KOL never sells. The delay must be one of the
# checkpoints. 10s is a fast human or a Fomo tap; 2s is a decent bot.
KOL_COPY_DELAY_S = int(os.getenv("KOL_COPY_DELAY_S", "10"))
KOL_COPY_FEE_PCT = float(os.getenv("KOL_COPY_FEE_PCT", "0.5"))
KOL_COPY_SLIPPAGE_PCT = float(os.getenv("KOL_COPY_SLIPPAGE_PCT", "1.0"))
KOL_COPY_HORIZON_S = int(os.getenv("KOL_COPY_HORIZON_S", "3600"))
# Verdicts need this many complete copy samples; below it the report says so.
KOL_MIN_SAMPLES = int(os.getenv("KOL_MIN_SAMPLES", "20"))
# "Farmed" = the KOL sold within this many seconds of buying while followers
# were net buying in the flow window: they sold to the people copying them.
KOL_FARM_WINDOW_S = int(os.getenv("KOL_FARM_WINDOW_S", "300"))

# ── Arb scout (bot/arb_scout.py) — measures backrun gaps, never trades ──────
ARB_ENABLED = os.getenv("ARB_ENABLED", "false").lower() == "true"
ARB_TICK_SECONDS = float(os.getenv("ARB_TICK_SECONDS", "3"))
# Slots (~0.4s each) between a gap opening and our transaction landing. A home
# bot seeing it via websocket and sending through Jito is realistically 2-4.
ARB_OUR_LATENCY_SLOTS = int(os.getenv("ARB_OUR_LATENCY_SLOTS", "3"))
# What it costs to take a gap: Jito tip (competitive gaps bid most of their
# profit away here) plus base and priority fee.
ARB_TIP_SOL = float(os.getenv("ARB_TIP_SOL", "0.0005"))
ARB_TX_COST_SOL = float(os.getenv("ARB_TX_COST_SOL", "0.00002"))
# Pools thinner than this (SOL side) are ignored: too small to trade against.
ARB_MIN_POOL_SOL = float(os.getenv("ARB_MIN_POOL_SOL", "5"))
# Gaps that live longer than this are probably a fee tier or transfer tax the
# model does not know about, not free money. Flagged and kept out of totals.
ARB_SUSPICIOUS_S = float(os.getenv("ARB_SUSPICIOUS_S", "30"))
# Pool fees in basis points. Defaults, not read per pool: verify them.
ARB_FEE_BPS_PUMPSWAP = float(os.getenv("ARB_FEE_BPS_PUMPSWAP", "30"))
ARB_FEE_BPS_RAYDIUM_V4 = float(os.getenv("ARB_FEE_BPS_RAYDIUM_V4", "25"))
ARB_FEE_BPS_RAYDIUM_CPMM = float(os.getenv("ARB_FEE_BPS_RAYDIUM_CPMM", "25"))
