# Agent 1 — Solana latency review

Reviewed at commit `cc1876b`. Read-only. Files read: `bot/scanner.py`, `bot/sniper.py`, `bot/trader.py`, `bot/copier.py`, `bot/paper_broker.py`, `bot/alpha_source.py`, `bot/config.py`, `bot/state.py`, `bot/notifications.py`, `bot/database.py` (connection layer), `api/server.py`, and the `learner.py` / `risk_governor.py` functions called from the scanner path.

Research note: `pumpportal.fun`, `dev.jup.ag`, `developers.jup.ag`, `docs.jito.wtf`, `helius.dev`, `chainstack.com`, `rpcfast.com` and `medium.com` are blocked by this sandbox's egress proxy, so I could not fetch them directly. Where I cite them I relied on (a) the text of the `jup-ag/docs` repository read through GitHub code search (this is the source that renders at developers.jup.ag), (b) other GitHub repositories that log raw PumpPortal payloads or call the Jito tip-floor API, and (c) search-engine snippets of the official pages. Each claim below says which. Anything I could not pin to a source is marked **unverified**.

---

## 1. Verdict

This bot is not a few hundred milliseconds behind the field; it is architecturally two to four slots behind it, and on Pump.fun that is the whole game. The detection path is a third-party WebSocket relay of already-confirmed transactions; the buy path is two HTTPS round trips to Jupiter's *unmaintained* `/swap/v1` Metis API (Jupiter's own docs: "no longer actively maintained and has been superseded by Swap V2"), at the *keyless* tier that Jupiter caps at **0.5 requests per second**, followed by a fresh TLS handshake to an RPC and a fire-and-forget `sendTransaction` with a fixed 50,000-lamport fee and no Jito tip. Conservatively that is 1–2 s from "token exists" to "tx reaches a leader", i.e. 3–5 slots, against competitors who read the create instruction from a Geyser/shred stream and land a locally built `buy` in the same or next slot via a Jito bundle. On a bonding curve every one of those slots is other people's buys raising your entry price. The exit side is worse: a 10-second Jupiter poll, at a rate limit that five open positions alone saturate, with every failure (no route, 429, timeout) collapsing to a silent "hold". None of this is fixable by tuning; the buy and exit paths need to be rebuilt around the Pump program and the PumpPortal trade stream, not around Jupiter.

---

## 2. Findings (ranked)

### F1 — **critical** — The buy/price path is Jupiter `/swap/v1` at the keyless 0.5 RPS tier, and the bot's own polling already consumes that budget

**Where:** `bot/config.py:58-59` (`https://api.jup.ag/swap/v1/quote|swap`, no key); `bot/sniper.py:126-146` (quote+swap, no `x-api-key` header); `bot/trader.py:85-91` (one quote per position every 10 s); `bot/paper_broker.py:111-122, 133-144`.

**What is wrong.**
- Jupiter's docs (`jup-ag/docs` → `swap/v1/index.mdx`): "**Metis Swap API** is no longer actively maintained and has been superseded by Swap V2." Every `/swap/v1/*` reference page is tagged `UNMAINTAINED`. Source: https://github.com/jup-ag/docs/blob/main/swap/v1/index.mdx (read via code search).
- Unauthenticated calls do **not** 401 (the Phase 1 worry). They are served as "keyless" and rate-limited to **0.5 RPS over a 60-second sliding window**, i.e. 30 requests/minute. Sources: `portal/setup.mdx` ("Keyless requests are rate-limited to 0.5 RPS"), `portal/rate-limits.mdx` ("Keyless 0.5 RPS, Free 1 RPS, Developer 10 RPS… All tiers use a 60-second sliding window"), `portal/responses.mdx` ("A request with no `x-api-key` header is treated as keyless, not rejected"; 429 message `[API Gateway] Too many requests`). Rendered at https://developers.jup.ag/docs/portal/rate-limits.
- `lite-api.jup.ag` is being phased out and "replaced with keyless requests on `api.jup.ag`" (`portal/migration.mdx`). So there is no better free host to switch to; even a free *keyed* tier is 1 RPS.
- Budget arithmetic at defaults: `RISK_MAX_OPEN_POSITIONS=5` × one quote every `CHECK_INTERVAL=10` s = 0.5 RPS = **100% of the keyless budget from the trader loop alone**. Any snipe (quote + swap = 2 more calls in the same second) or paper buy/sell quote tips it into 429.
- What the code does on 429: `sniper.py:132` `raise_for_status()` → `httpx.HTTPStatusError` → caught at `:203` as "Network error during snipe", snipe returns `None`. `trader.py:92` → bare `except` at `:100` → `get_token_price` returns `None` → `check_position` returns silently (`:57-59`). `paper_broker.py:118` → `None` → fake fill at 1e6 tokens/SOL (`:148-150`) logged at INFO. So the rate limit manifests as "no snipes, no stop-losses, and paper trades at invented prices" with no 429 ever appearing in the log.

