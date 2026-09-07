# Agent 4 — Systems Reliability Review

Reviewed at commit `cc1876b`, read-only. Three throwaway repro scripts were run offline against a temp SQLite DB (double-sell race, entry-price units, per-message DB latency); results are quoted inline. Existing suite: 73 tests pass in ~2s. The money path (`scanner.py`, `sniper.py`, `trader.py`, `copier.py`, `filters.py`) has zero tests; that is stated once here and assumed everywhere below.

## 1. Verdict

This bot is not operationally trustworthy for unattended live trading, and the reason is not that its loops crash: they are wrapped in broad `except Exception` and effectively cannot die. The reason is that every failure mode it has is a *silent stall or silent corruption*: a feed that stops sending, a token whose Jupiter route disappears, a sell that races a manual close, a restart between "transaction sent" and "position recorded", a buy that never confirmed. In each case the process keeps running, `GET /status` keeps reporting `active: true`, the 200-line in-memory log rolls over, and there is no file, no decision record, and no health signal that would let Jon reconstruct at 2am what the bot did or why. Persistence is a set of unrelated single-statement writes with no transaction, no ordering guarantee relative to the on-chain action, and a schema that drops half of a position's fields on reload. The paper mode that Jon has been running does not exercise the live code path's units, confirmation, or key handling, so a clean paper history is not evidence that live would behave. The fixes are individually small; the problem is that there is no harness to prove any of them.

## 2. Findings (ranked)

### F1 — **critical** — Concurrent `sell_position` double-sells and double-books; live path records a failed second tx as a successful sell
`bot/trader.py:104-235`, `api/server.py:224-232`, `bot/paper_broker.py:235-236`
**What is wrong.** `sell_position` has no lock and no "closing" marker on the position. `run_trader` (every 10s) and `POST /positions/{addr}/close` both read the position from `state._positions` and both proceed. In paper mode `PaperBroker.sell` computes `held` *before* its await (`:235`) and falls back to `position["tokens_out"]` when the balance is 0 (`or` on line 235), so a second sell after the first has zeroed the balance still sells the full amount. In live mode both build and send a swap; the second tx fails on-chain (tokens already gone) but `send_raw_transaction(skip_preflight=True)` returns a signature regardless, so both paths run `save_trade(SELL)`, `remove_position`, `record_trade`.
**Repro (offline, paper).** Buy 1.0 SOL, then `gather(sell_position(p,"SL"), sell_position(p,"MANUAL"))` with a 50ms stubbed quote: final SOL `10.4450` vs correct `9.7225`; `trades` has 2 SELL rows, `trade_outcomes` has 1; `_status.losses == 2`. Analytics and learner now disagree with each other.
**Failure scenario.** Jon clicks Close in the dashboard during the same 10s window the trader decides SL. Paper: balance inflated by one full position. Live: PnL, win/loss, drawdown, and the risk governor's loss streak all count the trade twice, on a signature that never landed.
**Fix.** In `sell_position`: `pos = state.mark_closing(address)`; if it returns None (already closing/absent) return immediately. Do this synchronously before the first `await`. Remove the `or position.get("tokens_out")` fallback in `paper_broker.sell:235` (a zero balance must mean "nothing to sell", not "sell what the position says"). Test: item 4 in §3.

### F2 — **critical** — Position bookkeeping is not atomic with the chain action; restart or `--reload` between send and record loses live tokens or duplicates paper state
`bot/sniper.py:167-200`, `bot/state.py:76-103`, `bot/paper_broker.py:188-193`, `START.bat:8`, `api/server.py:53-71`
**What is wrong.** Live buy: `send_raw_transaction` at `:168`, then `state.add_position` at `:200`, which itself is three separate SQLite connections (`save_position`, `save_trade`, `save_trade_features`). Nothing is persisted before the send. Paper buy: `_persist()` (SOL debited, token balance written) at `paper_broker.py:193` happens *before* `state.add_position`. `lifespan` never stores or cancels its tasks, so on shutdown they are simply dropped mid-await. `START.bat` runs uvicorn with `--reload`, which restarts the worker on any `.py` save.
**Failure scenario.** (a) Jon edits a file, or hits Ctrl+C, while a live snipe is between `:168` and `:200`: SOL spent, tokens in the wallet, no position, no trade row, `_sniped` gone. The trader will never watch or sell it. (b) Same window in paper: `paper_token_balances` has a balance with no position: SOL gone from the paper account, tokens unsellable, `paper_realized_pnl_sol` permanently wrong. (c) Crash between `_persist` in `sell` and `remove_position`: position remains, balance is 0; on restart the F1 fallback re-sells it and re-credits SOL.
**Fix.** Write an `intent` row (`positions` with `status='pending'`, `tx_sig`, `decision_id`) *before* sending; update to `open` after send (and `confirmed` after confirmation, see F4). Wrap `add_position`'s three writes in one connection/transaction. On startup, reconcile: `pending` positions get their signature checked; paper token balances without a position and positions without a balance are logged as WARN and quarantined, not silently kept. Store task references and cancel/await them in `lifespan` shutdown. Drop `--reload` from `START.bat` and every README/GUIDE run line.

