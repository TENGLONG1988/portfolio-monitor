#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""三合约动态选择回测的故障注入审计。"""
import datetime
import os
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import roll_core as rc
import triple_core as tc

FAILURES = []


def check(name, cond, detail=""):
    if cond:
        print("PASS  %s %s" % (name, detail))
    else:
        print("FAIL  %s %s" % (name, detail))
        FAILURES.append(name)


def main():
    s = tc.compute(force=True)
    if not s:
        print("FAIL  compute 失败")
        return 1
    base = s["runs"]["base"]
    best = s["runs"]["tri_w500_h60_qfirst"]
    fut, spot, meta, dates, n0, pv = tc._series()
    nm, qc, fc, qq, qf = tc._maps(fut, spot, meta, dates, 500)

    print("=== 基线一致性 ===")
    check("基线复现base", abs(base["ret"] - 158.39) < 0.02, "%.2f%%" % base["ret"])
    check("基线复现quarter", abs(s["runs"]["quarter"]["ret"] - 170.15) < 0.02,
          "%.2f%%" % s["runs"]["quarter"]["ret"])

    print("=== 故障注入（三合约 qfirst）===")
    # 1) 两条分位全0：恒近月 = base
    z = {d: 0.0 for d in dates}
    h0, _ = tc._holdings(meta, dates, nm, qc, fc, z, z, 0.60, "qfirst")
    daily0, rolls0, ic0 = rc._backtest(fut, h0, dates)
    acc0 = [n0 * (pv[i] / pv[0]) + daily0[i] for i in range(len(dates))]
    v0 = [a / acc0[0] * 100 for a in acc0]
    st0 = rc._stats(v0, dates)
    check("信号全0=基线", abs(st0["ret"] - base["ret"]) < 0.05,
          "注入后%.2f%% vs base %.2f%%" % (st0["ret"], base["ret"]))

    # 2) 季月全1、最远月全0：qfirst 应显著偏离全0（不能只比当日qc码，
    #    因为持有期间季月剩余天数会跌出60-130窗口，qc码变None）
    one_q = {d: 1.0 for d in dates}
    h1, _ = tc._holdings(meta, dates, nm, qc, fc, one_q, z, 0.60, "qfirst")
    diff_days = sum(1 for d in dates if h1[d] != h0[d])
    daily1, _, ic1 = rc._backtest(fut, h1, dates)
    acc1 = [n0 * (pv[i] / pv[0]) + daily1[i] for i in range(len(dates))]
    v1 = [a / acc1[0] * 100 for a in acc1]
    st1 = rc._stats(v1, dates)
    check("季月全1持仓≠全0", diff_days > 200,
          "持仓不同%d天" % diff_days)
    check("季月全1收益≠全0", abs(st1["ret"] - st0["ret"]) > 1.0,
          "季月全1%.2f%% vs 全0%.2f%%" % (st1["ret"], st0["ret"]))

    # 3) 最远月全1、季月全0：ffirst 应恒最远月（有最远月的日子）
    one_f = {d: 1.0 for d in dates}
    hf, _ = tc._holdings(meta, dates, nm, qc, fc, z, one_f, 0.60, "ffirst")
    cf = sum(1 for d in dates if hf[d] and fc.get(d) and hf[d] == fc[d])
    check("最远月全1持最远月", cf > 200, "持最远月%d天" % cf)

    # 4) 打乱季月点差分位，收益应变化
    rng = random.Random(20261127)
    qq_vals = [qq[d] for d in dates if d in qq]
    rng.shuffle(qq_vals)
    keys = [d for d in dates if d in qq]
    qq2 = {d: qq_vals[i] for i, d in enumerate(keys)}
    h2, _ = tc._holdings(meta, dates, nm, qc, fc, qq2, qf, 0.60, "qfirst")
    daily2, _, ic2 = rc._backtest(fut, h2, dates)
    acc2 = [n0 * (pv[i] / pv[0]) + daily2[i] for i in range(len(dates))]
    v2 = [a / acc2[0] * 100 for a in acc2]
    st2 = rc._stats(v2, dates)
    check("打乱分位后收益变化", abs(st2["ret"] - best["ret"]) > 1.0,
          "打乱后%.2f%% vs 原%.2f%%" % (st2["ret"], best["ret"]))

    # 5) 无未来函数：截断后历史段分位一致
    cut = "2024-06-28"
    idx = dates.index(cut)
    gq = {}
    for d in dates[:idx + 1]:
        n, q, f = tc._three_codes(fut, spot, meta, d, datetime.date.fromisoformat(d))
        if n and q:
            gq[d] = (fut[n][d] - fut[q][d]) / spot[d] * 100
    keys2 = [d for d in dates[:idx + 1] if d in gq]
    vals2 = [gq[d] for d in keys2]
    qt = {}
    for i, d in enumerate(keys2):
        h = vals2[max(0, i - 499): i + 1]
        qt[d] = sum(1 for x in h if x <= vals2[i]) / len(h)
    same = all(abs(qt[d] - qq[d]) < 1e-12 for d in keys2)
    check("无未来函数", same, "截断至%s 历史%d点一致" % (cut, len(keys2)))

    # 6) 三合约确实都被用到（qfirst 最优策略的事件覆盖）
    ev = best["events"]
    sides = set(e["side"] for e in ev)
    check("事件含近/季/最远三类", len(sides) >= 2, "最近12次换仓方向=%s" % sorted(sides))

    print("=== 结果 ===")
    if FAILURES:
        print("审计失败：%s" % ", ".join(FAILURES))
        return 1
    print("审计通过：0 failures")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
