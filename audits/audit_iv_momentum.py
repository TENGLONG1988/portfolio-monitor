#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""独立审计：隐含波动率+月动量双因子曲线（MA5 + 扩展窗口 p95/p70 + 局部泊车短债现金 + 20 日冷却期）。

审计纪律：
- 独立复算：不调用 core.compute 的结果做对比，用 raw 数据独立重算净值。
- 第一性原理不变量：
  1. 跨时区无前视：境内 d 日判定严格取 < d 的最近 5 个美盘收盘 IV 均值（IV_MA5）。
  2. 扩展窗口 95/70 分位：历史 t 日的分位阈值仅依赖 < t 数据，向未来追加极端值不得改变历史阈值。
  3. 类别净值归一化：美股双腿先按首日归一化再加权，不受绝对净值量级扭曲。
  4. 局部泊车守恒：触发单类降权/恢复时，总市值守恒，其他未触发健康资产份额与市值严格不变。
  5. 两态低频防抖 + 严格次日执行：单类状态切换后强制冷却 20 交易日，次日 d+1 收盘净值执行换仓。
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
    print("  {:<26} {}".format(tag, "PASS" if ok else "FAIL " + detail))
    if not ok:
        F.append(tag)
    return ok


def _indep_quantile(sorted_vals, q):
    n = len(sorted_vals)
    pos = (n - 1) * q
    lo = int(pos)
    hi = min(lo + 1, n - 1)
    return sorted_vals[lo] * (1.0 - (pos - lo)) + sorted_vals[hi] * (pos - lo)


