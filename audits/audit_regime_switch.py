#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""「股息增强」策略（regime_switch_core）离线第一性原理单元测试闸门。"""
import datetime
import os
import sys

PROJ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJ not in sys.path:
    sys.path.insert(0, PROJ)

import dual_pool_core as dpc
import futures_engine as fe
import regime_switch_core as rs
import server


def _make_dates(n, start=datetime.date(2020, 1, 2)):
    return [(start + datetime.timedelta(days=i)).isoformat() for i in range(n)]


def test_entry_basis_median_and_extreme():
    """验证 3 日贴水中位数过滤单日毛刺 + 5Y<=25%&中位>=8% 入场 + 5Y<=10% 极端深坑兜底。"""
    n = 40
    dates = _make_dates(n)
    spots = [100.0 + i for i in range(20)] + [102.5, 102.5, 101.5, 101.5] + [115.0] * 16
    spot_map = dict(zip(dates, spots))

    disc_spike = {d: 2.0 for d in dates}
    disc_spike[dates[22]] = 15.0
    _, ev_spike = rs.compute_regime_signals(
        spot_map, dates, ic_ann_disc_map=disc_spike,
        pct_win=30, ma_win=5, basis_med_win=3, min_warmup=15,
        enter_pct=0.25, enter_basis_ann=8.0, extreme_pct=0.10,
        exit_arm_pct=0.65, min_hold_days=5, cooldown_days=10,
    )
    assert len(ev_spike) == 0, f"single-day basis spike should be filtered: {ev_spike}"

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
    spots = (
        [100.0 + i for i in range(20)]
        + [80.0]
        + [85.0, 92.0, 100.0, 108.0, 116.0, 122.0, 126.0, 129.0, 130.0, 130.0]
        + [115.0, 110.0, 110.0, 110.0, 110.0]
    )
    n = len(spots)
    dates = _make_dates(n)
    spot_map = dict(zip(dates, spots))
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
    assert evs[0]["signal_date"] == dates[20] and evs[0]["exec_date"] == dates[21]
    assert evs[0]["to"] == "IC_DUAL"
    assert abs(sim["rot_nav"][21] - 99.5) < 1e-9, f"T+1 enter friction wrong: {sim['rot_nav'][21]}"
    assert abs(sim["rot_nav"][22] - 99.5 * 1.01) < 1e-9, f"T+2 new regime ret wrong: {sim['rot_nav'][22]}"
    assert evs[1]["signal_date"] == dates[31] and evs[1]["exec_date"] == dates[32]
    assert evs[1]["to"] == "DIVIDEND"
    assert len(sim["cycles"]) == 1
    assert sim["cycles"][0]["net_excess"] > 0 and sim["reality_gate"]["wins"] == 1
    print("  [PASS] UNIT-REGIME-EXIT-MA60-AND-T1-FRICTION")


def test_cooldown_hysteresis():
    """验证退出后冷却期杜绝低位反复抽风。"""
    n = 80
    dates = _make_dates(n)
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


def test_two_stage_2x_and_split_friction():
    """验证股息增强 1.7× 两档对照引擎：连续 5 日 >MA60 升档、0.50%/0.20% 区分摩擦与 E3a 最高优先级退出。"""
    spots = (
        [100.0 + i for i in range(20)]
        + [80.0]
        + [90.0, 95.0, 102.0, 108.0, 112.0, 116.0, 120.0, 124.0]
        + [128.0, 132.0, 136.0, 138.0]
        + [105.0, 105.0, 105.0]
    )
    dates = _make_dates(len(spots))
    spot_map = dict(zip(dates, spots))
    div_map = {d: 100.0 for d in dates}
    disc_map = {d: 10.0 for d in dates}

    sim2 = rs.simulate_dividend_enhance_2x(
        dates, spot_map, div_map, ic_ann_disc_map=disc_map,
        lev_stage2=2.0, ma_confirm_days=5,
        def_switch_friction=0.0050, stage_switch_friction=0.0020,
        pct_win=30, ma_win=5, basis_med_win=3, min_warmup=15,
        enter_pct=0.25, enter_basis_ann=8.0, extreme_pct=0.10,
        exit_arm_pct=0.65, min_hold_days=5, cooldown_days=10,
    )
    evs = sim2["events"]
    tos = [e["to"] for e in evs]
    assert tos == ["IC_1X", "IC_HIGH", "DIVIDEND"], f"unexpected 2x transitions: {evs}"
    assert abs(sim2["rot_nav"][evs[0]["exec_idx"]] - 99.5) < 1e-6
    assert len(sim2["cycles"]) == 1 and sim2["cycles"][0]["reached_high"] is True
    print("  [PASS] UNIT-REGIME-TWO-STAGE-2X-AND-SPLIT-FRICTION")