### F3 — **high** — A token with no Jupiter route is held forever, silently, and each one permanently consumes an open-position slot
`bot/trader.py:57-59`, `:100-101`, `:181-183`, `bot/risk_governor.py:296-309`
**What is wrong.** `get_token_price` returns `None` on any 4xx/5xx/timeout/no-route and `check_position` returns without logging. There is no counter, no `last_price_at`, no escalation. `sell_position` live path also returns on quote error "keeping position". `can_open_new_position()` counts `len(state.get_positions())`, so zombies count against `RISK_MAX_OPEN_POSITIONS=5`.
**Failure scenario.** Five rugs (the normal outcome for pump.fun tokens) and the bot is at max-open forever. Every subsequent candidate is refused with `max_open_positions=5 reached`, which the scanner emits via `print` to a console window only. Dashboard shows five positions with a stale `pnl_pct`, `/status` shows `active: true`. Jon sees "the bot stopped trading" with no log line saying why. Also: `None` for "Jupiter is down" and `None` for "token rugged" are indistinguishable, so a Jupiter outage of one hour looks identical to a rug.
**Fix.** Distinguish the cases: `get_token_price` returns `(price, err)` where err ∈ {`no_route`, `http_4xx`, `http_5xx`, `timeout`}. Track `price_missing_since` and `price_error` on the position; log WARN once at 60s and once at 10 min; after `N` consecutive `no_route` results mark the position `status='stranded'` (excluded from the open-slot count, shown red in the dashboard, Telegram alert). Never let `RISK_MAX_OPEN_POSITIONS` be exhausted by positions the bot cannot price.

### F4 — **high** — Buys and sells are recorded from the quote, not the chain; no confirmation step; `_sniped` dedup has a race and does not survive restart
`bot/sniper.py:53`, `:84`, `:146`, `:167-174`, `:199`, `bot/trader.py:203-209`, `bot/alpha_source.py:535`
**What is wrong.** `tokens_out = quote.outAmount` (`:146`) and `pnl_sol = amount_sol * pnl/100` (`trader.py:209`) are quoted values; nothing calls `confirm_transaction` or reads the actual fill. `max_retries=3` retries the same signed bytes at the RPC (idempotent, fine) but the tx can still expire unlanded. `_sniped` is checked at `:53` and added at `:84`/`:199`; between them is a Jupiter round trip (up to 8-10s), so scanner + alpha + manual API can all buy the same mint. `_sniped` is in-memory only and never consulted against `state._positions`; the alpha poller's `seen_mints` (`alpha_source.py:535`) is per-poll, so after a restart every currently-held alpha token that still passes the gate is bought again on the first poll.
**Failure scenario.** Tx dropped: a phantom position whose "tokens" do not exist; on SL the sell tx fails on-chain but is recorded as a sell (F1 mechanism). Tx landed with a worse fill: entry price and PnL are wrong by the slippage, feeding the learner and governor. Restart: duplicate position for a held token, two open `trade_features` rows, the sell closes only one.
**Fix.** Add `_sniped.add(address)` *before* the first await, remove it on failure. Seed `_sniped` from `state._positions` at startup, and check `address in state._positions` in `execute_snipe`. After send: `await rpc.confirm_transaction(sig, commitment="confirmed")` with a bounded wait; on timeout mark the position `pending` (F2) and let a reconciler resolve it. Read the actual token balance delta (`getTokenAccountBalance` before/after) to set `tokens_out` and `entry_price`.

