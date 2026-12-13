#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""永久低谷轮动策略（perm_regime_core）离线第一性原理单元测试闸门。"""
import datetime
import os
import sys

PROJ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJ not in sys.path:
    sys.path.insert(0, PROJ)

import perm_regime_core as prc
import regime_switch_core as rs
import server


def _make_dates(n, start=datetime.date(2020, 1, 2)):
    return [(start + datetime.timedelta(days=i)).isoformat() for i in range(n)]


def test_t1_execution_and_020_friction():
    """验证永久低谷轮动严格 T+1 执行、0.20% 低切仓摩擦与相对永久组合净超额计算。"""
    spots = (
        [100.0 + i for i in range(20)]
        + [80.0]
        + [85.0, 92.0, 100.0, 108.0, 116.0, 122.0, 126.0, 129.0, 130.0, 130.0]
        + [115.0, 110.0, 110.0, 110.0, 110.0]
    )
    n = len(spots)
    dates = _make_dates(n)
    spot_map = dict(zip(dates, spots))
    # 永久组合恒定 100（日收益 0）；IC 双池恒定每日 +1%
    perm_map = {d: 100.0 for d in dates}
    dual_map = {d: 100.0 * (1.01 ** i) for i, d in enumerate(dates)}
    disc_map = {d: 10.0 for d in dates}

    sim = prc.simulate_perm_regime(
        dates, spot_map, perm_map, dual_map,
        ic_ann_disc_map=disc_map,
        switch_friction=prc.SWITCH_FRICTION,
        pct_win=30, ma_win=5, basis_med_win=3, min_warmup=15,
        enter_pct=0.25, enter_basis_ann=8.0, extreme_pct=0.10,
        exit_arm_pct=0.65, min_hold_days=5, cooldown_days=10,
    )
    assert abs(prc.SWITCH_FRICTION - 0.0020) < 1e-12
    evs = sim["events"]
    assert len(evs) == 2, f"expected 1 enter + 1 exit, got {evs}"
    assert evs[0]["signal_date"] == dates[20] and evs[0]["exec_date"] == dates[21]
    assert evs[0]["to"] == "IC_DUAL"
    # T+1 执行日 21 赚旧态（永久 0%），收盘扣 0.20% 切仓摩擦
    assert abs(sim["rot_nav"][21] - 99.8) < 1e-9, f"T+1 enter 0.20% friction wrong: {sim['rot_nav'][21]}"
    # 执行次日 22 才开始赚 IC 双池 +1%
    assert abs(sim["rot_nav"][22] - 99.8 * 1.01) < 1e-9, f"T+2 new regime ret wrong: {sim['rot_nav'][22]}"
    assert evs[1]["signal_date"] == dates[31] and evs[1]["exec_date"] == dates[32]
    assert len(sim["cycles"]) == 1
    assert sim["cycles"][0]["perm_ret"] == sim["cycles"][0]["div_ret"]
    assert sim["cycles"][0]["net_excess"] > 0 and sim["reality_gate"]["wins"] == 1
    print("  [PASS] UNIT-PERM-REGIME-T1-AND-020-FRICTION")


def test_signal_parity_with_regime_switch():
    """验证永久低谷轮动与 /regime 使用严格一致的信号序列与切换时点。"""
    n = 65
    dates = _make_dates(n)
    spots = (
        [100.0 + i for i in range(20)]
        + [72.0, 76.0, 82.0, 90.0, 102.0, 118.0, 132.0, 135.0, 105.0]
        + [105.0] * 36
    )
    spot_map = dict(zip(dates, spots))
    base_map = {d: 100.0 * (1.0005 ** i) for i, d in enumerate(dates)}
    dual_map = {d: 100.0 * (1.002 ** i) for i, d in enumerate(dates)}
    disc_map = {d: 11.0 for d in dates}
    kw = dict(pct_win=30, ma_win=5, basis_med_win=3, min_warmup=15,
              enter_pct=0.25, enter_basis_ann=8.0, extreme_pct=0.10,
              exit_arm_pct=0.65, min_hold_days=5, cooldown_days=10)
    s_div = rs.simulate_regime_switch(dates, spot_map, base_map, dual_map, ic_ann_disc_map=disc_map, **kw)
    s_prm = prc.simulate_perm_regime(dates, spot_map, base_map, dual_map, ic_ann_disc_map=disc_map, **kw)
    assert s_div["regime_path"] == s_prm["regime_path"]
    assert [(e["signal_date"], e["exec_date"], e["to"]) for e in s_div["events"]] == \
           [(e["signal_date"], e["exec_date"], e["to"]) for e in s_prm["events"]]
    # 同收益序列下，0.20% 摩擦终点净值严格高于 0.50% 摩擦
    if s_div["events"]:
        assert s_prm["rot_nav"][-1] > s_div["rot_nav"][-1]
    print("  [PASS] UNIT-PERM-REGIME-SIGNAL-PARITY")


