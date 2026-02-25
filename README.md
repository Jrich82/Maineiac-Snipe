# 🚀 Maineiac Snipe — Solana Trading Bot

A fast, automated Solana memecoin sniper bot with real-time scanner, safety scoring, copy trading, Telegram alerts, and a sleek dashboard.

## Features

| Feature | Description |
|---|---|
| 🔍 **Pump.fun Scanner** | Real-time new token detection via WebSocket |
| 📊 **Smart Scoring** | 0-100 safety score with holder concentration, deployer history, token age |
| ⚡ **Auto Sniper** | Buys via Jupiter swap when score threshold is met |
| 🎯 **Auto TP/SL** | Take profit and stop loss watcher with auto-sell |
| 👁 **Copy Trading** | Mirror trades from wallets you choose |
| 📱 **Telegram Alerts** | Real-time notifications for snipes, sells, and high-score tokens |
| 💾 **SQLite Persistence** | Positions and trade history survive bot restarts |
| 📈 **Analytics** | Win rate, avg profit, best/worst trade, PnL over time |
| 🖥 **Live Dashboard** | React UI with auto-refresh, filters, and manual controls |

## File Structure
```
maineiac-snipe/
├── .env                  ← Your private config (NEVER share this)
├── .env.example          ← Template — copy to .env and fill in
├── requirements.txt      ← Python packages
├── bot/
│   ├── config.py         ← Loads settings from .env
│   ├── scanner.py        ← Pump.fun real-time token scanner
│   ├── filters.py        ← Token safety scoring (v2 — improved)
│   ├── sniper.py         ← Buy execution via Jupiter
│   ├── trader.py         ← Take profit / stop loss watcher
│   ├── copier.py         ← Copy trading engine
│   ├── state.py          ← Shared state with SQLite persistence
│   ├── database.py       ← SQLite storage for trades, positions, wallets
│   └── notifications.py  ← Telegram notification system
├── api/
│   └── server.py         ← FastAPI server (REST API + background tasks)
├── dashboard/
│   └── src/
│       ├── App.jsx       ← Main dashboard UI (Scanner, Positions, Analytics, Copy, Log)
│       └── api.js        ← API client for dashboard ↔ backend
└── data/
    └── maineiac.db       ← SQLite database (auto-created, gitignored)
```

---

## Quick Start

### 1. Configure your .env
```powershell
copy .env.example .env
# Edit .env with your PRIVATE_KEY and RPC_URL
```

### 2. Install Python packages
```powershell
pip install -r requirements.txt
```

### 3. Run the bot + API
```powershell
uvicorn api.server:app --reload --port 8000
```

### 4. Run the dashboard (separate terminal)
```powershell
cd dashboard
npm install
npm run dev
```
Open http://localhost:5173

---

## Telegram Notifications (Optional)

1. Message **@BotFather** on Telegram → `/newbot` → copy the token
2. Message your new bot (send it "hello")
3. Visit `https://api.telegram.org/bot<YOUR_TOKEN>/getUpdates` to find your `chat_id`
4. Add to your `.env`:
```
TELEGRAM_BOT_TOKEN=123456:ABC-DEF...
TELEGRAM_CHAT_ID=12345678
```

You'll get alerts for: new snipes, TP/SL sells, high-score token sightings, bot start/stop.

---

## Scoring System (v2)

| Signal | Points | Why |
|---|---|---|
| LP Locked | +30 | Can't pull liquidity |
| 0% buy tax | +15 | Not a honeypot |
| 0% sell tax | +15 | You can actually sell |
| Enough holders | +10 | Not one person pumping |
| Market cap OK | +10 | Not already pumped |
| Token age >10m | +10 | Survived initial dump window |
| Top holder <20% | +10 | No whale domination |
| Clean deployer | +5 | No rug history |
| High taxes | -25 | Classic rugpull sign |
| Honeypot risk | -30 | Can't sell |
| Very new (<5m) | -15 | Too early, high risk |
| Top holder >50% | -20 | Whale can dump |
| Sketchy deployer | -15 | Serial rugger |

---

## API Endpoints

| Method | Path | Description |
|---|---|---|
| GET | `/status` | Bot status and session stats |
| GET | `/tokens` | Live token feed |
| GET | `/positions` | Open positions |
| GET | `/logs` | Activity log |
| GET | `/analytics` | Win rate, PnL, best/worst trade |
| GET | `/trades` | Trade history |
| GET | `/wallets` | Watched wallets |
| POST | `/bot/toggle` | Pause/resume bot |
| POST | `/snipe` | Manual snipe |
| POST | `/positions/{addr}/close` | Close a position |
| POST | `/wallets/watch` | Add copy-trade wallet |
| DELETE | `/wallets/{addr}` | Remove wallet |

---

## ⚠️ Safety
- Start with 0.1-0.5 SOL while testing
- Use DEVNET_MODE=true for dry runs
- Never share your `.env` file
- Memecoins are extremely high risk — only risk what you can lose
