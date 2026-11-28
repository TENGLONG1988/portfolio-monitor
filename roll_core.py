#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
IC 滚期策略对比引擎（独立于双擎口径的可选策略研究）。

背景（用户 2026-11-27）：质疑「到期展下月太简单粗暴，还能吃到贴水吗」。
本模块用与 ic_core 相同的真实 bars / 现货事实源，对比多种换月策略：
- base      到期展下月（= ic_core 现有口径，作为基线校验）
- deep      到期日展到「年化贴水率最高」的合约，持有到该合约到期
- early     到期前 N 天提前展到年化贴水最高的合约（避开到期日流动性）
- thresh    仅当远月年化贴水高出近月超过阈值时才展远月，否则展下月

设计纪律（rootcause-guard）：
1. 标的/到期日/净值全部从缓存与合约代码派生，不写死。
2. 换月价差单列、不计入盯市；逐日盯市口径与 ic_core 一致。
3. 候选合约必须当日有真实报价且未到期，缺报价则不换。
4. 不引入永久组合担保腿的再口径：账户框架直接复用 ic_core 的
   guarantee0=notional0、净值=担保市值+IC盯市，保持与基线可比。
5. 回测收益不扣冲击成本；远月流动性差，报告显式给出换手次数与实盘折扣提示。
"""
import datetime
import json
import os
import re
import statistics

import ic_core

BASE = os.path.dirname(os.path.abspath(__file__))
MULT = ic_core.MULT
_CACHE = {"ts": 0.0, "series": None}
_TTL = 1800
MAX_TERM_DAYS = 200   # 候选合约最大剩余期限（自然日），避免流动性过差的超远月

STRATEGIES = (
    {"key": "base", "label": "到期展下月（基线）", "desc": "持有当月合约，到期日收盘换最近月"},
    {"key": "quarter", "label": "季月滚动（推荐）", "desc": "始终持有60-130天季月合约，选年化贴水最高者，到期换月"},
    {"key": "deep", "label": "到期展深贴水月", "desc": "到期日换年化贴水率最高的合约，持有到期"},
    {"key": "early", "label": "提前8天展深贴水月", "desc": "到期前8个自然日提前换年化贴水最高合约"},
    {"key": "thresh", "label": "贴水阈值择时", "desc": "远月年化贴水高出近月>2pp才换远月，否则换下月"},
)
# 季月策略的剩余期限窗口（自然日），与临时验证一致
QUARTER_LO, QUARTER_HI = 60, 130


def _load():
    with open(os.path.join(BASE, ".ic_nav_cache.json"), encoding="utf-8") as f:
        c = json.load(f)
    return c["fut"], c["spot"]


def _meta(fut):
    """从合约代码派生到期日，只用缓存里实际存在的合约。"""
    out = {}
    for code in fut:
        m = re.fullmatch(r"IC(\d{2})(\d{2})", code)
        if not m:
            continue
        yy, mm = int(m.group(1)), int(m.group(2))
        if not 1 <= mm <= 12:
            continue
        out[code] = ic_core.third_friday(2000 + yy, mm)
    return out


def _ann_discount(spot_price, fut_price, days_left):
    """年化贴水率%，与 ic_core._basis_rows 同口径：正=贴水。"""
    if spot_price <= 0 or days_left <= 0:
        return 0.0
    return (spot_price - fut_price) / spot_price * 365.0 / days_left * 100.0


def _candidates(fut, spot, meta, d, dd):
    """当日有真实报价、未到期、期限<=MAX_TERM_DAYS 的合约。"""
    sp = spot.get(d)
    if sp is None:
        return []
    out = []
    for code, exp in meta.items():
        if d not in fut.get(code, {}):
            continue
        dl = (exp - dd).days
        if dl <= 0 or dl > MAX_TERM_DAYS:
            continue
        fp = fut[code][d]
        out.append({"code": code, "exp": exp, "days": dl, "fut": fp,
                    "ann": _ann_discount(sp, fp, dl)})
    return out


def _pick(cands, strategy, thresh=2.0):
    """按策略选目标合约；返回 code 或 None。"""
    if not cands:
        return None
    near = min(cands, key=lambda x: (x["exp"], x["code"]))
    if strategy == "base":
        return near["code"]
    best = max(cands, key=lambda x: (x["ann"], -x["days"], x["code"]))
    if strategy in ("deep", "early"):
        return best["code"]
    if strategy == "thresh":
        return best["code"] if best["ann"] - near["ann"] > thresh else near["code"]
    raise ValueError("unknown strategy: " + str(strategy))


def _build_holdings(fut, spot, meta, dates, strategy, early_days=8, thresh=2.0):
    """生成每个交易日的目标持仓合约。决策点=当前持仓到期日（或提前N天）。"""
    holdings = {}
    current = None
    cur_exp = None
    for d in dates:
        dd = datetime.date.fromisoformat(d)
        need = False
        if current is None:
            need = True
        elif strategy == "early":
            # 提前 N 自然日换月：与 ic_core 不同，这是本策略主动设计，故用 <=
            if (cur_exp - dd).days <= early_days:
                need = True
        else:
            # 对齐 ic_core._basis_rows：到期日当天仍持旧合约（expiry>=d），次日才换
            if dd > cur_exp:
                need = True
        if need:
            cands = _candidates(fut, spot, meta, d, dd)
            if strategy == "quarter":
                cands = [x for x in cands if QUARTER_LO <= x["days"] <= QUARTER_HI]
            picked = _pick(cands, "deep" if strategy == "quarter" else strategy, thresh)
            if picked:
                current = picked
                cur_exp = meta[picked]
            # 无候选则维持原持仓（若原持仓当日仍有报价，盯市照常；否则跳过）
        holdings[d] = current
    return holdings


def _backtest(fut, holdings, dates):
    """严格复刻 ic_core.compute 的盯市：返回 (逐日累计IC盈亏, 展期事件, 总额)。

    换月日旧合约已退市无报价，盯市损益计到其最后收盘(prev_close)；
    展期价差取「旧合约最后交易日」当日新合约报价，单列不计入当日盯市。
    """
    ic_cum = 0.0
    pos = None
    prev_close = None
    prev_d = None
    rolls = []
    daily = [0.0] * len(dates)
    for i, d in enumerate(dates):
        code = holdings.get(d)
        close = fut.get(code, {}).get(d) if code else None
        if close is None:
            daily[i] = ic_cum
            continue
        if pos is None:
            pos, prev_close, prev_d = code, close, d
        elif code == pos:
            ic_cum += (close - prev_close) * MULT
            prev_close, prev_d = close, d
        else:
            old_close = prev_close
            new_same_day = fut.get(code, {}).get(prev_d)
            base = new_same_day if new_same_day else close
            spread = base - old_close
            rolls.append({"d": prev_d, "from": pos, "to": code,
                          "spread": spread,
                          "spread_pct": spread / old_close * 100.0 if old_close else 0.0})
            pos, prev_close, prev_d = code, close, d
        daily[i] = ic_cum
    return daily, rolls, ic_cum


def _stats(values, dates):
    """与 ic_core._stats 同口径的收益指标。"""
    if not values:
        return {}
    n = len(values)
    years = n / 244.0
    ret = (values[-1] / values[0] - 1.0) * 100.0
    ann = ((values[-1] / values[0]) ** (1.0 / years) - 1.0) * 100.0 if years > 0 else 0.0
    peak = values[0]
    mdd = 0.0
    for v in values:
        peak = max(peak, v)
        mdd = min(mdd, (v / peak - 1.0) * 100.0)
    rets = [(values[i] / values[i - 1] - 1.0) for i in range(1, n)]
    vol = statistics.pstdev(rets) * (244.0 ** 0.5) * 100.0 if len(rets) > 1 else 0.0
    sharpe = (ann - ic_core.RF * 100.0) / vol if vol else 0.0
    return {"ret": ret, "ann": ann, "mdd": mdd, "vol": vol, "sharpe": sharpe}


def compute(force=False):
    """返回所有策略的可比回测结果，失败返回 None（fail-closed）。"""
    import time as _time
    now = _time.time()
    if not force and _CACHE["series"] and now - _CACHE["ts"] < _TTL:
        return _CACHE["series"]

    fut, spot = _load()
    meta = _meta(fut)
    if not meta:
        return None
    try:
        import permanent_core
        perm = permanent_core.compute()
    except Exception:
        return None
    if not perm or not perm.get("dates"):
        return None
    # 日期序列严格对齐 ic_core：以永久组合交易日为骨架，只保留有现货+有合约报价的日子。
    # 否则基线口径会与现有双擎页差十几个百分点，策略对比失去意义。
    all_days = set(d for code in fut for d in fut[code])
    dates = [d for d in perm["dates"] if d in spot and d in all_days
             and _candidates(fut, spot, meta, d, datetime.date.fromisoformat(d))]
    if len(dates) < 250:
        return None
    pmap = dict(zip(perm["dates"], perm["values"]))
    perm_vals = [pmap[d] for d in dates]
    perm_start = perm_vals[0]

    # 起点名义 = 首日近月合约收盘 × 乘数（与 ic_core 同口径）
    first_cands = _candidates(fut, spot, meta, dates[0], datetime.date.fromisoformat(dates[0]))
    if not first_cands:
        return None
    first_code = min(first_cands, key=lambda x: x["exp"])["code"]
    notional0 = fut[first_code][dates[0]] * MULT
    guarantee0 = notional0

    results = {}
    for cfg in STRATEGIES:
        key = cfg["key"]
        holdings = _build_holdings(fut, spot, meta, dates, key)
        daily_ic, rolls, ic_cum = _backtest(fut, holdings, dates)
        account = [guarantee0 * (perm_vals[i] / perm_start) + daily_ic[i]
                   for i in range(len(dates))]
        base = account[0]
        values = [a / base * 100.0 for a in account]
        st = _stats(values, dates)
        ic_ret = ic_cum / notional0 * 100.0
        sp = [r["spread_pct"] for r in rolls]
        results[key] = {
            **cfg,
            "values": values, "dates": dates,
            "ret": st["ret"], "ann": st["ann"], "mdd": st["mdd"],
            "vol": st["vol"], "sharpe": st["sharpe"],
            "ic_pnl": ic_cum, "ic_ret": ic_ret,
            "n_rolls": len(rolls),
            "spread_mean": sum(sp) / len(sp) if sp else 0.0,
            "spread_neg": sum(1 for x in sp if x < 0) / len(sp) if sp else 0.0,
            "events": rolls[-12:],
            "last_holding": holdings.get(dates[-1]),
        }

    series = {
        "start": dates[0], "end": dates[-1], "points": len(dates),
        "notional0": notional0, "runs": results,
    }
    _CACHE["series"] = series
    _CACHE["ts"] = now
    return series
