#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""交易手续费层（用户 2026-11-27："加上手续费用万 0.24"）。

口径锁定：
  - 单边费率 FEE_RATE = 0.24/10000 = 0.000024（万分之0.24，按名义成交额）
  - 单边费用 = 成交价 × MULT(=200) × FEE_RATE
  - 首次建仓：1 腿（买入开仓）
  - 每次换仓：2 腿（卖出平旧 + 买入开新），旧腿价取旧合约最后收盘，
    新腿价取新合约在旧合约最后交易日的报价（与 roll_core._backtest 的 base 同源），
    该日无报价则取换仓执行日收盘价。
  - 费用作为现金支出直接从账户扣减；分母固定为 notional0，
    因此首日建仓成本也真实反映为净值 < 100。

设计纪律（rootcause-guard）：
  1. 费率是唯一常量；价格/乘数/日期全部从真实 bars 缓存派生，不写死收益。
  2. 不改动任何既有引擎；只在其上叠加费用层，费率=0 时必须逐点复现原结果。
  3. 费用事件从 holdings 序列派生，与 _backtest 的换仓判定同源，不用额外状态。
  4. 无未来函数：每笔费用只依赖换仓执行日当日及之前的报价。
"""
import datetime
import os
import sys

_BASE = os.path.dirname(os.path.abspath(__file__))
if _BASE not in sys.path:
    sys.path.insert(0, _BASE)

import roll_core as rc
import spread_timing_core as stc

FEE_RATE = 0.000024   # 万0.24（单边，按名义成交额）


def _fee_events(fut, holdings, dates, rate):
    """从持仓序列派生费用事件。返回 (events, cum_fee_by_date)。

    events: [{"d": 执行日, "legs": [(code, price, fee), ...], "fee": 合计}]
    首日建仓记在 dates[0]；每次换仓记在持仓代码变化当日。
    """
    events = []
    cum = [0.0] * len(dates)
    total = 0.0

    first_code = holdings.get(dates[0]) if dates else None
    first_px = fut.get(first_code, {}).get(dates[0]) if first_code else None
    if first_px is not None:
        fee = first_px * rc.MULT * rate
        events.append({"d": dates[0], "legs": [(first_code, first_px, fee)],
                       "fee": fee, "kind": "entry"})
        total += fee
    if cum:
        cum[0] = total

    pos = first_code
    prev_close = first_px
    prev_d = dates[0] if dates else None
    for i in range(1, len(dates)):
        d = dates[i]
        code = holdings.get(d)
        px = fut.get(code, {}).get(d) if code else None
        leg_fee = 0.0
        legs = []
        if px is None:
            cum[i] = total
            continue
        if pos is None:
            # 空仓后重建：视为建仓，1 腿
            fee = px * rc.MULT * rate
            legs.append((code, px, fee))
            leg_fee += fee
        elif code != pos:
            # 平旧：旧合约最后收盘价
            old_px = prev_close
            if old_px is None:
                old_px = fut.get(pos, {}).get(prev_d)
            if old_px is not None:
                fee = old_px * rc.MULT * rate
                legs.append((pos, old_px, fee))
                leg_fee += fee
            # 开新：优先取新合约在旧合约最后交易日报价，否则取执行日收盘
            new_px = fut.get(code, {}).get(prev_d) if prev_d else None
            if new_px is None:
                new_px = px
            fee = new_px * rc.MULT * rate
            legs.append((code, new_px, fee))
            leg_fee += fee
        if leg_fee:
            total += leg_fee
            events.append({"d": d, "legs": legs, "fee": leg_fee, "kind": "roll"})
        cum[i] = total
        pos, prev_close, prev_d = code, px, d
    return events, cum


def _holdings_all(base):
    """所有对比方案的持仓序列，参数取各模块已验证的最优配置。"""
    fut, spot, meta, dates, n0, pv = base
    out = {}
    # 基线 / 季月：复用 roll_core 引擎
    for key in ("base", "quarter"):
        out[key] = rc._build_holdings(fut, spot, meta, dates, key)
    # 点差择时现方案 + 提前3/9天
    nm, fm, gm, qm = stc._gap_signals(fut, spot, meta, dates, 500)
    out["spread_w500_h60"] = stc._holdings(
        fut, spot, meta, dates, nm, fm, qm, 0.60)[0]
    import early_roll_core as er
    for n in (3, 9):
        out["spread_w500_h60_early%d" % n] = er._holdings_early(
            fut, spot, meta, dates, nm, fm, qm, 0.60, n)[0]
    # 作者口径最优
    import author_core as ac
    anm, afm, agap, aq = ac._maps(fut, spot, meta, dates, 250)
    out["author_w250_h70_expiry"] = ac._holdings(
        meta, dates, anm, afm, aq, 0.70, "expiry")[0]
    # 三合约 + 触发式最优
    import triple_core as tc
    tnm, qc, fc, qq, qf = tc._maps(fut, spot, meta, dates, 500)
    out["tri_w500_h60_qfirst"] = tc._holdings(
        meta, dates, tnm, qc, fc, qq, qf, 0.60, "qfirst")[0]
    import trigger_core as tg
    out["trig_w500_h60_expiry_maxq"] = tg._holdings_trigger(
        meta, dates, tnm, qc, fc, qq, qf, 0.60, 0.0, "expiry", "maxq")[0]
    return out


def _stats_fixed(vals, dates):
    """基准固定为 100（=notional0），不用序列首点当分母。

    这样首日建仓费真实体现为净值 < 100；费率=0 时 vals[0]=100，
    数值与 rc._stats 完全一致（其基准恰为序列首点 100）。
    """
    import statistics as _st
    if not vals:
        return {}
    n = len(vals)
    years = n / 244.0
    base = 100.0
    ret = (vals[-1] / base - 1.0) * 100.0
    ann = ((vals[-1] / base) ** (1.0 / years) - 1.0) * 100.0 if years > 0 else 0.0
    peak = base
    mdd = 0.0
    for v in vals:
        peak = max(peak, v)
        mdd = min(mdd, (v / peak - 1.0) * 100.0)
    rets = [(vals[i] / vals[i - 1] - 1.0) for i in range(1, n)]
    vol = _st.pstdev(rets) * (244.0 ** 0.5) * 100.0 if len(rets) > 1 else 0.0
    sharpe = (ann - rc.ic_core.RF * 100.0) / vol if vol else 0.0
    return {"ret": ret, "ann": ann, "mdd": mdd, "vol": vol, "sharpe": sharpe}


def _run(fut, holdings, dates, n0, pv, rate):
    daily, rolls, ic_cum = rc._backtest(fut, holdings, dates)
    events, cum_fee = _fee_events(fut, holdings, dates, rate)
    account = [n0 * (pv[i] / pv[0]) + daily[i] - cum_fee[i]
               for i in range(len(dates))]
    vals = [a / n0 * 100.0 for a in account]
    st = _stats_fixed(vals, dates)
    return {
        "values": vals, "dates": dates, "n_rolls": len(rolls),
        "ret": st["ret"], "ann": st["ann"], "mdd": st["mdd"],
        "vol": st["vol"], "sharpe": st["sharpe"],
        "fee_total": cum_fee[-1] if cum_fee else 0.0,
        "fee_pct_n0": (cum_fee[-1] / n0 * 100.0) if n0 else 0.0,
        "fee_events": events,
    }


def compute(force=False):
    """对全部方案同口径扣费。带缓存。"""
    import time as _time
    now = _time.time()
    if not force and _CACHE["series"] and now - _CACHE["ts"] < 1800:
        return _CACHE["series"]
    base = stc._series()
    if not base:
        return None
    fut, spot, meta, dates, n0, pv = base
    holdings = _holdings_all(base)
    runs = {}
    for key, h in holdings.items():
        gross = _run(fut, h, dates, n0, pv, 0.0)
        net = _run(fut, h, dates, n0, pv, FEE_RATE)
        runs[key] = {"gross": gross, "net": net,
                     "drag_pp": gross["ret"] - net["ret"]}
    series = {"start": dates[0], "end": dates[-1], "points": len(dates),
              "notional0": n0, "rate": FEE_RATE, "runs": runs}
    _CACHE["series"] = series
    _CACHE["ts"] = now
    return series


_CACHE = {"ts": 0.0, "series": None}


if __name__ == "__main__":
    s = compute(force=True)
    if not s:
        print("compute failed")
        raise SystemExit(1)
    print("区间 %s~%s 点数%d 费率万%.2f 名义本金%.0f" %
          (s["start"], s["end"], s["points"], s["rate"] * 10000, s["notional0"]))
    print("%-30s %9s %9s %8s %7s %8s %9s" %
          ("策略", "无费%", "扣费%", "拖累pp", "换手", "费用元", "费用占本金%"))
    for k, r in s["runs"].items():
        g, n = r["gross"], r["net"]
        print("%-30s %9.2f %9.2f %8.2f %7d %8.0f %9.3f" %
              (k, g["ret"], n["ret"], r["drag_pp"], n["n_rolls"],
               n["fee_total"], n["fee_pct_n0"]))
