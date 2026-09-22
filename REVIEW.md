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
| `bot/rpc.py` with Jito bundle support | Does not exist. RPC is `solana.rpc.async_api.AsyncClient(RPC_URL)` created inline per trade in `sniper.py:167` and `trader.py:202`. No Jito, no priority-fee estimation, fixed `prioritizationFeeLamports: 50000`. |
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
Connects to `wss://pumpportal.fun/api/data`, sends `subscribeNewToken`. Reconnects after 3s/5s on drop; no backoff, no application-level staleness check, no message-rate tracking (the `websockets` library does ping every 20s, so a dead TCP socket is detected; a live-but-silent feed is not). If PumpPortal silently stops sending (stale connection), the bot logs nothing forever.

**Step 2: Field mapping (`scanner.py:69-83`)**
The token dict reads `holderCount`, `lpLocked`, `buyTax`, `sellTax` from the message. PumpPortal's `newToken` payload (per its public docs) carries `signature, mint, traderPublicKey, txType, initialBuy, solAmount, bondingCurveKey, vTokensInBondingCurve, vSolInBondingCurve, marketCapSol, name, symbol, uri, pool`. **None of the four safety fields exist in the feed.** They default to `0 / False / 0 / 0` on every message. *(Agents 1 and 2: verify this against current PumpPortal docs.)*
Also: `market_cap = marketCapSol * 150` hardcodes SOL at $150 (`scanner.py:73`). `curve_pct` is set to `vTokensInBondingCurve`, a raw token count (~1e9), not a percentage (`scanner.py:78`), and that mislabeled value is persisted as a learning feature.

**Step 3: Scoring (`filters.py:29-146`)**
With the fields above, every pump.fun token scores identically: `0 (LP) + 15 (0% buy tax) + 15 (0% sell tax) + 0 (holders) + 10 (MC ≤ $50k) − 10 (zero holders) = 30`. Age, top-holder, and deployer branches never run because `created_at`, `top_holder_pct`, `deployer_token_count` are never populated by any source. **`MIN_SCORE=65` is unreachable from the pump.fun path. The scanner has never auto-sniped and cannot.** Learned source adjustments are capped at ±8 (`learner.py:682-703`), so they cannot bridge 30 → 65 either.
The "0% tax" bonus (+30 combined) is awarded for the *absence of data*, and pump.fun bonding-curve tokens have no tax mechanism anyway. `is_honeypot()` (`filters.py:149-165`) is therefore always `False` for every source.

**Step 3b: Alpha path (`alpha_source.py:395-450, 605-660`)**
Alpha items are converted with `market_cap: 0, holders: 0, lp_locked: False, buy_tax: 0, sell_tax: 0`, so `score_token` yields `15 + 15 − 10 = 20` (no MC bonus because MC is 0), plus `alpha_score × ALPHA_SCORE_BOOST(5)`. README says live alpha scores are "~1.0–2.5", so total ≈ 25–33. Auto-snipe from alpha requires alpha_score ≥ 9.0 at default settings. Effectively dead too.

**Step 3c: Copy path (`copier.py:65-143`)**
`handle_wallet_tx` reads `value["accountKeys"][0]` to identify the wallet. Solana `logsNotification` results contain `{signature, err, logs}` only; there is no `accountKeys`. `wallet` is always `None` → early return at `copier.py:85`. Separately, `extract_token_from_logs` searches program logs for the literal string `outputMint`, which does not appear in Jupiter or Raydium program logs. **The copier cannot fire.** If it ever did, it assigns a hardcoded score of 70 (`copier.py:119`), bypasses every filter, matches the watched wallet's *sells* as well as buys (`"Instruction: Swap"`), and buys `COPY_BUY_SOL = 0.5` SOL each time (`copier.py:19`, not configurable despite GUIDE Part 5 saying it is).

**Net effect of steps 2–3c:** at defaults, the only two ways this bot ever opens a position are (a) the dashboard/API manual snipe, which hardcodes `score: 100` (`server.py:194`) and skips filters, and (b) the alpha path if someone raises `ALPHA_SCORE_BOOST` or lowers `MIN_SCORE` far enough. Any paper history in Jon's `data/maineiac.db` came from one of those or from `sim_replay`.

