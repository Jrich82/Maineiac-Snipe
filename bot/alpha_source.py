"""
alpha_source.py — Maineiac Alpha signal poller

Polls maineiac-alpha REST (default http://127.0.0.1:3005) for Solana token
signals and feeds candidates into the same filter → auto-snipe pipeline as
the pump.fun scanner.

Alpha item shape (from GET /new-tokens, /trending, /feed):
  {id, type, title, summary, url, chain, score (1-10), timestamp, tags[]}

Mint addresses are not a top-level field; we extract them from known URL
patterns (DexScreener Solana token URLs, etc.). Non-Solana / unparseable
items are skipped.
"""

from __future__ import annotations

import asyncio
import re
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

import httpx

from bot.config import (
    ALPHA_ENABLED,
    ALPHA_BASE_URL,
    ALPHA_POLL_SECONDS,
    ALPHA_MIN_SCORE,
    ALPHA_SCORE_BOOST,
    AUTO_SNIPE,
    MIN_SCORE,
)
from bot.filters import score_token
from bot import state
from bot.notifications import notify_high_score_token

# Solana base58 mint (32–44 chars).
_MINT_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")

# DexScreener: https://dexscreener.com/solana/<mint>
_DEX_SOL_RE = re.compile(
    r"dexscreener\.com/solana/([1-9A-HJ-NP-Za-km-z]{32,44})",
    re.IGNORECASE,
)

# GeckoTerminal token pages
_GECKO_TOKEN_RE = re.compile(
    r"geckoterminal\.com/solana/tokens/([1-9A-HJ-NP-Za-km-z]{32,44})",
    re.IGNORECASE,
)

_SOLANA_CHAINS = {"solana", "sol", "solana:solana"}

# Endpoints that may yield token-like signals
_POLL_PATHS = ("/new-tokens", "/trending", "/feed")


def _is_solana_chain(chain: str | None) -> bool:
    if not chain:
        return False
    return chain.strip().lower() in _SOLANA_CHAINS


def extract_mint(item: dict) -> str | None:
    """
    Best-effort mint extraction from an alpha API item.
    Prefer DexScreener / GeckoTerminal Solana token URLs; fall back to tags.
    """
    url = (item.get("url") or "").strip()
    if url:
        m = _DEX_SOL_RE.search(url)
        if m:
            return m.group(1)
        m = _GECKO_TOKEN_RE.search(url)
        if m:
            return m.group(1)
        # Generic path tail if chain says solana and last segment looks like a mint
        if _is_solana_chain(item.get("chain")):
            path = urlparse(url).path.rstrip("/")
            tail = path.split("/")[-1] if path else ""
            if _MINT_RE.match(tail):
                return tail

    for tag in item.get("tags") or []:
        if isinstance(tag, str) and _MINT_RE.match(tag):
            return tag

    # Some payloads stash address in summary as "CA: <mint>"
    summary = item.get("summary") or ""
    ca = re.search(
        r"(?:CA|mint|address)[:\s]+([1-9A-HJ-NP-Za-km-z]{32,44})",
        summary,
        re.IGNORECASE,
    )
    if ca:
        return ca.group(1)

    return None


def parse_symbol_name(title: str) -> tuple[str, str]:
    """
    Parse titles like 'NAME (SYMBOL) on SOLANA' or 'NEW: Name (SYM)'.
    Returns (symbol, name).
    """
    title = (title or "").strip()
    if not title:
        return "???", "UNKNOWN"

    m = re.search(r"^(.+?)\s*\(([A-Za-z0-9$._-]{1,20})\)", title)
    if m:
        name = m.group(1).replace("NEW:", "").strip() or m.group(2)
        return m.group(2).upper(), name

    parts = title.split()
    sym = parts[0][:12].upper() if parts else "???"
    return sym, title[:40]


def alpha_item_to_token(item: dict) -> dict | None:
    """
    Convert an alpha feed item into a scanner-compatible token dict.
    Returns None if not a usable Solana mint candidate.
    """
    alpha_score = float(item.get("score") or 0)
    if alpha_score < ALPHA_MIN_SCORE:
        return None

    chain = (item.get("chain") or "").lower()
    mint = extract_mint(item)
    if not mint:
        return None

    # Require Solana when chain is set; allow empty chain if URL already proved Solana
    if chain and not _is_solana_chain(chain):
        url = (item.get("url") or "").lower()
        if "/solana/" not in url and "dexscreener.com/solana" not in url:
            return None

    symbol, name = parse_symbol_name(item.get("title") or "")
    ts = item.get("timestamp") or datetime.now(timezone.utc).isoformat()

    return {
        "address": mint,
        "name": name,
        "symbol": symbol,
        "market_cap": 0,
        "holders": 0,
        "lp_locked": False,
        "buy_tax": 0,
        "sell_tax": 0,
        "timestamp": ts,
        "source": "maineiac-alpha",
        "alpha_score": alpha_score,
        "alpha_id": item.get("id"),
        "alpha_type": item.get("type"),
        "alpha_url": item.get("url"),
        "alpha_tags": list(item.get("tags") or []),
    }


