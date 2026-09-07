# MAINEIAC SNIPE — Complete User Guide

---

## WHAT'S BUILT ✅ AND WHAT'S NOT YET ⏳

### ✅ FULLY BUILT
| Feature | File | What it does |
|---|---|---|
| Pump.fun Scanner | bot/scanner.py | Watches for new token launches in real time |
| Token Safety Filter | bot/filters.py | Scores every token 0-100 before buying |
| Sniper (Buy) | bot/sniper.py | Executes buys through Jupiter swap |
| Trader (Sell) | bot/trader.py | Auto-sells at your take profit or stop loss |
| Copy Trading | bot/copier.py | Mirrors trades from wallets you choose |
| Live Dashboard | (React file) | Web UI showing tokens, positions, logs |
| API Server | api/server.py | Connects the bot to the dashboard |
| Config System | bot/config.py | All settings loaded from your .env file |
| Shared State | bot/state.py | Live data store all modules share |

| SQLite Persistence | bot/database.py | Saves trades, positions, wallets to disk — survives restarts |
| Telegram Alerts | bot/notifications.py | Real-time notifications for snipes, sells, high-score tokens |
| Learning Digest | bot/digest.py | Periodic Telegram summary of learning + risk |
| Analytics Dashboard | dashboard + API | Win rate, avg profit, best/worst trade, PnL over time |
| Improved Filters v2 | bot/filters.py | Top holder concentration, token age, deployer history checks |
| Paper Trading | bot/paper_broker.py | Simulated buys/sells, virtual SOL balance, no PRIVATE_KEY needed |
| Alpha Signals | bot/alpha_source.py | Optional poll of maineiac-alpha REST for Solana mint candidates |

### ⏳ NOT YET BUILT (Future Ideas)
| Feature | What's needed |
|---|---|
| Twitter mode | Auto-snipe tokens mentioned by selected Twitter accounts |
| AFK mode | Full automation with custom rule sets |
| Multi-chain | Support EVM chains alongside Solana |
| Multi-wallet snipe | Spread buys across wallets |
| Partial sells | Sell 50% at 2x, let rest ride |

---

## PART 1 — FIRST TIME SETUP

### Step 1: Get a Free RPC Key from Helius
The bot needs a fast connection to the Solana network.
The free public one is too slow for sniping.

1. Go to **helius.dev** in your browser
2. Click **"Get Started Free"** and sign up
3. Once logged in, you'll see a dashboard with an API key
4. Copy the URL that looks like:
   `https://mainnet.helius-rpc.com/?api-key=xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx`
5. Paste that as your `RPC_URL` in the `.env` file

### Step 2: Create a Dedicated Bot Wallet in Phantom
**Paper mode tip:** You can skip the wallet/PRIVATE_KEY while `PAPER_MODE=true` and still run the bot for practice.

⚠️ NEVER use your main wallet for the bot.
Create a fresh one just for trading.

1. Open Phantom
2. Click your account circle at the top
3. Click **"Add / Connect Wallet"**
4. Click **"Create New Wallet"**
5. Name it **"Snipe Bot"** — write down the seed phrase somewhere safe
6. Now get the private key:
   - Click the **Settings gear** (bottom right)
   - Click **"Security & Privacy"**
   - Click **"Export Private Key"**
   - Enter your Phantom password
   - Copy the key shown

7. Paste it as `PRIVATE_KEY=` in your `.env` file

### Step 3: Fill in Your .env File
Open the `.env` file in VS Code. The two required fields are:

```
PRIVATE_KEY=your_key_here
RPC_URL=https://mainnet.helius-rpc.com/?api-key=your_key
```

The rest of the settings have safe defaults — you can tune them later.

### Step 4: Fund Your Bot Wallet
Send a small amount of SOL to your new "Snipe Bot" wallet address.
Start with **1-2 SOL maximum** until you've tested everything.

You can see your bot wallet address in Phantom by switching to it.

---

## PART 2 — UNDERSTANDING YOUR SETTINGS

Open your `.env` file. Here's what every setting means:

