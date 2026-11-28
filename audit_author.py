#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""作者口径回测的故障注入审计：验证信号、口径、无未来函数。

每组注入一个问题，断言结果必然朝预期方向变化；若注入后仍报绿则审计失败。
"""
import datetime
import os
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import author_core as ac
import roll_core as rc

FAILURES = []


def check(name, cond, detail=""):
    if cond:
        print("PASS  %s %s" % (name, detail))
    else:
        print("FAIL  %s %s" % (name, detail))
        FAILURES.append(name)


def build():
    return ac._series()


def run_with_q(q_override, hi=0.60, mode="expiry"):
    fut, spot, meta, dates, n0, pv = build()
    nm, fm, gap, q = ac._maps(fut, spot, meta, dates, 250)
    q2 = dict(q)
    for d, v in q_override.items():
        q2[d] = v
    hit = 0
    for d in q2:
        if d in q and q2[d] != q[d]:
            hit += 1
    r = ac._one_run(fut, meta, dates, n0, pv, nm, fm, q2, hi, mode)
    return r, hit, len(dates)


def main():
    s = ac.compute(force=True)
    if not s:
        print("FAIL  compute 失败，无法审计")
        return 1
    base = s["runs"]["base"]
    author = s["runs"]["author_w250_h70_expiry"]
    daily = s["runs"]["author_w250_h70_daily"]
    print("=== 基线一致性 ===")
    check("基线复现base", abs(base["ret"] - 158.39) < 0.02,
          "%.2f%%" % base["ret"])
    check("基线复现quarter", abs(s["runs"]["quarter"]["ret"] - 170.15) < 0.02,
          "%.2f%%" % s["runs"]["quarter"]["ret"])

    print("=== 故障注入（作者口径 expiry）===")
    fut, spot, meta, dates, n0, pv = build()
    nm, fm, gap, q = ac._maps(fut, spot, meta, dates, 250)
    # 1) 信号全0：恒选近月，应等于base
    zeros = {d: 0.0 for d in dates}
    r0, _, _ = run_with_q(zeros, hi=0.60)
    check("信号全0=基线", abs(r0["ret"] - base["ret"]) < 0.05,
          "注入后%.2f%% vs base %.2f%%" % (r0["ret"], base["ret"]))
    # 2) 信号全1：恒选最远月，应不同于base
    ones = {d: 1.0 for d in dates}
    r1, _, _ = run_with_q(ones, hi=0.60)
    check("信号全1≠基线", abs(r1["ret"] - base["ret"]) > 1.0,
          "注入后%.2f%% vs base %.2f%%" % (r1["ret"], base["ret"]))
    # 3) 随机打乱点差序列：分位失真，收益应变化
    seed = 20261127
    rng = random.Random(seed)
    vals = [gap.get(d) for d in dates]
    rng.shuffle(vals)
    gap2 = {d: vals[i] for i, d in enumerate(dates)}
    q2 = {}
    for i, d in enumerate(dates):
        h = [gap2[x] for x in dates[max(0, i - 249): i + 1]]
        q2[d] = sum(1 for x in h if x <= gap2[d]) / len(h)
    daily2, rolls2, ic2 = rc._backtest(fut, ac._holdings(meta, dates, nm, fm, q2, 0.70, "expiry")[0], dates)
    acc2 = [n0 * (pv[i] / pv[0]) + daily2[i] for i in range(len(dates))]
    v2 = [a / acc2[0] * 100.0 for a in acc2]
    st2 = rc._stats(v2, dates)
    check("打乱点差后收益变化", abs(st2["ret"] - author["ret"]) > 1.0,
          "打乱后%.2f%% vs 原%.2f%%" % (st2["ret"], author["ret"]))
    # 4) 无未来函数：截断数据重算分位，历史段必须完全一致
    cut = "2024-06-28"
    idx = dates.index(cut)
    gap_seq = [gap[d] for d in dates[:idx + 1]]
    q_trunc = {}
    for i, d in enumerate(dates[:idx + 1]):
        h = [gap_seq[x] for x in range(max(0, i - 249), i + 1)]
        q_trunc[d] = sum(1 for x in h if x <= gap_seq[i]) / len(h)
    same = all(abs(q_trunc[d] - q[d]) < 1e-12 for d in dates[:idx + 1])
    check("无未来函数", same,
          "截断至%s 历史%d点全一致" % (cut, idx + 1))
    # 5) daily换手显著高于expiry（验证模式差异真实存在）
    check("daily换手高于expiry", daily["n_rolls"] > author["n_rolls"] * 2,
          "daily %d次 vs expiry %d次" % (daily["n_rolls"], author["n_rolls"]))
    print("=== 结果 ===")
    if FAILURES:
        print("审计失败：%s" % ", ".join(FAILURES))
        return 1
    print("审计通过：0 failures")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
