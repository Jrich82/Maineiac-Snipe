# 🚀 Maineiac Snipe — Solana Trading Bot

A Solana memecoin trading bot with a pump.fun scanner, paper trading, hard loss caps, an on-chain-confirmed live path, a decision journal, and a React dashboard. It is also the subject of a five-agent code review whose findings and fixes are tracked in [`REVIEW.md`](REVIEW.md).

New here, or picking this up after a break? Start with [`HANDOFF.md`](HANDOFF.md).

## Status

Honest state of the repo as of 2026-09-22 (`main` at `601b91e`). Read this before the feature table below.

**Works, and is covered by offline tests (279 tests, run in GitHub Actions on every push)**

- Paper trading with the dual live gate (`PAPER_MODE=false` **and** `CONFIRM_LIVE=YES` are both required for real funds). Paper refuses to buy or sell when Jupiter has no route instead of inventing a fill.
- Hard loss caps on every buy from every source: per-buy, total exposure, and daily realized loss. They cannot be disabled by env.
- API request gate: Host allow-list, JSON-only mutations, bearer token on every POST/DELETE. The form-post CSRF and DNS-rebinding paths found in the review are closed.
- Journal: one `decisions` row per candidate seen (bought or not) with the raw PumpPortal fields, plus the bonding-curve price at twelve checkpoints from +10s to +1h for every tracked candidate. `maineiac summary` gives the base rate any entry rule must beat; `--by <field>` splits outcomes by socials, dev buy share, market cap, `creator_nth`, and more.
- Live execution lifecycle `pending → sent → open`: the position row is written before the broadcast, confirmed via `getSignatureStatuses`, filled from the transaction's balance changes, and a reconciler finishes anything left in flight. Sells follow the same path. Exactly one seller can claim a position; a position is sold only in the mode it was opened in; the dedup set survives restarts.
- Persistence, learner, risk governor, Telegram digest, alpha URL parsing, and analytics, with sim-replay rows excluded from all of them unless `LEARNING_INCLUDE_SIM=true`.
- The bonding-curve decoder has been checked against live accounts (`python scripts/verify_curve_decode.py`, or `maineiac verify`). Doing so corrected three things that had been assumed: the ordinary curve is 125 bytes, the pump fee is 1.25% (not 1%), and curves quoted in assets other than SOL must not have their reserves read as SOL. Mayhem-mode and non-SOL curves are now split out rather than averaged in.
- Loop liveness: the scanner, trader, and journal loops each record a heartbeat, and `GET /health` reports how long ago, against a per-loop budget. It answers **503** once one is stale, so `curl -fsS` or an uptime monitor catches a stall with no glue. `maineiac status` prints the same verdict. The loops are written so they cannot crash, which means a stall would otherwise be completely silent — a socket that stays open but stops delivering looks exactly like a quiet market.

- Token metadata (`bot/metadata.py`): opens the `uri` every launch already carries and records what it claims about itself, including socials. Rate-limit aware; 429s are treated as transient and avoided rather than retried blindly.
- Graduation tracking (`bot/pools.py`): a token that fills its curve migrates to a PumpSwap pool and the curve account is wiped, so the journal would otherwise lose sight of it at exactly the wrong moment. Pool derivation was verified on-chain 2026-09-12; reserves are read at fixed ages after graduation into `graduation_path`.
- First-minute buyers (`bot/early_trades.py`): for launches that look interesting at 30–60s, reads the curve's own transactions and parses pump's `TradeEvent` (discriminator verified on-chain 2026-09-10) for distinct wallets, same-slot bundling, single-wallet concentration, and when the creator first sold.
- Protocol drift watch (`bot/protocol_watch.py`): checks curve account shape, reserve offsets, and feed integrity on every read the bot already makes, plus a ten-minute poll of the accounts a protocol change must touch. Three unannounced pump.fun changes landed in one week; this is how the next one gets noticed in hours rather than days. It never changes what the bot does.

