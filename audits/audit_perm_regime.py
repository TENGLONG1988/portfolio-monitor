#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""永久增强两档策略（perm_regime_core v2）离线第一性原理单元测试闸门。"""
import datetime
import os
import sys

PROJ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJ not in sys.path:
    sys.path.insert(0, PROJ)

import dual_pool_core as dpc
import ops_center
import perm_regime_core as prc
import server


def _make_dates(n, start=datetime.date(2020, 1, 2)):
    return [(start + datetime.timedelta(days=i)).isoformat() for i in range(n)]


def test_two_stage_symmetric_5d_and_priority():
    """验证完整三态流转（防守→左侧1×→连续5日站上MA60升2×→连续5日破MA60降1×→过65%破MA60 1日最高优先级退回防守）及严格T+1与0.20%摩擦。"""
    # 构造精确可控的现货路径（ma_win=5, pct_win=30, min_warmup=15, ma_confirm_days=5）
    # 0..19: 100..119 (warmup)
    # 20: 70 (触发左侧 1.0x -> 21日T+1执行)
    # 21..25: 连续拉升 > MA5 -> 连续5日 > MA5 触发升 1.7x
    # 26..33: 持续走低 < MA5 (未达 65% 分位!) -> 连续5日 < MA5 触发降回 1.0x
    # 34..42: 强势反弹突破 65% 分位并连续 > MA5 -> 升回 1.7x 且 armed_exit=True
    # 43: 单日跌破 MA5 -> 最高优先级（1日即触发！）直接退回 PERMANENT，而不是等5日降回 1.0x
    spots = (
        [100.0 + i for i in range(20)]                                # 0..19 (max=119)
        + [70.0]                                                      # 20: <=25% -> 21 T+1进入IC_1X
        + [70.0, 72.0, 76.0, 82.0, 88.0, 92.0, 95.0, 98.0, 100.0]     # 21..29: MA5回落后连续>=5日 > MA5 (pct<65%) -> 升IC_HIGH
        + [90.0, 86.0, 83.0, 80.0, 77.0, 74.0, 71.0]                  # 30..36: 连续>=5日 < MA5 (未armed) -> 降回IC_1X
        + [80.0, 90.0, 102.0, 115.0, 125.0, 130.0, 135.0, 138.0]      # 37..44: 连续>=5日 > MA5 且 >=65% (armed=True) -> 升IC_HIGH
        + [105.0, 105.0, 105.0, 105.0]                                # 45: 单日 < MA5 且 armed=True -> 46 T+1直接退回PERMANENT!
    )
    n = len(spots)
    dates = _make_dates(n)
    spot_map = dict(zip(dates, spots))
    perm_map = {d: 100.0 for d in dates}
    disc_map = {d: 10.0 for d in dates}

    sim = prc.simulate_perm_regime_v2(
        dates, spot_map, perm_map,
        ic_ann_disc_map=disc_map,
        lev_stage2=2.0, ma_confirm_days=5, switch_friction=prc.SWITCH_FRICTION,
        pct_win=30, ma_win=5, basis_med_win=3, min_warmup=15,
        enter_pct=0.25, enter_basis_ann=8.0, extreme_pct=0.10,
        exit_arm_pct=0.65, min_hold_days=5, cooldown_days=10,
    )
    assert abs(prc.SWITCH_FRICTION - 0.0020) < 1e-12
    evs = sim["events"]
    transitions = [(e["from"], e["to"]) for e in evs]
    assert transitions == [
        ("PERMANENT", "IC_1X"),
        ("IC_1X", "IC_HIGH"),
        ("IC_HIGH", "IC_1X"),
        ("IC_1X", "IC_HIGH"),
        ("IC_HIGH", "PERMANENT"),
    ], f"unexpected transitions: {transitions} ({evs})"

    # 验证 T+1 执行日 21 赚旧态(0%)，收盘扣 0.20% 摩擦
    assert evs[0]["signal_date"] == dates[20] and evs[0]["exec_date"] == dates[21]
    assert abs(sim["rot_nav"][21] - 99.8) < 1e-9, f"T+1 enter friction wrong: {sim['rot_nav'][21]}"

    # 验证最高优先级退出：45日单日破 MA5 即于 46日直接从 IC_HIGH 退回 PERMANENT（绝非先降 IC_1X）
    assert evs[-1]["signal_date"] == dates[45] and evs[-1]["exec_date"] == dates[46]
    assert evs[-1]["from"] == "IC_HIGH" and evs[-1]["to"] == "PERMANENT"
    print("  [PASS] UNIT-PERM-REGIME-TWO-STAGE-5D-AND-PRIORITY")


