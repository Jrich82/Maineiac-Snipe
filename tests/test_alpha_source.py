"""
Offline unit tests for alpha signal parsing/scoring — mocked payloads, no network.
Run:  python -m unittest tests.test_alpha_source -v

Fixtures below mirror live maineiac-alpha shapes sampled 2026-09-06
(DexScreener /solana/<addr>, GeckoTerminal /solana/pools/<pair>, etc.).
"""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("PAPER_MODE", "true")
os.environ.setdefault("CONFIRM_LIVE", "")
os.environ.setdefault("ALPHA_ENABLED", "false")
os.environ.setdefault("ALPHA_MIN_SCORE", "2.0")
os.environ.setdefault("ALPHA_SCORE_BOOST", "5")

from bot.alpha_source import (  # noqa: E402
    extract_mint,
    extract_pair,
    extract_refs,
    parse_symbol_name,
    alpha_item_to_token,
    apply_alpha_boost,
    resolve_pair_to_mint,
    canonicalize_mint,
    _unwrap_items,
)


SAMPLE_MINT = "So11111111111111111111111111111111111111112"
SAMPLE_MINT_2 = "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"
# Live-shaped DexScreener pump.fun mint (lowercase as returned by alpha)
LIVE_DEX_MINT = "5ub98xskng5l56xznha193zs9eyqzxfqj4srulqcpump"
# Live-shaped GeckoTerminal pool (pair — not a mint)
LIVE_GECKO_PAIR = "CHKR4ZDyridyzSDJt7F3kPfcX6yWbTpSEgqPU3jCt1rQ"
LIVE_GECKO_BASE_MINT = "48bqpXDhWBXkVUoVCFXviFNHp63hZ8bhTzGRAx22pump"
# DexScreener lowercases path; real casing recovered via canonicalize_mint
LIVE_DEX_MINT_CANON = "5Ub98XSkNg5L56XZnHa193ZS9eyQzxFQj4sRULqCpump"


class TestExtractMint(unittest.TestCase):
    def test_dexscreener_solana_url(self):
        item = {
            "url": f"https://dexscreener.com/solana/{SAMPLE_MINT}",
            "chain": "solana",
        }
        self.assertEqual(extract_mint(item), SAMPLE_MINT)

    def test_dexscreener_live_lowercase_pump_mint(self):
        item = {
            "url": f"https://dexscreener.com/solana/{LIVE_DEX_MINT}",
            "chain": "solana",
            "title": "5Ub98XSk (5Ub98XSk) on SOLANA",
            "tags": ["dexscreener", "profiles", "solana"],
        }
        self.assertEqual(extract_mint(item), LIVE_DEX_MINT)

    def test_dexscreener_with_query_string(self):
        item = {
            "url": f"https://dexscreener.com/solana/{LIVE_DEX_MINT}?embed=1&tab=info",
            "chain": "solana",
        }
        self.assertEqual(extract_mint(item), LIVE_DEX_MINT)

    def test_geckoterminal_token_url(self):
        item = {
            "url": f"https://www.geckoterminal.com/solana/tokens/{SAMPLE_MINT_2}",
            "chain": "solana",
        }
        self.assertEqual(extract_mint(item), SAMPLE_MINT_2)

    def test_geckoterminal_pool_is_pair_not_mint(self):
        """Live alpha new_pool shape — must NOT treat pair as mint offline."""
        item = {
            "id": "91549c02a39d5734",
            "type": "new_pool",
            "title": "AMD / SOL",
            "summary": "Vol 24h: $31 | Liquidity: $0",
            "url": f"https://www.geckoterminal.com/solana/pools/{LIVE_GECKO_PAIR}",
            "chain": "solana",
            "score": 1.0,
            "tags": ["geckoterminal", "new", "solana"],
        }
        self.assertIsNone(extract_mint(item))
        self.assertEqual(extract_pair(item), LIVE_GECKO_PAIR)

    def test_prefer_token_mint_over_pool_pair(self):
        item = {
            "url": f"https://www.geckoterminal.com/solana/pools/{LIVE_GECKO_PAIR}",
            "chain": "solana",
            "summary": f"CA: {LIVE_GECKO_BASE_MINT}",
            "tags": [],
        }
        refs = extract_refs(item)
        self.assertEqual(refs.preferred_mint(), LIVE_GECKO_BASE_MINT)
        self.assertEqual(refs.preferred_pair(), LIVE_GECKO_PAIR)
        self.assertEqual(extract_mint(item), LIVE_GECKO_BASE_MINT)

    def test_pumpfun_coin_url(self):
        item = {
            "url": f"https://pump.fun/coin/{LIVE_DEX_MINT}",
            "chain": "solana",
        }
        self.assertEqual(extract_mint(item), LIVE_DEX_MINT)

    def test_birdeye_solana_query(self):
        item = {
            "url": f"https://birdeye.so/token/{SAMPLE_MINT_2}?chain=solana",
            "chain": "",
        }
        self.assertEqual(extract_mint(item), SAMPLE_MINT_2)

    def test_solscan_token_url(self):
        item = {
            "url": f"https://solscan.io/token/{SAMPLE_MINT_2}",
            "chain": "solana",
        }
        self.assertEqual(extract_mint(item), SAMPLE_MINT_2)

    def test_summary_ca(self):
        item = {"url": "", "summary": f"CA: {SAMPLE_MINT}", "chain": "solana"}
        self.assertEqual(extract_mint(item), SAMPLE_MINT)

    def test_no_mint(self):
        item = {"url": "https://coingecko.com/en/coins/bitcoin", "chain": ""}
        self.assertIsNone(extract_mint(item))
        self.assertIsNone(extract_pair(item))