**Fixed in PR #11 (previously would have lost money)**

- Live entry price was stored in lamports per raw unit while the trader priced in SOL per raw unit; every live position read −100% on its first tick and stop-lossed at full slippage. Now one formula for all modes, plus a first-tick sanity guard.
- `solana-py` 0.40 moved `TxOpts`, so a fresh install could not send any live transaction. Live sends now use plain JSON-RPC.
- Concurrent stop-loss and dashboard Close could sell the same position twice and double-book PnL.
- The paper broker's fallback fill (1e6 tokens/SOL when no route) produced deterministic −100% outcomes that fed the learner.
- Two money-moving endpoints were reachable by a cross-origin form post; `POST /snipe` accepted any amount.

**Known not working or unverified. Do not rely on these.**

- **Pump.fun auto-snipe cannot fire, by design for now.** The scorer is fail-closed: it awards nothing for fields the feed does not send, and PumpPortal's `newToken` payload provides only market cap, so a pump.fun token scores at most 10 against `MIN_SCORE=65`. Rebuilding scoring on fields that exist (`initialBuy` share of curve, creator history, `vSolInBondingCurve`, socials in metadata) is pending the journal data.
- **Copy trading is off by default and cannot fire if enabled.** The copier reads `accountKeys` from a `logsNotification` that does not carry it and looks for `outputMint` in program logs where it does not appear. If those two parses were fixed without a per-wallet budget it would blind-buy 0.5 SOL on every swap, sells included, of a watched wallet. It is not started unless `COPY_TRADING_ENABLED=true`.
- **Alpha auto-snipe is unreachable at default thresholds** (alpha candidates score about 20 plus `alpha_score × 5`).
- **The live path has not been run against mainnet.** Every live-path test runs against fakes. Test it with a tiny amount first.
- Jupiter's keyless tier is throttled to 0.5 requests/second and `/swap/v1` is marked unmaintained. `JUPITER_API_KEY` is now sent when set, 429s are logged instead of swallowed, and the endpoint URLs can be overridden for Swap V2. Open positions still on their bonding curve are priced from the curve account, not Jupiter, so the throttle no longer affects stop-losses on fresh tokens; graduated tokens still use Jupiter.
- Learner recommendations, per-wallet adjustments, and hour/day-of-week buckets fit noise at their current sample floors; treat `GET /learning` as descriptive, not prescriptive.

**Recommended way to run it today:** paper mode with `AUTO_SNIPE=false`, collecting journal data. Nothing auto-buys in this configuration; the bot is a measurement instrument first.

**The curve-phase strategy has been decided against, on the data.** 405,000 journaled launches say the 90th percentile outcome one hour after launch is break-even (1.000x), with 1.1% reaching what the default take-profit needs and 10.7% reaching what the stop-loss needs — losers outnumber winners ten to one, at every checkpoint. Do not rebuild scoring to make the scanner buy launches; the fail-closed scorer is now a correct answer rather than a placeholder. The full verdict, arithmetic and caveats are in [`REVIEW.md`](REVIEW.md) §4. What remains open is post-graduation (`pools.py`) and first-minute buyer structure (`early_trades.py`).

### What the journal has shown so far

Two structures worth knowing before reading any other number, both from live data rather than assumption:

- **Nine launches in ten end an hour at or below where they started.** The 90th percentile outcome is 1.000x and the median is 0.990x. The median launch sits at *exactly* 1.0x for its first three minutes, which on a bonding curve means nobody traded it at all: the dominant outcome is silence, not a rug and not a moon.
- **Price at 30 seconds is a real signal and a useless filter.** 77% of tokens that go on to graduate are already at 1.5x thirty seconds after launch — mixed with roughly seven times as many that reach 1.5x and then collapse. Price alone cannot separate them, which is why `early_trades.py` exists: the candidate discriminator is *who* was buying, not how fast it moved.
- **The tail is after graduation, not on the curve.** The first two graduates followed into their PumpSwap pools were at 5.9x and 104x their graduation price. If that holds with sample size, an exit that closes at graduation is closing exactly where the payoff starts.