def test_ext_spot_fail_closed():
    """验证 2014-07 扩展现货拉取失败或缺失锚点时严格 fail-closed，且渲染不静默误报真 5 年窗口。"""
    orig_load = rs.rfc._load_cache
    orig_perm = rs.pc.compute
    orig_rjson = rs.pc.read_json
    orig_div = rs.dvc.compute
    orig_fetch_idx = rs.fe.fetch_index

    dates = _make_dates(300, datetime.date(2019, 7, 1))
    fut = {"IC2009": {d: 5000.0 for d in dates}}
    spot = {d: 5000.0 for d in dates}
    pnav = {c: {d: 1.0 for d in dates} for c in dpc.PERM_CODES}
    try:
        rs.rfc._load_cache = lambda: {"IC": {"fut": fut, "spot": spot}}
        rs.pc.compute = lambda: {"dates": dates, "values": [100.0] * len(dates)}
        rs.pc.read_json = lambda _p: {"navs": pnav}
        rs.dvc.compute = lambda: {"dates": dates, "values": [100.0] * len(dates)}

        rs.fe.fetch_index = lambda _idx, _beg: (_ for _ in ()).throw(RuntimeError("network down"))
        assert rs._compute_uncached() is None, "ext_spot exception must fail-closed"

        rs.fe.fetch_index = lambda _idx, _beg: {"2019-07-01": 5000.0}
        assert rs._compute_uncached() is None, "ext_spot missing 2014 anchor must fail-closed"
    finally:
        rs.rfc._load_cache = orig_load
        rs.pc.compute = orig_perm
        rs.pc.read_json = orig_rjson
        rs.dvc.compute = orig_div
        rs.fe.fetch_index = orig_fetch_idx

    d45 = _make_dates(45)
    s45 = [100.0 + i for i in range(20)] + [70.0] * 10 + [130.0] * 10 + [100.0] * 5
    sim = rs.simulate_regime_switch(
        d45, dict(zip(d45, s45)), {d: 100.0 + i * 0.1 for i, d in enumerate(d45)},
        {d: 100.0 + i * 0.4 for i, d in enumerate(d45)},
        ic_ann_disc_map={d: 10.0 for d in d45},
        pct_win=30, ma_win=5, basis_med_win=3, min_warmup=15,
        enter_pct=0.25, enter_basis_ann=8.0, extreme_pct=0.10,
        exit_arm_pct=0.65, min_hold_days=5, cooldown_days=10,
    )
    sim["ready"] = True
    sim["ext_spot_ready"] = False
    sim["perm_nav"] = [100.0 + i * 0.2 for i in range(len(d45))]
    sim["perm_stats"] = rs.nav_stats(sim["perm_nav"], d45, rf=rs.RF)
    sim["dual_meta"] = {"max_risk_deg": 55.0, "l1_draws": 1, "recycles": 0, "liquidated": False, "stale_pos_days": 0}
    html = rs.render_block(sim)
    assert "扩展历史回退提示" in html and "5Y 分位已扩展至 2014-07 起真 5 年窗口" not in html
    print("  [PASS] UNIT-REGIME-EXT-SPOT-FAIL-CLOSED")


def test_dual_pool_term_slope_roll():
    """验证 dual_pool_core 接入 term_slope 换月内核：提前 3 日换月、零滞留、零未来函数。"""
    dates = _make_dates(25, datetime.date(2024, 1, 2))
    spot = {d: 5200.0 for d in dates}
    fut = {
        "IC2401": {d: 5180.0 for d in dates if d <= "2024-01-19"},
        "IC2402": {d: 5140.0 for d in dates},
    }
    meta = fe.build_meta("IC", fut)
    pnav = {c: {d: 1.0 for d in dates} for c in dpc.PERM_CODES}
    r = dpc.simulate_dual_pool(
        "IC", fut, spot, meta, pnav, dates, {}, {}, {},
        capital_ratio=1.0, use_bridge=False, dynamic_target=True, use_iv_linkage=False,
        perm_weights=rs.OFFENSE_PERM_WEIGHTS, roll_mode="term_slope",
    )
    assert r is not None and not r["liquidated"] and r["stale_pos_days"] == 0
    assert r["n_rolls"] >= 1, f"expected term_slope roll before expiry, got {r}"
    print("  [PASS] UNIT-DUAL-POOL-TERM-SLOPE-ROLL")