def test_zero_lookahead_with_ext_spot():
    """验证含 2014 扩展现货历史时严格零未来函数：篡改 t 日之后的现货与贴水，<= t 日状态与净值逐位一致。"""
    ext_dates = _make_dates(40, start=datetime.date(2019, 11, 1))
    dates = _make_dates(60, start=datetime.date(2020, 1, 2))
    ext_spot = {d: 110.0 + (i % 10) for i, d in enumerate(ext_dates)}

    spots_a = [100.0 + (i % 15) for i in range(20)] + [70.0] * 10 + [120.0] * 30
    spots_b = spots_a[:35] + [9999.0, 1.0, 8888.0, 2.0] + [50.0] * 21
    perm_map = {d: 100.0 * (1.0008 ** i) for i, d in enumerate(dates)}
    disc_a = {d: 10.0 for d in dates}
    disc_b = {d: (10.0 if i < 35 else -50.0) for i, d in enumerate(dates)}

    kw = dict(ext_spot_map=ext_spot, lev_stage2=2.0, ma_confirm_days=5,
              pct_win=50, ma_win=5, basis_med_win=3, min_warmup=15,
              enter_pct=0.25, enter_basis_ann=8.0, extreme_pct=0.10,
              exit_arm_pct=0.65, min_hold_days=5, cooldown_days=10)
    sa = prc.simulate_perm_regime_v2(dates, dict(zip(dates, spots_a)), perm_map, ic_ann_disc_map=disc_a, **kw)
    sb = prc.simulate_perm_regime_v2(dates, dict(zip(dates, spots_b)), perm_map, ic_ann_disc_map=disc_b, **kw)
    for idx in range(35):
        assert sa["regime_path"][idx] == sb["regime_path"][idx], f"regime lookahead at {idx}"
        assert abs(sa["rot_nav"][idx] - sb["rot_nav"][idx]) < 1e-12, f"nav lookahead at {idx}"
    print("  [PASS] UNIT-PERM-REGIME-ZERO-LOOKAHEAD")


def test_offense_weights_and_thread_safety():
    """验证去短债 3 资产进攻权重之和为 1、511010=0，且不污染 dual_pool_core 全局 PERM_WEIGHTS。"""
    w = prc.OFFENSE_PERM_WEIGHTS
    assert abs(sum(w.values()) - 1.0) < 1e-12
    assert w["511010"] == 0.0
    assert dpc.PERM_WEIGHTS["511010"] > 0.0, "global dual_pool_core.PERM_WEIGHTS must stay untouched"
    # 验证 _sell_perm_waterfall 传入自定义 perm_weights 时不改全局变量
    orig_global = dict(dpc.PERM_WEIGHTS)
    shares = {c: 100.0 for c in dpc.PERM_CODES}
    nav = {c: 1.0 for c in dpc.PERM_CODES}
    net, fee = dpc._sell_perm_waterfall(shares, nav, 50.0, perm_weights=w)
    assert net > 0 and dpc.PERM_WEIGHTS == orig_global
    print("  [PASS] UNIT-PERM-REGIME-3ASSET-THREAD-SAFE")


def test_no_dividend_dependency():
    """验证 perm_regime_core 不依赖 dividend_core，可独立冷启动。"""
    src_path = os.path.join(PROJ, "perm_regime_core.py")
    with open(src_path, "r", encoding="utf-8") as f:
        code = f.read()
    assert "import dividend_core" not in code, "perm_regime_core must not import dividend_core"
    print("  [PASS] UNIT-PERM-REGIME-NO-DIVIDEND-DEP")


