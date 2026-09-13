"""
Offline tests for the exit-rule sweep (bot/sweep.py) and the curve-decoder
verification script's PDA derivation.

Run:
  python -m unittest tests.test_sweep -v
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ["PAPER_MODE"] = "true"
os.environ["CONFIRM_LIVE"] = ""

LAMPORTS = 1_000_000_000
V_TOK0 = 1_073_000_000 * 10**6
V_SOL0 = 30 * LAMPORTS


class TestCurveMath(unittest.TestCase):
    def test_buy_then_immediate_sell_loses_only_fees_and_rounding(self):
        from bot.sweep import curve_buy, curve_sell
        tokens, vs, vt = curve_buy(V_SOL0, V_TOK0, 0.5)
        self.assertGreater(tokens, 0)
        sol_back, _, _ = curve_sell(vs, vt, tokens)
        loss_pct = (0.5 - sol_back) / 0.5 * 100
        # 1.25% fee each way ≈ 2.5%, plus integer rounding; no hidden 15% haircut
        self.assertGreater(loss_pct, 2.0)
        self.assertLess(loss_pct, 3.0)

    def test_bigger_buys_get_worse_average_price(self):
        from bot.sweep import curve_buy
        small, _, _ = curve_buy(V_SOL0, V_TOK0, 0.1)
        big, _, _ = curve_buy(V_SOL0, V_TOK0, 5.0)
        self.assertLess(big / 5.0, small / 0.1, "tokens per SOL must fall with size (price impact)")

    def test_zero_and_invalid_inputs(self):
        from bot.sweep import curve_buy, curve_sell
        self.assertEqual(curve_buy(0, V_TOK0, 1.0)[0], 0)
        self.assertEqual(curve_buy(V_SOL0, V_TOK0, 0)[0], 0)
        self.assertEqual(curve_sell(V_SOL0, V_TOK0, 0)[0], 0.0)


class SweepBase(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        import bot.database as db
        import bot.config as cfg
        db.DB_DIR = Path(self._tmpdir.name)
        db.DB_PATH = Path(self._tmpdir.name) / "sweep.db"
        db.init_db()
        cfg.JOURNAL_DIR = str(Path(self._tmpdir.name) / "journal")
        self.db = db

    def tearDown(self):
        self._tmpdir.cleanup()

    def _path(self, did: str, sol_by_cp: dict[int, float | None], seen_at: str = "2026-09-07T00:00:00"):
        """Insert a decision + candidate_path with given virtual SOL per checkpoint (None = missing).
        Token reserves follow k = const from the initial state, i.e. price moves as SOL moves."""
        self.db.insert_decision({"decision_id": did, "seen_at": seen_at, "source": "pump.fun", "mint": f"M{did}",
                                 "symbol": did, "name": did, "mode": "paper", "filter_score": 10, "score": 10, "gate": 65,
                                 "reasons": "[]", "decision": "SKIP_BELOW_GATE", "block_reason": "", "result": "",
                                 "position_opened": 0, "bonding_curve": f"C{did}", "track_path": 1, "path_done": 1,
                                 "curve_quote": "SOL", "curve_mayhem": 0})
        k = V_SOL0 * V_TOK0
        for cp, sol in sol_by_cp.items():
            if sol is None:
                self.db.insert_path_point({"decision_id": did, "checkpoint_s": cp, "observed_at": seen_at,
                                           "status": "missing", "v_sol_lamports": None, "v_tokens_raw": None,
                                           "real_sol_lamports": None, "real_tokens_raw": None,
                                           "price_sol_per_token": None, "mcap_sol": None, "complete": 0, "error": ""})
                continue
            vs = int(sol * LAMPORTS); vt = k // vs
            self.db.insert_path_point({"decision_id": did, "checkpoint_s": cp, "observed_at": seen_at, "status": "ok",
                                       "v_sol_lamports": vs, "v_tokens_raw": vt, "real_sol_lamports": 0,
                                       "real_tokens_raw": 0, "price_sol_per_token": (vs / LAMPORTS) / (vt / 1e6),
                                       "mcap_sol": None, "complete": 0, "error": ""})


class TestLoadPathsKind(SweepBase):
    def test_load_paths_defaults_to_ordinary_curves(self):
        from bot import sweep
        for did in ("ORD", "MAY", "USD", "NEW"):
            self._path(did, {0: 30.0, 30: 31.0})
        conn = self.db._get_connection()
        conn.execute("UPDATE decisions SET curve_mayhem = 1 WHERE decision_id = 'MAY'")
        conn.execute("UPDATE decisions SET curve_quote = 'EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v' WHERE decision_id = 'USD'")
        conn.execute("UPDATE decisions SET curve_quote = NULL WHERE decision_id = 'NEW'")
        conn.commit(); conn.close()
        self.assertEqual([p.decision_id for p in sweep.load_paths()], ["ORD"])
        self.assertEqual([p.decision_id for p in sweep.load_paths(kind="mayhem")], ["MAY"])
        self.assertEqual([p.decision_id for p in sweep.load_paths(kind="unknown")], ["NEW"])
        self.assertEqual(len(sweep.load_paths(kind="")), 4)


class TestSimulate(SweepBase):
    def test_tp_rule_wins_on_a_doubling_path(self):
        from bot import sweep
        # price ∝ v_sol² (v_tok = k / v_sol). Entry at 31 SOL; 45 SOL at +60s is (45/31)² ≈ 2.11x → TP
        self._path("UP", {0: 30.0, 30: 31.0, 60: 45.0, 300: 60.0})
        paths = sweep.load_paths()
        self.assertEqual(len(paths), 1)
        r = sweep.simulate(paths[0], sweep.Rule(100.0, 30.0, None, None, 100.0), 0.5, entry_cp=30)
        self.assertEqual(r["exit_reason"], "TP"); self.assertEqual(r["exit_cp"], 60)
        self.assertGreater(r["pnl_sol"], 0.3)

    def test_sl_rule_cuts_a_dump_and_missing_is_total_loss(self):
        from bot import sweep
        self._path("DN", {0: 30.0, 30: 31.0, 60: 24.0, 300: None})
        paths = sweep.load_paths()
        r = sweep.simulate(paths[0], sweep.Rule(100.0, 30.0, None, None, 100.0), 0.5, entry_cp=30)
        self.assertEqual(r["exit_reason"], "SL"); self.assertEqual(r["exit_cp"], 60)
        self.assertLess(r["pnl_sol"], -0.15); self.assertGreater(r["pnl_sol"], -0.5)
        # Hold-to-end with no stop: the curve vanishes at +300s → lose everything
        hold = sweep.simulate(paths[0], sweep.Rule(None, None, None, 10**9, 100.0), 0.5, entry_cp=30)
        self.assertEqual(hold["exit_reason"], "MISSING")
        self.assertAlmostEqual(hold["pnl_sol"], -(0.5 + sweep._tx_cost_sol() + sweep._rent_sol()), places=9)

    def test_a_graduation_is_an_exit_at_the_final_curve_price_not_a_wipeout(self):
        from bot import journal, sweep
        self._path("GRAD", {0: 30.0, 30: 31.0})
        self.db.insert_path_point({"decision_id": "GRAD", "checkpoint_s": 300,
                                   "observed_at": "2026-09-07T00:05:00", "status": "complete",
                                   "v_sol_lamports": 0, "v_tokens_raw": 0, "real_sol_lamports": 0,
                                   "real_tokens_raw": 0, "complete": 1, "error": "",
                                   "price_sol_per_token": journal.GRADUATION_PRICE_SOL_PER_TOKEN,
                                   "mcap_sol": None})
        path = next(p for p in sweep.load_paths() if p.decision_id == "GRAD")
        r = sweep.simulate(path, sweep.Rule(None, None, None, 10**9, 100.0), 0.5, entry_cp=30)
        self.assertEqual(r["exit_reason"], "GRADUATED")
        self.assertEqual(r["exit_cp"], 300)
        self.assertGreater(r["pnl_sol"], 0.5, "graduating from a 31 SOL curve is a large win, not a total loss")

    def test_partial_take_profit_and_trailing_stop(self):
        from bot import sweep
        self._path("PT", {0: 30.0, 30: 31.0, 60: 43.0, 300: 60.0, 900: 40.0})
        paths = sweep.load_paths()
        # Sell half at 2x, trail the rest 25% off the high: high at +300 (60 SOL), 40 SOL is -55% → TRAIL at +900
        r = sweep.simulate(paths[0], sweep.Rule(100.0, None, 25.0, None, 50.0), 0.5, entry_cp=30)
        self.assertEqual(r["exit_reason"], "TRAIL"); self.assertEqual(r["exit_cp"], 900)
        self.assertGreater(r["pnl_sol"], 0)

    def test_no_entry_when_path_too_short(self):
        from bot import sweep
        self._path("SHORT", {0: 30.0, 30: 31.0})
        paths = sweep.load_paths()
        self.assertIsNone(sweep.simulate(paths[0], sweep.Rule(100.0, 30.0, None, None, 100.0), 0.5, entry_cp=30))


class TestEvaluate(SweepBase):
    def test_ranking_prefers_median_and_reports_exits(self):
        from bot import sweep
        self._path("A", {0: 30.0, 30: 31.0, 60: 43.0, 300: 60.0}, seen_at="2026-09-07T00:00:00")
        self._path("B", {0: 30.0, 30: 31.0, 60: 24.0, 300: None}, seen_at="2026-09-07T00:01:00")
        self._path("C", {0: 30.0, 30: 31.0, 60: 29.0, 300: 28.0}, seen_at="2026-09-07T00:02:00")
        rules = [sweep.Rule(100.0, 30.0, None, None, 100.0), sweep.Rule(None, None, None, 10**9, 100.0)]
        res = sweep.run(size_sol=0.5, entry_cp=30, rules=rules)
        self.assertEqual(res["paths_usable"], 3)
        table = res["rules"]
        self.assertEqual(len(table), 2)
        self.assertEqual(table[0]["rule"], "TP100 SL30", "TP/SL should out-rank hold-to-end on median")
        self.assertEqual(table[0]["n"], 3)
        self.assertIn("TP", table[0]["exits"]); self.assertIn("SL", table[0]["exits"])
        self.assertIn("MISSING", table[1]["exits"])
        self.assertGreaterEqual(table[0]["max_drawdown_sol"], 0)

    def test_default_grid_is_finite_and_has_baseline(self):
        from bot import sweep
        grid = sweep.default_grid()
        self.assertGreater(len(grid), 50); self.assertLess(len(grid), 1000)
        self.assertTrue(any(r.time_stop_s == 10**9 and r.tp_pct is None for r in grid))

    def test_cli_runs_on_empty_db(self):
        from bot import sweep
        self.assertEqual(sweep.main(["--json"]), 0)


class TestVerifyScript(unittest.TestCase):
    def test_pda_derivation_is_deterministic_and_valid(self):
        try:
            import solders  # noqa: F401
        except ImportError:
            self.skipTest("solders not installed")
        sys.path.insert(0, str(ROOT / "scripts"))
        import verify_curve_decode as v
        mint = "So11111111111111111111111111111111111111112"
        a = v.derive_curve_pda(mint); b = v.derive_curve_pda(mint)
        self.assertEqual(a, b)
        from solders.pubkey import Pubkey
        self.assertEqual(len(bytes(Pubkey.from_string(a))), 32)
        self.assertNotEqual(a, mint)


if __name__ == "__main__":
    unittest.main()