**Step 4: Buy execution (`sniper.py:45-211`)**
- Dedup is an in-memory set (`_sniped`, `sniper.py:27`). Cleared on restart; not checked against `state._positions`. Two sources sniping the same mint concurrently both pass the check (`:53`) before either reaches `_sniped.add` (`:199`) because there are awaits in between.
- Live: Jupiter quote → Jupiter swap → sign → `send_raw_transaction(skip_preflight=True, max_retries=3)` (`:167-172`). **There is no confirmation step.** The signature is recorded and a position is created with `tokens_out` copied from the *quote*, not from the chain. If the tx drops, is front-run past slippage, or lands with a different fill, the position is wrong or fictional.
- Jupiter endpoints are `https://api.jup.ag/swap/v1/*` with no API key header (`config.py:58-59`). *(Panel verified: `api.jup.ag` serves keyless requests but throttles them to 0.5 requests/second over a 60s sliding window and returns 429 beyond that; `/swap/v1` is marked unmaintained by Jupiter. Five open positions polled every 10s consume the entire keyless budget, and every 429 surfaces as "Network error" on buys or a silent `None` on price polls. See `review/agents/01-latency.md` F1.)*
- Paper: if Jupiter has no route yet (normal for a seconds-old bonding-curve token), `_fallback_buy_tokens` invents a fill of 1e6 tokens/SOL (`paper_broker.py:148-150`) and logs it at INFO. That fake entry price then gets compared to real Jupiter quotes by the trader, so paper TP/SL outcomes on fresh tokens are noise.

**Step 5: Position tracking (`trader.py:27-79`)**
- 10-second poll. Price = Jupiter quote for `1_000_000` raw units → `outAmount / 1e9 / 1e6` = SOL per raw unit (`trader.py:96-97`).
- **Units mismatch on live buys.** `sniper.py:174` sets `entry_price = (buy_sol * 1e9) / out_amount` = *lamports* per raw unit. Trader compares that to *SOL* per raw unit. Ratio is 1e9. Worked example: buy 0.5 SOL → 1e12 raw tokens. Entry stored = 5e-4. First trader tick: 1e6 raw quotes to ~500 lamports → current = 5e-13. `pnl_pct = −100.0%` → `STOP_LOSS` fires on the first 10-second tick of every live position, selling at up to 15% slippage. Paper (`paper_broker.py:46-50`) and devnet paths use SOL/raw consistently, so this bug is invisible in every mode Jon has run. **Every live trade is a guaranteed round-trip loss.**
- If the quote fails (rug → no route, Jupiter 4xx/5xx, timeout), `get_token_price` returns `None` and `check_position` returns silently (`trader.py:57-59`). **A rugged token never triggers stop-loss; it just stops logging.** (Panel correction: the paper fallback fill in step 4 is not "noise" either. Its entry price is ~1e8× off the real per-raw-unit price, so the first tick after Jupiter indexes the mint reads −100% and stop-losses the full paper stake. See `review/agents/03-quant.md` F10.) Nothing distinguishes "no price for 10s" from "no price for 3 days".
- `asyncio.gather(..., return_exceptions=True)` (`trader.py:40`) discards any exception raised inside `check_position`/`sell_position` without logging.

**Step 6: Exit (`trader.py:104-234`)**
- Live sell records `pnl_sol = amount_sol * (pnl_pct / 100)` from the *quoted* pnl (`:209`), not from SOL actually received. Combined with the units bug, every live exit is recorded as a −100% loss of the full stake, and that number flows into `state.record_trade`, `trade_outcomes`, the learner, the equity curve, and the risk governor.
- No lock around sell. `run_trader` and `POST /positions/{addr}/close` can both call `sell_position` on the same position. In paper mode this double-credits SOL; in live mode the second sell either fails (fine) or double-sells if the first was partial.
- Position is removed only after a successful send (good), but "successful send" here means "RPC accepted the bytes", not "landed".

**Step 7: Restart**
Positions and wallets reload from SQLite (`state.py:29`, `:46`). `_sniped` does not, so a held token can be bought again. Positions table lacks `source`/`copy_wallet`/feature columns, so restored positions lose them (learner exit matching still works via `find_open_feature`).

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

## Phase 2: Panel

Five agents ran in parallel, each with the Phase 1 notes and only its own brief. Full reports:

| Agent | Report | Findings | Verdict in one line |
|---|---|---|---|
| 1. Solana latency engineer | `review/agents/01-latency.md` | 2 critical, 4 high, 3 medium, 1 idea | Architecturally 3–5 slots behind; Jupiter `/swap/v1` keyless tier is saturated by the bot's own polling |
| 2. Adversarial auditor | `review/agents/02-adversarial.md` | 2 critical, 4 high, 3 medium, 1 idea | Nothing between the wallet and the market is load-bearing except the paper/live gate |
| 3. Quant / risk | `review/agents/03-quant.md` | 3 critical, 4 high, 3 medium | Negative-EV as designed, and the bot has no instrument that could ever show otherwise |
| 4. Systems reliability | `review/agents/04-reliability.md` | 2 critical, 3 high, 4 medium, 1 idea | Loops cannot die; every failure is a silent stall or silent corruption |
| 5. Contrarian / product | `review/agents/05-contrarian.md` | 5 products ranked | A well-tested paper/feature-store/analytics stack bolted onto a non-functional sniper. That is the pivot. |

