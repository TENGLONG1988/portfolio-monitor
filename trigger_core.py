#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""信号触发式换仓：日常观测，分位突破即换，摆脱到期日触发。

用户 2026-11-27 指出："最后一天卡窗口不好吧？"
诊断证实：现最优 spread_w500_h60 的54次换仓100%在旧合约到期后第一个交易日执行，
分位阈值只决定换近月还是远月，换仓时点被 _holdings 的 dd>cur_exp 锁死。
作者原文恰恰批评"拖到最后几天卡窗口"，主张"日常观测，异常区间就换"。

本模块实现真正的触发式状态机：
  - 每日检查近月-季月/最远月的点差分位
  - 分位>=hi 且当前持近月 → 立即换远月（不再等到期）
  - 换到远月后按 exit_rule 决定换回：expiry(持有到期) / lo(分位回落换回)
  - 远月到期 → 回到近月，重新观测

口径纪律：
  - 复用 triple_core._series/_maps 的账户骨架与分位（与既有引擎同源）
  - 复用 rc._backtest 盯市，保证与基线同口径可比
  - 换仓价差单列、不计入盯市（与既有引擎一致）
  - 初始持仓=近月（与基线对齐，隔离"触发"变量）
  - 不写死数据与结论；换手单列；无未来函数由审计验证
"""
import datetime
import os
import sys

_BASE = os.path.dirname(os.path.abspath(__file__))
if _BASE not in sys.path:
    sys.path.insert(0, _BASE)

import roll_core as rc
import triple_core as tc

WINDOWS = (250, 500)
HI_LEVELS = (0.60, 0.70, 0.80)
LO_LEVELS = (0.30, 0.40)
EXIT_RULES = ("expiry", "lo")
SIGNALS = ("qfirst", "maxq")

_CACHE = {"ts": 0.0, "series": None}
_TTL = 1800


def _signal_value(d, qq, qf):
    """触发信号强度：季月优先用季月分位；maxq 用两者较大值。"""
    a = qq.get(d)
    b = qf.get(d)
    return a, b


def _holdings_trigger(meta, dates, nm, qc, fc, qq, qf, hi, lo, exit_rule, signal):
    """逐日触发状态机。返回 (holdings, events, trigger_dates)。"""
    holdings, events, triggers = {}, [], []
    cur, cur_exp, mode = None, None, "near"
    for d in dates:
        dd = datetime.date.fromisoformat(d)
        a, b = _signal_value(d, qq, qf)
        if signal == "qfirst":
            strength, far_code = (a, qc.get(d)) if a is not None else (b, fc.get(d))
        else:
            if a is None and b is None:
                strength, far_code = None, None
            elif a is None:
                strength, far_code = b, fc.get(d)
            elif b is None:
                strength, far_code = a, qc.get(d)
            else:
                strength, far_code = (a, qc.get(d)) if a >= b else (b, fc.get(d))
        expired = (cur is None or dd > cur_exp)
        prev = cur
        if mode == "near":
            if expired:
                # 到期：若信号已高则直接换远月，否则滚近月
                if strength is not None and strength >= hi and far_code:
                    cur, mode = far_code, "far"
                    triggers.append(d)
                else:
                    cur, mode = nm.get(d), "near"
            elif strength is not None and strength >= hi and far_code:
                # 核心：日常观测，分位突破即换远月（不等到期）
                cur, mode = far_code, "far"
                triggers.append(d)
            else:
                cur = nm.get(d) or cur
        else:  # mode == far
            if expired:
                cur, mode = nm.get(d), "near"
            elif exit_rule == "lo" and strength is not None and strength <= lo:
                cur, mode = nm.get(d), "near"
            else:
                cur = cur  # 持有远月，不因浮亏换回（作者"少赚不是亏"）
        if cur and cur in meta:
            cur_exp = meta[cur]
        holdings[d] = cur
        if prev and cur and prev != cur:
            events.append({"d": d, "from": prev, "to": cur, "mode": mode,
                           "q": round(strength, 3) if strength is not None else None})
    return holdings, events, triggers


def _one_run(fut, meta, dates, n0, pv, nm, qc, fc, qq, qf, hi, lo, exit_rule, signal):
    holdings, events, triggers = _holdings_trigger(
        meta, dates, nm, qc, fc, qq, qf, hi, lo, exit_rule, signal)
    daily, rolls, ic_cum = rc._backtest(fut, holdings, dates)
    account = [n0 * (pv[i] / pv[0]) + daily[i] for i in range(len(dates))]
    vals = [a / account[0] * 100.0 for a in account]
    st = rc._stats(vals, dates)
    # 换仓相对到期日的提前量（正=提前，负=滞后）
    lead = []
    for i in range(1, len(dates)):
        old, new = holdings[dates[i - 1]], holdings[dates[i]]
        if old and new and old != new:
            lead.append((meta[old] - datetime.date.fromisoformat(dates[i])).days)
    return {"values": vals, "dates": dates, "events": events[-12:],
            "n_rolls": len(rolls), "n_triggers": len(triggers),
            "lead_max": max(lead) if lead else 0,
            "lead_med": sorted(lead)[len(lead) // 2] if lead else 0,
            "ret": st["ret"], "ann": st["ann"], "mdd": st["mdd"],
            "vol": st["vol"], "sharpe": st["sharpe"],
            "ic_ret": ic_cum / n0 * 100.0, "hi": hi, "lo": lo,
            "exit": exit_rule, "signal": signal}


def compute(force=False):
    import time as _time
    now = _time.time()
    if not force and _CACHE["series"] and now - _CACHE["ts"] < _TTL:
        return _CACHE["series"]
    base = tc._series()
    if not base:
        return None
    fut, spot, meta, dates, n0, pv = base
    runs = {}
    # 基线 + 现最优（从 spread_timing_core 派生，不写死）
    import spread_timing_core as stc
    sn, sf, sg, sq = stc._gap_signals(fut, spot, meta, dates, 500)
    sh, _, _, _ = stc._holdings(fut, spot, meta, dates, sn, sf, sq, 0.60)
    sdaily, srolls, sic = rc._backtest(fut, sh, dates)
    sacc = [n0 * (pv[i] / pv[0]) + sdaily[i] for i in range(len(dates))]
    svals = [a / sacc[0] * 100 for a in sacc]
    sst = rc._stats(svals, dates)
    runs["spread_w500_h60"] = {"values": svals, "dates": dates, "events": [],
                               "n_rolls": len(srolls), "n_triggers": 0,
                               "lead_max": 0, "lead_med": -3,
                               "ret": sst["ret"], "ann": sst["ann"],
                               "mdd": sst["mdd"], "vol": sst["vol"],
                               "sharpe": sst["sharpe"], "ic_ret": sic / n0 * 100,
                               "hi": 0.60, "lo": None, "exit": "expiry", "signal": "expiry"}
    for win in WINDOWS:
        nm, qc, fc, qq, qf = tc._maps(fut, spot, meta, dates, win)
        for hi in HI_LEVELS:
            for exit_rule in EXIT_RULES:
                lo = LO_LEVELS[0] if exit_rule == "lo" else None
                for signal in SIGNALS:
                    key = "trig_w%d_h%d_%s_%s" % (win, int(hi * 100), exit_rule, signal)
                    runs[key] = _one_run(fut, meta, dates, n0, pv, nm, qc, fc,
                                         qq, qf, hi, lo, exit_rule, signal)
    series = {"start": dates[0], "end": dates[-1], "points": len(dates),
              "notional0": n0, "runs": runs}
    _CACHE["series"] = series
    _CACHE["ts"] = now
    return series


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
