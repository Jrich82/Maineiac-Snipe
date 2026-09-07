# Agent 5 — Contrarian / Product Strategist

Reviewed at `cc1876b` (2026-09-06). Read-only. Input: `REVIEW.md` Phase 1 plus my own pass over `bot/`, `api/`, `dashboard/src/App.jsx`, `tests/`, `README.md`, `GUIDE.md`, and the shipped `data/maineiac.db`.

Market claims carry a link or an **[unverified]** tag. Several primary sources (pumpportal.fun, dev.jup.ag, dysnix.com, dextools.io, ssrn.com, cointribune.com) were blocked by the review sandbox's egress proxy; where I cite them I am relying on search-result excerpts and say so.

---

## 0. The premise is wrong, and the repo already proves it

The repo's own shape is the argument.

**The sniping core has never worked and has not been touched in seven months.** `git log` shows two commits on 2026-02-25 that built `scanner.py`, `filters.py`, `sniper.py`, `trader.py`, `copier.py`, then twenty commits in ~36 hours on 2026-09-05/06 that added paper mode, alpha polling, learning v1/v2, wallet learning, sim replay, risk governor, and a Telegram digest. None of the ten PRs changed a line of buy/sell logic beyond inserting learner and governor hooks. Phase 1 established that at defaults the scanner cannot reach `MIN_SCORE=65` (`filters.py:172-289` yields a flat 30 for every pump.fun token because `holderCount`/`lpLocked`/`buyTax`/`sellTax` are not in the PumpPortal feed — I confirmed the documented `newToken` payload is `signature, mint, traderPublicKey, txType, name, symbol, uri, initialBuy, solAmount, bondingCurveKey, vTokensInBondingCurve, vSolInBondingCurve, marketCapSol` per [PumpPortal's docs as excerpted](https://medium.com/@pumpdevio/pump-fun-api-real-time-websocket-streaming-with-python-token-launches-trades-whale-tracking-2b3979fc26bb) and [thetateman/Trading-API](https://github.com/thetateman/Trading-API); direct fetch of pumpportal.fun was blocked), the copier reads a field that does not exist in `logsNotification` (`copier.py:510-530`), and the live path stores entry price in lamports while the trader compares in SOL (`sniper.py:174` vs `trader.py:307-308`), so every live position stop-losses on its first tick.

**The learning stack has never learned anything.** The shipped `data/maineiac.db` has zero rows in `trades`, `positions`, `trade_features`, `trade_outcomes`, and `learned_weights`. Every "learning" feature was tested only against fixtures and against `sim_replay.py`, whose synthetic candidates hardcode the author's priors (`sim_replay.py:37-49`: alpha sources draw filter scores 60–90, copy sources 50–80, TP outcomes +25% to +140%). Seeding the learner from that and then reading back "alpha outperforms copy" is circular. `sim_replay` is a test harness that has been documented in `README.md` ("Seed learning") and `GUIDE.md` Part 9c as a feature.

**The tests confirm where the real engineering went.** 73 tests, all offline, all green, distributed: `test_alpha_source.py` 30, `test_paper_broker.py` 15, `test_learner.py` 11, `test_digest.py` 8, `test_risk_governor.py` 5, `test_sim_replay.py` 4. Zero on `scanner`, `filters`, `sniper`, `trader`, `copier`. Forty percent of the test suite is URL-regex parsing.

So the honest description of this repo is: **a well-tested paper-trading, feature-store, and post-trade-analytics stack bolted onto a non-functional sniper.** That is not an insult. It is the pivot.

---

## 1. Why sniping specifically loses for a solo builder in 2026

Four reasons, each factual, each with the repo detail that makes it worse here.

### 1.1 Latency is the whole game and this stack is four network hops behind

Per the 2026 infrastructure guides from [Dysnix](https://dysnix.com/blog/complete-stack-competitive-solana-sniper-bots) and [RPC Fast](https://rpcfast.com/blog/complete-stack-competitive-solana-sniper-bots) (search excerpts; direct fetch blocked): public-endpoint bots run a median 3.4-slot lag with 412 ms p99 read latency and "enter after the price has already moved 20–25x"; the competitive baseline is Yellowstone gRPC streaming + Jito BAM submission + pre-signed transactions, with sub-100 ms build-to-send; major launches draw "200+ competing bots in the first half-second." Strategy logic is described as "largely commoditized" — infrastructure decides.

This repo: third-party WebSocket aggregator (`config.py:PUMP_WS_URL`) → Jupiter quote over HTTPS → Jupiter swap over HTTPS → sign → `send_raw_transaction` with a fixed `prioritizationFeeLamports: 50000` and no Jito path (`sniper.py:167-172`; REVIEW.md §1.2). It does not trade the bonding curve directly at all — it depends on Jupiter having indexed a route for a seconds-old token, which is exactly the case where `paper_broker.py:148-150` has to invent a fill. The 980-star Chainstack reference bot ([chainstacklabs/pumpfun-bonkfun-bot](https://github.com/chainstacklabs/pumpfun-bonkfun-bot)) already ships Geyser listeners and direct bonding-curve buys; that is the *free* baseline Jon would be competing below.

### 1.2 The fee stack eats the edge before the trade starts

Jito's Block Assembly Marketplace went live 2025-09-25 and priority routing runs roughly 0.006 SOL per transaction on busy days ([RPC Fast](https://rpcfast.com/blog/solana-trading-bot-guide), excerpt). Retail bot platform fees are 0.5–1% per side ([solanatools.io fee comparison](https://solanatools.io/solana-trading-bot-fees); [Stratium](https://www.stratiumsol.com/blog/solana-trading-bot-fees-comparison)). This repo's own defaults are `SLIPPAGE_PERCENT=15`, `TAKE_PROFIT_PERCENT=100`, `STOP_LOSS_PERCENT=30` (`config.py:47-50`). Paper mode models 15% slippage on both legs (`paper_broker.py:24-43`), which is a ~28% round-trip haircut before priority fees. Against a 30% stop that is a coin flip that starts down a leg.

### 1.3 Base rates: the vast majority of launches are designed to take your entry

- 0.198% pooled graduation across 832,941 pump.fun launches observed 2026-05-08 to 2026-06-10 ([SSRN, Kamat 2026](https://papers.ssrn.com/sol3/papers.cfm?abstract_id=6915560), abstract excerpt; direct fetch blocked). [DEXTools](https://www.dextools.io/news/pump-fun-graduation-collapse-solana-fees-2026) put mid-June 2026 at 0.26%, an ~80% drop over three months.
- ~42,000 launches in a single day, "fewer than 2% will ever reach a DEX" ([Solana Compass](https://solanacompass.com/news/pumpfun-launched-42000-tokens-in-one-day-fewer-than-2-will-ever-reach-a-dex)).
- A 2025 report cited by [CryptoSlate](https://cryptoslate.com/launchpads/pump-fun-launchpad-review/) put rug/pump-and-dump at 98.6% of launches.
- ~94% of active Solana memecoin wallets lost money over a 90-day window ending August 2026 (304,161 wallets, 6.25% profitable) ([Cointribune](https://www.cointribune.com/en/crypto-solana-memecoins-trap-nearly-94-of-traders), excerpt; direct fetch blocked). Counterpoint for honesty: CoinGecko data showed 73.3% of *closing* pump.fun wallets profitable in April 2026, but 65% of those profits were $1–$500 ([CryptoPotato](https://cryptopotato.com/solana-based-meme-coin-launchpad-pump-fun-traders-see-turnaround-in-2026-coingecko/)). Bull-month, tiny-ticket.

The interesting number in the SSRN excerpt is not the base rate; it is the lift: launches advertising a Telegram graduated at 1.485% vs 0.166% without (8.9x), and all-three-socials at 1.919% vs 0.110% (17.4x). That is a real, cheap, data-supported feature. `filters.py` does not look at metadata at all — it scores tax fields pump.fun tokens do not have.

### 1.4 The incumbents already own the users, and their business is fees, not alpha

Trojan: ~$23.4B lifetime volume, ~1.7M users ([DEXTools guide](https://www.dextools.io/tutorials/telegram-trading-bots-2026-guide), excerpt). BONKbot: ~$4.35M/month in fees ([coinspot review](https://coinspot.io/en/telegram-trading-bots/bonkbot-solana-trading-bot/), excerpt). Photon, Axiom, Bloom, GMGN, BullX, Maestro all ship 0.5–1% per-trade fee models with referral trees ([solanatools.io](https://solanatools.io/)). The money in this category is *execution + distribution*, not strategy. A solo builder cannot win execution (1.1) and does not have distribution. `GUIDE.md` Part 10's roadmap — "Twitter mode (like Bloom bot)", multi-chain, multi-wallet — is a list of features those products shipped years ago.

---

## 2. Five products that reuse this codebase better than sniping

Baseline for "fraction of code surviving": ~5,640 lines of Python in `bot/` + `api/`, ~1,000 lines of JSX, ~1,625 lines of tests.

### Product 1 — **Maineiac Bench**: a slippage-honest forward-test harness for memecoin signal sources

**Pitch.** Every Solana signal — a Telegram call channel, a KOL wallet, the `maineiac-alpha` feed, a DexScreener trending list — gets paper-bought at signal time with a realistic slippage model, tracked to exit under a fixed rule set, and scored on 30-day expectancy, win rate, hold time, and drawdown. Sources that go toxic get flagged and cooled down. Output: a public scoreboard of *signal sources* (not wallets), a weekly Telegram digest, and a JSON API. This is the thing the repo is already 70% of the way to being; it just thinks it is a trading bot.

**Reuses.** `paper_broker.py` (all of it, plus its 15 tests), `database.py` (the `trade_features` / `trade_outcomes` / `learned_weights` feature store, `is_sim` marking, `wipe_sim`, `get_joined_closed_trades`), `learner.py` (per-source / per-wallet / hour / DOW expectancy, capped adjustments, toxic-source cooldown at `:532-640` — that *is* the product logic), `risk_governor.py` (drawdown/streak math per source), `digest.py` (already pure payload → message), `notifications.py`, `alpha_source.py` mint extraction + DexScreener canonicalization + 30 tests (this becomes the universal "turn any URL in any Telegram message into a mint" layer), `trader.py`'s price polling and TP/SL state machine in paper mode only, `api/server.py`'s `/learning`, `/risk`, `/analytics`, `/trades` endpoints, and the dashboard's Learning and Analytics tabs (`App.jsx:339-568`, `:867-964`). **~65–70% of Python, ~50% of JSX survive.**

**Cut.** `sniper.py` live path and `trader.py` live sell path (delete the `PRIVATE_KEY` handling entirely; a bench never signs). `copier.py` (dead code; wallet ingestion gets rebuilt on Helius webhooks). `filters.py` scoring table (replace with a metadata/socials/holder-distribution scorer; keep the function shape). `scanner.py` auto-snipe branch (keep the WS listener as one source). Dashboard Scanner tab's Snipe button, Positions tab's Close button, Copy tab (`App.jsx:771-866`, `:970-983`). `START.bat`. `GUIDE.md` Parts 1–7 (wallet export, funding, live trading). `DEVNET_MODE`.

**Build new.** (a) Telegram channel ingestion via a user-bot or bot-in-group, ~400 lines, reusing `alpha_source.extract_refs`. (b) Wallet-buy ingestion via Helius enhanced webhooks (free tier is 1 webhook / 100k credits; Developer $49/mo — [Helius pricing](https://www.helius.dev/pricing)), ~300 lines. (c) A public read-only web view (the existing dashboard, stripped). (d) Fix `paper_broker._fallback_buy_tokens` so a missing Jupiter route marks the sample "unfillable" instead of inventing 1e6 tokens/SOL — as-is the bench would fabricate fills. (e) Proper exit rules per source (fixed-horizon returns at 5m/1h/24h rather than only TP/SL). Roughly 1,500–2,500 new lines plus a month of live data before the scoreboard means anything.

**Payoff.** Money: modest and real — a $10–30/month "which callers are actually paying" subscription is a defensible niche (Cielo Pro is $59/mo for wallet alerts per [uwuu.ai](https://uwuu.ai/blog/cielo-finance-review), excerpt; GMGN is free, so price *below* Cielo). More plausibly it is the distribution and credibility engine for `maineiac-alpha`: the alpha service gets an audited public track record, which no Telegram call channel offers. Portfolio: strong — "I built the thing that tells you whether the signal groups are lying" is a better story than "I built a sniper." Horizon: 6–10 weeks to a first public board, 3+ months to trust.

**Who else.** Wallet-level trackers are crowded: [Kolscan](https://kolscan.io/), [KOL Explorer](https://kolexplorer.com/home.php), [MadeOnSol](https://madeonsol.com/) (claims 2,075+ KOL wallets and 1.2M early buyers scored), GMGN, Cielo. **Signal-source-level** auditing — scoring the *channel* or *feed* that told you to buy, with slippage-adjusted paper fills and a toxic-source flag — I did not find an established product doing this. **[unverified]** that nothing exists; it is a crowded-adjacent space and someone may be doing it quietly. The differentiator is honesty of the fill model, which is exactly what `paper_broker.py` already tries to do.

### Product 2 — **The open-source reference + post-mortem write-up**

**Pitch.** Fix the four core bugs (field mapping, copier parsing, units, confirmation), keep paper mode as default, add the missing tests on the trading core, and publish the repo with a long-form write-up: *"I built a Solana sniper, here is every reason it cannot beat the market, with numbers."* The write-up is the product; the repo is the evidence. Educational-only, `PRIVATE_KEY` paths disabled by default with a scary flag.

**Reuses.** Nearly everything — this is the only product where `sniper.py`, `trader.py`, `copier.py`, `filters.py`, and `scanner.py` survive (as corrected teaching code). **~85% of Python, ~90% of JSX, 100% of tests.**

**Cut.** `sim_replay.py`'s synthetic-outcome mode (or relabel it explicitly as a test fixture generator and remove it from `README.md` features; the "seed learning" framing is misleading). `GUIDE.md` Part 10 roadmap. Windows-specific `START.bat --reload`. The "0-100 safety score" marketing in `README.md` until `filters.py` scores fields that exist.

**Build new.** Core-path tests (~600 lines), the four bug fixes (~200 lines), a bonding-curve direct-buy path so the example is not Jupiter-dependent (~300 lines), and 4,000–6,000 words. Two to three weeks.

**Payoff.** Money: zero. Users: GitHub stars and a few hundred readers; realistic. Portfolio signal: highest of any option — it demonstrates debugging, measurement, and the judgment to say no. Horizon: one month.

**Who else.** [chainstacklabs/pumpfun-bonkfun-bot](https://github.com/chainstacklabs/pumpfun-bonkfun-bot) (980 stars, Apache-2.0, Python, Geyser listeners, direct curve trading, learning-example scripts, **no paper mode, no test suite, no dashboard** per its README) plus a long tail of "sniper bot" repos that are Telegram lead-gen ([search results](https://github.com/topics/snipe-bot)). This version matters because of paper mode + feature store + tests + the honest write-up; nobody publishes the loss accounting.

### Product 3 — **Learned wallet scoreboard with Telegram alerts** (the "paid wallet-intelligence alerts" option, narrowed)

**Pitch.** Track a curated set of wallets; instead of "wallet X bought Y" (Cielo, GMGN, every trading terminal do this), the alert carries *that wallet's 30-day expectancy and current cooldown status* from the learner, and you can subscribe to "only alert me on wallets above +X% expectancy, not on cooldown."

**Reuses.** `learner.py` per-wallet stats and `get_wallet_adjustment` (`:642-666`), `database.py` `wallets` table + feature store, `notifications.py`, `digest.py`, `risk_governor.py` (per wallet), dashboard Copy + Learning tabs. **~45% of Python.**

**Cut.** Everything in Product 1's cut list, plus `alpha_source.py` polling (keep the regexes), plus `scanner.py` entirely.

**Build new.** Helius webhook ingestion (the `copier.py` `logsSubscribe` approach must go; you need parsed swaps), wallet discovery (first-N-buyers on graduated tokens from the `newToken` feed is a cheap seed), and multi-tenant Telegram (per-user chat IDs; `notifications.py` is single-chat today). ~2,000 lines. Wallet discovery is the hard, unsolved part.

**Payoff.** Money: low — GMGN's wallet tracking is free ([GMGN blog](https://gmgn.ai/blog/how-to-track-copy-solana-smart-money/)) and Cielo's Pro tier is $59/mo (excerpt), so the price ceiling is thin and the incumbents have the wallet lists. Portfolio: moderate. Horizon: 2 months to something usable. **Verdict:** only worth doing as a *feature of Product 1*, where wallets are one source type among several.

### Product 4 — **Maine-branded rug detector Telegram bot**

**Pitch.** Paste a mint, get a plain-English risk card: mint/freeze authority, top-10 holder concentration, LP status, deployer's prior launches, socials present.

**Reuses.** `filters.py` function shape and reason-list pattern (`score_token` returns `(score, reasons)`), `notifications.py`, `alpha_source.py` regexes for address parsing. **~20% of Python.** The current scoring inputs (`buy_tax`, `sell_tax`, `lp_locked`, `holders`) are either absent from the data or meaningless on bonding-curve tokens, so the scorer is rewritten, not reused.

**Cut.** Everything else.

**Build new.** RugCheck API client ([api.rugcheck.xyz](https://solanacompass.com/projects/rugcheck), free, X-API-KEY), Helius DAS for holders and metadata, deployer history query, Telegram command handler. ~800–1,200 lines. One to two weeks.

**Payoff.** Money: none — RugCheck is free and is already embedded in Photon and BullX ([Solana Compass](https://solanacompass.com/projects/rugcheck)); Solsniffer sells the API tier. Users: a Maine-branded wrapper on a free public API has no reason to exist except as a demo. Portfolio: small. **Verdict:** build the *scorer* as the new `filters.py` inside Product 1 or 2; do not ship it as its own product.

### Product 5 — **Pump.fun data pipeline sold to other traders**

**Pitch.** Ingest `newToken` + trades + graduations, store, expose as WebSocket/REST.

**Reuses.** `scanner.py` WS listener, `database.py` connection pattern. **~15%.**

**Cut.** Everything else.

**Build new.** Everything that matters: Geyser/gRPC ingestion, a real time-series store (SQLite-with-a-connection-per-call at `database.py:17-24` will not hold a 42k-launch day), historical backfill, auth, billing.

**Payoff.** Negative. PumpPortal's `subscribeNewToken` is free; trade streams are 0.01 SOL per 10k messages ([PumpPortal fees](https://pumpportal.fun/fees/), excerpt). NoLimitNodes sells PumpSwap streams at $49–199/mo; Bitquery has two years of indexed history across GraphQL/Kafka/gRPC ([Bitquery](https://bitquery.io/blog/best-pump-fun-api)). A solo builder cannot compete on uptime, history, or price. **Do not build.**

---

## 3. Ranking

Score = (fraction of current code that survives) × (realistic payoff, 1–5, blending money, users, and portfolio signal).

| Rank | Product | Code reuse | Payoff (1–5) | Score | One-line payoff |
|---|---|---|---|---|---|
| 1 | **Maineiac Bench** — signal-source forward-test scoreboard | ~0.70 | 4 | 2.8 | Audited track record for `maineiac-alpha` plus a small paid niche nobody has cleanly filled; strongest portfolio story that also has a money path |
| 2 | **Reference bot + post-mortem write-up** | ~0.85 | 3 | 2.55 | Zero money, highest portfolio signal, one month; the only option that reuses the trading core |
| 3 | **Learned wallet scoreboard alerts** | ~0.45 | 2 | 0.9 | Thin margin under Cielo/GMGN; only viable folded into #1 |
| 4 | **Maine-branded rug detector** | ~0.20 | 1.5 | 0.3 | Wrapper on free RugCheck; useful only as the new `filters.py` inside #1/#2 |
| 5 | **Pump.fun data pipeline** | ~0.15 | 1 | 0.15 | Competing with free and with Bitquery; do not build |
| — | **Sniping (current premise)** | 1.0 | 0 | 0 | Core non-functional; live path guaranteed loss (REVIEW.md §1.3 step 5); no infra to compete |

Recommendation: do #2 first (three weeks, forces the core bugs to be understood and documented), then #1 on top of the cleaned repo. #2's write-up becomes #1's launch post.

---

## 4. What to keep from the current repo no matter what

- **`paper_broker.py`** and `tests/test_paper_broker.py`: explicit two-sided slippage model, SQLite-backed virtual account, singleton loaded lazily. Fix `_fallback_buy_tokens` (`:148-150`) to refuse rather than invent a fill.
- **`database.py` schema**: `trade_features` → `trade_outcomes` → `learned_weights` is a legitimate small feature store; `_ensure_columns` (`:27-32`) is a clean idempotent migration pattern; `is_sim` + `wipe_sim_trades` (`:654-700`) keeps synthetic data separable. Replace the connection-per-call pattern before scaling.
- **`learner.py`**: the aggregation (`_stats_for`, buckets by source/score/hour/DOW, per-wallet), the capped soft adjustments, and the toxic-source cooldown (`:532-640`). This is an evaluation library, not a trading brain, and it is good as one.
- **`risk_governor.py`**: `compute_drawdown_sol` and `compute_loss_streak` are pure and tested; the persisted cooldown via `learned_weights` is a neat trick.
- **`digest.py`**: the payload/message split (`build_digest_payload` / `build_digest_message`) is the right shape; testable without Telegram.
- **`alpha_source.py`** mint extraction (`extract_refs`, `canonicalize_mint`, `resolve_pair_to_mint`, `:155-365`) and its 30 tests. This is the most reusable code in the repo for any URL-in-Telegram ingestion.
- **`config.py:is_live_trading()`** dual gate. Keep the pattern even if live trading is deleted.
- **The offline-test discipline**: 73 tests, 1.7 s, no network. Extend it to whatever survives.
- **`App.jsx` Learning and Analytics panels** (`:339-568`, `:867-964`), including the equity-curve rendering.

Drop without regret: `copier.py` (dead on arrival), `filters.py` scoring table (measures fields that do not exist), `DEVNET_MODE`, `START.bat --reload`, `GUIDE.md` Part 10, the "Seed learning" framing of `sim_replay.py` in `README.md`, `aiohttp` and `anchorpy` from `requirements.txt` (never imported).

---

## 5. One outside-the-norm idea

**Turn the risk governor inward and sell it as a tilt-detector for people who trade on Trojan and Photon.** Every module that actually works in this repo — `risk_governor.py`'s drawdown and loss-streak math, `learner.py`'s per-source expectancy and cooldown, `digest.py`'s Telegram summary, the `trade_features`/`trade_outcomes` store — is about *evaluating a stream of closed trades*, and none of it cares whether the trades were made by this bot. Point it at the user's *own* wallet via a Helius parsed-transaction webhook instead of at `sniper.py`, tag each trade with how it was sourced (their copy-trade wallet, a call channel, a manual entry — reusing the source/wallet buckets), and the product becomes: "Your copy trades from wallet X are −18% expectancy over 30 days and you are four losses deep; the governor says stop for 30 minutes." The ~94% of memecoin wallets that lose money ([Cointribune](https://www.cointribune.com/en/crypto-solana-memecoins-trap-nearly-94-of-traders), excerpt) mostly do not lose to a lack of alpha; they lose to size-up-after-loss behavior that `compute_loss_streak` and `apply_size_multiplier` already model. Nobody in the Solana bot ecosystem is selling discipline; they are all selling speed and a 1% fee on the next trade, which means their incentive is the opposite of yours. The Maine brand fits this better than it fits sniping — a dry, stubborn, "put the phone down" accountability bot is a persona, and personas are the only moat a solo builder has. **[unverified]**: I found PnL leaderboards and wallet trackers (Kolscan, GMGN, MadeOnSol) but no drawdown-triggered, source-attributed behavioral coach for memecoin traders; there may be one I did not find. Cost to try: the webhook ingestion (~300 lines) plus multi-tenant Telegram (~200 lines) on top of code that already exists and already has tests.
