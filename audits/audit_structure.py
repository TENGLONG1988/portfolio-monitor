#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""IC 价差与跨期结构独立闸门：python3 audits/audit_structure.py

检查项：
- SPREAD   跨期价差 = 远月收盘 − 近月收盘（独立复算）；
- ANN      跨期年化必须按两合约期限差 (T_far - T_near) 折算，非远月距今总天数；
- SAMELEG  原始贴水 ann_raw 分子分母必须取自同一标尺合约（杜绝近月基差 ÷ 季月天数）；
- RN       风险中性贴水 = ann_raw - (q - r)，逐日零误差；
- BASIS    当月基差与当月展期事件独立复算一致；
- FRESH    活跃合约最新日与现货最新日一致（无冻结）；
- DECOUPLE basis_core 不导入也不依赖 permanent_core；
- ORDER    /basis 页跨期结构在上方（stCanvas 先于 bsCanvas），且复用 PMChart；
- 全组故障注入可证伪。
"""
import copy
import datetime
import inspect
import json
import os
import re
import sys

PROJ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJ)
import basis_core
import futures_engine as fe
import server


def build():
    st = basis_core.compute(force=True)
    html = server._shell("IC 价差数据截至 " + st["end"],
                         basis_core.render_page_blocks(st), basis_core.CSS, active="/basis")
    return st, html


def audit(st, html):
    F = []

    def bad(tag, msg):
        F.append("[%s] %s" % (tag, msg))

    if not st:
        bad("DATA", "basis_core.compute 返回 None")
        return F

    bars = st["bars"]
    rows = st["rows"]

    # DECOUPLE：源码不得依赖 permanent_core
    src = inspect.getsource(basis_core)
    if "import permanent_core" in src or "from permanent_core" in src:
        bad("DECOUPLE", "basis_core 仍耦合 permanent_core")

    # FRESH：最新日须与 bars 活跃合约末日一致
    latest_bar = max(max(v) for v in bars.values() if v)
    if st["end"] != latest_bar:
        bad("FRESH", "basis 末日 %s != 活跃合约最新日 %s" % (st["end"], latest_bar))

    # SPREAD & ANN（期限差 T_far - T_near）
    n_sp, n_ann = 0, 0
    for r in rows:
        d = r["d"]
        near_exp = fe.contract_expiry(r["near"])
        if r["next"]:
            if abs((bars[r["next"]][d]["c"] - bars[r["near"]][d]["c"]) - r["spread_1m"]) > 1e-6:
                n_sp += 1
            span = max((fe.contract_expiry(r["next"]) - near_exp).days, 1)
            exp_a1 = (r["near_c"] - r["next_c"]) / r["near_c"] * (365.0 / span) * 100.0
            if abs(exp_a1 - r["ann_1m"]) > 1e-6:
                n_ann += 1
        if r["season"]:
            if abs((bars[r["season"]][d]["c"] - bars[r["near"]][d]["c"]) - r["spread_q"]) > 1e-6:
                n_sp += 1
            span_q = max((fe.contract_expiry(r["season"]) - near_exp).days, 1)
            exp_aq = (r["near_c"] - r["season_c"]) / r["near_c"] * (365.0 / span_q) * 100.0
            if abs(exp_aq - r["ann_q"]) > 1e-6:
                n_ann += 1
    if n_sp:
        bad("SPREAD", "%d 行跨期价差错误" % n_sp)
    if n_ann:
        bad("ANN", "%d 行跨期年化未按期限差 T_far - T_near 折算" % n_ann)

    # SAMELEG & RN：ann_raw 分子分母同属 ref_code，rn_disc = ann_raw - (q - r)
    q_minus_r = (basis_core.DIVIDEND_YIELD - basis_core.RISK_FREE) * 100.0
    n_leg, n_rn = 0, 0
    for r in rows:
        d = r["d"]
        dd = datetime.date.fromisoformat(d)
        ref = r["ref_code"]
        ref_c = bars[ref][d]["c"]
        ref_days = max((fe.contract_expiry(ref) - dd).days, 1)
        exp_raw = (r["spot"] - ref_c) / r["spot"] * (365.0 / ref_days) * 100.0
        if abs(exp_raw - r["ann_raw"]) > 1e-6 or ref_days != r["basis_days"]:
            n_leg += 1
        if abs((r["ann_raw"] - q_minus_r) - r["rn_disc"]) > 1e-9:
            n_rn += 1
    if n_leg:
        bad("SAMELEG", "%d 行原始贴水存在跨合约分子分母错配" % n_leg)
    if n_rn:
        bad("RN", "%d 行风险中性贴水公式误差" % n_rn)

    # BASIS：当月基差与当月换月事件数
    brows = st["basis"]
    expected_rolls = sum(1 for i in range(1, len(brows)) if brows[i]["code"] != brows[i - 1]["code"])
    if st["n_rolls"] != expected_rolls:
        bad("BASIS", "展期事件 %d != 当月换月次数 %d" % (st["n_rolls"], expected_rolls))

    # ORDER & CHART
    p_st, p_bs = html.find('id="stCanvas"'), html.find('id="bsCanvas"')
    if p_st < 0 or p_bs < 0 or p_st > p_bs:
        bad("ORDER", "跨期结构板块未置于 IC 价差曲线上方")
    if "window.PMChart" not in html:
        bad("CHART", "缺少统一图表内核 PMChart")
    return F


if __name__ == "__main__":
    st, html = build()
    F = audit(st, html)
    print("=== 正常审计（IC 跨期结构 + 同合约贴水 + 期限差年化 + 解耦） ===")
    if F:
        for f in F:
            print("  FAIL", f)
        print("RESULT: FAIL (%d)" % len(F))
    else:
        print("  RESULT: PASS (0 failures)")

    print("=== 故障注入（可证伪） ===")

    def expect(tag, st_mut, h_mut):
        hit = [x for x in audit(st_mut, h_mut) if x.startswith("[%s]" % tag)]
        print("  inject %-8s -> %s" % (tag, "RED (ok)" if hit else "STILL GREEN (BAD)"))
        return bool(hit)

    ok = True
    s1 = copy.deepcopy(st); s1["rows"][-1]["spread_1m"] += 5.0
    ok &= expect("SPREAD", s1, html)

    s2 = copy.deepcopy(st)
    for r in s2["rows"]:
        if r["ann_1m"] is not None:
            r["ann_1m"] *= 0.5
            break
    ok &= expect("ANN", s2, html)

    s3 = copy.deepcopy(st); s3["rows"][-1]["ann_raw"] += 3.0
    ok &= expect("SAMELEG", s3, html)

    s4 = copy.deepcopy(st); s4["rows"][-1]["rn_disc"] += 1.0
    ok &= expect("RN", s4, html)

    s5 = copy.deepcopy(st); s5["n_rolls"] -= 10
    ok &= expect("BASIS", s5, html)

    s6 = copy.deepcopy(st); s6["end"] = "2020-01-01"
    ok &= expect("FRESH", s6, html)

    h7 = html.replace('id="stCanvas"', 'id="tmpCanvas"').replace('id="bsCanvas"', 'id="stCanvas"').replace('id="tmpCanvas"', 'id="bsCanvas"')
    ok &= expect("ORDER", st, h7)

    print("=== 验证器自证 ===", "PASS" if ok and not F else "FAIL")
    sys.exit(0 if ok and not F else 1)
