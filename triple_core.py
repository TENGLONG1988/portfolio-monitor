#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""三合约动态选择：近月 / 季月 / 最远月同时观察（用户假设）。

用户 2026-11-27 假设："也许作者同时观察近月、季月和最远月呢？"
依据：作者两段原文分别用 2512/2603（季月）与 2512/2606（最远月），
       且自述"日常观测近月、远月合约的贴水变化"。

量化转译（隔离"三合约"这一个变量，其余口径与 spread_timing_core 一致）：
  - 点差率 = (近月收盘 - 远月收盘) / 当日现货 * 100（跨年可比）
  - 分别对「近月-季月」「近月-最远月」算滚动分位
  - 策略 maxq    ：取分位更高的方向换仓，分位>=hi 才换，否则近月
  - 策略 qfirst  ：季月先判（>=hi 换季月），否则最远月判，再否则近月
  - 策略 ffirst  ：最远月先判，否则季月，再否则近月
  - 决策点 = 当前持仓到期日次日（与既有引擎一致）

纪律：账户/日期骨架/盯市/统计复用 roll_core；不写死数据与结论；
      换手单列；无未来函数由 audit_triple 故障注入验证。
"""
import datetime
import os
import sys

_BASE = os.path.dirname(os.path.abspath(__file__))
if _BASE not in sys.path:
    sys.path.insert(0, _BASE)

import roll_core as rc

FAR_MAX_DAYS = 250
WINDOWS = (250, 500)      # 与原方案对齐的长窗口
HI_LEVELS = (0.60, 0.70, 0.80)
STRATEGIES = ("maxq", "qfirst", "ffirst")

_CACHE = {"ts": 0.0, "series": None}
_TTL = 1800


def _series():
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


def _three_codes(fut, spot, meta, d, dd):
    """返回 (近月, 季月, 最远月) 代码，缺失为 None。"""
    sp = spot.get(d)
    if sp is None:
        return None, None, None
    out = []
    for code, exp in meta.items():
        if d not in fut.get(code, {}):
            continue
        dl = (exp - dd).days
        if dl <= 0 or dl > FAR_MAX_DAYS:
            continue
        out.append({"code": code, "exp": exp, "days": dl,
                    "fut": fut[code][d]})
    if not out:
        return None, None, None
    near = min(out, key=lambda x: (x["exp"], x["code"]))
    qs = [x for x in out if 60 <= x["days"] <= 130]
    fs = [x for x in out if 150 <= x["days"] <= 250]
    q = min(qs, key=lambda x: x["days"]) if qs else None
    f = min(fs, key=lambda x: x["days"]) if fs else None
    return near["code"], (q["code"] if q else None), (f["code"] if f else None)


def _maps(fut, spot, meta, dates, win):
    """两条点差率序列的滚动分位。返回 near/q/f 映射 + q/f 分位。"""
    near_map, q_map_code, f_map_code = {}, {}, {}
    gq, gf = {}, {}
    for d in dates:
        n, q, f = _three_codes(fut, spot, meta, d, datetime.date.fromisoformat(d))
        near_map[d] = n
        q_map_code[d] = q
        f_map_code[d] = f
        if n and q and n in fut and q in fut:
            gq[d] = (fut[n][d] - fut[q][d]) / spot[d] * 100.0
        if n and f and n in fut and f in fut:
            gf[d] = (fut[n][d] - fut[f][d]) / spot[d] * 100.0
    def qtile(seq):
        out = {}
        keys = [d for d in dates if d in seq]
        vals = [seq[d] for d in keys]
        for i, d in enumerate(keys):
            h = vals[max(0, i - win + 1): i + 1]
            out[d] = sum(1 for x in h if x <= vals[i]) / len(h)
        return out
    return near_map, q_map_code, f_map_code, qtile(gq), qtile(gf)


def _holdings(meta, dates, near_map, q_map_code, f_map_code, qq, qf, hi, strat):
    """到期日决策：按策略选近月/季月/最远月。"""
    holdings, events = {}, []
    cur, cur_exp = None, None
    for d in dates:
        dd = datetime.date.fromisoformat(d)
        if cur is None or dd > cur_exp:
            a = qq.get(d)
            b = qf.get(d)
            q_ok = a is not None and a >= hi and q_map_code.get(d)
            f_ok = b is not None and b >= hi and f_map_code.get(d)
            if strat == "maxq":
                if q_ok and f_ok:
                    pick = q_map_code[d] if a >= b else f_map_code[d]
                    side = "q" if a >= b else "f"
                elif q_ok:
                    pick, side = q_map_code[d], "q"
                elif f_ok:
                    pick, side = f_map_code[d], "f"
                else:
                    pick, side = near_map.get(d), "near"
            elif strat == "qfirst":
                pick, side = (q_map_code[d], "q") if q_ok else (
                    (f_map_code[d], "f") if f_ok else (near_map.get(d), "near"))
            else:
                pick, side = (f_map_code[d], "f") if f_ok else (
                    (q_map_code[d], "q") if q_ok else (near_map.get(d), "near"))
            if pick and pick in meta:
                prev = cur
                cur = pick
                cur_exp = meta[pick]
                if prev and prev != cur:
                    events.append({"d": d, "from": prev, "to": cur, "side": side})
        holdings[d] = cur
    return holdings, events


def _one_run(fut, meta, dates, n0, pv, nm, qc, fc, qq, qf, hi, strat):
    holdings, events = _holdings(meta, dates, nm, qc, fc, qq, qf, hi, strat)
    daily, rolls, ic_cum = rc._backtest(fut, holdings, dates)
    account = [n0 * (pv[i] / pv[0]) + daily[i] for i in range(len(dates))]
    vals = [a / account[0] * 100.0 for a in account]
    st = rc._stats(vals, dates)
    return {"values": vals, "dates": dates, "events": events[-12:],
            "n_rolls": len(rolls), "ret": st["ret"], "ann": st["ann"],
            "mdd": st["mdd"], "vol": st["vol"], "sharpe": st["sharpe"],
            "ic_ret": ic_cum / n0 * 100.0, "hi": hi, "strat": strat}


def compute(force=False):
    import time as _time
    now = _time.time()
    if not force and _CACHE["series"] and now - _CACHE["ts"] < _TTL:
        return _CACHE["series"]
    base = _series()
    if not base:
        return None
    fut, spot, meta, dates, n0, pv = base
    runs = {}
    for key, strat in (("base", "base"), ("quarter", "quarter")):
        holdings = rc._build_holdings(fut, spot, meta, dates, strat)
        daily, rolls, ic_cum = rc._backtest(fut, holdings, dates)
        account = [n0 * (pv[i] / pv[0]) + daily[i] for i in range(len(dates))]
        vals = [a / account[0] * 100.0 for a in account]
        st = rc._stats(vals, dates)
        runs[key] = {"values": vals, "dates": dates, "events": [], "n_rolls": len(rolls),
                     "ret": st["ret"], "ann": st["ann"], "mdd": st["mdd"],
                     "vol": st["vol"], "sharpe": st["sharpe"],
                     "ic_ret": ic_cum / n0 * 100.0}
    for win in WINDOWS:
        nm, qc, fc, qq, qf = _maps(fut, spot, meta, dates, win)
        for hi in HI_LEVELS:
            for strat in STRATEGIES:
                key = "tri_w%d_h%d_%s" % (win, int(hi * 100), strat)
                runs[key] = _one_run(fut, meta, dates, n0, pv, nm, qc, fc, qq, qf, hi, strat)
    series = {"start": dates[0], "end": dates[-1], "points": len(dates),
              "notional0": n0, "runs": runs, "windows": WINDOWS,
              "hi_levels": HI_LEVELS, "strategies": STRATEGIES}
    _CACHE["series"] = series
    _CACHE["ts"] = now
    return series


if __name__ == "__main__":
    s = compute(force=True)
    if not s:
        print("compute failed")
        raise SystemExit(1)
    print("区间 %s~%s 点数%d" % (s["start"], s["end"], s["points"]))
    print("%-24s %8s %7s %8s %6s %8s %6s" %
          ("策略", "累计%", "年化%", "回撤%", "夏普", "IC收益%", "换手"))
    for k, r in s["runs"].items():
        print("%-24s %8.2f %7.2f %8.2f %6.3f %8.2f %6d" %
              (k, r["ret"], r["ann"], r["mdd"], r["sharpe"], r["ic_ret"], r["n_rolls"]))
