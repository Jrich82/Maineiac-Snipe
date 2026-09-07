"""
verify_curve_decode.py — one-command check that the bonding-curve decoder is right.

Why: bot/journal.py decodes the pump.fun BondingCurve account by fixed byte
offsets taken from the public program IDL. The review could not verify that
against a live account (sandbox had no chain access). Every curve price the
trader uses and every journal checkpoint depends on it, so run this once on
a machine with RPC access before trusting either.

What it does:
  1. Picks a mint: --mint <address>, else the most recent pump.fun candidate in
     the local journal (data/maineiac.db) that has a bondingCurveKey.
  2. Derives the bonding-curve PDA from the mint (seeds ["bonding-curve", mint]
     under the pump program) and compares it to the key PumpPortal reported.
     A match confirms both the PDA derivation and the feed field.
  3. Fetches the account, decodes it, and prints reserves, price, market cap,
     and the `complete` flag.
  4. If the journal has the PumpPortal marketCapSol for that mint, compares the
     decoded market cap to it. They should agree to within a few percent unless
     the token has traded since the message (in which case both numbers are
     shown and you compare against Solscan by eye).

Run:
  python scripts/verify_curve_decode.py
  python scripts/verify_curve_decode.py --mint <mint address>
  python scripts/verify_curve_decode.py --curve <bonding curve address>
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

PUMP_PROGRAM = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
TOKEN_SUPPLY_WHOLE = 1_000_000_000  # pump.fun fixed supply


def derive_curve_pda(mint: str) -> str:
    from solders.pubkey import Pubkey
    pda, _bump = Pubkey.find_program_address(
        [b"bonding-curve", bytes(Pubkey.from_string(mint))], Pubkey.from_string(PUMP_PROGRAM)
    )
    return str(pda)


def pick_from_journal() -> dict | None:
    from bot import database as db
    rows = db.get_decisions(limit=200)
    for r in rows:
        if r.get("bonding_curve") and r.get("source") == "pump.fun":
            return r
    return None


async def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--mint", help="token mint to check (default: newest pump.fun candidate in the journal)")
    ap.add_argument("--curve", help="bonding-curve account to decode directly (skips PDA derivation)")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    from bot import config as cfg
    from bot import journal

    row = None
    mint = args.mint
    curve = args.curve
    if not curve and not mint:
        row = pick_from_journal()
        if not row:
            print("No pump.fun candidate with a bondingCurveKey in the journal yet, and no --mint given.\n"
                  "Run the bot in paper mode for a few minutes first, or pass --mint <address>.")
            return 2
        mint = row["mint"]
    if mint and not curve:
        curve = derive_curve_pda(mint)

    out: dict = {"rpc_url": cfg.redact_url(cfg.RPC_URL), "mint": mint, "curve_pda": curve}
    if row:
        out["pumpportal_bonding_curve"] = row.get("bonding_curve")
        out["pda_matches_pumpportal"] = (row.get("bonding_curve") == curve)
        out["pumpportal_market_cap_sol"] = row.get("market_cap_sol")
        out["seen_at"] = row.get("seen_at")

    accounts = await journal.fetch_accounts([curve])
    acct = accounts[0] if accounts else None
    if not acct or not acct.get("data"):
        out["result"] = "ACCOUNT_NOT_FOUND"
        print(json.dumps(out, indent=2))
        print("\nThe curve account was not found. Either the mint is not a pump.fun token, the RPC is behind, "
              "or the PDA derivation is wrong. Check the address on Solscan.")
        return 1

    dec = journal.decode_bonding_curve(acct["data"][0])
    out["decoded"] = dec
    out["derived"] = {
        "price_sol_per_whole_token": dec["price_sol_per_token"],
        "market_cap_sol_1B_supply": (dec["price_sol_per_token"] or 0) * TOKEN_SUPPLY_WHOLE,
        "virtual_sol": dec["v_sol_lamports"] / 1e9,
        "virtual_tokens_whole": dec["v_tokens_raw"] / 1e6,
        "real_sol": dec["real_sol_lamports"] / 1e9,
        "complete": dec["complete"],
    }
    # Plausibility: a fresh curve starts near 30 virtual SOL / 1.073e9 virtual tokens
    plaus = []
    if not (1 <= out["derived"]["virtual_sol"] <= 1000):
        plaus.append(f"virtual_sol {out['derived']['virtual_sol']:.3f} outside 1-1000 SOL")
    if not (1e8 <= out["derived"]["virtual_tokens_whole"] <= 1.2e9):
        plaus.append(f"virtual_tokens {out['derived']['virtual_tokens_whole']:.0f} outside 1e8-1.2e9")
    if dec["token_total_supply_raw"] not in (TOKEN_SUPPLY_WHOLE * 10**6,):
        plaus.append(f"token_total_supply_raw {dec['token_total_supply_raw']} != 1e15 (1B tokens, 6 decimals)")
    out["plausibility_warnings"] = plaus
    if row and row.get("market_cap_sol"):
        ratio = out["derived"]["market_cap_sol_1B_supply"] / float(row["market_cap_sol"])
        out["mcap_ratio_decoded_vs_pumpportal"] = round(ratio, 4)
    out["result"] = "OK" if not plaus else "SUSPICIOUS_LAYOUT"

    if args.json:
        print(json.dumps(out, indent=2, default=str))
    else:
        print(f"RPC:            {cfg.redact_url(cfg.RPC_URL)}")
        print(f"Mint:           {mint}")
        print(f"Curve PDA:      {curve}")
        if row:
            print(f"PumpPortal key: {row.get('bonding_curve')}  match={out['pda_matches_pumpportal']}")
        d = out["derived"]
        print(f"Virtual SOL:    {d['virtual_sol']:.4f}    Virtual tokens: {d['virtual_tokens_whole']:,.0f}")
        print(f"Real SOL:       {d['real_sol']:.4f}    Complete: {d['complete']}")
        print(f"Price:          {d['price_sol_per_whole_token']:.10f} SOL/token")
        print(f"Market cap:     {d['market_cap_sol_1B_supply']:.2f} SOL  (1B supply)")
        if row and row.get("market_cap_sol"):
            print(f"PumpPortal MC:  {float(row['market_cap_sol']):.2f} SOL at {row.get('seen_at')}  "
                  f"(ratio {out['mcap_ratio_decoded_vs_pumpportal']})")
        if plaus:
            print("\nWARNINGS (layout may be wrong):")
            for w in plaus:
                print(f"  - {w}")
        print(f"\nResult: {out['result']}. Cross-check the market cap on https://solscan.io/token/{mint}")
    return 0 if out["result"] == "OK" else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