### F5 — **high** — Mode switch with open positions: `sell_position` routes by current `PAPER_MODE`, not by the position's `paper` flag
`bot/trader.py:117`, `bot/paper_broker.py:235`, `bot/database.py:307`
**What is wrong.** Positions carry `paper` and it is persisted, but `sell_position` branches on `is_paper_mode()` only.
**Failure scenario.** Jon paper-trades for a week, then sets `PAPER_MODE=false, CONFIRM_LIVE=YES` with three paper positions still open. The trader now tries to *live-sell* tokens that were never bought: Jupiter quote 4xx (no balance) or a swap that fails on-chain, recorded as a sell (F1/F4). Reverse direction: live positions get "sold" by the paper broker at a fallback price; the real tokens stay in the wallet, unwatched.
**Fix.** In `sell_position`: `if position.get("paper") != is_paper_mode(): log WARN "mode mismatch, refusing"; return`. At startup, if any restored position's `paper` disagrees with the current mode, log at WARN and refuse to start auto-trading until resolved.

### F6 — **medium** — Copier never picks up wallet changes while connected; both WebSocket consumers have no staleness detection
`bot/copier.py:30-53`, `bot/scanner.py:36-58`
**What is wrong.** `run_copier` reads `wallets` once per (re)connect and only sends `logsSubscribe` inside the connect block. `POST /wallets/watch` mutates `state._watched_wallets` but nothing signals the copier; the new wallet is subscribed only after the *next* disconnect, which on a healthy connection never comes. `DELETE` likewise leaves the subscription live (harmless only because of the `accountKeys` bug Phase 1 found). Both consumers rely on the `websockets` library's keepalive ping (documented default 20s/20s) to detect a dead TCP peer; neither detects an open connection that has stopped delivering data (PumpPortal degraded, RPC node stuck). There is no `last_message_at`, no idle watchdog, no backoff, no reconnect counter.
**Failure scenario.** Jon adds a wallet at 9pm; the copier is silently not watching it until the RPC drops the connection at 3am. PumpPortal stalls: the scanner stays "connected" indefinitely with zero tokens; the dashboard scanner tab is just empty.
**Fix.** Track `state._health["scanner_last_msg_at"]`, `copier_last_msg_at`; wrap `ws.recv()` in `asyncio.wait_for(..., timeout=IDLE_SECONDS)` and force a reconnect on idle; expose these in `/status` (see F8). Have the copier wait on an `asyncio.Event` set by `watch_wallet`/`unwatch_wallet` and (re)subscribe in place, or simply reconnect.

### F7 — **medium** — Synchronous SQLite on the event loop in the hot path, and a dashboard poll that triggers a full learner recompute every 3s from a thread
`bot/scanner.py:88-126`, `bot/risk_governor.py:149-155`, `bot/learner.py:705-708`, `bot/database.py:195-238`, `dashboard/src/App.jsx:584-602`
**Measured (Linux, temp DB with 300 closed trades).** Per scanner WebSocket message: **9 `sqlite3.connect` calls, ~10.5ms median** (`get_source_adjustment`, `apply_source_adjustment` again, `get_effective_min_score`, `should_allow_auto_entry`, `check_before_buy` → `evaluate` → 300-row JOIN + Python sort + cooldown read/write). `update_from_history`: **19 connections, ~26ms**. Windows with real fsync per commit will be several times slower.
**What is wrong.** All of it runs on the event-loop thread, so the trader's 10s tick, the API, and the sniper's own awaits queue behind it. Worse: `GET /learning` is a sync `def` endpoint → FastAPI runs it in a threadpool → `get_learning_summary()` calls `update_from_history()` (19 connect/commit cycles) → the dashboard calls it **every 3 seconds** (`App.jsx:602`). That is a second thread writing `learned_weights` every 3s while the loop thread writes `positions`/`trades`; on contention `sqlite3` blocks up to its 5s busy timeout, on the event loop. `save_trade(SELL)` also runs `record_exit_from_sell → on_trade_closed → update_from_history + evaluate` synchronously inside the trader.
**Failure scenario.** A pump.fun launch burst plus a dashboard tab open: scanner handling lags, `newToken` messages arrive stale, the trader's SL tick is delayed, and the only symptom is "the bot feels slow".
**Fix.** Cache the learner/governor reads: `evaluate()` and the adjustments are only invalidated by a closed trade or the 300s refresh, so memoize them in-process with an `invalidate()` called from `on_trade_closed`. Make `GET /learning` return the cached summary, not recompute. Move `update_from_history` off the loop (`asyncio.to_thread`) and give the DB a single long-lived connection per thread (no `PRAGMA journal_mode` per call). Do not `await notify_*` or `await snipe_callback` inline in the WebSocket consumer; push candidates onto an `asyncio.Queue` consumed by a separate task so the feed is never blocked by Jupiter/Telegram.

