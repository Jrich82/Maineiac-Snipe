"""
config.py — Loads all settings from .env
Every other file imports from here instead of reading .env directly.
"""

import os
from dotenv import load_dotenv

load_dotenv()

# Wallet
PRIVATE_KEY = os.getenv("PRIVATE_KEY", "")

# Network — devnet mode for safe testing
DEVNET_MODE = os.getenv("DEVNET_MODE", "false").lower() == "true"
RPC_URL = os.getenv("RPC_URL",
    "https://api.devnet.solana.com" if DEVNET_MODE
    else "https://api.mainnet-beta.solana.com"
)

# Trading
BUY_AMOUNT_SOL     = float(os.getenv("BUY_AMOUNT_SOL", "0.5"))
SLIPPAGE_PERCENT   = float(os.getenv("SLIPPAGE_PERCENT", "15"))
TAKE_PROFIT_PERCENT = float(os.getenv("TAKE_PROFIT_PERCENT", "100"))
STOP_LOSS_PERCENT  = float(os.getenv("STOP_LOSS_PERCENT", "30"))

# Filters
MIN_SCORE          = int(os.getenv("MIN_SCORE", "65"))
AUTO_SNIPE         = os.getenv("AUTO_SNIPE", "true").lower() == "true"
MAX_MARKET_CAP_USD = int(os.getenv("MAX_MARKET_CAP_USD", "50000"))
MIN_HOLDERS        = int(os.getenv("MIN_HOLDERS", "25"))

# Pump.fun WebSocket
PUMP_WS_URL = "wss://pumpportal.fun/api/data"

# Jupiter swap API (v1 — current as of 2026)
JUPITER_QUOTE_URL = "https://api.jup.ag/swap/v1/quote"
JUPITER_SWAP_URL  = "https://api.jup.ag/swap/v1/swap"

# Telegram notifications (optional — leave blank to disable)
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID   = os.getenv("TELEGRAM_CHAT_ID", "")

# SOL mint address (always the same)
SOL_MINT = "So11111111111111111111111111111111111111112"
