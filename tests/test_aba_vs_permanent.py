#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Synthetic unit tests for research/backtest_aba_vs_permanent.py (zero network/cache)."""
import copy
import datetime
import json
import math
import os
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from research import backtest_aba_vs_permanent as aba


def _make_synthetic_navs(n_days=700, crash_after=None):
    start = datetime.date(2019, 1, 2)
    dates = []
    d = start
    while len(dates) < n_days:
        if d.weekday() < 5:
            dates.append(d.isoformat())
        d += datetime.timedelta(days=1)

    navs = {code: {} for code in aba.LEG_CODES}
    for i, ds in enumerate(dates):
        # Smooth distinct asset trends with periodic oscillations
        sp = 1.0 * math.exp(0.00035 * i + 0.04 * math.sin(i / 25.0))
        nd = 1.0 * math.exp(0.00045 * i + 0.05 * math.cos(i / 22.0))
        lb = 1.0 * math.exp(0.00018 * i + 0.015 * math.sin(i / 40.0))
        gd = 1.0 * math.exp(0.00028 * i + 0.03 * math.sin(i / 33.0))
        sb = 1.0 * math.exp(0.00010 * i)
        if crash_after is not None and i >= crash_after:
            drop = math.exp(-0.012 * min(i - crash_after, 40))
            sp *= drop
            nd *= drop
        navs["513500"][ds] = round(sp, 6)
        navs["513100"][ds] = round(nd, 6)
        navs["511260"][ds] = round(lb, 6)
        navs["518880"][ds] = round(gd, 6)
        navs["511010"][ds] = round(sb, 6)
    return navs, dates


class TestAbaVsPermanent(unittest.TestCase):
    def test_missing_cache_exits_cleanly_with_skip_no_data(self):
        with tempfile.TemporaryDirectory() as td:
            missing = os.path.join(td, ".perm_nav_cache.json")
            out_json = os.path.join(td, "report.json")
            proc = subprocess.run(
                [
                    sys.executable,
                    os.path.join(REPO_ROOT, "research", "backtest_aba_vs_permanent.py"),
                    "--cache-path",
                    missing,
                    "--json-out",
                    out_json,
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            with open(out_json, "r", encoding="utf-8") as fh:
                report = json.load(fh)
            self.assertEqual(report["status"], "SKIP_NO_DATA")
            self.assertEqual(report["verdict"], "SKIP_NO_DATA")

    def test_no_lookahead_future_mutation_invariant(self):
        navs_a, dates = _make_synthetic_navs(n_days=600)
        navs_b = copy.deepcopy(navs_a)
        cut = 420
        for d in dates[cut:]:
            navs_b["513500"][d] *= 0.25
            navs_b["513100"][d] *= 0.20
            navs_b["518880"][d] *= 2.50

        res_a = aba.replay_aba(navs_a, dates, round_trip_cost=0.0030, qdii_extra_one_way=0.0050)
        res_b = aba.replay_aba(navs_b, dates, round_trip_cost=0.0030, qdii_extra_one_way=0.0050)

        # Strictly identical values on all dates strictly prior to `cut`
        self.assertEqual(res_a["values"][:cut], res_b["values"][:cut])
        # Any signal computed strictly before `cut - 1` must also match identically
        sig_a = [s for s in res_a["signal_log"] if s[0] < dates[cut - 1]]
        sig_b = [s for s in res_b["signal_log"] if s[0] < dates[cut - 1]]
        self.assertEqual(sig_a, sig_b)

    def test_cost_and_qdii_drag_reduce_terminal_value(self):
        navs, dates = _make_synthetic_navs(n_days=650, crash_after=380)
        low_cost = aba.replay_aba(navs, dates, round_trip_cost=0.0, qdii_extra_one_way=0.0)
        mid_cost = aba.replay_aba(navs, dates, round_trip_cost=0.0030, qdii_extra_one_way=0.0)
        high_qdii = aba.replay_aba(navs, dates, round_trip_cost=0.0030, qdii_extra_one_way=0.0100)
        self.assertGreater(low_cost["rebalances"], 0)
        self.assertGreaterEqual(low_cost["values"][-1], mid_cost["values"][-1])
        self.assertGreaterEqual(mid_cost["values"][-1], high_qdii["values"][-1])

    def test_gate_logic_block_conditional_pass(self):
        perm = {"sharpe": 1.05, "mdd": -10.5}
        # Below floor -> BLOCK
        self.assertEqual(
            aba.evaluate_gate({"sharpe": 1.02, "mdd": -8.0}, {"sharpe": 1.00, "mdd": -8.0}, perm)["verdict"],
            "BLOCK",
        )
        # Worse MDD than -11.3 -> BLOCK
        self.assertEqual(
            aba.evaluate_gate({"sharpe": 1.20, "mdd": -11.4}, {"sharpe": 1.15, "mdd": -11.4}, perm)["verdict"],
            "BLOCK",
        )
        # Passes base, fails QDII drag -> CONDITIONAL
        self.assertEqual(
            aba.evaluate_gate({"sharpe": 1.12, "mdd": -9.0}, {"sharpe": 1.00, "mdd": -10.0}, perm)["verdict"],
            "CONDITIONAL",
        )
        # Passes base AND QDII drag -> PASS
        self.assertEqual(
            aba.evaluate_gate({"sharpe": 1.18, "mdd": -8.5}, {"sharpe": 1.10, "mdd": -9.2}, perm)["verdict"],
            "PASS",
        )

    def test_run_backtest_end_to_end_synthetic(self):
        navs, dates = _make_synthetic_navs(n_days=700, crash_after=450)
        report = aba.run_backtest(navs, oos_start=dates[480])
        self.assertEqual(report["status"], "OK")
        self.assertIn(report["verdict"], ("PASS", "CONDITIONAL", "BLOCK"))
        for key in ("permanent_native", "aba_rt030", "aba_rt030_qdii050", "aba_hysteresis_5pp"):
            self.assertIn(key, report["models"])
            self.assertIn("oos", report["models"][key])


if __name__ == "__main__":
    unittest.main()