def test_render_and_server_registration():
    """验证渲染输出包含双现实放行门、逐轮净超额表及 server.py 路由更名为「股息增强」。"""
    assert "/regime" in server._PAGE_NAMES and server._PAGE_NAMES["/regime"] == "红利增强"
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
    sim["ext_spot_ready"] = True
    sim["perm_nav"] = [100.0 + i * 0.2 for i in range(len(dates))]
    sim["perm_stats"] = rs.nav_stats(sim["perm_nav"], dates, rf=rs.RF)
    sim["dual_meta"] = {"max_risk_deg": 56.8, "l1_draws": 2, "recycles": 4, "liquidated": False, "stale_pos_days": 0}
    html = rs.render_block(sim)
    assert "红利增强" in html and "rsCanvas" in html and "rsData" in html
    assert "现实放行门" in html and "逐轮进攻窗口净超额核验" in html
    print("  [PASS] UNIT-REGIME-RENDER-AND-SERVER")




def test_17x_panic_guard_and_first_lot_tolerance():
    """验证股息增强两档升级至 1.7× + 急跌阀门（偏离MA200>=+30%破MA20降档）+ 0→1 首手容差 <=1.5×。"""
    assert rs.STAGE2_LEV == 1.7, f"expected STAGE2_LEV=1.7, got {rs.STAGE2_LEV}"
    assert rs.FIRST_LOT_MAX_LEV == 1.5, f"expected FIRST_LOT_MAX_LEV=1.5, got {rs.FIRST_LOT_MAX_LEV}"

    # 1) 验证首手容差：70万遇 100万/手（1.43×<=1.5×）开1手，60万（1.67×>1.5×）守0手
    dates = _make_dates(45)
    spots = [6000.0] * 20 + [5000.0] * 10 + [5500.0] * 15
    spot_map = dict(zip(dates, spots))
    div_map = {d: 100.0 for d in dates}
    kw = dict(
        ic_ann_disc_map={d: 10.0 for d in dates}, pct_win=30, ma_win=5, basis_med_win=3,
        min_warmup=15, enter_pct=0.25, enter_basis_ann=8.0, extreme_pct=0.10,
        exit_arm_pct=0.65, min_hold_days=5, cooldown_days=10, ma_confirm_days=5,
        lev_stage2=1.7, integer_lots=True, ic_mult=200.0,
    )
    def _dummy_leg(d0, d1, lev, open_fee_scale=1.0):
        sub = [d for d in dates if d0 <= d <= d1]
        return {"nav": [100.0] * len(sub), "max_risk_deg": 40.0, "l1_draws": 0, "min_perm_ratio": 50.0, "liquidated": False}

    r70 = rs.simulate_dividend_enhance_2x(dates, spot_map, div_map, leg_runner=_dummy_leg, account_capital=700_000.0, first_lot_max_lev=1.5, **kw)
    r60 = rs.simulate_dividend_enhance_2x(dates, spot_map, div_map, leg_runner=_dummy_leg, account_capital=600_000.0, first_lot_max_lev=1.5, **kw)
    s70 = [s for s in r70["seg_meta"] if s["state"] == "IC_1X"]
    s60 = [s for s in r60["seg_meta"] if s["state"] == "IC_1X"]
    assert s70 and s70[0]["lots"] == 1, f"regime 70W (1.43x <= 1.5x) should open 1 lot, got {s70}"
    assert s60 and s60[0]["lots"] == 0, f"regime 60W (1.67x > 1.5x) should stay 0 lots, got {s60}"

    # 2) 验证急跌阀门：疯狂拉升使偏离 MA200 >= +30% 武装后，单日破 MA20 即刻从 IC_HIGH 降回 IC_1X
    dates2 = _make_dates(90)
    # 0..24: 100, 25..34: 70 (触发低谷进场 IC_1X), 35..44: 110 (连5日>MA60 升至 IC_HIGH),
    # 45..64: 150 (大幅偏离 MA200 >= +30% 武装急跌阀), 65..89: 135 (跌破 MA20 但仍在 MA60 上方)
    # 0..24: 100, 25..34: 70 (进场 IC_1X), 35..44: 110 (连5日>MA30 升至 IC_HIGH),
    # 45..54: 160 (拉升使偏离MA200>=+30% 武装急跌阀, 此时 MA30~125, MA5=160),
    # 55..89: 145 (跌破 MA5=160 但仍在 MA30~125 上方 -> 精准触发急跌阀门降回 IC_1X)
    sp2 = [100.0] * 25 + [70.0] * 10 + [110.0] * 10 + [160.0] * 10 + [145.0] * 35
    sm2 = dict(zip(dates2, sp2))
    dm2 = {d: 100.0 for d in dates2}
    r_pg = rs.simulate_dividend_enhance_2x(
        dates2, sm2, dm2,
        ic_ann_disc_map={d: 10.0 for d in dates2},
        pct_win=60, ma_win=30, basis_med_win=3, min_warmup=15,
        enter_pct=0.25, enter_basis_ann=8.0, extreme_pct=0.10,
        exit_arm_pct=0.65, min_hold_days=5, cooldown_days=10, ma_confirm_days=5,
        lev_stage2=1.7, panic_guard=True, panic_ma_win=5, ma200_win=60,
    )
    assert r_pg["panic_triggers"] >= 1, f"expected panic_guard to trigger >=1, got {r_pg['events']}"
    assert any("急跌阀门" in ev["reason"] for ev in r_pg["events"])
    print("  [PASS] UNIT-REGIME-17X-PANIC-GUARD-AND-FIRST-LOT")


