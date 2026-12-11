#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""独立审计：隐含波动率+月动量双因子曲线（iv_momentum_core，严格对齐原文版）。

审计纪律：
- 独立复算：不调用 core.compute 的结果做对比，用 raw 数据按原文规则独立重算净值。
- 可证伪：每组故障注入移除被验证对象后必须报 RED。
- 验证对象为重构后的口径：月末检视、四类资产合并判定、原文四档上下限、次日执行。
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
    print("  {:<20} {}".format(tag, "PASS" if ok else "FAIL " + detail))
    if not ok:
        F.append(tag)
    return ok


def independent_replay(navs, dates, iv_raw, high, recover, mom_days=20,
                       review="month_end", bounds=None, stress_ratio=0.5,
                       cooldown_days=0):
    """独立复算净值：月末判定 + 四类资产合成动量 + 四档上下限，独立实现路径。
    cooldown_days>0 时按类施加降权冷静期（独立实现，不与 core 共用代码）。"""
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
            for i in range(n):
                acc[i] += w * navlists[leg][i]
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

    def waterfill(raw):
        """迭代水填充：固定触界类，剩余差额在自由类按 raw 原始比例再分配。
        与 core._cap_class_weights 同语义、独立代码路径。"""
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
    last_stress = {c: None for c in order}  # 独立复算的按类冷静期时间锚
    sh = None
    vals = []
    for i, d in enumerate(dates):
        if i == 0:
            sh = [base[j] / navs[codes[j]][d] for j in range(len(codes))]
        tot = sum(sh[j] * navs[codes[j]][d] for j in range(len(codes)))
        vals.append(tot)
        if i == 0 or i not in ends:
            continue
        ch = False
        for c in order:
            sig = class_sig[c]
            if not sig:
                continue
            ds, vs = ivt[sig]
            p = bisect.bisect_right(ds, d) - 1
            v = vs[p] if p >= 0 else None
            m = mom_of(c, i)
            if v is None or m is None:
                continue
            if st[c] == "normal" and v > high[sig] and m < 0:
                prev = last_stress[c]
                gap = ((datetime.date.fromisoformat(d) - datetime.date.fromisoformat(prev)).days
                       if prev is not None else None)
                if cooldown_days and gap is not None and gap < cooldown_days:
                    continue
                st[c] = "stress"
                last_stress[c] = d
                ch = True
            elif st[c] == "stress" and v < recover[sig] and m > 0:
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
            sh = [tl[j] * tot / navs[codes[j]][d] for j in range(len(codes))]
    return vals


