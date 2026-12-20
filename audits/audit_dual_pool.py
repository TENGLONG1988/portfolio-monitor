#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""双池 Return Stacking 引擎（dual_pool_core）离线第一性原理单元测试闸门。"""
import datetime
import os
import sys

PROJ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJ not in sys.path:
    sys.path.insert(0, PROJ)

import dual_pool_core as dp


def _make_synth(fut_prices, perm_navs_override=None):
    dates = [
        (datetime.date(2025, 1, 2) + datetime.timedelta(days=i)).isoformat()
        for i in range(len(fut_prices))
    ]
    fut = {"IC2506": {d: p for d, p in zip(dates, fut_prices)}}
    spot = {d: p * 1.01 for d, p in zip(dates, fut_prices)}
    meta = {"IC2506": datetime.date(2025, 6, 20)}
    near = {d: "IC2506" for d in dates}
    far = {d: "IC2506" for d in dates}
    qmap = {d: 0.5 for d in dates}
    pnav = {c: {d: 1.0 for d in dates} for c in dp.PERM_CODES}
    if perm_navs_override:
        for c, vals in perm_navs_override.items():
            pnav[c] = {d: v for d, v in zip(dates, vals)}
    return dates, fut, spot, meta, near, far, qmap, pnav


def test_waterfall_order():
    """验证抽血瀑布：先卖超配腿，再按 511010 -> 511260 -> 518880 -> 513500 -> 513100 卖出。"""
    # 让 518880(黄金) 暴涨 2 倍成为唯一超配腿，其余保持目标市值
    shares = {c: 100.0 * dp.PERM_WEIGHTS[c] for c in dp.PERM_CODES}
    nav = {c: 1.0 for c in dp.PERM_CODES}
    nav["518880"] = 2.0  # 黄金市值 50，总市值 125，目标黄金 31.25，超配 18.75
    net, fee = dp._sell_perm_waterfall(shares, nav, 10.0)
    assert abs(net - 10.0) < 1e-6 and fee > 0
    # 仅黄金被卖出，其余四腿份额毫发无损
    assert shares["518880"] < 25.0
    for c in dp.PERM_CODES:
        if c != "518880":
            assert abs(shares[c] - 100.0 * dp.PERM_WEIGHTS[c]) < 1e-9, f"{c} should not be sold"

    # 均衡状态下按低波瀑布先卖 511010，绝不动美股 513500/513100
    shares2 = {c: 100.0 * dp.PERM_WEIGHTS[c] for c in dp.PERM_CODES}
    nav2 = {c: 1.0 for c in dp.PERM_CODES}
    dp._sell_perm_waterfall(shares2, nav2, 10.0)
    assert shares2["511010"] < 25.0
    assert abs(shares2["513500"] - 12.5) < 1e-9 and abs(shares2["513100"] - 12.5) < 1e-9
    print("  [PASS] UNIT-DUALPOOL-WATERFALL-ORDER")


def test_t1_settlement_and_bridge_t0():
    """验证严格 T+1 ETF 交收延迟（当日卖 ETF 救不了当日强平）与 10% T+0 过桥垫当日免卖 ETF 救火。"""
    # 场景1：单日暴跌 23%（5000->3850），v1 卖 ETF 资金 T+1 才到账，当日无法救火，必触发 L3 强平
    dates, fut, spot, meta, near, far, qmap, pnav = _make_synth([5000.0, 3850.0, 3850.0, 3850.0])
    r_v1 = dp.simulate_dual_pool("IC", fut, spot, meta, pnav, dates, near, far, qmap,
                                 capital_ratio=1.0, use_bridge=False, dynamic_target=False, use_iv_linkage=False)
    assert r_v1["liquidated"] is True and r_v1["l1_draws"] == 1, f"T+1 lag failed: {r_v1}"

    # 场景2：温和急跌 3%（5000->4850），18% 提保默认口径下 v2 期货风险度触及 79.4% >= 68% 立即启用 T+0 过桥垫补足，且合并风险度 54.6% < 55%、不动永久组合 ETF
    d2, f2, s2, m2, n2, far2, q2, p2 = _make_synth([5000.0, 4850.0, 4850.0, 4850.0])
    r_v2 = dp.simulate_dual_pool("IC", f2, s2, m2, p2, d2, n2, far2, q2,
                                 capital_ratio=1.0, use_bridge=True, dynamic_target=True, use_iv_linkage=False)
    assert r_v2["liquidated"] is False and r_v2["bridge_uses"] >= 1 and r_v2["l1_draws"] == 0, f"T+0 bridge failed: {r_v2}"
    print("  [PASS] UNIT-DUALPOOL-T1-SETTLEMENT-AND-BRIDGE-T0")