### F8 — **medium** — No task supervision, no health signal; `GET /status` cannot distinguish healthy-quiet from dead
`api/server.py:53-66`, `bot/state.py:36-43`, `:145-175`
**What is wrong.** Six `asyncio.create_task` calls, references discarded, no `add_done_callback`. Reading the loops: every body is inside `try/except Exception` with only `await asyncio.sleep` and trivial `state.get_*` calls outside (`trader.py:45`, `copier.py:30-34`, `alpha_source.py:716`, `server.py:90`, `:116`), so in practice they exit only on `CancelledError` or a bug inside an `except` handler. The documented CPython hazard (a task with no strong reference may be garbage-collected) is real but unlikely here because pending sleeps hold the task alive. The practical problem is the inverse: nothing can *tell* whether a task is alive, and `status.active` is just the pause flag. If a task did die, the only output would be "Task exception was never retrieved" on stderr at GC time. `_status` counters (`trades_today`, `wins`, `losses`, `total_pnl_sol`) are in-memory and reset to 0 on every restart, while `/analytics` reads the DB, so the two panels disagree after any restart; `trades_today` also never rolls over at midnight.
**Fix.** `state._tasks = {name: task}`; `task.add_done_callback(lambda t: state.log("ERROR", f"task {name} died: {t.exception()}"))` and optionally restart it. Add `/health` (or fields on `/status`): per-task `alive`, `scanner_last_msg_at`, `copier_last_msg_at`, `trader_last_tick_at`, `jupiter_consecutive_errors`, `positions_stranded`, `db_path`, `log_path`. Derive `trades_today` from the DB with a UTC date filter.

