# Agent 2: Adversarial Security Audit

Scope: read-only review of `Maineiac-Snipe` at commit `cc1876b`. Threat model: the owner's machine, every website he visits, every token deployer, every wallet he copies, and every third-party feed are hostile. Line numbers below are from the files as they exist at this commit (verified with `grep -n`; several Phase 1 references for `trader.py` / `copier.py` do not match the real files, see section 4).

Tests run: `python -m unittest discover -s tests` (73 pass). Two throwaway scripts in the scratchpad: a numeric reproduction of the entry-price units bug, and a FastAPI `TestClient` reproduction of which endpoints a cross-origin "simple request" can reach. No repo file other than this one was touched.

---

## 1. Verdict

This bot should not be pointed at mainnet with a funded key in its current state, and the reason is not any single exotic exploit: it is that nothing between the wallet and the market is actually load-bearing. The "safety" filters score the *absence* of data as safety (PumpPortal's `newToken` payload carries none of the four fields the scorer reads), LP lock is never checked on-chain, `is_honeypot()` cannot return `True` for any real feed, the live path signs and broadcasts with `skip_preflight=True` and never confirms, the position it then tracks is priced in lamports while the trader compares it against SOL (a 1e9 mismatch that makes every live position stop-loss on its first 10-second tick), and there is no hard cap on position size, exposure, or daily loss anywhere in the code. The API that can trigger all of this is unauthenticated, and two of its money/state-mutating endpoints are reachable by a plain HTML form from any website. The dual `PAPER_MODE`/`CONFIRM_LIVE` gate is genuinely sound and is the only thing standing between the current code and a drained hot wallet; everything past that gate is unsafe.

---

## 2. Findings (ranked)

### F1. **critical** — Live entry price is stored in lamports/raw-unit; trader compares against SOL/raw-unit. Every live position stop-losses on its first tick.

- `bot/sniper.py:174` — `entry_price = (buy_sol * 1e9) / out_amount` (lamports per raw token unit).
- `bot/trader.py:96-97` — `sol_out = int(data["outAmount"]) / 1e9; return sol_out / 1_000_000` (SOL per raw token unit).
- `bot/trader.py:61` — `pnl_pct = ((current_price - entry) / entry) * 100` compares the two directly.
- `bot/trader.py:209` — `pnl_sol = amount_sol * (pnl / 100)` records that fictional -100% as a real loss.

Reproduced numerically (scratchpad `units.py`): with price unchanged, `entry=1e-3`, `current=1e-12`, ratio `1e9`, `pnl_pct = -100.000000`, `STOP_LOSS fires on first tick: True`. Paper (`paper_broker.py:36-38` `compute_entry_price = sol_spent / tokens_out`) and devnet paths use SOL consistently, so this is invisible in every mode the author has run.

How it fails: each live buy is followed ~10 s later by a forced sell at `SLIPPAGE_PERCENT=15` (`trader.py:169`), paying pump.fun/Jupiter fees, priority fee, and up to 15% slippage on both legs. The recorded -100% then poisons `state.record_trade`, `trade_outcomes`, the learner, the equity curve and the risk governor, so after three live trades the governor trips (`RISK_LOSS_STREAK=3`), the dashboard says the wallet lost 100% of each stake, and nobody can tell what actually happened on-chain.

Fix: one unit everywhere. Store `entry_price_sol_per_raw = buy_sol / out_amount` in `sniper.py:174`; add an assertion in `check_position` that `entry` and `current_price` are within 1e3x of each other on the first tick and refuse to act (log CRITICAL, freeze the position) if not. Add a unit test that drives a fake Jupiter quote through `execute_snipe` then `check_position` and asserts `abs(pnl_pct) < 1`.

### F2. **critical** — There is no hard loss cap of any kind, and the one soft brake is bypassable four ways.

- `bot/sniper.py:61` — `buy_sol = amount_sol or BUY_AMOUNT_SOL`; no upper bound, no wallet balance check (`grep get_balance|getBalance` over `bot/ api/` returns nothing).
- `api/server.py:145,198` — `amount_sol: float | None` is passed straight through; `POST /snipe` with `{"address": X, "amount_sol": 500}` is accepted.
- `bot/state.py:39,184-190` — `trades_today` never resets; `total_pnl_sol` is never compared to anything.
- `bot/risk_governor.py:330-351` — `check_before_buy(auto=False)` (the manual path, `sniper.py:68`) skips the `paused_auto` check; only the max-open check applies, and since F1 closes every live position in 10 s, the open count never reaches `RISK_MAX_OPEN_POSITIONS`.
- `bot/risk_governor.py:163,337` — `RISK_GOVERNOR_ENABLED=false` returns `(True, "governor_disabled", 1.0)`; the floor multiplier is 0.25, never 0.
- `bot/risk_governor.py:149-152` + `bot/database.py:599-617` — drawdown/streak come from *recorded* PnL (`get_joined_closed_trades`, no `mode`/`is_sim` filter), not from the wallet. Because live PnL is fictional (F1), the governor measures the bug, not the market.

Fix: a `MAX_POSITION_SOL`, `MAX_TOTAL_EXPOSURE_SOL`, and `MAX_DAILY_LOSS_SOL` enforced in `execute_snipe` *before* the paper/live branch, computed from on-chain wallet balance at startup and after each fill (`getBalance` + token accounts), persisted with a UTC day key, and not disableable by env. Reject `amount_sol > MAX_POSITION_SOL` at the API with 400.

### F3. **high** — The safety filters are fed no data. A rugger passes them by existing.

- `bot/scanner.py:74-77` — reads `holderCount`, `lpLocked`, `buyTax`, `sellTax` from the PumpPortal message.
- PumpPortal's `subscribeNewToken` payload contains `signature, mint, traderPublicKey, txType, name, symbol, uri, initialBuy, solAmount, bondingCurveKey, vTokensInBondingCurve, vSolInBondingCurve, marketCapSol` and nothing else. Verified against the Go client's `NewPairResponse` struct on [pkg.go.dev (codingsandmore/pumpfun-portal)](https://pkg.go.dev/github.com/codingsandmore/pumpfun-portal) and the example payload in [pumpdevio's walkthrough](https://medium.com/@pumpdevio/pump-fun-api-real-time-websocket-streaming-with-python-token-launches-trades-whale-tracking-2b3979fc26bb). PumpPortal's own docs page was blocked by the egress proxy, so "no field named X exists" rests on those two mirrors.
- `bot/filters.py:40` — `lp_locked` is a dict lookup; nothing in the repo ever queries an LP mint, a locker program, or a pool account.
- `bot/filters.py:149-165` — `is_honeypot()` needs `sell_tax >= 90` or both taxes `> 25`; with taxes always `0` it is `False` for every token from every source (`alpha_source.py:431-435` hardcodes zeros; `copier.py` never sets them; `server.py:190-197` never sets them).
- `dashboard/src/App.jsx:128` — renders a blue "0% TAX" badge whenever `buy_tax === 0 && sell_tax === 0`, i.e. on every pump.fun token, and `:126` would render "LP🔒" if any feed ever sent `lpLocked: true`, which the bot would trust blindly.

What an LP check would need to look at: bonding-curve tokens live in the Pump program `6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P`; there is no LP to lock (the curve *is* the liquidity) and the rug vector is the creator's `initialBuy` share plus dumping, which *is* in the payload (`initialBuy / vTokensInBondingCurve`) and is ignored. Post-migration, pump.fun moves liquidity to PumpSwap and burns the LP tokens ([pump-public-docs PUMP_PROGRAM_README](https://github.com/pump-fun/pump-public-docs/blob/main/docs/PUMP_PROGRAM_README.md): "the liquidity from the bonding curve is migrated to PumpSwap ... The LP tokens received from the PumpSwap pool are then burnt"), so "LP locked" is trivially true for migrated pump tokens and meaningless as a discriminator; for Raydium/other pools the check is LP-mint supply vs. burned/locked balance, which nothing here does. A `lp_locked` boolean is the wrong abstraction for both cases.

Fix: delete the tax/LP branches or make them fail-closed (`None` = unknown = no points, not `0` = 15 points). Score creator share (`initialBuy/vTokens`), `vSolInBondingCurve`, and creator-wallet history via RPC (`getSignaturesForAddress` on `traderPublicKey`). Remove the "0% TAX" badge until the value is real.

### F4. **high** — Fire-and-forget execution: `skip_preflight=True`, no confirmation, position state derived from the quote, on both legs.

- `bot/sniper.py:167-174` — `send_raw_transaction(..., TxOpts(skip_preflight=True, max_retries=3))`, then `tokens_out = out_amount` from the *quote*, `tx_sig` recorded, position saved. No `confirm_transaction` / `getSignatureStatuses` / `getTransaction` anywhere in `bot/` or `api/` (grep confirmed).
- `bot/trader.py:203-205, 227` — same on the sell; `state.remove_position(address)` runs after the RPC *accepts the bytes*, not after the swap lands.
- `bot/trader.py:40` — `asyncio.gather(..., return_exceptions=True)` swallows any exception from `check_position`/`sell_position` without logging.

How it fails: dropped or expired buy tx = a phantom position the trader then "sells" (sell quote fails because the wallet holds zero tokens, position kept forever, log says "sell quote failed"). Dropped sell tx = position deleted from memory and DB while the tokens sit in the wallet with no tracker. Sandwiched fill at 15% slippage = `tokens_out` overstated, later sell of `tokens_to_sell` fails on insufficient balance. Every one of these looks like a one-line WARN in a 200-line in-memory deque.

Fix: after send, poll `getSignatureStatuses` until `confirmed` (bounded, ~30 s), then read the real token delta from `getTransaction` `postTokenBalances`, and only then create/remove the position. Keep `skip_preflight` only if you also simulate the tx yourself; otherwise turn it off.

### F5. **high** — Unauthenticated local API; two mutating endpoints are reachable from any website via a plain HTML form; DNS rebinding reaches all of them.

- `api/server.py:133-138` — CORS allows `localhost:5173/3000`. There is no auth, no Host check, no CSRF token, no content-type requirement.
- `api/server.py:225` `POST /positions/{address}/close` — no body param. `api/server.py:315` `POST /learning/sim-replay` with `body: SimReplayRequest | None = None`. `api/server.py:280` `POST /learning/refresh`, `:303` `POST /learning/digest` — no body.

Reproduced with FastAPI 0.141 `TestClient` (scratchpad `csrf_test.py`, endpoint signatures copied verbatim): form-encoded POST to `/positions/SomeMint/close` from `Origin: https://evil.example` → **200, handler executed**; an empty `application/x-www-form-urlencoded` POST to `/learning/sim-replay` → **200, `run_replay()` with defaults executed**. These are CORS "simple requests": the browser sends them without preflight and the server acts before CORS is ever consulted. I also tested the classic FastAPI bypass (JSON body sent with *no* Content-Type via an empty-type `Blob`) against `/snipe` and `/learning/sim-replay` with a JSON body: both returned **422** on FastAPI 0.141, so `/snipe` and `/bot/toggle` are protected by preflight today. That protection is a property of the current FastAPI version, not of this code, and `requirements.txt` pins nothing (`fastapi>=0.120`).

DNS rebinding: a page at `attacker.example` whose A record flips to `127.0.0.1` after a short TTL can then make *same-origin* requests to `http://attacker.example:8000/...`, which uvicorn happily serves (no Host validation). That gives full read (`/status` reveals `trading_mode: live`, `/positions`, `/logs`) and write (`/snipe` with any `amount_sol`, `/bot/toggle`, `/wallets/watch`) access. `--host 0.0.0.0` (not in any doc, but one flag away) would remove even the rebinding step for anyone on the LAN.

Fix: require `Authorization: Bearer <API_TOKEN>` (random, generated into `.env` on first run) on every non-GET route; reject requests whose `Host` is not `127.0.0.1:8000`/`localhost:8000`; require `Content-Type: application/json` on all POSTs (turn form posts into 415); bind explicitly to `127.0.0.1`. The Vite proxy (`dashboard/vite.config.js`) can inject the header so the dashboard keeps working.

### F6. **high** — Private key handling: plaintext in `.env`, exported from Phantom, module-global for the process lifetime, behind an unpinned dependency tree, run as Administrator.

- `bot/config.py:12` — `PRIVATE_KEY = os.getenv(...)` at import; lives in `bot.config` for the life of the process, readable by any imported module.
- `bot/sniper.py:30-42` — decodes on every buy and sell. The `ValueError(f"Could not load wallet keypair: {e}...")` message contains only the underlying exception text; `base58`/`solders` errors do not echo the input, so I found **no path by which the key itself reaches `state.log`, `/logs`, Telegram, or SQLite**. Grep for `PRIVATE_KEY` outside `config.py`/`sniper.py` returns nothing. This part is clean.
- `requirements.txt` — ten packages, all `>=`, no hashes, no lockfile; `anchorpy` and `aiohttp` are never imported (grep confirmed) but are installed and importable. `dashboard/package.json` is `^` ranges with no lockfile committed.
- `GUIDE.md:66` — instructs exporting the Phantom private key; `GUIDE.md:192` — "Open PowerShell as Administrator" to run the bot.

How it fails: a compromised release of any of the ten packages (or their transitive deps) runs with Administrator rights, `import bot.config` away from a base58 secret key, and `.env` is a known filename in a known folder (`C:\Downloads\maineiac-snipe\...`, GUIDE.md:196). The GUIDE's "1-2 SOL maximum" (`:84`) is the only real mitigation and it is advisory.

Fix: pin exact versions with hashes (`pip-compile --generate-hashes`), delete `anchorpy`/`aiohttp`, commit `package-lock.json`. Drop the Administrator instruction. Load the key inside `_load_keypair` from an OS keyring / DPAPI-protected file rather than a process-global, zero it after signing, and keep the hot wallet at the size of one day's max loss with everything else in Phantom.

### F7. **medium** — A rugged or de-routed token is held forever and silently; any Jupiter outage does the same; and the Jupiter calls send no API key.

- `bot/trader.py:58-59` — `if current_price is None: return`; `bot/trader.py:100-101` — every quote failure (no route, 401, 429, timeout) becomes `None`. No counter, no "no price for N ticks" exit, no time-based exit, no log line.
- `bot/config.py:58-59` — `https://api.jup.ag/swap/v1/*`; `grep x-api-key` over `bot/ api/ .env.example` returns nothing.
- `bot/paper_broker.py:148-150, 180` — when the quote fails in paper mode, the broker invents a fill at 1e6 tokens/SOL and logs it at INFO.

What I could verify about the key requirement: Jupiter's docs (search snippets from [developers.jup.ag swap/v1/swap](https://developers.jup.ag/docs/api-reference/swap/v1/swap) and the [lite-api migration page](https://dev.jup.ag/portal/migrate-from-lite-api)) say `api.jup.ag` requests should carry `x-api-key` and that `lite-api.jup.ag` is deprecated; a second snippet ([portal setup](https://developers.jup.ag/docs/portal/setup)) says keyless requests to `api.jup.ag` are accepted at 0.5 requests/second. All three Jupiter domains are blocked from this sandbox, so **whether keyless requests 401 or are merely throttled in Sept 2026 is unverified**. Either outcome is bad here: at 0.5 RPS, five open positions polled every 10 s plus paper-broker quotes already saturate the budget, and every throttled call is a `None` that the trader treats as "nothing to do".

Fix: track consecutive `None`s per position; after N (e.g. 6 = 1 minute) escalate to WARN and attempt a market sell with high slippage; after M, mark the position `STRANDED` in the DB and Telegram it. Add `JUPITER_API_KEY` to `.env.example` and send it. Make the paper fallback fill a WARN and mark the position `quote_fallback=True` in the DB so it is excluded from learning.

### F8. **medium** — Sim, paper and live history are one pool for the learner and governor, and the sim "wipe" uses `LIKE 'sim_%'` where `_` is a wildcard.

- `bot/database.py:599-617` — `get_joined_closed_trades` has no `mode`/`is_sim` predicate; `risk_governor.py:152` and `learner.py:299` consume it directly. Twenty synthetic sim trades or months of paper history therefore set the live governor's drawdown baseline and loss streak, and the equity curve starts from `PAPER_STARTING_SOL` even in live mode (`risk_governor.py:33-35`).
- `bot/database.py:663, 692, 706, 712, 719-721` — `token_address LIKE 'sim_%'`, `tx_sig LIKE 'sim_%'`, `reason LIKE 'SIM_%'`. In SQLite `_` matches any single character and `LIKE` is case-insensitive for ASCII; proved in the scratchpad: `LIKE 'sim_%'` matched `simX9pumpREALmint111` and `SiMabc`. A deployer can grind a vanity mint starting with `sim` (three base58 characters, seconds of work) and every real trade on it is deleted by the next wipe, along with its outcome rows. Combined with F5, the wipe is one empty-form CSRF away (`wipe` needs JSON, but `run_replay` with defaults does not, and re-seeding 20 fake trades distorts the governor just as well).
- `bot/database.py:32` — `f"ALTER TABLE {table} ADD COLUMN {name} {decl}"` is f-string SQL, but every argument is a code literal from `init_db`, so it is not injectable today. Note it as a footgun, not a finding.

Fix: filter `WHERE f.mode = ? AND f.is_sim = 0` (mode from `is_paper_mode()`), use `LIKE 'sim\_%' ESCAPE '\'` or, better, drop the prefix heuristic and key wipes on `is_sim = 1` only.

### F9. **medium** — Deployer-controlled `name`/`symbol` are interpolated unescaped into Telegram HTML.

- `bot/notifications.py:41` `parse_mode: HTML`; `:68, 89, 105` interpolate `symbol` straight from `msg.get("symbol")` (`scanner.py:72`) or the alpha title. No `html.escape` anywhere in `bot/` (grep confirmed).

How it fails: a pump.fun token named `<a href="https://phantom-wallet-verify.example">Claim airdrop</a>` becomes a live link in Jon's own bot's Telegram channel with the bot's authority; a token whose symbol contains an unbalanced `<` makes `sendMessage` return 400 and the notification (including a genuine SL/TP alert queued behind it in the same coroutine) is dropped with only a `print`. The React dashboard is fine (JSX escapes, `App.jsx:124`).

Fix: `html.escape(symbol)` / `html.escape(name)` at the template boundary; fall back to `parse_mode` omitted if the send fails.

### F10. **idea** — The copier, if "fixed" as written, is a wallet-drain primitive; keep it dead until it has its own budget.

- `bot/copier.py:84` — `value.get("accountKeys", [None])[0]`. Solana's `logsNotification` value is `{signature, err, logs}`; there is no `accountKeys` (from the RPC docs; `solana.com` was blocked from this sandbox, so **unverified in-session**, but consistent with Phase 1). `:150-151` looks for the literal `outputMint` in program logs. Together these make the copier a no-op today, which Phase 1 also concluded.
- `:77` matches `"Instruction: Swap"` (sells too), `:119` hardcodes score 70 bypassing `MIN_SCORE`, `:19` `COPY_BUY_SOL = 0.5` is not configurable (GUIDE Part 5 says it is), and there is no per-wallet, per-hour, or total copy budget.

Threat: watched wallets are chosen from public leaderboards (GUIDE.md Part 5), i.e. attacker-influenceable. A wallet that does 100 small swaps an hour would cost Jon 50 SOL an hour with the two parsing bugs fixed and nothing else changed. Fix before touching the parser: parse via `getTransaction` (pre/post token balances) to identify buys only, cap copies per wallet per hour and total copy exposure, route through the same `MAX_*` caps as F2.

---

## 3. How Jon loses his wallet

### Scenario A — the attacker is a token deployer (works against the code as committed, live mode)

Preconditions: `PAPER_MODE=false`, `CONFIRM_LIVE=YES`, funded `PRIVATE_KEY`, defaults otherwise. Jon has read GUIDE.md Part 6 and funded the bot wallet with 2 SOL.

1. Deployer launches a pump.fun token, spending 0.5 SOL on `initialBuy` (so they hold a large share of the curve) and naming it something appealing. Cost: ~0.02 SOL.
2. The scanner receives the `newToken` event. `holderCount`, `lpLocked`, `buyTax`, `sellTax` are absent (F3), so the token scores `15 + 15 + 10 - 10 = 30` with reasons "0% buy tax ✅, 0% sell tax ✅, MC $... ✅, No holders yet ⚠️" (`filters.py:43-57, 68-73, 141-143`). The dashboard row shows a blue "0% TAX" badge (`App.jsx:128`). Auto-snipe does not fire (30 < 65), which is why the deployer needs step 3.
3. Jon clicks Snipe. `App.jsx:609` posts `/snipe` with no confirmation dialog; `server.py:194` sets `score: 100`, `source: manual`; `sniper.py:57` `is_honeypot` is `False` because the manual token dict has no tax fields at all; `sniper.py:68` runs the governor with `auto=False`, which cannot pause it. Live path: Jupiter quote for 0.5 SOL at 1500 bps slippage, swap built, signed, sent with `skip_preflight=True` (`sniper.py:118-172`).
4. The deployer's own bot watches the curve for buys with 15% slippage tolerance and sandwiches: buy before Jon, sell after. Jon's fill is up to 15% worse than quoted; the position is nonetheless recorded with the *quoted* `out_amount` (`sniper.py:174-181`, F4).
5. Ten seconds later `check_position` runs. Because of F1, `pnl_pct` is computed as -100% regardless of the real price and `STOP_LOSS` fires (`trader.py:61-70`). `sell_position` quotes `tokens_to_sell = tokens_out` (overstated from step 4; if the wallet holds fewer, the sell fails and the position is held, see step 7), builds a sell at 1500 bps slippage and sends it. The deployer sandwiches the exit too.
6. Realized: two pump.fun fees, two priority fees, two sandwiches at up to 15% each. Jon is down roughly 25-35% of 0.5 SOL on a token whose price never moved. The dashboard and Telegram (`trader.py:209, 229`) report `-100.0% | -0.500 SOL`, so Jon believes the token rugged instantly and blames the token, not the bot.
7. Variant: if the sell in step 5 fails (insufficient balance from step 4, or the deployer pulls the curve so Jupiter has no route), `get_token_price` returns `None` forever (`trader.py:58-59, 100`) and the position sits in "open" with no log line. Jon's SOL is now in a token he cannot see a price for.
8. Repeat. There is no per-day cap (F2). Each click costs Jon a third of a position. The governor trips after 3 "losses" but only pauses *auto* entries; the Snipe button keeps working. After 6-8 clicks the 2 SOL wallet is at ~0.5 SOL and the deployer has collected most of the difference.

### Scenario B — the attacker is a website Jon visits (or any local process)

Preconditions: same live config; `START.bat` running (`--reload`, port 8000, dashboard on 5173). Jon has one or more open positions and, say, 3 SOL in the bot wallet.

1. Jon opens any page the attacker controls (a "pump.fun trending" aggregator, a Discord embed, an ad). The page contains a hidden `<form method="POST" action="http://localhost:8000/positions/{mint}/close">` per mint the attacker wants Jon dumped out of, auto-submitted into hidden iframes. Confirmed reachable cross-origin with no preflight (F5 test: **200, handler executed**). If the attacker is also the deployer of those tokens, they now know exactly when Jon's sells hit and can front-run them.
2. The same page submits an empty form to `POST /learning/sim-replay` (**200** in test). In paper mode this injects 20 synthetic closed trades into the learner and governor history that Jon's *live* governor will read on his next live session (F8), or trips the governor's cooldown now, pausing his auto entries (DoS) while the attacker's step 1 sells execute.
3. Full compromise via DNS rebinding: the attacker's page is served from `attacker.example` with a 10-second TTL; after load, the A record flips to `127.0.0.1`. The page's JavaScript now does same-origin `fetch("http://attacker.example:8000/status")` — uvicorn does not check `Host`, FastAPI has no auth — and reads `trading_mode: "live"`, the position list, and the last 200 log lines. It then posts `{"address": "<attacker mint>", "amount_sol": 3.0}` to `/snipe`: JSON with a proper content type from a same-origin page, so CORS and preflight are irrelevant. `server.py:190-198` accepts any float; `sniper.py:61` uses it; nothing checks the wallet balance (F2). The bot buys 3 SOL of the attacker's token at 15% slippage, the attacker dumps into it, and F1 forces a sell 10 s later into an empty curve. Wallet: ~0.
4. Without rebinding, any local process reaches the same endpoints with `curl localhost:8000/snipe`: a malicious npm `postinstall` from the unpinned dashboard tree, a VS Code extension, or the Python package from F6, which can alternatively just read `.env` (running as Administrator per GUIDE.md:192) and skip the API entirely.

---

## 4. Disagreements with Phase 1

Phase 1 is right on the substance: dead pump.fun/alpha/copy paths, the 1e9 units bug, no confirmation, no hard caps, CSRF-able bodiless endpoints. Pushback on specifics:

1. **Line numbers for `trader.py`, `copier.py`, `paper_broker.py` and `sniper.py` are wrong in several places.** Phase 1 cites `trader.py:238-290`, `:307-308`, `:315-445`, `:413`, `:420` and `copier.py:510-588`, `:530`, `:564`, `:464`; `trader.py` is 234 lines and `copier.py` is 156. The real references are `trader.py:96-97` (price units), `:58-59` (silent `None` return), `:203-205` (send), `:209` (quoted PnL), `:227` (remove after send), `copier.py:84` (`accountKeys`), `:19` (`COPY_BUY_SOL`), `:119` (score 70), `:150-151` (`outputMint`). `sniper.py:167`/`:174`, `server.py:194`, `paper_broker.py:148-150` are correct. Anyone acting on the Phase 1 doc should re-grep before editing.
2. **"Nothing logs the key" is correct, but understated as a mitigation.** I traced the exception path (`sniper.py:42`) and confirmed the key does not reach logs/API/Telegram/DB. The key risk is not leakage through this code; it is the process-global (`config.py:12`) behind ten unpinned packages running as Administrator (F6). Phase 1 §1.5 does not mention the dependency vector at all.
3. **`/snipe` and `/bot/toggle` "require JSON so preflight protects them today" — agreed, but now tested rather than asserted**, including the well-known FastAPI no-Content-Type bypass, which fails on FastAPI 0.141 (422). Phase 1 also omits DNS rebinding, which defeats that protection entirely with no server-side change.
4. **Phase 1 §1.3 Step 2 says "PumpPortal's `newToken` payload (per its public docs) carries ..." and asks Agents 1/2 to verify.** Verified via the Go client struct and a published example payload (links in F3); PumpPortal's own page was blocked from this sandbox. The field list matches Phase 1.
5. **Phase 1 §1.4 counts `RISK_MAX_OPEN_POSITIONS=5` implicitly as a cap.** It is not a cap on anything in live mode, because F1 guarantees positions close in 10 s and the count never accumulates. It also does not bound exposure: five positions at `amount_sol=100` each is allowed.
6. **Phase 1 §1.7 says the loss per manual snipe is "slippage both ways".** It is worse: with `skip_preflight=True` and 1500 bps tolerance, each leg is a sandwich target, and the recorded outcome is fictional, so the operator cannot distinguish the bug from a rug.
7. **One thing Phase 1 flags that I would downgrade:** `--reload` (§1.5). uvicorn's reloader watches `*.py` only, the worker is the only process that imports `bot.config`, and re-import re-reads the same `.env`. It is sloppy for a money-moving process (a stray save mid-trade restarts the worker while a tx is in flight and `_sniped` is lost), but it is not a key-exposure or security issue.

Unverified in this session (all three domains blocked by the egress proxy): the exact current `api.jup.ag` keyless policy (401 vs 0.5 RPS throttle); the `logsNotification` shape from `solana.com`; PumpPortal's first-party docs page. Each is marked where used.
