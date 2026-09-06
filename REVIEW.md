# Maineiac-Snipe: Multi-Agent Review

Reviewed at commit `cc1876b` (2026-09-06). Read-only review; no code was modified.
Full per-agent outputs live in `review/agents/`.

---

## Phase 1: Orientation (reviewer, solo)

### 1.1 What is actually in the repo

| Area | Files | Lines | Notes |
|---|---|---|---|
| Trading core | `bot/scanner.py`, `bot/filters.py`, `bot/sniper.py`, `bot/trader.py`, `bot/copier.py` | 936 | The only code that can move money. **Zero tests.** |
| Mode / gate | `bot/config.py`, `bot/paper_broker.py` | 447 | `PAPER_MODE` + `CONFIRM_LIVE=YES` dual gate; `DEVNET_MODE` is a dry-run stub, not a devnet client |
| Persistence | `bot/database.py`, `bot/state.py` | 976 | SQLite (WAL) at `data/maineiac.db`; one connection opened and closed per call |
| Learning stack | `bot/learner.py`, `bot/risk_governor.py`, `bot/sim_replay.py`, `bot/digest.py` | 2,087 | Added Sep 5–6 2026 across 6 PRs. 40% of the Python. |
| Signals | `bot/alpha_source.py` | 726 | Polls a separate `maineiac-alpha` REST service and parses mints out of DexScreener / Gecko URLs |
| API | `api/server.py` | 346 | FastAPI; spawns 5–6 asyncio tasks in lifespan; no auth |
| Dashboard | `dashboard/src/App.jsx`, `api.js` | 1,060 | React 18 + Vite; 6 tabs (scanner, positions, analytics, learning, copy, log). No config tab. |
| Tests | `tests/*.py` | 1,625 | 73 tests, all pass offline in 1.7s (`python -m unittest discover -s tests`) |
| Docs | `README.md`, `GUIDE.md`, `.env.example` | 915 | Written for a Windows user; `START.bat` launches uvicorn with `--reload` |

**Git history:** 22 commits. Two on 2026-02-25 (initial build + SQLite/Telegram/analytics). Twenty on 2026-09-05/06: ten feature PRs merged in ~36 hours (paper mode, alpha signals, learning v1/v2, per-wallet learning, sim replay, risk governor, Telegram digest). Nothing touched `scanner.py`, `filters.py`, `trader.py`, or `copier.py` core logic since February beyond wiring learner/governor hooks into them.

**Dependencies:** `solana`, `solders`, `fastapi`, `uvicorn`, `websockets`, `httpx`, `aiohttp`, `anchorpy`, `python-dotenv`, `base58`. `aiohttp` and `anchorpy` are never imported. No lockfile, no pinned versions (all `>=`). No CI, no `.github/`.

### 1.2 Divergence from the handoff architecture

| Handoff said | Reality |
|---|---|
| `bot/rpc.py` with Jito bundle support | Does not exist. RPC is `solana.rpc.async_api.AsyncClient(RPC_URL)` created inline per trade in `sniper.py:167` and `trader.py:413`. No Jito, no priority-fee estimation, fixed `prioritizationFeeLamports: 50000`. |
| `bot/devnet.py` simulated scanner | Does not exist. `DEVNET_MODE=true` just short-circuits `execute_snipe` into a fake position (`sniper.py:94-116`). |
| `bot/wallet_tracker.py` | Does not exist. `copier.py` does its own `logsSubscribe` over the RPC WebSocket. |
| `bot/telegram.py` | Renamed `bot/notifications.py`. Plus `bot/digest.py` for periodic summaries. |
| `NETWORK` env var | Replaced by `PAPER_MODE` / `CONFIRM_LIVE` / `DEVNET_MODE`. Paper is the default and the gate is sound. |
| Partial/full close in trader | `sell_position(pct=...)` exists but nothing calls it with `pct != 100`. GUIDE lists "Partial sells" as not built. |
| 5-tab dashboard incl. config | 6 tabs, no config tab. All config is `.env` at process start; nothing is hot-reloadable. |
| Not in handoff | `paper_broker.py`, `alpha_source.py`, `learner.py`, `risk_governor.py`, `sim_replay.py`, `digest.py`, `database.py` |

### 1.3 End-to-end trace: token appears → filter → snipe → track → exit

Every step below is a place the path can fail **silently** (no log, or a log that reads as normal).

**Step 1: PumpPortal WebSocket (`scanner.py:36-47`)**
Connects to `wss://pumpportal.fun/api/data`, sends `subscribeNewToken`. Reconnects after 3s/5s on drop; no backoff, no ping, no subscription re-send check, no message-rate tracking. If PumpPortal silently stops sending (stale connection), the bot logs nothing forever.