def test_reality_gate_mdd_and_liq_falsification():
    """验证 1.0× 主线与 1.7× 两档现实放行门均强制校验 MDD >= -35% 与零强平。"""
    dates = _make_dates(90)
    sp = [100.0] * 25 + [70.0] * 15 + [110.0] * 50
    spot_map = dict(zip(dates, sp))
    div_map = {d: 100.0 for d in dates}
    kw1 = dict(
        ic_ann_disc_map={d: 10.0 for d in dates},
        pct_win=40, ma_win=5, basis_med_win=3, min_warmup=15,
        enter_pct=0.25, enter_basis_ann=8.0, extreme_pct=0.10,
        exit_arm_pct=0.95, min_hold_days=5, cooldown_days=5,
    )
    # 1) 1.0× 主线：构造腿内 -42% 回撤 -> 必须触发 mdd_ok=False 且 reality_gate.pass=False
    def _deep_dd_leg_1x(d0, d1):
        sub = [d for d in dates if d0 <= d <= d1]
        nav = [100.0]
        for k in range(1, len(sub)):
            nav.append(58.0 if k == 2 else (130.0 if k >= 5 else 100.0))
        return {"nav": nav, "stats": {"mdd": -42.0}, "l1_draws": 0, "max_risk_deg": 40.0, "liquidated": False}

    r1_mdd = rs.simulate_regime_switch(dates, spot_map, div_map, {d: 100.0 for d in dates},
                                       dual_leg_runner=_deep_dd_leg_1x, **kw1)
    assert r1_mdd["reality_gate"]["mdd"] < -35.0
    assert r1_mdd["reality_gate"]["mdd_ok"] is False
    assert r1_mdd["reality_gate"]["pass"] is False, f"1.0x MDD<-35% must fail gate: {r1_mdd['reality_gate']}"

    # 2) 1.0× 主线：腿内强平 liquidated=True -> 必须触发 any_liq=True 且 pass=False
    def _liq_leg_1x(d0, d1):
        sub = [d for d in dates if d0 <= d <= d1]
        nav = [100.0 + k * 0.5 for k in range(len(sub))]
        return {"nav": nav, "stats": {"mdd": -5.0}, "l1_draws": 0, "max_risk_deg": 99.0, "liquidated": True}

    r1_liq = rs.simulate_regime_switch(dates, spot_map, div_map, {d: 100.0 for d in dates},
                                       dual_leg_runner=_liq_leg_1x, **kw1)
    assert r1_liq["reality_gate"]["any_liq"] is True
    assert r1_liq["reality_gate"]["pass"] is False, f"1.0x liquidated must fail gate: {r1_liq['reality_gate']}"

    # 3) 1.7× 两档：构造腿内 -42% 回撤 -> 必须触发 mdd_ok=False 且 pass=False
    def _deep_dd_leg_2x(d0, d1, lev, open_fee_scale=1.0):
        sub = [d for d in dates if d0 <= d <= d1]
        nav = [100.0]
        for k in range(1, len(sub)):
            nav.append(58.0 if k == 2 else (140.0 if k >= 5 else 100.0))
        return {"nav": nav, "max_risk_deg": 45.0, "l1_draws": 0, "min_perm_ratio": 50.0, "liquidated": False}

    r2_mdd = rs.simulate_dividend_enhance_2x(
        dates, spot_map, div_map, leg_runner=_deep_dd_leg_2x, ma_confirm_days=5, **kw1
    )
    assert r2_mdd["reality_gate"]["mdd"] < -35.0
    assert r2_mdd["reality_gate"]["mdd_ok"] is False
    assert r2_mdd["reality_gate"]["pass"] is False, f"1.7x MDD<-35% must fail gate: {r2_mdd['reality_gate']}"
    print("  [PASS] UNIT-REGIME-REALITY-GATE-MDD-AND-LIQ")