def test_zero_lookahead():
    """验证严格零未来函数：篡改 t 日之后的现货与贴水，<= t 日的信号与净值逐位一致。"""
    n = 60
    dates = _make_dates(n)
    spots_a = [100.0 + (i % 15) for i in range(25)] + [70.0] * 10 + [120.0] * 25
    spots_b = spots_a[:35] + [9999.0, 1.0, 8888.0, 2.0] + [50.0] * 21
    perm_map = {d: 100.0 * (1.0008 ** i) for i, d in enumerate(dates)}
    dual_map = {d: 100.0 * (1.002 ** i) for i, d in enumerate(dates)}
    disc_a = {d: 10.0 for d in dates}
    disc_b = {d: (10.0 if i < 35 else -50.0) for i, d in enumerate(dates)}

    kw = dict(pct_win=30, ma_win=5, basis_med_win=3, min_warmup=15,
              enter_pct=0.25, enter_basis_ann=8.0, extreme_pct=0.10,
              exit_arm_pct=0.65, min_hold_days=5, cooldown_days=10)
    sa = prc.simulate_perm_regime(dates, dict(zip(dates, spots_a)), perm_map, dual_map, ic_ann_disc_map=disc_a, **kw)
    sb = prc.simulate_perm_regime(dates, dict(zip(dates, spots_b)), perm_map, dual_map, ic_ann_disc_map=disc_b, **kw)
    for idx in range(35):
        assert sa["regime_path"][idx] == sb["regime_path"][idx], f"regime lookahead at {idx}"
        assert abs(sa["rot_nav"][idx] - sb["rot_nav"][idx]) < 1e-12, f"nav lookahead at {idx}"
    print("  [PASS] UNIT-PERM-REGIME-ZERO-LOOKAHEAD")


def test_no_dividend_dependency():
    """验证 perm_regime_core 不依赖 dividend_core，可独立冷启动。"""
    src_path = os.path.join(PROJ, "perm_regime_core.py")
    with open(src_path, "r", encoding="utf-8") as f:
        code = f.read()
    assert "import dividend_core" not in code, "perm_regime_core must not import dividend_core"
    print("  [PASS] UNIT-PERM-REGIME-NO-DIVIDEND-DEP")


def test_render_and_server_registration():
    """验证渲染输出包含现实放行门、永久组合基准文案及 server.py 路由注册。"""
    assert "/perm-regime" in server._PAGE_NAMES and server._PAGE_NAMES["/perm-regime"] == "永久低谷"
    assert "/perm-regime" in server._PAGE_SLUGS and 'data-page="/perm-regime"' in server._NAV_CSS

    dates = _make_dates(45)
    spots = [100.0 + i for i in range(20)] + [70.0] * 10 + [130.0] * 10 + [100.0] * 5
    perm_map = {d: 100.0 + i * 0.1 for i, d in enumerate(dates)}
    dual_map = {d: 100.0 + i * 0.4 for i, d in enumerate(dates)}
    sim = prc.simulate_perm_regime(
        dates, dict(zip(dates, spots)), perm_map, dual_map,
        ic_ann_disc_map={d: 10.0 for d in dates},
        pct_win=30, ma_win=5, basis_med_win=3, min_warmup=15,
        enter_pct=0.25, enter_basis_ann=8.0, extreme_pct=0.10,
        exit_arm_pct=0.65, min_hold_days=5, cooldown_days=10,
    )
    sim["ready"] = True
    sim["spot_nav"] = [spots[i] / spots[0] * 100.0 for i in range(len(dates))]
    sim["spot_stats"] = prc.nav_stats(sim["spot_nav"], dates, rf=prc.RF)
    sim["dual_meta"] = {"max_risk_deg": 62.7, "l1_draws": 7, "recycles": 10, "liquidated": False, "stale_pos_days": 0}
    html = prc.render_block(sim)
    assert "rsCanvas" in html and "rsData" in html and "现实放行门" in html
    assert "永久低谷轮动策略" in html and "相对纯永久投资组合年化净超额" in html
    assert "常态防守态 · 永久投资组合" in html and "股息率D8" not in html
    print("  [PASS] UNIT-PERM-REGIME-RENDER-AND-SERVER")


if __name__ == "__main__":
    print("=== 永久低谷轮动策略（永久投资组合 ⇄ 滚 IC+永久双池）第一性原理单元测试 ===")
    test_t1_execution_and_020_friction()
    test_signal_parity_with_regime_switch()
    test_zero_lookahead()
    test_no_dividend_dependency()
    test_render_and_server_registration()
    print("=== 闸门结论 === PASS")
