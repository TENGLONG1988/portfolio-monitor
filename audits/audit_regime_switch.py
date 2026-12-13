#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""低谷轮动策略（regime_switch_core）离线第一性原理单元测试闸门。"""
import datetime
import os
import sys

PROJ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJ not in sys.path:
    sys.path.insert(0, PROJ)

import regime_switch_core as rs
import server


def _make_dates(n, start=datetime.date(2020, 1, 2)):
    return [(start + datetime.timedelta(days=i)).isoformat() for i in range(n)]


def test_entry_basis_median_and_extreme():
    """验证 3 日贴水中位数过滤单日毛刺 + 5Y<=25%&中位>=8% 入场 + 5Y<=10% 极端深坑兜底。"""
    n = 40
    dates = _make_dates(n)
    # 0..19 震荡 100..119；20..24 跌到 102（处于 15%~20% 低分位，>10%）
    spots = [100.0 + i for i in range(20)] + [102.5, 102.5, 101.5, 101.5] + [115.0] * 16
    spot_map = dict(zip(dates, spots))

    # 场景1：仅第 22 天单日贴水尖刺 +15%，前后两天 +2%，3 日中位数=2% < 8%，绝不得被毛刺骗进场
    disc_spike = {d: 2.0 for d in dates}
    disc_spike[dates[22]] = 15.0
    _, ev_spike = rs.compute_regime_signals(
        spot_map, dates, ic_ann_disc_map=disc_spike,
        pct_win=30, ma_win=5, basis_med_win=3, min_warmup=15,
        enter_pct=0.25, enter_basis_ann=8.0, extreme_pct=0.10,
        exit_arm_pct=0.65, min_hold_days=5, cooldown_days=10,
    )
    assert len(ev_spike) == 0, f"single-day basis spike should be filtered: {ev_spike}"

    # 场景2：第 22、23 两天连续高贴水 +10%，3 日中位数=10% >= 8%，在第 23 天精准触发入场
    disc_real = {d: 2.0 for d in dates}
    disc_real[dates[22]] = 10.0
    disc_real[dates[23]] = 10.0
    _, ev_real = rs.compute_regime_signals(
        spot_map, dates, ic_ann_disc_map=disc_real,
        pct_win=30, ma_win=5, basis_med_win=3, min_warmup=15,
        enter_pct=0.25, enter_basis_ann=8.0, extreme_pct=0.10,
        exit_arm_pct=0.65, min_hold_days=5, cooldown_days=10,
    )
    assert len(ev_real) == 1 and ev_real[0]["signal_idx"] == 23 and ev_real[0]["to_regime"] == "IC_DUAL"

    # 场景3：贴水全程为 0%，但第 25 天暴跌至 50（5Y 分位 <= 10%），触发极端深坑兜底
    spots_ext = list(spots)
    spots_ext[25] = 50.0
    _, ev_ext = rs.compute_regime_signals(
        dict(zip(dates, spots_ext)), dates, ic_ann_disc_map={d: 0.0 for d in dates},
        pct_win=30, ma_win=5, basis_med_win=3, min_warmup=15,
        enter_pct=0.25, enter_basis_ann=8.0, extreme_pct=0.10,
        exit_arm_pct=0.65, min_hold_days=5, cooldown_days=10,
    )
    assert len(ev_ext) == 1 and ev_ext[0]["signal_idx"] == 25 and "兜底" in ev_ext[0]["reason"]
    print("  [PASS] UNIT-REGIME-ENTRY-BASIS-MEDIAN-AND-EXTREME")


