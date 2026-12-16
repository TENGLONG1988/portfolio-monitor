#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""永久组合 · 隐含波动率 + 月动量双因子调仓曲线（MA5 + p95 极值触发 + 局部泊车短债现金版）。

核心设计（基于十年实盘 ETF 消融对比与参数高原验证）：
1. 5 日平滑 + p95 真极值门槛（滤除单日尖峰噪音）：
   日频监测严格早于 d 日的最近 5 个美盘交易日隐含波动率均值（IV_MA5，跨时区零前视）。
   仅当「IV_MA5 > 扩展窗口 95 分位（历史前 5% 系统性危机）且 20 交易日月动量 < 0」时，
   才从 normal 切换至 stress；仅当「IV_MA5 < 扩展窗口 70 分位 且 月动量 > 0」时恢复 normal。
   单类资产状态切换后强制冷却 20 个交易日（约 1 个月），杜绝震荡市反复打脸。
2. 局部泊车短债现金（绝不顺手全盘再平衡）：
   触发降权时，只动触发的那一类资产——一次性降至固定极值目标，并将减出的资金直接泊入
   短债现金腿（511010），完全不打断其他健康资产的长期趋势复利：
   - 美股：25% → 20%（极值下限）
   - 黄金：25% → 12.5%（极值减半）
   - 长债（511260）：回归 25% 纯利率国债底座（剔除含信用债杂质的 501300），境内国债不套用美国 MOVE，
     作为 50% 无信用风险防线的一部分稳定持有（实盘可拆 12.5% 511090 + 12.5% 511260）
   恢复时仅从短债现金腿买回该类至战略基准（保留 5% 现金安全底线），严格次日收盘净值执行。
