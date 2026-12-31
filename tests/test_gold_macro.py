#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unit & integration tests for gold_macro_core, ops_center wiring, and Bark alert_watchdog triggers."""
import datetime
import os
import sys
import unittest

PROJ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("PORTFOLIO_ALLOW_SAMPLE_SNAPSHOT", "1")
sys.path.insert(0, PROJ)
sys.path.insert(0, os.path.join(PROJ, "scripts"))

import alert_watchdog as aw
import gold_macro_core as gm
import ops_center as oc
import server


def _make_series(values, start_date="2026-06-01"):
    d0 = datetime.date.fromisoformat(start_date)
    out = {}
    cur = d0
    for v in values:
        while cur.weekday() >= 5:
            cur += datetime.timedelta(days=1)
        out[cur.isoformat()] = v
        cur += datetime.timedelta(days=1)
    return out


class TestGoldMacroCore(unittest.TestCase):
    def test_parse_fred_csv_filters_missing_and_invalid(self):
        csv_text = (
            "observation_date,DFII10\n"
            "2026-12-24,2.87\n"
            "2026-12-25,.\n"
            "2026-12-26,\n"
            "2026-12-28,2.87\n"
            "2026-12-29,2.89\n"
            "badline\n"
        )
        parsed = gm.parse_fred_csv(csv_text)
        self.assertEqual(parsed, {"2026-12-24": 2.87, "2026-12-28": 2.87, "2026-12-29": 2.89})

    def test_evaluate_regime_five_tiers(self):
        self.assertEqual(gm.evaluate_regime(2.89, ma60=2.80, chg_60d_bp=10)["code"], "HIGH_REAL")
        self.assertEqual(gm.evaluate_regime(1.85, ma60=2.10, chg_60d_bp=-60)["code"], "TREND_TURN")
        self.assertEqual(gm.evaluate_regime(1.85, ma60=1.80, chg_60d_bp=-20)["code"], "HIGH_REAL")
        self.assertEqual(gm.evaluate_regime(1.45, ma60=1.70, chg_60d_bp=-55)["code"], "ACCUMULATE")
        self.assertEqual(gm.evaluate_regime(0.40, ma60=0.90, chg_60d_bp=-80)["code"], "LOW_REAL")
        self.assertEqual(gm.evaluate_regime(-0.15, ma60=0.20, chg_60d_bp=-70)["code"], "NEG_REAL")

    def test_compute_from_series_derives_breakeven_and_renders_html(self):
        vals = [2.90] * 65 + [2.87, 2.89]
        dfii = _make_series(vals)
        dgs = {d: round(v + 2.18, 2) for d, v in dfii.items()}
        last_d = datetime.date.fromisoformat(max(dfii))
        res = gm.compute_from_series(dfii, dgs10=dgs, t10yie={}, today=last_d)
        self.assertIsNotNone(res)
        self.assertAlmostEqual(res["latest"]["dfii10"], 2.89)
        self.assertAlmostEqual(res["latest"]["dgs10"], 5.07)
        self.assertAlmostEqual(res["latest"]["t10yie"], 2.18)
        self.assertFalse(res["latest"]["is_stale"])
        self.assertEqual(res["regime"]["code"], "HIGH_REAL")

        html = gm.render_block(res)
        self.assertIn("黄金宏观择时监控", html)
        self.assertIn("gmCanvas", html)
        self.assertIn("2.89%", html)

    def test_ops_and_watchdog_bark_alert_escalation(self):
        health_ok = {"ok": True, "sample_snapshot": False, "circuit_breakers": {}}
        dq_ok = {"ok": True, "stale_alert": False}

        # 1. HIGH_REAL (2.89%) -> ok -> zero watchdog/Bark issues
        dfii_hi = _make_series([2.85] * 65 + [2.89])
        ref_d = datetime.date.fromisoformat(max(dfii_hi))
        res_hi = gm.compute_from_series(dfii_hi, today=ref_d)
        items_hi, _ = oc._eval_gold_macro(res_hi)
        self.assertEqual(items_hi[0]["level"], "ok")
        self.assertEqual(aw.evaluate_probes(health_ok, dq_ok, {"ok": True, "items": items_hi}), [])

        # 2. TREND_TURN (1.80%, -60bp, below MA60) -> watch -> zero Bark noise
        dfii_turn = _make_series([2.40] * 60 + [1.95, 1.90, 1.85, 1.80])
        ref_d = datetime.date.fromisoformat(max(dfii_turn))
        res_turn = gm.compute_from_series(dfii_turn, today=ref_d)
        items_turn, _ = oc._eval_gold_macro(res_turn)
        self.assertEqual(items_turn[0]["level"], "watch")
        self.assertEqual(aw.evaluate_probes(health_ok, dq_ok, {"ok": True, "items": items_turn}), [])

        # 3. ACCUMULATE (1.40%) -> warn -> triggers P1 Bark alert
        dfii_acc = _make_series([2.10] * 60 + [1.55, 1.48, 1.40])
        ref_d = datetime.date.fromisoformat(max(dfii_acc))
        res_acc = gm.compute_from_series(dfii_acc, today=ref_d)
        items_acc, hist_acc = oc._eval_gold_macro(res_acc)
        self.assertEqual(items_acc[0]["level"], "warn")
        self.assertEqual(len(hist_acc), 1)
        issues_acc = aw.evaluate_probes(health_ok, dq_ok, {"ok": True, "items": items_acc})
        self.assertEqual(len(issues_acc), 1)
        self.assertEqual(issues_acc[0]["severity"], "P1")

        # 4. NEG_REAL (-0.10%) -> action -> triggers P1 Bark alert + history
        dfii_neg = _make_series([0.60] * 60 + [0.10, 0.02, -0.10])
        ref_d = datetime.date.fromisoformat(max(dfii_neg))
        res_neg = gm.compute_from_series(dfii_neg, today=ref_d)
        items_neg, hist_neg = oc._eval_gold_macro(res_neg)
        self.assertEqual(items_neg[0]["level"], "action")
        self.assertEqual(len(hist_neg), 1)
        issues_neg = aw.evaluate_probes(health_ok, dq_ok, {"ok": True, "items": items_neg})
        self.assertEqual(len(issues_neg), 1)

        # 5. Stale data (> 7 calendar days) -> P0 alert
        stale_ref = datetime.date.fromisoformat(max(dfii_hi)) + datetime.timedelta(days=10)
        res_stale = gm.compute_from_series(dfii_hi, today=stale_ref)
        items_stale, _ = oc._eval_gold_macro(res_stale)
        self.assertIn("过期", items_stale[0]["title"])
        issues_stale = aw.evaluate_probes(health_ok, dq_ok, {"ok": True, "items": items_stale})
        self.assertEqual(len(issues_stale), 1)
        self.assertEqual(issues_stale[0]["severity"], "P0")

    def test_server_registers_gold_macro_route(self):
        self.assertIn("/gold-macro", server._PAGE_SLUGS)
        self.assertIn('data-page="/gold-macro"', server._NAV_CSS)
        self.assertTrue(any(p == "/gold-macro" for p, _ in server.PAGES))


if __name__ == "__main__":
    unittest.main()
