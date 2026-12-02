#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""全站统一统计口径模块（单一事实源）。

统一规范：
1. 年化收益（CAGR）：均按真实日历天数 (end - start).days / 365.0 计算；
   若终值 <= 0（如高杠杆穿仓），无复利年化含义，返回 None（页面显示「—」）。
2. 最大回撤：自起点基准（或序列首点）起追踪历史峰值，计算 (v / peak - 1) × 100%。
3. 基金/资产组合（nav_stats）：复利净值，日收益 = v[i]/v[i-1] - 1；
   年化波动率 = pstdev(rets) × √252 × 100%；
   夏普率 = (mean(rets) × 252 - RF) / (pstdev(rets) × √252)。
4. 固定手数期货（futures_stats）：固定 1 手非复利头寸，且极端行情下权益可能逼近或跌破 0；
   采用「固定初始现金日盈亏率」r_t = (v[t] - v[t-1]) / base（等价 Δ权益 / 初始现金），
   彻底杜绝负分母翻转符号与除零崩溃；年化波动与夏普与全站同用 √252 与 RF=2%。
   权益曾转负（穿仓）时卡玛比率置 None（页面显示「—」）。
"""
import datetime
import statistics

RF = 0.02
TRADING_DAYS = 252.0


def _calendar_days(dates):
    if not dates or len(dates) < 2:
        return 0
    d0 = datetime.date.fromisoformat(dates[0])
    d1 = datetime.date.fromisoformat(dates[-1])
    return (d1 - d0).days


def nav_stats(values, dates, rf=RF, base=None):
    """复利净值序列统计（永久组合、新生代等资产配置回测）。"""
    if not values or len(values) < 2:
        return {}
    b0 = float(values[0]) if base is None else float(base)
    if b0 <= 0:
        return {}
    peak = b0
    mdd = 0.0
    for v in values:
        if v > peak:
            peak = v
        dd = (v / peak - 1.0) * 100.0
        if dd < mdd:
            mdd = dd
    days = _calendar_days(dates)
    ret = (values[-1] / b0 - 1.0) * 100.0
    ann = ((values[-1] / b0) ** (365.0 / days) - 1.0) * 100.0 if (days > 0 and values[-1] > 0) else None
    rets = [values[i] / values[i - 1] - 1.0 for i in range(1, len(values)) if values[i - 1] > 0]
    sd = statistics.pstdev(rets) if len(rets) > 1 else 0.0
    vol = sd * (TRADING_DAYS ** 0.5) * 100.0
    sharpe = (statistics.mean(rets) * TRADING_DAYS - rf) / (sd * (TRADING_DAYS ** 0.5)) if sd > 0 else 0.0
    calmar = (ann / abs(mdd)) if (ann is not None and -100.0 < mdd < -0.01) else None
    return {
        "ret": ret, "ann": ann if ann is not None else 0.0,
        "mdd": mdd, "sharpe": sharpe, "vol": vol, "calmar": calmar,
    }


def futures_stats(values, dates, rf=RF, base=100.0):
    """固定初始现金期货净值统计（基准固定为 100.0，保留首日建仓费影响）。

    日收益率按 Δv / base（固定初始现金分母），保证：
    - 权益跌破 0 时不发生负分母反转或除零异常；
    - 反映固定 1 手名义头寸的真实收益波动比。
    """
    if not values or len(values) < 2:
        return {}
    b0 = float(base)
    peak = b0
    mdd = 0.0
    min_val = values[0]
    min_idx = 0
    for i, v in enumerate(values):
        if v > peak:
            peak = v
        dd = (v / peak - 1.0) * 100.0
        if dd < mdd:
            mdd = dd
        if v < min_val:
            min_val = v
            min_idx = i
    ever_negative = min_val <= 0.0
    days = _calendar_days(dates)
    ret = (values[-1] / b0 - 1.0) * 100.0
    if days > 0 and values[-1] > 0:
        ann = ((values[-1] / b0) ** (365.0 / days) - 1.0) * 100.0
    else:
        ann = None
    # 固定初始现金口径日收益（含首日建仓费跳动前的逐日变化）
    pnl_rets = [(values[i] - values[i - 1]) / b0 for i in range(1, len(values))]
    sd = statistics.pstdev(pnl_rets) if len(pnl_rets) > 1 else 0.0
    vol = sd * (TRADING_DAYS ** 0.5) * 100.0
    sharpe = (statistics.mean(pnl_rets) * TRADING_DAYS - rf) / (sd * (TRADING_DAYS ** 0.5)) if sd > 0 else 0.0
    calmar = (ann / abs(mdd)) if (ann is not None and not ever_negative and -100.0 < mdd < -0.01) else None
    return {
        "ret": ret, "ann": ann, "mdd": mdd, "vol": vol,
        "sharpe": sharpe, "calmar": calmar,
        "ever_negative": ever_negative,
        "min_val": min_val,
        "min_date": dates[min_idx],
    }
