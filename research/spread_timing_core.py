# -*- coding: utf-8 -*-
"""近远月点差择时回测（用户原文方案的量化转译）。

原文规则：
  - 逐日观察近月与远月合约的贴水差异（点差）
  - 点差处于高位 → 换远月（远月贴水深，锁定深贴水更划算）
  - 点差处于低位 → 滚近月（避开远月）

量化转译（解决跨期可比性 + 避免未来函数）：
  - 点差 = 近月收盘 - 季月收盘，除以当日现货得「点差率%」（指数点位跨期可比）
  - 高/低位用滚动历史分位判定（窗口内 <= 当前值的占比），分位严格只用当日及之前数据
  - 决策点 = 当前持仓到期日（与 ic_core / roll_core 同源），不在持仓期内反复调整

数据/盯市/统计全部复用 roll_core（基线严格复现 158.39%），本模块只替换持仓决策。
不写死数据、不写死结论；参数从 STRATEGIES 派生。
"""
import datetime
import os
import sys

_BASE = os.path.dirname(os.path.abspath(__file__))
if _BASE not in sys.path:
    sys.path.insert(0, _BASE)

import roll_core as rc

# 滚动分位窗口（交易日）与高/低分位阈值
WINDOWS = (120, 250, 500)
HI_LEVELS = (0.60, 0.70, 0.80)


def _series():
    """返回与 roll_core 完全同源的 (fut, spot, meta, dates, notional0, pv)。

    仅当 roll_core 已 compute 过（或直接调用）才有一致日期序列；这里自行复刻其口径。
    """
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
    import time as _time
    pmap = dict(zip(perm["dates"], perm["values"]))
    pv = [pmap[d] for d in dates]
    first_cands = rc._candidates(fut, spot, meta, dates[0], datetime.date.fromisoformat(dates[0]))
    first_code = min(first_cands, key=lambda x: x["exp"])["code"]
    notional0 = fut[first_code][dates[0]] * rc.MULT
    return fut, spot, meta, dates, notional0, pv


def _gap_signals(fut, spot, meta, dates, win):
    """每日近月-季月点差率与滚动分位。返回 (near, far, gap_pct, quantile)。"""
    near_map, far_map, gap_map = {}, {}, {}
    for d in dates:
        dd = datetime.date.fromisoformat(d)
        c = rc._candidates(fut, spot, meta, d, dd)
        if not c:
            continue
        near = min(c, key=lambda x: (x["exp"], x["code"]))
        # 近月只要有1个候选就必须记录，否则持仓决策会停在已到期合约（边界bug）。
        near_map[d] = near["code"]
        others = [x for x in c if x["code"] != near["code"]]
        if not others:
            # 仅剩1个合约：远月回退近月，点差0（无信号），但持仓可正常滚动。
            far_map[d] = near["code"]
            gap_map[d] = 0.0
            continue
        qs = [x for x in c if rc.QUARTER_LO <= x["days"] <= rc.QUARTER_HI]
        if qs:
            far = max(qs, key=lambda x: (x["ann"], -x["days"], x["code"]))
        else:
            far = min(others, key=lambda x: (x["exp"], x["code"]))
        far_map[d] = far["code"]
        gap_map[d] = (near["fut"] - far["fut"]) / spot[d] * 100.0

    seq = [gap_map.get(d) for d in dates]
    q_map = {}
    for i, d in enumerate(dates):
        v = seq[i]
        if v is None:
            continue
        hist = [x for x in seq[max(0, i - win + 1): i + 1] if x is not None]
        q_map[d] = sum(1 for x in hist if x <= v) / len(hist)
    return near_map, far_map, gap_map, q_map


def _holdings(fut, spot, meta, dates, near_map, far_map, q_map, hi):
    """决策=当前持仓到期；点差分位>=hi 换远月，否则滚近月。"""
    holdings, events = {}, []
    cur = None
    cur_exp = None
    used_far = 0
    used_near = 0
    for d in dates:
        dd = datetime.date.fromisoformat(d)
        if cur is None or dd > cur_exp:
            q = q_map.get(d)
            is_far = (q is not None and q >= hi)
            pick = far_map.get(d) if is_far else near_map.get(d)
            if pick and pick in meta:
                prev = cur
                cur = pick
                cur_exp = meta[pick]
                if is_far:
                    used_far += 1
                else:
                    used_near += 1
                if prev and prev != cur:
                    events.append({"d": d, "from": prev, "to": cur,
                                   "gap_q": round(q, 3) if q is not None else None,
                                   "side": "far" if is_far else "near"})
        holdings[d] = cur
    return holdings, events, used_far, used_near