def test_l3_no_resurrection():
    """验证 L3 熔断后永久冻结期货腿（不复活），但永久组合继续独立产生净值波动。"""
    p_override = {"518880": [1.0, 1.0, 1.0, 1.5]}
    dates, fut, spot, meta, near, far, qmap, pnav = _make_synth([5000.0, 3000.0, 6000.0, 6000.0], p_override)
    r = dp.simulate_dual_pool("IC", fut, spot, meta, pnav, dates, near, far, qmap,
                              capital_ratio=1.0, use_bridge=True, dynamic_target=True, use_iv_linkage=False)
    assert r["liquidated"] is True and r["liquidated_date"] == dates[1]
    # Day2 期货暴涨回 6000，由于已强平冻结，总净值不得跟着期货暴涨
    assert abs(r["nav"][2] - r["nav"][1]) < 0.2, f"liquidated futures resurrected: {r['nav']}"
    # Day3 黄金 ETF 涨 50%，永久组合池独立上涨
    assert r["nav"][3] > r["nav"][2] + 3.0, f"perm pool should still move after futures liq: {r['nav']}"
    print("  [PASS] UNIT-DUALPOOL-L3-NO-RESURRECTION")


def test_zero_lookahead():
    """验证严格因果零未来函数：篡改 t 之后的价格，<= t 的净值必须逐位一致。"""
    prices_a = [5000.0, 4900.0, 4800.0, 4700.0, 4600.0, 4500.0]
    prices_b = [5000.0, 4900.0, 4800.0, 9999.0, 1000.0, 8888.0]
    da, fa, sa, ma, na, fara, qa, pa = _make_synth(prices_a)
    db, fb, sb, mb, nb, farb, qb, pb = _make_synth(prices_b)
    ra = dp.simulate_dual_pool("IC", fa, sa, ma, pa, da, na, fara, qa)
    rb = dp.simulate_dual_pool("IC", fb, sb, mb, pb, db, nb, farb, qb)
    for idx in range(3):
        assert abs(ra["nav"][idx] - rb["nav"][idx]) < 1e-12, f"lookahead leak at idx={idx}"
    print("  [PASS] UNIT-DUALPOOL-ZERO-LOOKAHEAD")


def test_roll_no_stale_contract():
    """验证换月边界：当 near_map 在到期日前仍指向当月合约时，强制换入严格更远合约，绝不静默失联。"""
    dates = ["2025-04-16", "2025-04-17", "2025-04-18", "2025-04-21", "2025-04-22"]
    fut = {
        "IC2504": {"2025-04-16": 5000.0, "2025-04-17": 5020.0},  # 到期日 2025-04-18，此后无报价
        "IC2505": {"2025-04-16": 4980.0, "2025-04-17": 5000.0, "2025-04-18": 5050.0,
                   "2025-04-21": 5100.0, "2025-04-22": 5150.0},
    }
    spot = {d: 5050.0 for d in dates}
    meta = {"IC2504": datetime.date(2025, 4, 18), "IC2505": datetime.date(2025, 5, 16)}
    # 故意让 near_map 在 2025-04-17（T-1 换月日）仍指向 IC2504（复现历史 Bug 场景）
    near = {"2025-04-16": "IC2504", "2025-04-17": "IC2504", "2025-04-18": "IC2505",
            "2025-04-21": "IC2505", "2025-04-22": "IC2505"}
    far = dict(near)
    qmap = {d: 0.2 for d in dates}
    pnav = {c: {d: 1.0 for d in dates} for c in dp.PERM_CODES}
    r = dp.simulate_dual_pool("IC", fut, spot, meta, pnav, dates, near, far, qmap,
                              capital_ratio=1.0, use_bridge=False, dynamic_target=False, use_iv_linkage=False)
    assert r["n_rolls"] == 1, f"expected 1 forced roll, got {r['n_rolls']}"
    assert r["stale_pos_days"] == 0, f"contract went stale: {r['stale_pos_days']}"
    assert r["nav"][-1] > 102.0, f"post-roll futures PnL missing: {r['nav']}"
    print("  [PASS] UNIT-DUALPOOL-ROLL-NO-STALE-CONTRACT")


if __name__ == "__main__":
    print("=== 双池 Return Stacking 第一性原理单元测试 ===")
    test_waterfall_order()
    test_t1_settlement_and_bridge_t0()
    test_l3_no_resurrection()
    test_zero_lookahead()
    test_roll_no_stale_contract()
    print("=== 闸门结论 === PASS")
