# KOL tracker + scorer

**Question it answers:** behind which KOLs can a follower actually make money,
and which ones are selling to their followers?

It never trades. Like the journal, it measures first. Copy trading stays off
until this tool shows a wallet that is worth copying.

## Use

```
maineiac kol add <wallet> <label>     # build your list (KOLscan, X, Fomo profiles)
maineiac kol backfill                 # their past swaps -> KOL P&L right away
maineiac kol watch                    # live tracking in the foreground
# or set KOL_ENABLED=true and it runs inside `maineiac start`
maineiac kol report                   # verdict per wallet (also GET /kol)
```

Use a Helius `RPC_URL`. The websocket URL is worked out from it.

## What gets measured

| Column | Meaning |
|---|---|
| KOL med / win / SOL | The wallet's own closed positions, from its buys and sells (average cost) |
| copy n / med / p10 | A simulated follower: gets in `KOL_COPY_DELAY_S` after the buy and out the same delay after the KOL's first sell (or at 1h), with fee and slippage on both legs |
| gap | How much higher the follower's entry price was than the KOL's own fill |
| farmed | Share of buys the KOL exited within 5 minutes while followers were net buying |

Verdicts: **COPY** (follower median > 0), **FADE** (follower median < 0 and
farmed ≥ 40%: their buy is where followers become exit liquidity), **SKIP**,
or **NEED DATA** below `KOL_MIN_SAMPLES` complete copy trades.

Ranking uses the median and p10, never the mean.

## Honest limits

- Copy samples only come from **live** buys. A backfill gives KOL P&L, not
  copy returns. Expect days of `watch` before verdicts show up.
- A buy spotted late (for example, the websocket was down) marks its early
  samples **missed**. They are never recorded late at the wrong price. If the
  report says many samples are missed, fix the connection before trusting
  anything.
- Swaps are read from the signer's balance changes, so any venue counts. Swaps
  quoted in USDC or USDT, and multi-token hops, are skipped.
- Price samples come from the token's own signature tape. That covers
  pump.fun curves and PumpSwap. Raydium-only tokens may come back empty.
- A KOL who trades through several wallets will look like several wallets.

## Cost

Each wallet costs one signature call per poll (`KOL_POLL_SECONDS`) plus
transaction reads when it trades. Each live buy costs about 7 price samples and
one follower-flow read of up to 300 transactions. That is fine for a list of
about 30 wallets on a paid Helius plan.
