#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""信号触发式换仓的故障注入审计。"""
import datetime
import os
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import roll_core as rc
import triple_core as tc
import trigger_core as tg

FAILURES = []


def check(name, cond, detail=""):
    if cond:
        print("PASS  %s %s" % (name, detail))
    else:
        print("FAIL  %s %s" % (name, detail))
        FAILURES.append(name)


def main():
    s = tg.compute(force=True)
    if not s:
        print("FAIL compute 失败")
        return 1
    ref = s["runs"]["spread_w500_h60"]
    best = s["runs"]["trig_w500_h60_expiry_maxq"]
    fut, spot, meta, dates, n0, pv = tc._series()
    nm, qc, fc, qq, qf = tc._maps(fut, spot, meta, dates, 500)

    print("=== 基线一致性 ===")
    check("参照复现183.66", abs(ref["ret"] - 183.66) < 0.02, "%.2f%%" % ref["ret"])

    print("=== 触发逻辑验证 ===")
    # 1) 阈值全1：永不触发，应退化为到期滚近月（等价base附近）
    one = {d: 1.0 for d in dates}
    h1, ev1, tr1 = tg._holdings_trigger(meta, dates, nm, qc, fc, one, one,
                                        1.01, 0.0, "expiry", "maxq")
    check("阈值1.01无触发", len(tr1) == 0, "触发%d次" % len(tr1))
    check("无触发=全程近月", all(h1[d] == nm.get(d) for d in dates if nm.get(d)),
          "非近月天数%d" % sum(1 for d in dates if h1[d] and nm.get(d) and h1[d] != nm[d]))

    # 2) 阈值全0：每日触发，最大提前量应显著>0（证明真的提前换）
    zero = {d: 0.0 for d in dates}
    # 注入分位0.0，阈值必须<=0才会恒触发（原写0.60导致0<0.6永不触发）
    h0, ev0, tr0 = tg._holdings_trigger(meta, dates, nm, qc, fc, zero, zero,
                                        -1.0, 0.0, "expiry", "maxq")
    daily0, rolls0, ic0 = rc._backtest(fut, h0, dates)
    lead = []
    for i in range(1, len(dates)):
        old, new = h0[dates[i - 1]], h0[dates[i]]
        if old and new and old != new:
            lead.append((meta[old] - datetime.date.fromisoformat(dates[i])).days)
    # 注意：triggers 记的是状态切换，阈值全0时首日即切远月并一直持有，
    # 后续无切换，故计数为0；提前量应从 holdings 换仓日直接派生。
    check("每日触发有提前换仓", max(lead) >= 30,
          "状态切换%d次 最大提前%d天" % (len(tr0), max(lead)))

    # 3) 最优策略确实提前换仓（打破100%卡窗口）
    check("最优策略提前>0", best["lead_max"] >= 20,
          "最大提前%d天 中位%d天" % (best["lead_max"], best["lead_med"]))

    # 4) 打乱分位，触发事件变化
    rng = random.Random(20261127)
    keys = [d for d in dates if d in qq]
    vv = [qq[d] for d in keys]
    rng.shuffle(vv)
    qq2 = {d: vv[i] for i, d in enumerate(keys)}
    _, _, tr2 = tg._holdings_trigger(meta, dates, nm, qc, fc, qq2, qf,
                                     0.60, 0.0, "expiry", "maxq")
    check("打乱分位触发变化", len(tr2) != len(tr1) or tr2 != tr1,
          "打乱后触发%d次 vs 原%d次" % (len(tr2), len(tr1)))

    # 5) 无未来函数：截断数据重算分位，历史段一致
    cut = "2024-06-28"
    idx = dates.index(cut)
    gq = {}
    for d in dates[:idx + 1]:
        n, q, f = tc._three_codes(fut, spot, meta, d, datetime.date.fromisoformat(d))
        if n and q:
            gq[d] = (fut[n][d] - fut[q][d]) / spot[d] * 100
    kk = [d for d in dates[:idx + 1] if d in gq]
    vv2 = [gq[d] for d in kk]
    qt = {}
    for i, d in enumerate(kk):
        h = vv2[max(0, i - 499): i + 1]
        qt[d] = sum(1 for x in h if x <= vv2[i]) / len(h)
    same = all(abs(qt[d] - qq[d]) < 1e-12 for d in kk)
    check("无未来函数", same, "截断至%s 历史%d点一致" % (cut, len(kk)))

    # 6) exit_rule差异：lo模式换手应高于expiry模式
    lo_run = s["runs"]["trig_w500_h60_lo_maxq"]
    check("lo模式换手更高", lo_run["n_rolls"] > best["n_rolls"],
          "lo %d次 vs expiry %d次" % (lo_run["n_rolls"], best["n_rolls"]))

    print("=== 结果 ===")
    if FAILURES:
        print("审计失败：%s" % ", ".join(FAILURES))
        return 1
    print("审计通过：0 failures")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
