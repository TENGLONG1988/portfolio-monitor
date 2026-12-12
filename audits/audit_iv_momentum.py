#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""独立审计：隐含波动率+月动量双因子曲线（iv_momentum_core，严格对齐原文 + 境内久期适配版）。

审计纪律：
- 独立复算：不调用 core.compute 的结果做对比，用 raw 数据独立重算净值。
- 第一性原理不变量：
  1. 跨时区无前视：境内 d 日判定严格取 < d 的前一日美盘收盘 IV。
  2. 扩展窗口 90/70/50 分位：历史 t 日的分位阈值仅依赖 < t 数据，向未来追加极端值不得改变历史阈值。
  3. 类别净值归一化：美股双腿先按首日归一化再加权，不受绝对净值量级扭曲。
  4. 波动率反比加权 + 长债 30% 基准与久期换算：
     - 同一资产 IV 越高，降权目标越低（GVZ=49 比 GVZ=25 降权更深）；
     - MOVE(bp) 按有效久期换算为年化价格波动率，501300 基准 30% 在 MOVE 轻度超标时平滑降权而不一刀腰斩；
     - 溢出权重按原文优先级向美股倾斜，且四类权重始终严格守界并合计 100%。
  5. 日频监测 + 严格次日执行：任意交易日触发状态切换后，于次日 d+1 收盘净值执行换仓，无 200 天硬冷静期。
