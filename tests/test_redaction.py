"""
Offline tests: the RPC API key must never reach output.

RPC providers put the key in the URL — Helius and Alchemy in the query string,
QuickNode in the path — and httpx's `raise_for_status()` embeds the whole URL in
the message it raises. Those exceptions are written to data/journal/events.jsonl
and surfaced at GET /logs and GET /health, so a single 401 or 429 (routine on a
free tier) would persist the key to disk and serve it over HTTP.

`scripts/verify_curve_decode.py` also printed RPC_URL verbatim, and it is the
one command the docs tell you to run on day one — exactly the output someone
pastes into an issue or a screenshot.

Run:
  python -m unittest tests.test_redaction -v
"""

from __future__ import annotations

import asyncio
import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ["PAPER_MODE"] = "true"
os.environ["CONFIRM_LIVE"] = ""

import httpx  # noqa: E402

import bot.config as cfg  # noqa: E402

SECRET = "8a307f08-dead-beef-cafe-8cf1146e0fa0"


class TestRedactUrl(unittest.TestCase):
    def test_strips_query_string_key(self):
        """Helius / Alchemy style: ?api-key=..."""
        out = cfg.redact_url(f"https://mainnet.helius-rpc.com/?api-key={SECRET}")
        self.assertEqual(out, "https://mainnet.helius-rpc.com")
        self.assertNotIn(SECRET, out)

    def test_strips_path_embedded_key(self):
        """QuickNode style: the token is a path segment, so the path must go too."""
        out = cfg.redact_url(f"https://xyz.solana-mainnet.quiknode.pro/{SECRET}/")
        self.assertEqual(out, "https://xyz.solana-mainnet.quiknode.pro")
        self.assertNotIn(SECRET, out)

    def test_strips_userinfo(self):
        out = cfg.redact_url(f"https://user:{SECRET}@rpc.example.com/path")
        self.assertNotIn(SECRET, out)
        self.assertNotIn("user", out)

    def test_keeps_port(self):
        self.assertEqual(cfg.redact_url("http://127.0.0.1:8899/"), "http://127.0.0.1:8899")

    def test_plain_host_survives(self):
        self.assertEqual(cfg.redact_url("https://api.mainnet-beta.solana.com"),
                         "https://api.mainnet-beta.solana.com")

    def test_malformed_input_does_not_raise(self):
        for bad in ("", "not a url", "://", "???"):
            self.assertNotIn(SECRET, cfg.redact_url(bad))


class TestRpcErrorsDoNotLeak(unittest.TestCase):
    """
    The paths that actually persist an exception: a journal fetch (writes to
    events.jsonl) and a settlement call (logged, shown in the dashboard).
    """

    def setUp(self):
        self._old_url = cfg.RPC_URL
        cfg.RPC_URL = f"https://mainnet.helius-rpc.com/?api-key={SECRET}"

    def tearDown(self):
        cfg.RPC_URL = self._old_url

    def _client(self, status: int) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.MockTransport(lambda req: httpx.Response(status, text="denied")))

    def test_journal_fetch_401_message_has_no_key(self):
        from bot import journal

        async def go():
            async with self._client(401) as c:
                await journal.fetch_accounts(["Curve1111"], client=c)

        with self.assertRaises(Exception) as ctx:
            asyncio.run(go())
        msg = str(ctx.exception)
        self.assertNotIn(SECRET, msg)
        self.assertIn("401", msg)
        self.assertIn("mainnet.helius-rpc.com", msg)

    def test_journal_fetch_429_message_has_no_key(self):
        from bot import journal

        async def go():
            async with self._client(429) as c:
                await journal.fetch_accounts(["Curve1111"], client=c)

        with self.assertRaises(Exception) as ctx:
            asyncio.run(go())
        self.assertNotIn(SECRET, str(ctx.exception))

    def test_settlement_rpc_call_401_message_has_no_key(self):
        from bot import settlement

        async def go():
            async with self._client(401) as c:
                await settlement.rpc_call("getSlot", [], client=c)

        with self.assertRaises(Exception) as ctx:
            asyncio.run(go())
        msg = str(ctx.exception)
        self.assertNotIn(SECRET, msg)
        self.assertIn("getSlot", msg)

    def test_raw_httpx_would_have_leaked(self):
        """
        Pins why the explicit status check exists: raise_for_status() leaks.
        If someone ever swaps it back, the tests above start failing and this
        one explains what they were protecting.
        """
        r = httpx.Response(401, request=httpx.Request("POST", cfg.RPC_URL))
        with self.assertRaises(httpx.HTTPStatusError) as ctx:
            r.raise_for_status()
        self.assertIn(SECRET, str(ctx.exception))


class TestVerifyScriptOutput(unittest.TestCase):
    def test_script_never_formats_the_raw_url(self):
        """`maineiac verify` is the day-one command; its output gets pasted around."""
        src = (ROOT / "scripts" / "verify_curve_decode.py").read_text(encoding="utf-8")
        self.assertNotIn("{cfg.RPC_URL}", src)
        self.assertNotIn('"rpc_url": cfg.RPC_URL', src)
        self.assertIn("cfg.redact_url(cfg.RPC_URL)", src)


if __name__ == "__main__":
    unittest.main()