### BUY_AMOUNT_SOL=0.5
How much SOL to spend on each snipe.
- 0.5 = spend half a SOL per trade
- Start low (0.1 to 0.5) while you're learning
- The bot will skip a trade if your wallet doesn't have enough

### SLIPPAGE_PERCENT=15
How much price movement you'll accept during the buy.
New tokens are volatile so slippage needs to be higher than normal.
- 15% is a safe default for pump.fun tokens
- Too low = your transactions will fail
- Too high = you might pay a terrible price

### TAKE_PROFIT_PERCENT=100
The bot auto-sells when you're up this much.
- 100 = sell when you've doubled your money (2x)
- 200 = sell at 3x
- 50 = sell at 1.5x
- Be realistic — most memecoins don't 10x

### STOP_LOSS_PERCENT=30
The bot auto-sells when you're down this much.
- 30 = cut the loss if you're down 30%
- This is your safety net against rugs
- Don't set this too tight or normal volatility will trigger it

### MIN_SCORE=65
Only auto-snipe tokens that score this high or better (0-100).
- Higher = safer but fewer trades
- Lower = more trades but more risk
- 65 is a balanced starting point



### ALPHA_ENABLED=false
Pull Solana candidates from **maineiac-alpha** (separate service on port 3005).
- alse = scanner + copy trade only (default)
- 	rue = also poll alpha /new-tokens, /trending, /feed
- Set ALPHA_BASE_URL if alpha is not on localhost:3005
- ALPHA_MIN_SCORE uses alpha's 1-10 scale (default **2.0**). Items below this are skipped (not mint-parse failures). The old default of 6.0 was too high for the current alpha scorer — live Solana signals often score ~1.0–2.5 and produced 0 candidates. Raise ALPHA_MIN_SCORE (e.g. 4–6) to be stricter.
- ALPHA_SCORE_BOOST multiplies alpha score into the 0–100 filter score

**Mint extraction** (ot/alpha_source.py): alpha items rarely include a top-level mint. We parse DexScreener /solana/<addr>, GeckoTerminal /solana/tokens/<mint> and /pools/<pair>, pump.fun, Birdeye, Solscan, and CA: in summaries. Token mints are preferred over pool/pair addresses; Gecko pool URLs are resolved to the base mint via DexScreener's public API. DexScreener lowercases path segments — we canonicalize casing before sniping.

Alpha never bypasses paper mode or the pause switch — candidates still use filters + honeypot checks before any buy. Poll messages include a skip breakdown (score / mint / pair / chain).

### AUTO_SNIPE=true
Whether the bot buys automatically when it finds a good token.
- true = fully automatic
- false = scanner only, you click Snipe manually in the dashboard

### MAX_MARKET_CAP_USD=50000
Skip tokens already worth more than this.
- $50,000 is still very early stage
- Tokens above this are harder to get big gains from

### MIN_HOLDERS=25
Don't snipe until this many wallets hold the token.
- Protects against single-wallet pump and dumps
- 25 is a low but reasonable floor

---

## PART 3 — HOW THE SCORING SYSTEM WORKS

Every candidate gets a score from 0 to 100, and the bot only auto-snipes above your MIN_SCORE.

**The honest version first:** the scorer only counts signals that are actually present. PumpPortal's new-token feed gives us one scorable signal, market cap in SOL. It does **not** send holder counts, taxes, or LP-lock flags, and pump.fun bonding-curve tokens have no taxes and no LP to lock anyway. So today a pump.fun token can score at most **10**, and with MIN_SCORE=65 the scanner will never auto-buy. That is intentional until the scoring is rebuilt on the data the journal is collecting (see README "Journal").

### Points (only when the data exists)
| Signal | Points |
|---|---|
| Market cap ≤ MAX_MARKET_CAP_SOL (default 300 SOL) | +10, or −10 if above |
| Holder count (no source provides this yet) | +10 / +5 / −10 for zero |
| Token age (no source provides this yet) | +10 / +5 / −15 under 5 min |
| Top holder % (no source provides this yet) | +10 / +3 / −20 over 50% |
| Deployer rug history (no source provides this yet) | +5 / −5 / −15 |
| Explicit buy/sell tax over 5% / over 10% | −25 / −30 |

