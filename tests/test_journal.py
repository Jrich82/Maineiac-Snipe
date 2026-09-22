"""
Offline tests for the journal (bot/journal.py): decision record, bonding-curve
decoding, path scheduling, summary math, and the scanner hook.

Run:
  python -m unittest tests.test_journal -v
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import struct
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ["PAPER_MODE"] = "true"
os.environ["CONFIRM_LIVE"] = ""


CURVE_DISCRIMINATOR = bytes.fromhex("17b7f83760d8ac60")


def _curve_account(v_tok: int, v_sol: int, *, r_tok: int = 0, r_sol: int = 0, supply: int = 10**15,
                   complete: bool = False, mayhem: bool = False, cashback: bool = False,
                   quote: bytes = bytes(32), length: int = 151) -> str:
    """A current-layout curve account: complete @48, is_mayhem_mode @81,
    is_cashback_coin @82, quote mint @83 (zeros = SOL)."""
    raw = bytearray(length)
    raw[0:8] = CURVE_DISCRIMINATOR
    struct.pack_into("<QQQQQ", raw, 8, v_tok, v_sol, r_tok, r_sol, supply)
    raw[48] = 1 if complete else 0
    raw[81] = 1 if mayhem else 0
    raw[82] = 1 if cashback else 0
    raw[83:115] = quote
    return base64.b64encode(bytes(raw)).decode()


USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"


class JournalBase(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        import bot.database as db
        import bot.config as cfg
        db.DB_DIR = Path(self._tmpdir.name)
        db.DB_PATH = Path(self._tmpdir.name) / "test_journal.db"
        db.init_db()
        cfg.JOURNAL_ENABLED = True
        cfg.JOURNAL_DIR = str(Path(self._tmpdir.name) / "journal")
        cfg.PATH_CHECKPOINTS_SECONDS = "30,60,300"
        cfg.PATH_LOG_SAMPLE_RATE = 1.0
        cfg.PATH_GRACE_SECONDS = 120
        self.db, self.cfg = db, cfg
        from bot import journal
        self.journal = journal

    def tearDown(self):
        self._tmpdir.cleanup()

    def _events(self):
        p = Path(self.cfg.JOURNAL_DIR) / "events.jsonl"
        if not p.exists():
            return []
        return [json.loads(l) for l in p.read_text().splitlines() if l.strip()]


class TestDecodeBondingCurve(unittest.TestCase):
    def test_decode_price_and_flags(self):
        from bot.journal import decode_bonding_curve
        # 1,073,000,000 tokens (6 dec) vs 30 SOL virtual reserves → ~2.796e-8 SOL/token
        v_tok = 1_073_000_000 * 10**6
        v_sol = 30 * 10**9
        d = decode_bonding_curve(_curve_account(v_tok, v_sol, supply=10**9 * 10**6))
        self.assertEqual(d["v_tokens_raw"], v_tok)
        self.assertEqual(d["v_sol_lamports"], v_sol)
        self.assertFalse(d["complete"])
        self.assertAlmostEqual(d["price_sol_per_token"], 30 / 1_073_000_000, places=15)
        self.assertAlmostEqual(d["mcap_sol"], 30 / 1.073, places=6)  # 1B supply
        d2 = decode_bonding_curve(_curve_account(v_tok, v_sol, complete=True))
        self.assertTrue(d2["complete"])

    def test_reads_mayhem_flag_and_sol_quote(self):
        from bot.journal import decode_bonding_curve
        d = decode_bonding_curve(_curve_account(1_073_000_000 * 10**6, 30 * 10**9, mayhem=True))
        self.assertTrue(d["is_mayhem"])
        self.assertEqual(d["quote_mint"], "SOL")
        self.assertAlmostEqual(d["price_sol_per_token"], 30 / 1_073_000_000, places=15)

    def test_curve_quoted_in_another_asset_has_no_sol_price(self):
        import base58
        from bot.journal import decode_bonding_curve
        # 285 USDC of virtual reserves, which a SOL reading would call 0.285 SOL
        d = decode_bonding_curve(_curve_account(1_073_000_000 * 10**6, 285 * 10**6, quote=base58.b58decode(USDC)))
        self.assertEqual(d["quote_mint"], USDC)
        self.assertFalse(d["is_mayhem"])
        self.assertIsNone(d["price_sol_per_token"])
        self.assertIsNone(d["mcap_sol"])

    def test_rejects_an_account_that_is_not_a_curve(self):
        from bot.journal import decode_bonding_curve
        foreign = bytearray(base64.b64decode(_curve_account(1, 1)))
        foreign[0:8] = bytes(8)          # e.g. a UserVolumeAccumulator the feed sent as a curve
        with self.assertRaises(ValueError):
            decode_bonding_curve(base64.b64encode(bytes(foreign)).decode())

    def test_reads_the_cashback_flag(self):
        from bot.journal import decode_bonding_curve
        self.assertTrue(decode_bonding_curve(_curve_account(1, 1, cashback=True))["is_cashback"])
        self.assertFalse(decode_bonding_curve(_curve_account(1, 1))["is_cashback"])

    def test_graduation_prices_at_the_final_curve_price(self):
        from bot.journal import GRADUATION_PRICE_SOL_PER_TOKEN, decode_bonding_curve
        # A completed curve is zeroed, so the price cannot be read from reserves
        d = decode_bonding_curve(_curve_account(0, 0, complete=True))
        self.assertEqual(d["price_sol_per_token"], GRADUATION_PRICE_SOL_PER_TOKEN)
        # Mayhem starts from different reserves, so the constant does not apply
        self.assertIsNone(decode_bonding_curve(_curve_account(0, 0, complete=True, mayhem=True))["price_sol_per_token"])

    def test_curve_kind(self):
        from bot.journal import curve_kind
        self.assertEqual(curve_kind("SOL", 0), "sol")
        self.assertEqual(curve_kind(None, None), "unknown")
        self.assertEqual(curve_kind("SOL", 1), "mayhem")
        self.assertEqual(curve_kind(USDC, 1), "other_quote")

    def test_curve_address_is_derived_from_the_mint(self):
        from bot.journal import curve_address
        a = curve_address("DrmeHpYSqMSMqo5tF1hVu7mQwhYfqYwdubtY3aZcpump")
        self.assertTrue(a and len(a) >= 32)
        self.assertEqual(a, curve_address("DrmeHpYSqMSMqo5tF1hVu7mQwhYfqYwdubtY3aZcpump"))
        self.assertIsNone(curve_address("not-a-pubkey"))

    def test_rejects_short_buffer(self):
        from bot.journal import decode_bonding_curve
        with self.assertRaises(ValueError):
            decode_bonding_curve(base64.b64encode(bytes(20)).decode())


class TestRecordCandidate(JournalBase):
    def _msg(self, mint="Mint1111111111111111111111111111111111111111"):
        return {
            "signature": "sig", "mint": mint, "traderPublicKey": "Dev111", "txType": "create",
            "initialBuy": 30_000_000.0, "solAmount": 1.5, "bondingCurveKey": "Curve111",
            "vTokensInBondingCurve": 1_043_000_000.0, "vSolInBondingCurve": 31.5,
            "marketCapSol": 30.2, "name": "Tok", "symbol": "TOK", "uri": "https://x/meta.json", "pool": "pump",
        }

    def test_row_has_raw_fields_derived_values_and_t0_point(self):
        msg = self._msg()
        token = {"address": msg["mint"], "symbol": "TOK", "name": "Tok", "source": "pump.fun",
                 "filter_score": 30, "score": 30, "score_reasons": ["0% buy tax ✅"]}
        did = self.journal.record_candidate(token, decision="SKIP_BELOW_GATE", block_reason="score 30 < gate 65",
                                            gate=65, raw=msg)
        self.assertEqual(token["decision_id"], did)
        row = self.db.get_decision(did)
        self.assertEqual(row["decision"], "SKIP_BELOW_GATE")
        self.assertEqual(row["trader_public_key"], "Dev111")
        self.assertEqual(row["bonding_curve"], "Curve111")
        self.assertEqual(row["v_sol"], 31.5)
        self.assertAlmostEqual(row["dev_buy_pct_of_curve"], 1.5 / 31.5 * 100, places=6)
        self.assertAlmostEqual(row["curve_pct_est"], (1 - 1_043_000_000 / 1_073_000_000) * 100, places=6)
        self.assertEqual(row["gate"], 65)
        self.assertEqual(json.loads(row["reasons"]), ["0% buy tax ✅"])
        self.assertEqual(row["track_path"], 1)
        path = self.db.get_path(did)
        self.assertEqual([p["checkpoint_s"] for p in path], [0])
        self.assertAlmostEqual(path[0]["price_sol_per_token"], 31.5 / 1_043_000_000, places=15)
        ev = self._events()
        self.assertEqual(ev[-1]["kind"], "candidate")
        self.assertEqual(ev[-1]["decision_id"], did)

    def test_sniped_candidates_always_tracked_and_result_recorded(self):
        self.cfg.PATH_LOG_SAMPLE_RATE = 0.0
        msg = self._msg()
        token = {"address": msg["mint"], "symbol": "TOK", "source": "pump.fun", "score": 90, "filter_score": 90}
        did = self.journal.record_candidate(token, decision="SNIPE", gate=65, raw=msg)
        self.assertEqual(self.db.get_decision(did)["track_path"], 1)
        skip_tok = {"address": "Other11111111111111111111111111111111111111", "symbol": "O", "source": "pump.fun", "score": 30}
        did2 = self.journal.record_candidate(skip_tok, decision="SKIP_BELOW_GATE", gate=65, raw=msg)
        self.assertEqual(self.db.get_decision(did2)["track_path"], 0)
        self.journal.record_result(did, "opened:paper", True, mint=msg["mint"], amount_sol=0.5)
        row = self.db.get_decision(did)
        self.assertEqual(row["result"], "opened:paper"); self.assertEqual(row["position_opened"], 1)
        self.assertEqual(self._events()[-1]["kind"], "snipe_result")

    def test_disabled_journal_still_mints_id_but_writes_nothing(self):
        self.cfg.JOURNAL_ENABLED = False
        token = {"address": "M" * 44, "symbol": "X", "source": "manual", "score": 100}
        did = self.journal.record_candidate(token, decision="SNIPE", gate=0)
        self.assertTrue(did)
        self.assertIsNone(self.db.get_decision(did))
        self.assertEqual(self._events(), [])


class TestPathScheduler(JournalBase):
    def test_due_work_and_finish_logic(self):
        now = datetime(2026, 9, 7, 12, 0, 0)
        def cand(age_s, done=()):
            return {"decision_id": f"d{age_s}", "mint": "m", "bonding_curve": "c",
                    "seen_at": (now - timedelta(seconds=age_s)).isoformat(), "done_checkpoints": list(done)}
        work, finished = self.journal.due_work([
            cand(10),            # nothing due yet
            cand(35),            # 30 due
            cand(70, done=[30]), # 60 due
            cand(400, done=[30, 60, 300]),  # all done → finished
            cand(1000, done=[30]),          # 60 & 300 missed beyond grace → finished, no work
        ], now=now)
        self.assertEqual(sorted((c["decision_id"], cp) for c, cp in work), [("d35", 30), ("d70", 60)])
        self.assertEqual(sorted(finished), ["d1000", "d400"])

    def test_path_tick_writes_points_from_faked_rpc(self):
        msg = {"mint": "Mint1", "bondingCurveKey": "CurveA", "vTokensInBondingCurve": 1_073_000_000.0,
               "vSolInBondingCurve": 30.0, "marketCapSol": 28.0, "solAmount": 0, "initialBuy": 0}
        token = {"address": "Mint1", "symbol": "A", "source": "pump.fun", "score": 30}
        did = self.journal.record_candidate(token, decision="SKIP_BELOW_GATE", gate=65, raw=msg)
        # Backdate seen_at so checkpoint 30 is due
        conn = self.db._get_connection()
        conn.execute("UPDATE decisions SET seen_at = ? WHERE decision_id = ?",
                     ((datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=40)).isoformat(), did))
        conn.commit(); conn.close()

        # Price doubled: same tokens, twice the SOL
        acct = {"data": [_curve_account(1_073_000_000 * 10**6, 60 * 10**9), "base64"]}
        with mock.patch.object(self.journal, "fetch_accounts", mock.AsyncMock(return_value=[acct])) as fa:
            st = asyncio.run(self.journal.path_tick())
        fa.assert_awaited_once()
        self.assertEqual(fa.await_args.args[0], ["CurveA"])
        self.assertEqual(st["written"], 1)
        path = {p["checkpoint_s"]: p for p in self.db.get_path(did)}
        self.assertIn(30, path)
        self.assertEqual(path[30]["status"], "ok")
        self.assertAlmostEqual(path[30]["price_sol_per_token"] / path[0]["price_sol_per_token"], 2.0, places=9)

        # Missing account → status missing, still recorded
        conn = self.db._get_connection()
        conn.execute("UPDATE decisions SET seen_at = ? WHERE decision_id = ?",
                     ((datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=65)).isoformat(), did))
        conn.commit(); conn.close()
        with mock.patch.object(self.journal, "fetch_accounts", mock.AsyncMock(return_value=[None])):
            asyncio.run(self.journal.path_tick())
        self.assertEqual({p["checkpoint_s"]: p["status"] for p in self.db.get_path(did)}[60], "missing")

        summary = self.journal.summarize()
        self.assertEqual(summary["candidates_with_t0"], 1)
        self.assertEqual(summary["by_checkpoint"]["30"]["pct_ge_2x"], 100.0)
        self.assertEqual(summary["by_checkpoint"]["60"]["pct_missing"], 100.0)
        self.assertEqual(summary["decisions"], {"SKIP_BELOW_GATE": 1})


    def test_path_tick_tags_the_curve_kind_once(self):
        msg = {"mint": "MintK", "bondingCurveKey": "CurveK", "vTokensInBondingCurve": 1_073_000_000.0,
               "vSolInBondingCurve": 30.0, "marketCapSol": 28.0, "solAmount": 0, "initialBuy": 0}
        token = {"address": "MintK", "symbol": "K", "source": "pump.fun", "score": 10}
        did = self.journal.record_candidate(token, decision="SKIP_AUTO_OFF", gate=65, raw=msg)
        self.assertIsNone(self.db.get_decision(did)["curve_quote"])
        conn = self.db._get_connection()
        conn.execute("UPDATE decisions SET seen_at = ? WHERE decision_id = ?",
                     ((datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=40)).isoformat(), did))
        conn.commit(); conn.close()

        acct = {"data": [_curve_account(1_073_000_000 * 10**6, 30 * 10**9, mayhem=True), "base64"]}
        with mock.patch.object(self.journal, "fetch_accounts", mock.AsyncMock(return_value=[acct])):
            asyncio.run(self.journal.path_tick())
        row = self.db.get_decision(did)
        self.assertEqual((row["curve_quote"], row["curve_mayhem"]), ("SOL", 1))
        # Fixed at creation: a later tag never overwrites the first
        self.db.set_curve_kinds({did: (USDC, False)})
        row = self.db.get_decision(did)
        self.assertEqual((row["curve_quote"], row["curve_mayhem"]), ("SOL", 1))

    def test_tick_alive(self):
        alive = self.journal.tick_alive
        self.assertTrue(alive({"due": 12, "written": 11, "finished": 0, "errors": 1}), "one bad row is not a stall")
        self.assertTrue(alive({"due": 0, "written": 0, "finished": 3, "errors": 0}), "nothing due is fine")
        self.assertFalse(alive({"due": 12, "written": 0, "finished": 0, "errors": 1}), "work but nothing written")

    def test_a_reserve_too_large_for_sqlite_is_an_error_row_not_a_lost_tick(self):
        msg = {"mint": "MintX", "bondingCurveKey": "CurveX", "vTokensInBondingCurve": 1_073_000_000.0,
               "vSolInBondingCurve": 30.0, "marketCapSol": 28.0, "solAmount": 0, "initialBuy": 0}
        token = {"address": "MintX", "symbol": "X", "source": "pump.fun", "score": 10}
        did = self.journal.record_candidate(token, decision="SKIP_AUTO_OFF", gate=65, raw=msg)
        conn = self.db._get_connection()
        conn.execute("UPDATE decisions SET seen_at = ? WHERE decision_id = ?",
                     ((datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=40)).isoformat(), did))
        conn.commit(); conn.close()
        acct = {"data": [_curve_account(2**63 + 5, 30 * 10**9), "base64"]}
        with mock.patch.object(self.journal, "fetch_accounts", mock.AsyncMock(return_value=[acct])):
            st = asyncio.run(self.journal.path_tick())
        self.assertEqual((st["written"], st["errors"]), (1, 0))
        point = {p["checkpoint_s"]: p for p in self.db.get_path(did)}[30]
        self.assertEqual(point["status"], "error")
        self.assertIn("64-bit", point["error"])

    def test_path_tick_rejects_an_account_owned_by_another_program(self):
        msg = {"mint": "MintO", "bondingCurveKey": "CurveO", "vTokensInBondingCurve": 1_073_000_000.0,
               "vSolInBondingCurve": 30.0, "marketCapSol": 28.0, "solAmount": 0, "initialBuy": 0}
        token = {"address": "MintO", "symbol": "O", "source": "pump.fun", "score": 10}
        did = self.journal.record_candidate(token, decision="SKIP_AUTO_OFF", gate=65, raw=msg)
        conn = self.db._get_connection()
        conn.execute("UPDATE decisions SET seen_at = ? WHERE decision_id = ?",
                     ((datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=40)).isoformat(), did))
        conn.commit(); conn.close()
        acct = {"owner": "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
                "data": [_curve_account(1_073_000_000 * 10**6, 30 * 10**9), "base64"]}
        with mock.patch.object(self.journal, "fetch_accounts", mock.AsyncMock(return_value=[acct])):
            asyncio.run(self.journal.path_tick())
        point = {p["checkpoint_s"]: p for p in self.db.get_path(did)}[30]
        self.assertEqual(point["status"], "error")
        self.assertIn("pump program", point["error"])
        self.assertIsNone(self.db.get_decision(did)["curve_quote"])


class TestScannerHook(JournalBase):
    def test_handle_token_records_decision_and_passes_id_to_snipe(self):
        import bot.scanner as scanner
        import bot.state as state
        state._tokens.clear()
        msg = {"signature": "s", "mint": "ScanMint111111111111111111111111111111111", "traderPublicKey": "Dev",
               "initialBuy": 1e6, "solAmount": 1.0, "bondingCurveKey": "CurveS", "vTokensInBondingCurve": 1e9,
               "vSolInBondingCurve": 31.0, "marketCapSol": 30.0, "name": "Scan", "symbol": "SCN", "uri": "u", "pool": "pump"}
        seen = {}
        async def fake_snipe(token, **kw):
            seen["token"] = dict(token); return None
        # 1) Below gate at defaults → SKIP_BELOW_GATE, no snipe
        with mock.patch.object(scanner, "AUTO_SNIPE", True), mock.patch.object(scanner, "MIN_SCORE", 65), \
             mock.patch.object(scanner, "notify_high_score_token", mock.AsyncMock()):
            asyncio.run(scanner.handle_token(msg, None, fake_snipe))
        rows = self.db.get_decisions(limit=10)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["decision"], "SKIP_BELOW_GATE")
        # Fail-closed scorer: market cap (30 SOL, under the cap) is the only signal
        # PumpPortal provides, so a pump.fun token scores 10 and cannot reach MIN_SCORE.
        self.assertEqual(rows[0]["score"], 10)
        self.assertEqual(rows[0]["trader_public_key"], "Dev")
        self.assertNotIn("token", seen)
        # 2) Gate lowered → SNIPE, callback receives the decision_id
        with mock.patch.object(scanner, "AUTO_SNIPE", True), mock.patch.object(scanner, "MIN_SCORE", 10), \
             mock.patch.object(scanner, "notify_high_score_token", mock.AsyncMock()):
            asyncio.run(scanner.handle_token(msg, None, fake_snipe))
        rows = self.db.get_decisions(limit=10)
        snipe_rows = [r for r in rows if r["decision"] == "SNIPE"]
        self.assertEqual(len(snipe_rows), 1)
        self.assertEqual(seen["token"]["decision_id"], snipe_rows[0]["decision_id"])
        # 3) AUTO_SNIPE off → SKIP_AUTO_OFF
        with mock.patch.object(scanner, "AUTO_SNIPE", False), \
             mock.patch.object(scanner, "notify_high_score_token", mock.AsyncMock()):
            asyncio.run(scanner.handle_token(msg, None, fake_snipe))
        self.assertIn("SKIP_AUTO_OFF", self.db.count_decisions_by("decision"))


class TestStranded(JournalBase):
    def test_position_marked_stranded_after_no_price_window(self):
        import bot.trader as trader
        import bot.state as state
        self.cfg.NO_PRICE_STRANDED_MINUTES = 1
        trader.NO_PRICE_STRANDED_MINUTES = 1
        addr = "Strand111111111111111111111111111111111111"
        pos = {"address": addr, "symbol": "STR", "name": "S", "amount_sol": 0.5, "tokens_out": 1e12,
               "entry_price": 5e-13, "current_price": 5e-13, "pnl_pct": 0.0, "paper": True, "decision_id": "dX"}
        state._positions[addr] = pos
        async def no_price(_a): return None
        with mock.patch.object(trader, "get_token_price", no_price), \
             mock.patch("bot.notifications.send_telegram", mock.AsyncMock()):
            asyncio.run(trader.check_position(pos))          # starts the clock
            self.assertIn("no_price_since", pos)
            pos["no_price_since"] = (datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=2)).isoformat()
            asyncio.run(trader.check_position(pos))          # crosses the window
        self.assertTrue(pos.get("stranded_at"))
        self.assertIn(addr, {p["address"] for p in state.get_positions()}, "stranded positions are kept")
        self.assertEqual(self._events()[-1]["kind"], "stranded")
        # persisted
        saved = {p["address"]: p for p in self.db.load_all_positions()}
        self.assertTrue(saved[addr]["stranded_at"])
        state._positions.pop(addr, None)


class TestCurveKinds(JournalBase):
    def test_summary_keeps_ordinary_curves_apart_from_mayhem_and_other_quotes(self):
        for name, kind in (("A", ("SOL", False)), ("B", ("SOL", True)), ("C", (USDC, False))):
            msg = {"mint": "Mint" + name, "bondingCurveKey": "Curve" + name, "vTokensInBondingCurve": 1_073_000_000.0,
                   "vSolInBondingCurve": 30.0, "marketCapSol": 28.0, "solAmount": 0, "initialBuy": 0}
            token = {"address": "Mint" + name, "symbol": name, "source": "pump.fun", "score": 10}
            did = self.journal.record_candidate(token, decision="SKIP_AUTO_OFF", gate=65, raw=msg)
            p0 = self.db.get_path(did)[0]["price_sol_per_token"]
            self.db.insert_path_point({"decision_id": did, "checkpoint_s": 30, "observed_at": "2026-09-10T00:00:30",
                                       "status": "ok", "price_sol_per_token": p0 * 3, "complete": 0})
            self.db.set_curve_kinds({did: kind})
        s = self.journal.summarize()
        self.assertEqual(s["curve_kinds"], {"sol": 1, "mayhem": 1, "other_quote": 1, "unknown": 0})
        self.assertEqual(s["candidates_with_t0"], 1)
        self.assertEqual(s["by_checkpoint"]["30"]["n"], 1)
        self.assertEqual(s["by_checkpoint_mayhem"]["30"]["n"], 1)

    def test_a_launch_that_graduated_before_its_first_reading_is_counted_apart(self):
        from bot.journal import GRADUATION_PRICE_SOL_PER_TOKEN
        msg = {"mint": "MintG", "bondingCurveKey": "CurveG", "vTokensInBondingCurve": 1_073_000_000.0,
               "vSolInBondingCurve": 30.0, "marketCapSol": 28.0, "solAmount": 0, "initialBuy": 0}
        token = {"address": "MintG", "symbol": "G", "source": "pump.fun", "score": 10}
        did = self.journal.record_candidate(token, decision="SKIP_AUTO_OFF", gate=65, raw=msg)
        self.db.insert_path_point({"decision_id": did, "checkpoint_s": 30, "observed_at": "2026-09-11T00:00:30",
                                   "status": "complete", "price_sol_per_token": GRADUATION_PRICE_SOL_PER_TOKEN,
                                   "complete": 1})
        self.db.set_curve_kinds({did: ("SOL", False)})
        s = self.journal.summarize()
        self.assertEqual(s["instant_graduations"]["sol"], 1)
        self.assertEqual(s["candidates_with_t0"], 0)
        self.assertEqual(s["by_checkpoint"], {})

    def test_trader_takes_no_curve_price_from_another_quote_asset(self):
        import base58
        import bot.trader as trader
        other = {"data": [_curve_account(1_073_000_000 * 10**6, 285 * 10**6, quote=base58.b58decode(USDC)), "base64"]}
        with mock.patch.object(self.journal, "fetch_accounts", mock.AsyncMock(return_value=[other])):
            self.assertIsNone(asyncio.run(trader._curve_price("CurveU")))
        sol = {"data": [_curve_account(1_073_000_000 * 10**6, 30 * 10**9), "base64"]}
        with mock.patch.object(self.journal, "fetch_accounts", mock.AsyncMock(return_value=[sol])):
            # SOL per raw unit: 30 SOL over 1.073e15 raw tokens
            self.assertAlmostEqual(asyncio.run(trader._curve_price("CurveS")) * 1e15, 30 / 1.073, places=6)


class TestRpcBackoff(unittest.TestCase):
    """
    A throttled RPC answers 429 to every request it refuses. Retrying at the
    normal tick both fails and keeps the limiter saturated: a real nine-hour
    Helius outage cost ~33,500 rejected requests and recovered nothing.
    """

    def test_backoff_doubles_from_tick_and_caps_at_ceiling(self):
        from bot.journal import backoff_delay
        self.assertEqual(backoff_delay(0, 5, 300), 5.0)          # healthy: normal cadence
        self.assertEqual(backoff_delay(1, 5, 300), 10.0)
        self.assertEqual(backoff_delay(2, 5, 300), 20.0)
        self.assertEqual(backoff_delay(3, 5, 300), 40.0)
        self.assertEqual(backoff_delay(6, 5, 300), 300.0)        # capped
        self.assertEqual(backoff_delay(9999, 5, 300), 300.0)     # stays capped, no overflow
        self.assertEqual(backoff_delay(-1, 5, 300), 5.0)

    def test_backoff_never_returns_less_than_the_tick(self):
        from bot.journal import backoff_delay
        for fails in range(0, 20):
            self.assertGreaterEqual(backoff_delay(fails, 5, 300), 5.0)

    def test_a_long_outage_costs_two_orders_of_magnitude_fewer_requests(self):
        from bot.journal import backoff_delay
        outage = 33_585.0  # the real one, in seconds
        without = outage / 5
        t, ticks, fails = 0.0, 0, 1
        while t < outage:
            t += backoff_delay(fails, 5, 300); ticks += 1; fails += 1
        self.assertGreater(without / ticks, 50)

    def test_429_raises_the_typed_error_and_other_codes_do_not(self):
        import httpx
        from bot import journal
        def handler(request):
            return httpx.Response(429, json={"error": "Too many requests"})
        transport = httpx.MockTransport(handler)

        async def go(t):
            async with httpx.AsyncClient(transport=t) as c:
                return await journal.fetch_accounts(["Curve1"], client=c)

        with self.assertRaises(journal.RpcRateLimited):
            asyncio.run(go(transport))

        def server_error(request):
            return httpx.Response(500, json={"error": "boom"})
        with self.assertRaises(RuntimeError) as ctx:
            asyncio.run(go(httpx.MockTransport(server_error)))
        self.assertNotIsInstance(ctx.exception, journal.RpcRateLimited)

    def test_the_rate_limit_error_does_not_leak_the_api_key(self):
        import httpx
        from bot import journal
        from bot import config as cfg
        secret = "https://mainnet.helius-rpc.com/?api-key=super-secret-value"
        with mock.patch.object(cfg, "RPC_URL", secret):
            async def go():
                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(lambda r: httpx.Response(429, json={}))
                ) as c:
                    return await journal.fetch_accounts(["Curve1"], client=c)
            with self.assertRaises(journal.RpcRateLimited) as ctx:
                asyncio.run(go())
        self.assertNotIn("super-secret-value", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
