# Agent 3 — Quant / Risk Review

Scope: is the strategy positive-EV as designed, and can the bot ever find out? Code quality ignored. Read-only; math checked with throwaway scripts (breakeven under the paper slippage model; 40-seed replay of `sim_replay` through the real learner on scratch DBs; noise rates for the learner's triggers). Repo `data/maineiac.db` is empty (0 trades), so nothing below is inferred from Jon's history — it is all from the code.

---

## 1. EV verdict

As designed this strategy is negative-EV and the bot has no instrument that could ever tell Jon otherwise. The entry signal has zero information: every pump.fun token scores exactly 30 and every alpha token 20 + 5×alpha, so "score" is a constant per source, not a ranking. The exit rule, once you push the bot's own 15% slippage haircut through it, is "sell on a 17.6% mid-price dip or hold for a 2.35× mid-price move", which for a fair game hits TP first ~12–18% of the time against a required ~37% (higher with any stop overshoot) — i.e. the design needs a 2–3× edge over random on a signal that carries none, and it pays a fixed −27.75% round-trip cost on top. It then truncates the only part of the pump.fun return distribution that has positive expectation (the right tail) with a hard 2× TP while getting stopped out by ordinary bonding-curve noise. The learner cannot rescue this: it never sees rugs (no route → no price → never closes → never recorded), it treats the author's own synthetic outcome distribution (+21%/trade, 56% WR) as data, it lowers `MIN_SCORE` on 3-trade buckets, and it tunes wallets on 3 trades. Structurally: (a) no information at entry, (b) exit geometry inverted for a fat-right-tail asset with a fixed transaction tax, (c) a feedback loop that measures a censored, partly fabricated sample and adjusts by amounts indistinguishable from noise. This cannot beat the field as built; it can only tell Jon how fast it loses.

---

## 2. Findings (ranked)

### F1 — **critical** — The score is a constant, not a signal
`bot/filters.py:44-60, 62-78, 139-141`; `bot/scanner.py:69-83`; `bot/alpha_source.py:428-433, 446-449`

Arithmetic, verified: pump.fun path gets `+15` (buy_tax==0) `+15` (sell_tax==0) `+10` (0 < MC ≤ $50k; launch MC ≈ 28 SOL × $150 ≈ $4.2k) `−10` (holders==0) = **30**, always. Alpha path: MC is hardcoded 0 so no MC bonus → `+15 +15 −10` = **20**, plus `round(alpha × 5)`; with README's live alpha range 1.0–2.5 that is 25–33. Copy path hardcodes 70. LP-lock, age, top-holder, and deployer branches are dead because no source populates those keys. `is_honeypot` is always False.

Why it matters for EV: 30 of the 30 points are awarded for *absence of data* (`buy_tax`/`sell_tax` default to 0 when the key is missing). Pump.fun bonding-curve tokens are plain SPL tokens traded against a program-owned curve — there is no transfer-tax mechanism to be 0%, so "0% tax" is not a safety signal on this venue, it is a tautology. Every candidate is identical to the filter; the bot therefore has exactly the base rate of the pump.fun launch population, which is overwhelmingly negative.

Fix: delete the tax and LP-lock points (venue has neither concept), and score only on fields PumpPortal actually sends: `initialBuy`/`solAmount` as % of curve (dev buy size), `vSolInBondingCurve`, and derived per-token facts you can fetch in <1s from chain (creator's prior mint count via `getSignaturesForAddress`, whether the creator wallet is fresh, mint/freeze authority state). Until that exists, treat `MIN_SCORE` as meaningless and do not auto-snipe.

### F2 — **critical** — TP/SL geometry under the bot's own slippage model requires ~37% TP-first rate vs a ~12–18% zero-edge baseline
`bot/config.py:44-46`; `bot/paper_broker.py:183, 249`; `bot/trader.py:60, 89-97`

Derivation (h = 1 − 0.15): paper entry price = mid/h. Trader measures `pnl = h·R − 1` where R is mid-price ratio (dust quote, no haircut). So TP fires at R ≥ 2.353×, SL fires at R ≤ 0.8235 (a **17.6% mid dip**). Paper sell applies the haircut again → realized `h²R − 1`: **+70.0% at TP, −40.5% at SL, −27.75% for a flat round-trip** (the existing test `test_breakeven_after_symmetric_slippage_is_negative` proves the sign but never states the magnitude). Breakeven P(TP-first) = 0.405/(0.70+0.405) = **36.7%** with zero overshoot; 41% with a 25% stop overshoot, 50% if stops fill 50% below trigger (normal for a rug on a 10 s poll). A fair-game price hits the upper barrier first 11.5% (price martingale) to 18.5% (log martingale) of the time → EV −20% to −28% per trade, i.e. −0.10 to −0.14 SOL on 0.5.

Additional: the SL threshold is inside the noise band. A single 0.5 SOL buy moves a fresh curve ~3.4%; the 1-token price probe returns ~28 lamports at launch, so integer rounding alone is ±3.6% per tick. A 17.6% mid dip is a routine 60-second event on a 30-SOL curve.

Fix: state TP/SL in *mid-price* terms and correct for the haircut explicitly; widen SL well outside curve noise or replace it with a time-and-volume based exit; and see F4 for the TP side.

### F3 — **critical** — The learner never observes rugs; its sample is censored on the worst outcomes
`bot/trader.py:57-59`; `bot/learner.py:102-127` (`_stats_for`), `learner.py:857-870`

When a token is drained, Jupiter has no route → `get_token_price` returns None → `check_position` returns → position never sells → no `trade_outcomes` row. Only positions that keep a route (i.e. survive) ever produce a data point. Every downstream number — `win_rate`, `expectancy_sol`, source adjustments, toxic cooldowns, equity curve, risk-governor drawdown — is computed on survivors. The single largest loss class of this strategy (−100%) has probability ≈ 0 in the bot's own statistics.

Fix: record an outcome when a position has had no route for N consecutive ticks (e.g. 30 = 5 min) with `exit_reason="NO_ROUTE"`, `pnl_pct=-100`, `pnl_sol=-amount_sol`. Also log the open-position notional so the equity curve is marked-to-market rather than realized-only.

### F4 — **high** — A single fixed 2× full exit is the wrong shape for a fat-right-tail asset with a 28% round-trip tax
`bot/trader.py:67-70`; `sell_position(pct=...)` never called with pct≠100

Pump.fun outcomes are extremely right-skewed: the large majority go to ~0 within minutes, a few percent graduate, and a fraction of those run 10–100×. Nearly all the positive expectation in that distribution sits above 2×; the fixed TP sells the entire position at exactly the point where the tail begins, while the tight SL (F2) guarantees full participation in the left tail. With a −27.75% fixed toll, a strategy that caps wins at +70% realized and takes many −40% losses has to be right far more often than any sniper without inside information is. The `pct` parameter exists precisely to fix this and is dead code.

Fix: at TP sell enough to recover principal after the haircut (at R = 2.35 that is `1/(h²R) ≈ 59%` of tokens), keep the remainder with a trailing stop (e.g. sell if price < 60% of running high) and a time stop. Backtest the exit variants on the logged path data from §4 before choosing thresholds.

### F5 — **high** — `sim_replay` writes the author's chosen win rate into the learner; nothing downstream filters `is_sim`
`bot/sim_replay.py:33-44, 245-248`; `bot/database.py:599-617` (no `is_sim` filter); `bot/database.py:403-411` (`get_analytics`, no filter); `bot/risk_governor.py:150-156`; `bot/digest.py:165`

`_OUTCOME_PROFILES` implies E[pnl] = **+21.3%/trade, 56.5% win rate, +0.106 SOL expectancy at 0.5 SOL** — invented, and independent of source and score by construction. Running the actual `run_replay(trades=20)` through the actual learner across 40 seeds: **32/40 seeds recommend lowering `MIN_SCORE` to 55**, source adjustments reach ±6.6 points between sources with identical true distributions, and 3/40 seeds put a source on toxic cooldown. `get_joined_closed_trades`, `get_analytics`, the risk governor and the digest all consume sim rows unfiltered, so a seeded DB shows fake PnL on the dashboard and can pause real auto-entries via the governor. `--wipe-sim` deletes rows but active `source_cooldown_until:*` / `risk_gov_cooldown_until` keys persist until natural expiry (`learner.py:562-575` only clears on `recovered` or `expired`). The README recommends this as a pre-live step.

Fix: never let sim rows into any consumer that gates or sizes trades — add `WHERE is_sim = 0` to `get_joined_closed_trades`, `get_analytics`, and the governor's loader; clear all cooldown keys in `wipe_sim`; and rewrite the README so "seed learning" is described as a UI smoke test only.

### F6 — **high** — The learner fits noise: sample floors of 3–10, ±8-point nudges, first-passing-bucket selection, 27+ cells per refresh
`bot/learner.py:345-355, 363-371, 476-487, 554-558`; `bot/config.py:81, 85, 95-96, 98`

Quantified against the realized outcomes from F2 (+0.70/−0.405 per unit): a copy wallet's 3-trade adjustment lands at ≤ −5 points 18% of the time and hits the ±8 cap 6% of the time when its true edge equals the population's — and −5 is enough to push the hardcoded copy score 70 below the 65 gate, so wallet "learning" is a coin-flip gate. The toxic cooldown (`expectancy < −0.05 SOL over ≥ 5 trades`) fires after the first 5 trades 40% of the time for a source that is *exactly breakeven* and 26% of the time for one that is genuinely profitable (P(TP)=45%). `_build_recommendations` scans buckets in a fixed order and takes the *first* 3-trade bucket with `expectancy ≥ 0 and WR ≥ 40%` — a 3-trade bucket "looks viable" 31% of the time at breakeven — and that bucket is `50-64`, so the recommendation is biased toward *lowering* the gate. Each refresh reports 4 sources + 5 score buckets + 6 hour blocks + 7 weekdays + ~5 liquidity buckets + N wallets; at n=20–100 some cell will always show 100% WR by chance. `expectancy_sol` itself is just mean `pnl_sol`, fine as a definition, but it is computed on censored (F3) and possibly fabricated (F5) rows.

Fix: report Wilson intervals, not point estimates; require n ≥ 30 per cell before any adjustment and n ≥ 100 before any threshold recommendation; drop hour/day-of-week buckets entirely until there are thousands of trades; replace the "first passing bucket" scan with a monotone check across all buckets.

### F7 — **high** — Position size ignores curve depth; `market_cap` uses SOL=$150
`bot/config.py:43`; `bot/scanner.py:73, 78, 80`; `bot/sniper.py:61`

Flat 0.5 SOL against a curve that starts at 30 virtual SOL is ~1.7% of curve liquidity at launch — tolerable — but the same 0.5 SOL against an alpha-feed token or a curve that has already drained is not, and nothing checks. `vSolInBondingCurve` is captured as `liquidity` and then used only as a learner bucket key; it never touches sizing. `curve_pct` stores a raw token count (~1e15), so the one feature that would proxy "how far along the curve" is garbage in the feature store. Hardcoded $150/SOL makes the MC bonus threshold drift with SOL price (at $250/SOL the $50k gate is 200 SOL of MC; at $100 it is 500 SOL).

Fix: size = min(BUY_AMOUNT_SOL, k × vSolInBondingCurve) with k ≈ 1–2%; compute `curve_pct = 1 − vTokensInBondingCurve / 1.073e9` (or from `vSol`); fetch SOL/USD once a minute or drop USD entirely and gate on `marketCapSol`.

### F8 — **medium** — Copier "win rate" measures the bot, not the wallet, and copies sells
`bot/copier.py:76-77, 119, 150-151`; `bot/learner.py:325-327, 363-371`

`per_wallet` stats are the bot's own TP/SL outcomes on positions opened 0.5 s after a matching log — not the wallet's realized PnL, not its hold time, not whether it exited. The match condition `"Instruction: Swap"` is direction-agnostic, so a watched wallet *dumping* a token would trigger a copy *buy* of the token it is leaving (if the parser worked; Phase 1 shows it does not). Even fixed, ranking wallets by the bot's outcomes under the bot's exits says nothing about whether the wallet has edge.

Fix: decode the swap's input/output mints and only copy when input is SOL/USDC; compute the wallet's own PnL from its transaction history (buy/sell pairs by mint) and gate on that with n ≥ 30 round-trips before following it.

### F9 — **medium** — Risk governor brakes the wrong thing
`bot/risk_governor.py:183-184, 209`; `bot/config.py:109-114`

Three consecutive losses or 1.0 SOL of realized drawdown → 25% size and a 30-min auto pause. For this strategy the loss distribution is not streaky, it is a steady base rate of −40% stops plus occasional −100% rugs that never get recorded (F3), so realized drawdown understates true drawdown and "streak" is the wrong statistic. The governor is also fed sim rows (F5) and, live, the fictional −100% PnL from the units bug in Phase 1. There is an implicit exposure cap of 5 × 0.5 SOL via `RISK_MAX_OPEN_POSITIONS`, but no daily loss cap, no mark-to-market exposure cap (open positions with no route count as 0 loss), no per-token max as % of curve liquidity, and manual snipes bypass the pause with unbounded `amount_sol` (`api/server.py:145`).

Fix: hard daily loss cap in SOL (halt, not shrink); cap total *committed* SOL across open positions counting no-route positions at zero value; per-trade cap as % of `vSolInBondingCurve`; apply the same caps to `/snipe`.

### F10 — **medium** — Paper PnL is not a forecast of live PnL, in either direction
`bot/paper_broker.py:148-150, 177-183, 244-249`; `bot/trader.py:89-97`

Pessimistic vs live: paper realizes the *maximum* slippage (15%) on every fill both ways; a 0.5 SOL trade on a 30-SOL curve actually moves price ~3.4%, so paper over-charges ~24 points per round-trip. Optimistic vs live: no priority fee, no failed-tx cost, no MEV/sandwich, the exit is quoted at dust size (1 token) so full-position impact on a thinning curve is ignored, rugs never close (F3), and the fallback fill (1e6 tokens/SOL) creates an entry price ~1e8× off the real per-raw-unit price — the moment Jupiter indexes the token the trader reads −100% and stop-losses the full stake (this is deterministic, not "noise"). Net: paper is *harsher* on fills and *blind* to tail losses. Neither error is small, and they do not cancel, so paper win-rate cannot be extrapolated.

Fix: model slippage from curve math (`vSol`, `vTokens`) instead of a flat max; refuse to open a paper position when there is no route rather than inventing a fill; quote exits at position size; charge a fixed fee + failed-tx probability; and record NO_ROUTE closes.

---

## 3. Guesses dressed as numbers

| Number | Where | Why it is a guess |
|---|---|---|
| +30 LP locked, +15/+15 zero tax, +10 holders, +10 MC, ±10/−15/−20/−15 age/whale/deployer | `filters.py:8-22`, README "Scoring System" | No calibration; the venue has no tax or LP-lock concept; four of the branches can never execute |
| `MIN_SCORE=65` | `config.py:49` | Unreachable from any auto path (max 30 / ~33); not derived from any outcome data |
| `ALPHA_SCORE_BOOST=5`, `ALPHA_MIN_SCORE=2.0` | `config.py:73-76` | Chosen so candidates appear (commit 98eb4ab), not because alpha ≥ 2.0 predicts anything |
| `TAKE_PROFIT_PERCENT=100`, `STOP_LOSS_PERCENT=30` | `config.py:45-46` | Round numbers; after the haircut they mean 2.35× / −17.6% mid, which nobody chose |
| `SLIPPAGE_PERCENT=15` treated as the realized fill in paper | `paper_broker.py:183, 249` | It is a tolerance, not a fill model |
| `market_cap = marketCapSol × 150` | `scanner.py:73` | SOL is not $150 |
| Fallback fill 1e6 tokens/SOL | `paper_broker.py:148-150` | Off by ~1e8 vs pump.fun raw-unit pricing |
| `_OUTCOME_PROFILES` weights 3/3/2/1 and ranges (+25..+140, −55..−12, −18..+35, −25..+80) | `sim_replay.py:33-38` | Invented; implies +21%/trade, 56% WR |
| `_SOURCES` score ranges (55–85, 60–90, 50–80, 40–95) | `sim_replay.py:40-45` | Invented; real pump scores are exactly 30 |
| `0.05 SOL ≈ 1 point`, `wr_delta × 4` | `learner.py:352, 370` | No derivation; unit conversion from SOL to "filter points" is arbitrary |
| `LEARNING_MIN_TRADES=10`, `//3 → 3`, `LEARNING_WALLET_MIN_TRADES=3`, `TOXIC_MIN_TRADES=5`, bucket `≥3` | `config.py:81, 96, 98`; `learner.py:345, 481` | Far below any sample size that separates signal from noise at these effect sizes |
| `TOXIC_EXPECTANCY=−0.05 SOL` | `config.py:95` | −10% of a 0.5 SOL stake; fires 40% of the time on a breakeven source after 5 trades |
| `±8` soft adjust, `±5` auto-apply cap | `config.py:85, 90` | Chosen relative to the 65 gate, which is itself arbitrary |
| Score buckets 0-49 / 50-64 / 65-74 / 75-84 / 85-100 and their floors | `learner.py:130-141, 476-477` | Every real trade lands in one bucket (30 → "0-49"; copy 70 → "65-74") |
| 4-hour blocks, day-of-week | `learner.py:147-166` | 13 cells; needs thousands of trades |
| `RISK_MAX_DRAWDOWN_SOL=1.0`, `RISK_LOSS_STREAK=3`, `COOLDOWN=30`, floor `0.25`, max open `5`/`1` | `config.py:109-114` | Not related to the strategy's loss distribution or bankroll |
| `COPY_DELAY_SECONDS=0.5`, `COPY_BUY_SOL=0.5`, `base_score=70` | `copier.py:18-19, 119` | Constants with no rationale; 70 exists to clear 65 |
| `CHECK_INTERVAL=10` | `trader.py:24` | Slot time is 400 ms; a rug completes in <10 s |
| `prioritizationFeeLamports: 50000` | `sniper.py:153`, `trader.py:190` | 0.00005 SOL; not estimated |

---

## 4. What to log so you can backtest

Everything below is available from data the bot already touches. Log to an append-only table (or JSONL) — not the 200-line deque.

**Per candidate (one row per PumpPortal `newToken` / alpha item / copy log, at the moment it is scored, whether or not it is bought):**
- `seen_at_ms` (local clock), `slot` (from PumpPortal `signature` → `getTransaction` later, or skip), `mint`, `source`
- Raw PumpPortal fields verbatim: `traderPublicKey` (creator), `initialBuy`, `solAmount`, `vSolInBondingCurve`, `vTokensInBondingCurve`, `marketCapSol`, `bondingCurveKey`, `pool`, `uri`
- Derived at scoring: `dev_buy_pct_of_curve = solAmount / vSolInBondingCurve`, `curve_pct = 1 − vTokens/1.073e9`
- `score`, `filter_score`, `score_reasons`, `gate`, `decision` (`sniped` / `below_gate` / `paused_governor` / `paused_cooldown` / `dup` / `honeypot`)
- For alpha: `alpha_score`, `alpha_type`, `alpha_tags`, `alpha_id`
- **Follow-up price path for every candidate, bought or not**: a Jupiter (or PumpPortal trade-stream) mid price at +30 s, +60 s, +2 m, +5 m, +15 m, +60 m, plus `first_no_route_at`. This is the single most valuable addition: it turns every launch into a labelled example and lets you evaluate any entry rule without trading it.

**Per trade (bought positions), captured at each event:**
- Entry: `quote_ts`, `quoted_out_amount`, `quoted_price_impact_pct` (Jupiter returns `priceImpactPct`), `route_plan` labels (which AMM), `slippage_bps`, `send_ts`, `tx_sig`, `confirm_ts`, `confirmed` (bool), `actual_tokens_received` (from post-tx token balance), `actual_sol_spent` (pre/post lamports, includes fees), `priority_fee_lamports`
- Every 10 s tick: `ts`, `dust_quote_price`, `position_size_quote_price` (quote for the full `tokens_out`), `vSol`/`vTokens` if from curve, `route_available`
- Exit: `trigger_reason`, `trigger_ts`, `trigger_pnl_pct` (what the trader saw), `quote_ts`, `quoted_out_sol`, `send_ts`, `confirm_ts`, `actual_sol_received`, `realized_pnl_sol` (from balances, not from `amount_sol × pnl_pct`), `hold_seconds`, `max_runup_pct`, `max_drawdown_pct` over the hold
- Mark unsold positions: `no_route_since`, and a synthetic `NO_ROUTE` close at −100% after N minutes

**First two analyses to run (need ~200–500 candidates, a day or two of logging, zero SOL):**
1. **Unconditional path distribution**: for all candidates, histogram `price(t)/price(seen)` at +1 m, +5 m, +15 m, +60 m, and the fraction with no route by each horizon. This is the base rate the strategy has to beat, and immediately tells you what fraction of launches ever reach 2.35× before dipping 17.6% (the current TP/SL) — my estimate is well under 10%.
2. **Exit-rule sweep on the same paths**: for each candidate path, simulate entry at `seen+1 tick` with curve-math slippage and compute realized PnL under a grid of (TP, SL, trailing-stop, partial-sell %, time-stop) rules. Pick rules by median and 10th-percentile equity, not mean. Only after this, condition on entry features (`dev_buy_pct_of_curve`, creator history, `vSol`) and check whether any split moves the base rate with n ≥ 100 per side.

---

## 5. Disagreement with Phase 1

Largely agree; refinements:

- Phase 1 calls paper outcomes on fallback-filled tokens "noise". They are not noise; they are a **deterministic −100% stop-loss** the first tick after Jupiter indexes the mint, because the fallback entry price (SOL per "token" at 1e6/SOL) is ~1e8× the real SOL-per-raw-unit price the trader compares against (F10). If the mint is never indexed, the position is held forever and is invisible to every statistic (F3).
- Phase 1 says there is "no max total exposure in SOL". There is an implicit one — `RISK_MAX_OPEN_POSITIONS=5 × BUY_AMOUNT_SOL` — enforced for manual snipes too via `execute_snipe → check_before_buy(auto=False)`. It is weak (manual `amount_sol` is unbounded, no-route positions count as zero loss), but it exists and should be described precisely.
- Phase 1 treats the learner's ±8 cap as a safety property ("cannot bridge 30 → 65"). True, but the cap also means the learner's only *effective* levers are the toxic cooldown and the copy-wallet gate, both of which fire on noise at the current sample floors (F6). The cap makes the learner harmless to the pump path and randomly harmful to the copy path.
- Phase 1's "alpha auto-snipe requires alpha ≥ 9.0" is correct at default `ALPHA_SCORE_BOOST=5`. Worth adding: the bucket logic in `_build_recommendations` will, on any seeded or early data, tend to recommend `MIN_SCORE=55` (32/40 seeds), and with `LEARNING_AUTO_APPLY_THRESHOLDS=true` the effective gate becomes 60 — still unreachable, so the "recommendation" is decorative for pump and only matters for copy (70) and manual (100).
