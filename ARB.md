# Arb scout

**Question it answers:** after big swaps knock a token's pools out of line, how
many gaps pay after fees, tip and tx cost? And how many of those stay open long
enough for a bot on home internet to take?

It never trades. It is backrun arbitrage only. Sandwiching is not built and won't be.

## Use

```
maineiac arb scan <mint> [<mint> ...] --tx 2000   # replay history: an answer in minutes
maineiac arb scan <mint> --latency 2              # what if our bot were faster?
maineiac arb add <mint> <label>                   # keep watching live
maineiac arb watch                                # or ARB_ENABLED=true inside `maineiac start`
maineiac arb report
```

Good candidates are graduated pump.fun tokens that have pools on both PumpSwap
and Raydium. Pros often skip them because the dollars are too small for them.

## Reading the output

- **closed in the same slot:** taken inside the whale's own block, usually by a
  Jito bundle. We can't reach these.
- **reachable at N slots:** still open N slots (about N × 0.4s) after it
  opened, with the profit still on the table at that point.
- **suspicious:** stayed open past 30s. Real free money rarely sits that long.
  Usually it means a pool fee tier or token tax the model doesn't know about.
  These are left out of the totals. Check them by hand.

**Decision rule:** if a week of scans shows nearly every gap closing in the same
slot, or reachable crumbs that don't cover a Helius plan, don't build the
executor.

## Honest limits

- Only constant-product pools are read: PumpSwap, Raydium AMM v4 and Raydium
  CPMM. Concentrated pools (Meteora DLMM, Orca, Raydium CLMM) price differently
  and would show fake gaps.
- Pool fees are defaults (`ARB_FEE_BPS_*`), not read from each pool.
- Timing is on-chain (slots), so history is as good as live. Your own
  reaction time is the `ARB_OUR_LATENCY_SLOTS` assumption. Measure it before
  trusting "reachable".
- Profit assumes you'd take the best size at that moment and pay the tip in
  `ARB_TIP_SOL`. When a gap is contested, the tip goes up until most of the
  profit is gone.
