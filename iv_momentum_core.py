#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""永久组合 · 隐含波动率 + 月动量双因子调仓曲线（严格对齐原文 + 境内长债久期适配 + 无前视版）。

规范源（微信原文）：
https://mp.weixin.qq.com/s/bguf7CO58QwhfOnrZTnQHw
（思哲与创富《重磅，全天候要进化了....》2026-07-02）

第一性原理口径（2026-12-11 对齐原文与境内实盘客观约束）：
1. 日频实时监测 + 次日收盘执行：
   原文要求实时监测隐含波动率（如 3 月 2 日月初触发黄金降权），「月动量」指 20 交易日滚动收益窗口
   而非仅月末检视。本引擎逐日判定（严格取 < d 的前一日美盘收盘 IV，跨时区无前视），状态切换日 d
   收盘后生成目标权重，次一交易日 d+1 收盘净值执行换仓，仅状态切换时调仓，避免 stress 期内高频磨损。
2. 扩展窗口 90 / 70 分位（彻底无前视）：
   触发降权（> 90 分位且月动量 < 0）与恢复（< 70 分位且月动量 > 0）均按严格 < d 的历史 IV 扩展窗口
   实时派生（样本不足 250 天时回落至原文快照常量），依托 90/70 分位 20pp 迟滞带 + 动量变号自然防抖，
   取消原文并不存在的 200 天硬冷静期。
3. 基准锚定波动率反比加权（适配境内长债久期不足）：
   境内缺少 20 年美长债指数基金，实际持有海富通全球收益债（501300，有效久期代理约 8 年，低于原文
   20 年美债约 16.5 年），故基准权重从 25% 提至 30%（现金/短债 511010 基准 20%）。
   触发 stress 时，对该类启动基准锚定波动率反比降权：
       w_raw(c) = class_base[c] * (iv_p50_expanding(< d) / iv_t)
   其中 MOVE（bp 单位）乘以有效久期系数换算为年化价格波动率后参与量纲一致的比率计算；
   波动率越高降权越深（如黄金 GVZ 24→49 时对应约 15%→10%，长债 501300 在 MOVE 126→155 时
   从 30% 平滑降至 ~19%→15%）。释放的权重在健康资产中按原文长期收益/夏普优先级（美股最高）倾斜分配，
   并严格受原文四档上下限约束（美股 20-40%、黄金 10-35%、长债 15-35%、现金 15-35%）。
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

# 原文 90 / 70 / 50 分位兜底值（历史样本不足 MIN_QUANTILE_SAMPLES 时使用）
HIGH_FALLBACK = {"vix": 28.5, "gvz": 24.0, "move": 125.7}
RECOVER_FALLBACK = {"vix": 21.48, "gvz": 19.65, "move": 99.50}
MEDIAN_FALLBACK = {"vix": 17.58, "gvz": 17.14, "move": 80.30}
HIGH = HIGH_FALLBACK          # 兼容外部引用

MIN_QUANTILE_SAMPLES = 250    # 扩展窗口分位数最少历史样本数（约 1 年交易日）
IV_MAX_STALE_DAYS = 14        # IV 快照滞后超过 14 自然日标记为 iv_stale

MOM_DAYS = 20                 # 月动量滚动窗口（约 1 个月交易日）
COOLDOWN_DAYS = 0             # 取消 200 天硬冷静期，由 90/70 分位迟滞带 + 动量变号自然防抖

# 境内长债替代标的（501300 海富通全球收益债）有效久期代理（年），用于 MOVE(bp) -> 价格波动率(%) 换算：
# price_vol(%) ≈ BOND_EFF_DURATION * MOVE(bp) / 100
BOND_EFF_DURATION = 8.0

# 原文四类资产 → 现有 ETF 映射、上下限与健康态溢出分配优先级（原文：美股最高优先级）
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
PRIORITY_BOOST = {
    "美股": 1.35,   # 原文：按长期收益和夏普排序，美股为最高优先级
    "黄金": 1.00,
    "长债": 1.00,
    "现金": 0.90,
}
SHORT_LEG = "511010"          # 短债现金腿：无 IV 信号

_CACHE = TTLCache(ttl=1800)


