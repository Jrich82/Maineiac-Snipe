"""
kol_parse.py — turn one getTransaction result into swaps, venue-agnostic.

A KOL can buy on the pump.fun curve, in a PumpSwap pool, or through Jupiter,
Axiom, Photon or Fomo. Decoding each program's instructions would mean one
decoder per venue and a silent miss every time one changes. Instead this reads
what every venue leaves behind: the signer's balance changes. If a signer's
balance of exactly one token went up while their SOL went down, they bought it;
the reverse is a sell. Price is SOL moved over tokens moved, so fees, priority
tips and slippage are in it, which is what a copier would actually pay too.

Only signers count. A pool vault or the bonding curve also changes balance in
the opposite direction (the curve "sells" every time a user buys), but a PDA
never signs, so restricting to signers drops the counterparty side cleanly.

SOL is the owner's lamports plus their wrapped-SOL token balance, because some
routers wrap first. Opening a token account costs rent that comes back when the
account closes; that is not part of the trade, so it is added back on the buy
that opened the account and taken off the sell that closed it.

Not read: swaps quoted in USDC/USDT (skipped, not mispriced), swaps that touch
two non-SOL tokens at once (multi-hop into another memecoin), plain transfers.
"""

from __future__ import annotations

from typing import Any

WSOL = "So11111111111111111111111111111111111111112"
# Quote mints this module refuses to price rather than misprice as SOL.
NON_SOL_QUOTES = {
    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",  # USDC
    "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",  # USDT
}
TOKEN_ACCOUNT_RENT = 2_039_280   # lamports; SPL account. Token-2022 accounts differ by a few thousand.
DUST_LAMPORTS = 10_000           # below this a SOL change is fees, not a trade


def account_keys(tx: dict[str, Any]) -> list[str]:
    """All account keys in index order, including v0 lookup-table addresses."""
    msg = (tx.get("transaction") or {}).get("message") or {}
    keys = [k if isinstance(k, str) else k.get("pubkey", "") for k in msg.get("accountKeys") or []]
    loaded = (tx.get("meta") or {}).get("loadedAddresses") or {}
    return keys + list(loaded.get("writable") or []) + list(loaded.get("readonly") or [])


def signers(tx: dict[str, Any]) -> list[str]:
    msg = (tx.get("transaction") or {}).get("message") or {}
    keys = msg.get("accountKeys") or []
    # jsonParsed marks signers per key; json encoding gives a header count.
    if keys and isinstance(keys[0], dict):
        return [k["pubkey"] for k in keys if k.get("signer")]
    n = int((msg.get("header") or {}).get("numRequiredSignatures") or 0)
    return [k for k in keys[:n] if isinstance(k, str)]


def _token_rows(meta: dict[str, Any], which: str) -> dict[tuple[str, str], tuple[int, int, int]]:
    """(owner, mint) -> (raw amount summed, decimals, number of accounts)."""
    out: dict[tuple[str, str], tuple[int, int, int]] = {}
    for row in meta.get(which) or []:
        owner, mint = row.get("owner"), row.get("mint")
        if not owner or not mint:
            continue
        ui = row.get("uiTokenAmount") or {}
        amt = int(ui.get("amount") or 0)
        dec = int(ui.get("decimals") or 0)
        a, _, n = out.get((owner, mint), (0, dec, 0))
        out[(owner, mint)] = (a + amt, dec, n + 1)
    return out


def swaps(tx: dict[str, Any] | None, *, owner: str | None = None, mint: str | None = None) -> list[dict[str, Any]]:
    """
    Swaps in one transaction, one per signer at most.

    owner: only this wallet's swap. mint: only swaps of this token.
    Each swap: {sig, slot, ts, owner, mint, side, sol, tokens, price}
    where sol is SOL spent (BUY) or received (SELL), tokens is UI amount,
    price is SOL per token.
    """
    if not tx:
        return []
    meta = tx.get("meta") or {}
    if meta.get("err") is not None:
        return []
    keys = account_keys(tx)
    pre_l, post_l = meta.get("preBalances") or [], meta.get("postBalances") or []
    pre_t, post_t = _token_rows(meta, "preTokenBalances"), _token_rows(meta, "postTokenBalances")
    sigs = (tx.get("transaction") or {}).get("signatures") or [""]
    out: list[dict[str, Any]] = []
    for who in signers(tx):
        if owner and who != owner:
            continue
        try:
            i = keys.index(who)
            lamports = int(post_l[i]) - int(pre_l[i])
        except (ValueError, IndexError):
            continue
        deltas: dict[str, tuple[int, int, int]] = {}   # mint -> (raw delta, decimals, accounts opened(+)/closed(-))
        for m in {m for (o, m) in pre_t if o == who} | {m for (o, m) in post_t if o == who}:
            a0, d0, n0 = pre_t.get((who, m), (0, 0, 0))
            a1, d1, n1 = post_t.get((who, m), (0, d0, 0))
            if a1 != a0 or n1 != n0:
                deltas[m] = (a1 - a0, d1 or d0, n1 - n0)
        wsol = deltas.pop(WSOL, (0, 9, 0))
        sol_raw = lamports + wsol[0]
        moved = {m: d for m, d in deltas.items() if d[0] != 0}
        if len(moved) != 1:
            continue
        (m, (raw, dec, opened)), = moved.items()
        if m in NON_SOL_QUOTES or (mint and m != mint):
            continue
        # Rent for opening/closing the token account is not part of the price.
        sol_raw += opened * TOKEN_ACCOUNT_RENT
        tokens = raw / (10 ** dec) if dec else float(raw)
        if raw > 0 and sol_raw < -DUST_LAMPORTS:
            side, sol = "BUY", -sol_raw / 1e9
        elif raw < 0 and sol_raw > DUST_LAMPORTS:
            side, sol = "SELL", sol_raw / 1e9
        else:
            continue
        out.append({
            "sig": sigs[0], "slot": tx.get("slot"), "ts": tx.get("blockTime"),
            "owner": who, "mint": m, "side": side, "sol": sol,
            "tokens": abs(tokens), "price": sol / abs(tokens) if tokens else 0.0,
        })
    return out