def test_ops_center_monitoring_and_render():
    """验证 ops_center 监控 1.7× 实盘主线（action/watch/ok）及网页渲染为 1.7× 且不含已移除的 2.5×。"""
    assert "/perm-regime" in server._PAGE_NAMES and server._PAGE_NAMES["/perm-regime"] == "永久增强"
    assert "/perm-regime" in server._PAGE_SLUGS and 'data-page="/perm-regime"' in server._NAV_CSS

    # 1) ops_center action 状态（明日 T+1 升至 1.7×）
    pr_act = {
        "events": [],
        "latest": {
            "date": "2026-12-11", "active_stage": "IC_1X", "pending_to": "IC_HIGH",
            "pending_reason": "右侧趋势确认（连续 5 日收盘 > MA60，升至 1.7×）",
            "spot": 6500.0, "ma60": 6300.0, "pct_5y": 24.0, "basis_med3": 9.5,
            "one_lot_wan": 130.0, "min_capital_wan": 150.0, "above_ma_streak": 5,
            "below_ma_streak": 0, "ma_confirm_days": 5, "armed_exit": False, "cooldown_left": 0,
        },
    }
    items_act, _ = ops_center._eval_perm_regime(pr_act)
    assert len(items_act) == 1 and items_act[0]["level"] == "action"
    assert "1.7×" in items_act[0]["title"] and "floor(" in items_act[0]["detail"]

    # 2) ops_center watch 状态（连续 3/5 日站上 MA60 临近升档）
    pr_watch = {"events": [], "latest": dict(pr_act["latest"], pending_to=None, above_ma_streak=3)}
    items_w, _ = ops_center._eval_perm_regime(pr_watch)
    assert len(items_w) == 1 and items_w[0]["level"] == "watch"

    # 3) ops_center ok 状态（常态防守）
    pr_ok = {"events": [], "latest": dict(pr_act["latest"], active_stage="PERMANENT", pending_to=None, pct_5y=67.4)}
    items_ok, _ = ops_center._eval_perm_regime(pr_ok)
    assert len(items_ok) == 1 and items_ok[0]["level"] == "ok"

    # 4) 网页渲染验证同时含 1.7x 实盘主线（含急跌阀）且不包含已移除的 2.5x 锚点
    dates = _make_dates(45)
    spots = [100.0 + i for i in range(20)] + [70.0] * 10 + [130.0] * 10 + [100.0] * 5
    perm_map = {d: 100.0 + i * 0.1 for i, d in enumerate(dates)}
    kw = dict(ic_ann_disc_map={d: 10.0 for d in dates}, pct_win=30, ma_win=5, basis_med_win=3,
              min_warmup=15, enter_pct=0.25, enter_basis_ann=8.0, extreme_pct=0.10,
              exit_arm_pct=0.65, min_hold_days=5, cooldown_days=10, ma_confirm_days=5)
    sim2 = prc.simulate_perm_regime_v2(dates, dict(zip(dates, spots)), perm_map, lev_stage2=1.7, panic_guard=True, **kw)
    sim2["ready"] = True
    sim2["ext_spot_ready"] = True
    sim2["spot_nav"] = [spots[i] / spots[0] * 100.0 for i in range(len(dates))]
    sim2["spot_stats"] = prc.nav_stats(sim2["spot_nav"], dates, rf=prc.RF)
    html = prc.render_block(sim2)
    assert "两档 1.7×（实盘执行主策略" in html and "两档 2.5×" not in html
    assert sim2.get("panic_guard") is True
    assert "现实放行门" in html and "floor(" in html and "股息率D8" not in html
    print("  [PASS] UNIT-PERM-REGIME-OPS-AND-RENDER")