### Example
A fresh pump.fun launch at 30 SOL market cap: **10/100** ❌ — below MIN_SCORE, the bot records it in the journal and does not buy.

The same token bought manually from the dashboard gets score 100 (manual snipes bypass scoring) but still goes through the hard loss limits.

---

## PART 4 — RUNNING THE BOT

**Shortcut:** `maineiac start` (or double-click `START.bat`) runs the preflight, starts the bot and the dashboard, and opens the browser. `maineiac doctor`, `maineiac status`, `maineiac summary`, `maineiac sweep`, `maineiac verify` cover the rest. See [CHEATSHEET.md](CHEATSHEET.md) for the FAQ and troubleshooting table. The manual steps below still work.

### Starting the bot
Open PowerShell as Administrator, then:

```powershell
# Navigate to your project folder
cd C:\Downloads\maineiac-snipe\maineiac-snipe

# Start the bot + API server
uvicorn api.server:app --host 127.0.0.1 --port 8000
```

You should see output like:
```
[INFO] Server starting up...
[INFO] Bot tasks running ✅
[SCANNER] Connecting to Pump.fun WebSocket...
[SCANNER] ✅ Connected. Listening for new tokens...
```

### What you'll see in the terminal
Every line is color coded in the dashboard log:
- **INFO** — general status messages
- **SNIPE** — a new token was found and flagged
- **BUY** — a purchase was executed
- **SELL** — a position was closed (TP, SL, or manual)
- **WARN** — something was skipped or failed (not always bad)

### Stopping the bot
Press **Ctrl+C** in PowerShell. All open positions stay open — they won't auto-sell when the bot is off. Make sure to close any positions you want to exit before stopping.

---

## PART 5 — COPY TRADING

Copy trading watches a wallet and automatically mirrors their buys.

### How to find good wallets to copy
1. Go to **solscan.io** or **birdeye.so**
2. Look at leaderboards for top traders
3. Check their history — consistent wins, not just one lucky trade
4. Copy wallets that trade similar size to you

### Adding a wallet via the API
While the bot is running, open a new PowerShell window and run:
```powershell
curl -X POST http://localhost:8000/wallets/watch `
  -H "Content-Type: application/json" `
  -d '{"address": "WALLET_ADDRESS_HERE"}'
```

### Copy trading settings in .env
These aren't in the .env yet but you can add them:
```
COPY_BUY_SOL=0.5        # how much to spend copying each trade
COPY_DELAY_SECONDS=0.5  # wait this long before copying (verify it's real)
```

---

## PART 6 — SAFETY & BEST PRACTICES

### Money rules
- Never put more in the bot wallet than you can afford to lose completely
- The bot enforces three hard caps on every buy: `MAX_POSITION_SOL`, `MAX_TOTAL_EXPOSURE_SOL`, `MAX_DAILY_LOSS_SOL` (see README "Hard loss limits"). Set them to your real daily pain threshold; they cannot be turned off.
- Start with 1 SOL, get comfortable, then scale up
- Take profits out of the bot wallet regularly — don't let it stack up
- Memecoins are gambling. The bot makes smarter bets, it doesn't guarantee wins.

### Security rules
- Never share your `.env` file with anyone
- Never upload your project to GitHub with the `.env` file in it
- Add `.env` to a `.gitignore` file if you ever use Git
- If your private key is ever exposed, move your funds immediately and create a new wallet

### Common mistakes to avoid
- Setting stop loss too tight (30%+ is normal volatility on memecoins)
- Setting MIN_SCORE too low chasing more trades
- Running out of SOL for gas fees (keep at least 0.1 SOL extra for fees)
- Leaving the bot running overnight without checking on it first

---

## PART 7 — TROUBLESHOOTING

### "Connection refused" when starting
Make sure you're in the right folder. Run:
```powershell
cd C:\Downloads\maineiac-snipe\maineiac-snipe
```
Then try again.