**Findings every agent converged on independently:**
- The live entry-price units bug (`sniper.py:174` vs `trader.py:96-97`). Reproduced numerically by the lead, Agent 2, and Agent 4. Every live position stop-losses on its first tick at up to 15% slippage and records a fictional −100%.
- The scorer is fed no data: PumpPortal's `newToken` payload does not contain `holderCount`, `lpLocked`, `buyTax`, or `sellTax` (verified by Agents 1, 2, and 5 against three independent mirrors of the payload; PumpPortal's own docs were egress-blocked). Every pump.fun token scores 30; `MIN_SCORE=65` is unreachable; `is_honeypot()` is always false.
- No hard loss cap. `amount_sol` is unbounded at the API; the risk governor skips manual snipes, can be disabled by env, and measures recorded (fictional) PnL.
- Fire-and-forget execution: no confirmation, positions built from quotes, silent hold on any quote failure.
- The learning stack is fed by `sim_replay`'s invented outcome distribution and consumes sim/paper/live rows as one pool.

**Corrections to Phase 1 made by the panel** (the text above has been amended in place where it was wrong):
- Line references for `trader.py`, `copier.py`, `filters.py`, and `state.py` were offset in the first draft (numbered from a concatenated dump). Fixed. `sniper.py`, `scanner.py`, `server.py`, `paper_broker.py`, `database.py`, `alpha_source.py`, `risk_governor.py` references were correct.
- Jupiter keyless requests are throttled to 0.5 RPS, not rejected with 401 (Agent 1, from the `jup-ag/docs` source). The failure is intermittent 429s that look like flakiness, which is worse.
- "No ping" was wrong; `websockets>=13` pings every 20s. The real gap is no application-level staleness detection (Agents 1, 4).
- "Task death" is the wrong frame; the loops cannot die from exceptions. Silent stall is the risk (Agent 4).
- A concurrent double-sell in live mode is *recorded* as two successful sells because `send_raw_transaction` returns a signature for a tx that will fail on-chain (Agent 4, reproduced in paper mode). Phase 1 called this "fine". It is not.
- `RISK_MAX_OPEN_POSITIONS=5` does apply to manual snipes (Agent 3), but it is not an exposure cap: five positions at any `amount_sol` are allowed, and in live mode positions close in 10s so the count never accumulates (Agent 2).
- `--reload` is an operational hazard (restart mid-trade, `_sniped` lost), not a security issue (Agent 2 downgraded it; Agent 4 kept it as F2).
- Agent 5 reported that the "shipped `data/maineiac.db`" is empty. `data/` is gitignored and was created at 23:03 today by test and import runs during this review. Struck as a fact about the repo; the underlying point (the learner has only ever been exercised on fixtures and sim data, as far as the repo shows) stands but is unverifiable from here.

---

## Phase 3: Synthesis (reviewer, solo)

### 3.1 Where the panel disagrees, and what I recommend

**The tension.** Agent 1 says the buy and exit paths must be rebuilt around the Pump program (local `buy_v2`, curve-account pricing, Jito tip from the live floor) and that doing so moves the bot from "cannot compete" to "competes for second- and third-wave entries where a filter-based strategy could plausibly have an edge." Agent 2 wants confirmation, hard caps, auth, and fail-closed scoring first, all of which add round trips or reduce trade frequency. Agent 3 says both are beside the point: the entry signal carries zero information (every pump.fun token scores 30), the exit geometry after the 15% haircut needs a ~37% TP-first rate against a 12–18% fair-game baseline, and the learner is fitting censored and fabricated data, so a faster bot with better caps is a bot that loses at the base rate with less variance. Agent 5 says stop sniping and ship the parts that work as a signal-source benchmark or a post-mortem. Agent 4 says none of it is trustworthy until there is a harness, and offers the eight tests that would have caught the units bug.

The three-way disagreement that matters is Agent 1 vs Agent 3 vs Agent 5 on whether speed work is worth doing at all. Agent 1's own summary table concedes the competitive baseline (Geyser stream, pre-templated instruction, Jito bundle, sub-100ms) is not what a solo Python builder ships; his pitch is for a second-wave entry strategy that depends on the filter having lift. Agent 3 shows the filter has none today, and Agent 5 cites the one measured lift in the literature (socials in metadata: 8.9× to 17.4× graduation rate) which the scanner does not look at.

