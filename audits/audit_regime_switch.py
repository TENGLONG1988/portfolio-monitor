#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""低谷轮动策略（regime_switch_core）离线第一性原理单元测试与页面集成验证。"""
import datetime
import os
import sys

PROJ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJ not in sys.path:
    sys.path.insert(0, PROJ)

import regime_switch_core as rs
import server


def _synth_series(spot_vals, div_vals, dual_vals):
    dates = [
        (datetime.date(2020, 1, 2) + datetime.timedelta(days=i)).isoformat()
        for i in range(len(spot_vals))
    ]
    return (
        dates,
        dict(zip(dates, spot_vals)),
        dict(zip(dates, div_vals)),
        dict(zip(dates, dual_vals)),
    )


def test_t1_execution_and_friction():
    """验证严格 T+1 执行与 0.30% 双边切换摩擦：信号日当天赚旧态，次日收盘才扣摩擦切新态。"""
    # 前 10 天高位 1000（预热 min_warmup=5），Day10 砸到 700（回撤 -30%, 分位 <= 30% -> 触发进入信号）
    # Day11 保持 700（执行切换，扣 0.30%），Day12 起吃双池收益（双池涨 10%，股息平盘）
    n = 15
    spot = [1000.0] * 10 + [700.0] * 5
    div_nav = [100.0] * n
    dual_nav = [100.0] * 12 + [110.0, 110.0, 110.0]
    dates, sm, dm, dlm = _synth_series(spot, div_nav, dual_nav)
    res = rs.simulate_regime_switch(
        dates, sm, dm, dlm,
        dd_win=10, pct_win=10, min_warmup=5, cooldown_days=2,
    )
    assert len(res["events"]) == 1, f"expected 1 switch, got {res['events']}"
    ev = res["events"][0]
    assert ev["signal_date"] == dates[10] and ev["exec_date"] == dates[11]
    assert ev["to"] == "IC_DUAL"
    # Day10（信号日）不得提前扣摩擦，净值仍为 100.0
    assert abs(res["rot_nav"][10] - 100.0) < 1e-9
    # Day11（T+1 执行日）扣 0.30% -> 99.70
    assert abs(res["rot_nav"][11] - 99.7) < 1e-6
    # Day12 吃双池 +10% -> 99.7 * 1.1 = 109.67
    assert abs(res["rot_nav"][12] - 109.67) < 1e-4
    print("  [PASS] UNIT-REGIME-T1-EXEC-AND-FRICTION")


def test_cooldown_and_hysteresis():
    """验证冷却期与宽滞回带：进入后在冷却期内即使反弹至高位也不反复来回切。"""
    spot = [1000.0] * 10 + [700.0, 1100.0, 700.0, 1100.0, 1100.0, 1100.0]
    div_nav = [100.0] * len(spot)
    dual_nav = [100.0] * len(spot)
    dates, sm, dm, dlm = _synth_series(spot, div_nav, dual_nav)
    res = rs.simulate_regime_switch(
        dates, sm, dm, dlm,
        dd_win=10, pct_win=10, min_warmup=5, cooldown_days=4,
    )
    # Day10 进入，Day11-13 处于 4 天冷却期不得退出，直到 Day14 才允许退出
    assert len(res["events"]) == 2, f"expected enter+exit=2, got {res['events']}"
    assert res["events"][0]["signal_date"] == dates[10]
    assert res["events"][1]["signal_date"] == dates[14]
    print("  [PASS] UNIT-REGIME-COOLDOWN-HYSTERESIS")


def test_zero_lookahead():
    """验证严格因果零未来函数：篡改 t 之后的现货/净值，<= t 的轮动净值逐位一致。"""
    spot_a = [1000.0] * 10 + [700.0, 720.0, 750.0, 800.0, 900.0]
    spot_b = [1000.0] * 10 + [700.0, 720.0, 1500.0, 300.0, 2000.0]
    div_a = [100.0 + i for i in range(15)]
    dual_a = [100.0 + 1.5 * i for i in range(15)]
    da, sa, diva, dula = _synth_series(spot_a, div_a, dual_a)
    db, sb, divb, dulb = _synth_series(spot_b, div_a, dual_a)
    ra = rs.simulate_regime_switch(da, sa, diva, dula, dd_win=10, pct_win=10, min_warmup=5, cooldown_days=2)
    rb = rs.simulate_regime_switch(db, sb, divb, dulb, dd_win=10, pct_win=10, min_warmup=5, cooldown_days=2)
    for idx in range(12):
        assert abs(ra["rot_nav"][idx] - rb["rot_nav"][idx]) < 1e-12, f"lookahead at idx={idx}"
    print("  [PASS] UNIT-REGIME-ZERO-LOOKAHEAD")


def test_render_and_server_integration():
    """验证页面渲染、降级模式、以及 server._shell 导航集成。"""
    spot = [1000.0] * 10 + [700.0] * 5 + [1050.0] * 5
    div_nav = [100.0 + 0.5 * i for i in range(20)]
    dual_nav = [100.0 + 0.8 * i for i in range(20)]
    dates, sm, dm, dlm = _synth_series(spot, div_nav, dual_nav)
    sim = rs.simulate_regime_switch(dates, sm, dm, dlm, dd_win=10, pct_win=10, min_warmup=5, cooldown_days=2)
    sim["ready"] = True
    sim["perm_nav"] = [100.0 + 0.3 * i for i in range(20)]
    sim["perm_stats"] = rs.nav_stats(sim["perm_nav"], dates, rf=rs.RF)
    sim["dual_meta"] = {"max_risk_deg": 58.1, "l1_draws": 3, "recycles": 5, "liquidated": False}

    block = rs.render_block(sim)
    page = server._shell("低谷轮动策略数据截至 " + sim["end"], block, rs.RS_CSS, active="/regime")
    assert 'data-page="/regime" class="on"' in page
    assert 'id="rsData"' in page
    assert "低谷轮动策略" in page
    assert "历史状态切换流水" in page
    assert "/regime" in server._PAGE_CACHES

    # 降级态（股息率缓存未就绪）应清晰告警且不崩溃
    degraded = {"ready": False, "end": "2026-12-10", "reason": "缓存未就绪",
                "latest": {"date": "2026-12-10", "active_regime": "DIVIDEND",
                           "target_regime": "DIVIDEND", "spot": 6480.0,
                           "dd_3y": -5.0, "pct_5y": 78.0, "ic_ann_disc": 6.5}}
    deg_html = rs.render_block(degraded)
    assert "回测暂未就绪" in deg_html
    print("  [PASS] UNIT-REGIME-RENDER-AND-SERVER")


if __name__ == "__main__":
    print("=== 低谷轮动策略第一性原理单元测试 ===")
    test_t1_execution_and_friction()
    test_cooldown_and_hysteresis()
    test_zero_lookahead()
    test_render_and_server_integration()
    print("=== 闸门结论 === PASS")