class TestParseTitle(unittest.TestCase):
    def test_name_symbol(self):
        sym, name = parse_symbol_name("Bonk Coin (BONK) on SOLANA")
        self.assertEqual(sym, "BONK")
        self.assertIn("Bonk", name)

    def test_new_prefix(self):
        sym, name = parse_symbol_name("NEW: Frog (FROG)")
        self.assertEqual(sym, "FROG")

    def test_pool_title(self):
        sym, name = parse_symbol_name("AMD / SOL")
        self.assertEqual(sym, "AMD")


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

    def test_live_shaped_low_score_dex_still_gated(self):
        """Real alpha DexScreener profiles score ~2.5 — ALPHA_MIN_SCORE must still gate."""
        item = {
            "id": "e8live",
            "type": "token",
            "title": "5Ub98XSk (5Ub98XSk) on SOLANA",
            "url": f"https://dexscreener.com/solana/{LIVE_DEX_MINT}",
            "chain": "solana",
            "score": 2.5,
            "tags": ["dexscreener", "profiles", "solana"],
        }
        with patch("bot.alpha_source.ALPHA_MIN_SCORE", 6.0):
            self.assertEqual(extract_mint(item), LIVE_DEX_MINT)
            self.assertIsNone(alpha_item_to_token(item))

    def test_default_min_score_admits_live_shaped_2_5(self):
        """With ALPHA_MIN_SCORE=2.0, live-shaped ~2.5 DexScreener scores become candidates."""
        item = {
            "id": "e8live_ok",
            "type": "token",
            "title": "5Ub98XSk (5Ub98XSk) on SOLANA",
            "url": f"https://dexscreener.com/solana/{LIVE_DEX_MINT}",
            "chain": "solana",
            "score": 2.5,
            "tags": ["dexscreener", "profiles", "solana"],
        }
        with patch("bot.alpha_source.ALPHA_MIN_SCORE", 2.0):
            token = alpha_item_to_token(item)
            self.assertIsNotNone(token)
            self.assertEqual(token["alpha_score"], 2.5)
            self.assertEqual(token["address"], LIVE_DEX_MINT)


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

    def test_gecko_pool_with_injected_mint_passes(self):
        item = {
            "id": "pool1",
            "type": "new_pool",
            "title": "AMD / SOL",
            "url": f"https://www.geckoterminal.com/solana/pools/{LIVE_GECKO_PAIR}",
            "chain": "solana",
            "score": 8.0,
            "tags": ["geckoterminal", "solana"],
        }
        token = alpha_item_to_token(item, mint=LIVE_GECKO_BASE_MINT)
        self.assertIsNotNone(token)
        assert token is not None
        self.assertEqual(token["address"], LIVE_GECKO_BASE_MINT)
        self.assertEqual(token["symbol"], "AMD")


class TestResolvePair(unittest.IsolatedAsyncioTestCase):
    async def test_resolve_pair_to_mint_mocked(self):
        pair = LIVE_GECKO_PAIR
        payload = {
            "schemaVersion": "1.0.0",
            "pairs": [
                {
                    "pairAddress": pair,
                    "baseToken": {
                        "address": LIVE_GECKO_BASE_MINT,
                        "symbol": "AMD",
                    },
                    "quoteToken": {
                        "address": SAMPLE_MINT,
                        "symbol": "SOL",
                    },
                }
            ],
        }

        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = payload

        mock_client = AsyncMock()
        mock_client.get.return_value = mock_resp

        mint = await resolve_pair_to_mint(pair, client=mock_client)
        self.assertEqual(mint, LIVE_GECKO_BASE_MINT)
        mock_client.get.assert_awaited()



