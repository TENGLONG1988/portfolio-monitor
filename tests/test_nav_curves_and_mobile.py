#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Regression tests for NAV curve resilience and mobile overflow CSS fixes."""
import math
import os
import sys
import unittest
from unittest.mock import patch

PROJ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("PORTFOLIO_ALLOW_SAMPLE_SNAPSHOT", "1")
sys.path.insert(0, PROJ)

import combo_backtest_core as cb
import monitor_core as mc
import ops_center
import permanent_core as pc
import server


class TestNavCurveResilience(unittest.TestCase):
    def test_compute_combo_filters_invalid_mid_series_navs(self):
        navs = {
            "A": {
                "2024-01-02": 1.0,
                "2024-01-03": 0.0,
                "2024-01-04": float("nan"),
                "2024-01-05": None,
                "2024-01-08": 1.2,
                "2024-01-09": 1.25,
            },
            "B": {
                "2024-01-02": 1.0,
                "2024-01-03": 1.0,
                "2024-01-04": 1.0,
                "2024-01-05": 1.0,
                "2024-01-08": 1.0,
                "2024-01-09": 1.0,
            },
        }
        bt = cb.compute_combo("稳健", [["A", "A基", 50.0], ["B", "B基", 50.0]], 10.0, navs)
        self.assertIsNotNone(bt)
        self.assertEqual(bt["dates"], ["2024-01-02", "2024-01-08", "2024-01-09"])
        self.assertTrue(all(math.isfinite(v) for v in bt["rebal"]["values"]))

    def test_compute_uncached_returns_none_when_no_navs(self):
        snap = {"threshold": 10.0, "combos": {"X": {"funds": [["000001", "A", 100.0]]}}}
        with patch.object(cb, "_fetch_codes", return_value={}):
            res = cb._compute_uncached(snap=snap)
        self.assertIsNone(res)

    def test_compute_uncached_returns_none_when_all_combos_fail(self):
        snap = {"threshold": 10.0, "combos": {"X": {"funds": [["000001", "A", 100.0]]}}}
        with patch.object(cb, "_fetch_codes", return_value={"000001": {"2024-01-02": 1.0}}):
            res = cb._compute_uncached(snap=snap)
        self.assertIsNone(res)

    def test_compute_uncached_isolates_single_combo_exception(self):
        snap = {
            "threshold": 10.0,
            "combos": {
                "BAD": {"funds": [["000001", "A", 100.0]]},
                "GOOD": {"funds": [["000002", "B", 100.0]]},
            },
        }
        fake_navs = {"000002": {"2024-01-02": 1.0, "2024-01-03": 1.05}}
        orig = cb.compute_combo

        def flaky(name, *args, **kwargs):
            if name == "BAD":
                raise RuntimeError("boom")
            return orig(name, *args, **kwargs)

        with patch.object(cb, "_fetch_codes", return_value=fake_navs), \
             patch.object(cb, "compute_combo", side_effect=flaky):
            res = cb._compute_uncached(snap=snap)
        self.assertIsNotNone(res)
        self.assertIn("GOOD", res)
        self.assertNotIn("BAD", res)

    def test_fetch_codes_falls_back_per_fund_on_batch_failure(self):
        cached = {
            "111111": {"2024-01-02": 1.0, "2024-01-03": 1.01},
            "222222": {"2024-01-02": 2.0, "2024-01-03": 2.02},
        }
        calls = []

        def fake_inc(codes, existing):
            calls.append(tuple(codes))
            if len(codes) > 1:
                raise RuntimeError("batch failure")
            if codes[0] == "111111":
                raise RuntimeError("single fund down")
            return {"222222": {"2024-01-02": 2.0, "2024-01-03": 2.02, "2024-01-04": 2.05}}

        with patch.object(cb, "_load_nav_cache", return_value=cached), \
             patch.object(pc, "fetch_incremental_codes", side_effect=fake_inc), \
             patch.object(cb, "atomic_write_json", return_value=True):
            out = cb._fetch_codes(["111111", "222222"])
        self.assertIn(("111111", "222222"), calls)
        self.assertIn(("111111",), calls)
        self.assertIn(("222222",), calls)
        self.assertIn("2024-01-04", out["222222"])
        self.assertEqual(out["111111"]["2024-01-03"], 1.01)

    def test_hash_auto_open_waits_for_dom_content_loaded(self):
        html = mc._gen_html([], {"combos": {}}, 10.0, write_file=False)
        self.assertIn("DOMContentLoaded", html)
        self.assertIn("openHash", html)


class TestMobileOverflowCSS(unittest.TestCase):
    def test_combo_backtest_mobile_css(self):
        css = cb.CSS
        self.assertIn("overflow-x:auto", css)
        self.assertIn(".cb-panel{margin:8px 0 12px 36px;display:flex;flex-direction:column;gap:10px;min-width:0}", css)
        self.assertIn("min-width:0;font-variant-numeric:tabular-nums", css)
        self.assertIn("overflow-wrap:anywhere", css)

    def test_monitor_core_mobile_css(self):
        html = mc._gen_html([], {"combos": {}}, 10.0, write_file=False)
        self.assertIn(".rank-name{min-width:0;max-width:44%;overflow:hidden;text-overflow:ellipsis", html)
        self.assertIn(".spark-head{display:flex;justify-content:space-between;align-items:baseline;flex-wrap:wrap", html)
        self.assertIn(".fstats{display:flex;justify-content:space-between;flex-wrap:wrap", html)
        self.assertIn(".fund{padding:12px 14px;background:var(--surface);border:1px solid var(--line);border-radius:6px;min-width:0", html)

    def test_permanent_compare_grid_mobile_css(self):
        css = pc.CSS
        self.assertIn("overflow-x:auto;overflow-y:hidden", css)
        self.assertIn(".pf-cmp-row{display:grid;grid-template-columns:repeat(3,minmax(0,1fr))", css)

    def test_ops_and_tooltip_mobile_css(self):
        self.assertIn("overflow-wrap:break-word", ops_center.OPS_CSS)
        self.assertIn("max-width:calc(100% - 16px)", server._TIP_CSS)


if __name__ == "__main__":
    unittest.main()