def _one_run(fut, spot, meta, dates, notional0, pv, near_map, far_map, q_map, hi):
    holdings, events, n_far, n_near = _holdings(
        fut, spot, meta, dates, near_map, far_map, q_map, hi)
    daily, rolls, ic_cum = rc._backtest(fut, holdings, dates)
    account = [notional0 * (pv[i] / pv[0]) + daily[i] for i in range(len(dates))]
    vals = [a / account[0] * 100.0 for a in account]
    st = rc._stats(vals, dates)
    beta = (spot[dates[-1]] / spot[dates[0]] - 1) * 100
    # 样本内/外贴水捕获分段
    parts = []
    for a, b in [("2019-06-25", "2024-06-30"), ("2024-07-01", "2026-12-31")]:
        idx = [i for i, d in enumerate(dates) if a <= d <= b]
        if not idx:
            parts.append(None)
            continue
        ic = (daily[idx[-1]] - daily[idx[0]]) / notional0 * 100
        sp = (spot[dates[idx[-1]]] / spot[dates[idx[0]]] - 1) * 100
        parts.append(ic - sp)
    return {
        "values": vals, "dates": dates, "events": events[-12:],
        "n_far": n_far, "n_near": n_near, "n_rolls": len(rolls),
        "ret": st["ret"], "ann": st["ann"], "mdd": st["mdd"],
        "vol": st["vol"], "sharpe": st["sharpe"],
        "ic_ret": ic_cum / notional0 * 100.0,
        "cap": ic_cum / notional0 * 100.0 - beta,
        "cap_in": parts[0], "cap_out": parts[1],
        "hi": hi,
    }


_CACHE = {"ts": 0.0, "series": None}


def compute(force=False):
    """跑全部 (窗口×阈值×模式) 组合，附两条基线。结果带缓存。"""
    import time as _time
    now = _time.time()
    if not force and _CACHE["series"] and now - _CACHE["ts"] < 1800:
        return _CACHE["series"]
    base = _series()
    if not base:
        return None
    fut, spot, meta, dates, notional0, pv = base
    runs = {}

    # 基线：全程近月 / 全程季月（复用引擎，确保对齐）
    for key, strat in (("base", "base"), ("quarter", "quarter")):
        holdings = rc._build_holdings(fut, spot, meta, dates, strat)
        daily, rolls, ic_cum = rc._backtest(fut, holdings, dates)
        account = [notional0 * (pv[i] / pv[0]) + daily[i] for i in range(len(dates))]
        vals = [a / account[0] * 100.0 for a in account]
        st = rc._stats(vals, dates)
        beta = (spot[dates[-1]] / spot[dates[0]] - 1) * 100
        runs[key] = {"values": vals, "dates": dates,
                     "ret": st["ret"], "ann": st["ann"], "mdd": st["mdd"],
                     "sharpe": st["sharpe"], "ic_ret": ic_cum / notional0 * 100.0,
                     "cap": ic_cum / notional0 * 100.0 - beta,
                     "n_rolls": len(rolls), "events": []}

    for win in WINDOWS:
        near_map, far_map, gap_map, q_map = _gap_signals(fut, spot, meta, dates, win)
        for hi in HI_LEVELS:
            key = "spread_w%d_h%d" % (win, int(hi * 100))
            runs[key] = _one_run(fut, spot, meta, dates, notional0, pv,
                                 near_map, far_map, q_map, hi)

    series = {
        "start": dates[0], "end": dates[-1], "points": len(dates),
        "notional0": notional0, "runs": runs,
        "windows": WINDOWS, "hi_levels": HI_LEVELS,
    }
    _CACHE["series"] = series
    _CACHE["ts"] = now
    return series


if __name__ == "__main__":
    s = compute(force=True)
    if not s:
        print("compute failed")
        raise SystemExit(1)
    print("区间 %s~%s 点数%d" % (s["start"], s["end"], s["points"]))
    print("%-24s %8s %7s %8s %6s %6s %6s %7s %7s" %
          ("策略", "累计%", "年化%", "回撤%", "夏普", "换手", "远月次", "样本内", "样本外"))
    for k, r in s["runs"].items():
        print("%-24s %8.2f %7.2f %8.2f %6.3f %6d %6d %7s %7s" %
              (k, r["ret"], r["ann"], r["mdd"], r["sharpe"], r["n_rolls"],
               r.get("n_far", 0),
               "%.1f" % r["cap_in"] if r.get("cap_in") is not None else "-",
               "%.1f" % r["cap_out"] if r.get("cap_out") is not None else "-"))
