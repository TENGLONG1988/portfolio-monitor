#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""提前3天/9天回测的故障注入审计。"""
import datetime
import os
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import roll_core as rc
import spread_timing_core as stc
import early_roll_core as er

FAILURES = []


def check(name, cond, detail=""):
    if cond:
        print("PASS  %s %s" % (name, detail))
    else:
        print("FAIL  %s %s" % (name, detail))
        FAILURES.append(name)


def main():
    s = er.compute(force=True)
    if not s:
        print("FAIL compute 失败")
        return 1
    ref = s["runs"]["spread_w500_h60"]
    e3 = s["runs"]["spread_w500_h60_early3"]
    e9 = s["runs"]["spread_w500_h60_early9"]
    fut, spot, meta, dates, n0, pv = stc._series()
    nm, fm, gm, qm = stc._gap_signals(fut, spot, meta, dates, 500)

    print("=== 基线一致性 ===")
    check("现方案复现183.66", abs(ref["ret"] - 183.66) < 0.02, "%.2f%%" % ref["ret"])
    check("现方案滞后3天", ref["lead_med"] == -3, "中位%d天" % ref["lead_med"])

    print("=== 提前量验证 ===")
    check("提前3天中位=3", e3["lead_med"] == 3, "中位%d天 最大%d天" %
          (e3["lead_med"], e3["lead_max"]))
    check("提前9天中位=9", e9["lead_med"] == 9, "中位%d天 最大%d天" %
          (e9["lead_med"], e9["lead_max"]))
    check("提前9天>提前3天", e9["lead_med"] > e3["lead_med"])

    print("=== 近月排除当前持仓验证 ===")
    check("提前3天有原地跳过", e3["in_place_skips"] > 0,
          "跳过%d次" % e3["in_place_skips"])
    check("提前9天有原地跳过", e9["in_place_skips"] > 0,
          "跳过%d次" % e9["in_place_skips"])

    # 故障注入1：移除"排除当前持仓"逻辑，持仓与收益必须变化
    # （实测排除vs不排除：持仓差191天、收益差4.5pp）
    def holdings_noex(fut, spot, meta, dates, nm, fm, qm, hi, n):
        hold, cur, cur_exp = {}, None, None
        for d in dates:
            dd = datetime.date.fromisoformat(d)
            q = qm.get(d)
            if cur is None or (cur_exp - dd).days <= n:
                pick = fm.get(d) if (q is not None and q >= hi) else nm.get(d)
                if pick and pick in meta:
                    cur, cur_exp = pick, meta[pick]
            hold[d] = cur
        return hold
    h_noex = holdings_noex(fut, spot, meta, dates, nm, fm, qm, 0.60, 9)
    r_noex = er._stats_run(fut, meta, dates, n0, pv, h_noex)
    diff_days = sum(1 for d in dates if e9.get("values") and h_noex[d] !=
                    er._holdings_early(fut, spot, meta, dates, nm, fm, qm, 0.60, 9)[0][d])
    check("移除排除逻辑持仓变化", diff_days > 50,
          "持仓不同%d天" % diff_days)
    check("移除排除逻辑收益变化", abs(r_noex["ret"] - e9["ret"]) > 1.0,
          "不排除%.2f%% vs 排除%.2f%%" % (r_noex["ret"], e9["ret"]))

    # 故障注入2：阈值全高=无远月信号，提前9天应退化为到期滚近月
    qm_one = {d: 1.0 for d in dates}
    h_hi, _, _ = er._holdings_early(fut, spot, meta, dates, nm, fm, qm_one, 1.01, 9)
    r_hi = er._stats_run(fut, meta, dates, n0, pv, h_hi)
    check("高阈值提前9仍提前", r_hi["lead_med"] == 9,
          "中位%d天" % r_hi["lead_med"])

    # 故障注入3：分位全0/全1必须产生显著不同的换手（信号有效性的可证伪判据）
    qz = {d: 0.0 for d in dates}
    qo = {d: 1.0 for d in dates}
    hz = er._holdings_early(fut, spot, meta, dates, nm, fm, qz, 0.60, 3)[0]
    ho = er._holdings_early(fut, spot, meta, dates, nm, fm, qo, 0.60, 3)[0]
    rz = er._stats_run(fut, meta, dates, n0, pv, hz)
    ro = er._stats_run(fut, meta, dates, n0, pv, ho)
    check("分位全0全1换手不同", abs(rz["n_rolls"] - ro["n_rolls"]) > 30,
          "全0 %d次 vs 全1 %d次" % (rz["n_rolls"], ro["n_rolls"]))
    check("分位全0全1持仓不同",
          sum(1 for d in dates if hz[d] != ho[d]) > 200,
          "持仓不同%d天" % sum(1 for d in dates if hz[d] != ho[d]))

    # 故障注入4：无未来函数
    cut = "2024-06-28"
    idx = dates.index(cut)
    seq = [gm[d] for d in dates[:idx + 1]]
    qt = {}
    for i, d in enumerate(dates[:idx + 1]):
        h = seq[max(0, i - 499): i + 1]
        qt[d] = sum(1 for x in h if x <= seq[i]) / len(h)
    same = all(abs(qt[d] - qm[d]) < 1e-12 for d in dates[:idx + 1])
    check("无未来函数", same, "截断至%s 历史%d点一致" % (cut, idx + 1))

    print("=== 结果 ===")
    if FAILURES:
        print("审计失败：%s" % ", ".join(FAILURES))
        return 1
    print("审计通过：0 failures")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