class TestCanonicalizeMint(unittest.IsolatedAsyncioTestCase):
    async def test_canonicalize_lowercased_dex_path(self):
        payload = {
            "pairs": [
                {
                    "baseToken": {
                        "address": LIVE_DEX_MINT_CANON,
                        "symbol": "AfD",
                    },
                    "quoteToken": {
                        "address": SAMPLE_MINT,
                        "symbol": "SOL",
                    },
                }
            ]
        }
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = payload
        mock_client = AsyncMock()
        mock_client.get.return_value = mock_resp
        out = await canonicalize_mint(LIVE_DEX_MINT, client=mock_client)
        self.assertEqual(out, LIVE_DEX_MINT_CANON)


class TestBoostAndUnwrap(unittest.TestCase):
    def test_boost(self):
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
    async def asyncSetUp(self):
        # process_alpha_items journals every candidate; keep that out of the real data/ DB
        import tempfile
        import bot.database as db
        import bot.config as cfg
        self._tmpdir = tempfile.TemporaryDirectory()
        db.DB_DIR = Path(self._tmpdir.name)
        db.DB_PATH = Path(self._tmpdir.name) / "test_alpha.db"
        db.init_db()
        cfg.JOURNAL_DIR = str(Path(self._tmpdir.name) / "journal")

    async def asyncTearDown(self):
        self._tmpdir.cleanup()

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

        async def _noop(t):
            return None

        async def _canon(addr, client=None):
            return addr

        with patch("bot.alpha_source.AUTO_SNIPE", False), patch(
            "bot.alpha_source.ALPHA_MIN_SCORE", 6.0
        ), patch("bot.alpha_source.notify_high_score_token", new=_noop), patch(
            "bot.alpha_source.canonicalize_mint", new=_canon
        ):
            stats = await process_alpha_items(items, snipe_callback=cb)

        self.assertEqual(stats["candidates"], 1)
        self.assertEqual(stats["scored"], 1)
        self.assertEqual(stats["sniped"], 0)
        self.assertEqual(len(sniped), 0)
        self.assertEqual(stats["skipped_no_mint"], 1)

    async def test_process_resolves_gecko_pool_pair(self):
        from bot.alpha_source import process_alpha_items

        items = [
            {
                "id": "pool-hi",
                "type": "new_pool",
                "title": "AMD / SOL",
                "summary": "Vol 24h: $31 | Liquidity: $0",
                "url": f"https://www.geckoterminal.com/solana/pools/{LIVE_GECKO_PAIR}",
                "chain": "solana",
                "score": 8.0,
                "tags": ["geckoterminal", "new", "solana"],
            },
        ]

        async def _noop(t):
            return None

        async def _canon(addr, client=None):
            return addr

        with patch("bot.alpha_source.AUTO_SNIPE", False), patch(
            "bot.alpha_source.ALPHA_MIN_SCORE", 6.0
        ), patch("bot.alpha_source.notify_high_score_token", new=_noop), patch(
            "bot.alpha_source.resolve_pair_to_mint",
            new=AsyncMock(return_value=LIVE_GECKO_BASE_MINT),
        ), patch("bot.alpha_source.canonicalize_mint", new=_canon):
            stats = await process_alpha_items(items, snipe_callback=None)

        self.assertEqual(stats["candidates"], 1)
        self.assertEqual(stats["resolved_from_pair"], 1)

    async def test_process_low_score_counted(self):
        from bot.alpha_source import process_alpha_items

        items = [
            {
                "id": "low1",
                "type": "token",
                "title": "Low (LOW)",
                "url": f"https://dexscreener.com/solana/{LIVE_DEX_MINT}",
                "chain": "solana",
                "score": 2.5,
                "tags": ["dexscreener", "solana"],
            },
        ]

        async def _noop(t):
            return None

        async def _canon(addr, client=None):
            return addr

        with patch("bot.alpha_source.AUTO_SNIPE", False), patch(
            "bot.alpha_source.ALPHA_MIN_SCORE", 6.0
        ), patch("bot.alpha_source.notify_high_score_token", new=_noop), patch(
            "bot.alpha_source.canonicalize_mint", new=_canon
        ):
            stats = await process_alpha_items(items, snipe_callback=None)

        self.assertEqual(stats["candidates"], 0)
        self.assertEqual(stats["skipped_low_score"], 1)



class TestConfigAlphaMinScoreDefault(unittest.TestCase):
    def test_alpha_min_score_default_literal_is_2_0(self):
        """config.py default must be 2.0 — 6.0 was too high for live alpha (~1.0–2.5)."""
        src = (Path(__file__).resolve().parent.parent / "bot" / "config.py").read_text(encoding="utf-8")
        self.assertIn('os.getenv("ALPHA_MIN_SCORE", "2.0")', src)
        self.assertNotIn('os.getenv("ALPHA_MIN_SCORE", "6.0")', src)


if __name__ == "__main__":
    unittest.main()