Neither is a strategy yet. Both are reasons the original design — snipe the launch, take profit at 2x on the curve — was aimed at the wrong part of the distribution.

## Features

| Feature | Description |
|---|---|
| 📄 **Paper Trading** | Simulated buys/sells with Jupiter quotes — default ON, no PRIVATE_KEY needed |
| **Confirmed Execution** | Live buys/sells are confirmed on-chain and filled from the transaction, with a reconciler for anything left in flight |
| 🔍 **Pump.fun Scanner** | Real-time new token detection via WebSocket |
| 📊 **Scoring** | 0-100 score. **Currently fed no real safety data from pump.fun** (see Status); every pump.fun token scores at most 10 against `MIN_SCORE=65` |
| ⚡ **Auto Sniper** | Buys via Jupiter swap when score ≥ `MIN_SCORE`. **Cannot trigger from pump.fun at defaults** (see Status); manual and alpha paths work |
| 🎯 **Auto TP/SL** | Take profit and stop loss watcher with auto-sell |
| 👁 **Copy Trading** | **Off by default and non-functional** (parsing bugs, see Status). `COPY_TRADING_ENABLED=false` |
| 📱 **Telegram Alerts** | Real-time notifications for snipes, sells, and high-score tokens |
| 💾 **SQLite Persistence** | Positions and trade history survive bot restarts |
| 📈 **Analytics** | Win rate, avg profit, best/worst trade, PnL over time |
| **Continuous Learning** | Soft source score boosts from closed-trade outcomes + /learning recommendations (descriptive at current sample sizes) |
| **Hard Loss Limits** | Per-buy, total exposure, and daily loss caps on every entry path; cannot be disabled |
| **Curve Pricing** | Positions on the bonding curve are priced from the curve account (one RPC read, no Jupiter rate limit) |
| **Journal** | Every candidate seen, bought or not, plus its forward price path from the bonding curve |
| **API Gate** | Host allow-list, JSON-only mutations, bearer token on every POST/DELETE |
| **Paper Replay Sim** | Synthetic closed trades as test fixtures (`python -m bot.sim_replay`). Excluded from learning unless `LEARNING_INCLUDE_SIM=true` |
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
│   ├── alpha_source.py   ← Optional maineiac-alpha REST poller
│   ├── filters.py        ← Token safety scoring (v2 — improved)
│   ├── sniper.py         ← Buy execution via Jupiter (paper or live)
│   ├── paper_broker.py   ← Simulated broker for PAPER_MODE
│   ├── trader.py         ← Take profit / stop loss watcher
│   ├── copier.py         ← Copy trading engine
│   ├── state.py          ← Shared state with SQLite persistence
│   ├── learner.py        ← Continuous learning from trade history
│   ├── sim_replay.py     ← Paper replay harness to seed learning
│   ├── database.py       ← SQLite storage for trades, positions, wallets, decisions
│   ├── limits.py         ← Hard loss caps (per-buy, exposure, daily loss)
│   ├── journal.py        ← Decision record + forward price path + summary CLI
│   ├── sweep.py          ← Exit-rule sweep over journaled paths (curve-math fills)
│   ├── cli.py            ← The `maineiac` command (start, doctor, status, ...)
│   ├── settlement.py     ← Live tx send / confirm / fill readback / reconciler
│   ├── risk_governor.py  ← Drawdown / loss-streak brake on auto entries
│   ├── digest.py         ← Periodic Telegram learning digest
│   ├── health.py         ← Loop heartbeats behind GET /health (503 when stale)
│   ├── metadata.py       ← Fetch what each launch says about itself (socials)
│   ├── pools.py          ← Follow graduates into their PumpSwap pool
│   ├── early_trades.py   ← Who bought in the first minute, read from the chain
│   ├── protocol_watch.py ← Notice pump.fun changing under us
│   ├── console.py        ← Keep emoji log lines alive on a redirected Windows stdout
│   └── notifications.py  ← Telegram notification system
├── api/
│   ├── server.py         ← FastAPI server (REST API + background tasks)
│   └── security.py       ← Request gate (host, JSON-only, bearer token)
├── scripts/
│   ├── verify_curve_decode.py ← one-command live check of the bonding-curve decoder
│   ├── export_viz.py     ← snapshot the journal for a published chart
│   ├── probe_health.py   ← watchdog: poll /health, alert on edges only
│   ├── setup_telegram.py ← finish alert setup without pasting a token
│   ├── backup_db.py      ← back up the journal database
│   ├── install_task.ps1  ← Windows: run the bot from a logon task
│   └── backfill_*.py     ← one-off backfills (curve kind, graduation price)
├── tests/                ← offline tests (run: python -m unittest discover -s tests)
├── review/agents/        ← Five panel reports behind REVIEW.md
├── .github/workflows/    ← CI: runs the test suite on every push
├── maineiac.bat / .sh    ← shortcut: start | doctor | status | summary | sweep | verify | telegram | restart
├── START.bat             ← double-click: preflight + API + dashboard + browser
├── CHEATSHEET.md         ← commands, FAQ, troubleshooting
├── fixtures/
│   └── sim_fixtures.json ← Optional paper-replay candidate fixtures
├── dashboard/
│   └── src/
│       ├── App.jsx       ← Main dashboard UI (Scanner, Positions, Analytics, Copy, Log)
│       └── api.js        ← API client for dashboard ↔ backend
└── data/
    └── maineiac.db       ← SQLite database (auto-created, gitignored)
