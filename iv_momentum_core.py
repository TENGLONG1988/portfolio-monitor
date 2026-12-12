#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""永久组合 · 隐含波动率 + 月动量双因子调仓曲线（严格对齐原文 + 无前视版）。

规范源（微信原文）：
https://mp.weixin.qq.com/s/bguf7CO58QwhfOnrZTnQHw
（思哲与创富《重磅，全天候要进化了....》2026-07-02）

第一性原理口径修正（2026-12-11）：
- 跨时区无前视：境内 ETF 于北京时间 d 日 15:00 收盘，而美国 VIX/GVZ/MOVE 的 d 日收盘值
  要到北京时间 d+1 凌晨才产出，因此 d 日判定严格只取 < d 的最近美盘收盘 IV。
- 严格次日执行：月末最后一个交易日 d 收盘后生成目标权重，于下一交易日 d+1 收盘净值执行换仓，
  杜绝“用 d 日收盘价同时判定与零滑点成交”的同日收盘偏差。
- 扩展窗口恢复阈值：70 分位恢复阈值按截至 < d 的历史 IV 序列实时派生（expanding quantile），
  杜绝用未来全样本分布指导历史恢复判定。
- 类别净值归一化：美股（513500 + 513100）合成净值先按首日净值归一化再按基准比例加权，
  避免两只 ETF 绝对净值量级不同造成隐含权重扭曲。