"""
import bisect
import datetime
import os

from cache_io import TTLCache, data_path, read_json
from metrics import RF, nav_stats

import permanent_core as pc

BASE = os.path.dirname(os.path.abspath(__file__))
IV_RAW = data_path(".iv_signals_raw.json", base_dir=BASE)
NAV_CACHE = data_path(".perm_nav_cache.json", base_dir=BASE)

# 扩展窗口 95 / 70 分位兜底值（历史样本不足 MIN_QUANTILE_SAMPLES 时使用）
HIGH_Q = 0.95
RECOVER_Q = 0.70
HIGH_FALLBACK = {"vix": 32.87, "gvz": 27.69, "move": 141.69}
RECOVER_FALLBACK = {"vix": 21.48, "gvz": 19.65, "move": 99.50}
HIGH = HIGH_FALLBACK          # 兼容外部引用

IV_MA_DAYS = 5                # 5 个美盘交易日隐含波动率均值，滤除 1-3 天闪崩脉冲
MIN_QUANTILE_SAMPLES = 250    # 扩展窗口分位数最少历史样本数（约 1 年交易日）
IV_MAX_STALE_DAYS = 14        # IV 快照滞后超过 14 自然日标记为 iv_stale

MOM_DAYS = 20                 # 月动量滚动窗口（约 1 个月交易日）
COOLDOWN_DAYS = 20            # 单类资产状态切换后的短防抖冷却期（20 交易日 ≈ 1 个月）
CASH_MIN_FLOOR = 0.05         # 恢复买回时短债现金腿最低保留安全底线（5%）
TRADE_COST_RATE = 0.0005      # 局部泊车换仓单边摩擦（万 5，含佣金与盘口滑点）

# 境内纯利率长债标的（511260 十年国债ETF）有效久期代理（年；实盘可与 511090 30年国债组合使用）
BOND_EFF_DURATION = 8.5

# 四类资产 → 纯化四等分 ETF 映射、极值一步降权目标与四档边界
CLASS_ORDER = ["美股", "黄金", "长债", "现金"]
CLASS_LEGS = {
    "美股": ["513500", "513100"],
    "黄金": ["518880"],
    "长债": ["511260"],
    "现金": ["511010"],
}
CLASS_SIG = {"美股": "vix", "黄金": "gvz", "长债": None, "现金": None}
STRESS_TARGET = {
    "美股": 0.20,   # 25% -> 20%（极值下限）
    "黄金": 0.125,  # 25% -> 12.5%（极值减半）
}
CLASS_BOUNDS = {
    "美股": (0.20, 0.40),
    "黄金": (0.10, 0.35),
    "长债": (0.15, 0.35),
    "现金": (0.15, 0.35),
}
SHORT_LEG = "511010"          # 短债现金腿：无 IV 信号，承担局部泊车池

_CACHE = TTLCache(ttl=1800)


def _quantile_sorted(sorted_vals, q):
    """线性插值分位数（与 numpy linear 一致）。"""
    n = len(sorted_vals)
    pos = (n - 1) * q
    lo = int(pos)
    hi = min(lo + 1, n - 1)
    return sorted_vals[lo] * (1.0 - (pos - lo)) + sorted_vals[hi] * (pos - lo)


def _quantile_at(table, key, day, q, fallback_map=None):
    """截至 day 之前（严格 < day）的扩展窗口分位数（样本不足返回 None，杜绝全样本兜底前视）。"""
    ds, vs = table
    cnt = bisect.bisect_left(ds, day)
    if cnt < MIN_QUANTILE_SAMPLES:
        return None
    vals = sorted(v for v in vs[:cnt] if isinstance(v, (int, float)) and v > 0)
    if len(vals) < MIN_QUANTILE_SAMPLES:
        return None
    return _quantile_sorted(vals, q)


def _high_threshold_at(table, key, day):
    """截至 day 之前（严格 < day）的扩展窗口 95 分位极值触发阈值。"""
    return _quantile_at(table, key, day, HIGH_Q, HIGH_FALLBACK)


def _recover_threshold_at(table, key, day):
    """截至 day 之前（严格 < day）的扩展窗口 70 分位恢复阈值。"""
    return _quantile_at(table, key, day, RECOVER_Q, RECOVER_FALLBACK)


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


def _iv_ma_at(table, day, win=IV_MA_DAYS):
    """取严格早于 day 的最近 win 个美盘收盘 IV 均值（跨时区零前视 + 滤除单日脉冲）。"""
    ds, vs = table
    cnt = bisect.bisect_left(ds, day)
    if cnt < win or win <= 0:
        return None
    seg = vs[cnt - win:cnt]
    return sum(seg) / float(win)


def _momentum(nav_list, i):
    """截至 i 日（含）的近 20 交易日滚动收益率；样本不足返回 None。"""
    if i < MOM_DAYS:
        return None
    prev = nav_list[i - MOM_DAYS]
    return None if prev <= 0 else nav_list[i] / prev - 1.0


def _class_base_weights(base_by_code):
    """四类资产的基准权重 = 成员 ETF 基准权重之和（经典四等分各 25%）。"""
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


def _apply_local_park(mkt, codes, actions, base_by_code, class_base,
                      stress_target=None, cost_rate=TRADE_COST_RATE):
    """局部泊车短债现金：仅调整触发资产与短债现金（511010），并按实际换手扣双边交易摩擦。"""
    st_map = stress_target if stress_target is not None else STRESS_TARGET
    new_mkt = list(mkt)
    total = sum(new_mkt)
    if total <= 0:
        return new_mkt
    cash_j = codes.index(SHORT_LEG)
    for c, act in actions:
        c_legs = CLASS_LEGS[c]
        cur_c_mv = sum(new_mkt[codes.index(lg)] for lg in c_legs)
        if act == "降权":
            tgt_c_mv = float(st_map.get(c, class_base[c] * 0.5)) * total
            if cur_c_mv > tgt_c_mv and cur_c_mv > 0:
                diff = cur_c_mv - tgt_c_mv
                scale = tgt_c_mv / cur_c_mv
                for lg in c_legs:
                    new_mkt[codes.index(lg)] *= scale
                cost = diff * 2.0 * cost_rate
                new_mkt[cash_j] += max(0.0, diff - cost)
        elif act == "恢复":
            tgt_c_mv = class_base[c] * total
            if cur_c_mv < tgt_c_mv:
                avail_cash = max(0.0, new_mkt[cash_j] - CASH_MIN_FLOOR * total)
                need = min(tgt_c_mv - cur_c_mv, avail_cash / (1.0 + 2.0 * cost_rate))
                if need > 0:
                    for lg in c_legs:
                        w_in = base_by_code[lg] / class_base[c]
                        new_mkt[codes.index(lg)] += need * w_in
                    new_mkt[cash_j] -= need * (1.0 + 2.0 * cost_rate)
    return new_mkt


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

    # 最新一期（截至数据末日之前）的扩展窗口 95 / 70 分位，供面板说明展示
    latest_high = {k: _high_threshold_at(iv_tables[k], k, dates[-1])
                   for k in ("vix", "gvz", "move")}
    latest_recover = {k: _recover_threshold_at(iv_tables[k], k, dates[-1])
                      for k in ("vix", "gvz", "move")}

    state = {c: "normal" for c in CLASS_ORDER}
    last_switch = {c: -10**9 for c in CLASS_ORDER}
    shares = None
    pending_actions = None     # 信号日 d 收盘生成的局部泊车指令，严格于次日 d+1 收盘净值执行
    values = []
    events = []
    for i, d in enumerate(dates):
        if i == 0:
            shares = [base[j] / navs[codes[j]][d] for j in range(len(codes))]
        mkt = [shares[j] * navs[codes[j]][d] for j in range(len(codes))]
        total = sum(mkt)
        values.append(total)

        # 若前一交易日触发了状态切换信号，则在今日 d 按今日收盘净值局部泊车换仓
        if pending_actions is not None:
            new_mkt = _apply_local_park(mkt, codes, pending_actions, base_by_code, class_base)
            shares = [new_mkt[j] / navs[codes[j]][d] for j in range(len(codes))]
            pending_actions = None

        if i < MOM_DAYS:
            continue

        # 日频判定：严格取 < d 的最近 5 个美盘收盘 IV 均值与截至 < d 的扩展窗口 95 / 70 分位
        exec_date = dates[i + 1] if i + 1 < len(dates) else None
        day_actions = []
        for c in CLASS_ORDER:
            sig = CLASS_SIG[c]
            if sig is None:
                continue
            if i - last_switch[c] < COOLDOWN_DAYS:
                continue
            iv_v = _iv_ma_at(iv_tables[sig], d, IV_MA_DAYS)
            mom = _momentum(class_navs[c], i)
            if iv_v is None or mom is None or iv_v <= 0:
                continue
            hi_thr = _high_threshold_at(iv_tables[sig], sig, d)
            rec_thr = _recover_threshold_at(iv_tables[sig], sig, d)
            if hi_thr is None or rec_thr is None:
                continue
            if state[c] == "normal" and iv_v > hi_thr and mom < 0:
                state[c] = "stress"
                last_switch[c] = i
                day_actions.append((c, "降权"))
                events.append({
                    "date": d, "exec_date": exec_date, "cat": c,
                    "leg": CLASS_LEGS[c][0], "sig": sig,
                    "action": "降权", "iv": round(iv_v, 2),
                    "mom": round(mom * 100, 2),
                    "high_thr": round(hi_thr, 2),
                    "recover_thr": round(rec_thr, 2),
                    "target_w": round(STRESS_TARGET[c] * 100.0, 1),
                })
            elif state[c] == "stress" and iv_v < rec_thr and mom > 0:
                state[c] = "normal"
                last_switch[c] = i
                day_actions.append((c, "恢复"))
                events.append({
                    "date": d, "exec_date": exec_date, "cat": c,
                    "leg": CLASS_LEGS[c][0], "sig": sig,
                    "action": "恢复", "iv": round(iv_v, 2),
                    "mom": round(mom * 100, 2),
                    "high_thr": round(hi_thr, 2),
                    "recover_thr": round(rec_thr, 2),
                    "target_w": round(class_base[c] * 100.0, 1),
                })

        if day_actions:
            pending_actions = day_actions

    st = nav_stats(values, dates, rf=RF)
    b0 = values[0]
    nav = [v / b0 * 100.0 for v in values]
    return {
        "dates": dates, "values": nav, "start": dates[0], "end": dates[-1],
        "points": len(dates), "stats": st, "events": events,
        "base": base, "high": latest_high, "recover": latest_recover,
        "iv_ma_days": IV_MA_DAYS,
        "high_mode": "expanding_p95", "recover_mode": "expanding_p70",
        "weight_mode": "local_cash_park",
        "stress_target": dict(STRESS_TARGET),
        "bond_eff_duration": BOND_EFF_DURATION,
        "exec_mode": "next_day_close",
        "iv_end": iv_end, "iv_stale": iv_stale,
        "signal_blocked": bool(iv_stale), "iv_degraded": bool(iv_stale),
        "exec_cost_rate": TRADE_COST_RATE,
        "signal_role": "advisory_only",
        "latest_state": {
            "state": dict(state),
            "pending_actions": None if iv_stale else (list(pending_actions) if pending_actions else None),
            "signal_blocked": bool(iv_stale),
            "is_daily": True,
        },
        "mom_days": MOM_DAYS, "review": "daily",
        "cooldown_days": COOLDOWN_DAYS, "cooldown_scope": "per_class_20d",
        "classes": [{"name": c, "codes": CLASS_LEGS[c], "sig": CLASS_SIG[c],
                     "lo": CLASS_BOUNDS[c][0], "hi": CLASS_BOUNDS[c][1],
                     "base": class_base[c],
                     "stress": STRESS_TARGET.get(c)} for c in CLASS_ORDER],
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