def test_ext_spot_fail_closed_and_render_guard():
    """故障注入：2014 扩展现货拉取异常/为空/样本截断必须严格 fail-closed 返回 None，且未就绪时页面严禁宣称真 5 年窗口。"""
    import futures_engine as fe
    import permanent_core as pc
    import roll_futures_core as rfc

    orig_pc_compute = pc.compute
    orig_pc_fetch = pc._fetch_all
    orig_fe_prod = fe.fetch_product
    orig_fe_meta = fe.build_meta
    orig_fe_idx = fe.fetch_index
    orig_rfc_load = rfc._load_cache

    dummy_dates = _make_dates(5, start=datetime.date(2019, 7, 1))
    dummy_navs = {c: {d: 1.0 for d in dummy_dates} for c in dpc.PERM_CODES}
    dummy_ic = {
        "fut": {"IC1907": {d: 5000.0 for d in dummy_dates}},
        "spot": {d: 5000.0 for d in dummy_dates},
    }

    try:
        pc.compute = lambda: {"dates": dummy_dates, "values": [100.0] * len(dummy_dates)}
        pc._fetch_all = lambda: dummy_navs
        fe.fetch_product = lambda code: dummy_ic
        fe.build_meta = lambda code, fut: {"IC1907": datetime.date(2019, 7, 19)}
        rfc._load_cache = lambda: {}  # 隔离 roll 缓存，专测在线扩展现货失败路径

        # 1) 网络异常 -> fail-closed
        def _raise_idx(sym, anchor):
            raise RuntimeError("simulated network failure")
        fe.fetch_index = _raise_idx
        assert prc._compute_uncached() is None, "ext_spot exception must fail-closed (return None)"

        # 2) 返回空 -> fail-closed
        fe.fetch_index = lambda sym, anchor: None
        assert prc._compute_uncached() is None, "empty ext_spot must fail-closed (return None)"

        # 3) 返回截断样本（缺少 2014 锚点）-> fail-closed
        fe.fetch_index = lambda sym, anchor: {"2019-07-01": 5000.0}
        assert prc._compute_uncached() is None, "truncated ext_spot must fail-closed (return None)"
    finally:
        pc.compute = orig_pc_compute
        pc._fetch_all = orig_pc_fetch
        fe.fetch_product = orig_fe_prod
        fe.build_meta = orig_fe_meta
        fe.fetch_index = orig_fe_idx
        rfc._load_cache = orig_rfc_load

    # 4) 渲染防御性校验：ext_spot_ready=False 时严禁宣称“已扩展至 2014-07 起真 5 年窗口”
    dates = _make_dates(45)
    spots = [100.0 + i for i in range(20)] + [70.0] * 10 + [130.0] * 10 + [100.0] * 5
    perm_map = {d: 100.0 + i * 0.1 for i, d in enumerate(dates)}
    kw = dict(ic_ann_disc_map={d: 10.0 for d in dates}, pct_win=30, ma_win=5, basis_med_win=3,
              min_warmup=15, enter_pct=0.25, enter_basis_ann=8.0, extreme_pct=0.10,
              exit_arm_pct=0.65, min_hold_days=5, cooldown_days=10, ma_confirm_days=5)
    sim2 = prc.simulate_perm_regime_v2(dates, dict(zip(dates, spots)), perm_map, lev_stage2=2.0, **kw)
    sim2["ready"] = True
    sim2["ext_spot_ready"] = False
    sim2["spot_nav"] = [spots[i] / spots[0] * 100.0 for i in range(len(dates))]
    sim2["spot_stats"] = prc.nav_stats(sim2["spot_nav"], dates, rf=prc.RF)
    html_deg = prc.render_block(sim2)
    assert "5Y 分位已扩展至 2014-07 起真 5 年窗口" not in html_deg, "degraded render must not claim true 5Y window"
    assert "扩展历史现货未就绪" in html_deg, "degraded render must show fallback warning"
    print("  [PASS] UNIT-PERM-REGIME-EXT-SPOT-FAIL-CLOSED")