### F9 — **medium** — Import-time side effects in `state.py`; positions lose half their fields on reload
`bot/state.py:22`, `:28-30`, `:46`, `bot/database.py:253-309`
**What is wrong.** `init_db()` and `load_all_positions()` run at import. Any test or script that imports `bot.paper_broker` or `bot.state` touches `data/maineiac.db` (the shipped DB's mtime updated when I ran the suite). The `positions` table lacks `source`, `copy_wallet`, `alpha_score`, `market_cap`, `filter_score`, `liquidity`, `curve_pct`, `quote_fallback`, so a restored position has none of them; `notify_sell`, the dashboard, and any future per-source exit logic see `source=None`.
**Fix.** Move initialization into `state.load()` called from `lifespan`. Store the position dict as a JSON `extra` column (or add the columns) so `load_all_positions()` returns what `add_position()` saved; test with a round-trip (item 7 in §3).

### F10 — **idea** — `gather(return_exceptions=True)` swallows every exception from `check_position`/paper `sell_position`
`bot/trader.py:39-40`, `:117-147`
**What is wrong.** The paper sell path has no `try`; a `sqlite3.OperationalError` in `_persist`, `save_trade`, or `remove_position` propagates out of `check_position` into `gather`, which discards it. In-memory broker state has already changed (`_sol += sol_out`, balance zeroed) but the DB has not, and the position remains, so the next tick re-sells (F1 fallback).
**Fix.** Iterate the `gather` results and `state.log("ERROR", ...)` each exception with the position address. Give the paper path the same `try/except` shape as the live path, and make `_persist` + `save_trade` + `remove_position` a single transaction (F2).

## 3. Smallest test harness for the money path

**Principle.** Do not mock `httpx`/`solana` by patching internals; give each module one injectable seam and keep every test offline and under 100ms.

**Seams to add (about 15 lines of production code):**
1. `bot/sniper.py`, `bot/trader.py`, `bot/paper_broker.py`: a module-level `HTTP_TRANSPORT: httpx.AsyncBaseTransport | None = None`, passed as `httpx.AsyncClient(timeout=..., transport=HTTP_TRANSPORT)`. Tests set `httpx.MockTransport(handler)` that serves recorded Jupiter JSON by URL/params.
2. `bot/sniper.py`: `async def _send_signed_tx(tx_bytes: bytes) -> str` wrapping `AsyncClient(RPC_URL).send_raw_transaction`; `trader.py` calls the same function. Tests monkeypatch it to return a fake signature or raise.
3. `bot/sniper.py`: replace `:174` with `compute_entry_price(buy_sol, out_amount)` from `paper_broker` so both modes share one formula.
4. `bot/trader.py`: `check_position(position, price_fn=get_token_price)`; `run_trader` passes the default.
5. `bot/state.py`: move import-time work into `load()`; add `reset_for_tests()` that clears `_positions`, `_tokens`, `_logs`, `_watched_wallets`, resets `_status`; `bot/sniper.py`: `reset_for_tests()` clears `_sniped`; `bot/paper_broker.py`: `broker.reset_for_tests()`.
6. `bot/scanner.py`: `handle_token(msg, ws, snipe_callback)` already takes a dict; no change needed. `bot/copier.py`: same for `handle_wallet_tx`.

**Fixtures (`fixtures/`):**
- `pumpportal_newToken.json`: one recorded message with the real field set (`signature, mint, traderPublicKey, txType:"create", initialBuy, solAmount, bondingCurveKey, vTokensInBondingCurve, vSolInBondingCurve, marketCapSol, name, symbol, uri, pool`). Record it once from the live feed with a 10-line script; commit the JSON.
- `jupiter_quote_buy.json` / `jupiter_quote_sell.json`: real `/swap/v1/quote` responses (`inputMint, inAmount, outputMint, outAmount, otherAmountThreshold, swapMode, slippageBps, priceImpactPct, routePlan`), recorded for one token so buy and sell are mutually consistent.
- `jupiter_swap.json`: a real `/swap/v1/swap` response (`swapTransaction` base64, `lastValidBlockHeight`); signing is exercised with a throwaway `Keypair()`.
- `solana_logsNotification.json`: one real `logsSubscribe` notification for a Jupiter swap by a known wallet.

**Common fixture (`tests/conftest`-style base class):** temp `DB_PATH` (the pattern `test_learner.py:40-51` already uses), `PAPER_MODE=true`, `state.reset_for_tests()`, `sniper.reset_for_tests()`, `TELEGRAM_BOT_TOKEN=""`, `HTTP_TRANSPORT` = MockTransport over the fixtures.

**First eight tests, in order:**
1. `test_live_entry_price_units_match_trader_probe` — feed `jupiter_quote_buy.json` to the live entry-price formula, and a probe quote at the *same* price to `get_token_price`'s formula; assert `|pnl_pct| < 1`. **Fails today with pnl = -100.00%** (repro in `scratchpad/repro_units.py`). This is the test that would have caught `sniper.py:174` vs `trader.py:96-97`.
2. `test_handle_token_maps_recorded_newToken` — run `scanner.handle_token` on the fixture with a recording `snipe_callback`; assert the token dict fields, that `0 <= curve_pct <= 100`, and whether `snipe_callback` fired at default `MIN_SCORE`. Pins the current "cannot auto-snipe from pump.fun" behaviour so a future change is deliberate.
3. `test_execute_snipe_concurrent_same_mint_buys_once` — `gather(execute_snipe(t), execute_snipe(t))` with a 50ms transport delay; assert one position, one BUY row, one paper debit.
4. `test_sell_position_concurrent_close_sells_once` — the F1 repro as a test: one SELL row, one outcome, SOL credited once, `_status.losses == 1`.
5. `test_live_snipe_send_failure_creates_no_position` and `test_live_snipe_success_persists_before_and_after_send` — `_send_signed_tx` raises / returns; assert `positions` and `_sniped` state; after F2, assert a `pending` row exists before the send.
6. `test_check_position_no_price_escalates` — `price_fn` returns `None` 30 times; assert a WARN log after the threshold and the position marked stranded (spec for F3; write it failing).
7. `test_restart_roundtrip_preserves_position_fields` — `add_position({... source:"copy", copy_wallet:"W"})`, then `load_all_positions()`; assert equality. Fails today (F9).
8. `test_sell_refuses_mode_mismatch` — position `paper=True` under `is_paper_mode()==False`; assert no sell, WARN logged, position kept (F5). Optional ninth: `test_copier_recorded_logsNotification_triggers_copy` to document the dead path Phase 1 found.

Add `python -m unittest discover -s tests` to a `.github/workflows/test.yml` on push; two seconds of CI is the whole cost.

## 4. 2am observability: the minimal decision record

**Today:** `state.log` is a 200-entry deque plus `print`; all scanner/alpha/copier gate decisions are `print` only, so the dashboard log tab never shows *why* a token was skipped; nothing is written to disk; nothing links a candidate to its later exit. If the `cmd /k` window from `START.bat` is closed, the history is gone.

**Minimal change (two pieces):**

1. **File log.** Python `logging` with a `RotatingFileHandler` at `data/logs/bot.jsonl` (JSON lines, 20MB × 5). Route `state.log` and every `print` in `scanner/copier/trader/sniper/alpha_source` through it. Keep the deque for the dashboard. One afternoon.

2. **Decision record.** One SQLite table `decisions` (or the same JSONL stream with `kind="decision"`), one row per event, keyed by a `decision_id` (uuid4) minted when a candidate is first seen and carried in the token dict → position dict → `trades.decision_id` → `trade_features.decision_id`:

| field | meaning |
|---|---|
| `ts` | UTC ISO |
| `decision_id` | uuid; same across the candidate's life |
| `event` | `candidate` · `gate` · `buy_attempt` · `buy_sent` · `buy_confirmed` · `price_tick` · `exit_signal` · `sell_attempt` · `sell_sent` · `sell_confirmed` · `error` |
| `mint`, `symbol`, `source` | identity; `source` ∈ pump.fun/alpha/copy/manual; `copy_wallet` when copy |
| `mode` | paper/live/devnet |
| `filter_score`, `learn_adj`, `score`, `gate_min_score` | the arithmetic that produced the decision |
| `reasons` | JSON list from `score_token` plus `learn ±x` |
| `allowed`, `block_reason` | `paused`, `source_cooldown`, `risk_governor_paused: …`, `max_open`, `below_gate`, `honeypot`, `already_sniped`, `insufficient_paper_sol` |
| `governor` | JSON snapshot: `drawdown_sol, loss_streak, size_multiplier, max_open, open_count` |
| `amount_sol_requested`, `amount_sol_after_governor` | sizing |
| `quote_in`, `quote_out`, `slippage_bps`, `quote_fallback` | what Jupiter said (or that it did not answer) |
| `tx_sig`, `tx_status` | `sent` / `confirmed` / `failed` / `expired` |
| `price`, `pnl_pct`, `price_error` | for `price_tick` (log every Nth tick, and every tick where `price_error` is set) |
| `exit_reason` | TP / SL / MANUAL / STRANDED |
| `err` | exception text |

With this, "what happened to XYZ at 2:13am" is `SELECT * FROM decisions WHERE mint=? ORDER BY ts`, and "why did the bot stop buying" is `SELECT block_reason, count(*) FROM decisions WHERE event='gate' AND ts > ? GROUP BY 1`. Both queries can back a dashboard tab later; the table is the minimal change.

Add `/health` per F8 so Telegram can be pinged when `scanner_last_msg_at` is older than 5 minutes or a task is dead.

## 5. Disagreement with Phase 1

Phase 1 is accurate on the facts I could verify; the sharpenings are:

- **Task death is the wrong frame.** Phase 1 (1.4) says the loops "rarely die". Reading every loop, they cannot die from an `Exception` at all; only `CancelledError` or a bug inside an `except` handler can end them. The operational risk is silent *stall* (F3, F6), not death, and the fix is health signals rather than a restart supervisor.
- **Double sell in live mode is not "fine".** Phase 1 (step 6) says in live "the second sell either fails (fine) or double-sells". Because `send_raw_transaction(skip_preflight=True)` returns a signature for a tx that will fail on-chain and nothing confirms, the second sell is *recorded* as a successful sell: PnL, wins/losses, drawdown and the governor's streak are all double-counted (F1).
- **Restart consistency is worse than "only `_sniped` is lost".** Step 7 covers `_sniped` and the missing columns; it misses that paper buys persist balances before positions and paper sells persist balances before removing positions, so any interruption produces orphan balances or re-sellable positions (F2, F10), and that a mode switch with open positions routes them through the wrong broker (F5).
- **Hot-path DB cost is higher than stated, and the dashboard is the bigger offender.** Phase 1 says "4–6 synchronous SQLite round-trips" per message; measured 9 connections (~10ms on Linux). More important, the dashboard's 3s poll of `/learning` runs a full `update_from_history` (19 connections) in a threadpool thread concurrently with loop-thread writes (F7); lock contention from that is a likelier stall source than message bursts.
- **"Position is removed only after a successful send (good)"** — the ordering praise in step 6 is half right: for sells it is correct to remove after send; for buys nothing is persisted *before* the send, which is the actual restart hazard (F2).
