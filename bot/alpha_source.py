"""
alpha_source.py — Maineiac Alpha signal poller

Polls maineiac-alpha REST (default http://127.0.0.1:3005) for Solana token
signals and feeds candidates into the same filter → auto-snipe pipeline as
the pump.fun scanner.

Alpha item shape (from GET /new-tokens, /trending, /feed):
  {id, type, title, summary, url, chain, score (1-10), timestamp, tags[]}

Mint addresses are not a top-level field; we extract them from known URL
patterns (DexScreener, GeckoTerminal, Birdeye, Solscan, pump.fun, etc.).

Assumptions (mint vs pair):
  - Prefer an explicit *token mint* over a *pair/pool* address when both appear.
  - GeckoTerminal `/solana/tokens/<mint>` → mint.
  - GeckoTerminal `/solana/pools/<pair>` → pair only; we resolve base mint via
    DexScreener public API when possible (offline extract returns None for pair-only).
  - DexScreener `/solana/<addr>` is ambiguous (token OR pair page). We treat it as
    a mint candidate offline (common for pump.fun `…pump` mints). If it was actually
    a pair, Jupiter/sniper will fail safely; optional resolve can recover the base mint.
  - Non-Solana / unparseable items are skipped. ALPHA_MIN_SCORE gating is unchanged.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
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
    SOL_MINT,
)
from bot.filters import score_token
from bot import state
from bot.notifications import notify_high_score_token

# Solana base58 alphabet is case-sensitive and excludes 0/O/I/l.
# DexScreener (and some feeds) lowercase path segments, turning L→l and breaking
# strict base58 — so URL capture uses a case-insensitive address shape, then we
# canonicalize via DexScreener when processing.
_BASE58_ADDR = r"[1-9A-HJ-NP-Za-km-z]{32,44}"
_ADDR_SHAPE_RE = re.compile(rf"^{_BASE58_ADDR}$", re.IGNORECASE)
# Strict (case-sensitive) — for already-canonical addresses
_MINT_RE = re.compile(rf"^{_BASE58_ADDR}$")

# DexScreener: https://dexscreener.com/solana/<mint-or-pair>[?…]
_DEX_SOL_RE = re.compile(
    rf"dexscreener\.com/solana/({_BASE58_ADDR})",
    re.IGNORECASE,
)

# GeckoTerminal token pages (mint)
_GECKO_TOKEN_RE = re.compile(
    rf"geckoterminal\.com/solana/tokens/({_BASE58_ADDR})",
    re.IGNORECASE,
)

# GeckoTerminal pool pages (pair address — NOT a mint)
_GECKO_POOL_RE = re.compile(
    rf"geckoterminal\.com/solana/pools/({_BASE58_ADDR})",
    re.IGNORECASE,
)

# Birdeye token page (require solana chain hint in URL or query)
_BIRDEYE_RE = re.compile(
    rf"birdeye\.so/token/({_BASE58_ADDR})",
    re.IGNORECASE,
)

# Solscan / Solana Explorer token pages
_SOLSCAN_RE = re.compile(
    rf"(?:solscan\.io|explorer\.solana\.com)/token/({_BASE58_ADDR})",
    re.IGNORECASE,
)

# pump.fun coin page
_PUMPFUN_RE = re.compile(
    rf"pump\.fun/(?:coin|token)/({_BASE58_ADDR})",
    re.IGNORECASE,
)

# Jupiter token / studio links
_JUPITER_RE = re.compile(
    rf"jup\.ag/(?:tokens|token)/({_BASE58_ADDR})",
    re.IGNORECASE,
)

_SOLANA_CHAINS = {"solana", "sol", "solana:solana"}

# Endpoints that may yield token-like signals
_POLL_PATHS = ("/new-tokens", "/trending", "/feed")

# Public DexScreener pair lookup (no API key) — used to turn pool addresses into mints
_DEX_PAIR_API = "https://api.dexscreener.com/latest/dex/pairs/solana/{pair}"


@dataclass
class SolanaRefs:
    """Addresses found on an alpha item, separated by role."""

    mints: list[str] = field(default_factory=list)
    pairs: list[str] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)

    def preferred_mint(self) -> str | None:
        """Return first mint if any (never a pair)."""
        return self.mints[0] if self.mints else None

    def preferred_pair(self) -> str | None:
        return self.pairs[0] if self.pairs else None


def _is_solana_chain(chain: str | None) -> bool:
    if not chain:
        return False
    return chain.strip().lower() in _SOLANA_CHAINS


def _is_addr_shape(addr: str | None) -> bool:
    return bool(addr and _ADDR_SHAPE_RE.match(addr))


def _push_unique(bucket: list[str], addr: str | None) -> None:
    if not _is_addr_shape(addr):
        return
    assert addr is not None
    # Dedupe case-insensitively; keep first-seen casing
    low = addr.lower()
    if any(x.lower() == low for x in bucket):
        return
    bucket.append(addr)


def _birdeye_is_solana(url: str) -> bool:
    u = url.lower()
    if "chain=solana" in u or "chain=sol" in u:
        return True
    # path-style or missing chain: only accept when item.chain says solana
    return False


def extract_refs(item: dict) -> SolanaRefs:
    """
    Collect Solana mint and pair addresses from an alpha item.

    Preference order for mints (first wins via preferred_mint):
      1) GeckoTerminal /tokens/
      2) pump.fun / Birdeye / Solscan / Jupiter token URLs
      3) DexScreener /solana/<addr> (ambiguous but usually usable)
      4) Explicit CA/mint in summary or mint-shaped tags
      5) Generic path tail only when chain is Solana and path is NOT /pools/
    Pairs (GeckoTerminal /pools/, or DexScreener addr also recorded as pair-candidate
    only when path clearly says pools) are kept separately for optional resolve.
    """
    refs = SolanaRefs()
    url = (item.get("url") or "").strip()
    chain_sol = _is_solana_chain(item.get("chain"))

    if url:
        m = _GECKO_TOKEN_RE.search(url)
        if m:
            _push_unique(refs.mints, m.group(1))
            refs.sources.append("gecko_token")

        m = _GECKO_POOL_RE.search(url)
        if m:
            _push_unique(refs.pairs, m.group(1))
            refs.sources.append("gecko_pool")

        m = _PUMPFUN_RE.search(url)
        if m:
            _push_unique(refs.mints, m.group(1))
            refs.sources.append("pumpfun")

        m = _SOLSCAN_RE.search(url)
        if m:
            _push_unique(refs.mints, m.group(1))
            refs.sources.append("solscan")

        m = _JUPITER_RE.search(url)
        if m:
            _push_unique(refs.mints, m.group(1))
            refs.sources.append("jupiter")

        m = _BIRDEYE_RE.search(url)
        if m and (_birdeye_is_solana(url) or chain_sol):
            _push_unique(refs.mints, m.group(1))
            refs.sources.append("birdeye")

        m = _DEX_SOL_RE.search(url)
        if m:
            # Ambiguous token-or-pair; prefer as mint candidate offline.
            _push_unique(refs.mints, m.group(1))
            refs.sources.append("dexscreener")

        # Generic path tail if Solana chain and last segment looks like a mint,
        # but never treat /pools/<pair> as a mint (already captured above).
        if chain_sol and not refs.mints:
            path = urlparse(url).path.rstrip("/")
            parts = [p for p in path.split("/") if p]
            parent = parts[-2].lower() if len(parts) >= 2 else ""
            if parts and parent != "pools":
                tail = parts[-1]
                if _is_addr_shape(tail):
                    _push_unique(refs.mints, tail)
                    refs.sources.append("path_tail")

    for tag in item.get("tags") or []:
        if isinstance(tag, str) and _is_addr_shape(tag):
            _push_unique(refs.mints, tag)
            refs.sources.append("tag")

    summary = item.get("summary") or ""
    title = item.get("title") or ""
    blob = f"{summary}\n{title}"
    for label_re, src in (
        (
            rf"(?:CA|mint|address|token)[:\s#]+({_BASE58_ADDR})",
            "summary_ca",
        ),
    ):
        for m in re.finditer(label_re, blob, re.IGNORECASE):
            _push_unique(refs.mints, m.group(1))
            refs.sources.append(src)

    return refs


def extract_mint(item: dict) -> str | None:
    """
    Best-effort *token mint* extraction (offline, no network).

    Does **not** return GeckoTerminal pool/pair addresses — those need
    resolve_pair_to_mint(). Prefer mint over pair when both appear.
    """
    return extract_refs(item).preferred_mint()


def extract_pair(item: dict) -> str | None:
    """Return a Solana pair/pool address if present (e.g. GeckoTerminal /pools/)."""
    return extract_refs(item).preferred_pair()


async def resolve_pair_to_mint(
    pair: str,
    client: httpx.AsyncClient | None = None,
) -> str | None:
    """
    Resolve a Solana pair/pool address to its base token mint via DexScreener.
    Prefers the non-SOL side of the pair. Returns None on failure.
    """
    if not pair or not _is_addr_shape(pair):
        return None

    url = _DEX_PAIR_API.format(pair=pair)
    owns_client = client is None
    if owns_client:
        client = httpx.AsyncClient(timeout=10.0)

    assert client is not None
    try:
        resp = await client.get(url)
        resp.raise_for_status()
        data = resp.json()
        pair_obj = data.get("pair")
        if not pair_obj:
            pairs = data.get("pairs") or []
            pair_obj = pairs[0] if pairs else None
        if not isinstance(pair_obj, dict):
            return None

        base = (pair_obj.get("baseToken") or {}).get("address")
        quote = (pair_obj.get("quoteToken") or {}).get("address")
        # Prefer non-wrapped-SOL side
        for cand in (base, quote):
            if cand and _is_addr_shape(cand) and cand != SOL_MINT:
                return cand
        if base and _is_addr_shape(base):
            return base
        return None
    except Exception:
        return None
    finally:
        if owns_client:
            await client.aclose()



_DEX_TOKEN_API = "https://api.dexscreener.com/latest/dex/tokens/{addr}"


async def canonicalize_mint(
    addr: str,
    client: httpx.AsyncClient | None = None,
) -> str | None:
    """
    Recover canonical Solana mint casing (and prefer token over pair).

    DexScreener URLs often lowercase the path; that string is not valid base58.
    Lookup via DexScreener tokens API first, then pairs API.
    """
    if not _is_addr_shape(addr):
        return None

    # Fast path: already strict base58 (no lowercased L→l corruption).
    # Callers that only have a pool address should use resolve_pair_to_mint.
    if _MINT_RE.match(addr):
        return addr

    owns_client = client is None
    if owns_client:
        client = httpx.AsyncClient(timeout=10.0)
    assert client is not None

    try:
        try:
            resp = await client.get(_DEX_TOKEN_API.format(addr=addr))
            if resp.status_code == 200:
                pairs = resp.json().get("pairs") or []
                target = addr.lower()
                # Exact case-insensitive match on base/quote
                for p in pairs:
                    if not isinstance(p, dict):
                        continue
                    for key in ("baseToken", "quoteToken"):
                        tok = (p.get(key) or {}).get("address")
                        if tok and tok.lower() == target and tok != SOL_MINT:
                            return tok
                # Fallback: dominant non-SOL base across pairs
                bases: list[str] = []
                for p in pairs:
                    if not isinstance(p, dict):
                        continue
                    base = (p.get("baseToken") or {}).get("address")
                    if base and base != SOL_MINT and _is_addr_shape(base):
                        bases.append(base)
                if bases:
                    for b in bases:
                        if b.lower() == target:
                            return b
                    return bases[0]
        except Exception:
            pass

        resolved = await resolve_pair_to_mint(addr, client=client)
        if resolved:
            return resolved
        return None
    finally:
        if owns_client:
            await client.aclose()


def parse_symbol_name(title: str) -> tuple[str, str]:
    """
    Parse titles like 'NAME (SYMBOL) on SOLANA' or 'NEW: Name (SYM)'.
    Also handles pool titles 'SYMBOL / SOL'.
    Returns (symbol, name).
    """
    title = (title or "").strip()
    if not title:
        return "???", "UNKNOWN"

    m = re.search(r"^(.+?)\s*\(([A-Za-z0-9$._-]{1,20})\)", title)
    if m:
        name = m.group(1).replace("NEW:", "").strip() or m.group(2)
        return m.group(2).upper(), name

    # GeckoTerminal pool style: "AMD / SOL" or "TOKEN / USDT"
    m = re.match(
        r"^([A-Za-z0-9$._-]{1,20})\s*/\s*([A-Za-z0-9$._-]{1,20})",
        title,
    )
    if m:
        return m.group(1).upper(), m.group(1)

    parts = title.split()
    sym = parts[0][:12].upper() if parts else "???"
    return sym, title[:40]


def alpha_item_to_token(item: dict, mint: str | None = None) -> dict | None:
    """
    Convert an alpha feed item into a scanner-compatible token dict.
    Returns None if not a usable Solana mint candidate.

    If ``mint`` is provided (e.g. after pair resolve), use it; otherwise
    extract offline via extract_mint (pairs alone do not count).
    """
    alpha_score = float(item.get("score") or 0)
    try:
        from bot.learner import get_effective_alpha_min_score
        alpha_gate = get_effective_alpha_min_score(ALPHA_MIN_SCORE)
    except Exception:
        alpha_gate = ALPHA_MIN_SCORE
    if alpha_score < alpha_gate:
        return None

    chain = (item.get("chain") or "").lower()
    if mint is None:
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
        # Alpha items carry none of these; None = unknown (scores nothing)
        "market_cap": None,
        "holders": None,
        "lp_locked": None,
        "buy_tax": None,
        "sell_tax": None,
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


def _skip_reason_for_item(item: dict) -> str:
    """Classify why an item would not become a candidate (offline, no resolve)."""
    alpha_score = float(item.get("score") or 0)
    try:
        from bot.learner import get_effective_alpha_min_score
        alpha_gate = get_effective_alpha_min_score(ALPHA_MIN_SCORE)
    except Exception:
        alpha_gate = ALPHA_MIN_SCORE
    if alpha_score < alpha_gate:
        return "low_score"

    chain = (item.get("chain") or "").lower()
    refs = extract_refs(item)
    mint = refs.preferred_mint()
    pair = refs.preferred_pair()

    if chain and not _is_solana_chain(chain):
        url = (item.get("url") or "").lower()
        if "/solana/" not in url and "dexscreener.com/solana" not in url:
            return "wrong_chain"

    if not mint and not pair:
        return "no_mint"

    if not mint and pair:
        return "pair_only"

    return "ok"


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


async def process_alpha_items(
    items: list[dict],
    snipe_callback=None,
    client: httpx.AsyncClient | None = None,
) -> dict:
    """
    Score candidates and optionally auto-snipe.
    Returns stats including skip breakdown.
    """
    stats = {
        "candidates": 0,
        "scored": 0,
        "sniped": 0,
        "skipped": 0,
        "skipped_low_score": 0,
        "skipped_no_mint": 0,
        "skipped_pair_unresolved": 0,
        "skipped_wrong_chain": 0,
        "skipped_dup": 0,
        "resolved_from_pair": 0,
        "canonicalized": 0,
    }
    seen_mints: set[str] = set()

    try:
        from bot.learner import get_effective_alpha_min_score
        alpha_gate = get_effective_alpha_min_score(ALPHA_MIN_SCORE)
    except Exception:
        alpha_gate = ALPHA_MIN_SCORE

    for item in items:
        alpha_score = float(item.get("score") or 0)
        if alpha_score < alpha_gate:
            stats["skipped"] += 1
            stats["skipped_low_score"] += 1
            continue

        chain = (item.get("chain") or "").lower()
        refs = extract_refs(item)
        mint = refs.preferred_mint()

        # Prefer mint; if only a pool/pair is present, try DexScreener resolve
        if not mint and refs.preferred_pair():
            mint = await resolve_pair_to_mint(refs.preferred_pair(), client=client)
            if mint:
                stats["resolved_from_pair"] += 1

        # DexScreener URLs lowercase path segments — canonicalize casing / pair→mint
        if mint:
            canon = await canonicalize_mint(mint, client=client)
            if canon:
                if canon != mint:
                    stats["canonicalized"] += 1
                mint = canon
            else:
                # Keep loose capture only if strict base58; else drop
                if not _MINT_RE.match(mint):
                    mint = None

        if not mint:
            stats["skipped"] += 1
            if refs.preferred_pair():
                stats["skipped_pair_unresolved"] += 1
            else:
                reason = _skip_reason_for_item(item)
                if reason == "wrong_chain":
                    stats["skipped_wrong_chain"] += 1
                else:
                    stats["skipped_no_mint"] += 1
            continue

        if chain and not _is_solana_chain(chain):
            url = (item.get("url") or "").lower()
            if "/solana/" not in url and "dexscreener.com/solana" not in url:
                stats["skipped"] += 1
                stats["skipped_wrong_chain"] += 1
                continue

        token = alpha_item_to_token(item, mint=mint)
        if not token:
            stats["skipped"] += 1
            stats["skipped_no_mint"] += 1
            continue

        mint_addr = token["address"]
        if mint_addr in seen_mints:
            stats["skipped"] += 1
            stats["skipped_dup"] += 1
            continue
        seen_mints.add(mint_addr)
        stats["candidates"] += 1

        base, reasons = score_token(token)
        token["filter_score"] = base
        score = apply_alpha_boost(base, token["alpha_score"])
        reasons = list(reasons) + [f"alpha {token['alpha_score']:.1f}/10 (+boost)"]
        try:
            from bot.learner import apply_source_adjustment, get_source_adjustment
            adj = get_source_adjustment(token.get("source"))
            score = apply_source_adjustment(score, token.get("source"))
            if adj:
                reasons = list(reasons) + [f"learn {adj:+.1f}"]
        except Exception:
            pass
        token["score"] = score
        token["score_reasons"] = reasons
        stats["scored"] += 1

        try:
            from bot.learner import get_effective_min_score
            gate = get_effective_min_score(MIN_SCORE)
        except Exception:
            gate = MIN_SCORE
        flag = "🔥" if score >= 80 else "✅" if score >= gate else "❌"
        print(
            f"[ALPHA] {flag} {token['symbol']} | Score: {score} | "
            f"alpha={token['alpha_score']:.1f} | {mint_addr[:8]}..."
        )

        state.add_token(token)

        if score >= 85:
            await notify_high_score_token(token)

        try:
            from bot.learner import should_allow_auto_entry
            _allow = should_allow_auto_entry(token.get("source"))
        except Exception:
            _allow = True
        _gov_allow, _gov_reason, _ = (True, "ok", 1.0)
        try:
            from bot.risk_governor import check_before_buy
            _gov_allow, _gov_reason, _ = check_before_buy(auto=True)
        except Exception:
            pass
        if not _allow:
            decision, why = "SKIP_COOLDOWN", f"source {token.get('source')} on learning cooldown"
        elif not _gov_allow:
            decision, why = "SKIP_GOVERNOR", _gov_reason
        elif not AUTO_SNIPE:
            decision, why = "SKIP_AUTO_OFF", "AUTO_SNIPE=false"
        elif score < gate:
            decision, why = "SKIP_BELOW_GATE", f"score {score} < gate {gate}"
        elif not snipe_callback:
            decision, why = "SKIP_NO_CALLBACK", "no snipe callback"
        elif not state.is_active():
            decision, why = "SKIP_PAUSED", "bot paused"
        else:
            decision, why = "SNIPE", ""
        try:
            from bot import journal
            journal.record_candidate(token, decision=decision, block_reason=why, gate=gate)
        except Exception:
            pass
        if decision == "SNIPE":
            print(f"[ALPHA] Auto-sniping {token['symbol']} (score {score})")
            result = await snipe_callback(token)
            if result:
                stats["sniped"] += 1
        elif decision in ("SKIP_COOLDOWN", "SKIP_GOVERNOR", "SKIP_PAUSED"):
            print(f"[ALPHA] Auto-snipe skipped — {why}")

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
                    stats = await process_alpha_items(
                        items, snipe_callback=snipe_callback, client=client
                    )
                    state.record_alpha_poll(
                        ok=True,
                        candidates=stats["candidates"],
                        message=(
                            f"polled {len(items)} items → "
                            f"{stats['candidates']} sol candidates, "
                            f"{stats['sniped']} sniped "
                            f"(skip: score={stats['skipped_low_score']} "
                            f"mint={stats['skipped_no_mint']} "
                            f"pair={stats['skipped_pair_unresolved']} "
                            f"chain={stats['skipped_wrong_chain']})"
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