def test_exit_ma60_t1_friction_and_reality_gate():
    """验证过 65% 启动开关后破 MA 退出、严格 T+1 执行、0.50% 双边摩擦与逐轮净超额计算。"""
    # 0..19: 100..119；20: 暴跌到 80（极端兜底入场）；21..30: 稳步涨到 130（过 65% 分位且在 MA5 之上不卖）；
    # 31..35: 跌破 MA5 触发退出
    spots = (
        [100.0 + i for i in range(20)]
        + [80.0]
        + [85.0, 92.0, 100.0, 108.0, 116.0, 122.0, 126.0, 129.0, 130.0, 130.0]
        + [115.0, 110.0, 110.0, 110.0, 110.0]
    )
    n = len(spots)
    dates = _make_dates(n)
    spot_map = dict(zip(dates, spots))
    # 股息率恒定 100（日收益 0）；IC 双池恒定每日 +1%
    div_map = {d: 100.0 for d in dates}
    dual_map = {d: 100.0 * (1.01 ** i) for i, d in enumerate(dates)}
    disc_map = {d: 10.0 for d in dates}

    sim = rs.simulate_regime_switch(
        dates, spot_map, div_map, dual_map,
        ic_ann_disc_map=disc_map,
        switch_friction=0.005,
        pct_win=30, ma_win=5, basis_med_win=3, min_warmup=15,
        enter_pct=0.25, enter_basis_ann=8.0, extreme_pct=0.10,
        exit_arm_pct=0.65, min_hold_days=5, cooldown_days=10,
    )
    evs = sim["events"]
    assert len(evs) == 2, f"expected 1 enter + 1 exit, got {evs}"
    # 信号 20 -> T+1 执行 21
    assert evs[0]["signal_date"] == dates[20] and evs[0]["exec_date"] == dates[21]
    assert evs[0]["to"] == "IC_DUAL"
    # 入场执行日 21 当日赚的仍是旧态（div=0%），收盘扣 0.50% 摩擦
    assert abs(sim["rot_nav"][21] - 99.5) < 1e-9, f"T+1 enter friction wrong: {sim['rot_nav'][21]}"
    # 执行次日 22 才开始赚 IC 双池 +1%
    assert abs(sim["rot_nav"][22] - 99.5 * 1.01) < 1e-9, f"T+2 new regime ret wrong: {sim['rot_nav'][22]}"
    # 出场信号必在第 31 天（跌破 MA5），T+1 执行在第 32 天
    assert evs[1]["signal_date"] == dates[31] and evs[1]["exec_date"] == dates[32]
    assert evs[1]["to"] == "DIVIDEND"
    # 核验逐轮超额表与现实放行门
    assert len(sim["cycles"]) == 1
    assert sim["cycles"][0]["net_excess"] > 0 and sim["reality_gate"]["wins"] == 1
    print("  [PASS] UNIT-REGIME-EXIT-MA60-AND-T1-FRICTION")


def test_cooldown_hysteresis():
    """验证退出后 60 日冷却期杜绝低位反复抽风。"""
    n = 80
    dates = _make_dates(n)
    # 前 20 天高位，第 20 天暴跌进场，第 26 天暴涨过 65%，第 27 天破 MA 退出；第 28~40 天再次暴跌，但在冷却期内不得再次入场
    spots = (
        [100.0 + i for i in range(20)]
        + [70.0, 75.0, 85.0, 95.0, 110.0, 125.0, 130.0, 90.0]
        + [60.0 - 0.1 * k for k in range(52)]
    )
    spot_map = dict(zip(dates, spots))
    _, evs = rs.compute_regime_signals(
        spot_map, dates, ic_ann_disc_map={d: 12.0 for d in dates},
        pct_win=40, ma_win=3, basis_med_win=3, min_warmup=15,
        enter_pct=0.25, enter_basis_ann=8.0, extreme_pct=0.10,
        exit_arm_pct=0.65, min_hold_days=5, cooldown_days=20,
    )
    # 退出在 idx=27，冷却 20 天 -> 最早 idx=47 才允许再次进场
    assert len(evs) == 3, f"expected enter, exit, re-enter after cooldown, got {evs}"
    assert evs[2]["signal_idx"] - evs[1]["signal_idx"] >= 20
    print("  [PASS] UNIT-REGIME-COOLDOWN-HYSTERESIS")