```

---

## Quick Start

One command does everything. Windows: `maineiac <command>` (or double-click `START.bat`). macOS/Linux: `./maineiac.sh <command>`. Full command list, FAQ, and troubleshooting: **[CHEATSHEET.md](CHEATSHEET.md)**.

> **In PowerShell, prefix it with `.\`** — `.\maineiac status`. PowerShell will not run a program from the current folder otherwise, and reports *"maineiac is not recognized"* even though the file is there. `python -m bot.cli <command>` always works.

```powershell
pip install -r requirements.txt
copy .env.example .env             # paper mode by default; nothing to edit to start
cd dashboard && npm install && cd ..
maineiac doctor                    # preflight: fix any FAIL line
maineiac start                     # bot API + dashboard + browser; Ctrl+C stops both
```

Then: `maineiac status` (what is it doing), `maineiac summary` (journal base rate), `maineiac sweep` (exit-rule table), `maineiac verify` (check the curve decoder on day one).

Manual equivalents, if you prefer them:

```powershell
uvicorn api.server:app --host 127.0.0.1 --port 8000     # bot API
cd dashboard && npm run dev                              # dashboard → http://localhost:5173
```

### Seed learning (paper replay)
```powershell
python -m bot.sim_replay --trades 20
python -m bot.sim_replay --wipe-sim
```
See GUIDE.md PART 9c for fixtures, API, and config (`SIM_REPLAY_TRADES`, `SIM_SEED`).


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

## Scoring (fail-closed)

Only signals actually present on a candidate contribute. A missing field is unknown and scores nothing. PumpPortal's `newToken` payload provides exactly one scorable signal today, so a pump.fun token can score at most 10 and **auto-snipe cannot fire from the scanner at `MIN_SCORE=65`**. That is deliberate until scoring is rebuilt on journal data (creator buy share, creator history, `vSolInBondingCurve`, socials).

| Signal | Points | Provided by |
|---|---|---|
| Market cap ≤ `MAX_MARKET_CAP_SOL` (300 SOL) | +10 / −10 above | PumpPortal (`marketCapSol`) |
| Holder count | +10 / +5 / −10 (zero) | nothing yet |
| Token age | +10 / +5 / −15 (<5 min) | nothing yet |
| Top holder % | +10 / +3 / −20 (>50%) | nothing yet |
| Deployer rug history | +5 / −5 / −15 | nothing yet |
| Explicit buy/sell tax > 5% / > 10% | −25 / −30 | nothing yet (pump.fun tokens have no tax mechanism) |

Removed: the +30 for "0% taxes" and +30 for "LP locked" that were awarded for fields the feed never sent. Pump.fun bonding-curve tokens have no LP to lock, and post-migration pump.fun burns the LP, so the flag never discriminated.

---

## Alpha Signals (Optional)

Enable ALPHA_ENABLED=true to poll **maineiac-alpha** (ALPHA_BASE_URL, default http://127.0.0.1:3005) for Solana candidates.

- Mints are extracted from DexScreener / GeckoTerminal / pump.fun / Birdeye / Solscan URLs (token mint preferred over pool pair; pairs resolved when needed).
- ALPHA_MIN_SCORE (default **2.0** on alpha's 1-10 scale) gates candidates — paper mode and filters are unchanged. The previous default of 6.0 was too high for the current alpha scorer (live Solana signals often score ~1.0–2.5), which yielded 0 candidates; raise it (e.g. 4–6) to be stricter.
- See GUIDE.md for env details and skip-reason poll messages.

## API Endpoints

| Method | Path | Description |
|---|---|---|
| GET | `/status` | Bot status and session stats |
| GET | `/health` | Loop liveness; **503** once a loop has stalled |
| GET | `/alpha` | Alpha poll stats (if enabled) |
| GET | `/limits` | Hard loss caps and current headroom |
| GET | `/decisions` | Journal: every candidate seen, decision, raw PumpPortal fields |
| GET | `/decisions/{id}` | One decision plus its forward price path |
| GET | `/journal/summary` | Base rate: price(t)/price(0) distribution per checkpoint |
| GET | `/tokens` | Live token feed |
| GET | `/positions` | Open positions |
| GET | `/logs` | Activity log |
| GET | `/analytics` | Win rate, PnL, best/worst trade |
| GET | `/trades` | Trade history |
| GET | `/wallets` | Watched wallets |
| POST | `/bot/toggle` | Pause/resume bot (token required) |
| POST | `/snipe` | Manual snipe |
| POST | `/positions/{addr}/close` | Close a position |
| POST | `/wallets/watch` | Add copy-trade wallet |
| DELETE | `/wallets/{addr}` | Remove wallet |

---


---

## Paper Trading (Default)

Paper mode is **ON by default**. The bot simulates buys/sells using Jupiter quotes
(with a fallback price if quotes are unavailable). No transactions are signed or sent.
`PRIVATE_KEY` is optional in paper mode.

### Run paper mode
```powershell
# .env should have (defaults if missing):
# PAPER_MODE=true
# PAPER_STARTING_SOL=10
# CONFIRM_LIVE=

