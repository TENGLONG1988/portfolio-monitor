#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""现方案增补两个回测：换仓提前3天 / 提前9天。

用户 2026-11-27 原话："直接在现方案的基础上增补两个回测，一个是提前 3 天，一个是提前 9 天。"

口径锁定（只改一个变量：换仓触发时点）：
  - 基准 = spread_timing_core 的 spread_w500_h60（点差率/500日分位/hi=0.60/季月远月）
  - 现方案触发：dd > cur_exp（到期日次日）
  - 提前N天触发：(cur_exp - dd).days <= N（自然日）
  - 其余全部复用：near_map/far_map/q_map 分位口径、_backtest 盯市、_stats 统计

关键实现细节：
  提前换仓时旧合约尚未到期，near_map[d] 会指向当前持仓本身，
  若"滚近月"直接取 near_map 就是原地不动；必须排除当前持仓后选次近月。

纪律：账户骨架/盯市复用 roll_core；不写死数据与结论；换手单列；
      无未来函数由 audit_early_roll 故障注入验证。
"""
import datetime
import os
import sys

_BASE = os.path.dirname(os.path.abspath(__file__))
if _BASE not in sys.path:
    sys.path.insert(0, _BASE)

import roll_core as rc
import spread_timing_core as stc

EARLY_DAYS = (3, 9)
HI = 0.60
WIN = 500

_CACHE = {"ts": 0.0, "series": None}
_TTL = 1800


def _holdings_early(fut, spot, meta, dates, near_map, far_map, q_map, hi, early_days):
    """到期前N天触发换仓；近月需排除当前持仓选次近月。"""
    holdings, events = {}, []
    cur, cur_exp = None, None
    in_place_skips = 0
    for d in dates:
        dd = datetime.date.fromisoformat(d)
        q = q_map.get(d)
        is_far = (q is not None and q >= hi)
        if cur is None or (cur_exp - dd).days <= early_days:
            if is_far:
                pick = far_map.get(d)
            else:
                pick = near_map.get(d)
                if pick == cur:
                    # 旧合约未到期仍是最近月，排除后选次近月
                    in_place_skips += 1
                    cands = rc._candidates(fut, spot, meta, d, dd)
                    others = [x for x in cands if x["code"] != cur]
                    pick = (min(others, key=lambda x: (x["exp"], x["code"]))["code"]
                            if others else None)
            if pick and pick in meta:
                prev = cur
                cur = pick
                cur_exp = meta[pick]
                if prev and prev != cur:
                    events.append({"d": d, "from": prev, "to": cur,
                                   "q": round(q, 3) if q is not None else None,
                                   "side": "far" if is_far else "near"})
        holdings[d] = cur
    return holdings, events, in_place_skips


def _stats_run(fut, meta, dates, n0, pv, holdings):
    daily, rolls, ic_cum = rc._backtest(fut, holdings, dates)
    account = [n0 * (pv[i] / pv[0]) + daily[i] for i in range(len(dates))]
    vals = [a / account[0] * 100.0 for a in account]
    st = rc._stats(vals, dates)
    lead = []
    for i in range(1, len(dates)):
        old, new = holdings[dates[i - 1]], holdings[dates[i]]
        if old and new and old != new:
            lead.append((meta[old] - datetime.date.fromisoformat(dates[i])).days)
    return {"values": vals, "dates": dates, "n_rolls": len(rolls),
            "lead_max": max(lead) if lead else 0,
            "lead_med": sorted(lead)[len(lead) // 2] if lead else 0,
            "ret": st["ret"], "ann": st["ann"], "mdd": st["mdd"],
            "vol": st["vol"], "sharpe": st["sharpe"],
            "ic_ret": ic_cum / n0 * 100.0, "daily": daily}


def compute(force=False):
    import time as _time
    now = _time.time()
    if not force and _CACHE["series"] and now - _CACHE["ts"] < _TTL:
        return _CACHE["series"]
    base = stc._series()
    if not base:
        return None
    fut, spot, meta, dates, n0, pv = base
    nm, fm, gm, qm = stc._gap_signals(fut, spot, meta, dates, WIN)
    runs = {}
    # 现方案：到期日次日触发
    h0 = stc._holdings(fut, spot, meta, dates, nm, fm, qm, HI)[0]
    r0 = _stats_run(fut, meta, dates, n0, pv, h0)
    runs["spread_w500_h60"] = dict(r0)
    runs["spread_w500_h60"]["events"] = []
    runs["spread_w500_h60"]["early_days"] = 0
    # 提前N天
    for n in EARLY_DAYS:
        h, ev, skips = _holdings_early(fut, spot, meta, dates, nm, fm, qm, HI, n)
        r = _stats_run(fut, meta, dates, n0, pv, h)
        r["events"] = ev[-12:]
        r["early_days"] = n
        r["in_place_skips"] = skips
        runs["spread_w500_h60_early%d" % n] = r
    series = {"start": dates[0], "end": dates[-1], "points": len(dates),
              "notional0": n0, "runs": runs}
    _CACHE["series"] = series
    _CACHE["ts"] = now
    return series


def parts(run, dates, spot, n0):
    """样本内/外贴水捕获分段，口径与 spread_timing_core 一致。"""
    daily = run.get("daily")
    if daily is None:
        return None, None
    out = []
    for a, b in [("2019-06-25", "2024-06-30"), ("2024-07-01", "2026-12-31")]:
        idx = [i for i, d in enumerate(dates) if a <= d <= b]
        if not idx:
            out.append(None)
            continue
        ic = (daily[idx[-1]] - daily[idx[0]]) / n0 * 100
        sp = (spot[dates[idx[-1]]] / spot[dates[idx[0]]] - 1) * 100
        out.append(ic - sp)
    return out[0], out[1]


if __name__ == "__main__":
    s = compute(force=True)
    if not s:
        print("compute failed")
        raise SystemExit(1)
    print("区间 %s~%s 点数%d" % (s["start"], s["end"], s["points"]))
    print("%-30s %8s %7s %8s %6s %6s %7s %7s" %
          ("策略", "累计%", "年化%", "回撤%", "夏普", "换手", "最大提前", "中位提前"))
    for k, r in s["runs"].items():
        print("%-30s %8.2f %7.2f %8.2f %6.3f %6d %7d %7d" %
              (k, r["ret"], r["ann"], r["mdd"], r["sharpe"], r["n_rolls"],
               r["lead_max"], r["lead_med"]))
    fut, spot = rc._load()
    for k, r in s["runs"].items():
        a, b = parts(r, s["runs"][k]["dates"], spot, s["notional0"])
        if a is not None:
            print("%-30s 样本内%.1fpp 样本外%.1fpp" % (k, a, b))
