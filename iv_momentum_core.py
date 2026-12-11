#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""永久组合 · 隐含波动率 + 月动量双因子调仓曲线（严格对齐原文版）。

规范源（微信原文）：
https://mp.weixin.qq.com/s/bguf7CO58QwhfOnrZTnQHw
（思哲与创富《重磅，全天候要进化了....》2026-07-02）

原文规则（2026-12-09 用户质疑调仓过多后，按原文逐条重构）：
- 决策单位：原文四类资产（美股 / 黄金 / 20年美债 / 短债现金），IV 与月动量按"资产类别"
  判定，不再逐只 ETF 独立计数。美股标普+纳指合并为一类，一次调仓记一条事件。
- 资产口径：沿用现有 5 只境内 ETF（用户 2026-12-09 裁决），四类映射为
    美股 = 513500 + 513100（合并基准 25%）→ 信号 VIX；
    黄金 = 518880（基准 25%）→ 信号 GVZ；
    长债 = 501300（基准 30%）→ 信号 MOVE；
    短债现金 = 511010（基准 20%）→ 原文无 IV 信号，保持基准。
- 检视频率：月末最后一个交易日判定（原文反复用"月动量"，波动率才是"实时监测"），
  判定后次日执行，无未来函数。
- 上下限：原文四档——美股 20%~40%、黄金 10%~35%、长债 15%~35%、短债现金 15%~35%；
  按资产类别约束，类别内按基准比例分到成员 ETF。
- IV 阈值：触发 IV > 90 分位（原文值 VIX 28.5 / GVZ 24.0 / MOVE 125.7）；
  恢复 IV < 70 分位（由 .iv_signals_raw.json 全量序列派生，非写死）。
