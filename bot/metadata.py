"""
metadata.py — fetch what a launch says about itself.

Every pump.fun launch carries a `uri` pointing at a small JSON document with the
token's name, description, image, and — sometimes — its socials. The scanner
has always recorded that URI and never opened it.

Socials are worth opening it for. They are the one entry feature with a measured
effect in the literature (REVIEW.md 3.1 cites an 8.9x-17.4x difference in
graduation rate), and every numeric field the journal already stores turned out
to be the creator's opening buy wearing five different names. This is the first
genuinely new input in a while.

Observed document shape, from four different gateways rather than assumed:

    always     name, symbol, description, image, createdOn
    usually    twitter, website, showName
    sometimes  telegram, coin_community

`website` is often an empty string, and `twitter` is as often a link to one
tweet as to a profile — so presence is recorded, and judgement about what the
link is worth is left to whoever analyses it.

`createdOn` is not always pump.fun: rapidlaunch.io and others post there through
their own front ends, which makes it a second dimension worth keeping.

This module only records. It never gates a trade.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any

import httpx

from bot import config as cfg
from bot import database as db

# Test seam, matching the one in trader.py and settlement.py.
HTTP_TRANSPORT: httpx.AsyncBaseTransport | None = None

SOCIAL_FIELDS = ("twitter", "telegram", "website")
MAX_FIELD = 300

# 429 and 5xx mean "come back later", not "this document does not exist". They
# are stored under their own status so the queue keeps offering them; storing
# them as http_error marked 1,158 perfectly good ipfs.io documents permanently
# dead in one impatient backfill.
TRANSIENT = "rate_limited"


def _now() -> str:
    return datetime.now(timezone.utc).replace(tzinfo=None).isoformat()


def _row(uri: str, status: str, *, http_status: int = 0, error: str = "",
         doc: dict[str, Any] | None = None) -> dict[str, Any]:
    doc = doc or {}
    vals = {f: str(doc.get(f) or "").strip()[:MAX_FIELD] for f in SOCIAL_FIELDS}
    return {
        "uri": uri, "fetched_at": _now(), "status": status,
        "http_status": http_status,
        "has_twitter": 1 if vals["twitter"] else 0,
        "has_telegram": 1 if vals["telegram"] else 0,
        "has_website": 1 if vals["website"] else 0,
        "socials": sum(1 for f in SOCIAL_FIELDS if vals[f]),
        **vals,
        "created_on": str(doc.get("createdOn") or "").strip()[:MAX_FIELD],
        "description_len": len(str(doc.get("description") or "")),
        "error": error[:200],
    }


async def fetch_one(uri: str, client: httpx.AsyncClient) -> dict[str, Any]:
    """
    One metadata document, reduced to a row. Never raises.

    A failure is stored rather than dropped, so the same dead gateway is not
    re-queued on every pass — `status` carries what went wrong.
    """
    try:
        r = await client.get(fetch_url(uri), timeout=cfg.METADATA_TIMEOUT_SECONDS,
                             follow_redirects=True)
    except Exception as e:
        return _row(uri, "unreachable", error=f"{type(e).__name__}: {e}")
    if r.status_code == 429 or r.status_code >= 500:
        return _row(uri, TRANSIENT, http_status=r.status_code)
    if r.status_code >= 400:
        return _row(uri, "http_error", http_status=r.status_code)
    try:
        doc = r.json()
    except Exception:
        return _row(uri, "bad_json", http_status=r.status_code)
    if not isinstance(doc, dict):
        return _row(uri, "bad_json", http_status=r.status_code)
    return _row(uri, "ok", http_status=r.status_code, doc=doc)


def fetch_url(uri: str) -> str:
    """
    Where to actually fetch a document from. The row stays keyed by the uri the
    launch carried; only the request goes elsewhere.

    Two thirds of launches point at ipfs.io, which answered 429 to about half
    of everything asked of it and cost 14,000 documents in the first three days.
    pump.fun's own pinata gateway serves the same content and answered every
    retry. Any IPFS path is sent there; other hosts are left alone.
    """
    gateway = str(getattr(cfg, "METADATA_IPFS_GATEWAY", "")).rstrip("/")
    if not gateway:
        return uri
    marker = "/ipfs/"
    host = _host(uri)
    if host in IPFS_HOSTS and marker in uri:
        return gateway + uri[uri.index(marker) + len(marker) - 1:]
    return uri


IPFS_HOSTS = {"ipfs.io", "gateway.ipfs.io", "cloudflare-ipfs.com", "gateway.pinata.cloud"}


def _host(uri: str) -> str:
    from urllib.parse import urlparse
    try:
        return urlparse(uri).netloc.lower()
    except Exception:
        return ""


async def fetch_batch(uris: list[str], *, concurrency: int | None = None) -> dict[str, int]:
    """
    Fetch a batch, saving each result as it lands.

    Concurrency is bounded per host, not just overall. These documents are
    heavily concentrated on a handful of public gateways — about two thirds sit
    on ipfs.io — so a global limit of five is five simultaneous requests to one
    stranger's free service, and it earns exactly the 429s it deserves. Each
    host also gets a short delay between requests, and a host that answers 429
    is dropped for the rest of the batch rather than hammered further.
    """
    if not uris:
        return {"fetched": 0, "ok": 0, "failed": 0, "rate_limited": 0}
    limit = concurrency or int(getattr(cfg, "METADATA_CONCURRENCY", 4))
    per_host = max(1, int(getattr(cfg, "METADATA_PER_HOST", 2)))
    pause = float(getattr(cfg, "METADATA_HOST_DELAY_SECONDS", 0.35))

    overall = asyncio.Semaphore(max(1, limit))
    host_sems: dict[str, asyncio.Semaphore] = {}
    backed_off: set[str] = set()
    stats = {"fetched": 0, "ok": 0, "failed": 0, "rate_limited": 0}

    async with httpx.AsyncClient(transport=HTTP_TRANSPORT,
                                 headers={"accept": "application/json"}) as client:
        async def one(u: str) -> None:
            h = _host(fetch_url(u))     # budget the host actually asked, not the one named
            if h in backed_off:
                return                      # left pending; the next pass retries it
            sem = host_sems.setdefault(h, asyncio.Semaphore(per_host))
            async with overall, sem:
                row = await fetch_one(u, client)
                if row["status"] == TRANSIENT:
                    backed_off.add(h)
                try:
                    db.save_metadata(row)
                except Exception:
                    return
                stats["fetched"] += 1
                if row["status"] == "ok":
                    stats["ok"] += 1
                elif row["status"] == TRANSIENT:
                    stats["rate_limited"] += 1
                else:
                    stats["failed"] += 1
                if pause:
                    await asyncio.sleep(pause)
        await asyncio.gather(*(one(u) for u in uris), return_exceptions=True)
    return stats


async def run_metadata_logger():
    """
    Background loop: drain the backlog of unfetched URIs, slowly.

    Deliberately unhurried. Nothing downstream is waiting on this — it feeds an
    analysis that runs weeks from now — and the gateways serving these documents
    are free public infrastructure. A batch every interval keeps up with the
    launch rate without becoming someone else's problem.

    Like every other loop here it cannot crash the bot.
    """
    from bot import state
    from bot import health
    if not getattr(cfg, "METADATA_ENABLED", True):
        state.log("INFO", "Token metadata off (METADATA_ENABLED=false)")
        return
    interval = max(5, int(getattr(cfg, "METADATA_TICK_SECONDS", 30)))
    batch = max(1, int(getattr(cfg, "METADATA_BATCH", 25)))
    state.log("INFO", f"Token metadata fetcher started — {batch} uris per {interval}s")
    while True:
        try:
            pending = db.get_metadata_pending(limit=batch)
            if pending:
                st = await fetch_batch(pending)
                health.beat("metadata", f"fetched={st['fetched']} ok={st['ok']}")
                if st["failed"] or st["rate_limited"]:
                    state.log("INFO", f"Token metadata: {st}")
            else:
                health.beat("metadata", "idle — nothing pending")
        except Exception as e:
            state.log("WARN", f"Token metadata error: {e}")
            health.note("metadata", f"error: {str(e)[:120]}")
        await asyncio.sleep(interval)