**Why it matters for the race.** Even ignoring the cap, the path is two synchronous HTTPS round trips to an AWS-hosted gateway (Jupiter lists six regions; nearest to Maine is us-east-1) before a byte reaches Solana. And Jupiter must have *indexed* the new bonding-curve market before it will quote it. Jupiter does route "Pumpfun Bonding Curve" as a DEX (`swap/routing/amm/market-listing.mdx`, and the accounts table in `swap/v1/get-quote.mdx` lists "Pumpfun Bonding Curve: 40 accounts"), so the "no route" Phase 1 observed is an indexing-lag problem, not a lack of support. How long that lag is for a seconds-old mint: **unverified** (Jupiter's docs do not state it; self-hosted-API issue https://github.com/jup-ag/jupiter-swap-api/issues/11 shows new tokens not routable until a market refresh).

**Fix.**
1. Do not use Jupiter for anything on the bonding curve. Build the Pump `buy`/`sell` instruction locally (see F2) or call PumpPortal `POST https://pumpportal.fun/api/trade-local` with `pool: "pump"` (0.5% fee per trade; fields `action, mint, amount, denominatedInSol, slippage, priorityFee, pool` — mirrored in https://github.com/thetateman/Trading-API README; fee per PumpPortal's own post https://x.com/PumpPortal_DEV/status/1872267129191559551).
2. Price open positions from the bonding-curve account (one `getAccountInfo` on `bondingCurveKey`, price = `virtual_sol_reserves / virtual_token_reserves`) or from PumpPortal `subscribeTokenTrade` events (see F5). Zero Jupiter calls per tick.
3. If Jupiter is kept for *graduated* tokens: one module-level `httpx.AsyncClient`, a free key in `x-api-key`, migrate to `/swap/v2` (Jupiter's hidden `swap/quote-and-swap.mdx` says v2 endpoints "require an x-api-key header"), and handle `429` explicitly (log it, back off, never treat it as "no price").

---

### F2 — **critical** — Detection→submission is WS relay → 2×HTTPS → fresh RPC TLS → send; structurally 3–5 slots behind a same-slot competitor

**Where:** `bot/scanner.py:36-47` (PumpPortal `subscribeNewToken`); `bot/scanner.py:136` (`await snipe_callback(token)`); `bot/sniper.py:126-172` (quote → swap → sign → `AsyncClient(RPC_URL)` → `send_raw_transaction`).

**What is wrong.** The critical path per snipe is:
1. PumpPortal observes the `create` transaction on-chain and relays it. The payload is a confirmed-tx digest (`signature, mint, traderPublicKey, txType:"create", initialBuy, solAmount, bondingCurveKey, vTokensInBondingCurve, vSolInBondingCurve, marketCapSol, name, symbol, uri, pool`). Verified from raw payloads logged in https://github.com/enoola/pumpit_basic/blob/main/monitor_newcoins.py and field lists in https://github.com/PumpFetch/PumpFetch/blob/main/websocket_listener.py; matches PumpPortal's docs summary (search snippet of https://pumpportal.fun/data-api/real-time/). So the bot learns about the token ≥1 slot after it exists, plus relay latency.
2. New `httpx.AsyncClient` (TLS handshake) → `GET /quote` → `POST /swap` (`sniper.py:130-150`). Two round trips to Jupiter, plus Jupiter's own RPC reads to build the tx.
3. `VersionedTransaction.from_bytes` + sign, then a **new** `AsyncClient(RPC_URL)` (`:167`, another TLS handshake) and one `sendTransaction`.
4. The RPC forwards to the leader; inclusion is the next slot at best.

Competitor pipeline (see §3): Geyser/gRPC or shred stream sees the `create` instruction at ~processed/pre-confirmation, filter runs in-process, `buy` instruction is pre-templated (all static accounts already derived; only `mint`, `bonding_curve`, `creator` from the message are filled in), tx is signed and submitted as a Jito bundle within tens of milliseconds. That lands in the same slot as the create or the one after.

**Why it matters.** Pump.fun pricing is a constant-product curve seeded at ~30 virtual SOL / ~1.07B virtual tokens (visible in the payload numbers above). Every buy that lands before yours moves the price against you; there is no order book to hide in. Being 3–5 slots late on a hot launch means buying after the snipers and *being* the exit liquidity for them.

**Fix.**
- Build the buy locally. Program `6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P`; the `buy_v2` instruction and account list are documented in https://github.com/pump-fun/pump-public-docs/blob/main/docs/instructions/BUY.md and `docs/BREAKING_FEE_RECIPIENT.md` (one of 8 fee-recipient accounts appended after the bonding-curve account). The PumpPortal message already gives you `mint`, `bondingCurveKey`, and `traderPublicKey` (creator, needed for the creator-vault PDA). Pre-derive `global`, `fee_recipient`, `event_authority`, and your own ATA seed; per token you derive two PDAs and one ATA and you are done. Pre-fetch a recent blockhash on a timer so the hot path does no reads.
- Keep one warm RPC client and one warm Jito client at module scope (F8).
- Move the snipe off the WebSocket reader with `asyncio.create_task` (F6) so a slow snipe never delays reading the next token.
- If a local builder is too much for now, PumpPortal `trade-local` collapses steps 2 into one HTTPS call to the same host you are already connected to, and returns a tx you sign and send yourself.

---

### F3 — **high** — Fixed 50,000-lamport priority fee, no Jito tip, no dynamic CU limit

**Where:** `bot/sniper.py:141` and `bot/trader.py:189` (`"prioritizationFeeLamports": 50000`); no `dynamicComputeUnitLimit`, no `computeUnitPriceMicroLamports`, no Jito anywhere (`grep -ri jito bot/` is empty).

**What is wrong.**
- 50,000 lamports is 0.00005 SOL total. Jupiter v1 builds the tx with a 1,400,000 CU limit unless `dynamicComputeUnitLimit: true` is set (the hidden `swap/quote-and-swap.mdx` states the CU limit "is pinned at 1,400,000 with no per-route simulation"; the v1 build page lists `dynamicComputeUnitLimit` as the opt-in). Spreading 50,000 lamports over 1.4M CU is ~35,700 micro-lamports/CU — a middling scheduler priority, and it is *constant* regardless of contention.
- It is not a Jito tip at all. Jito-Solana runs on the large majority of stake (Chainstack's 2026 explainer claims >95% and that tips are >60% of priority-fee volume — search snippet of https://chainstack.com/jito-explained-bundles-tips-mev-solana/, **unverified** directly). Launch snipers submit through the Jito block engine with a tip sized from the live tip floor. The floor endpoint `https://bundles.jito.wtf/api/v1/bundles/tip_floor` exposes `landed_tips_25th/50th/75th/95th/99th_percentile` and `ema_landed_tips_50th_percentile` (used in production code at https://github.com/pyth-network/pyth-crosschain/blob/main/apps/price_pusher/src/solana/solana.ts and https://github.com/shapeshift/web/blob/develop/packages/chain-adapters/src/solana/jito/jitoService.ts). Minimum tip is 1,000 lamports (Jito docs, search snippet of https://docs.jito.wtf/lowlatencytxnsend/). A representative open-source sniper's *fallback* tip when the floor API is unreachable is 1,000,000 lamports = 0.001 SOL (https://github.com/Matt-Aurora-Ventures/Jarvis/blob/main/apps/jarvis-sniper/src/lib/jito-tip.ts) — 20× this bot's entire fee.
- The same fixed fee is used on the **sell** side (`trader.py:189`). A stop-loss during a dump is exactly when fees spike and a fixed low fee does not land.

**Fix.**
- If staying on Jupiter for graduated tokens: `"dynamicComputeUnitLimit": true` and `"prioritizationFeeLamports": {"priorityLevelWithMaxLamports": {"priorityLevel": "veryHigh", "maxLamports": <cap>}}` (documented on the v1 build page as supported), or compute your own micro-lamports/CU from `getRecentPrioritizationFees` on the accounts you touch.
- For the bonding-curve path: append a `SystemProgram.transfer` to a Jito tip account sized at `landed_tips_50th_percentile` (buys) / `75th` (sells), refreshed every 30–60 s, floor 0.0005 SOL, ceiling from config; send via the Jito block engine `sendTransaction`/`sendBundle`. Cache the tip floor; never fetch it on the hot path.

---

### F4 — **high** — Fire-and-forget submission: `skip_preflight=True, max_retries=3`, no confirmation, position built from the quote

**Where:** `bot/sniper.py:167-172` and `bot/trader.py:202-207` (`send_raw_transaction(..., TxOpts(skip_preflight=True, max_retries=3))`), `sniper.py:174-190` (position from `out_amount` of the *quote*).

**What is wrong.** `maxRetries` is "Maximum number of times for the RPC node to retry sending the transaction to the leader" (solana-py `TxOpts` docstring, https://github.com/michaelhly/solana-py/blob/master/src/solana/rpc/models.py; Solana RPC docs https://solana.com/docs/rpc/http/sendtransaction). RPC nodes rebroadcast roughly every 2 s (https://solana.com/developers/guides/advanced/retry), so `max_retries=3` means the RPC gives up ~6 s after the first attempt, and the bot never finds out either way — there is no `getSignatureStatuses` / `confirm_transaction` call anywhere in the repo. `skip_preflight=True` is correct for a sniper (simulation costs a round trip), but only when paired with client-side confirmation; here it just removes the last place a failure would have been reported.

**Why it matters.** On a hot launch the first attempt often does not land (blockhash contention, fee too low, slippage exceeded by a front-run). This bot records a position with `tokens_out` copied from the quote and starts running TP/SL on a fill that may not exist, then tries to *sell* tokens it may not hold. The recommended pattern (Helius "How to land transactions", https://www.helius.dev/blog/how-to-land-transactions-on-solana, search snippet) is `maxRetries: 0` + your own rebroadcast loop + poll `getSignatureStatuses` until confirmed or the blockhash expires (~150 blocks ≈ 60–80 s).

**Fix.** After `send_raw_transaction`: loop `get_signature_statuses([sig])` every 400–500 ms, re-send the same bytes every ~1.5 s (`max_retries=0`), stop at `confirmed` or when `get_block_height() > last_valid_block_height`. On confirmation, read the actual fill: `getTransaction(..., maxSupportedTransactionVersion=0)` and diff `postTokenBalances` for your ATA, or read your ATA balance; record *that* as `tokens_out` and derive `entry_price` from it. On expiry, do not create a position; log `DROPPED`. Wrap the whole thing in an `asyncio.Task` so the scanner is not blocked (F6).

---

### F5 — **high** — Exits run on a 10-second Jupiter poll; a bonding-curve token can round-trip −60% inside one interval, and every failure mode is "hold silently"

**Where:** `bot/trader.py:24` (`CHECK_INTERVAL = 10`), `:57-59` (`None` → return), `:82-101` (Jupiter quote for `1_000_000` raw units, bare `except` → `None`), `:39-40` (`gather(..., return_exceptions=True)` swallows exceptions).

**What is wrong.**
- A bonding-curve price is a deterministic function of two numbers you already receive for free (`vSolInBondingCurve`, `vTokensInBondingCurve` on the create message, and updated on every trade if you `subscribeTokenTrade`). Polling an aggregator for it is slow, rate-limited (F1), and dependent on Jupiter having indexed the market.
- 10 s is 25 slots. Pump.fun tokens routinely rug or 2× within that. With `STOP_LOSS_PERCENT=30` and `SLIPPAGE_PERCENT=15`, the realistic worst case is: price is −29% at tick N, −80% at tick N+1, sell quote comes back at −80%, tx lands (if it lands, F3) at −95%.
- On rug (curve drained, Jupiter has no route), 429, or timeout, `get_token_price` returns `None`, `check_position` returns, and nothing is logged. Phase 1 already flagged the silent hold; the latency point is that the *only* price source is the one most likely to fail exactly when you need to sell.
- `sell_position` reuses `position["pnl_pct"]` from the last successful poll for PnL accounting (`:113`), so a stale price also corrupts the record.

**Fix.**
- Subscribe to `subscribeTokenTrade` for held mints on the *same* PumpPortal connection (PumpPortal: "only use one WebSocket connection at a time … send any new subscribe messages to the same connection" — search snippet of https://pumpportal.fun/data-api/real-time/). Each trade event carries the post-trade reserves; compute price and PnL on the event, not on a timer. This makes exits event-driven with ~0 external calls.
- As a fallback, `getMultipleAccounts([bondingCurveKey…])` once per second across all positions (one RPC call, not N Jupiter calls) and decode `virtual_token_reserves` / `virtual_sol_reserves` / `complete`.
- Treat "no price for > 20 s" as an alarm: log WARN, attempt a market sell with high slippage, and if the curve account shows `complete=true` switch pricing to PumpSwap.
- Replace `return_exceptions=True` with a per-task wrapper that logs the exception.

---

### F6 — **high** — The scanner is single-threaded through the WebSocket reader: snipes, Telegram, and ~6 synchronous SQLite opens per message all run inline, and the expensive governor runs *before* the score gate

**Where:** `bot/scanner.py:44-47` (one `await handle_token` per frame), `:88-91` (`get_source_adjustment` → `database.get_learned_weight`, sync), `:99-103` (`get_effective_min_score`, 0 DB calls at defaults), `:110` (`await notify_high_score_token` inline, 5 s Telegram timeout), `:116-126` (`should_allow_auto_entry` → 1 sync DB read; `check_before_buy(auto=True)`), `:136` (`await snipe_callback(token)` inline); `bot/risk_governor.py:330-349` (`check_before_buy` → `evaluate()` → `_load_rows` → `get_joined_closed_trades(limit=300)` + `_get_cooldown_until`; then `can_open_new_position()` → `get_max_open_positions()` → **`evaluate()` again**, `:289-293`); `bot/database.py:17-23` (`sqlite3.connect` + `PRAGMA journal_mode=WAL` on every call).

**What is wrong.** Per WebSocket message at default config: 1 + 1 + 2×(1 JOIN over up to 300 rows + 1 weight read) = **6 SQLite connections opened and closed, two 300-row JOINs, four Python sorts** (`compute_drawdown_sol` and `compute_loss_streak` each sort, called twice), all synchronous on the event loop, all *before* `score >= gate` is evaluated at `:131`. So every token that will be rejected (at defaults, all of them, per Phase 1 §1.3) still pays the full governor cost. Then, when a snipe does fire, `await snipe_callback(token)` holds the reader for the whole quote→swap→send→`state.add_position` (3 more sync DB writes: `save_position`, `save_trade`, `record_entry_from_position`, `state.py:83-102`) → `notify_snipe` (Telegram, up to 5 s) sequence. Frames that arrive meanwhile queue in `websockets` (default `max_queue` bounded) and are processed late, but `timestamp` is stamped at processing time (`scanner.py:81`), so the lateness is invisible. On Windows (`START.bat`), the `print` per message (`:105`) is also a synchronous console write, which is notoriously slow while the window is scrolling.

**Why it matters.** Pump.fun creates tokens in bursts; the moment you most want to react quickly (two hot launches within a second) is the moment this design serializes them behind a multi-second snipe. It also means the trader loop and the API share the stall.

**Fix.**
1. Reorder `handle_token`: compute score, check `AUTO_SNIPE and score >= gate and state.is_active()` first; only then call learner/governor.
2. Make governor state a cached dict refreshed by `on_trade_closed()` and a 60 s timer; `check_before_buy` reads the cache. Fix the double `evaluate()` by passing `st` into `can_open_new_position`.
3. `asyncio.create_task(snipe_callback(token))` guarded by an `asyncio.Semaphore(N)` and a per-mint lock (also closes the `_sniped` race Phase 1 found). Same for `notify_*`.
4. Move SQLite off the loop (`asyncio.to_thread`, or a single long-lived connection in a writer thread fed by a queue). Set `PRAGMA journal_mode=WAL` once at `init_db`, not per connection.
5. Stamp `token["recv_ts"] = time.monotonic()` at frame receipt and log `now - recv_ts` before sniping; refuse to snipe if it exceeds ~500 ms.

---

### F7 — **medium** — Reconnect has no backoff, no staleness watchdog, no subscription re-check; Phase 1's "no ping" claim is wrong but the real gap is application-level

**Where:** `bot/scanner.py:34-58` (fixed 3 s / 5 s sleep; `subscribeNewToken` re-sent only because the whole block re-runs), `:81` (timestamp at processing time), `:66-67` (silently drops any message without `mint`, including PumpPortal error/ack frames).

**What is wrong.**
- Phase 1 says "no ping". The `websockets` library (`websockets>=13` in `requirements.txt`) defaults to `ping_interval=20, ping_timeout=20` and raises `ConnectionClosed` when a pong is not received (https://websockets.readthedocs.io/en/stable/topics/keepalive.html, search snippet). So a *dead TCP* connection is detected within ~40 s and the `except ConnectionClosed` branch reconnects. That part works.
- What is missing is detection of a *live but silent* connection (subscription dropped server-side, PumpPortal degraded) and of PumpPortal's own control messages. Pump.fun creates tokens continuously; if no `create` arrives for 60 s during US hours something is wrong, and the bot has no way to notice.
- Fixed 3 s/5 s reconnect with no jitter/backoff will hammer PumpPortal during an outage; PumpPortal explicitly asks for a single connection and warns against connection churn (search snippet of https://pumpportal.fun/data-api/real-time/). **Unverified** whether they rate-limit or ban on churn.

**Fix.** Track `last_frame_at`; a watchdog task closes and reconnects if `now - last_frame_at > 60 s`. Exponential backoff with jitter (1 s → 30 s cap). Log any frame without `mint` at DEBUG instead of dropping it, so PumpPortal errors are visible. Pass `open_timeout=10`. Keep one connection and add `subscribeTokenTrade` for held mints to it (F5) instead of opening others.

---

### F8 — **medium** — A new TLS connection for every HTTP call and every RPC send; default RPC is the public endpoint

**Where:** `bot/sniper.py:130` (`httpx.AsyncClient(timeout=10)` per snipe), `:167` (`AsyncClient(RPC_URL)` per snipe); `bot/trader.py:85` (new `httpx.AsyncClient` per position per tick), `:171`, `:202`; `bot/paper_broker.py:111, 133`; `bot/notifications.py:46`; `bot/config.py:15-18` (`RPC_URL` defaults to `https://api.mainnet-beta.solana.com`).

**What is wrong.** Every quote, swap, price poll and send pays a fresh TCP+TLS handshake (tens to a couple hundred ms each, more on Windows). On the hot path that is two handshakes (Jupiter, RPC) before the tx leaves the machine. The public mainnet RPC is capped at 100 requests/10 s per IP and documented as not for production (https://solana.com/docs/references/clusters). `GUIDE.md:41-77` correctly tells the user to use Helius, but the code does not require it, so a missing `.env` value silently degrades to the worst possible RPC.

**Fix.** Module-level `httpx.AsyncClient(http2=True, timeout=..., limits=Limits(max_keepalive_connections=10))` created in `lifespan` and closed on shutdown; one `solana.rpc.async_api.AsyncClient` likewise. Fail fast at startup if `RPC_URL` is the public endpoint and live mode is on. Consider a second, send-only endpoint (Jito block engine or a staked-connection provider) used only for `sendTransaction`.

---

### F9 — **medium** — Copier and alpha paths are minutes behind by construction, and are documented as if they were snipers

**Where:** `bot/copier.py:281` (`logsSubscribe` at `confirmed` commitment), `:351` (`COPY_DELAY_SECONDS = 0.5` sleep), then `execute_snipe` (F1/F2); `bot/alpha_source.py:665-716` (poll every `ALPHA_POLL_SECONDS=30`, min 5), `:556-562` (sequential `resolve_pair_to_mint` / `canonicalize_mint` DexScreener calls per item on a shared 15 s-timeout client).

**What is wrong.** Phase 1 shows the copier cannot fire today. If it were fixed, its latency budget would be: watched wallet's tx reaches `confirmed` (~1–2 slots) → RPC WS relay → +0.5 s deliberate sleep → Jupiter quote+swap → send. That is 2–3 s behind the wallet you are copying, which on a bonding curve means you buy their exit. The alpha path is a 30 s REST poll of a service that itself polls DexScreener/Gecko, with per-item network resolves done serially; it is a discovery feed, not a signal for timing entries. Neither is wrong to have; both are wrong to route into the same `execute_snipe` with the same fixed fee and no timing check.

**Fix.** For the copier: `processed` commitment, drop the sleep, and build the buy locally from the parsed swap (you have the mint from the tx). For alpha: label the source as slow in `execute_snipe` and skip it if `market_cap`/`liquidity` or curve progress indicates the move already happened. Both: pass a `signal_ts` through `token` and log the `signal→send` latency per source so the learner can see it.

---

### F10 — **idea** — Paper mode should simulate the *race*, not just the price

**Where:** `bot/paper_broker.py:148-150` (fallback fill 1e6 tokens/SOL), `:177-183` (Jupiter quote at zero delay, minus flat slippage).

**What is wrong (latency angle).** A fresh Pump.fun curve is ~30 virtual SOL against ~1.07e9 virtual tokens (see the raw payloads cited in F2), i.e. roughly 3.5e7 tokens per SOL — the fallback is off by ~35×. More importantly, paper fills at "the price at the moment I saw the message", which is the one price a live bot can never get. Paper results therefore systematically flatter the strategy, and the learner and risk governor are trained on them.

**Fix.** In paper mode, compute the fill from the curve: take `vSolInBondingCurve`/`vTokensInBondingCurve` from the message, advance the curve by the buys observed on `subscribeTokenTrade` for the next *D* ms (configurable `PAPER_LATENCY_MS`, default 1500 to match today's live path), then apply your own buy against the resulting reserves. That gives a paper entry that moves the way a live entry would, and turns paper mode into a tool for measuring how much each latency fix is worth.

---

## 3. What actually wins on Pump.fun in 2026, vs this bot

| Stage | Competitive setup (2026) | This bot |
|---|---|---|
| Detection | Geyser gRPC / shred stream or a dedicated node, filtering the Pump `create` instruction at processed commitment; "completing this pipeline in under 100 ms" is the stated bar (RPC Fast, https://rpcfast.com/blog/how-to-launches-snipe-pump, search snippet). Commercial snipers advertise "under 100 ms" end-to-end (https://openliquid.io/tools/pumpfun-sniper-bot/, marketing claim, **unverified**). | Third-party WS relay of the confirmed tx (`scanner.py:36`). |
| Filtering | In-memory, microseconds. Creator wallet history, initial buy size (`initialBuy`, `solAmount` are in the payload), bundle detection. | 6 SQLite opens + 2 JOINs per message on the event loop; the four fields the scorer relies on do not exist in the feed (F6, §4). |
| Buy construction | Pre-templated Pump `buy_v2` instruction; only mint / curve / creator filled from the message (https://github.com/pump-fun/pump-public-docs/blob/main/docs/instructions/BUY.md). Or PumpPortal `trade-local` for a 0.5% fee. | Two HTTPS round trips to an unmaintained aggregator API at 0.5 RPS (F1, F2). |
| Fee / tip | Jito bundle or Jito `sendTransaction` with a tip from the live tip floor percentiles (`bundles.jito.wtf/api/v1/bundles/tip_floor`), dynamically scaled; "hardcoded tips fail during viral launches" (RPC Fast, search snippet). | Fixed 50,000 lamports total, no tip (F3). |
| Submission | Direct to block engine / staked connection, `skipPreflight`, own rebroadcast, confirm via `getSignatureStatuses`. | Public-or-Helius RPC, `max_retries=3`, no confirmation (F4, F8). |
| Exit | Event-driven from the trade stream or curve account; sells pre-signed or pre-built; higher tip on exits. | 10 s Jupiter poll; failures = hold (F5). |
| Net | Same or next slot after create. | Roughly 3–5 slots after create, and only if Jupiter has indexed the market. |

The honest conclusion for a self-taught builder: you do not need a Rust shred-stream bot to be *useful* — you need to stop paying two aggregator round trips and a fixed micro-fee for a bonding-curve buy, and stop polling an aggregator for a price that is sitting in an account you already know the address of. Those two changes move you from "structurally cannot compete" to "competes for second- and third-wave entries", which is where a filter-based strategy could plausibly have an edge.

---

## 4. Disagreements with the Phase 1 notes

1. **"api.jup.ag … if not, every quote 401s."** Not what happens. Jupiter serves requests without `x-api-key` as *keyless* and does not 401 them; it rate-limits them to 0.5 RPS (60 s sliding window) and returns 429 beyond that (`jup-ag/docs` `portal/responses.mdx`, `portal/rate-limits.mdx`). The failure mode is therefore intermittent 429s that the code logs as "Network error" on buys and swallows entirely on price polls — arguably worse than a clean 401, because it looks like flakiness rather than a hard wall. Also worth adding to Phase 1: `/swap/v1` is officially unmaintained.
2. **"no ping" (Step 1).** `websockets>=13` pings every 20 s and closes on a 20 s pong timeout by default, so a dead socket *is* detected and the `ConnectionClosed` branch fires. The accurate criticism is: no application-level staleness watchdog, no backoff, and no handling of PumpPortal control frames (F7).
3. **"Jupiter has no route yet (normal for a seconds-old bonding-curve token)."** Directionally right, but the reason matters: Jupiter *does* route "Pumpfun Bonding Curve" as a DEX (`swap/routing/amm/market-listing.mdx`; account-count table in `swap/v1/get-quote.mdx`). The gap is market-indexing latency (**unverified** duration), not lack of support. The fix is the same (do not depend on Jupiter for curve tokens), but "Jupiter cannot quote pump tokens" would be a wrong takeaway.
4. **PumpPortal payload fields.** Confirmed. `holderCount`, `lpLocked`, `buyTax`, `sellTax` are not in the `newToken` payload; the payload is `signature, mint, traderPublicKey, txType, initialBuy, solAmount, bondingCurveKey, vTokensInBondingCurve, vSolInBondingCurve, marketCapSol, name, symbol, uri, pool` (raw samples in https://github.com/enoola/pumpit_basic/blob/main/monitor_newcoins.py; field reads in https://github.com/PumpFetch/PumpFetch/blob/main/websocket_listener.py). Phase 1 is right. One addition: the payload *does* carry `initialBuy`, `solAmount` and `traderPublicKey`, which are the three most useful early-risk signals on Pump.fun (dev buy size, dev wallet), and the scanner discards all three (`scanner.py:69-83`).
5. **"4–6 synchronous SQLite round-trips" per message.** Confirmed and made exact: 6 at default config, because `check_before_buy` calls `evaluate()` twice (`risk_governor.py:339` and via `can_open_new_position` → `get_max_open_positions` at `:291`). Each `evaluate()` is a 300-row JOIN plus two sorts. And they all run before the score gate.
6. **Priority fee "fixed tiny".** Fixed, yes. "Tiny" needs nuance: 50,000 lamports over Jupiter's default 1.4M CU limit is ~35,700 µlamports/CU, which is a mid-range scheduler priority. The real problems are that it is not market-driven, it is not a Jito tip, and the same value is used for stop-loss sells (F3).