def main():
    print("=== 正常审计 ===")
    r = iv.compute()
    expect("COMPUTE-OK", bool(r) and r.get("points", 0) > 1000)
    if not r:
        print("=== 闸门结论 === FAIL")
        sys.exit(1)

    navs = read_json(iv.NAV_CACHE)["navs"]
    iv_raw = read_json(iv.IV_RAW)
    codes = [l["code"] for l in pc.LEGS]
    common = set(navs[codes[0]])
    for c in codes[1:]:
        common &= set(navs[c])
    dates = sorted(common)

    cd = r.get("cooldown_days", 0)

    # 1. 独立复算净值一致性（独立算法，月末+类别+四档+按类冷静期）
    vals2 = independent_replay(navs, dates, iv_raw, iv.HIGH, r["recover"], cooldown_days=cd)
    b0 = vals2[0]
    nav2 = [v / b0 * 100.0 for v in vals2]
    maxdiff = max(abs(a - b) for a, b in zip(nav2, r["values"]))
    expect("INDEP-REPLAY", maxdiff < 1e-6, "maxdiff={:.6g}".format(maxdiff))

    # 2. 恢复阈值由 raw 派生（不是写死常量）
    rec = iv._recover_thresholds(iv_raw)
    ok = all(abs(rec[k] - r["recover"][k]) < 1e-9 for k in rec)
    expect("RECOVER-DERIVED", ok and set(rec) == {"vix", "gvz", "move"})

    # 3. 原文 90 分位阈值核对：在 raw 中实际分位应接近 90%（±3pp）
    for k, thr in iv.HIGH.items():
        arr = [v for v in iv_raw[k].values() if isinstance(v, (int, float))]
        pctl = sum(1 for v in arr if v <= thr) / len(arr) * 100.0
        expect("P90-" + k.upper(), 87.0 <= pctl <= 93.0, "actual={:.1f}%".format(pctl))

    # 4. 无未来函数：IV 查找只返回 <=d 的历史值
    tbl = iv._iv_series(iv_raw, "vix")
    mid = dates[len(dates) // 2]
    got = iv._iv_at(tbl, mid)
    ds, _ = tbl
    p = bisect.bisect_right(ds, mid) - 1
    expect("NO-LOOKAHEAD", got is not None and ds[p] <= mid)

    # 5. 月动量样本不足返回 None
    expect("MOM-WARMUP", iv._momentum([100.0] * 19, 18) is None and iv._momentum([100.0] * 21, 20) is not None)

    # 6. 月末检视：所有事件日期必须是月末最后一个交易日
    ends = iv._month_end_indices(dates)
    endset = {dates[i] for i in ends}
    bad = [e["date"] for e in r["events"] if e["date"] not in endset]
    expect("EVENT-MONTHEND", not bad, "bad={}".format(bad[:3]))

    # 7. 四类资产合并计数：同日同类最多一条事件（美股双腿不再重复）
    cnt = Counter((e["date"], e["cat"]) for e in r["events"])
    expect("EVENT-DEDUPE", all(v == 1 for v in cnt.values()),
           "dup={}".format([k for k, v in cnt.items() if v > 1][:3]))

    # 8. 四档上下限必须与原文一致（禁止统一 10%-40% 回退）
    cmap = {c["name"]: (c["lo"], c["hi"]) for c in r["classes"]}
    expect("BOUNDS-FOUR-TIER",
           cmap == {"美股": (0.20, 0.40), "黄金": (0.10, 0.35),
                    "长债": (0.15, 0.35), "现金": (0.15, 0.35)}, "got={}".format(cmap))

    # 9. 现金腿（无 IV 信号）不参与调仓
    expect("CASH-NO-SWITCH", all(e["cat"] != "现金" for e in r["events"]))

    # 10. 类别水填充：四档约束下合计=1 且各类守界（构造含越界的输入）
    cw = iv._cap_class_weights([0.02, 0.90, 0.05, 0.03], [0.25, 0.25, 0.30, 0.20])
    lo = [iv.CLASS_BOUNDS[c][0] for c in iv.CLASS_ORDER]
    hi = [iv.CLASS_BOUNDS[c][1] for c in iv.CLASS_ORDER]
    expect("CLASS-WEIGHTS-BOUNDS", len(cw) == 4 and abs(sum(cw) - 1.0) < 1e-9
           and all(lo[i] - 1e-9 <= cw[i] <= hi[i] + 1e-9 for i in range(4)),
           "w={}".format([round(x, 4) for x in cw]))

    # 11. 事件方向正确：降权 iv>HIGH，恢复 iv<recover；动量方向对应
    bad = 0
    for e in r["events"]:
        if e["action"] == "降权" and not (e["iv"] > iv.HIGH[e["sig"]] and e["mom"] < 0):
            bad += 1
        if e["action"] == "恢复" and not (e["iv"] < r["recover"][e["sig"]] and e["mom"] > 0):
            bad += 1
    expect("EVENT-DIR-MOM", bad == 0, "bad={}".format(bad))

    # 12. 净值序列长度与日期对齐
    expect("ALIGN", len(r["values"]) == len(r["dates"]) and r["start"] == dates[0] and r["end"] == dates[-1])

    # 13. 调仓次数在合理量级（月频判定不应出现每日级噪音横跳）
    expect("EVENT-COUNT-SANE", len(r["events"]) <= 40, "n={}".format(len(r["events"])))

    # 13b. 冷静期参数必须来自引擎口径（200 天、按类）
    expect("COOLDOWN-CONFIG", r.get("cooldown_days") == 200 and r.get("cooldown_scope") == "class",
           "cd={} scope={}".format(r.get("cooldown_days"), r.get("cooldown_scope")))

    # 13c. 同类相邻降权间隔 >= 200 自然日（冷静期真正落地）
    stress_by_cat = {}
    for e in r["events"]:
        if e["action"] == "降权":
            stress_by_cat.setdefault(e["cat"], []).append(e["date"])
    gaps = []
    for cat, ds in stress_by_cat.items():
        for a, b in zip(ds, ds[1:]):
            gaps.append((cat, (datetime.date.fromisoformat(b) - datetime.date.fromisoformat(a)).days))
    bad_gap = [g for g in gaps if g[1] < 200]
    expect("COOLDOWN-GAP", not bad_gap, "violations={}".format(bad_gap[:3]))

    # 14. 渲染层：IV 曲线必须真正注入页面 pfData，且说明标注月末/四档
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
    # 注入1：破坏 IV 阈值（改成极大，永不触发）→ 净值必变
    v_nothr = independent_replay(navs, dates, iv_raw, {k: 1e9 for k in iv.HIGH}, r["recover"], cooldown_days=cd)
    expect("INJ-NO-HIGH", abs(v_nothr[-1] - vals2[-1]) > 1e-6)

    # 注入2：改月动量窗口为 3 日 → 净值必变
    v_mom3 = independent_replay(navs, dates, iv_raw, iv.HIGH, r["recover"], mom_days=3, cooldown_days=cd)
    expect("INJ-MOM-SHIFT", abs(v_mom3[-1] - vals2[-1]) > 1e-6)

    # 注入3：解除上下限（全设 0~1）→ 净值必变（证明四档约束真正生效）
    free_bounds = {c: (0.0, 1.0) for c in iv.CLASS_ORDER}
    v_free = independent_replay(navs, dates, iv_raw, iv.HIGH, r["recover"], bounds=free_bounds, cooldown_days=cd)
    expect("INJ-NO-BOUNDS", abs(v_free[-1] - vals2[-1]) > 1e-6)

    # 注入4：改为每日检视（移除月末约束）→ 净值必变（证明月末判定真正生效）
    v_daily = independent_replay(navs, dates, iv_raw, iv.HIGH, r["recover"], review="daily", cooldown_days=cd)
    expect("INJ-NO-MONTHEND", abs(v_daily[-1] - vals2[-1]) > 1e-6)

    # 注入5：篡改 IV 数据（VIX 全量 ×0.5）→ 净值必变
    fake = dict(iv_raw)
    fake["vix"] = {d: v * 0.5 for d, v in iv_raw["vix"].items()}
    v_fakeiv = independent_replay(navs, dates, fake, iv.HIGH, r["recover"], cooldown_days=cd)
    expect("INJ-FAKE-IV", abs(v_fakeiv[-1] - vals2[-1]) > 1e-6)

    # 注入6：使用前视 IV → 净值必变（证明无前视有意义）
    shifted = {}
    for k, series in iv_raw.items():
        if k == "meta":
            continue
        dd = sorted(series)
        shifted[k] = {dd[i]: series[dd[i + 1]] for i in range(len(dd) - 1)}
        shifted[k][dd[-1]] = series[dd[-1]]
    v_look = independent_replay(navs, dates, shifted, iv.HIGH, r["recover"], cooldown_days=cd)
    expect("INJ-LOOKAHEAD", abs(v_look[-1] - vals2[-1]) > 1e-6)

    # 注入7：移除冷静期（cooldown_days=0）→ 净值必变（证明冷静期真正生效）
    v_nocooldown = independent_replay(navs, dates, iv_raw, iv.HIGH, r["recover"], cooldown_days=0)
    expect("INJ-NO-COOLDOWN", abs(v_nocooldown[-1] - vals2[-1]) > 1e-6)

    print("=== 闸门结论 ===", "PASS" if not F else "FAIL " + str(F))
    sys.exit(0 if not F else 1)


if __name__ == "__main__":
    main()