def independent_replay(navs, dates, iv_raw, mom_days=20, iv_ma=None, cooldown=None,
                       next_day_exec=True, strict_prev_iv=True,
                       review="daily", high_override=None):
    """独立复算净值：日频监测 + <d 美盘 IV_MA5 + 扩展窗口 95/70 分位 + 局部泊车现金 + 次日执行。"""
    iv_ma = iv.IV_MA_DAYS if iv_ma is None else iv_ma
    cooldown = iv.COOLDOWN_DAYS if cooldown is None else cooldown
    codes = [l["code"] for l in pc.LEGS]
    by_code = {l["code"]: l["weight"] for l in pc.LEGS}
    order = iv.CLASS_ORDER
    class_legs = iv.CLASS_LEGS
    class_sig = iv.CLASS_SIG
    cbase = {c: sum(by_code[x] for x in class_legs[c]) for c in order}
    base = [by_code[c] for c in codes]
    cash_j = codes.index(iv.SHORT_LEG)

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

    def q_at(sig, day, q, fb=None):
        ds, vs = ivt[sig]
        cnt = bisect.bisect_left(ds, day)
        if cnt < iv.MIN_QUANTILE_SAMPLES:
            return None
        arr = sorted(v for v in vs[:cnt] if v > 0)
        return _indep_quantile(arr, q) if len(arr) >= iv.MIN_QUANTILE_SAMPLES else None

    def iv_val(sig, day):
        ds, vs = ivt[sig]
        cnt = bisect.bisect_left(ds, day) if strict_prev_iv else bisect.bisect_right(ds, day)
        if cnt < iv_ma:
            return None
        return sum(vs[cnt - iv_ma:cnt]) / float(iv_ma)

    def mom_of(c, i):
        if i < mom_days or clsnv[c][i - mom_days] <= 0:
            return None
        return clsnv[c][i] / clsnv[c][i - mom_days] - 1.0

    def apply_park(mkt, actions):
        nm = list(mkt)
        tot = sum(nm)
        for c, act in actions:
            legs = class_legs[c]
            cur_mv = sum(nm[codes.index(lg)] for lg in legs)
            if act == "降权":
                tgt_mv = iv.STRESS_TARGET[c] * tot
                if cur_mv > tgt_mv and cur_mv > 0:
                    diff = cur_mv - tgt_mv
                    sc = tgt_mv / cur_mv
                    for lg in legs:
                        nm[codes.index(lg)] *= sc
                    cost = diff * 2.0 * iv.TRADE_COST_RATE
                    nm[cash_j] += max(0.0, diff - cost)
            else:
                tgt_mv = cbase[c] * tot
                if cur_mv < tgt_mv:
                    avail = max(0.0, nm[cash_j] - iv.CASH_MIN_FLOOR * tot)
                    need = min(tgt_mv - cur_mv, avail / (1.0 + 2.0 * iv.TRADE_COST_RATE))
                    for lg in legs:
                        nm[codes.index(lg)] += need * (by_code[lg] / cbase[c])
                    nm[cash_j] -= need * (1.0 + 2.0 * iv.TRADE_COST_RATE)
        return nm

    st = {c: "normal" for c in order}
    last_sw = {c: -10**9 for c in order}
    sh = None
    pending = None
    vals = []
    for i, d in enumerate(dates):
        if i == 0:
            sh = [base[j] / navs[codes[j]][d] for j in range(len(codes))]
        mkt = [sh[j] * navs[codes[j]][d] for j in range(len(codes))]
        tot = sum(mkt)
        vals.append(tot)
        if next_day_exec and pending is not None:
            nm = apply_park(mkt, pending)
            sh = [nm[j] / navs[codes[j]][d] for j in range(len(codes))]
            pending = None
        if i < mom_days or i not in ends:
            continue
        day_acts = []
        for c in order:
            sig = class_sig[c]
            if not sig or i - last_sw[c] < cooldown:
                continue
            v = iv_val(sig, d)
            m = mom_of(c, i)
            if v is None or m is None or v <= 0:
                continue
            hi_thr = high_override[sig] if high_override else q_at(sig, d, iv.HIGH_Q)
            rec_thr = q_at(sig, d, iv.RECOVER_Q)
            if hi_thr is None or rec_thr is None:
                continue
            if st[c] == "normal" and v > hi_thr and m < 0:
                st[c] = "stress"
                last_sw[c] = i
                day_acts.append((c, "降权"))
            elif st[c] == "stress" and v < rec_thr and m > 0:
                st[c] = "normal"
                last_sw[c] = i
                day_acts.append((c, "恢复"))
        if day_acts:
            if next_day_exec:
                pending = day_acts
            else:
                nm = apply_park(mkt, day_acts)
                sh = [nm[j] / navs[codes[j]][d] for j in range(len(codes))]
    return vals