def run_real_cache_e2e_audit():
    """真实缓存存在时执行端到端 real leg_runner 核验 + 截断因果零前视检验（兼容 DATA_DIR）。"""
    import os
    import datetime as _dt
    import roll_futures_core as rfc
    import dividend_data as dd
    import dividend_core as dc
    import permanent_core as pc
    import futures_engine as fe
    import dual_pool_core as dpc

    has_div = os.path.exists(dd.CACHE_PATH) or os.path.exists(dd.CACHE_PATH + ".xz")
    if not (os.path.exists(rfc.CACHE_FILE) and has_div):
        print("  [SKIP_NO_DATA] REAL-CACHE-E2E-REGIME (缺少 {} 或 {})".format(rfc.CACHE_FILE, dd.CACHE_PATH))
        return False
    res = rs.compute()
    if not res or not res.get("ready") or not res.get("dates") or not res.get("rot_nav"):
        print("  [SKIP_NO_DATA] REAL-CACHE-E2E-REGIME (股息或期货底层缓存未就绪)")
        return False
    rg1 = res["reality_gate"]
    rg2 = res["ref2x_reality_gate"]
    assert "mdd_ok" in rg1 and "any_liq" in rg1, f"1.0x gate 缺字段: {rg1}"
    assert "mdd_ok" in rg2 and "any_liq" in rg2, f"1.7x gate 缺字段: {rg2}"
    assert rg1["mdd_ok"] == (res["rot_stats"]["mdd"] >= rs.GATE_MAX_MDD)
    assert rg2["mdd_ok"] == (res["ref2x_stats"]["mdd"] >= rs.GATE_MAX_MDD)

    # 深度截断因果检验：剔除所有 > cut_date 的底层字典键，绝不静默跳过
    dates = res["dates"]
    cut = min(1000, len(dates) // 2)
    assert cut >= 300, f"regime 样本过短无法执行截断审计: n={len(dates)}, cut={cut}"
    cut_date = dates[cut - 1]
    div = dc.compute()
    perm_navs = pc._fetch_all()
    roll_cache = rfc._load_cache() or {}
    ic_data = (roll_cache.get("IC") or {}) if (roll_cache.get("IC") or {}).get("fut") else fe.fetch_product("IC")
    ext_spot = roll_cache.get("ic_spot_ext_5y") or fe.fetch_index(fe.SPECS["IC"]["index"], rs.EXT_SPOT_START)
    assert div and perm_navs and ic_data and ext_spot, "regime 截断审计底层数据缺失，禁止静默通过"

    fut_cut = {
        c: {dt: bar for dt, bar in rows.items() if dt <= cut_date}
        for c, rows in ic_data["fut"].items()
    }
    fut_cut = {c: rows for c, rows in fut_cut.items() if rows}
    spot_cut = {dt: v for dt, v in ic_data["spot"].items() if dt <= cut_date}
    perm_navs_cut = {
        c: {dt: v for dt, v in mp.items() if dt <= cut_date}
        for c, mp in perm_navs.items()
    }
    ext_spot_cut = {dt: v for dt, v in ext_spot.items() if dt <= cut_date}
    div_map_cut = {dt: v for dt, v in zip(div["dates"], div["values"]) if dt <= cut_date}

    meta = fe.build_meta("IC", fut_cut)
    cut_dates = dates[:cut]
    near, far, _, qmap = fe.gap_signals(fut_cut, spot_cut, meta, cut_dates, fe.WINDOW)
    ic_disc = {}
    for d in cut_dates:
        fc = far.get(d) or near.get(d)
        fp = fe._close_of(fut_cut.get(fc, {}).get(d)) if fc else None
        sp = spot_cut.get(d)
        dl = (meta[fc] - _dt.date.fromisoformat(d)).days if fc in meta else 0
        if fp and sp and dl > 0:
            ic_disc[d] = fe.ann_discount(sp, fp, dl)
    dual_res = dpc.simulate_dual_pool(
        "IC", fut_cut, spot_cut, meta, perm_navs_cut, cut_dates, near, far, qmap,
        capital_ratio=1.0, use_bridge=False, dynamic_target=True, use_iv_linkage=False,
        perm_weights=rs.OFFENSE_PERM_WEIGHTS, roll_mode="term_slope",
    )
    dual_map = dict(zip(cut_dates, dual_res["nav"]))

    def _cut_leg(d0, d1, lev=1.0, open_fee_scale=1.0):
        sub_d = [d for d in cut_dates if d0 <= d <= d1]
        if len(sub_d) < 2:
            return None
        return dpc.simulate_dual_pool(
            "IC", fut_cut, spot_cut, meta, perm_navs_cut, sub_d, near, far, qmap,
            capital_ratio=1.0 / float(lev), use_bridge=False, dynamic_target=True,
            use_iv_linkage=False, perm_weights=rs.OFFENSE_PERM_WEIGHTS,
            roll_mode="term_slope", open_fee_scale=open_fee_scale,
        )

    cut_1x = rs.simulate_regime_switch(
        cut_dates, spot_cut, div_map_cut, dual_map, ic_ann_disc_map=ic_disc,
        switch_friction=rs.SWITCH_FRICTION,
        dual_leg_runner=lambda s, e: _cut_leg(s, e, 1.0),
        ext_spot_map=ext_spot_cut,
    )
    cut_2x = rs.simulate_dividend_enhance_2x(
        cut_dates, spot_cut, div_map_cut, ic_ann_disc_map=ic_disc, ext_spot_map=ext_spot_cut,
        lev_stage2=rs.STAGE2_LEV, ma_confirm_days=rs.MA_CONFIRM_DAYS,
        def_switch_friction=rs.SWITCH_FRICTION, stage_switch_friction=rs.STAGE_SWITCH_FRICTION,
        leg_runner=_cut_leg, panic_guard=True,
    )
    diff_1x = max(abs(res["rot_nav"][i] - cut_1x["rot_nav"][i]) for i in range(cut))
    diff_2x = max(abs(res["ref2x_nav"][i] - cut_2x["rot_nav"][i]) for i in range(cut))
    assert diff_1x < 1e-6, f"regime 1.0x 深度截断因果漂移: max_diff={diff_1x}"
    assert diff_2x < 1e-6, f"regime 1.7x 深度截断因果漂移: max_diff={diff_2x}"
    assert res["regime_path"][:cut] == cut_1x["regime_path"], "regime 1.0x 深度截断状态路径漂移"
    print("  [PASS] REAL-CACHE-E2E-REGIME (n={}, cut={}, cut_date={}, 1.0x={}%, 1.7x={}%)".format(
        len(dates), cut, cut_date, res["rot_stats"]["ann"], res["ref2x_stats"]["ann"]))
    return True

if __name__ == "__main__":
    print("=== 股息增强策略（v2：1.0× 主线 / 1.7× 两档对照）第一性原理单元测试 ===")
    test_entry_basis_median_and_extreme()
    test_exit_ma60_t1_friction_and_reality_gate()
    test_cooldown_hysteresis()
    test_zero_lookahead()
    test_two_stage_2x_and_split_friction()
    test_ext_spot_fail_closed()
    test_dual_pool_term_slope_roll()
    test_render_and_server_registration()
    test_17x_panic_guard_and_first_lot_tolerance()
    test_reality_gate_mdd_and_liq_falsification()
    ran_e2e = run_real_cache_e2e_audit()
    if not ran_e2e:
        print("=== 闸门结论 === SKIP_NO_DATA")
        sys.exit(2)
    print("=== 闸门结论 === PASS")