- 原文"波动率超标但月动量仍正=轻度风险，保持基准"：仅 IV 超标不动手，须叠加动量转负。
"""
import bisect
import datetime
import json
import os

from cache_io import TTLCache, read_json
from metrics import RF, nav_stats

import permanent_core as pc

BASE = os.path.dirname(os.path.abspath(__file__))
IV_RAW = os.path.join(BASE, ".iv_signals_raw.json")
NAV_CACHE = os.path.join(BASE, ".perm_nav_cache.json")

# 原文 90 分位触发阈值（逐字来自原文）
HIGH = {"vix": 28.5, "gvz": 24.0, "move": 125.7}
# 70 分位恢复阈值 fallback（正常必由 raw 全量序列派生覆盖）
RECOVER_FALLBACK = {"vix": 21.48, "gvz": 19.65, "move": 99.50}

MOM_DAYS = 20                 # 月动量窗口（交易日，用户裁决）
STRESS_FLOOR_RATIO = 0.5      # 高度风险类别目标 = 类别基准 × 0.5，再受四档上下限约束
# 冷静期：同一类资产相邻两次「降权（应对）」至少间隔 200 自然日。
# 一对调仓 = 降权 + 其后的恢复（复位）；恢复无条件跟随，不受冷静期约束。
# 用户 2026-12-09 裁决「200 天内只能有一对两次调仓」；按资产类别各自计算，
# 避免把不同资产彼此独立的风险信号错误耦合（原文四类资产独立监测 IV）。
COOLDOWN_DAYS = 200

# 原文四类资产 → 现有 ETF 映射与上下限
CLASS_ORDER = ["美股", "黄金", "长债", "现金"]
CLASS_LEGS = {
    "美股": ["513500", "513100"],
    "黄金": ["518880"],
    "长债": ["501300"],
    "现金": ["511010"],
}
CLASS_SIG = {"美股": "vix", "黄金": "gvz", "长债": "move", "现金": None}
CLASS_BOUNDS = {
    "美股": (0.20, 0.40),
    "黄金": (0.10, 0.35),
    "长债": (0.15, 0.35),
    "现金": (0.15, 0.35),
}
SHORT_LEG = "511010"          # 短债现金腿：无 IV 信号，恒基准

_CACHE = TTLCache(ttl=1800)


def _recover_thresholds(iv_raw):
    """从全量 IV 序列派生 70 分位恢复阈值（事实源派生，不写死）。"""
    out = {}
    for k, series in iv_raw.items():
        if k == "meta" or not isinstance(series, dict):
            continue
        vals = sorted(v for v in series.values() if isinstance(v, (int, float)) and v > 0)
        if not vals:
            out[k] = RECOVER_FALLBACK[k]
            continue
        pos = (len(vals) - 1) * 0.70
        lo = int(pos)
        hi = min(lo + 1, len(vals) - 1)
        out[k] = vals[lo] * (1 - (pos - lo)) + vals[hi] * (pos - lo)
    return out


def _iv_series(iv_raw, key):
    """按日期排序的 (dates, values)，用于最近历史值查找（前向填充）。"""
    d = iv_raw.get(key, {})
    items = sorted((k, v) for k, v in d.items() if isinstance(v, (int, float)))
    return [x[0] for x in items], [x[1] for x in items]


def _iv_at(table, day):
    """取 d 日或之前最近的 IV 值；无历史返回 None（不前视）。"""
    ds, vs = table
    if not ds or day < ds[0]:
        return None
    i = bisect.bisect_right(ds, day) - 1
    return vs[i] if i >= 0 else None


def _momentum(nav_list, i):
    """截至 i 日（含）的近 20 交易日收益率；样本不足返回 None。"""
    if i < MOM_DAYS:
        return None
    prev = nav_list[i - MOM_DAYS]
    return None if prev <= 0 else nav_list[i] / prev - 1.0


def _month_end_indices(dates):
    """月末最后一个交易日的下标集合（含数据末日）。月动量只在月末判定。"""
    out = set()
    for i in range(len(dates) - 1):
        if dates[i][:7] != dates[i + 1][:7]:
            out.add(i)
    if dates:
        out.add(len(dates) - 1)
    return out


def _class_base_weights(base_by_code):
    """四类资产的基准权重 = 成员 ETF 基准权重之和。"""
    return {c: sum(base_by_code[leg] for leg in CLASS_LEGS[c]) for c in CLASS_ORDER}


def _class_navs(nav_lists, base_by_code, class_base):
    """资产类别的合成净值序列：成员按基准比例加权（类别内比例恒定）。"""
    out = {}
    for c in CLASS_ORDER:
        n = len(next(iter(nav_lists.values())))
        acc = [0.0] * n
        for leg in CLASS_LEGS[c]:
            w = base_by_code[leg] / class_base[c]
            seq = nav_lists[leg]
            for i in range(n):
                acc[i] += w * seq[i]
        out[c] = acc
    return out


def _cap_class_weights(raw, base):
    """把四类资产权重压进各自 [low, high] 且合计=1（迭代水填充）。"""
    lo = [CLASS_BOUNDS[c][0] for c in CLASS_ORDER]
    hi = [CLASS_BOUNDS[c][1] for c in CLASS_ORDER]
    n = len(CLASS_ORDER)
    w = [float(x) for x in raw]
    for _ in range(n * 4 + 8):
        if abs(sum(w) - 1.0) < 1e-12 and all(lo[i] - 1e-12 <= w[i] <= hi[i] + 1e-12 for i in range(n)):
            break
        fixed = [i for i in range(n) if w[i] <= lo[i] + 1e-12 or w[i] >= hi[i] - 1e-12]
        free = [i for i in range(n) if i not in fixed]
        if not free:
            break
        remain = 1.0 - sum(w[i] for i in fixed)
        frs = sum(max(raw[i], 1e-12) for i in free)
        for i in free:
            w[i] = remain * max(raw[i], 1e-12) / frs if frs > 0 else remain / len(free)
        w = [max(lo[i], min(hi[i], w[i])) for i in range(n)]
    # 归一化后仍守界才算成功；否则从下限出发按区间宽度分配余量（可行域必非空）
    s = sum(w)
    cand = [x / s for x in w] if s > 0 else list(base)
    if all(lo[i] - 1e-9 <= cand[i] <= hi[i] + 1e-9 for i in range(n)):
        return cand
    extra = max(0.0, 1.0 - sum(lo))
    span = sum(hi[i] - lo[i] for i in range(n))
    return [lo[i] + extra * (hi[i] - lo[i]) / span for i in range(n)] if span > 0 else list(base)


def compute(force=False):
    """返回双因子调仓曲线结果 dict；失败返回 None。线程安全 TTLCache。"""
    return _CACHE.get_or_compute(_compute_uncached, force=force)


def _compute_uncached():
    navs = read_json(NAV_CACHE)
    if not isinstance(navs, dict) or not isinstance(navs.get("navs"), dict):
        return None
    navs = navs["navs"]
    iv_raw = read_json(IV_RAW)
    if not isinstance(iv_raw, dict) or not iv_raw.get("vix"):
        return None

    codes = [l["code"] for l in pc.LEGS]
    if any(not isinstance(navs.get(c), dict) or not navs[c] for c in codes):
        return None
    common = set(navs[codes[0]])
    for c in codes[1:]:
        common &= set(navs[c])
    if len(common) < MOM_DAYS + 2:
        return None
    dates = sorted(common)

    base_by_code = {l["code"]: l["weight"] for l in pc.LEGS}
    base = [base_by_code[c] for c in codes]
    class_base = _class_base_weights(base_by_code)
    recover = _recover_thresholds(iv_raw)

    iv_tables = {k: _iv_series(iv_raw, k) for k in ("vix", "gvz", "move")}
    nav_lists = {c: [navs[c][d] for d in dates] for c in codes}
    class_navs = _class_navs(nav_lists, base_by_code, class_base)
    month_ends = _month_end_indices(dates)
    iv_cache = {}
    for d in dates:
        for k, tbl in iv_tables.items():
            iv_cache[(k, d)] = _iv_at(tbl, d)

    # 资产类别状态：normal / stress；现金类恒 normal
    state = {c: "normal" for c in CLASS_ORDER}
    # 冷静期：记录每类资产上一次「降权」日期；同类相邻降权须隔 COOLDOWN_DAYS 自然日。
    # 恢复（复位）不受此约束，作为同一对的收尾无条件执行。
    last_stress = {c: None for c in CLASS_ORDER}
    shares = None
    values = []
    events = []
    for i, d in enumerate(dates):
        if i == 0:
            shares = [base[j] / navs[codes[j]][d] for j in range(len(codes))]
        mkt = [shares[j] * navs[codes[j]][d] for j in range(len(codes))]
        total = sum(mkt)
        values.append(total)
        if i == 0:
            continue

        # 月末判定；d 日收盘后定状态，d+1 起执行（无前视）
        if i not in month_ends:
            continue
        changed = False
        for c in CLASS_ORDER:
            sig = CLASS_SIG[c]
            if sig is None:
                continue
            iv = iv_cache.get((sig, d))
            mom = _momentum(class_navs[c], i)
            if iv is None or mom is None:
                continue
            if state[c] == "normal" and iv > HIGH[sig] and mom < 0:
                # 冷静期：同类相邻降权须隔 COOLDOWN_DAYS 自然日；不足则本次信号忽略，
                # 状态保持 normal（不进入 stress，也就不会产生悬空的恢复）。
                prev = last_stress[c]
                gap = ((datetime.date.fromisoformat(d) - datetime.date.fromisoformat(prev)).days
                       if prev is not None else None)
                if gap is not None and gap < COOLDOWN_DAYS:
                    continue
                state[c] = "stress"
                last_stress[c] = d
                changed = True
                events.append({"date": d, "cat": c, "leg": CLASS_LEGS[c][0], "sig": sig,
                               "action": "降权", "iv": round(iv, 2), "mom": round(mom * 100, 2)})
            elif state[c] == "stress" and iv < recover[sig] and mom > 0:
                state[c] = "normal"
                changed = True
                events.append({"date": d, "cat": c, "leg": CLASS_LEGS[c][0], "sig": sig,
                               "action": "恢复", "iv": round(iv, 2), "mom": round(mom * 100, 2)})

        if changed:
            raw_cls = []
            for c in CLASS_ORDER:
                raw_cls.append(class_base[c] * STRESS_FLOOR_RATIO if state[c] == "stress" else class_base[c])
            target_cls = _cap_class_weights(raw_cls, [class_base[c] for c in CLASS_ORDER])
            # 类别内按基准比例分到成员 ETF
            target_leg = [0.0] * len(codes)
            for ci, c in enumerate(CLASS_ORDER):
                for leg in CLASS_LEGS[c]:
                    j = codes.index(leg)
                    target_leg[j] = target_cls[ci] * base_by_code[leg] / class_base[c]
            shares = [target_leg[j] * total / navs[codes[j]][d] for j in range(len(codes))]

    st = nav_stats(values, dates, rf=RF)
    b0 = values[0]
    nav = [v / b0 * 100.0 for v in values]
    return {
        "dates": dates, "values": nav, "start": dates[0], "end": dates[-1],
        "points": len(dates), "stats": st, "events": events,
        "base": base, "high": HIGH, "recover": recover, "mom_days": MOM_DAYS,
        "review": "month_end", "cooldown_days": COOLDOWN_DAYS, "cooldown_scope": "class",
        "classes": [{"name": c, "codes": CLASS_LEGS[c], "sig": CLASS_SIG[c],
                     "lo": CLASS_BOUNDS[c][0], "hi": CLASS_BOUNDS[c][1],
                     "base": class_base[c]} for c in CLASS_ORDER],
        "legs": [{"code": l["code"], "name": l["name"], "cls": next(
            (c for c in CLASS_ORDER if l["code"] in CLASS_LEGS[c]), None)} for l in pc.LEGS],
    }


if __name__ == "__main__":
    r = compute()
    if not r:
        print("compute failed")
        raise SystemExit(1)
    print("range", r["start"], r["end"], "points", r["points"])
    print("stats", r["stats"])
    print("events", len(r["events"]))
    print("recover", {k: round(v, 2) for k, v in r["recover"].items()})