uvicorn api.server:app --host 127.0.0.1 --port 8000
```

### Enable live trading (dual confirmation required)
```
PAPER_MODE=false
CONFIRM_LIVE=YES
PRIVATE_KEY=your_real_key
```
Both `PAPER_MODE=false` **and** `CONFIRM_LIVE=YES` are required. Anything else stays paper.

### Tests
```powershell
python -m unittest tests.test_paper_broker -v
```



## Maineiac Alpha Signals (Optional)

Maineiac Snipe can poll **maineiac-alpha** (REST on port 3005) as an extra
discovery/priority source alongside the pump.fun WebSocket scanner.

### How it works
1. Alpha aggregates DexScreener / GeckoTerminal / etc. and exposes `/new-tokens`, `/trending`, `/feed`.
2. With `ALPHA_ENABLED=true`, Snipe polls those endpoints every `ALPHA_POLL_SECONDS`.
3. Solana mints are extracted from DexScreener (and similar) URLs.
4. Candidates go through the existing safety filters + an alpha score boost, then the normal auto-snipe path (still respects `state.active` and paper/live mode).

### Enable
```powershell
# 1) Start maineiac-alpha (separate repo) so http://127.0.0.1:3005/health is OK
# 2) In Maineiac-Snipe .env:
ALPHA_ENABLED=true
ALPHA_BASE_URL=http://127.0.0.1:3005
ALPHA_POLL_SECONDS=30
ALPHA_MIN_SCORE=2.0
ALPHA_SCORE_BOOST=5