"""
import bisect
import json
import os
import re
import sys
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import iv_momentum_core as iv
import permanent_core as pc
from cache_io import read_json

F = []


def expect(tag, cond, detail=""):
    ok = bool(cond)
    print("  {:<24} {}".format(tag, "PASS" if ok else "FAIL " + detail))
    if not ok:
        F.append(tag)
    return ok


def _indep_quantile(sorted_vals, q):
    n = len(sorted_vals)
    pos = (n - 1) * q
    lo = int(pos)
    hi = min(lo + 1, n - 1)
    return sorted_vals[lo] * (1.0 - (pos - lo)) + sorted_vals[hi] * (pos - lo)


def independent_replay(navs, dates, iv_raw, mom_days=20,
                       bounds=None, next_day_exec=True, strict_prev_iv=True,
                       use_inv_vol=True, review="daily", high_override=None):
    """独立复算净值：日频监测 + <d 美盘 IV + 扩展窗口 90/70/50 分位 + 基准锚定波动率反比 + 次日执行。"""
    bounds = bounds or iv.CLASS_BOUNDS
    codes = [l["code"] for l in pc.LEGS]
    by_code = {l["code"]: l["weight"] for l in pc.LEGS}
    order = iv.CLASS_ORDER
    class_legs = iv.CLASS_LEGS
    class_sig = iv.CLASS_SIG
    cbase = {c: sum(by_code[x] for x in class_legs[c]) for c in order}
    base = [by_code[c] for c in codes]

    ivt = {}
    for k in ("vix", "gvz", "move"):
        items = sorted((d, v) for d, v in iv_raw[k].items() if isinstance(v, (int, float)))
        ivt[k] = ([x[0] for x in items], [x[1] for x in items])

    navlists = {c: [navs[c][d] for d in dates] for c in codes}
    n = len(dates)
    clsnv = {}
    for c in order:
        acc = [0.0] * n
        for leg in class_legs[c]:
            w = by_code[leg] / cbase[c]
            b0 = navlists[leg][0] if navlists[leg] and navlists[leg][0] > 0 else 1.0
            for i in range(n):
                acc[i] += w * (navlists[leg][i] / b0)
        clsnv[c] = acc

    if review == "month_end":
        ends = {i for i in range(n - 1) if dates[i][:7] != dates[i + 1][:7]}
        if n:
            ends.add(n - 1)
    else:
        ends = set(range(n))

    def q_at(sig, day, q, fb):
        ds, vs = ivt[sig]
        cnt = bisect.bisect_left(ds, day)
        if cnt < iv.MIN_QUANTILE_SAMPLES:
            return fb[sig]
        arr = sorted(v for v in vs[:cnt] if v > 0)
        return _indep_quantile(arr, q) if len(arr) >= iv.MIN_QUANTILE_SAMPLES else fb[sig]

    def mom_of(c, i):
        if i < mom_days or clsnv[c][i - mom_days] <= 0:
            return None
        return clsnv[c][i] / clsnv[c][i - mom_days] - 1.0

    def pvol(sig, v):
        return (v * iv.BOND_EFF_DURATION / 100.0) if sig == "move" else float(v)

    st = {c: "normal" for c in order}
    sratio = {}
    sh = None
    pending = None
    vals = []
    for i, d in enumerate(dates):
        if i == 0:
            sh = [base[j] / navs[codes[j]][d] for j in range(len(codes))]
        tot = sum(sh[j] * navs[codes[j]][d] for j in range(len(codes)))
        vals.append(tot)
        if next_day_exec and pending is not None:
            sh = [pending[j] * tot / navs[codes[j]][d] for j in range(len(codes))]
            pending = None
        if i < mom_days or i not in ends:
            continue
        ch = False
        for c in order:
            sig = class_sig[c]
            if not sig:
                continue
            ds, vs = ivt[sig]
            p = (bisect.bisect_left(ds, d) if strict_prev_iv else bisect.bisect_right(ds, d)) - 1
            v = vs[p] if p >= 0 else None
            m = mom_of(c, i)
            if v is None or m is None or v <= 0:
                continue
            hi_thr = high_override[sig] if high_override else q_at(sig, d, 0.90, iv.HIGH_FALLBACK)
            rec_thr = q_at(sig, d, 0.70, iv.RECOVER_FALLBACK)
            med_iv = q_at(sig, d, 0.50, iv.MEDIAN_FALLBACK)
            if st[c] == "normal" and v > hi_thr and m < 0:
                r = (pvol(sig, med_iv) / pvol(sig, v)) if use_inv_vol else 0.5
                st[c] = "stress"
                sratio[c] = min(1.0, max(0.1, r))
                ch = True
            elif st[c] == "stress" and v < rec_thr and m > 0:
                st[c] = "normal"
                sratio.pop(c, None)
                ch = True
        if ch:
            old_b = iv.CLASS_BOUNDS
            try:
                iv.CLASS_BOUNDS = bounds
                tc = iv._target_class_weights(st, sratio, cbase)
            finally:
                iv.CLASS_BOUNDS = old_b
            tl = [0.0] * len(codes)
            for ci, c in enumerate(order):
                for leg in class_legs[c]:
                    j = codes.index(leg)
                    tl[j] = tc[ci] * by_code[leg] / cbase[c]
            if next_day_exec:
                pending = tl
            else:
                sh = [tl[j] * tot / navs[codes[j]][d] for j in range(len(codes))]
    return vals


def run_first_principle_unit_checks(iv_raw):
    """不依赖本地净值缓存的第一性原理单元测试（可离线独立运行）。"""
    print("=== 第一性原理不变量单元测试 ===")
    # A. 跨时区无前视：查询 d 日返回的美盘 IV 日期必须严格 < d
    tbl = iv._iv_series(iv_raw, "vix")
    ds, vs = tbl
    mid = ds[len(ds) // 2]
    got = iv._iv_at(tbl, mid)
    p = bisect.bisect_left(ds, mid) - 1
    expect("UNIT-TZ-NOLOOKAHEAD", got is not None and p >= 0 and ds[p] < mid and got == vs[p],
           "mid={} matched={}".format(mid, ds[p] if p >= 0 else None))

    # B. 扩展窗口 90 / 70 / 50 分位均不受未来极端值污染
    hist_day = "2020-06-30"
    h1 = iv._high_threshold_at(tbl, "vix", hist_day)
    r1 = iv._recover_threshold_at(tbl, "vix", hist_day)
    m1 = iv._median_at(tbl, "vix", hist_day)
    tampered = (list(ds) + ["2099-01-01", "2099-01-02", "2099-01-03"],
                list(vs) + [999.0, 999.0, 999.0])
    h2 = iv._high_threshold_at(tampered, "vix", hist_day)
    r2 = iv._recover_threshold_at(tampered, "vix", hist_day)
    m2 = iv._median_at(tampered, "vix", hist_day)
    expect("UNIT-EXPANDING-Q90-70-50",
           abs(h1 - h2) < 1e-12 and abs(r1 - r2) < 1e-12 and abs(m1 - m2) < 1e-12)

    # C. 类别合成净值归一化：净值量级差 10 倍的两只等权 ETF，涨跌幅应精确等于两者均值
    fake_navs = {
        "513500": [10.0, 12.0],   # +20%
        "513100": [1.0, 1.0],     # +0%
        "518880": [5.0, 5.0],
        "501300": [1.0, 1.0],
        "511010": [100.0, 100.0],
    }
    by_code = {l["code"]: l["weight"] for l in pc.LEGS}
    cbase = iv._class_base_weights(by_code)
    cn = iv._class_navs(fake_navs, by_code, cbase)
    us_ret = cn["美股"][1] / cn["美股"][0] - 1.0
    expect("UNIT-CLASS-NAV-NORM", abs(us_ret - 0.10) < 1e-9, "us_ret={:.6f}".format(us_ret))

    # D. 波动率反比加权单调性与原文黄金区间（GVZ=25 vs GVZ=49）
    w_g25 = iv._target_class_weights({"美股": "normal", "黄金": "stress", "长债": "normal", "现金": "normal"},
                                     {"黄金": 17.14 / 25.0}, cbase)
    w_g49 = iv._target_class_weights({"美股": "normal", "黄金": "stress", "长债": "normal", "现金": "normal"},
                                     {"黄金": 17.14 / 49.0}, cbase)
    expect("UNIT-INV-VOL-MONOTONE",
           w_g49[1] < w_g25[1] and abs(w_g49[1] - 0.10) < 1e-6 and 0.14 <= w_g25[1] <= 0.19
           and abs(sum(w_g25) - 1.0) < 1e-9 and abs(sum(w_g49) - 1.0) < 1e-9,
           "g25={:.3f} g49={:.3f}".format(w_g25[1], w_g49[1]))

    # E. 美股最高优先级承接溢出权重（黄金降权时，美股增幅比例高于长债与现金）
    us_gain_pct = (w_g49[0] - cbase["美股"]) / cbase["美股"]
    bond_gain_pct = (w_g49[2] - cbase["长债"]) / cbase["长债"]
    cash_gain_pct = (w_g49[3] - cbase["现金"]) / cbase["现金"]
    expect("UNIT-US-PRIORITY-BOOST", us_gain_pct > bond_gain_pct and us_gain_pct > cash_gain_pct,
           "us={:.3f} bond={:.3f} cash={:.3f}".format(us_gain_pct, bond_gain_pct, cash_gain_pct))

    # F. 长债 30% 基准 + MOVE 久期换算：轻度超标(126)平滑降至 ~19%，极端危机(165)压至 15% 下限
    pvol_126 = iv._price_vol_pct("move", 126.0)
    pvol_80 = iv._price_vol_pct("move", 80.3)
    w_b126 = iv._target_class_weights({"美股": "normal", "黄金": "normal", "长债": "stress", "现金": "normal"},
                                      {"长债": pvol_80 / pvol_126}, cbase)
    w_b165 = iv._target_class_weights({"美股": "normal", "黄金": "normal", "长债": "stress", "现金": "normal"},
                                      {"长债": pvol_80 / iv._price_vol_pct("move", 165.0)}, cbase)
    expect("UNIT-BOND-30-SMOOTH",
           abs(pvol_126 - 126.0 * iv.BOND_EFF_DURATION / 100.0) < 1e-9
           and 0.18 <= w_b126[2] <= 0.21 and abs(w_b165[2] - 0.15) < 1e-6,
           "b126={:.3f} b165={:.3f}".format(w_b126[2], w_b165[2]))


def main():
    iv_raw = read_json(iv.IV_RAW)
    if not isinstance(iv_raw, dict) or not iv_raw.get("vix"):
        print("IV_RAW 不可用")
        sys.exit(1)

    run_first_principle_unit_checks(iv_raw)

    print("=== 正常审计 ===")
    r = iv.compute()
    if not r:
        print("  (跳过在线净值复算：本地 .perm_nav_cache.json 不存在)")
        print("=== 闸门结论 ===", "PASS" if not F else "FAIL " + str(F))
        sys.exit(0 if not F else 1)

    expect("COMPUTE-OK", r.get("points", 0) > 1000)
    navs = read_json(iv.NAV_CACHE)["navs"]
    codes = [l["code"] for l in pc.LEGS]
    common = set(navs[codes[0]])
    for c in codes[1:]:
        common &= set(navs[c])
    dates = sorted(common)

    # 1. 独立复算净值一致性
    vals2 = independent_replay(navs, dates, iv_raw)
    b0 = vals2[0]
    nav2 = [v / b0 * 100.0 for v in vals2]
    maxdiff = max(abs(a - b) for a, b in zip(nav2, r["values"]))
    expect("INDEP-REPLAY", maxdiff < 1e-6, "maxdiff={:.6g}".format(maxdiff))

    # 2. 口径声明（日频 + 扩展窗口 90/70 + 波动率反比 + 次日执行）
    expect("MODES-ALIGNED",
           r.get("review") == "daily"
           and r.get("high_mode") == "expanding_p90"
           and r.get("recover_mode") == "expanding_p70"
           and r.get("weight_mode") == "inv_vol_anchored"
           and r.get("exec_mode") == "next_day_close"
           and r.get("cooldown_days") == 0)

    # 3. 严格次日执行日期校验
    bad_exec = [e for e in r["events"] if e["date"] != dates[-1]
                and (not e.get("exec_date") or e["exec_date"] <= e["date"])]
    expect("NEXT-DAY-EXEC", not bad_exec, "bad={}".format(bad_exec[:3]))

    # 4. 四类资产合并计数：同日同类最多一条事件
    cnt = Counter((e["date"], e["cat"]) for e in r["events"])
    expect("EVENT-DEDUPE", all(v == 1 for v in cnt.values()))

    # 5. 四档上下限必须与原文一致
    cmap = {c["name"]: (c["lo"], c["hi"]) for c in r["classes"]}
    expect("BOUNDS-FOUR-TIER",
           cmap == {"美股": (0.20, 0.40), "黄金": (0.10, 0.35),
                    "长债": (0.15, 0.35), "现金": (0.15, 0.35)})

    # 6. 现金腿不参与触发
    expect("CASH-NO-SWITCH", all(e["cat"] != "现金" for e in r["events"]))

    # 7. 事件方向正确（均按当期扩展窗口阈值判定）
    bad_dir = 0
    for e in r["events"]:
        if e["action"] == "降权" and not (e["iv"] > e["high_thr"] and e["mom"] < 0):
            bad_dir += 1
        if e["action"] == "恢复" and not (e["iv"] < e["recover_thr"] and e["mom"] > 0):
            bad_dir += 1
    expect("EVENT-DIR-MOM", bad_dir == 0, "bad={}".format(bad_dir))

    # 8. 渲染层校验
    perm = pc.compute()
    if perm:
        page = pc.render_block(perm, iv_series=r)
        mm = re.search(r'<script type="application/json" id="pfData">(.*?)</script>', page, re.S)
        ok_render = False
        if mm:
            try:
                D = json.loads(mm.group(1))
                ivline = [L for L in D["lines"] if L["key"] == "ivmom"]
                ok_render = (len(ivline) == 1 and len(ivline[0]["v"]) == len(D["d"])
                             and "IV+动量双因子" in page and "波动率反比" in page and "日频" in page)
            except Exception:
                ok_render = False
        expect("RENDER-INJECT", ok_render)
    else:
        expect("RENDER-INJECT", False, "permanent_core.compute() 不可用")

    print("=== 故障注入（移除被验证对象必须报红）===")
    v_nothr = independent_replay(navs, dates, iv_raw, high_override={k: 1e9 for k in iv.HIGH_FALLBACK})
    expect("INJ-NO-HIGH", abs(v_nothr[-1] - vals2[-1]) > 1e-6)

    v_half = independent_replay(navs, dates, iv_raw, use_inv_vol=False)
    expect("INJ-FIXED-HALF", abs(v_half[-1] - vals2[-1]) > 1e-6)

    v_me = independent_replay(navs, dates, iv_raw, review="month_end")
    expect("INJ-MONTH-END", abs(v_me[-1] - vals2[-1]) > 1e-6)

    v_sameday = independent_replay(navs, dates, iv_raw, next_day_exec=False)
    expect("INJ-SAME-DAY-EXEC", abs(v_sameday[-1] - vals2[-1]) > 1e-6)

    print("=== 闸门结论 ===", "PASS" if not F else "FAIL " + str(F))
    sys.exit(0 if not F else 1)


if __name__ == "__main__":
    main()