**My recommendation.** Speed vs safety is a false choice here, because neither matters until two things are true: the live path stops being a guaranteed loss, and there is an instrument that can measure whether any entry rule has lift. Neither exists. So:

1. Do Agent 2's and Agent 4's minimum (units fix, caps, confirmation, the eight tests) because it is cheap and because the current code can lose real money in a way that looks like a rug.
2. Then do Agent 3's logging (every candidate, bought or not, with its forward price path) and run it for two to four weeks in paper with auto-snipe off. Zero SOL, zero latency work.
3. Decide with data. If some feature available in the PumpPortal payload (`initialBuy` share, creator history, socials in `uri` metadata) shows lift with n ≥ 100 per side, Agent 1's rebuild becomes a rational bet and the logged paths tell you which exit rule to use. If nothing shows lift, Agent 5 is right, and the same logging is the dataset for the Bench and the write-up.

My lean is that the data will favor Agent 5. The base rate (0.2–0.3% graduation, roughly 94% of wallets losing) and the incumbents' fee-based business model mean the most likely outcome of a rebuild is a faster way to reach the base rate. But that is a lean, not a finding; the logging settles it in a month for free. Do not spend on Jito, gRPC, or a Rust rewrite before then.

### 3.2 Top 5 actions, ordered

| # | What | Why | Effort | Flagged by |
|---|---|---|---|---|
| 1 | **Fix the units bug and pin it with a test.** Replace `sniper.py:174` with `compute_entry_price(buy_sol, out_amount)` from `paper_broker.py` so live and paper share one formula. Add `check_position` first-tick guard: if `entry` and `current_price` differ by more than 1000×, log CRITICAL and freeze the position instead of selling. Write Agent 4's test #1 (fake quote through `execute_snipe` then `check_position`, assert `abs(pnl_pct) < 1`); it fails today at −100%. | Every live trade is currently a forced round-trip loss that the dashboard reports as a rug. | 2–3 h | Lead, A2 F1, A3 F2, A4 (test #1) |
| 2 | **Hard caps and endpoint hardening.** `MAX_POSITION_SOL`, `MAX_TOTAL_EXPOSURE_SOL`, `MAX_DAILY_LOSS_SOL` enforced in `execute_snipe` before the paper/live branch, not disableable by env, with the daily key persisted. Reject `amount_sol > MAX_POSITION_SOL` at `POST /snipe`. Bearer token on every non-GET route (Vite proxy injects it), `Host` check, require `Content-Type: application/json` on POSTs. Confirmation dialog on the Snipe and Close buttons. Remove `--reload` from `START.bat`, README, GUIDE. | Form-POST CSRF against `/positions/{addr}/close` and `/learning/sim-replay` was reproduced; DNS rebinding reaches `/snipe` with any amount; nothing bounds loss. | 4–6 h | A2 F2/F5, A3 F9, A4 F2 |
| 3 | **Build the instrument: candidate and path logging.** A `decisions` table keyed by a `decision_id` carried from candidate to exit (Agent 4 §4 schema). Per candidate, store the raw PumpPortal fields the scanner currently discards (`traderPublicKey`, `initialBuy`, `solAmount`, `vSolInBondingCurve`, `vTokensInBondingCurve`, `uri`), and a forward price at +30s, +1m, +5m, +15m, +60m for every candidate, bought or not, read from the bonding-curve account (`getMultipleAccounts` on `bondingCurveKey`, one RPC call per tick for all candidates) rather than Jupiter. Synthetic `NO_ROUTE` close at −100% after N minutes without a price. JSON-lines file log. Run two to four weeks in paper, `AUTO_SNIPE=false`. | This is the only thing in the plan that produces information. It replaces `sim_replay` as the way the learner leaves cold start, gives a real base rate, and is the dataset for either the rebuild or the pivot. | 8–12 h build, then calendar time | A3 §4, A4 §4, A1 F5 |
| 4 | **Make the money path testable and idempotent.** Agent 4's six seams (`HTTP_TRANSPORT`, `_send_signed_tx`, shared entry-price formula, injectable `price_fn`, `state.load()` instead of import-time work, `reset_for_tests`) and remaining seven tests. Confirm via `getSignatureStatuses` with bounded wait, read the real fill from `postTokenBalances`, write a `pending` row before send. `state.mark_closing(address)` before the first await in `sell_position`; drop the `or position["tokens_out"]` fallback in `paper_broker.sell`. Seed `_sniped` from open positions at startup. Refuse a paper buy when Jupiter has no route instead of inventing a fill. Add `WHERE is_sim = 0` (and mode) to every learner/governor/analytics reader. | The 73 existing tests cover everything except the code that moves money. Concurrent sell double-books (reproduced). Restart between send and record loses tokens. Sim rows pollute the governor. | 12–16 h | A4 F1/F2/F4/F9 + §3, A1 F4, A2 F4/F8, A3 F5 |
| 5 | **Decision point, after the data from #3.** Path A (Agent 1): local Pump `buy_v2`, `subscribeTokenTrade` on the same PumpPortal connection for event-driven exits, Jito tip from `tip_floor` percentiles, warm clients, snipe off the WebSocket reader via a queue. Path B (Agent 5): strip `sniper.py` live path and `copier.py`, turn `paper_broker` + feature store + learner + digest into the signal-source Bench, publish the post-mortem write-up first as the launch post. | Choosing before the data is guessing. Either path is 40–80 h; only one of them should be built. | 0 h to decide; 40–80 h to build | A1 §2–3, A5 §2–3, A3 §1 |