def test_first_lot_tolerance_and_strict_floor():
    """验证 0→1 首手容差（<=1.5× 开1手，>1.5× 守0手）以及 >=1 手仍严格 floor() 不超配。"""
    assert prc.FIRST_LOT_MAX_LEV == 1.5
    dates = _make_dates(45)
    # 前20日高位 6000，第21~30日跌至 5000（1手名义=100万），第31~45日涨至 5500
    spots = [6000.0] * 20 + [5000.0] * 10 + [5500.0] * 15
    spot_map = dict(zip(dates, spots))
    perm_map = {d: 100.0 for d in dates}
    kw = dict(
        ic_ann_disc_map={d: 10.0 for d in dates}, pct_win=30, ma_win=5, basis_med_win=3,
        min_warmup=15, enter_pct=0.25, enter_basis_ann=8.0, extreme_pct=0.10,
        exit_arm_pct=0.65, min_hold_days=5, cooldown_days=10, ma_confirm_days=5,
        lev_stage2=1.7, integer_lots=True, ic_mult=200.0,
    )
    def _dummy_leg(d0, d1, lev, open_fee_scale=1.0):
        sub = [d for d in dates if d0 <= d <= d1]
        return {"nav": [100.0] * len(sub), "max_risk_deg": 40.0, "l1_draws": 0, "min_perm_ratio": 50.0, "liquidated": False}

    # Case A: 70万资金遇 100万/手（1.43× <= 1.5×）-> 允许开 1 手；旧 strict floor(None) 为 0 手
    r_new = prc.simulate_perm_regime_v2(dates, spot_map, perm_map, leg_runner=_dummy_leg, account_capital=700_000.0, first_lot_max_lev=1.5, **kw)
    r_old = prc.simulate_perm_regime_v2(dates, spot_map, perm_map, leg_runner=_dummy_leg, account_capital=700_000.0, first_lot_max_lev=None, **kw)
    seg_new = [s for s in r_new["seg_meta"] if s["state"] == "IC_1X"]
    seg_old = [s for s in r_old["seg_meta"] if s["state"] == "IC_1X"]
    assert seg_new and seg_new[0]["lots"] == 1, f"70W with 1.5x tolerance should open 1 lot, got {seg_new}"
    assert seg_old and seg_old[0]["lots"] == 0, f"70W with strict floor should stay 0 lots, got {seg_old}"

    # Case B: 60万资金遇 100万/手（1.67× > 1.5×）-> 严格拦在 0 手
    r_60 = prc.simulate_perm_regime_v2(dates, spot_map, perm_map, leg_runner=_dummy_leg, account_capital=600_000.0, first_lot_max_lev=1.5, **kw)
    seg_60 = [s for s in r_60["seg_meta"] if s["state"] == "IC_1X"]
    assert seg_60 and seg_60[0]["lots"] == 0, f"60W (1.67x > 1.5x) must stay 0 lots, got {seg_60}"

    # Case C: 180万资金遇 100万/手（IC_1X 目标1.0×）-> >=1 手严格 floor(1.8)=1 手，不跳 2 手
    r_180 = prc.simulate_perm_regime_v2(dates, spot_map, perm_map, leg_runner=_dummy_leg, account_capital=1_800_000.0, first_lot_max_lev=1.5, **kw)
    seg_180 = [s for s in r_180["seg_meta"] if s["state"] == "IC_1X"]
    assert seg_180 and seg_180[0]["lots"] == 1, f"180W in IC_1X must stay 1 lot via floor, got {seg_180}"
    print("  [PASS] UNIT-PERM-REGIME-FIRST-LOT-TOLERANCE")


def test_panic_guard_real_trigger_and_falsifiability():
    """急跌阀门真实触发 + 证伪：偏离 MA200 ≥ +30% 武装后破 MA20，
    panic_guard=True 必须降档且 panic_triggers>=1；False 不得触发急跌阀门。
    证伪：移除 panic 降档分支后本测试必红（不再有急跌阀门事件）。"""
    # 预热历史从 150 缓跌到 100，使低位 100 的 5Y 分位足够低，能从 PERMANENT 进入 IC_1X。
    ext_prices = [150.0 - (i / 219.0) * 50.0 for i in range(220)]
    # 主序列：①低位横盘入场 → ②缓升站上 MA60 升 IC_HIGH → ③暴涨偏离 MA200 ≥ +30% 武装
    #         → ④急跌破 MA20 触发急跌阀门降档。
    prices = (
        [100.0] * 12
        + [100.0 + i * 0.4 for i in range(20)]
        + [108.0 + i * 3.0 for i in range(18)]
        + [160.0 - i * 9.0 for i in range(10)]
    )
    n = len(prices)
    dates = [(datetime.date(2021, 1, 1) + datetime.timedelta(days=i)).isoformat() for i in range(n)]
    ext_dates = [(datetime.date(2020, 1, 1) + datetime.timedelta(days=i)).isoformat() for i in range(220)]
    spot_map = dict(zip(dates, prices))
    perm_map = {d: 100.0 for d in dates}
    ext_spot_map = dict(zip(ext_dates, ext_prices))
    kw = dict(
        ic_ann_disc_map={d: 10.0 for d in dates}, pct_win=252, ma_win=5, basis_med_win=3,
        min_warmup=10, enter_pct=0.5, enter_basis_ann=-100.0, extreme_pct=0.5,
        exit_arm_pct=1.01, min_hold_days=99999, cooldown_days=300, ma_confirm_days=5,
    )

    def _panic_events(res):
        return [e for e in res.get("events", []) if "急跌阀门降档" in e.get("reason", "")]

    r_on = prc.simulate_perm_regime_v2(
        dates, spot_map, perm_map, lev_stage2=prc.STAGE2_LIVE_LEV,
        panic_guard=True, ext_spot_map=ext_spot_map, **kw)
    r_off = prc.simulate_perm_regime_v2(
        dates, spot_map, perm_map, lev_stage2=prc.STAGE2_LIVE_LEV,
        panic_guard=False, ext_spot_map=ext_spot_map, **kw)

    # 开启侧：必须真的进入过 IC_HIGH，急跌阀门必须真实降档且计数 >= 1。
    assert any(e["to"] == "IC_HIGH" for e in r_on.get("events", [])), "panic 测试未进入 IC_HIGH，场景失效"
    assert r_on.get("panic_triggers", 0) >= 1, f"panic_guard=True 未触发: {r_on.get('panic_triggers')}"
    ev_on = _panic_events(r_on)
    assert ev_on and any(e["from"] == "IC_HIGH" and e["to"] == "IC_1X" for e in ev_on), \
        f"急跌阀门未从 IC_HIGH 降回 IC_1X: {ev_on}"

    # 关闭侧（证伪对照）：同一数据下 panic_triggers 必须为 0，且无急跌阀门事件。
    assert r_off.get("panic_triggers", 0) == 0, f"panic_guard=False 不应触发: {r_off.get('panic_triggers')}"
    assert not _panic_events(r_off), f"panic_guard=False 不应有急跌阀门事件: {_panic_events(r_off)}"
    print("  [PASS] UNIT-PERM-REGIME-PANIC-GUARD-REAL-TRIGGER")