def apply_alpha_boost(base_score: int, alpha_score: float) -> int:
    """Map alpha 1-10 score into a boost on the 0-100 filter scale."""
    boost = int(round(float(alpha_score) * float(ALPHA_SCORE_BOOST)))
    return max(0, min(100, base_score + boost))


def _unwrap_items(payload: Any) -> list[dict]:
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if isinstance(payload, dict):
        items = payload.get("items")
        if isinstance(items, list):
            return [x for x in items if isinstance(x, dict)]
    return []


async def fetch_alpha_items(client: httpx.AsyncClient, base_url: str) -> list[dict]:
    """GET token-related endpoints and merge/dedupe by id."""
    seen: set[str] = set()
    merged: list[dict] = []
    for path in _POLL_PATHS:
        url = base_url.rstrip("/") + path
        try:
            resp = await client.get(url, params={"limit": 50})
            resp.raise_for_status()
            for item in _unwrap_items(resp.json()):
                iid = str(item.get("id") or "")
                if iid and iid in seen:
                    continue
                if iid:
                    seen.add(iid)
                merged.append(item)
        except Exception as e:
            state.record_alpha_poll_error(f"{path}: {e}")
    return merged


async def process_alpha_items(items: list[dict], snipe_callback=None) -> dict:
    """
    Score candidates and optionally auto-snipe.
    Returns stats: {candidates, scored, sniped, skipped}.
    """
    stats = {"candidates": 0, "scored": 0, "sniped": 0, "skipped": 0}
    seen_mints: set[str] = set()

    for item in items:
        token = alpha_item_to_token(item)
        if not token:
            stats["skipped"] += 1
            continue

        mint = token["address"]
        if mint in seen_mints:
            stats["skipped"] += 1
            continue
        seen_mints.add(mint)
        stats["candidates"] += 1

        base, reasons = score_token(token)
        score = apply_alpha_boost(base, token["alpha_score"])
        reasons = list(reasons) + [f"alpha {token['alpha_score']:.1f}/10 (+boost)"]
        token["score"] = score
        token["score_reasons"] = reasons
        stats["scored"] += 1

        flag = "🔥" if score >= 80 else "✅" if score >= MIN_SCORE else "❌"
        print(
            f"[ALPHA] {flag} {token['symbol']} | Score: {score} | "
            f"alpha={token['alpha_score']:.1f} | {mint[:8]}..."
        )

        state.add_token(token)

        if score >= 85:
            await notify_high_score_token(token)

        if AUTO_SNIPE and score >= MIN_SCORE and snipe_callback:
            if not state.is_active():
                print(f"[ALPHA] ⏸ Bot paused — skipping auto-snipe of {token['symbol']}")
                continue
            print(f"[ALPHA] ⚡ Auto-sniping {token['symbol']} (score {score})")
            result = await snipe_callback(token)
            if result:
                stats["sniped"] += 1

    return stats


async def run_alpha_source(snipe_callback=None):
    """
    Background loop: poll alpha REST and feed candidates into the pipeline.
    No-ops when ALPHA_ENABLED is false.
    """
    if not ALPHA_ENABLED:
        state.log("INFO", "Alpha signal source disabled (ALPHA_ENABLED=false)")
        return

    base = ALPHA_BASE_URL.rstrip("/")
    interval = max(5, int(ALPHA_POLL_SECONDS))
    state.log("INFO", f"Alpha signal source enabled — polling {base} every {interval}s")

    async with httpx.AsyncClient(timeout=15.0) as client:
        while True:
            try:
                try:
                    h = await client.get(f"{base}/health")
                    healthy = h.status_code == 200
                except Exception:
                    healthy = False

                if not healthy:
                    state.record_alpha_poll(
                        ok=False,
                        candidates=0,
                        message=f"alpha unreachable at {base}",
                    )
                    state.log("WARN", f"Alpha unreachable at {base} — retrying in {interval}s")
                else:
                    items = await fetch_alpha_items(client, base)
                    stats = await process_alpha_items(items, snipe_callback=snipe_callback)
                    state.record_alpha_poll(
                        ok=True,
                        candidates=stats["candidates"],
                        message=(
                            f"polled {len(items)} items → "
                            f"{stats['candidates']} sol candidates, "
                            f"{stats['sniped']} sniped"
                        ),
                        extra=stats,
                    )
            except Exception as e:
                state.record_alpha_poll(ok=False, candidates=0, message=str(e))
                state.log("WARN", f"Alpha poll error: {e}")

            await asyncio.sleep(interval)


if __name__ == "__main__":
    async def _demo():
        async def dummy(token):
            print(f"[TEST] Would snipe: {token['symbol']} {token['address']}")
            return None
        await run_alpha_source(snipe_callback=dummy)

    asyncio.run(_demo())