def _quantile_sorted(sorted_vals, q):
    """线性插值分位数（与 numpy linear 一致）。"""
    n = len(sorted_vals)
    pos = (n - 1) * q
    lo = int(pos)
    hi = min(lo + 1, n - 1)
    return sorted_vals[lo] * (1.0 - (pos - lo)) + sorted_vals[hi] * (pos - lo)


def _quantile_at(table, key, day, q, fallback_map):
    """截至 day 之前（严格 < day）的扩展窗口分位数（彻底无前视）。"""
    ds, vs = table
    cnt = bisect.bisect_left(ds, day)
    if cnt < MIN_QUANTILE_SAMPLES:
        return fallback_map[key]
    vals = sorted(v for v in vs[:cnt] if isinstance(v, (int, float)) and v > 0)
    if len(vals) < MIN_QUANTILE_SAMPLES:
        return fallback_map[key]
    return _quantile_sorted(vals, q)


def _high_threshold_at(table, key, day):
    """截至 day 之前（严格 < day）的扩展窗口 90 分位触发阈值。"""
    return _quantile_at(table, key, day, 0.90, HIGH_FALLBACK)


def _recover_threshold_at(table, key, day):
    """截至 day 之前（严格 < day）的扩展窗口 70 分位恢复阈值。"""
    return _quantile_at(table, key, day, 0.70, RECOVER_FALLBACK)


def _median_at(table, key, day):
    """截至 day 之前（严格 < day）的扩展窗口 50 分位（常态波动率锚）。"""
    return _quantile_at(table, key, day, 0.50, MEDIAN_FALLBACK)


def _price_vol_pct(sig, raw_iv):
    """将各资产 IV 统一换算为年化价格波动率(%)：VIX/GVZ 本身为百分比；MOVE(bp) 乘有效久期/100。"""
    if raw_iv is None or raw_iv <= 0:
        return None
    if sig == "move":
        return float(raw_iv) * BOND_EFF_DURATION / 100.0
    return float(raw_iv)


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
    """截至 i 日（含）的近 20 交易日滚动收益率；样本不足返回 None。"""
    if i < MOM_DAYS:
        return None
    prev = nav_list[i - MOM_DAYS]
    return None if prev <= 0 else nav_list[i] / prev - 1.0


def _class_base_weights(base_by_code):
    """四类资产的基准权重 = 成员 ETF 基准权重之和（含境内长债久期不足补偿后的 30% 基准）。"""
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


def _cap_class_weights(raw, base, locked_mask=None, alloc_weights=None):
    """把四类资产权重压进各自 [low, high] 且合计=1（支持 stress 锚定与优先级水填充）。

    - locked_mask[i] 为 True 时表示该类处于 stress 降权态，优先保持其波动率反比目标权重（经 [lo, hi] 裁剪），
      释放出的多余权重按 alloc_weights（默认按优先级加权的基准）分配给健康资产。
    - 若健康资产全顶上限仍无法吸收，则退化为全类别自由水填充以保证合计=1且全部守界。
    """
    lo = [CLASS_BOUNDS[c][0] for c in CLASS_ORDER]
    hi = [CLASS_BOUNDS[c][1] for c in CLASS_ORDER]
    n = len(CLASS_ORDER)
    w = [max(lo[i], min(hi[i], float(raw[i]))) for i in range(n)]
    alloc = list(alloc_weights) if alloc_weights is not None else [max(float(x), 1e-12) for x in raw]
    locked = list(locked_mask) if locked_mask is not None else [False] * n

    def _fill(w_init, fixed_set):
        cur = list(w_init)
        for _ in range(n * 4 + 8):
            if abs(sum(cur) - 1.0) < 1e-12 and all(lo[i] - 1e-12 <= cur[i] <= hi[i] + 1e-12 for i in range(n)):
                return cur, True
            free = [i for i in range(n) if i not in fixed_set]
            if not free:
                return cur, abs(sum(cur) - 1.0) < 1e-9
            remain = 1.0 - sum(cur[i] for i in fixed_set)
            # 若目标剩余小于自由项下限之和或大于上限之和，无法在当前 fixed_set 下收敛
            if remain < sum(lo[i] for i in free) - 1e-12 or remain > sum(hi[i] for i in free) + 1e-12:
                return cur, False
            delta = remain - sum(cur[i] for i in free)
            frs = sum(max(alloc[i], 1e-12) for i in free)
            newly_fixed = False
            for i in free:
                cur[i] += delta * (max(alloc[i], 1e-12) / frs if frs > 0 else 1.0 / len(free))
                if cur[i] <= lo[i] + 1e-12:
                    cur[i] = lo[i]
                    fixed_set.add(i)
                    newly_fixed = True
                elif cur[i] >= hi[i] - 1e-12:
                    cur[i] = hi[i]
                    fixed_set.add(i)
                    newly_fixed = True
            if not newly_fixed and abs(sum(cur) - 1.0) < 1e-12:
                return cur, True
        return cur, (abs(sum(cur) - 1.0) < 1e-9 and all(lo[i] - 1e-9 <= cur[i] <= hi[i] + 1e-9 for i in range(n)))

    # 优先锁定 stress 类别（不把释放出的仓位又水填充回高风险资产）
    locked_idx = {i for i in range(n) if locked[i]}
    cand, ok = _fill(w, set(locked_idx))
    if not ok:
        cand, ok = _fill(w, set())
    if ok and all(lo[i] - 1e-9 <= cand[i] <= hi[i] + 1e-9 for i in range(n)):
        return cand
    extra = max(0.0, 1.0 - sum(lo))
    span = sum(hi[i] - lo[i] for i in range(n))
    return [lo[i] + extra * (hi[i] - lo[i]) / span for i in range(n)] if span > 0 else list(base)