def test_zero_lookahead():
    """验证严格零未来函数：篡改 t 日之后的现货与贴水，<= t 日的信号与净值逐位一致。"""
    n = 60
    dates = _make_dates(n)
    spots_a = [100.0 + (i % 15) for i in range(25)] + [70.0] * 10 + [120.0] * 25
    spots_b = spots_a[:35] + [9999.0, 1.0, 8888.0, 2.0] + [50.0] * 21
    div_map = {d: 100.0 * (1.001 ** i) for i, d in enumerate(dates)}
    dual_map = {d: 100.0 * (1.002 ** i) for i, d in enumerate(dates)}
    disc_a = {d: 10.0 for d in dates}
    disc_b = {d: (10.0 if i < 35 else -50.0) for i, d in enumerate(dates)}

    kw = dict(pct_win=30, ma_win=5, basis_med_win=3, min_warmup=15,
              enter_pct=0.25, enter_basis_ann=8.0, extreme_pct=0.10,
              exit_arm_pct=0.65, min_hold_days=5, cooldown_days=10)
    sa = rs.simulate_regime_switch(dates, dict(zip(dates, spots_a)), div_map, dual_map, ic_ann_disc_map=disc_a, **kw)
    sb = rs.simulate_regime_switch(dates, dict(zip(dates, spots_b)), div_map, dual_map, ic_ann_disc_map=disc_b, **kw)
    for idx in range(35):
        assert sa["regime_path"][idx] == sb["regime_path"][idx], f"regime lookahead at {idx}"
        assert abs(sa["rot_nav"][idx] - sb["rot_nav"][idx]) < 1e-12, f"nav lookahead at {idx}"
    print("  [PASS] UNIT-REGIME-ZERO-LOOKAHEAD")


def test_render_and_server_registration():
    """验证渲染输出包含现实放行门、逐轮净超额表及 server.py 路由注册。"""
    assert "/regime" in server._PAGE_NAMES and server._PAGE_NAMES["/regime"] == "低谷轮动"
    assert "/regime" in server._PAGE_SLUGS and 'data-page="/regime"' in server._NAV_CSS

    dates = _make_dates(45)
    spots = [100.0 + i for i in range(20)] + [70.0] * 10 + [130.0] * 10 + [100.0] * 5
    div_map = {d: 100.0 + i * 0.1 for i, d in enumerate(dates)}
    dual_map = {d: 100.0 + i * 0.4 for i, d in enumerate(dates)}
    sim = rs.simulate_regime_switch(
        dates, dict(zip(dates, spots)), div_map, dual_map,
        ic_ann_disc_map={d: 10.0 for d in dates},
        pct_win=30, ma_win=5, basis_med_win=3, min_warmup=15,
        enter_pct=0.25, enter_basis_ann=8.0, extreme_pct=0.10,
        exit_arm_pct=0.65, min_hold_days=5, cooldown_days=10,
    )
    sim["ready"] = True
    sim["perm_nav"] = [100.0 + i * 0.2 for i in range(len(dates))]
    sim["perm_stats"] = rs.nav_stats(sim["perm_nav"], dates, rf=rs.RF)
    sim["dual_meta"] = {"max_risk_deg": 62.7, "l1_draws": 7, "recycles": 10, "liquidated": False, "stale_pos_days": 0}
    html = rs.render_block(sim)
    assert "rsCanvas" in html and "rsData" in html and "现实放行门" in html and "逐轮进攻窗口净超额核验" in html
    print("  [PASS] UNIT-REGIME-RENDER-AND-SERVER")


if __name__ == "__main__":
    print("=== 低谷轮动策略（A2+E3a 红蓝对抗升级版）第一性原理单元测试 ===")
    test_entry_basis_median_and_extreme()
    test_exit_ma60_t1_friction_and_reality_gate()
    test_cooldown_hysteresis()
    test_zero_lookahead()
    test_render_and_server_registration()
    print("=== 闸门结论 === PASS")
