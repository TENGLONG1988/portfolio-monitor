#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""作者口径严格复刻：远月放宽到最远可得合约 + 名义点差异常换仓。

来源（用户逐字引用的作者原文，2025-12-18）：
  - "我不拖到最后几天卡窗口，那样太被动"
  - "日常观测近月、远月合约的贴水变化，只要远月合约贴水扩大到异常区间我就换"
  - "2606和2512前几天基差380点，今天收盘325点，前几天换能多赚55点，一手1.1万"
  - "什么时候属于异常区间，连续观察4-6个月自然心里有数"

与现有 spread_timing_core 的三点差异（即本模块要验证的假设）：
  1. 远月口径：最远可得合约（当日中位193天，作者那次IC2606剩183天）
     而非季月窗口60-130天
  2. 点差口径：名义点差（近月收盘-远月收盘，点数）而非除以现货的点差率
  3. 决策频率：到期日决策(expiry) + 每日滞回决策(daily，更贴近"日常观测就换")

纪律：
  - 账户框架/日期骨架/盯市/统计全部复用 roll_core，保证与基线可比
  - 名义点差跨年份不可比，用滚动分位消除指数点位水平差异（对应作者"观察4-6个月"）
  - 不写死数据、不写死结论，参数从常量派生
  - 换手次数单列：daily 模式收益未扣冲击成本，换手暴涨时实盘会显著折损