Actions 1 and 2 are this week's work and should be done before any live configuration is ever set again.

**Status (2026-09-06, this branch):** Action 1 is implemented in the commit following this review. `sniper.py` now computes the live entry price with the paper broker's `compute_entry_price` (SOL per raw unit); `trader.py` refuses to act on a first tick whose price differs from entry by more than 1000× and logs CRITICAL instead of selling; `tests/test_trading_core.py` adds five tests that fake Jupiter, RPC, and signing end to end. The live-path test was verified to fail against the old formula and pass against the new one. Implementing it surfaced a further live-path bug: `solana-py` 0.40 (the version an unpinned `solana>=0.36` installs today) moved `TxOpts` out of `solana.rpc.types`, so every live buy and sell on a fresh install failed with `cannot import name 'TxOpts'` before reaching the network. Both call sites now fall back to `solana.rpc.models`.

**Action 2 is implemented in the next commit.** `bot/limits.py` enforces `MAX_POSITION_SOL`, `MAX_TOTAL_EXPOSURE_SOL`, and `MAX_DAILY_LOSS_SOL` inside `execute_snipe` for every entry path in both modes, failing closed; the daily key is the `trades` table (sim rows excluded), so a restart does not reset it, and `config._positive_float` makes a zero, negative, or missing value fall back to the default rather than disable the cap. `api/security.py` adds a Host allow-list (421), JSON-only mutations (415, which kills the reproduced form-POST CSRF before the handler runs), and a bearer token on every POST/DELETE (401), resolved from `API_TOKEN` or generated once into `data/api_token`; the Vite proxy injects it. `POST /snipe` rejects `amount_sol` outside `(0, MAX_POSITION_SOL]` with 400. `GET /limits` reports headroom. Snipe and Close buttons confirm, and say so in live mode. `--reload` is gone from `START.bat`, README, GUIDE, and the server docstring. Nineteen new tests (`tests/test_limits.py`, `tests/test_api_security.py`); 97 total pass.

**Action 3 is implemented in the following commit.** `bot/journal.py` writes one `decisions` row per candidate at the moment it is scored (raw PumpPortal fields verbatim, score arithmetic, gate, decision, later the snipe result), mints a `decision_id` that is carried into the position, `trade_features`, and every later event, and appends a JSON-lines stream at `data/journal/events.jsonl` (`candidate`, `snipe_result`, `sell`, `sell_failed`, `stranded`). A background task re-reads the bonding-curve account of every tracked candidate at +30s, +1m, +5m, +15m, +60m with one `getMultipleAccounts` call per tick and stores reserves and price in `candidate_path`; checkpoint 0 is the WebSocket message. `GET /journal/summary` and `python -m bot.journal --summary` give the unconditional path distribution per checkpoint (fraction reaching 1.5×, 2×, 2.35× or falling to 0.824×, 0.5×, 0.2×, plus completed and missing curves). An open position with no price for `NO_PRICE_STRANDED_MINUTES` is marked STRANDED (CRITICAL log, Telegram, persisted) and kept. The bonding-curve account layout is decoded from the public pump program IDL offsets and unit-tested on a constructed buffer; it was not verified against a live account from this sandbox. Nine new tests; 106 total pass.