def _target_class_weights(state, stress_ratio, class_base):
    """根据当前状态与各 stress 资产的波动率反比系数，生成满足四档上下限的目标类别权重。"""
    base_list = [class_base[c] for c in CLASS_ORDER]
    if all(state[c] == "normal" for c in CLASS_ORDER):
        return base_list
    raw_cls = []
    locked = []
    alloc = []
    for c in CLASS_ORDER:
        if state[c] == "stress":
            ratio = min(1.0, max(0.1, float(stress_ratio.get(c, 0.5))))
            raw_cls.append(class_base[c] * ratio)
            locked.append(True)
            alloc.append(class_base[c] * ratio)
        else:
            raw_cls.append(class_base[c])
            locked.append(False)
            alloc.append(class_base[c] * PRIORITY_BOOST[c])
    return _cap_class_weights(raw_cls, base_list, locked_mask=locked, alloc_weights=alloc)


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

    # 检测 IV 静态快照滞后天数
    iv_ends = [tbl[0][-1] for tbl in iv_tables.values() if tbl[0]]
    iv_end = min(iv_ends) if iv_ends else ""
    iv_stale = False
    if iv_end:
        gap_days = (datetime.date.fromisoformat(dates[-1]) -
                    datetime.date.fromisoformat(iv_end)).days
        iv_stale = gap_days > IV_MAX_STALE_DAYS

    # 最新一期（截至数据末日之前）的扩展窗口 90 / 70 / 50 分位，供面板说明展示
    latest_high = {k: _high_threshold_at(iv_tables[k], k, dates[-1])
                   for k in ("vix", "gvz", "move")}
    latest_recover = {k: _recover_threshold_at(iv_tables[k], k, dates[-1])
                      for k in ("vix", "gvz", "move")}
    latest_median = {k: _median_at(iv_tables[k], k, dates[-1])
                     for k in ("vix", "gvz", "move")}

    state = {c: "normal" for c in CLASS_ORDER}
    stress_ratio = {}          # 当前处于 stress 的类别对应的波动率反比缩仓系数 (pvol_base / pvol_now)
    shares = None
    pending_target = None      # 信号日 d 收盘生成的目标权重，严格于次日 d+1 收盘净值执行
    values = []
    events = []
    for i, d in enumerate(dates):
        if i == 0:
            shares = [base[j] / navs[codes[j]][d] for j in range(len(codes))]
        mkt = [shares[j] * navs[codes[j]][d] for j in range(len(codes))]
        total = sum(mkt)
        values.append(total)

        # 若前一交易日触发了状态切换信号，则在今日 d 按今日收盘净值完成换仓
        if pending_target is not None:
            shares = [pending_target[j] * total / navs[codes[j]][d] for j in range(len(codes))]
            pending_target = None

        if i < MOM_DAYS:
            continue

        # 日频判定：严格取 < d 的前一日美盘收盘 IV 与截至 < d 的扩展窗口 90 / 70 / 50 分位
        changed = False
        exec_date = dates[i + 1] if i + 1 < len(dates) else None
        day_events = []
        for c in CLASS_ORDER:
            sig = CLASS_SIG[c]
            if sig is None:
                continue
            iv = _iv_at(iv_tables[sig], d)
            mom = _momentum(class_navs[c], i)
            if iv is None or mom is None or iv <= 0:
                continue
            hi_thr = _high_threshold_at(iv_tables[sig], sig, d)
            rec_thr = _recover_threshold_at(iv_tables[sig], sig, d)
            med_iv = _median_at(iv_tables[sig], sig, d)
            pvol_now = _price_vol_pct(sig, iv)
            pvol_base = _price_vol_pct(sig, med_iv)
            if state[c] == "normal" and iv > hi_thr and mom < 0:
                ratio = (pvol_base / pvol_now) if (pvol_base and pvol_now) else 0.5
                state[c] = "stress"
                stress_ratio[c] = min(1.0, max(0.1, ratio))
                changed = True
                day_events.append({
                    "date": d, "exec_date": exec_date, "cat": c,
                    "leg": CLASS_LEGS[c][0], "sig": sig,
                    "action": "降权", "iv": round(iv, 2),
                    "pvol": round(pvol_now, 2),
                    "mom": round(mom * 100, 2),
                    "high_thr": round(hi_thr, 2),
                    "recover_thr": round(rec_thr, 2),
                    "inv_vol_ratio": round(stress_ratio[c], 3),
                })
            elif state[c] == "stress" and iv < rec_thr and mom > 0:
                state[c] = "normal"
                stress_ratio.pop(c, None)
                changed = True
                day_events.append({
                    "date": d, "exec_date": exec_date, "cat": c,
                    "leg": CLASS_LEGS[c][0], "sig": sig,
                    "action": "恢复", "iv": round(iv, 2),
                    "pvol": round(pvol_now, 2),
                    "mom": round(mom * 100, 2),
                    "high_thr": round(hi_thr, 2),
                    "recover_thr": round(rec_thr, 2),
                })

        if changed:
            target_cls = _target_class_weights(state, stress_ratio, class_base)
            target_leg = [0.0] * len(codes)
            for ci, c in enumerate(CLASS_ORDER):
                for leg in CLASS_LEGS[c]:
                    j = codes.index(leg)
                    target_leg[j] = target_cls[ci] * base_by_code[leg] / class_base[c]
            cls_w_map = {c: round(target_cls[ci] * 100.0, 1) for ci, c in enumerate(CLASS_ORDER)}
            for ev in day_events:
                ev["target_w"] = cls_w_map[ev["cat"]]
                events.append(ev)
            pending_target = target_leg

    st = nav_stats(values, dates, rf=RF)
    b0 = values[0]
    nav = [v / b0 * 100.0 for v in values]
    return {
        "dates": dates, "values": nav, "start": dates[0], "end": dates[-1],
        "points": len(dates), "stats": st, "events": events,
        "base": base, "high": latest_high, "recover": latest_recover,
        "median": latest_median,
        "high_mode": "expanding_p90", "recover_mode": "expanding_p70",
        "weight_mode": "inv_vol_anchored",
        "bond_eff_duration": BOND_EFF_DURATION,
        "exec_mode": "next_day_close",
        "iv_end": iv_end, "iv_stale": iv_stale,
        "latest_state": {
            "state": dict(state),
            "pending_target": [round(x * 100.0, 2) for x in pending_target] if pending_target else None,
            "is_daily": True,
        },
        "mom_days": MOM_DAYS, "review": "daily",
        "cooldown_days": COOLDOWN_DAYS, "cooldown_scope": "hysteresis_p90_p70",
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
    print("high", {k: round(v, 2) for k, v in r["high"].items()})
    print("recover", {k: round(v, 2) for k, v in r["recover"].items()})
    print("iv_end", r["iv_end"], "iv_stale", r["iv_stale"])