- 滞后监测：检查静态 IV 快照末日与净值末日的自然日间隔，超过阈值显式标记 iv_stale。
"""
import bisect
import datetime
import os

from cache_io import TTLCache, read_json
from metrics import RF, nav_stats

import permanent_core as pc

BASE = os.path.dirname(os.path.abspath(__file__))
IV_RAW = os.path.join(BASE, ".iv_signals_raw.json")
NAV_CACHE = os.path.join(BASE, ".perm_nav_cache.json")

# 原文 90 分位触发阈值（逐字来自原文）
HIGH = {"vix": 28.5, "gvz": 24.0, "move": 125.7}
# 70 分位恢复阈值 fallback（历史样本不足时兜底）
RECOVER_FALLBACK = {"vix": 21.48, "gvz": 19.65, "move": 99.50}
MIN_QUANTILE_SAMPLES = 250    # 扩展窗口 70 分位最少历史样本数（约 1 年交易日）
IV_MAX_STALE_DAYS = 14        # IV 快照滞后超过 14 自然日标记为 iv_stale

MOM_DAYS = 20                 # 月动量窗口（交易日，用户裁决）
STRESS_FLOOR_RATIO = 0.5      # 高度风险类别目标 = 类别基准 × 0.5，再受四档上下限约束
# 冷静期：同一类资产相邻两次「降权（应对）」至少间隔 200 自然日。
# 一对调仓 = 降权 + 其后的恢复（复位）；恢复无条件跟随，不受冷静期约束。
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


def _quantile_sorted(sorted_vals, q=0.70):
    """线性插值分位数（与 numpy linear 一致）。"""
    n = len(sorted_vals)
    pos = (n - 1) * q
    lo = int(pos)
    hi = min(lo + 1, n - 1)
    return sorted_vals[lo] * (1.0 - (pos - lo)) + sorted_vals[hi] * (pos - lo)


def _recover_threshold_at(table, key, day):
    """截至 day 之前（严格 < day）的扩展窗口 70 分位恢复阈值（无全样本前视）。"""
    ds, vs = table
    cnt = bisect.bisect_left(ds, day)
    if cnt < MIN_QUANTILE_SAMPLES:
        return RECOVER_FALLBACK[key]
    vals = sorted(v for v in vs[:cnt] if isinstance(v, (int, float)) and v > 0)
    if len(vals) < MIN_QUANTILE_SAMPLES:
        return RECOVER_FALLBACK[key]
    return _quantile_sorted(vals, 0.70)


def _recover_thresholds(iv_raw, as_of=None):
    """派生截至 as_of（严格 < as_of；as_of 为 None 时取全量）的 70 分位恢复阈值。"""
    out = {}
    for k, series in iv_raw.items():
        if k == "meta" or not isinstance(series, dict):
            continue
        vals = sorted(
            v for d, v in series.items()
            if isinstance(v, (int, float)) and v > 0 and (as_of is None or d < as_of)
        )
        if not vals:
            out[k] = RECOVER_FALLBACK[k]
            continue
        out[k] = _quantile_sorted(vals, 0.70)
    return out


def _iv_series(iv_raw, key):
    """按日期排序的 (dates, values)，用于跨时区无前视查找。"""
    d = iv_raw.get(key, {})
    items = sorted((k, v) for k, v in d.items() if isinstance(v, (int, float)))
    return [x[0] for x in items], [x[1] for x in items]


def _iv_at(table, day):
    """取严格早于 day 的最近美盘收盘 IV（跨时区无前视：ds[i] < day）。"""
    ds, vs = table
    i = bisect.bisect_left(ds, day) - 1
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
    """资产类别的合成净值序列：成员先按首日归一化再按基准比例加权，消除净值量级偏差。"""
    out = {}
    for c in CLASS_ORDER:
        n = len(next(iter(nav_lists.values())))
        acc = [0.0] * n
        for leg in CLASS_LEGS[c]:
            w = base_by_code[leg] / class_base[c]
            seq = nav_lists[leg]
            b0 = seq[0] if seq and seq[0] > 0 else 1.0
            for i in range(n):
                acc[i] += w * (seq[i] / b0)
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

    iv_tables = {k: _iv_series(iv_raw, k) for k in ("vix", "gvz", "move")}
    nav_lists = {c: [navs[c][d] for d in dates] for c in codes}
    class_navs = _class_navs(nav_lists, base_by_code, class_base)
    month_ends = _month_end_indices(dates)

    # 检测 IV 静态快照滞后天数
    iv_ends = [tbl[0][-1] for tbl in iv_tables.values() if tbl[0]]
    iv_end = min(iv_ends) if iv_ends else ""
    iv_stale = False
    if iv_end:
        gap_days = (datetime.date.fromisoformat(dates[-1]) -
                    datetime.date.fromisoformat(iv_end)).days
        iv_stale = gap_days > IV_MAX_STALE_DAYS

    # 最新一期（截至数据末日之前）的扩展窗口 70 分位恢复阈值，供面板说明展示
    latest_recover = {k: _recover_threshold_at(iv_tables[k], k, dates[-1])
                      for k in ("vix", "gvz", "move")}

    state = {c: "normal" for c in CLASS_ORDER}
    last_stress = {c: None for c in CLASS_ORDER}
    shares = None
    pending_target = None  # 月末 d 日生成的目标权重，严格于次日 d+1 收盘净值执行
    values = []
    events = []
    for i, d in enumerate(dates):
        if i == 0:
            shares = [base[j] / navs[codes[j]][d] for j in range(len(codes))]
        mkt = [shares[j] * navs[codes[j]][d] for j in range(len(codes))]
        total = sum(mkt)
        values.append(total)

        # 若前一交易日（月末）触发了调仓信号，则在今日 d 按今日收盘净值完成换仓
        if pending_target is not None:
            shares = [pending_target[j] * total / navs[codes[j]][d] for j in range(len(codes))]
            pending_target = None

        if i == 0 or i not in month_ends:
            continue

        # 月末判定：采用严格 < d 的前一日美盘收盘 IV 与截至 < d 的扩展窗口 70 分位
        changed = False
        exec_date = dates[i + 1] if i + 1 < len(dates) else None
        for c in CLASS_ORDER:
            sig = CLASS_SIG[c]
            if sig is None:
                continue
            iv = _iv_at(iv_tables[sig], d)
            mom = _momentum(class_navs[c], i)
            if iv is None or mom is None:
                continue
            rec_thr = _recover_threshold_at(iv_tables[sig], sig, d)
            if state[c] == "normal" and iv > HIGH[sig] and mom < 0:
                prev = last_stress[c]
                gap = ((datetime.date.fromisoformat(d) - datetime.date.fromisoformat(prev)).days
                       if prev is not None else None)
                if gap is not None and gap < COOLDOWN_DAYS:
                    continue
                state[c] = "stress"
                last_stress[c] = d
                changed = True
                events.append({"date": d, "exec_date": exec_date, "cat": c,
                               "leg": CLASS_LEGS[c][0], "sig": sig,
                               "action": "降权", "iv": round(iv, 2),
                               "mom": round(mom * 100, 2),
                               "recover_thr": round(rec_thr, 2)})
            elif state[c] == "stress" and iv < rec_thr and mom > 0:
                state[c] = "normal"
                changed = True
                events.append({"date": d, "exec_date": exec_date, "cat": c,
                               "leg": CLASS_LEGS[c][0], "sig": sig,
                               "action": "恢复", "iv": round(iv, 2),
                               "mom": round(mom * 100, 2),
                               "recover_thr": round(rec_thr, 2)})

        if changed:
            raw_cls = []
            for c in CLASS_ORDER:
                raw_cls.append(class_base[c] * STRESS_FLOOR_RATIO if state[c] == "stress" else class_base[c])
            target_cls = _cap_class_weights(raw_cls, [class_base[c] for c in CLASS_ORDER])
            target_leg = [0.0] * len(codes)
            for ci, c in enumerate(CLASS_ORDER):
                for leg in CLASS_LEGS[c]:
                    j = codes.index(leg)
                    target_leg[j] = target_cls[ci] * base_by_code[leg] / class_base[c]
            pending_target = target_leg

    st = nav_stats(values, dates, rf=RF)
    b0 = values[0]
    nav = [v / b0 * 100.0 for v in values]
    return {
        "dates": dates, "values": nav, "start": dates[0], "end": dates[-1],
        "points": len(dates), "stats": st, "events": events,
        "base": base, "high": HIGH, "recover": latest_recover,
        "recover_mode": "expanding_p70", "exec_mode": "next_day_close",
        "iv_end": iv_end, "iv_stale": iv_stale,
        "latest_state": {
            "state": dict(state),
            "pending_target": [round(x * 100.0, 2) for x in pending_target] if pending_target else None,
            "is_month_end": (len(dates) - 1) in month_ends,
        },
        "mom_days": MOM_DAYS, "review": "month_end",
        "cooldown_days": COOLDOWN_DAYS, "cooldown_scope": "class",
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
    print("iv_end", r["iv_end"], "iv_stale", r["iv_stale"])