**Action 4 is implemented in the following commit.** Live execution now runs through `bot/settlement.py` (plain JSON-RPC, so it no longer depends on solana-py's shifting surface): a `pending` position row is persisted before the broadcast, becomes `sent` with the signature, and only becomes `open` after `getSignatureStatuses` confirms it, with the real token amount and SOL spent read from the transaction's pre/post balances (`fill_source: chain`, quote fallback otherwise). Sells follow the same path via `closing_sent`, and realized PnL comes from the SOL the wallet actually received. A reconciler runs on every trader tick and at startup to finish anything left in flight by a timeout, crash, or restart, and gives up on signatures the cluster has never seen after `RECONCILE_GIVE_UP_MINUTES`. `state.mark_closing` makes the sell claim synchronous so the trader loop and the Close button cannot both sell; the reproduced double-sell now sells once. The dedup set is claimed before the first await and seeded from open positions at startup, and `execute_snipe` also checks held positions. A position is sold only in the mode it was opened in, and `state.load()` pauses auto-trading if a restored position's mode disagrees with the current one. `state.py` no longer touches the database at import; `state.load()` runs from the lifespan, and the test suite no longer creates a stray `data/` directory. Position rows carry a JSON `extra` column so a restart round-trip preserves every field. The paper broker refuses to buy or sell with no route instead of inventing a fill, and its sell reads only the token balance. `get_joined_closed_trades` and `get_analytics` exclude sim rows and filter by mode by default (`LEARNING_INCLUDE_SIM` opts in), so the learner, governor, digest, and analytics never see synthetic outcomes unless asked. The lifespan stores its tasks and cancels them on shutdown. A GitHub Actions workflow runs the offline suite on every push. Seventeen new tests in `tests/test_execution.py`, including the concurrent-buy and concurrent-sell repros, pending-before-send, chain fill, on-chain failure, timeout plus reconcile, chain-PnL sells, mode mismatch, restart round-trip, and sim exclusion; 123 total pass. Action 5 (the rebuild-versus-pivot decision) waits on the journal data. Action 3 can start in parallel. Action 4 is the prerequisite for Action 5 in either direction.

### 3.3 Kill list

Delete or freeze; do not improve.

- **`bot/copier.py`**: freeze. It cannot fire today (`accountKeys` is not in `logsNotification`; `outputMint` is not in program logs). If the two parsing bugs were fixed without a budget it blind-buys 0.5 SOL on every swap, sells included, of a wallet chosen from a public leaderboard. Remove it from `lifespan` until it has buy-only parsing via `getTransaction` and per-wallet, per-hour, and total caps.
- **The tax and LP-lock branches of `filters.py`, the README/GUIDE scoring table, and the "0% TAX" badge in `App.jsx:128`**: delete. Pump.fun bonding-curve tokens have no tax mechanism and no LP to lock; the points are awarded for missing keys. Replace with fail-closed scoring on fields that exist (`initialBuy / vTokensInBondingCurve`, creator wallet history, socials in metadata).
- **`sim_replay.py` as a "seed learning" feature**: freeze. Keep it as a test-fixture generator; remove it from the README feature table and GUIDE Part 9c. Its outcome profiles encode a +21%/trade, 56% win-rate world, and 32 of 40 seeds make the learner recommend lowering `MIN_SCORE`. Fix `wipe_sim` to key on `is_sim = 1` only (the `LIKE 'sim_%'` wildcard matches real mints starting with `sim`) and to clear cooldown keys.
- **`DEVNET_MODE`**: delete. It is a stub that fabricates a position; it is neither devnet nor a useful dry run now that paper mode exists.
- **`--reload`** in `START.bat`, README, GUIDE: delete.
- **`anchorpy`, `aiohttp`** in `requirements.txt`: delete (never imported). Pin everything else with hashes; commit a `package-lock.json`.
- **Jupiter as the price source for bonding-curve tokens** (`trader.py:82-101`, `paper_broker.py:104-146`): kill. The price is two numbers in an account whose address the bot already holds. Keep Jupiter, keyed and on `/swap/v2`, only for graduated tokens.
- **The paper fallback fill** (`paper_broker.py:148-150`): kill. No route means no trade, not an invented fill.
- **`market_cap = marketCapSol * 150`** (`scanner.py:73`): delete the USD conversion; gate on `marketCapSol`.
- **Learner hour-of-day and day-of-week buckets, 3-trade wallet adjustments, and `MIN_SCORE` recommendations**: freeze (hide from the API and dashboard) until n ≥ 100 per cell. At current sample floors they fire on noise 18–40% of the time on a breakeven source.
- **GUIDE Part 10 roadmap** (Twitter mode, multi-chain, multi-wallet): freeze. It is a list of features the incumbents shipped years ago.

### 3.4 The one outside-the-norm move

Agent 5's closing idea is the one thing in these five reports that Jon has probably not considered and that fits what he has actually built. Every module in this repo that works (`risk_governor.py`'s drawdown and loss-streak math, `learner.py`'s per-source and per-wallet expectancy and toxic-source cooldown, `digest.py`'s Telegram summary, the `trade_features` → `trade_outcomes` feature store) evaluates a stream of closed trades, and none of it cares who made the trades. Point it at Jon's own wallet, or a customer's, through a Helius parsed-transaction webhook instead of at `sniper.py`; tag each trade with how it was sourced (which copy wallet, which call channel, manual); and the product becomes a source-attributed tilt detector for people who already trade on Trojan, Photon, or BullX: "your copy trades from wallet X are −18% expectancy over 30 days and you are four losses deep; stop for 30 minutes." The roughly 94% of memecoin wallets that lose money mostly do not lose to a lack of alpha; they lose to size-up-after-loss behavior that `compute_loss_streak` and `apply_size_multiplier` already model. Nobody in the Solana bot ecosystem sells discipline, because every incumbent earns a fee on the next trade and has the opposite incentive. The Maine persona fits a dry "put the phone down" accountability bot far better than it fits a sniper. Cost to try: webhook ingestion (~300 lines) and multi-tenant Telegram (~200 lines) on code that already exists and already has tests. Agent 5 could not find a direct competitor and marked that as unverified; it may exist. The bridge from here is Action 3: the same decision-record schema that logs the bot's own candidates is the schema that would ingest a human's trades.