**Step 2: Field mapping (`scanner.py:69-83`)**
The token dict reads `holderCount`, `lpLocked`, `buyTax`, `sellTax` from the message. PumpPortal's `newToken` payload (per its public docs) carries `signature, mint, traderPublicKey, txType, initialBuy, solAmount, bondingCurveKey, vTokensInBondingCurve, vSolInBondingCurve, marketCapSol, name, symbol, uri, pool`. **None of the four safety fields exist in the feed.** They default to `0 / False / 0 / 0` on every message. *(Agents 1 and 2: verify this against current PumpPortal docs.)*
Also: `market_cap = marketCapSol * 150` hardcodes SOL at $150 (`scanner.py:73`). `curve_pct` is set to `vTokensInBondingCurve`, a raw token count (~1e9), not a percentage (`scanner.py:78`), and that mislabeled value is persisted as a learning feature.

**Step 3: Scoring (`filters.py:172-289`)**
With the fields above, every pump.fun token scores identically: `0 (LP) + 15 (0% buy tax) + 15 (0% sell tax) + 0 (holders) + 10 (MC ≤ $50k) − 10 (zero holders) = 30`. Age, top-holder, and deployer branches never run because `created_at`, `top_holder_pct`, `deployer_token_count` are never populated by any source. **`MIN_SCORE=65` is unreachable from the pump.fun path. The scanner has never auto-sniped and cannot.** Learned source adjustments are capped at ±8 (`learner.py:682-703`), so they cannot bridge 30 → 65 either.
The "0% tax" bonus (+30 combined) is awarded for the *absence of data*, and pump.fun bonding-curve tokens have no tax mechanism anyway. `is_honeypot()` (`filters.py:292-308`) is therefore always `False` for every source.

**Step 3b: Alpha path (`alpha_source.py:395-450, 605-660`)**
Alpha items are converted with `market_cap: 0, holders: 0, lp_locked: False, buy_tax: 0, sell_tax: 0`, so `score_token` yields `15 + 15 − 10 = 20` (no MC bonus because MC is 0), plus `alpha_score × ALPHA_SCORE_BOOST(5)`. README says live alpha scores are "~1.0–2.5", so total ≈ 25–33. Auto-snipe from alpha requires alpha_score ≥ 9.0 at default settings. Effectively dead too.

**Step 3c: Copy path (`copier.py:510-588`)**
`handle_wallet_tx` reads `value["accountKeys"][0]` to identify the wallet. Solana `logsNotification` results contain `{signature, err, logs}` only; there is no `accountKeys`. `wallet` is always `None` → early return at `copier.py:530`. Separately, `extract_token_from_logs` searches program logs for the literal string `outputMint`, which does not appear in Jupiter or Raydium program logs. **The copier cannot fire.** If it ever did, it assigns a hardcoded score of 70 (`copier.py:564`), bypasses every filter, matches the watched wallet's *sells* as well as buys (`"Instruction: Swap"`), and buys `COPY_BUY_SOL = 0.5` SOL each time (`copier.py:464`, not configurable despite GUIDE Part 5 saying it is).

**Net effect of steps 2–3c:** at defaults, the only two ways this bot ever opens a position are (a) the dashboard/API manual snipe, which hardcodes `score: 100` (`server.py:194`) and skips filters, and (b) the alpha path if someone raises `ALPHA_SCORE_BOOST` or lowers `MIN_SCORE` far enough. Any paper history in Jon's `data/maineiac.db` came from one of those or from `sim_replay`.

**Step 4: Buy execution (`sniper.py:45-211`)**
- Dedup is an in-memory set (`_sniped`, `sniper.py:27`). Cleared on restart; not checked against `state._positions`. Two sources sniping the same mint concurrently both pass the check (`:53`) before either reaches `_sniped.add` (`:199`) because there are awaits in between.
- Live: Jupiter quote → Jupiter swap → sign → `send_raw_transaction(skip_preflight=True, max_retries=3)` (`:167-172`). **There is no confirmation step.** The signature is recorded and a position is created with `tokens_out` copied from the *quote*, not from the chain. If the tx drops, is front-run past slippage, or lands with a different fill, the position is wrong or fictional.
- Jupiter endpoints are `https://api.jup.ag/swap/v1/*` with no API key header (`config.py:58-59`). *(Agent 1: verify whether `api.jup.ag` still serves unauthenticated requests in Sept 2026; if not, every quote 401s, paper falls back to a fake fill and live snipes fail with a one-line WARN.)*
- Paper: if Jupiter has no route yet (normal for a seconds-old bonding-curve token), `_fallback_buy_tokens` invents a fill of 1e6 tokens/SOL (`paper_broker.py:148-150`) and logs it at INFO. That fake entry price then gets compared to real Jupiter quotes by the trader, so paper TP/SL outcomes on fresh tokens are noise.

