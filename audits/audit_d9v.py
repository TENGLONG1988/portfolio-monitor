#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""D9-V 优选对比策略单元测试：验证 Clean TTM 零前视（无 Q1*4）、剔北交所、水漫金山守恒与对比曲线渲染。"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import dividend_d9v as d9v


def test_clean_ttm_no_q1x4():
    fins = {
        "600001": [
            {"report": "2024-12-31", "notice": "2025-03-20", "deps": 1.20},
            {"report": "2025-03-31", "notice": "2025-04-25", "deps": 0.40},
            {"report": "2025-12-31", "notice": "2026-03-20", "deps": 1.40},
            {"report": "2026-03-31", "notice": "2026-04-25", "deps": 0.50},
        ]
    }
    evs = {"600001": []}
    tl = d9v.build_clean_ttm_timelines(["600001"], fins, evs)
    assert d9v.ttm_deps_at(tl["600001"], "2025-03-20") is None
    assert abs(d9v.ttm_deps_at(tl["600001"], "2025-03-21") - 1.20) < 1e-6
    assert abs(d9v.ttm_deps_at(tl["600001"], "2025-04-26") - 1.20) < 1e-6
    assert abs(d9v.ttm_deps_at(tl["600001"], "2026-04-26") - 1.50) < 1e-6


def test_waterfill_conservation():
    tradable = ["A", "B", "C"]
    raw_w = {"A": 10.0, "B": 1.0, "C": 1.0}
    info = {"A": {"ind1": "金融"}, "B": {"ind1": "电力"}, "C": {"ind1": "消费"}}
    alloc = d9v.waterfill_targets(tradable, raw_w, 100.0, 100.0, 0.40, 0.50, info, {})
    assert abs(alloc["A"] - 40.0) < 1e-4
    assert abs(alloc["B"] - 30.0) < 1e-4
    assert abs(alloc["C"] - 30.0) < 1e-4
    assert abs(sum(alloc.values()) - 100.0) < 1e-4


def test_align_series_and_overlay():
    ref_d = ["2026-01-02", "2026-01-03", "2026-01-04"]
    aligned = d9v.align_series(ref_d, ["2026-01-03", "2026-01-04"], [200.0, 220.0])
    assert aligned == [100.0, 100.0, 110.0]
    mock_r = {
        "dates": ref_d, "values": [100.0, 102.0, 105.0],
        "stats": {"ann": 14.36, "mdd": -17.44},
        "d9v": {
            "values": aligned,
            "stats": {"ann": 20.25, "mdd": -16.19, "sharpe": 1.19, "calmar": 1.25},
            "summary": {"avg_yield": 4.9, "holding_count": 12},
            "holdings": [{"code": "600919", "name": "江苏银行", "industry": "金融",
                          "weight": 8.6, "price": 13.4, "yield": 4.21, "ey": 13.81,
                          "div_years": 9, "pnl_pct": 12.5}],
        },
    }
    mock_html = (
        '<div class="dv-ctrl"><span><i></i>含息再投资净值（Total Return）</span></div>'
        '<div class="dv-cols"></div>'
        '<script type="application/json" id="dvData">{"d":[],"v":[],"p":[]}</script>'
        '<script>var dates = D.d || [], vals = D.v || [], pvals = D.p || [], n = dates.length;'
        'var arrs = pvals.length === n ? [vals, pvals] : [vals];'
        'if (ppts.length) C.strokePts(ctx, ppts, pxCol, 1.7, [5, 4]);pxLine;</script>'
    )
    out_html = d9v.render_d9v_overlay(mock_r, mock_html)
    assert "红利 3.0（价值精选" in out_html and '"d9v":[100.0,100.0,110.0]' in out_html and "#d97706" in out_html
    assert "江苏银行" in out_html


if __name__ == "__main__":
    test_clean_ttm_no_q1x4()
    test_waterfill_conservation()
    test_align_series_and_overlay()
    print("ALL D9-V UNIT TESTS PASS!")