### 3.5 Portfolio read

**What a hiring manager or client concludes in five minutes.** The README's first screen promises a "0-100 safety score", an "auto sniper", "copy trading", and "continuous learning". Someone who opens `scanner.py` and `filters.py` next sees a scorer reading four fields the feed does not send and a copier reading a field the RPC does not return; someone who opens `tests/` sees 73 passing tests, none on the five files that move money. The git log shows two commits in February building the trading core, then ten feature PRs in 36 hours in September building a learning and risk stack on top of it without touching or testing the core. The impression is: productive, ships features fast, writes good docs and module headers, uses a real migration pattern and an offline test discipline, but builds upward on an unverified foundation and lets the README outrun the code. Fair or not, "did any of this run against a real market?" is the first question, and the repo cannot answer it.

**The single change that most improves that impression:** replace the README's feature table with an honest status section: what works (paper broker, feature store, learner as an evaluation library, risk-governor math, Telegram digest, alpha URL parsing, 73 offline tests), what is unverified (the scanner's scoring inputs, the copier, alpha auto-snipe at default thresholds), and known bugs (the units mismatch, no confirmation, no loss cap), each with a file reference. Pair it with one new file, `tests/test_trading_core.py`, containing Agent 4's units test, failing or fixed. A reviewer who sees a builder who found and documented their own critical bug trusts the rest of the repo more than one who sees a feature table. That is also the first page of Agent 5's Product 2, which is the fastest route to a portfolio artifact this repo can produce.

### 3.6 Mainnet right now?

Flagged once, plainly: with `PAPER_MODE=false`, `CONFIRM_LIVE=YES`, and a funded key, the dashboard's Snipe button (no confirmation) spends `BUY_AMOUNT_SOL` or any `amount_sol` posted to `/snipe`, the position stop-losses within ten seconds because of the units bug, and both legs are sandwich targets at 1500 bps tolerance. There is no daily loss cap, no exposure cap, and the only brake pauses auto entries only. Two of the money-moving endpoints are reachable by a form post from any website. Do not set `CONFIRM_LIVE=YES` until Actions 1 and 2 are done and the units test passes.

---

## Phase 4: Action 5 decided (2026-09-22)

§3.2 left Action 5 open pending data: rebuild the entry around the pump.fun
program, or repurpose the stack. The journal has now collected **404,983
candidates**, and the answer is not close.

### 4.1 The verdict

**The curve-phase strategy is dead. Do not rebuild the entry to trade launches
on the bonding curve.**

Ordinary SOL curves, one hour after launch (n = 209,655):

| measure | value |
|---|---|
| 90th percentile outcome | **1.000x** |
| median | 0.990x |
| 10th percentile | 0.812x |
| ≥ 2.35x (what the default TP needs after slippage) | **1.1%** |
| ≤ 0.824x (what the default SL needs) | **10.7%** |
| graduated by this point | 0.9% |

**The 90th percentile outcome is break-even.** Nine launches in ten are at or
below their launch price an hour later. A strategy that buys launches has to
land in the top decile merely to avoid losing, and pays fees on every attempt.