### "Could not load wallet keypair"
Your PRIVATE_KEY in `.env` is wrong or has extra spaces.
Make sure it's exactly:
```
PRIVATE_KEY=yourkeywithnospacesandnoquotes
```

### Bot connects but never snipes anything
- Your MIN_SCORE might be too high — try lowering to 50
- AUTO_SNIPE might be set to false
- The token feed is working but nothing is passing your filters

### "Insufficient funds" errors
Your bot wallet is out of SOL. Send more to it from your main wallet.

### Transactions failing
- Increase SLIPPAGE_PERCENT (try 20 or 25)
- Your RPC might be slow — make sure you're using Helius, not the public RPC

---

## PART 8 — TELEGRAM NOTIFICATIONS

Get real-time alerts on your phone when the bot snipes, sells, or spots a high-score token.

### Step 1: Create a Telegram Bot
1. Open Telegram and search for **@BotFather**
2. Send `/newbot` and follow the prompts
3. BotFather will give you a **token** like `123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11`
4. Copy that token

### Step 2: Get Your Chat ID
1. Send any message to your new bot (like "hello")
2. Open this URL in your browser (replace YOUR_TOKEN):
   `https://api.telegram.org/botYOUR_TOKEN/getUpdates`
3. Look for `"chat":{"id":12345678}` — that number is your chat ID

### Step 3: Add to Your .env
```
TELEGRAM_BOT_TOKEN=123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11
TELEGRAM_CHAT_ID=12345678
```

### What You'll Get Notified About
- ⚡ New snipes (token bought)
- 🎯 Take profit hits
- 🛑 Stop loss hits
- 🔥 High-score tokens spotted (score ≥ 85)
- 🚀 Bot started / ⏹ Bot stopped

If you leave TELEGRAM_BOT_TOKEN blank, notifications are just silently skipped — no errors.

---

## PART 9 — PERSISTENCE (DATA SAVES)

Your positions, trade history, and watched wallets now survive bot restarts!

### How It Works
- Everything is saved to a SQLite database at `data/maineiac.db`
- When you start the bot, it automatically loads your open positions and watched wallets
- Every buy/sell is recorded to trade history for analytics
- You don't need to do anything — it's automatic

### What's Saved
- **Open positions** — restored on restart so the trader can keep watching them
- **Trade history** — every buy and sell with PnL, used for analytics
- **Watched wallets** — your copy-trade wallets persist across restarts

### Analytics Dashboard
The new Analytics tab shows:
- Win rate (% of profitable trades)
- Average profit per trade
- Best and worst trade
- PnL over time (cumulative chart)
- Total trades and total PnL

---


---

## PART 9.5 — PAPER TRADING (DEFAULT)

Paper mode lets you run the full bot (scanner, snipes, TP/SL, copy trade, dashboard)
**without risking real SOL**. Trades are simulated; Jupiter quotes are used when available.

### Defaults
```
PAPER_MODE=true
PAPER_STARTING_SOL=10
CONFIRM_LIVE=
```

- `PRIVATE_KEY` is **not required** in paper mode
- Dashboard shows a **PAPER** badge plus paper balance / PnL
- Pausing the bot (`/bot/toggle` or dashboard button) blocks auto-snipes and copy buys

### Going live (intentional dual confirmation)
Only when **both** are set does the bot send real transactions:
```
PAPER_MODE=false
CONFIRM_LIVE=YES
PRIVATE_KEY=...
RPC_URL=...
```
If either is wrong/missing, the bot stays in paper mode.

### How sells behave
- **Paper:** sells update virtual balances and close the position
- **Live:** if a sell transaction fails, the position is **kept** (not dropped)

### Offline tests
```powershell
python -m unittest tests.test_paper_broker -v
```



## PART 9b — CONTINUOUS LEARNING

Maineiac-Snipe can improve filter behavior from its own trade history (paper + live).