def run_first_principle_unit_checks(iv_raw):
    """不依赖本地净值缓存的第一性原理单元测试（可离线独立运行）。"""
    print("=== 第一性原理不变量单元测试 ===")
    # A. 跨时区无前视：查询 d 日返回的美盘 IV 与 MA5 必须严格 < d
    tbl = iv._iv_series(iv_raw, "vix")
    ds, vs = tbl
    mid = ds[len(ds) // 2]
    got = iv._iv_at(tbl, mid)
    p = bisect.bisect_left(ds, mid) - 1
    ma5 = iv._iv_ma_at(tbl, mid, 5)
    exp_ma5 = sum(vs[p - 4:p + 1]) / 5.0
    expect("UNIT-TZ-NOLOOKAHEAD",
           got is not None and p >= 4 and ds[p] < mid and got == vs[p]
           and ma5 is not None and abs(ma5 - exp_ma5) < 1e-12)

    # B. 单日尖峰滤除：前 4 天 15.0 + 第 5 天尖峰 45.0，MA5 = 21.0 < p95(32.87)，不得误触发
    spike_tbl = (["2025-01-01", "2025-01-02", "2025-01-03", "2025-01-06", "2025-01-07"],
                 [15.0, 15.0, 15.0, 15.0, 45.0])
    ma_spike = iv._iv_ma_at(spike_tbl, "2025-01-08", 5)
    expect("UNIT-IV-MA5-FILTER", abs(ma_spike - 21.0) < 1e-12 and ma_spike < iv.HIGH_FALLBACK["vix"])

    # C. 扩展窗口 95 / 70 分位均不受未来极端值污染
    hist_day = "2020-06-30"
    h1 = iv._high_threshold_at(tbl, "vix", hist_day)
    r1 = iv._recover_threshold_at(tbl, "vix", hist_day)
    tampered = (list(ds) + ["2099-01-01", "2099-01-02", "2099-01-03"],
                list(vs) + [999.0, 999.0, 999.0])
    h2 = iv._high_threshold_at(tampered, "vix", hist_day)
    r2 = iv._recover_threshold_at(tampered, "vix", hist_day)
    expect("UNIT-EXPANDING-Q95-70",
           abs(h1 - h2) < 1e-12 and abs(r1 - r2) < 1e-12)

    # D. 类别合成净值归一化：净值量级差 10 倍的两只等权 ETF，涨跌幅应精确等于两者均值
    fake_navs = {
        "513500": [10.0, 12.0],
        "513100": [1.0, 1.0],
        "518880": [5.0, 5.0],
        "511260": [1.0, 1.0],
        "511010": [100.0, 100.0],
    }
    by_code = {l["code"]: l["weight"] for l in pc.LEGS}
    cbase = iv._class_base_weights(by_code)
    cn = iv._class_navs(fake_navs, by_code, cbase)
    us_ret = cn["美股"][1] / cn["美股"][0] - 1.0
    expect("UNIT-CLASS-NAV-NORM", abs(us_ret - 0.10) < 1e-9, "us_ret={:.6f}".format(us_ret))

    # E. 局部泊车守恒：黄金降权至 12.5% 时，美股与长债市值纹丝不动，释放资金全额进入短债现金且总值守恒
    codes = [l["code"] for l in pc.LEGS]
    mkt0 = [18.0, 18.0, 26.0, 24.0, 14.0]  # 美股已漂移至 36%，黄金 24%，长债 26%，现金 14%
    mkt1 = iv._apply_local_park(mkt0, codes, [("黄金", "降权")], by_code, cbase, cost_rate=0.0)
    mkt1_cost = iv._apply_local_park(mkt0, codes, [("黄金", "降权")], by_code, cbase)
    expect("UNIT-LOCAL-PARK-COST", sum(mkt1_cost) < sum(mkt0) and abs((sum(mkt0) - sum(mkt1_cost)) - 11.5 * 2 * iv.TRADE_COST_RATE) < 1e-6)
    expect("UNIT-NO-FALLBACK-LOOKAHEAD", iv._high_threshold_at((["2020-01-01"], [20.0]), "vix", "2020-01-02") is None)
    expect("UNIT-LOCAL-PARK-CONS",
           abs(sum(mkt1) - sum(mkt0)) < 1e-9
           and abs(mkt1[codes.index("513500")] - 18.0) < 1e-9
           and abs(mkt1[codes.index("513100")] - 18.0) < 1e-9
           and abs(mkt1[codes.index("511260")] - 26.0) < 1e-9
           and abs(mkt1[codes.index("518880")] - 12.5) < 1e-9
           and abs(mkt1[codes.index("511010")] - 25.5) < 1e-9,
           "mkt1={}".format([round(x, 2) for x in mkt1]))

    # F. 20 交易日单类短防抖冷却期生效
    expect("UNIT-COOLDOWN-20D", iv.COOLDOWN_DAYS == 20 and iv.IV_MA_DAYS == 5 and iv.HIGH_Q == 0.95)


def main():
    iv_raw = read_json(iv.IV_RAW)
    if not isinstance(iv_raw, dict) or not iv_raw.get("vix"):
        print("IV_RAW 不可用")
        sys.exit(1)

    run_first_principle_unit_checks(iv_raw)

    print("=== 正常审计 ===")
    r = iv.compute()
    if not r:
        print("  [SKIP_NO_DATA] 跳过在线净值复算：本地 .perm_nav_cache.json 不存在")
        print("=== 闸门结论 ===", "SKIP_NO_DATA" if not F else "FAIL " + str(F))
        sys.exit(2 if not F else 1)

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

    # 2. 口径声明（日频 + MA5 + 扩展窗口 95/70 + 局部泊车 + 20日冷却期 + 次日执行）
    expect("MODES-ALIGNED",
           r.get("review") == "daily"
           and r.get("iv_ma_days") == 5
           and r.get("high_mode") == "expanding_p95"
           and r.get("recover_mode") == "expanding_p70"
           and r.get("weight_mode") == "local_cash_park"
           and r.get("exec_mode") == "next_day_close"
           and r.get("cooldown_days") == 20)

    # 3. 严格次日执行日期校验
    bad_exec = [e for e in r["events"] if e["date"] != dates[-1]
                and (not e.get("exec_date") or e["exec_date"] <= e["date"])]
    expect("NEXT-DAY-EXEC", not bad_exec, "bad={}".format(bad_exec[:3]))

    # 4. 低频纪律校验（10 年调仓次数应显著低于旧版 40 次）
    expect("LOW-FREQ-DISCIPLINE", 4 <= len(r["events"]) <= 15, "events={}".format(len(r["events"])))

    # 5. 四类资产合并计数：同日同类最多一条事件
    cnt = Counter((e["date"], e["cat"]) for e in r["events"])
    expect("EVENT-DEDUPE", all(v == 1 for v in cnt.values()))

    # 6. 四档上下限必须与原文一致
    cmap = {c["name"]: (c["lo"], c["hi"]) for c in r["classes"]}
    expect("BOUNDS-FOUR-TIER",
           cmap == {"美股": (0.20, 0.40), "黄金": (0.10, 0.35),
                    "长债": (0.15, 0.35), "现金": (0.15, 0.35)})

    # 7. 现金腿不参与触发
    expect("BOND-CASH-NO-SWITCH", all(e["cat"] not in ("现金", "长债") for e in r["events"]))

    # 8. 事件方向正确（均按当期扩展窗口阈值判定）
    bad_dir = 0
    for e in r["events"]:
        if e["action"] == "降权" and not (e["iv"] > e["high_thr"] and e["mom"] < 0):
            bad_dir += 1
        if e["action"] == "恢复" and not (e["iv"] < e["recover_thr"] and e["mom"] > 0):
            bad_dir += 1
    expect("EVENT-DIR-MOM", bad_dir == 0, "bad={}".format(bad_dir))

    # 9. 渲染层校验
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
                             and "IV+动量双因子" in page and "95 分位" in page and "泊车" in page)
            except Exception:
                ok_render = False
        expect("RENDER-INJECT", ok_render)
    else:
        expect("RENDER-INJECT", False, "permanent_core.compute() 不可用")

    print("=== 故障注入（移除被验证对象必须报红）===")
    v_nothr = independent_replay(navs, dates, iv_raw, high_override={k: 1e9 for k in iv.HIGH_FALLBACK})
    expect("INJ-NO-HIGH", abs(v_nothr[-1] - vals2[-1]) > 1e-6)

    v_noma5 = independent_replay(navs, dates, iv_raw, iv_ma=1)
    expect("INJ-NO-MA5", abs(v_noma5[-1] - vals2[-1]) > 1e-6)

    v_me = independent_replay(navs, dates, iv_raw, review="month_end")
    expect("INJ-MONTH-END", abs(v_me[-1] - vals2[-1]) > 1e-6)

    v_sameday = independent_replay(navs, dates, iv_raw, next_day_exec=False)
    expect("INJ-SAME-DAY-EXEC", abs(v_sameday[-1] - vals2[-1]) > 1e-6)

    print("=== 闸门结论 ===", "PASS" if not F else "FAIL " + str(F))
    sys.exit(0 if not F else 1)


if __name__ == "__main__":
    main()
