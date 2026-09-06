"""
Offline unit tests for alpha signal parsing/scoring — mocked payloads, no network.
Run:  python -m unittest tests.test_alpha_source -v
"""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("PAPER_MODE", "true")
os.environ.setdefault("CONFIRM_LIVE", "")
os.environ.setdefault("ALPHA_ENABLED", "false")
os.environ.setdefault("ALPHA_MIN_SCORE", "6.0")
os.environ.setdefault("ALPHA_SCORE_BOOST", "5")

from bot.alpha_source import (  # noqa: E402
    extract_mint,
    parse_symbol_name,
    alpha_item_to_token,
    apply_alpha_boost,
    _unwrap_items,
)


SAMPLE_MINT = "So11111111111111111111111111111111111111112"
SAMPLE_MINT_2 = "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"


class TestExtractMint(unittest.TestCase):
    def test_dexscreener_solana_url(self):
        item = {
            "url": f"https://dexscreener.com/solana/{SAMPLE_MINT}",
            "chain": "solana",
        }
        self.assertEqual(extract_mint(item), SAMPLE_MINT)

    def test_geckoterminal_token_url(self):
        item = {
            "url": f"https://www.geckoterminal.com/solana/tokens/{SAMPLE_MINT_2}",
            "chain": "solana",
        }
        self.assertEqual(extract_mint(item), SAMPLE_MINT_2)

    def test_summary_ca(self):
        item = {"url": "", "summary": f"CA: {SAMPLE_MINT}", "chain": "solana"}
        self.assertEqual(extract_mint(item), SAMPLE_MINT)

    def test_no_mint(self):
        item = {"url": "https://coingecko.com/en/coins/bitcoin", "chain": ""}
        self.assertIsNone(extract_mint(item))


class TestParseTitle(unittest.TestCase):
    def test_name_symbol(self):
        sym, name = parse_symbol_name("Bonk Coin (BONK) on SOLANA")
        self.assertEqual(sym, "BONK")
        self.assertIn("Bonk", name)

    def test_new_prefix(self):
        sym, name = parse_symbol_name("NEW: Frog (FROG)")
        self.assertEqual(sym, "FROG")


class TestAlphaItemToToken(unittest.TestCase):
    def test_solana_candidate(self):
        item = {
            "id": "abc123",
            "type": "token",
            "title": "Test Token (TEST) on SOLANA",
            "summary": "hot",
            "url": f"https://dexscreener.com/solana/{SAMPLE_MINT}",
            "chain": "solana",
            "score": 8.5,
            "timestamp": "2026-09-05T12:00:00+00:00",
            "tags": ["dexscreener", "solana"],
        }
        token = alpha_item_to_token(item)
        self.assertIsNotNone(token)
        assert token is not None
        self.assertEqual(token["address"], SAMPLE_MINT)
        self.assertEqual(token["symbol"], "TEST")
        self.assertEqual(token["source"], "maineiac-alpha")
        self.assertEqual(token["alpha_score"], 8.5)

    def test_below_min_score_skipped(self):
        item = {
            "id": "low",
            "type": "token",
            "title": "Low (LOW)",
            "url": f"https://dexscreener.com/solana/{SAMPLE_MINT}",
            "chain": "solana",
            "score": 2.0,
            "tags": [],
        }
        with patch("bot.alpha_source.ALPHA_MIN_SCORE", 6.0):
            self.assertIsNone(alpha_item_to_token(item))

    def test_ethereum_skipped(self):
        eth = "0x1234567890abcdef1234567890abcdef12345678"
        item = {
            "id": "eth1",
            "type": "token",
            "title": "Eth Token (ETHX)",
            "url": f"https://dexscreener.com/ethereum/{eth}",
            "chain": "ethereum",
            "score": 9.0,
            "tags": [],
        }
        self.assertIsNone(alpha_item_to_token(item))


class TestBoostAndUnwrap(unittest.TestCase):
    def test_boost(self):
        # base 30 + 8.0 * 5 = 70
        with patch("bot.alpha_source.ALPHA_SCORE_BOOST", 5):
            self.assertEqual(apply_alpha_boost(30, 8.0), 70)

    def test_boost_clamped(self):
        with patch("bot.alpha_source.ALPHA_SCORE_BOOST", 5):
            self.assertEqual(apply_alpha_boost(90, 10.0), 100)

    def test_unwrap_dict(self):
        payload = {"items": [{"id": "1"}, {"id": "2"}]}
        self.assertEqual(len(_unwrap_items(payload)), 2)

    def test_unwrap_list(self):
        self.assertEqual(len(_unwrap_items([{"id": "1"}])), 1)


class TestProcessAlphaItemsOffline(unittest.IsolatedAsyncioTestCase):
    async def test_process_scores_without_snipe(self):
        from bot.alpha_source import process_alpha_items

        items = [
            {
                "id": "a1",
                "type": "token",
                "title": "Alpha One (A1) on SOLANA",
                "url": f"https://dexscreener.com/solana/{SAMPLE_MINT}",
                "chain": "solana",
                "score": 9.0,
                "timestamp": "2026-09-05T12:00:00+00:00",
                "tags": ["dexscreener", "solana"],
            },
            {
                "id": "news1",
                "type": "news",
                "title": "Some headline",
                "url": "https://example.com/news",
                "chain": "",
                "score": 9.0,
                "tags": [],
            },
        ]

        sniped = []

        async def cb(token):
            sniped.append(token)
            return {"address": token["address"]}

        with patch("bot.alpha_source.AUTO_SNIPE", False), patch(
            "bot.alpha_source.ALPHA_MIN_SCORE", 6.0
        ), patch("bot.alpha_source.notify_high_score_token", new=lambda t: None):
            # notify is async — stub properly
            async def _noop(t):
                return None

            with patch("bot.alpha_source.notify_high_score_token", new=_noop):
                stats = await process_alpha_items(items, snipe_callback=cb)

        self.assertEqual(stats["candidates"], 1)
        self.assertEqual(stats["scored"], 1)
        self.assertEqual(stats["sniped"], 0)  # AUTO_SNIPE false
        self.assertEqual(len(sniped), 0)


if __name__ == "__main__":
    unittest.main()
