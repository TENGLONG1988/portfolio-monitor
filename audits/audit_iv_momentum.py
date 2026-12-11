#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""独立审计：隐含波动率+月动量双因子曲线（iv_momentum_core，第一性原理无前视版）。

审计纪律：
- 独立复算：不调用 core.compute 的结果做对比，用 raw 数据独立重算净值。
- 第一性原理不变量：
  1. 跨时区无前视：境内 d 日判定严格取 < d 的前一日美盘收盘 IV。
  2. 扩展窗口恢复阈值：历史 t 日的 70 分位仅依赖 < t 数据，向未来追加极端值不得改变历史阈值。
  3. 类别净值归一化：美股双腿先按首日归一化再加权，不受绝对净值量级扭曲。
  4. 严格次日执行：月末 d 日收盘生成目标权重，次日 d+1 收盘净值执行换仓。
- 可证伪：每组故障注入移除被验证对象后必须报 RED。
"""
import bisect
import datetime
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
    print("  {:<22} {}".format(tag, "PASS" if ok else "FAIL " + detail))
    if not ok:
        F.append(tag)
    return ok


def _indep_quantile(sorted_vals, q=0.70):
    n = len(sorted_vals)
    pos = (n - 1) * q
    lo = int(pos)
    hi = min(lo + 1, n - 1)
    return sorted_vals[lo] * (1.0 - (pos - lo)) + sorted_vals[hi] * (pos - lo)


def independent_replay(navs, dates, iv_raw, high, mom_days=20,
                       review="month_end", bounds=None, stress_ratio=0.5,
                       cooldown_days=0, next_day_exec=True, strict_prev_iv=True):
    """独立复算净值：严格 <d 美盘 IV + 扩展窗口 70 分位 + 归一化类别动量 + 次日执行。"""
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
        ends = set()
        for i in range(n - 1):
            if dates[i][:7] != dates[i + 1][:7]:
                ends.add(i)
        if n:
            ends.add(n - 1)
    else:
        ends = set(range(n))

    def mom_of(c, i):
        if i < mom_days or clsnv[c][i - mom_days] <= 0:
            return None
        return clsnv[c][i] / clsnv[c][i - mom_days] - 1.0

    def rec_at(sig, day):
        ds, vs = ivt[sig]
        cnt = bisect.bisect_left(ds, day)
        if cnt < iv.MIN_QUANTILE_SAMPLES:
            return iv.RECOVER_FALLBACK[sig]
        arr = sorted(v for v in vs[:cnt] if v > 0)
        return _indep_quantile(arr, 0.70) if len(arr) >= iv.MIN_QUANTILE_SAMPLES else iv.RECOVER_FALLBACK[sig]

    def waterfill(raw):
        m = len(order)
        lo = [bounds[c][0] for c in order]
        hi = [bounds[c][1] for c in order]
        w = [float(x) for x in raw]
        for _ in range(m * 4 + 8):
            if abs(sum(w) - 1.0) < 1e-12 and all(lo[i] - 1e-12 <= w[i] <= hi[i] + 1e-12 for i in range(m)):
                break
            fixed = [i for i in range(m) if w[i] <= lo[i] + 1e-12 or w[i] >= hi[i] - 1e-12]
            free = [i for i in range(m) if i not in fixed]
            if not free:
                break
            remain = 1.0 - sum(w[i] for i in fixed)
            frs = sum(max(raw[i], 1e-12) for i in free)
            for i in free:
                w[i] = remain * max(raw[i], 1e-12) / frs if frs > 0 else remain / len(free)
            w = [max(lo[i], min(hi[i], w[i])) for i in range(m)]
        s = sum(w)
        cand = [x / s for x in w] if s > 0 else list(base)
        if all(lo[i] - 1e-9 <= cand[i] <= hi[i] + 1e-9 for i in range(m)):
            return cand
        extra = max(0.0, 1.0 - sum(lo))
        span = sum(hi[i] - lo[i] for i in range(m))
        return [lo[i] + extra * (hi[i] - lo[i]) / span for i in range(m)] if span > 0 else list(base)

    st = {c: "normal" for c in order}
    last_stress = {c: None for c in order}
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
        if i == 0 or i not in ends:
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
            if v is None or m is None:
                continue
            rec_thr = rec_at(sig, d)
            if st[c] == "normal" and v > high[sig] and m < 0:
                prev = last_stress[c]
                gap = ((datetime.date.fromisoformat(d) - datetime.date.fromisoformat(prev)).days
                       if prev is not None else None)
                if cooldown_days and gap is not None and gap < cooldown_days:
                    continue
                st[c] = "stress"
                last_stress[c] = d
                ch = True
            elif st[c] == "stress" and v < rec_thr and m > 0:
                st[c] = "normal"
                ch = True
        if ch:
            raw = [cbase[c] * stress_ratio if st[c] == "stress" else cbase[c] for c in order]
            tc = waterfill(raw)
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

    # B. 扩展窗口 70 分位不受未来极端值污染
    hist_day = "2020-06-30"
    r1 = iv._recover_threshold_at(tbl, "vix", hist_day)
    tampered_ds = list(ds) + ["2099-01-01", "2099-01-02", "2099-01-03"]
    tampered_vs = list(vs) + [999.0, 999.0, 999.0]
    r2 = iv._recover_threshold_at((tampered_ds, tampered_vs), "vix", hist_day)
    expect("UNIT-EXPANDING-P70", abs(r1 - r2) < 1e-12, "r1={} r2={}".format(r1, r2))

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
    cd = r.get("cooldown_days", 0)

    # 1. 独立复算净值一致性
    vals2 = independent_replay(navs, dates, iv_raw, iv.HIGH, cooldown_days=cd)
    b0 = vals2[0]
    nav2 = [v / b0 * 100.0 for v in vals2]
    maxdiff = max(abs(a - b) for a, b in zip(nav2, r["values"]))
    expect("INDEP-REPLAY", maxdiff < 1e-6, "maxdiff={:.6g}".format(maxdiff))

    # 2. 扩展窗口恢复阈值派生与口径声明
    expect("RECOVER-MODE", r.get("recover_mode") == "expanding_p70"
           and r.get("exec_mode") == "next_day_close")

    # 3. 原文 90 分位阈值核对：在 raw 中实际分位应接近 90%（±3pp）
    for k, thr in iv.HIGH.items():
        arr = [v for v in iv_raw[k].values() if isinstance(v, (int, float))]
        pctl = sum(1 for v in arr if v <= thr) / len(arr) * 100.0
        expect("P90-" + k.upper(), 87.0 <= pctl <= 93.0, "actual={:.1f}%".format(pctl))

    # 4. 严格跨时区无前视
    tbl = iv._iv_series(iv_raw, "vix")
    mid = dates[len(dates) // 2]
    got = iv._iv_at(tbl, mid)
    ds, _ = tbl
    p = bisect.bisect_left(ds, mid) - 1
    expect("NO-LOOKAHEAD", got is not None and ds[p] < mid)

    # 5. 月动量样本不足返回 None
    expect("MOM-WARMUP", iv._momentum([100.0] * 19, 18) is None and iv._momentum([100.0] * 21, 20) is not None)

    # 6. 月末检视 + 次日执行日期校验
    ends = iv._month_end_indices(dates)
    endset = {dates[i] for i in ends}
    bad = [e["date"] for e in r["events"] if e["date"] not in endset]
    expect("EVENT-MONTHEND", not bad, "bad={}".format(bad[:3]))
    bad_exec = [e for e in r["events"] if e["date"] != dates[-1]
                and (not e.get("exec_date") or e["exec_date"] <= e["date"])]
    expect("NEXT-DAY-EXEC", not bad_exec, "bad={}".format(bad_exec[:3]))

    # 7. 四类资产合并计数：同日同类最多一条事件
    cnt = Counter((e["date"], e["cat"]) for e in r["events"])
    expect("EVENT-DEDUPE", all(v == 1 for v in cnt.values()))

    # 8. 四档上下限必须与原文一致
    cmap = {c["name"]: (c["lo"], c["hi"]) for c in r["classes"]}
    expect("BOUNDS-FOUR-TIER",
           cmap == {"美股": (0.20, 0.40), "黄金": (0.10, 0.35),
                    "长债": (0.15, 0.35), "现金": (0.15, 0.35)})

    # 9. 现金腿不参与调仓
    expect("CASH-NO-SWITCH", all(e["cat"] != "现金" for e in r["events"]))

    # 10. 类别水填充
    cw = iv._cap_class_weights([0.02, 0.90, 0.05, 0.03], [0.25, 0.25, 0.30, 0.20])
    lo = [iv.CLASS_BOUNDS[c][0] for c in iv.CLASS_ORDER]
    hi = [iv.CLASS_BOUNDS[c][1] for c in iv.CLASS_ORDER]
    expect("CLASS-WEIGHTS-BOUNDS", len(cw) == 4 and abs(sum(cw) - 1.0) < 1e-9
           and all(lo[i] - 1e-9 <= cw[i] <= hi[i] + 1e-9 for i in range(4)))

    # 11. 事件方向正确（恢复采用当期扩展窗口阈值 recover_thr）
    bad_dir = 0
    for e in r["events"]:
        if e["action"] == "降权" and not (e["iv"] > iv.HIGH[e["sig"]] and e["mom"] < 0):
            bad_dir += 1
        if e["action"] == "恢复" and not (e["iv"] < e["recover_thr"] and e["mom"] > 0):
            bad_dir += 1
    expect("EVENT-DIR-MOM", bad_dir == 0, "bad={}".format(bad_dir))

    # 12. 净值序列长度与日期对齐
    expect("ALIGN", len(r["values"]) == len(r["dates"]) and r["start"] == dates[0] and r["end"] == dates[-1])

    # 13. 调仓次数与冷静期
    expect("EVENT-COUNT-SANE", len(r["events"]) <= 40, "n={}".format(len(r["events"])))
    expect("COOLDOWN-CONFIG", r.get("cooldown_days") == 200 and r.get("cooldown_scope") == "class")
    stress_by_cat = {}
    for e in r["events"]:
        if e["action"] == "降权":
            stress_by_cat.setdefault(e["cat"], []).append(e["date"])
    bad_gap = []
    for cat, ds_cat in stress_by_cat.items():
        for a, b in zip(ds_cat, ds_cat[1:]):
            gap = (datetime.date.fromisoformat(b) - datetime.date.fromisoformat(a)).days
            if gap < 200:
                bad_gap.append((cat, gap))
    expect("COOLDOWN-GAP", not bad_gap, "violations={}".format(bad_gap[:3]))

    # 14. 渲染层校验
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
                             and "IV+动量双因子" in page and "隐含波动率" in page
                             and "月末" in page and "四档" in page
                             and "冷静期" in page and "200 天" in page)
            except Exception:
                ok_render = False
        expect("RENDER-INJECT", ok_render)
    else:
        expect("RENDER-INJECT", False, "permanent_core.compute() 不可用")

    print("=== 故障注入（移除被验证对象必须报红）===")
    v_nothr = independent_replay(navs, dates, iv_raw, {k: 1e9 for k in iv.HIGH}, cooldown_days=cd)
    expect("INJ-NO-HIGH", abs(v_nothr[-1] - vals2[-1]) > 1e-6)

    v_mom3 = independent_replay(navs, dates, iv_raw, iv.HIGH, mom_days=3, cooldown_days=cd)
    expect("INJ-MOM-SHIFT", abs(v_mom3[-1] - vals2[-1]) > 1e-6)

    free_bounds = {c: (0.0, 1.0) for c in iv.CLASS_ORDER}
    v_free = independent_replay(navs, dates, iv_raw, iv.HIGH, bounds=free_bounds, cooldown_days=cd)
    expect("INJ-NO-BOUNDS", abs(v_free[-1] - vals2[-1]) > 1e-6)

    v_daily = independent_replay(navs, dates, iv_raw, iv.HIGH, review="daily", cooldown_days=cd)
    expect("INJ-NO-MONTHEND", abs(v_daily[-1] - vals2[-1]) > 1e-6)

    fake = dict(iv_raw)
    fake["vix"] = {d: v * 0.5 for d, v in iv_raw["vix"].items()}
    v_fakeiv = independent_replay(navs, dates, fake, iv.HIGH, cooldown_days=cd)
    expect("INJ-FAKE-IV", abs(v_fakeiv[-1] - vals2[-1]) > 1e-6)

    v_sameday = independent_replay(navs, dates, iv_raw, iv.HIGH, cooldown_days=cd, next_day_exec=False)
    expect("INJ-SAME-DAY-EXEC", abs(v_sameday[-1] - vals2[-1]) > 1e-6)

    v_nocooldown = independent_replay(navs, dates, iv_raw, iv.HIGH, cooldown_days=0)
    expect("INJ-NO-COOLDOWN", abs(v_nocooldown[-1] - vals2[-1]) > 1e-6)

    print("=== 闸门结论 ===", "PASS" if not F else "FAIL " + str(F))
    sys.exit(0 if not F else 1)


if __name__ == "__main__":
    main()