def test_reality_gate_mdd_and_liq_falsification():
    """验证永久增强现实放行门强制校验 MDD >= -35% 与零强平。"""
    dates = _make_dates(80)
    sp = [100.0] * 25 + [70.0] * 15 + [110.0] * 40
    spot_map = dict(zip(dates, sp))
    perm_map = {d: 100.0 for d in dates}
    kw = dict(
        ic_ann_disc_map={d: 10.0 for d in dates},
        pct_win=40, ma_win=5, basis_med_win=3, min_warmup=15,
        enter_pct=0.25, enter_basis_ann=8.0, extreme_pct=0.10,
        exit_arm_pct=0.95, min_hold_days=5, cooldown_days=5, ma_confirm_days=5,
    )
    def _deep_dd_leg(d0, d1, lev, open_fee_scale=1.0):
        sub = [d for d in dates if d0 <= d <= d1]
        nav = [100.0]
        for k in range(1, len(sub)):
            nav.append(58.0 if k == 2 else (140.0 if k >= 5 else 100.0))
        return {"nav": nav, "max_risk_deg": 45.0, "l1_draws": 0, "min_perm_ratio": 50.0, "liquidated": False}

    r_mdd = prc.simulate_perm_regime_v2(dates, spot_map, perm_map, leg_runner=_deep_dd_leg, **kw)
    assert r_mdd["reality_gate"]["mdd"] < -35.0
    assert r_mdd["reality_gate"]["mdd_ok"] is False
    assert r_mdd["reality_gate"]["pass"] is False, f"perm_regime MDD<-35% must fail gate: {r_mdd['reality_gate']}"

    def _liq_leg(d0, d1, lev, open_fee_scale=1.0):
        sub = [d for d in dates if d0 <= d <= d1]
        nav = [100.0 + k * 0.5 for k in range(len(sub))]
        return {"nav": nav, "max_risk_deg": 99.0, "l1_draws": 0, "min_perm_ratio": 50.0, "liquidated": True}

    r_liq = prc.simulate_perm_regime_v2(dates, spot_map, perm_map, leg_runner=_liq_leg, **kw)
    assert r_liq["reality_gate"]["any_liq"] is True
    assert r_liq["reality_gate"]["pass"] is False, f"perm_regime liquidated must fail gate: {r_liq['reality_gate']}"
    print("  [PASS] UNIT-PERM-REGIME-REALITY-GATE-MDD-AND-LIQ")