# 3) Restart Snipe (paper mode stays default)
uvicorn api.server:app --host 127.0.0.1 --port 8000
```

### Status
- `GET /alpha` — last poll time, candidate counts, errors
- `GET /status` — includes an `alpha` object with the same stats

### Tests
```powershell
python -m unittest tests.test_alpha_source -v
```

## Journal: the instrument

The bot records **every candidate it sees, bought or not**, so any entry or exit rule can be evaluated against the real base rate without trading it.

- `decisions` table: one row per candidate at the moment it is scored, with the raw PumpPortal `newToken` fields (`traderPublicKey`, `initialBuy`, `solAmount`, `vSolInBondingCurve`, `vTokensInBondingCurve`, `bondingCurveKey`, `uri`, ...), the score arithmetic and gate, the decision (`SNIPE`, `SKIP_BELOW_GATE`, `SKIP_AUTO_OFF`, `SKIP_PAUSED`, `SKIP_COOLDOWN`, `SKIP_GOVERNOR`), and the result of any snipe attempt. A `decision_id` is carried into the position, `trade_features`, and every later event.
- `candidate_path` table: the bonding-curve reserves and price at `PATH_CHECKPOINTS_SECONDS` (twelve checkpoints by default: 10, 20, 30, 45, 60, 120, 180, 300, 600, 900, 1800, 3600 seconds) for every tracked candidate, read directly from the curve account with one `getMultipleAccounts` call per tick. Checkpoint 0 is the WebSocket message itself.
- `graduation_path` table: for tokens that complete their curve, the PumpSwap pool's reserves at fixed ages after migration, so the journal does not stop at the moment the curve is wiped.
- `early_trades` table: one row per selected launch with first-minute buyer counts, same-slot (bundled) buys, single-wallet concentration, and creator sell timing.
- `data/journal/events.jsonl`: append-only event stream (`candidate`, `snipe_result`, `sell`, `sell_failed`, `stranded`) keyed by `decision_id`. This is the 2am record.
- An open position with no price for `NO_PRICE_STRANDED_MINUTES` is marked **STRANDED** (CRITICAL log, Telegram, persisted). It is kept, not sold, but it is no longer an invisible hold.

Recommended first run: two to four weeks in paper mode with `AUTO_SNIPE=false`, then:

```powershell
python -m bot.journal --summary            # base rate per checkpoint
python -m bot.journal --summary --hours 24
python -m bot.journal --export paths.csv   # for your own analysis
```

`GET /journal/summary` shows, per checkpoint, the fraction of launches that reached 1.5x, 2x, 2.35x or fell to 0.824x, 0.5x, 0.2x of the launch price, plus how many curves completed (graduated) or disappeared. 2.35x and 0.824x are what the default TP/SL actually require after the 15% slippage haircut on both legs.

### Exit-rule sweep

Once the journal has a few hundred paths, sweep exit rules over them instead of guessing:

```powershell
python -m bot.sweep                       # default grid: TP × SL × trailing × time-stop × partial, ranked by median then p10
python -m bot.sweep --size 0.5 --hours 72
python -m bot.sweep --export sweep.csv
```

Entry is simulated at the first checkpoint after the launch message (+30s by default) with the bonding curve's own constant-product math, so price impact for your size and the pump.fun fee are real rather than a flat haircut. A checkpoint whose curve account has vanished counts as a total loss. Rules are only evaluated at checkpoints, so the numbers are a lower bound on how often TP and SL would trigger, not a tick-level backtest. Every assumption is printed with the table. Use it to answer one question: is there any exit rule whose **median** trade is positive at the observed base rate? If not, no entry filter fixes that.

### Verify the curve decoder (once, on a machine with RPC access)

```powershell
python scripts/verify_curve_decode.py            # newest pump.fun candidate in the journal
python scripts/verify_curve_decode.py --mint <mint>
```

Derives the bonding-curve PDA from the mint, compares it to the key PumpPortal reported, decodes the live account, and prints reserves, price, and market cap next to PumpPortal's `marketCapSol`. Both curve pricing in the trader and every journal checkpoint depend on this decoder, and it could not be checked against a live account from the review sandbox.

## Live execution: pending → sent → open

Live buys and sells no longer trust the quote. The position row is written as `pending` **before** the transaction is broadcast, updated to `sent` with the signature, and only becomes `open` after `getSignatureStatuses` reports confirmation; the real token amount and SOL spent are then read from the transaction's pre/post balances (`fill_source: chain`), falling back to the quote if the transaction cannot be fetched. Sells follow the same path (`closing_sent`), and realized PnL comes from the SOL the wallet actually received. Anything left mid-flight by a timeout, crash, or restart is finished by a reconciler that runs on every trader tick and at startup.

Other execution guarantees added at the same time:

- Exactly one seller can claim a position. The trader's stop-loss and the dashboard's Close button can no longer both sell it.
- A position is sold only in the mode it was opened in. If you switch `PAPER_MODE` with positions open, the bot pauses auto-trading at startup and says so.
- The dedup set survives restarts and is claimed before the first network call, so two sources cannot both buy the same mint.
- Paper mode refuses to buy or sell when Jupiter has no route instead of inventing a fill.
- Sim-replay rows are excluded from the learner, risk governor, digest, and analytics unless `LEARNING_INCLUDE_SIM=true`.
- Every trading-core file now has offline tests, and they run in GitHub Actions on every push.

## Hard loss limits and API token

Three caps are enforced on **every** buy, from every source, in paper and live mode, before the order is placed. They are separate from the learning-driven risk governor and cannot be switched off (a zero, negative, or missing value falls back to the default):

| Variable | Default | Meaning |
|---|---|---|
| `MAX_POSITION_SOL` | 1.0 | Largest single buy. `POST /snipe` rejects a larger `amount_sol` with 400. |
| `MAX_TOTAL_EXPOSURE_SOL` | 2.0 | Open positions (same mode) plus the new buy may not exceed this. |
| `MAX_DAILY_LOSS_SOL` | 1.0 | Once realized SELL PnL for the UTC day reaches this loss, no buys until 00:00 UTC. Persisted in the trades table, so a restart does not reset it. |

`GET /limits` shows the caps and remaining headroom. A blocked buy is logged as `WARN ... blocked by hard limits: <reason>`.

The API is local-only and every `POST`/`DELETE` requires `Authorization: Bearer <API_TOKEN>` plus `Content-Type: application/json`. Set `API_TOKEN` in `.env`, or leave it blank and the server generates one into `data/api_token` on first start. The dashboard dev proxy (`dashboard/vite.config.js`) reads the token from either place and injects it, so the browser never holds it. Requests whose `Host` is not in `API_ALLOWED_HOSTS` are refused. Manual Snipe and Close buttons ask for confirmation, and say so when the bot is in live mode.

## ⚠️ Safety
- Start with 0.1-0.5 SOL while testing
- Keep `MAX_TOTAL_EXPOSURE_SOL` and `MAX_DAILY_LOSS_SOL` at or below what you are prepared to lose in a day
- Keep PAPER_MODE=true until you are ready for real funds
- Live requires PAPER_MODE=false AND CONFIRM_LIVE=YES
- Never share your `.env` file
- Memecoins are extremely high risk — only risk what you can lose

---

## Continuous Learning (v2)

The bot records **entry features** (source, copy_wallet, scores, MC, liquidity, holders, taxes, LP lock, size, hour_utc, day_of_week, paper/live) when a position opens, and **outcomes** (PnL, hold time, exit reason) when it closes. A lightweight learner (`bot/learner.py`) aggregates win rate / expectancy by source, score bucket, hour, and day-of-week.

### What it changes
- **Soft score boosts/penalties by source** (capped, default ±8 filter points) applied at scoring time in the scanner / alpha path
- **Per-wallet copy learning** — win rate / expectancy by `copy_wallet`; soft score nudge on copy snipes
- **Toxic source cooldown** — pause auto-entries from sources with expectancy below threshold for `LEARNING_SOURCE_COOLDOWN_MINUTES` (clears on recovery)
- **Recommendations** for MIN_SCORE / ALPHA_MIN_SCORE via GET /learning — advisory only, **never rewrites .env**

### What it does NOT do
- Not financial advice; needs adequate sample size (LEARNING_MIN_TRADES, default 10)
- No heavy ML deps (stdlib + SQLite only)
- Does not touch Maineiac-Trader or the dual live gate

### Enable / knobs
`
LEARNING_ENABLED=true
LEARNING_MIN_TRADES=10
LEARNING_WINDOW=100
LEARNING_WINDOW_DAYS=30
LEARNING_MAX_SOFT_ADJUST=8
LEARNING_AUTO_APPLY_THRESHOLDS=false
LEARNING_AUTO_APPLY_CAP=5
LEARNING_SOURCE_COOLDOWN_MINUTES=60
LEARNING_SOURCE_TOXIC_EXPECTANCY=-0.05
LEARNING_SOURCE_TOXIC_MIN_TRADES=5
LEARNING_WALLET_MIN_TRADES=3
LEARNING_MAX_WALLET_SOFT_ADJUST=8
`

### API
- GET /learning or GET /stats/learning — summary, per-source / per_wallet stats, source_cooldowns, weights, recommendations
- POST /learning/refresh — force recompute

### Offline tests
`powershell
python -m unittest tests.test_learner -v
`

## Risk governor

Learning-aware risk controls that tighten exposure when the equity curve
drawdown or a consecutive loss streak crosses configured thresholds.

When triggered (defaults):
- Buy size multiplier drops to `RISK_SIZE_MULTIPLIER_FLOOR` (default `0.25`)
- Effective max open positions drops to `RISK_STRESSED_MAX_OPEN` (default `1`)
- Auto-snipe / auto-copy pauses until `RISK_COOLDOWN_MINUTES` elapses
- Recovery (drawdown & streak below thresholds **and** cooldown cleared) restores normal limits

Inspect state via `GET /risk` or the `risk_governor` field on `GET /learning`.
The Learning tab shows a brief governor strip (DD, streak, size, max open, cooldown).

Does **not** bypass the dual live gate (`PAPER_MODE=false` + `CONFIRM_LIVE=YES`).
Does **not** rewrite `.env`.


## Learning digest (Telegram)

Periodic compact Telegram summary of learning + risk state (reuses `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID`).

Includes: paper equity / PnL, trades closed in window + win rate, top source adjustments / cooldowns, risk governor (normal vs stressed), and advisory thresholds.

### Knobs
```
LEARNING_DIGEST_ENABLED=true
LEARNING_DIGEST_HOURS=24
LEARNING_DIGEST_INTERVAL_MINUTES=0
```
When `INTERVAL_MINUTES` is `0`, cadence = `HOURS`. Skips send (logs once) if Telegram is not configured.

### API
- `POST /learning/digest` — manual trigger (builds message even if Telegram unset; `sent=false`)

Scheduled via asyncio in API lifespan — does not block trading tasks.

### Offline tests
```
python -m unittest tests.test_digest -v
```