### How it works
1. On each **open**, structured features are stored (	rade_features).
2. On each **close** (TP/SL/manual), outcomes are stored (	rade_outcomes) and weights refresh.
3. Soft **source adjustments** nudge the filter score used for auto-snipe (pump / alpha / copy / manual).
4. GET /learning exposes stats + recommended MIN_SCORE / ALPHA_MIN_SCORE — you apply those manually if you want.


### Wallet learning + toxic source cooldown
- Copy trades persist `copy_wallet` (watched wallet address) on entry features.
- GET /learning includes `per_wallet`, `wallet_adjustments`, and `source_cooldowns`.
- If a source's expectancy is below LEARNING_SOURCE_TOXIC_EXPECTANCY over LEARNING_SOURCE_TOXIC_MIN_TRADES, auto-entries from that source pause for LEARNING_SOURCE_COOLDOWN_MINUTES. Cooldown clears when refreshed stats recover.

### Limits
- Not financial advice. Small samples overfit noise.
- Cold start: until LEARNING_MIN_TRADES closed trades, adjustments stay at 0 and defaults remain.
- .env thresholds are never auto-rewritten (auto-apply only affects runtime effective gates).

### Config
`
LEARNING_ENABLED=true
LEARNING_MIN_TRADES=10
LEARNING_WINDOW=100
LEARNING_WINDOW_DAYS=30
LEARNING_MAX_SOFT_ADJUST=8
LEARNING_AUTO_APPLY_THRESHOLDS=false
LEARNING_AUTO_APPLY_CAP=5
`

### Tests
`powershell
python -m unittest tests.test_learner -v
`


## PART 9c - PAPER REPLAY SIM (SEED LEARNING)

Before live market hours, seed the learning loop with synthetic or fixture closed
trades so soft weights and GET /learning leave cold-start.

### CLI (recommended)
```powershell
# Generate 20 synthetic closed trades + refresh learner
python -m bot.sim_replay

# Custom count / seed
python -m bot.sim_replay --trades 30 --seed 7

# Load fixture candidates (fixtures/sim_fixtures.json)
python -m bot.sim_replay --fixture fixtures/sim_fixtures.json --trades 10

# Optional: pull feature-ish candidates from a running API
python -m bot.sim_replay --pull-tokens --trades 15

# Wipe ONLY sim trades (keeps real paper/live history), then refresh weights
python -m bot.sim_replay --wipe-sim
```

### Markers (idempotent wipe)
- `trade_features.is_sim = 1` and `trades.is_sim = 1`
- Token addresses prefixed with `sim_`
- Buy tx_sig / reasons use `sim_` / `SIM_ENTRY` markers

### Config (.env)
```
SIM_REPLAY_TRADES=20
SIM_SEED=42
SIM_REPLAY_BUY_SOL=0.5
SIM_FIXTURE_PATH=fixtures/sim_fixtures.json
```

### Optional API (paper-only)
```
POST /learning/sim-replay
POST /learning/sim-replay  body: {"wipe": true}
```
Returns 403 when not in PAPER_MODE.

### Tests
```powershell
python -m unittest tests.test_sim_replay -v
```

## PART 10 — WHAT WE BUILD NEXT

Here's the roadmap for what's coming:

1. **Twitter mode** — auto-snipe tokens mentioned by selected Twitter accounts (like Bloom bot)
2. **AFK mode** — full automation with custom rule sets for different market conditions
3. **Partial sells** — take 50% profit at 2x, let the rest ride
4. **Multi-chain** — support EVM chains (Ethereum, Base, etc.)
5. **Multi-wallet** — spread buys across multiple wallets for larger positions

Just say the word and we'll tackle any of these next!

## Risk governor

Optional learning-aware risk governor (`RISK_GOVERNOR_ENABLED=true` by default).
Tracks rolling drawdown from closed-trade equity and consecutive loss streaks.
On threshold breach it cuts buy size (`RISK_SIZE_MULTIPLIER_FLOOR`), reduces
max open positions (`RISK_STRESSED_MAX_OPEN`), and pauses auto-snipe for
`RISK_COOLDOWN_MINUTES`. See `GET /risk` and the Learning dashboard strip.