Expected value of the default TP/SL, with the arithmetic shown so it can be
argued with:

```
 1.1%  reach take-profit   × +100%                    = +1.1%
10.7%  reach stop-loss     ×  −30%                    = −3.2%
88.2%  neither, drift at the median                   = −0.9%
100%   pump fee 1.25% each way, ignoring slippage     = −2.5%
                                                        ───────
                                                        ≈ −5.5% per trade
```

Losers outnumber winners **ten to one**. This is not a threshold that can be
tuned. The ratio is negative at every checkpoint, including the earliest and
most favourable:

| checkpoint | ≥2.35x | ≤0.824x | p90 |
|---|---|---|---|
| +10s | 2.5% | 3.9% | 1.357 |
| +30s | 2.8% | 5.9% | 1.231 |
| +60s | 2.8% | 6.9% | 1.158 |
| +5m | 2.2% | 9.2% | 1.032 |
| +1h | 1.1% | 10.7% | 1.000 |

The window where upside beats downside does not exist in 405,000 launches.

### 4.2 Why the original design aimed at the wrong thing

The median launch sits at **exactly 1.0x** for the first three minutes. On a
bonding curve the price only moves when somebody trades, so a median of exactly
1.0 means *the median launch is never traded at all*. The dominant outcome is
not a rug and not a moon — it is silence. "Snipe the launch, take profit at 2x
on the curve" was built for a bimodal distribution that the data does not show.

### 4.3 What this rules out, and what it does not

**Ruled out by the data:**

- Trading ordinary SOL curves on any fixed TP/SL at these horizons.
- Mayhem-mode curves, twice over. They look better on the upside (≥2x at 8.2%
  versus 1.2%) and are the most attractive trap in the dataset: median 0.330x
  at one hour, 48.8% below half, 37.3% below a fifth, p10 of 0.0066. `journal.py`
  already flags their prices as quoted but not realisable — those curves hold
  almost no real SOL — so the upside is not collectable either.

**Not ruled out, because the curve data cannot see it:**

- **Post-graduation pools.** The curve account is wiped at migration, which is
  exactly where `pools.py` picks up, and the first two graduates read by hand
  were at **5.9x and 104x their graduation price**. Only ~0.9% of launches
  graduate within an hour, so this is a small, selective cohort — which is the
  point. It is the one place in this market where the surviving evidence points
  at a payoff, and it is measured by machinery that already exists.
- **Whether first-minute buyer structure separates the ~4% that spike.**
  `early_trades.py` exists for this and has not yet been read against outcomes.

### 4.4 Caveats on the above

- These are **point-in-time readings at checkpoints**, so they undercount
  launches that touched 2.35x between checkpoints and fell back. `bot/sweep.py`
  simulates the path properly and is the rigorous confirmation. It had not been
  read when this was written. It is not expected to overturn the verdict: no
  exit rule recovers a distribution whose 90th percentile is break-even, since
  the winners would have to average enough to carry the other 99%, and the
  curve caps them at graduation.
- **Bonk is unmeasured.** 55,654 of the 404,983 candidates (14%) arrive with no
  bonding-curve key and are never priced. The verdict covers pump.fun only.
- 16,592 curves were unread at the time of writing, a backlog from a journal
  stall, not a sampling decision.
- 6,624 SOL curves were already complete at first reading — a dev buy large
  enough to finish the curve in the create transaction. They are untradeable
  and excluded from the outcome rates above.

### 4.5 What to do

1. **Do not** rebuild scoring to make the scanner buy launches. The fail-closed
   scorer keeping `AUTO_SNIPE` unreachable is now a correct answer, not a
   placeholder waiting on better features.
2. **Point the instrument at post-graduation.** `pools.py` collects
   `graduation_path` already; the question is whether the 5.9x/104x pair
   survives sample size, and what an entry at graduation and an exit at fixed
   ages would have returned.
3. **Read `early_trades` against outcomes** to see whether buyer structure
   separates the spikes that hold from the ones that fade. If it does not, the
   entry side of this market is closed and Agent 5's pivot is the remaining
   path.
4. **Close the Bonk gap or declare it out of scope.** 14% of the feed being
   invisible is not a footnote.

### 4.6 What this cost and what it bought

Two weeks of collection proved the thing the bot was originally built to do
does not work, using 405,000 of the author's own observations rather than three
reviewers' opinions. That is Action 5 completed the way it was supposed to be:
a decision made from evidence, cheaply, with no SOL at risk. The instrument
that produced it is the durable asset, and it is now pointed at the only part
of this market where the evidence still suggests a payoff.
