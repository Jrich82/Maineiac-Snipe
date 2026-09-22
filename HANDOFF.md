# Handoff

Orientation for a new session (human or AI) picking this project up cold.
Accurate as of 2026-09-22, `main` at `601b91e`.

## Read these first, in this order

1. **`CHEATSHEET.md`** — how to run everything, FAQ, troubleshooting table.
2. **`README.md` → Status** — what works, what is knowingly broken, what the
   journal has shown so far.
3. **`REVIEW.md` §3.1–§3.3** — the five-agent review's action plan and kill
   list. §3.2 Action 5 is the decision this project is still walking toward.

Skip `review/agents/*.md` unless you need detail on a specific finding. They
are long, and their conclusions are already folded into `REVIEW.md`.

## What this project actually is now

It started as a pump.fun sniper bot. A five-agent review in early September
found the sniping core non-functional and the strategy probably negative-EV,
and recommended proving or disproving that with data rather than opinion.

So the honest description today is: **a measurement instrument for pump.fun
launches, with a trading core attached that is deliberately not firing.**
That ordering is intentional. Do not "fix" the scorer so it starts buying
without first having a reason from the data.

Three layers, roughly:

| Layer | Files | State |
|---|---|---|
| Instrument | `journal.py`, `sweep.py`, `metadata.py`, `pools.py`, `early_trades.py` | Where the work is. Actively growing. |
| Trading core | `scanner.py`, `filters.py`, `sniper.py`, `trader.py`, `settlement.py`, `limits.py` | Safe, tested, mostly idle by design. |
| Operations | `cli.py`, `health.py`, `protocol_watch.py`, `console.py`, `scripts/` | Keeps an unattended run alive and honest. |

## Current state

- `main` at `601b91e`. Working tree clean, no open PRs.
- **279 offline tests pass** (`maineiac test`), CI runs them on every push.
- Default configuration is paper mode with `AUTO_SNIPE=false`. Nothing
  auto-buys. That is the recommended way to run it.

## What works and is tested

- Paper trading behind a dual live gate (`PAPER_MODE=false` **and**
  `CONFIRM_LIVE=YES` both required for real funds).
- Hard loss caps on every buy from every source, both modes, not disableable:
  `MAX_POSITION_SOL`, `MAX_TOTAL_EXPOSURE_SOL`, `MAX_DAILY_LOSS_SOL`.
- API gate: Host allow-list, JSON-only mutations, bearer token on every
  POST/DELETE. RPC keys redacted at every output site.
- Confirmed live execution: `pending → sent → open`, real fill read from the
  transaction, reconciler for anything left in flight, one-seller-per-position
  lock, mode-mismatch refusal, restart-safe dedup.
- Journal: every candidate seen (bought or not), twelve price checkpoints from
  +10s to +1h, graduation tracking into PumpSwap, first-minute buyer analysis.
- Loop liveness: heartbeats per loop, `GET /health` returns 503 when stale,
  watchdog alerts on edges only. The loops cannot crash, so a stall would
  otherwise be silent.
- Protocol drift watch: notices pump.fun changing under us and logs CRITICAL.
  It never changes what the bot does.

## Known broken or unverified — do not assume otherwise

- **pump.fun auto-snipe cannot fire, by design.** The scorer is fail-closed and
  the feed supplies one scorable signal, so tokens score at most 10 against
  `MIN_SCORE=65`. Rebuilding scoring is pending the journal data.
- **Copy trading is non-functional and off** (`COPY_TRADING_ENABLED=false`).
  `copier.py` still reads `accountKeys` from a `logsNotification` that does not
  carry it, and looks for `outputMint` in program logs where it does not
  appear. If those parses were fixed without a per-wallet budget, it would
  blind-buy on every swap of a watched wallet, sells included. Leave it off.
- **The live path has never run against mainnet.** Every live-path test uses
  fakes. Before trusting it: one manual snipe of a tiny amount, watched through
  `pending → sent → open` and back out.
- Learner hour-of-day / day-of-week buckets, 3-trade per-wallet adjustments and
  `MIN_SCORE` recommendations still fit noise at current sample floors. Treat
  `GET /learning` as descriptive, not prescriptive.

## What the data has shown

- **Price at 30s is a real signal and a useless filter.** 77% of eventual
  graduates are at 1.5x by thirty seconds — alongside ~7x as many that get
  there and collapse. This is why `early_trades.py` looks at *who* bought.
- **The tail is after graduation.** The first two graduates followed into their
  PumpSwap pools were at 5.9x and 104x their graduation price. An exit that
  closes at graduation closes where the payoff starts.
- **pump.fun changes without announcement.** Mayhem mode, non-SOL-quoted
  curves, and a feed sending the wrong account for one launch in eight all
  landed in a single week, each found days late by hand.

## The open question

`REVIEW.md` Action 5: rebuild the entry around the pump.fun program, or
repurpose the stack into something with a clearer payoff.

The three commands that inform it:

```
maineiac summary                 # base rate: what fraction reach 1.5x / 2x / collapse
maineiac summary --by creator_nth   # or socials, dev_buy, market_cap, v_sol, ...
maineiac sweep --top 10          # does any exit rule have a positive MEDIAN trade?
```

The decision rule: **if no exit rule clears the base rate on median, no entry
filter fixes that.** Rank on median and p10, never mean — memecoin returns are
fat-tailed and the mean is one lucky path.

There is a standing risk worth naming: measurement can become the project. The
instrument is good; at some point it has to produce a verdict.

## Outstanding work, roughly by priority

- **(blocked on data)** Action 5 decision, then either the rebuild or the pivot.
- **(blocked on data)** Rebuild scoring on fields that exist: creator buy share,
  `creator_nth`, socials from metadata, `vSolInBondingCurve`, and whatever
  `early_trades` turns up.
- Freeze the learner's noisy outputs (hour/DOW buckets, 3-trade wallet
  adjustments, `MIN_SCORE` recommendations) until n ≥ 100 per cell.
- Curve-math paper fills. `paper_broker.py` still fills from a Jupiter quote
  plus a flat `SLIPPAGE_PERCENT` haircut; the curve decoder now exists to
  compute a real constant-product fill including the 1.25% fee.
- `GUIDE.md` Part 9c still presents `sim_replay` as "seed learning." It is
  excluded from the learner by default now and is really a test fixture.
- Jupiter still defaults to the unmaintained `/swap/v1`. URLs are
  env-overridable for Swap V2.

## Working with Jon

- Be direct. Correct mistakes, especially anything that could cost money or
  break a running collection. Do not validate a bad idea.
- Never set `CONFIRM_LIVE=YES`, start live trading, or run anything that spends
  SOL without being explicitly asked. Flag the risk before acting.
- Self-taught builder: explain the reasoning, don't just hand over commands.
- Keep sessions focused and short-lived. A single long session here once burned
  a full rate limit; a fresh session per chunk of work is much cheaper.