"""
import datetime
import os
import sys

_BASE = os.path.dirname(os.path.abspath(__file__))
if _BASE not in sys.path:
    sys.path.insert(0, _BASE)

import roll_core as rc

# 作者口径常量
FAR_MAX_DAYS = 250       # 容纳最远可得合约（当日中位193天，最大242天）
WINDOWS = (120, 250)     # 120≈6个月，对应作者"观察4-6个月"；250做稳健性
HI_LEVELS = (0.60, 0.70, 0.80)
LO = 0.40                # daily 模式换回近月的下沿（滞回，避免阈值抖动）
DECISION_MODES = ("expiry", "daily")

_CACHE = {"ts": 0.0, "series": None}
_TTL = 1800


def _candidates(fut, spot, meta, d, dd, max_days=FAR_MAX_DAYS):
    """当日有报价、未到期、期限<=max_days 的合约（作者口径放宽远月）。"""
    sp = spot.get(d)
    if sp is None:
        return []
    out = []
    for code, exp in meta.items():
        if d not in fut.get(code, {}):
            continue
        dl = (exp - dd).days
        if dl <= 0 or dl > max_days:
            continue
        fp = fut[code][d]
        out.append({"code": code, "exp": exp, "days": dl, "fut": fp,
                    "ann": rc._ann_discount(sp, fp, dl)})
    return out


def _series():
    """日期骨架严格对齐 roll_core（用它自己的200天候选过滤），保证可比。"""
    fut, spot = rc._load()
    meta = rc._meta(fut)
    if not meta:
        return None
    try:
        import permanent_core
        perm = permanent_core.compute()
    except Exception:
        return None
    if not perm or not perm.get("dates"):
        return None
    all_days = set(d for code in fut for d in fut[code])
    dates = [d for d in perm["dates"] if d in spot and d in all_days
             and rc._candidates(fut, spot, meta, d, datetime.date.fromisoformat(d))]
    if len(dates) < 250:
        return None
    pmap = dict(zip(perm["dates"], perm["values"]))
    pv = [pmap[d] for d in dates]
    first_cands = rc._candidates(fut, spot, meta, dates[0],
                                 datetime.date.fromisoformat(dates[0]))
    first_code = min(first_cands, key=lambda x: x["exp"])["code"]
    notional0 = fut[first_code][dates[0]] * rc.MULT
    return fut, spot, meta, dates, notional0, pv


def _maps(fut, spot, meta, dates, win):
    """近月/最远月映射 + 名义点差 + 滚动分位。"""
    near_map, far_map, gap_map = {}, {}, {}
    for d in dates:
        c = _candidates(fut, spot, meta, d, datetime.date.fromisoformat(d))
        if not c:
            continue
        near = min(c, key=lambda x: (x["exp"], x["code"]))
        near_map[d] = near["code"]
        others = [x for x in c if x["code"] != near["code"]]
        if not others:
            far_map[d] = near["code"]
            gap_map[d] = 0.0
            continue
        far = max(others, key=lambda x: (x["exp"], x["code"]))
        far_map[d] = far["code"]
        gap_map[d] = near["fut"] - far["fut"]
    seq = [gap_map.get(d) for d in dates]
    q_map = {}
    for i, d in enumerate(dates):
        v = seq[i]
        if v is None:
            continue
        hist = [x for x in seq[max(0, i - win + 1): i + 1] if x is not None]
        q_map[d] = sum(1 for x in hist if x <= v) / len(hist)
    return near_map, far_map, gap_map, q_map


def _holdings(meta, dates, near_map, far_map, q_map, hi, mode):
    """expiry=到期日按信号选；daily=每日滞回，触发即换。"""
    holdings, events = {}, []
    cur, cur_exp = None, None
    for d in dates:
        dd = datetime.date.fromisoformat(d)
        q = q_map.get(d)
        if mode == "expiry":
            need = (cur is None or dd > cur_exp)
        else:
            forced = (cur is None or dd > cur_exp)
            up = q is not None and q >= hi
            down = q is not None and q <= LO
            need = forced or (up and cur != far_map.get(d)) or (down and cur != near_map.get(d))
        if need:
            is_far = (q is not None and q >= hi) if not (mode == "daily" and cur and q is None) else False
            pick = far_map.get(d) if is_far else near_map.get(d)
            if pick and pick in meta:
                prev = cur
                cur = pick
                cur_exp = meta[pick]
                if prev and prev != cur:
                    events.append({"d": d, "from": prev, "to": cur,
                                   "gap_q": round(q, 3) if q is not None else None,
                                   "side": "far" if is_far else "near"})
        holdings[d] = cur
    return holdings, events


def _one_run(fut, meta, dates, notional0, pv, near_map, far_map, q_map, hi, mode):
    holdings, events = _holdings(meta, dates, near_map, far_map, q_map, hi, mode)
    daily, rolls, ic_cum = rc._backtest(fut, holdings, dates)
    account = [notional0 * (pv[i] / pv[0]) + daily[i] for i in range(len(dates))]
    vals = [a / account[0] * 100.0 for a in account]
    st = rc._stats(vals, dates)
    return {"values": vals, "dates": dates, "events": events[-12:],
            "n_rolls": len(rolls), "ret": st["ret"], "ann": st["ann"],
            "mdd": st["mdd"], "vol": st["vol"], "sharpe": st["sharpe"],
            "ic_ret": ic_cum / notional0 * 100.0, "hi": hi, "mode": mode}


def compute(force=False):
    """作者口径全参数组合 + 基线（base/quarter）。"""
    import time as _time
    now = _time.time()
    if not force and _CACHE["series"] and now - _CACHE["ts"] < _TTL:
        return _CACHE["series"]
    base = _series()
    if not base:
        return None
    fut, spot, meta, dates, notional0, pv = base
    runs = {}
    for key, strat in (("base", "base"), ("quarter", "quarter")):
        holdings = rc._build_holdings(fut, spot, meta, dates, strat)
        daily, rolls, ic_cum = rc._backtest(fut, holdings, dates)
        account = [notional0 * (pv[i] / pv[0]) + daily[i] for i in range(len(dates))]
        vals = [a / account[0] * 100.0 for a in account]
        st = rc._stats(vals, dates)
        runs[key] = {"values": vals, "dates": dates, "events": [], "n_rolls": len(rolls),
                     "ret": st["ret"], "ann": st["ann"], "mdd": st["mdd"],
                     "vol": st["vol"], "sharpe": st["sharpe"],
                     "ic_ret": ic_cum / notional0 * 100.0}
    for win in WINDOWS:
        near_map, far_map, gap_map, q_map = _maps(fut, spot, meta, dates, win)
        for hi in HI_LEVELS:
            for mode in DECISION_MODES:
                key = "author_w%d_h%d_%s" % (win, int(hi * 100), mode)
                runs[key] = _one_run(fut, meta, dates, notional0, pv,
                                     near_map, far_map, q_map, hi, mode)
    series = {"start": dates[0], "end": dates[-1], "points": len(dates),
              "notional0": notional0, "runs": runs,
              "windows": WINDOWS, "hi_levels": HI_LEVELS, "modes": DECISION_MODES}
    _CACHE["series"] = series
    _CACHE["ts"] = now
    return series


if __name__ == "__main__":
    s = compute(force=True)
    if not s:
        print("compute failed")
        raise SystemExit(1)
    print("区间 %s~%s 点数%d" % (s["start"], s["end"], s["points"]))
    print("%-28s %8s %7s %8s %6s %7s %6s" %
          ("策略", "累计%", "年化%", "回撤%", "夏普", "IC收益%", "换手"))
    for k, r in s["runs"].items():
        print("%-28s %8.2f %7.2f %8.2f %6.3f %7.2f %6d" %
              (k, r["ret"], r["ann"], r["mdd"], r["sharpe"], r["ic_ret"], r["n_rolls"]))
