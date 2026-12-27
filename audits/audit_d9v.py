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


def test_unified_waterfill_and_trades_output():
    import dividend_core as dc
    assert d9v.waterfill_targets is dc._waterfill_targets
    stocks = [{"code": "600002", "name": "除权测试", "industry": "金融-银行"}]
    prices = {"600002": {
        "2024-06-03": 10.00,
        "2024-06-04": 10.00,
        "2024-06-05": 20.00,  # 股息率跌破 3.5% 触发卖出
        "2024-06-06": 9.75,   # 10送10派5元理论除权价，不得误判跌停
        "2024-06-07": 9.75,
    }}
    divs = {"600002": [
        {"year": y, "notice": f"{y+1}-04-01", "ex_date": f"{y+1}-05-15",
         "cash10": 5.0, "bonus10": 0.0} for y in range(2019, 2024)
    ] + [
        {"year": 2024, "notice": "2024-05-20", "ex_date": "2024-06-06",
         "cash10": 5.0, "bonus10": 10.0}
    ]}
    fin = {"600002": [
        {"report": "2023-12-31", "notice": "2024-03-20", "sjltz": 8.0, "deps": 1.20},
        {"report": "2024-03-31", "notice": "2024-04-20", "sjltz": 5.0, "deps": 0.35},
    ]}
    res = d9v.simulate_d9v(prices, divs, fin, stocks, params={
        "slots": 1, "stock_cap": 1.0, "industry_cap": 1.0,
        "entry_ma_days": 0, "rebal_qtr": False, "monthly_sweep": False,
        "fee_rate": 0.0, "stamp_tax": 0.0, "slippage": 0.0,
        "div_tax_ultra_short": 0.0, "div_tax_short": 0.0,
    })
    assert res and len(res["trades"]) == res["trade_count"] >= 2
    assert len(res["price_values"]) == len(res["values"])
    sells = [t for t in res["trades"] if t["action"] == "卖出"]
    assert len(sells) == 1 and sells[0]["date"] == "2024-06-06"


def test_d9v_pit_multi_div_and_delist_truncation():
    stocks = [
        {"code": "600900", "name": "多期分红股", "industry": "公用事业-电力", "delisted": True},
        {"code": "600000", "name": "存续样本", "industry": "金融-银行"},
    ]
    prices_full = {
        "600900": {
            "2014-01-02": 10.0, "2014-01-03": 10.0, "2014-01-06": 10.0,
            "2014-07-22": 10.0, "2014-07-23": 10.0,
        },
        "600000": {
            "2014-01-02": 10.0, "2014-01-03": 10.0, "2014-01-06": 10.0,
            "2014-07-22": 10.0, "2014-07-23": 10.0, "2014-07-24": 10.0,
        },
    }
    divs_full = {
        "600900": [
            {"year": y, "notice": f"{y+1}-04-01", "ex_date": f"{y+1}-05-10", "cash10": 5.0, "bonus10": 0.0}
            for y in range(2008, 2013)
        ] + [
            {"year": 2013, "notice": "2013-08-25", "ex_date": "2013-09-20", "cash10": 5.0, "bonus10": 0.0},
            {"year": 2013, "notice": "2014-08-20", "ex_date": "2014-08-25", "cash10": 2.0, "bonus10": 0.0},
        ],
        "600000": [],
    }
    fin = {"600900": [{"report": "2013-12-31", "notice": "2014-03-20", "sjltz": 5.0, "deps": 1.5}], "600000": []}
    as_of = "2014-07-22"
    prices_cut = {c: {d: v for d, v in mp.items() if d <= as_of} for c, mp in prices_full.items()}
    divs_cut = {c: [e for e in evs if max(e["notice"], e["ex_date"]) <= as_of] for c, evs in divs_full.items()}
    cfg = {
        "slots": 1, "stock_cap": 1.0, "industry_cap": 1.0,
        "entry_ma_days": 0, "rebal_qtr": False, "monthly_sweep": False,
        "fee_rate": 0.0, "stamp_tax": 0.0, "slippage": 0.0,
        "div_tax_ultra_short": 0.0, "div_tax_short": 0.0, "max_debt": None,
    }
    r_full = d9v.simulate_d9v(prices_full, divs_full, fin, stocks, params=cfg)
    r_cut = d9v.simulate_d9v(prices_cut, divs_cut, fin, stocks, params=cfg)
    assert r_full and r_cut
    nc = len(r_cut["dates"])
    assert r_full["dates"][:nc] == r_cut["dates"]
    assert max(abs(r_full["values"][i] - r_cut["values"][i]) for i in range(nc)) < 1e-9
    assert not [t for t in r_cut["trades"] if t["action"] == "卖出"], "截断边界不得误触发退市强平"
    sells_full = [t for t in r_full["trades"] if t["action"] == "卖出"]
    assert len(sells_full) == 1 and sells_full[0]["date"] == "2014-07-23"


if __name__ == "__main__":
    test_clean_ttm_no_q1x4()
    test_waterfill_conservation()
    test_align_series_and_overlay()
    test_unified_waterfill_and_trades_output()
    test_d9v_pit_multi_div_and_delist_truncation()
    print("ALL D9-V UNIT TESTS PASS!")