**Step 5: Position tracking (`trader.py:238-290`)**
- 10-second poll. Price = Jupiter quote for `1_000_000` raw units → `outAmount / 1e9 / 1e6` = SOL per raw unit (`trader.py:307-308`).
- **Units mismatch on live buys.** `sniper.py:174` sets `entry_price = (buy_sol * 1e9) / out_amount` = *lamports* per raw unit. Trader compares that to *SOL* per raw unit. Ratio is 1e9. Worked example: buy 0.5 SOL → 1e12 raw tokens. Entry stored = 5e-4. First trader tick: 1e6 raw quotes to ~500 lamports → current = 5e-13. `pnl_pct = −100.0%` → `STOP_LOSS` fires on the first 10-second tick of every live position, selling at up to 15% slippage. Paper (`paper_broker.py:46-50`) and devnet paths use SOL/raw consistently, so this bug is invisible in every mode Jon has run. **Every live trade is a guaranteed round-trip loss.**
- If the quote fails (rug → no route, Jupiter 4xx/5xx, timeout), `get_token_price` returns `None` and `check_position` returns silently (`trader.py:268-270`). **A rugged token never triggers stop-loss; it just stops logging.** Nothing distinguishes "no price for 10s" from "no price for 3 days".
- `asyncio.gather(..., return_exceptions=True)` (`trader.py:251`) discards any exception raised inside `check_position`/`sell_position` without logging.

**Step 6: Exit (`trader.py:315-445`)**
- Live sell records `pnl_sol = amount_sol * (pnl_pct / 100)` from the *quoted* pnl (`:420`), not from SOL actually received. Combined with the units bug, every live exit is recorded as a −100% loss of the full stake, and that number flows into `state.record_trade`, `trade_outcomes`, the learner, the equity curve, and the risk governor.
- No lock around sell. `run_trader` and `POST /positions/{addr}/close` can both call `sell_position` on the same position. In paper mode this double-credits SOL; in live mode the second sell either fails (fine) or double-sells if the first was partial.
- Position is removed only after a successful send (good), but "successful send" here means "RPC accepted the bytes", not "landed".

**Step 7: Restart**
Positions and wallets reload from SQLite (`state.py:152`, `:169`). `_sniped` does not, so a held token can be bought again. Positions table lacks `source`/`copy_wallet`/feature columns, so restored positions lose them (learner exit matching still works via `find_open_feature`).

### 1.4 Supervision, observability, caps

- Background tasks are `asyncio.create_task(...)` with no stored reference and no done-callback (`server.py:53-66`). Each loop has a broad `except Exception` so they rarely die, but if one does, nothing notices, and `GET /status` still reports `active: true`.
- Every WebSocket message triggers 4–6 synchronous SQLite round-trips on the event loop (`get_source_adjustment`, `get_effective_min_score`, `is_source_on_cooldown`, `risk_governor.evaluate()` which pulls up to 300 joined rows and sorts them in Python). Each opens and closes its own connection. Fine at 1 msg/s; a burst will stall the scanner, trader, and API together.
- Logs are a 200-line in-memory deque plus `print`. No file log, no structured fields, no correlation between a scanner decision and a later sell.
- **Loss caps:** none that are hard. `trades_today` never resets. There is no daily loss limit, no max total exposure in SOL, no max position size validation on `POST /snipe` (`amount_sol` is any float). The risk governor (`risk_governor.py`) is the only brake: after 3 consecutive losses or 1.0 SOL drawdown it cuts size to 25% and pauses *auto* entries for 30 minutes. It does not block manual snipes, is driven by the (corrupted, see above) recorded PnL, and is disabled by one env var.

### 1.5 Security surface (first pass; Agent 2 goes deeper)

- API has no authentication. CORS allows `localhost:5173/3000` only, but `POST /positions/{address}/close` and `POST /learning/sim-replay` take no JSON body, so a plain HTML form on any website Jon visits can trigger them cross-origin (no preflight for form posts). `/snipe` and `/bot/toggle` require JSON so preflight protects them today.
- uvicorn binds `127.0.0.1` by default; `START.bat` and every doc use `--reload`, which spawns a file-watcher and re-imports the module (re-running `state.py` init and paper account load) on any edit.
- `PRIVATE_KEY` is a raw base58 secret in `.env`, loaded on every buy/sell (`sniper.py:30-42`). `.gitignore` covers `.env`, `*.key`, `data/`. Nothing logs the key. GUIDE tells the user to export their Phantom private key, which is the expected pattern but worth flagging.

### 1.6 Top 3 files where money is at risk

1. **`bot/sniper.py`**: signs and broadcasts without confirmation; originates the 1e9 entry-price units bug; in-memory dedup with a race window; fixed tiny priority fee.
2. **`bot/trader.py`**: consumes the units bug and turns it into an instant stop-loss on every live position; silently holds through rugs when no route exists; records fictional PnL that feeds every downstream "learning" system.
3. **`api/server.py`**: unauthenticated endpoints that buy, sell, and pause; manual snipe hardcodes score 100 and accepts any `amount_sol`; owns task supervision that does not supervise.

Honorable mention: `bot/copier.py`. It is dead today, but if the two parsing bugs were "fixed" without adding filters, it would blind-buy 0.5 SOL on every swap (including sells) of every watched wallet.

### 1.7 Can this lose real money right now?

**Yes.** Set `PAPER_MODE=false`, `CONFIRM_LIVE=YES`, a funded `PRIVATE_KEY`, and click Snipe in the dashboard (no confirmation dialog, `App.jsx:609`). The bot will spend `BUY_AMOUNT_SOL` (default 0.5), then stop-loss it within 10 seconds because of the units bug, paying slippage both ways. Repeat as fast as the button is clicked. The risk governor pauses only auto entries. There is no hard cap on total loss.

---