def run_real_cache_e2e_audit():
    """真实缓存存在时执行端到端 real leg_runner 核验 + 深度截断因果零前视检验（三态，禁止早退计绿）。"""
    import os
    import datetime as _dt
    import roll_futures_core as rfc
    import permanent_core as pc
    import futures_engine as fe
    import dual_pool_core as dpc

    if not os.path.exists(rfc.CACHE_FILE):
        print("  [SKIP_NO_DATA] REAL-CACHE-E2E-PERM-REGIME (缺少 {})".format(rfc.CACHE_FILE))
        return False
    res = prc.compute()
    if not res or not res.get("dates") or not res.get("rot_nav"):
        print("  [SKIP_NO_DATA] REAL-CACHE-E2E-PERM-REGIME (底层净值或扩展现货缓存未就绪)")
        return False
    rg = res["reality_gate"]
    assert "mdd_ok" in rg and "any_liq" in rg, f"perm_regime gate 缺字段: {rg}"
    assert rg["mdd_ok"] == (res["rot_stats"]["mdd"] >= prc.GATE_MAX_MDD)

    # 深度截断因果检验：剔除所有 > cut_date 的底层字典键，绝不静默跳过
    dates = res["dates"]
    cut = min(1000, len(dates) // 2)
    assert cut >= 300, f"perm_regime 样本过短无法执行截断审计: n={len(dates)}, cut={cut}"
    cut_date = dates[cut - 1]
    perm = pc.compute()
    perm_navs = pc._fetch_all()
    roll_cache = rfc._load_cache() or {}
    ic_data = (roll_cache.get("IC") or {}) if (roll_cache.get("IC") or {}).get("fut") else fe.fetch_product("IC")
    ext_spot = roll_cache.get("ic_spot_ext_5y") or fe.fetch_index(fe.SPECS["IC"]["index"], prc.EXT_SPOT_START)
    assert perm and perm_navs and ic_data and ext_spot, "perm_regime 截断审计底层数据缺失，禁止静默通过"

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
    perm_map_cut = {dt: v for dt, v in zip(perm["dates"], perm["values"]) if dt <= cut_date}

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

    def _cut_leg(d0, d1, lev, open_fee_scale=1.0):
        sub_d = [d for d in cut_dates if d0 <= d <= d1]
        if len(sub_d) < 2:
            return None
        return dpc.simulate_dual_pool(
            "IC", fut_cut, spot_cut, meta, perm_navs_cut, sub_d, near, far, qmap,
            dual_stress_dates=set(), capital_ratio=1.0 / float(lev),
            use_bridge=False, dynamic_target=True, use_iv_linkage=False,
            perm_weights=prc.OFFENSE_PERM_WEIGHTS, roll_mode="term_slope",
            open_fee_scale=open_fee_scale,
        )

    cut_res = prc.simulate_perm_regime_v2(
        cut_dates, spot_cut, perm_map_cut, ic_ann_disc_map=ic_disc, ext_spot_map=ext_spot_cut,
        lev_stage2=prc.STAGE2_LIVE_LEV, ma_confirm_days=prc.MA_CONFIRM_DAYS,
        switch_friction=prc.SWITCH_FRICTION, leg_runner=_cut_leg, panic_guard=True,
    )
    max_diff = max(abs(res["rot_nav"][i] - cut_res["rot_nav"][i]) for i in range(cut))
    assert max_diff < 1e-6, f"perm_regime 深度截断因果漂移: max_diff={max_diff}"
    assert res["regime_path"][:cut] == cut_res["regime_path"], "perm_regime 深度截断状态路径漂移"
    print("  [PASS] REAL-CACHE-E2E-PERM-REGIME (n={}, cut={}, cut_date={}, ann={}%, mdd={}%)".format(
        len(dates), cut, cut_date, res["rot_stats"]["ann"], res["rot_stats"]["mdd"]))
    return True

if __name__ == "__main__":
    print("=== 永久增强两档策略（v2：1.7× 实盘主线 + 急跌阀）第一性原理单元测试 ===")
    test_two_stage_symmetric_5d_and_priority()
    test_zero_lookahead_with_ext_spot()
    test_offense_weights_and_thread_safety()
    test_no_dividend_dependency()
    test_ops_center_monitoring_and_render()
    test_ext_spot_fail_closed_and_render_guard()
    test_first_lot_tolerance_and_strict_floor()
    test_panic_guard_real_trigger_and_falsifiability()
    test_reality_gate_mdd_and_liq_falsification()
    ran_e2e = run_real_cache_e2e_audit()
    if not ran_e2e:
        print("=== 闸门结论 === SKIP_NO_DATA")
        sys.exit(2)
    print("=== 闸门结论 === PASS")
