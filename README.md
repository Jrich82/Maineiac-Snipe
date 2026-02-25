# 🚀 Maineiac Snipe — Solana Trading Bot

## File Structure
```
maineiac-snipe/
├── .env                  ← Your private config (wallet key, RPC, settings)
├── requirements.txt      ← Python packages list
├── bot/
│   ├── config.py         ← Loads settings from .env
│   ├── scanner.py        ← Pump.fun real-time token scanner
│   ├── filters.py        ← Token safety scoring (0-100)
│   ├── sniper.py         ← Buy execution via Jupiter
│   ├── trader.py         ← Take profit / stop loss watcher
│   ├── copier.py         ← Copy trading engine
│   └── state.py          ← Shared live data store
└── api/
    └── server.py         ← FastAPI server (connects bot to dashboard)
```

---

## Setup

### 1. Fill in your .env file
Open `.env` and fill in:
- `PRIVATE_KEY` — your Solana wallet private key (from Phantom → Settings → Export Private Key)
- `RPC_URL` — get a free key from https://helius.dev (much faster than public RPC)
- Adjust `BUY_AMOUNT_SOL`, `TAKE_PROFIT_PERCENT`, `STOP_LOSS_PERCENT` to your liking

⚠️ NEVER share your .env file or commit it to GitHub

### 2. Install Python packages
```powershell
pip install -r requirements.txt
```

### 3. Run the bot + API server
```powershell
uvicorn api.server:app --reload --port 8000
```

### 4. Run the dashboard (separate PowerShell window)
```powershell
cd dashboard
npm install
npm run dev
```
Then open http://localhost:5173 in your browser.

---

## Getting a Free RPC Key (Required)
The public Solana RPC is too slow for sniping. Get a free key:
1. Go to https://helius.dev
2. Sign up for free
3. Copy your RPC URL
4. Paste it as `RPC_URL` in your .env

---

## ⚠️ Safety Reminders
- Start with small amounts (0.1-0.5 SOL) while testing
- The bot has real money on the line — test on devnet first
- Never put in more than you can afford to lose
- Memecoins are extremely high risk
