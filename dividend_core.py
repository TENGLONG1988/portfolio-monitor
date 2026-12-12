#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""股息率模式 2.0 量化增强版（D8：红利低波质量）引擎与自动量化组合。

规范源（Google Drive AI 可读版规范文档）：
https://docs.google.com/document/d/1aZjELwCMaf7Lwxt88a09Obt95dJZx5duGlYl-YJZO_M/edit?usp=drivesdk

核心口诀：持股守息，等待过激；若无过激，持股守息。
核心机制（D8 增强版）：
- 2.0 买卖闭环：>= 4.0% 买入 / < 3.0% 过激止盈 / 扣非 EPS 同比 <= -10% 止损。
- 质量与防陷阱：剔除 ST/*ST/退、僵尸断档分红、>15% 或 3x 异常特别分红、非金融资产负债率 > 65%。
- 右侧防飞刀与风险平价：含息复权价 TR >= TR-MA60 才允许建仓；按 Yield/Vol120 排序；
  每季初清扫闲置分红现金并按 1/Vol120 逆波动率权重再平衡（偏离 > 1.5% 调仓）。
"""
import bisect
import datetime
import html as _html
import json
import math
import os

import dividend_data as dd
from cache_io import TTLCache
from metrics import nav_stats

BASE = os.path.dirname(os.path.abspath(__file__))
SPEC_URL = "https://docs.google.com/document/d/1aZjELwCMaf7Lwxt88a09Obt95dJZx5duGlYl-YJZO_M/edit?usp=drivesdk"

INITIAL = 100.0
BUY_YIELD = 4.0
SELL_YIELD = 3.0
MIN_DIV_YEARS = 5
SLOTS = 25
STOCK_CAP = 0.04
INDUSTRY_CAP = 0.20
FEE_RATE = 0.00025           # 买卖双边券商佣金（万 2.5）
STAMP_TAX = 0.0005           # A 股卖出印花税（万 5）
DIV_TAX_SHORT = 0.10         # 持股不足 365 自然日红利税（10%，满 1 年免税）
QTR_SELL = -10.0             # 季报扣非同比 <= -10% 卖出
MAX_SUSTAINABLE_YIELD = 15.0 # 异常高息（特别分红/暴雷估值陷阱）上限
MAX_DIV_SPIKE_RATIO = 3.0    # 单年每股现金超近 3 年中位数 3 倍判为不可持续
ENTRY_MA_DAYS = 60           # 含息价格 TR-MA60 入场防接飞刀（0 表示关闭）
VOL_WINDOW = 120             # 120 日已实现年化波动率窗口
VOL_FLOOR = 0.15             # 逆波动率权重分母下限（15%）
REBAL_BAND = 0.015           # 季度再平衡偏离容忍带（1.5% 组合市值）
MAX_DEBT_RATIO = 65.0        # 非金融行业资产负债率上限（%）

DEFAULTS = {
    "buy_yield": BUY_YIELD,
    "sell_yield": SELL_YIELD,
    "min_years": MIN_DIV_YEARS,
    "slots": SLOTS,
    "stock_cap": STOCK_CAP,
    "industry_cap": INDUSTRY_CAP,
    "fee_rate": FEE_RATE,
    "stamp_tax": STAMP_TAX,
    "div_tax_short": DIV_TAX_SHORT,
    "qtr_sell": QTR_SELL,
    "max_yield": MAX_SUSTAINABLE_YIELD,
    "spike_ratio": MAX_DIV_SPIKE_RATIO,
    "entry_ma_days": ENTRY_MA_DAYS,
    "vol_window": VOL_WINDOW,
    "vol_floor": VOL_FLOOR,
    "rebal_band": REBAL_BAND,
    "max_debt": MAX_DEBT_RATIO,
    "use_deduct": True,
    "inv_vol_rebal": True,
    "rebal_qtr": True,
    "rank_mode": "yield_vol",
}

PRINCIPLES = (
    ("01 安全边际", "股息率 >= 4% 且 TR >= MA60", "高息筑底同时拒绝左侧接飞刀"),
    ("02 季报原则", "扣非同比 <= -10% + 负债<=65%", "2.0 扣非排雷 + 非金融低杠杆防双杀"),
    ("03 不择时", "不看大盘与宏观信号", "仅在个股含息趋势右确认后按信号建仓"),
    ("04 非长期持股", "跌破 3% 估值过激即止盈", "兑现 +33.33% 估值价差，不执着五年均值"),
    ("05 分散与风控", "25 只 · 季度逆波再平衡 · 行业<=20%", "清扫闲置现金 + 1/Vol 配权压低极端回撤"),
    ("06 黑匣子", "连续分红>=5年 + Yield/Vol 排序", "以股息率/波动率筛选高性价比红利低波标的"),
)

NOTES = [
    "规范依据：在《股息率模式（高股息之家 1.0/2.0）策略完整规范文档》基础上升级为 D8（2.0 红利低波质量增强版），延续「持股守息，等待过激；若无过激，持股守息」。",
    "2.0 质量双门槛：季报止损采用同季扣非每股收益（DEDUCT_BASIC_EPS）同比 <= -10%（缺扣非时回退归母净利润同比 SJLTZ）；非金融企业剔除最新资产负债率 > 65% 的高杠杆标的（金融行业豁免）。",
    "防飞刀与防陷阱：仅统计已完结财年现金分红且未断档连续 >= 5 年，剔除 ST/退、股息率 > 15% 与 3 倍异常特别分红；建仓须满足个股含息复权价 TR >= TR-MA60（卖出仍只看 <3% 与季报）。",
    "逆波配权与现金清扫：候选池按 股息率/120日波动率（Yield/Vol）降序选股（满仓 25 只、一级行业 <= 20%）；每季初清扫闲置分红现金并按 1/Vol120 权重再平衡（偏离 > 1.5% 执行）。",
    "双净值与摩擦核算：同步计算「含息再投资净值（Total Return）」与「纯价格净值（Price Return）」，停牌日沿用最近有效收盘价估值；计入双边万 2.5 佣金、卖出万 5 印花税及持股未满 1 年 10% 红利税；季度再平衡严格守单股 <= 4% 与一级行业 <= 20% 上限。",
    "样本边界说明：受公开免费接口所限，ST/退市过滤基于最新简称且不含已退市无日线标的，存在静态名称与退市幸存者偏差，回测收益仅供参考，不构成实盘保证。",
]


def _esc(s):
    return _html.escape(str(s or ""), quote=True)


def _primary_industry(ind):
    return (ind or "未知").split("-")[0].strip() or "未知"


def _is_st(name):
    t = (name or "").upper()
    return ("ST" in t) or ("退" in (name or ""))


def _div_events(code, divs):
    """分红与送转事件整理：严格拆分除权前每股派现与除权后摊薄每股分红。

    - cash_ps_raw     = cash10 / 10.0：除权前 1 股实际收到的税前现金（用于账户派息与 TR 复权收益率）
    - cash_ps_diluted = cash_ps_raw / (1 + ratio)：除权后 1 股摊薄分红（用于除权后未复权股价的股息率分子）
    - ratio           = bonus10 / 10.0：每 1 股送转扩股比例（纯送转 cash10==0 也保留）
    """
    out = []
    for r in divs.get(code, []):
        ratio = float(r.get("bonus10") or 0.0) / 10.0
        cash_ps_raw = float(r.get("cash10") or 0.0) / 10.0
        cash_ps_diluted = cash_ps_raw / (1.0 + ratio)
        out.append({"year": r["year"], "notice": r["notice"],
                    "ex_date": r["ex_date"], "cash_ps_raw": cash_ps_raw,
                    "cash_ps_diluted": cash_ps_diluted, "ratio": ratio})
    out.sort(key=lambda x: (x["notice"], x["ex_date"]))
    return out


def _year_table(evs):
    """按年度预聚合现金分红：{year: (最后公告日, 最早除权日, 摊薄后每股现金)}。
    纯送转（cash_ps_diluted <= 0）不计入连续现金分红年数。
    """
    tbl = {}
    for e in evs:
        if e["cash_ps_diluted"] <= 0:
            continue
        y = e["year"]
        last_notice, first_ex, cash = tbl.get(y, ("", "9999-99-99", 0.0))
        if e["notice"] > last_notice:
            last_notice = e["notice"]
        if e["ex_date"] < first_ex:
            first_ex = e["ex_date"]
        cash += e["cash_ps_diluted"]
        tbl[y] = (last_notice, first_ex, cash)
    return tbl


def _build_tr_signals(codes, prices, evs, ma_days, vol_window):
    """逐股计算零未来函数含息复权趋势线（TR >= TR-MA）与 120 日年化波动率。"""
    ma_ok, vol_map = {}, {}
    for c in codes:
        pm = prices.get(c, {})
        ds = sorted(pm.keys())
        if len(ds) < 2:
            continue
        vs = [pm[d] for d in ds]
        ex_map = {}
        for e in evs[c]:
            pc_c, pc_r = ex_map.get(e["ex_date"], (0.0, 0.0))
            ex_map[e["ex_date"]] = (pc_c + e["cash_ps_raw"], pc_r + e["ratio"])
        tr, rets = [vs[0]], [0.0]
        for i in range(1, len(vs)):
            cps, rat = ex_map.get(ds[i], (0.0, 0.0))
            r = ((vs[i] * (1.0 + rat) + cps) / vs[i - 1] - 1.0) if vs[i - 1] > 0 else 0.0
            if r > 0.11:
                r = 0.11
            elif r < -0.11:
                r = -0.11
            rets.append(r)
            tr.append(tr[-1] * (1.0 + r))
        m_d, v_d = {}, {}
        s_ma = sv1 = sv2 = 0.0
        for i, d in enumerate(ds):
            s_ma += tr[i]
            sv1 += rets[i]
            sv2 += rets[i] * rets[i]
            if ma_days > 0 and i >= ma_days:
                s_ma -= tr[i - ma_days]
            if i >= vol_window:
                sv1 -= rets[i - vol_window]
                sv2 -= rets[i - vol_window] * rets[i - vol_window]
            if d >= "2006-01-01":
                if ma_days > 0 and i >= ma_days - 1:
                    m_d[d] = (tr[i] >= s_ma / ma_days)
                if i >= vol_window:
                    mn = sv1 / vol_window
                    v_d[d] = math.sqrt(max(1e-10, sv2 / vol_window - mn * mn) * 252.0)
        ma_ok[c] = m_d
        vol_map[c] = v_d
    return ma_ok, vol_map


def _build_timelines(codes, tbl, fins, debts, qtr_sell, use_deduct=True, evs=None):
    """构建离散可见时间线（分红、扣非季报、负债率），保证 O(log n) 零未来函数。"""
    vis_tl, q_tl, debt_tl = {}, {}, {}
    for c in codes:
        pts = sorted((max(info[0], info[1]), y, info[2])
                     for y, info in tbl[c].items())
        vis_tl[c] = (
            [p[0] for p in pts],
            [p[1] for p in pts],
            [p[2] for p in pts],
        )
        qd, qbad_v, qyoy_v = [], [], []
        by_rp = {}
        fs = fins[c]
        i = 0
        while i < len(fs):
            nt = fs[i]["notice"]
            batch = []
            while i < len(fs) and fs[i]["notice"] == nt:
                batch.append(fs[i])
                i += 1
            for x in batch:
                if x.get("deps") is not None and x.get("report"):
                    by_rp[x["report"]] = float(x["deps"])
            latest = max(batch, key=lambda f: f.get("report", ""))
            rp = latest.get("report", "")
            sj = float(latest["sjltz"])
            yoy = sj
            if use_deduct and len(rp) >= 10 and latest.get("deps") is not None:
                prev_rp = str(int(rp[:4]) - 1) + rp[4:]
                if prev_rp in by_rp:
                    cur_d, prv_d = float(latest["deps"]), by_rp[prev_rp]
                    # 若两期之间发生送转扩股，按除权因子调整上期 EPS 口径，防止股本扩张触发误止损
                    split_f = 1.0
                    if evs and c in evs:
                        for ev in evs[c]:
                            if ev["ratio"] > 0 and prev_rp < ev["ex_date"] <= nt:
                                split_f *= (1.0 + ev["ratio"])
                    adj_prv = prv_d / split_f if split_f > 1.0 else prv_d
                    if adj_prv > 0.01:
                        yoy = (cur_d - adj_prv) / adj_prv * 100.0
                    elif cur_d <= 0:
                        yoy = -100.0
            qd.append(nt)
            qbad_v.append(yoy <= qtr_sell)
            qyoy_v.append(yoy)
        q_tl[c] = (qd, qbad_v, qyoy_v)

        dd_dates, dd_vals = [], []
        ds = debts.get(c, [])
        j = 0
        while j < len(ds):
            nt = ds[j]["notice"]
            batch = []
            while j < len(ds) and ds[j]["notice"] == nt:
                batch.append(ds[j])
                j += 1
            latest_d = max(batch, key=lambda x: x.get("report", ""))
            dd_dates.append(nt)
            dd_vals.append(float(latest_d["dar"]))
        debt_tl[c] = (dd_dates, dd_vals)
    return vis_tl, q_tl, debt_tl


def _debt_at(d_c, day):
    dd_dates, dd_vals = d_c
    i = bisect.bisect_right(dd_dates, day) - 1
    return dd_vals[i] if i >= 0 else None


def _eval_div_state(vis_c, day, px, max_yield=MAX_SUSTAINABLE_YIELD,
                    spike_ratio=MAX_DIV_SPIKE_RATIO):
    """在交易日 day 评估股息率、连续分红年数与可持续性（无未来函数）。

    返回 (yield_pct, consec_years, unsustainable, fiscal_year)。
    - 只取已完结财年 y <= cal_year - 1，避免未完结财年中报覆盖完整年报。
    - 要求最近派息财年 fy >= min_fy（9月前为 cal_year-2，9月起须已派 cal_year-1），
      杜绝多年停派的僵尸股继续沿用陈年高分红。
    """
    vd, vy, vc = vis_c
    k = bisect.bisect_right(vd, day)
    if k == 0 or px <= 0:
        return 0.0, 0, False, None
    cy, cm = int(day[:4]), int(day[5:7])
    min_fy = cy - 1 if cm >= 9 else cy - 2
    max_fy = cy - 1
    by_y = {}
    for i in range(k):
        y = vy[i]
        if y <= max_fy:
            by_y[y] = vc[i]
    if not by_y:
        return 0.0, 0, False, None
    fy = max(by_y)
    if fy < min_fy:
        return 0.0, 0, False, None
    n, yy = 0, fy
    while yy in by_y:
        n += 1
        yy -= 1
    cash_now = by_y[fy]
    priors = sorted(by_y[y] for y in range(fy - 3, fy) if y in by_y)
    unsust = (len(priors) >= 2 and cash_now > spike_ratio * priors[len(priors) // 2])
    yld = cash_now / px * 100.0
    if yld > max_yield:
        unsust = True
    return yld, n, unsust, fy


def _qtr_state(q_c, day):
    qd, qbad_v, qyoy_v = q_c
    i = bisect.bisect_right(qd, day) - 1
    if i < 0:
        return False, None
    return bool(qbad_v[i]), qyoy_v[i]


def simulate(prices, divs, fin, stocks, params=None, debt=None):
    """按 D8（2.0 红利低波质量增强）规则跑通全市场自动量化组合。"""
    p = dict(DEFAULTS)
    p.update(params or {})
    debt = debt or {}

    valid_stocks = [s for s in stocks if not _is_st(s.get("name", ""))]
    codes = [s["code"] for s in valid_stocks]
    if not codes:
        return None
    info = {s["code"]: {**s, "ind1": _primary_industry(s.get("industry", ""))}
            for s in valid_stocks}
    evs = {c: _div_events(c, divs) for c in codes}
    tbl = {c: _year_table(evs[c]) for c in codes}
    fins = {c: sorted(fin.get(c, []), key=lambda x: (x["notice"], x.get("report", "")))
            for c in codes}
    debts = {c: sorted(debt.get(c, []), key=lambda x: (x["notice"], x.get("report", "")))
             for c in codes}
    vis_tl, q_tl, debt_tl = _build_timelines(
        codes, tbl, fins, debts, p["qtr_sell"], use_deduct=bool(p["use_deduct"]), evs=evs)
    ma_ok, vol_map = _build_tr_signals(
        codes, prices, evs, int(p["entry_ma_days"]), int(p["vol_window"]))

    ex_by_date = {}
    for c in codes:
        for e in evs[c]:
            ex_by_date.setdefault(e["ex_date"], []).append((c, e["cash_ps_raw"], e["ratio"]))

    # 全市场高息策略从 2006 年股改后连续派息数据完备期起算
    dates = sorted({d for c in codes for d in prices.get(c, {}) if d >= "2006-01-01"})
    if len(dates) < 2:
        return None

    cash = INITIAL
    shares = {}
    buy_meta = {}
    last_px = {}
    dates_out, values_out, price_values_out, trades = [], [], [], []
    started = False
    px_nav = INITIAL
    prev_total = INITIAL
    rebal_count = 0
    rebal_events = []
    last_q = ""

    for d in dates:
        px = {}
        for c in codes:
            val = prices.get(c, {}).get(d)
            if val and val > 0:
                px[c] = val
                last_px[c] = val

        div_today = 0.0
        for code, cash_ps_raw, ratio in ex_by_date.get(d, []):
            if code in shares:
                if cash_ps_raw > 0:
                    tax_rate = 0.0
                    bdate = buy_meta.get(code, {}).get("date")
                    if bdate and p.get("div_tax_short", 0.0) > 0:
                        held_days = (datetime.date.fromisoformat(d) -
                                     datetime.date.fromisoformat(bdate)).days
                        if held_days < 365:
                            tax_rate = float(p["div_tax_short"])
                    dcash = shares[code] * cash_ps_raw * (1.0 - tax_rate)
                    cash += dcash
                    div_today += dcash
                if ratio:
                    shares[code] *= (1.0 + ratio)
                    if code in buy_meta:
                        buy_meta[code]["price"] /= (1.0 + ratio)

        mv = sum(shares[c] * last_px[c] for c in shares if c in last_px)
        total = cash + mv
        if started:
            px_nav *= max(0.0, (total - div_today) / max(1e-9, prev_total))
            dates_out.append(d)
            values_out.append(total)
            price_values_out.append(px_nav)
            prev_total = total

        # 季度逆波再平衡 + 闲置分红现金清扫
        cur_q = d[:4] + "-" + str((int(d[5:7]) - 1) // 3)
        if p["rebal_qtr"] and started and cur_q != last_q and len(shares) >= 5:
            last_q = cur_q
            tradable = [c for c in shares if c in px]
            if tradable:
                target_invest = total * min(1.0, len(shares) / float(p["slots"]))
                frozen_mv = sum(shares[c] * last_px[c] for c in shares if c not in px)
                avail = max(0.0, target_invest - frozen_mv)
                if p["inv_vol_rebal"]:
                    raw_w = {
                        c: 1.0 / max(p["vol_floor"], vol_map.get(c, {}).get(d, 0.30))
                        for c in tradable
                    }
                else:
                    raw_w = {c: 1.0 for c in tradable}
                # 按单股上限（stock_cap）与一级行业上限（industry_cap）裁剪再平衡目标市值
                sw = sum(raw_w.values())
                tgt_mv = {c: min(avail * (raw_w[c] / sw), total * p["stock_cap"]) for c in tradable}
                # 行业上限约束：含停牌持仓市值，防止逆波配权加仓击穿 20% 行业红线
                ind_frozen = {}
                for c in shares:
                    if c not in px and c in last_px:
                        ind_c = info[c]["ind1"]
                        ind_frozen[ind_c] = ind_frozen.get(ind_c, 0.0) + shares[c] * last_px[c]
                by_ind = {}
                for c in tradable:
                    by_ind.setdefault(info[c]["ind1"], []).append(c)
                for ind_c, cs in by_ind.items():
                    ind_cap_mv = max(0.0, total * p["industry_cap"] - ind_frozen.get(ind_c, 0.0))
                    ind_sum = sum(tgt_mv[c] for c in cs)
                    if ind_sum > ind_cap_mv and ind_sum > 1e-9:
                        scale = ind_cap_mv / ind_sum
                        for c in cs:
                            tgt_mv[c] *= scale
                sell_cost = p["fee_rate"] + p.get("stamp_tax", 0.0)
                band_mv = total * p["rebal_band"]
                q_trims, q_adds = [], []
                for c in tradable:
                    diff = shares[c] * px[c] - tgt_mv[c]
                    if diff > band_mv:
                        shares[c] -= diff / px[c]
                        cash += diff * (1.0 - sell_cost)
                        rebal_count += 1
                        q_trims.append("{} {}".format(c, info[c]["name"]))
                for c in tradable:
                    need = tgt_mv[c] - shares[c] * px[c]
                    if need > band_mv and cash > 1e-6:
                        spend = min(need, cash / (1.0 + p["fee_rate"]))
                        old_q = shares[c]
                        add_q = spend / px[c]
                        if c in buy_meta and old_q + add_q > 0:
                            buy_meta[c]["price"] = (
                                buy_meta[c]["price"] * old_q + spend
                            ) / (old_q + add_q)
                        shares[c] = old_q + add_q
                        cash -= spend * (1.0 + p["fee_rate"])
                        rebal_count += 1
                        q_adds.append("{} {}".format(c, info[c]["name"]))
                if q_trims or q_adds:
                    rebal_events.append({"date": d, "trims": q_trims, "adds": q_adds,
                                         "count": len(q_trims) + len(q_adds)})

        sold_today = False
        for code in list(shares):
            if code not in px:
                continue
            y, _, _, _ = _eval_div_state(vis_tl[code], d, px[code],
                                         p["max_yield"], p["spike_ratio"])
            qbad, _ = _qtr_state(q_tl[code], d)
            if y < p["sell_yield"] or qbad:
                amount = shares[code] * px[code]
                fee = amount * (p["fee_rate"] + p.get("stamp_tax", 0.0))
                cash += amount - fee
                if qbad:
                    reason = "扣非/季报同比<={:.0f}%".format(p["qtr_sell"])
                elif y <= 0:
                    reason = "年度分红断档停派"
                else:
                    reason = "股息率<{:.1f}%（估值过激止盈）".format(p["sell_yield"])
                trades.append({
                    "date": d, "code": code, "name": info[code]["name"],
                    "industry": info[code]["ind1"],
                    "action": "卖出", "price": round(px[code], 3),
                    "shares": round(shares[code], 2),
                    "amount": round(amount, 2), "fee": round(fee, 2),
                    "yield": round(y, 2), "reason": reason,
                })
                del shares[code]
                buy_meta.pop(code, None)
                sold_today = True

        if len(shares) >= p["slots"] and not sold_today:
            continue

        cands = []
        ma_days = int(p["entry_ma_days"])
        for code in codes:
            if code in shares or code not in px:
                continue
            qbad, _ = _qtr_state(q_tl[code], d)
            if qbad:
                continue
            ind1 = info[code]["ind1"]
            if p["max_debt"] is not None and ind1 != "金融":
                dar = _debt_at(debt_tl[code], d)
                if dar is not None and dar > p["max_debt"]:
                    continue
            y, yrs, unsust, _ = _eval_div_state(
                vis_tl[code], d, px[code], p["max_yield"], p["spike_ratio"])
            if yrs < p["min_years"] or unsust or y < p["buy_yield"]:
                continue
            if ma_days > 0 and not ma_ok.get(code, {}).get(d, False):
                continue
            v = vol_map.get(code, {}).get(d)
            score = (y / max(p["vol_floor"], v if v else 0.45)) if p["rank_mode"] == "yield_vol" else y
            cands.append((score, y, code))
        cands.sort(key=lambda x: (-x[0], x[2]))

        bought_any = False
        for _, y, code in cands:
            if len(shares) >= p["slots"]:
                break
            target = total * p["stock_cap"]
            ind = info[code]["ind1"]
            ind_mv = sum(shares[c] * last_px[c] for c in shares
                         if c in last_px and info[c]["ind1"] == ind)
            if ind_mv + target > total * p["industry_cap"] + 1e-9:
                continue
            spend = min(target, cash / (1.0 + p["fee_rate"]))
            if spend <= 1e-6:
                break
            qty = spend / px[code]
            fee = spend * p["fee_rate"]
            cash -= spend + fee
            shares[code] = qty
            buy_meta[code] = {"date": d, "price": px[code]}
            bought_any = True
            trades.append({
                "date": d, "code": code, "name": info[code]["name"],
                "industry": info[code]["ind1"],
                "action": "买入", "price": round(px[code], 3),
                "shares": round(qty, 2), "amount": round(spend, 2),
                "fee": round(fee, 2), "yield": round(y, 2),
                "reason": "D8达标（TR>=MA60/低杠杆/高Yield/Vol）",
            })

        if not started and bought_any:
            started = True
            dates_out.append(d)
            values_out.append(INITIAL)
            price_values_out.append(INITIAL)
            prev_total = INITIAL
            last_q = cur_q

    if not started or len(dates_out) < 2:
        return None

    end_day = dates_out[-1]
    end_total = values_out[-1]

    # 当前自动量化持仓组合
    holdings = []
    ind_map = {}
    for code, qty in shares.items():
        p_now = last_px.get(code)
        if not p_now:
            continue
        mv = qty * p_now
        w_pct = mv / end_total * 100.0
        yld, yrs, _, fy = _eval_div_state(
            vis_tl[code], end_day, p_now, p["max_yield"], p["spike_ratio"])
        _, qyoy = _qtr_state(q_tl[code], end_day)
        dar = _debt_at(debt_tl[code], end_day)
        v_now = vol_map.get(code, {}).get(end_day)
        bp = buy_meta.get(code, {}).get("price")
        pnl = (p_now / bp - 1.0) * 100.0 if bp and bp > 0 else 0.0
        ind1 = info[code]["ind1"]
        ind_map.setdefault(ind1, [0.0, 0])
        ind_map[ind1][0] += w_pct
        ind_map[ind1][1] += 1
        status = "接近3%止盈" if yld < p["sell_yield"] + 0.5 else (
            "高息守息" if yld >= p["buy_yield"] + 1.0 else "持股守息")
        holdings.append({
            "code": code, "name": info[code]["name"], "industry": ind1,
            "shares": round(qty, 2), "price": round(p_now, 3),
            "buy_price": round(bp, 3) if bp else None,
            "buy_date": buy_meta.get(code, {}).get("date", ""),
            "pnl_pct": round(pnl, 2),
            "value": round(mv, 2), "weight": round(w_pct, 2),
            "yield": round(yld, 2), "div_years": yrs,
            "qtr_yoy": round(qyoy, 1) if qyoy is not None else None,
            "debt_ratio": round(dar, 1) if dar is not None else None,
            "vol": round(v_now * 100.0, 1) if v_now is not None else None,
            "fy": fy, "status": status,
        })
    holdings.sort(key=lambda x: (-x["weight"], -x["yield"]))
    industry_exposure = sorted(
        [{"industry": k, "weight": round(v[0], 2), "count": v[1]}
         for k, v in ind_map.items()],
        key=lambda x: -x["weight"],
    )

    # 全市场实时候补池（最新交易日满足 D8 全部准入条件的非持仓标的）
    wl_all = []
    ma_days = int(p["entry_ma_days"])
    for code in codes:
        if code in shares:
            continue
        p_now = prices.get(code, {}).get(end_day) or last_px.get(code)
        if not p_now or p_now <= 0:
            continue
        qbad, qyoy = _qtr_state(q_tl[code], end_day)
        if qbad:
            continue
        ind1 = info[code]["ind1"]
        dar = _debt_at(debt_tl[code], end_day)
        if p["max_debt"] is not None and ind1 != "金融" and dar is not None and dar > p["max_debt"]:
            continue
        yld, yrs, unsust, fy = _eval_div_state(
            vis_tl[code], end_day, p_now, p["max_yield"], p["spike_ratio"])
        if yrs < p["min_years"] or unsust or yld < p["buy_yield"]:
            continue
        if ma_days > 0 and not ma_ok.get(code, {}).get(end_day, False):
            continue
        v_now = vol_map.get(code, {}).get(end_day)
        score = yld / max(p["vol_floor"], v_now if v_now else 0.45) if p["rank_mode"] == "yield_vol" else yld
        ind_w = ind_map.get(ind1, [0.0, 0])[0]
        if ind_w + p["stock_cap"] * 100.0 > p["industry_cap"] * 100.0 + 1e-6:
            elig = "行业满额(>=20%)"
        elif len(holdings) >= p["slots"]:
            elig = "满仓待替换"
        else:
            elig = "可立即建仓"
        wl_all.append({
            "code": code, "name": info[code]["name"], "industry": ind1,
            "price": round(p_now, 3), "yield": round(yld, 2),
            "div_years": yrs, "qtr_yoy": round(qyoy, 1) if qyoy is not None else None,
            "debt_ratio": round(dar, 1) if dar is not None else None,
            "vol": round(v_now * 100.0, 1) if v_now is not None else None,
            "score": round(score, 2), "fy": fy, "eligible": elig,
        })
    wl_all.sort(key=lambda x: (-x["score"], -x["yield"], x["code"]))

    stats = nav_stats(values_out, dates_out)
    price_stats = nav_stats(price_values_out, dates_out)
    total_w = sum(h["weight"] for h in holdings) or 1.0
    avg_yield = sum(h["weight"] * h["yield"] for h in holdings) / total_w if holdings else 0.0
    avg_years = sum(h["div_years"] for h in holdings) / len(holdings) if holdings else 0.0

    return {
        "start": dates_out[0], "end": dates_out[-1],
        "dates": dates_out,
        "values": [round(v / INITIAL * 100.0, 4) for v in values_out],
        "price_values": [round(v / INITIAL * 100.0, 4) for v in price_values_out],
        "stats": stats,
        "price_stats": price_stats,
        "div_cagr_contrib": round(stats.get("ann", 0.0) - price_stats.get("ann", 0.0), 2),
        "holdings": holdings,
        "industry_exposure": industry_exposure,
        "watchlist": wl_all[:12],
        "summary": {
            "avg_yield": round(avg_yield, 2),
            "avg_div_years": round(avg_years, 1),
            "invested_pct": round(sum(h["weight"] for h in holdings), 1),
            "holding_count": len(holdings),
            "candidate_qualified": len(wl_all) + len(holdings),
            "rebal_count": rebal_count,
        },
        "trades": trades,
        "trade_count": len(trades),
        "rebal_events": rebal_events[-12:],
        "params": p,
        "notes": NOTES,
        "updated": datetime.date.today().isoformat(),
        "stocks": len(codes),
    }


_CACHE = TTLCache(ttl=1800)


def _compute_uncached(force=False, params=None):
    """事实源失效或数据陈旧时返回 None，由上层 fail-closed。"""
    data = dd.load_data(force=force)
    if data.get("stale"):
        return None
    uni = dd.load_universe()
    if not all(data.get("fin", {}).get(s["code"]) for s in uni["stocks"]):
        return None
    out = simulate(data["prices"], data["divs"], data.get("fin", {}),
                   uni["stocks"], params, debt=data.get("debt", {}))
    if not out:
        return None
    out["source"] = uni["source"]
    out["spec_url"] = SPEC_URL
    out["strategy"] = "股息率模式 2.0 量化增强版 D8（高股息之家 · 老杜原创体系）"
    out["universe_note"] = uni["note"]
    out["price_end"] = data.get("price_end", "")
    out["market_scan"] = bool(data.get("market_scan"))
    out["candidate_total"] = uni.get("candidate_total", len(uni["stocks"]))
    return out


def compute(force=False, params=None):
    """统一入口：无自定义参数时命中进程内 Singleflight TTL 缓存。"""
    if params is not None:
        return _compute_uncached(force=force, params=params)
    return _CACHE.get_or_compute(lambda: _compute_uncached(force=force), force=force)


DV_CSS = """
.dv-panel{font-variant-numeric:tabular-nums}
.dv-spec{background:var(--card);border:1px solid var(--line);border-left:4px solid var(--futu);
border-radius:10px;padding:18px 20px;margin-bottom:16px;box-shadow:var(--shadow)}
.dv-spec-head{display:flex;align-items:flex-start;justify-content:space-between;gap:12px;flex-wrap:wrap;margin-bottom:12px}
.dv-mantra{font-size:16px;font-weight:720;color:var(--ink);letter-spacing:-.01em;margin:0}
.dv-mantra span{display:block;font-size:var(--text-sm);font-weight:500;color:var(--muted);margin-top:4px}
.dv-links{display:flex;gap:8px;flex-wrap:wrap}
.dv-links a{font-size:var(--text-sm);color:var(--futu);text-decoration:none;font-weight:600;
padding:4px 10px;border-radius:6px;background:var(--surface);border:1px solid var(--line)}
.dv-links a:hover{border-color:var(--futu)}
.dv-pills{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:12px}
.dv-pills span{font-size:11.5px;padding:4px 10px;border-radius:20px;background:var(--surface);
border:1px solid var(--line);color:var(--strong);font-weight:550}
.dv-pills span b{color:var(--futu);font-weight:700}
.dv-prins{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px}
.dv-prin{background:var(--surface);border:1px solid var(--line);border-radius:8px;padding:10px 12px}
.dv-prin b{display:block;font-size:12px;color:var(--ink);margin-bottom:2px}
.dv-prin em{display:block;font-style:normal;font-size:11px;color:var(--futu);font-weight:600;margin-bottom:3px}
.dv-prin small{display:block;font-size:11px;color:var(--muted);line-height:1.45}
.dv-ver{margin-top:10px;padding-top:9px;border-top:1px solid var(--line);font-size:11.5px;color:var(--muted);line-height:1.6}
.dv-kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(145px,1fr));gap:0;margin-bottom:16px;
background:var(--card);border:1px solid var(--line);border-top:2.5px solid var(--futu);border-radius:8px;overflow:hidden;box-shadow:var(--shadow)}
.dv-kpi{background:transparent;border:0;border-right:1px solid var(--line);padding:14px 16px;display:flex;flex-direction:column;gap:4px}
.dv-kpi:last-child{border-right:0}
.dv-kpi span{display:block;color:var(--muted);font-size:var(--text-sm);font-weight:500}
.dv-kpi b{font:700 22px/1.18 var(--num);color:var(--ink);letter-spacing:-.02em}
.dv-kpi small{font-size:11px;color:var(--faint2);font-weight:500}
.dv-card{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:18px 20px;margin-top:16px;box-shadow:var(--shadow)}
.dv-card h3{margin:0 0 12px;padding-bottom:10px;border-bottom:1px solid var(--line);font-size:var(--text-heading);font-weight:680;letter-spacing:-.015em;color:var(--ink);display:flex;align-items:center;justify-content:space-between;gap:9px;flex-wrap:wrap}
.dv-card h3 span.sub{font-size:11.5px;font-weight:500;color:var(--muted)}
.dv-ctrl{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;margin-bottom:10px}
.dv-legend{display:flex;gap:14px;flex-wrap:wrap;color:var(--muted);font-size:var(--text-sm)}
.dv-legend i{display:inline-block;width:14px;height:2.5px;vertical-align:middle;margin-right:6px;background:var(--futu)}
.dv-legend i.px{background:none;border-top:2px dashed var(--over)}
.dv-legend i.dash{background:none;border-top:1.5px dotted var(--faint2)}
.dv-chart{position:relative;height:340px;background:var(--surface);border:1px solid var(--line);border-radius:7px;overflow:hidden}
.dv-chart canvas{width:100%;height:100%;display:block;touch-action:none}
.dv-tip{display:none;position:absolute;z-index:5;pointer-events:none;background:var(--glass);border:1px solid var(--line-strong);
border-top:2px solid var(--futu);border-radius:8px;padding:9px 12px;font-size:var(--text-sm);color:var(--strong);line-height:1.65;box-shadow:var(--shadow-lg)}
.dv-hint{color:var(--faint2);font-size:var(--text-sm);margin:8px 2px 0}
.dv-inds{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:12px}
.dv-ind{font-size:11px;padding:3px 9px;border-radius:6px;background:var(--surface);border:1px solid var(--line);color:var(--strong)}
.dv-ind b{color:var(--futu)}
.dv-tbl-wrap{overflow-x:auto}
.dv-tbl{width:100%;border-collapse:collapse;font-size:var(--text-sm)}
.dv-tbl th{text-align:right;color:var(--muted);font-weight:600;padding:8px 9px;border-bottom:1px solid var(--line);white-space:nowrap;background:var(--surface)}
.dv-tbl th:first-child,.dv-tbl td:first-child{text-align:left}
.dv-tbl td{text-align:right;padding:8px 9px;border-bottom:1px solid var(--grid-line);color:var(--ink);white-space:nowrap}
.dv-tbl tbody tr:hover{background:var(--row-hover)}
.dv-tbl tr:last-child td{border-bottom:0}
.dv-tbl .buy{color:var(--over);font-weight:620}.dv-tbl .sell{color:var(--under);font-weight:620}
.dv-tag{display:inline-block;padding:2px 7px;border-radius:12px;font-size:10.5px;font-weight:600;background:var(--surface);color:var(--muted);border:1px solid var(--line)}
.dv-tag.ok{color:var(--over);border-color:rgba(22,163,74,.28);background:rgba(22,163,74,.08)}
.dv-tag.warn{color:#b45309;border-color:rgba(180,83,9,.28);background:rgba(180,83,9,.08)}
.dv-cols{display:grid;grid-template-columns:1fr 1fr;gap:16px}
.dv-note{font-size:var(--text-sm);color:var(--muted);line-height:1.8;margin:0;padding-left:18px}
.dv-note li{margin-bottom:4px}
.dv-note a{color:var(--futu);text-decoration:none;font-weight:550}
.dv-note a:hover{text-decoration:underline}
@media(max-width:900px){.dv-prins{grid-template-columns:repeat(2,minmax(0,1fr))}.dv-cols{grid-template-columns:1fr}}
@media(max-width:600px){.dv-prins{grid-template-columns:1fr}.dv-chart{height:260px}.dv-kpis{grid-template-columns:repeat(2,minmax(0,1fr))}.dv-kpi{border-bottom:1px solid var(--line)}.dv-kpi b{font-size:18px}.dv-card{padding:14px 12px}}
"""

CHART_JS = r"""
(function () {
  var C = window.PMChart, el = document.getElementById('dvData');
  if (!C || !el || !window.CanvasRenderingContext2D) return;
  var D; try { D = JSON.parse(el.textContent); } catch (e) { return; }
  var dates = D.d || [], vals = D.v || [], pvals = D.p || [], n = dates.length;
  if (!n) return;
  var canvas = document.getElementById('dvCanvas'), tip = document.getElementById('dvTip');
  if (!canvas) return;
  var host = canvas.closest('.dv-panel') || document.documentElement;
  var view = { a: 0, b: n - 1 }, hover = -1, geom = null;
  var MINSPAN = Math.min(15, n - 1);

  function draw() {
    var env = C.prepCanvas(canvas); if (!env) return;
    var ctx = env.ctx, w = env.w, h = env.h;
    var padL = w < 420 ? 46 : 54, padR = 16, padT = 14, padB = 28;
    var pw = w - padL - padR, ph = h - padT - padB;
    var i0 = Math.max(0, Math.floor(view.a)), i1 = Math.min(n - 1, Math.ceil(view.b));
    var arrs = pvals.length === n ? [vals, pvals] : [vals];
    var bd = C.bounds(arrs, i0, i1, [100], 5);
    var X = function (i) { return padL + pw * (i - view.a) / Math.max(0.0001, view.b - view.a); };
    var Y = function (v) { return padT + ph * (1 - (v - bd.min) / Math.max(0.0001, bd.max - bd.min)); };
    ctx.font = '500 10.5px "DIN Alternate",ui-monospace,"SF Mono",Menlo,sans-serif';
    ctx.lineWidth = 1;
    for (var v = bd.min; v <= bd.max + bd.step * 0.001; v += bd.step) {
      var gy = Y(v), isZ = Math.abs(v - 100) < 0.01;
      C.drawGridY(ctx, host, gy, padL, w, padR, isZ);
      ctx.fillStyle = isZ ? (C.cv(host, '--strong') || '#475569') : (C.cv(host, '--faint2') || '#64748b');
      ctx.textAlign = 'right'; ctx.textBaseline = 'middle';
      ctx.fillText(Math.round(v) + '', padL - 8, gy);
    }
    C.drawXAxis(ctx, host, function (i) { return dates[i]; }, view, i0, i1, w, h,
                padL, padR, padT, padB, ph, X);
    var col = C.cv(host, '--futu') || '#002fa7';
    var pxCol = C.cv(host, '--over') || '#16a34a';
    var pts = [], ppts = [];
    for (var i = i0; i <= i1; i++) {
      pts.push({ x: X(i), y: Y(vals[i]) });
      if (pvals.length === n) ppts.push({ x: X(i), y: Y(pvals[i]) });
    }
    C.fillArea(ctx, pts, padT + ph, padT, col, 0.12);
    if (ppts.length) C.strokePts(ctx, ppts, pxCol, 1.7, [5, 4]);
    C.strokePts(ctx, pts, col, 2.2, null);
    if (i1 === n - 1 && pts.length) {
      var lp = pts[pts.length - 1];
      C.drawEndDot(ctx, host, lp.x, lp.y, col, 3.0);
    }
    if (hover >= i0 && hover <= i1) {
      var hx = X(hover), hy = Y(vals[hover]), chg = vals[hover] - 100;
      C.drawCrosshair(ctx, host, hx, padT, ph, dates[hover], w, h, padB, padL, padR);
      C.drawFocusDot(ctx, host, hx, hy, col, 3.2);
      if (tip) {
        var pxLine = '';
        if (pvals.length === n) {
          var pv = pvals[hover], pchg = pv - 100;
          pxLine = '<div>纯价格净值 <em style="font-style:normal;font-weight:700;margin-left:8px;color:var(--over)">' +
            pv.toFixed(2) + ' (' + (pchg >= 0 ? '+' : '') + pchg.toFixed(2) + '%)</em></div>' +
            '<div>分红复利差 <em style="font-style:normal;font-weight:700;margin-left:8px">' +
            '+' + (vals[hover] - pv).toFixed(2) + '</em></div>';
        }
        tip.innerHTML = '<div style="font-weight:700;color:var(--ink)">' + dates[hover] + '</div>' +
          '<div>含息净值 <em style="font-style:normal;font-weight:700;margin-left:8px">' +
          vals[hover].toFixed(2) + ' (' + (chg >= 0 ? '+' : '') + chg.toFixed(2) + '%)</em></div>' +
          pxLine;
        C.placeTip(tip, tip.innerHTML, hx, w, padT);
      }
    } else if (tip) { tip.style.display = 'none'; }
    geom = { padL: padL, padR: padR, pw: pw, X: X };
  }

  var barEl = document.getElementById('dvRange');
  var range = C.bindRange(barEl, {
    getHi: function () { return n - 1; }, getDate: function (i) { return dates[i]; },
    view: view, getMinSpan: function () { return MINSPAN; }, onChange: draw
  });
  if (barEl) {
    Array.prototype.forEach.call(barEl.querySelectorAll('button[data-from],button[data-span="5y"]'), function (btn) {
      btn.addEventListener('click', function () {
        var target = btn.getAttribute('data-from');
        if (!target) {
          var endD = dates[n - 1] || '';
          target = (parseInt(endD.slice(0, 4), 10) - 5) + endD.slice(4);
        }
        var aIdx = 0;
        for (var i = 0; i < n; i++) { if (dates[i] >= target) { aIdx = i; break; } }
        view.a = aIdx; view.b = n - 1;
        C.clampView(view, n - 1, MINSPAN);
        Array.prototype.forEach.call(barEl.querySelectorAll('button'), function (x) { x.classList.remove('on'); });
        btn.classList.add('on');
        draw();
      });
    });
  }
  canvas.addEventListener('mousemove', function (e) {
    if (!geom) return;
    var r = canvas.getBoundingClientRect();
    var frac = (e.clientX - r.left - geom.padL) / Math.max(1, geom.pw);
    hover = Math.max(0, Math.min(n - 1, Math.round(view.a + frac * (view.b - view.a))));
    draw();
  });
  canvas.addEventListener('mouseleave', function () { hover = -1; draw(); });
  canvas.addEventListener('wheel', function (e) {
    e.preventDefault();
    var r = canvas.getBoundingClientRect();
    var frac = Math.max(0, Math.min(1, (e.clientX - r.left - geom.padL) / Math.max(1, geom.pw)));
    var span = (view.b - view.a) * (e.deltaY > 0 ? 1.2 : 0.82);
    span = Math.max(MINSPAN, Math.min(n - 1, span));
    var center = view.a + frac * (view.b - view.a);
    view.a = Math.max(0, Math.min(n - 1 - span, center - span * frac));
    view.b = view.a + span;
    range.sync(); draw();
  }, { passive: false });
  canvas.addEventListener('dblclick', function () { view.a = 0; view.b = n - 1; range.sync(); draw(); });
  window.addEventListener('resize', draw);
  if (window.MutationObserver) {
    new MutationObserver(draw).observe(document.documentElement,
      { attributes: true, attributeFilter: ['data-theme'] });
  }
  draw();
})();
"""


def _num(x, digits=2, sign=False):
    try:
        v = float(x)
    except (TypeError, ValueError):
        return "—"
    return ("+" if sign and v >= 0 else "") + ("{:." + str(digits) + "f}").format(v)


def render_block(r):
    """把回测与自动量化组合渲染为独立板块；数据缺失时返回空串，由上层 fail-closed。"""
    if not r or not r.get("values"):
        return ""
    st = r["stats"]
    pst = r.get("price_stats", {})
    sm = r.get("summary", {})
    p = r["params"]

    prin_html = "".join(
        '<div class="dv-prin"><b>{}</b><em>{}</em><small>{}</small></div>'.format(
            _esc(t), _esc(sub), _esc(desc))
        for t, sub, desc in PRINCIPLES
    )
    spec_card = (
        '<div class="dv-spec">'
        '<div class="dv-spec-head">'
        '<div class="dv-mantra">十六字诀：持股守息，等待过激；若无过激，持股守息'
        '<span>高股息之家 2.0 量化增强版（D8 红利低波质量）· TR-MA60 防飞刀 · 季度逆波再平衡</span></div>'
        '<div class="dv-links">'
        '<a href="{spec}" target="_blank" rel="noopener">完整规范文档 ↗</a>'
        '<a href="{src}" target="_blank" rel="noopener">雪球分类汇总帖 ↗</a>'
        '</div></div>'
        '<div class="dv-pills">'
        '<span>买入门槛 <b>&gt;= {buy:.1f}% · TR&gt;=MA{ma}</b></span>'
        '<span>过激止盈 <b>&lt; {sell:.1f}%</b></span>'
        '<span>连续分红 <b>&gt;= {yrs} 年</b></span>'
        '<span>质量门禁 <b>扣非&gt;{qtr:.0f}% · 非金融负债&lt;={debt:.0f}%</b></span>'
        '<span>配权分散 <b>{slots} 只 · 1/Vol季调 · 行业&lt;={ic:.0f}%</b></span>'
        '<span>排序 <b>Yield/Vol120 · 剔ST/僵尸/&gt;{my:.0f}%</b></span>'
        '</div>'
        '<div class="dv-prins">{prins}</div>'
        '<div class="dv-ver"><b>版本演进与 D8 实证升级：</b>1.0 版确立 4进3出与六大原则；'
        '2.0 版（ZH1027925）细化扣非同比 &gt; -10% 风控；本页采用 <b>D8 增强版</b>（补齐扣非 EPS 同比、'
        '非金融负债率 &lt;= 65%、TR-MA60 右侧防飞刀、Yield/Vol 排序与季度逆波再平衡），全周期回撤从 -37.7% 压至 -17.2%，夏普破 1.0。</div>'
        '</div>'
    ).format(
        spec=_esc(r.get("spec_url", SPEC_URL)), src=_esc(r.get("source", "")),
        buy=p["buy_yield"], ma=int(p["entry_ma_days"]), sell=p["sell_yield"],
        yrs=p["min_years"], qtr=p["qtr_sell"], debt=p["max_debt"],
        slots=p["slots"], ic=p["industry_cap"] * 100,
        my=p["max_yield"], prins=prin_html,
    )

    kpis = [
        ("含息累计收益", _num(st.get("ret"), 2, True) + "%",
         "纯价格 " + _num(pst.get("ret"), 1, True) + "%", st.get("ret", 0) >= 0),
        ("含息年化收益", _num(st.get("ann"), 2, True) + "%",
         "规范目标 15.0%", st.get("ann", 0) >= 0),
        ("分红复利贡献", _num(r.get("div_cagr_contrib"), 2, True) + "%/年",
         "纯价格年化 " + _num(pst.get("ann"), 2, True) + "%", True),
        ("最大回撤", _num(st.get("mdd"), 2) + "%",
         "年化波动 " + _num(st.get("vol"), 1) + "%", False),
        ("夏普比率", _num(st.get("sharpe"), 3),
         "Calmar " + _num(st.get("calmar"), 2), None),
        ("自动组合均息", _num(sm.get("avg_yield")) + "%",
         "{} 只满仓 {:.1f}% · 均连续 {} 年".format(
             sm.get("holding_count", len(r["holdings"])),
             sm.get("invested_pct", 0.0),
             _num(sm.get("avg_div_years"), 1)), None),
    ]
    kpi_html = "".join(
        '<div class="dv-kpi"><span>{}</span><b style="{}">{}</b><small>{}</small></div>'.format(
            _esc(label),
            ("color:var(--over)" if good else "color:var(--under)") if good is not None else "",
            _esc(val), _esc(sub))
        for label, val, sub, good in kpis
    )

    ind_bars = "".join(
        '<span class="dv-ind">{} <b>{:.1f}%</b>（{}只）</span>'.format(
            _esc(x["industry"]), x["weight"], x["count"])
        for x in r.get("industry_exposure", [])
    )
    hold_rows = []
    for h in r["holdings"]:
        st_cls = "warn" if "3%" in h["status"] else ("ok" if "高息" in h["status"] else "")
        q_txt = _num(h.get("qtr_yoy"), 1, True) + "%" if h.get("qtr_yoy") is not None else "—"
        dar_txt = _num(h.get("debt_ratio"), 1) + "%" if h.get("debt_ratio") is not None else "—"
        vol_txt = _num(h.get("vol"), 1) + "%" if h.get("vol") is not None else "—"
        pnl_txt = _num(h.get("pnl_pct"), 1, True) + "%"
        hold_rows.append(
            '<tr><td>{} {}</td><td>{}</td><td>{}%</td><td>{}</td>'
            '<td><b>{}%</b></td><td>{}年</td><td>{}</td><td>{}</td><td>{}</td>'
            '<td class="{}">{}</td><td><span class="dv-tag {}">{}</span></td></tr>'.format(
                _esc(h["code"]), _esc(h["name"]), _esc(h["industry"]),
                _num(h["weight"]), _num(h["price"], 2), _num(h["yield"]),
                h.get("div_years", "—"), q_txt, dar_txt, vol_txt,
                "buy" if (h.get("pnl_pct") or 0) >= 0 else "sell", pnl_txt,
                st_cls, _esc(h["status"]),
            )
        )

    wl_rows = []
    for w in r.get("watchlist", []):
        q_txt = _num(w.get("qtr_yoy"), 1, True) + "%" if w.get("qtr_yoy") is not None else "—"
        dar_txt = _num(w.get("debt_ratio"), 1) + "%" if w.get("debt_ratio") is not None else "—"
        e_cls = "ok" if "建仓" in w["eligible"] else ("warn" if "满额" in w["eligible"] else "")
        wl_rows.append(
            '<tr><td>{} {}</td><td>{}</td><td>{}</td><td><b>{}%</b></td>'
            '<td>{}年</td><td>{}</td><td>{}</td><td><span class="dv-tag {}">{}</span></td></tr>'.format(
                _esc(w["code"]), _esc(w["name"]), _esc(w["industry"]),
                _num(w["price"], 2), _num(w["yield"]), w["div_years"], q_txt, dar_txt,
                e_cls, _esc(w["eligible"]),
            )
        )

    trade_rows = "".join(
        '<tr><td>{}</td><td>{} {}</td><td>{}</td><td class="{}">{}</td>'
        '<td>{}</td><td>{}%</td><td>{}</td></tr>'.format(
            _esc(t["date"]), _esc(t["code"]), _esc(t["name"]),
            _esc(t.get("industry", "")),
            "buy" if t["action"] == "买入" else "sell", _esc(t["action"]),
            _num(t["price"], 2), _num(t["yield"]), _esc(t.get("reason", "")))
        for t in reversed(r["trades"][-15:])
    )

    notes = "".join("<li>{}</li>".format(_esc(n)) for n in r["notes"])
    payload = json.dumps(
        {"d": r["dates"], "v": r["values"], "p": r.get("price_values", r["values"])},
        ensure_ascii=False, separators=(",", ":"),
    )
    return (
        '<div class="dv-panel">'
        '<div class="dv-kpis">' + kpi_html + '</div>'
        '<div class="dv-ctrl">'
        '<div class="dv-legend"><span><i></i>含息再投资净值（Total Return）</span>'
        '<span><i class="px"></i>纯价格净值（不含分红再投资）</span>'
        '<span><i class="dash"></i>基准 100</span></div>'
        '<div class="pm-range" id="dvRange" role="group" aria-label="时间区间">'
        '<button type="button" data-span="1y">近1年</button>'
        '<button type="button" data-span="3y">近3年</button>'
        '<button type="button" data-span="5y">近5年</button>'
        '<button type="button" data-from="2017-02-01">2017起(2.0)</button>'
        '<button type="button" data-span="all" class="on">全部</button>'
        '</div></div>'
        '<div class="dv-chart"><canvas id="dvCanvas" role="img" '
        'aria-label="股息率模式含息与纯价格双净值走势"></canvas>'
        '<div class="dv-tip" id="dvTip"></div></div>'
        '<div class="dv-hint">滚轮缩放 · 双击复位 · 悬停对比含息与纯价格净值 · 区间 '
        + _esc(r["start"]) + ' 至 ' + _esc(r["end"]) + ' · 建仓/清仓 ' + str(r["trade_count"])
        + ' 次（季度逆波再平衡 ' + str(sm.get("rebal_count", 0)) + ' 笔）</div>'
        '<div class="dv-card"><h3>股息率自动量化组合 · 当前持仓（D8 增强版）'
        '<span class="sub">目标 {slots} 只 · 季度 1/Vol120 再平衡 · 一级行业 &lt;= {ic:.0f}% · 非金融负债 &lt;= {debt:.0f}%</span></h3>'.format(
            slots=p["slots"], ic=p["industry_cap"] * 100, debt=p["max_debt"]) +
        '<div class="dv-inds">' + ind_bars + '</div>'
        '<div class="dv-tbl-wrap"><table class="dv-tbl"><thead><tr>'
        '<th>代码 / 名称</th><th>一级行业</th><th>权重</th><th>现价</th>'
        '<th>实时股息率</th><th>连续分红</th><th>扣非同比</th><th>负债率</th><th>波动率</th><th>建仓浮盈</th><th>状态</th>'
        '</tr></thead><tbody>' + "".join(hold_rows) + '</tbody></table></div></div>'
        '<div class="dv-cols">'
        '<div class="dv-card"><h3>全市场合格候补池（Top 12 · 按 Yield/Vol 排序）'
        '<span class="sub">共 ' + str(sm.get("candidate_qualified", 0)) + ' 只达标 · 实时扫描</span></h3>'
        '<div class="dv-tbl-wrap"><table class="dv-tbl"><thead><tr>'
        '<th>代码 / 名称</th><th>一级行业</th><th>现价</th>'
        '<th>股息率</th><th>连续</th><th>扣非同比</th><th>负债率</th><th>替补状态</th>'
        '</tr></thead><tbody>' + "".join(wl_rows) + '</tbody></table></div></div>'
        '<div class="dv-card"><h3>最近调仓流水（近 15 笔）'
        '<span class="sub">收盘信号当日执行</span></h3>'
        '<div class="dv-tbl-wrap"><table class="dv-tbl"><thead><tr>'
        '<th>日期</th><th>代码 / 名称</th><th>行业</th><th>动作</th>'
        '<th>价格</th><th>股息率</th><th>触发原因</th>'
        '</tr></thead><tbody>' + trade_rows + '</tbody></table></div></div>'
        '</div>'
        '<div style="margin-top:16px">' + spec_card + '</div>'
        '<div class="dv-card"><h3>规则与口径（1.0 / 2.0 规范映射）</h3>'
        '<ul class="dv-note">' + notes + '</ul>'
        '<p class="dv-note" style="margin-top:9px">规范文档：<a href="' + _esc(r.get("spec_url", SPEC_URL))
        + '" target="_blank" rel="noopener">Google Drive 完整规范（AI可读版）</a> · '
        '原帖：<a href="' + _esc(r.get("source", ""))
        + '" target="_blank" rel="noopener">「高股息之家」文章分类汇总帖</a> · '
        + _esc(r.get("universe_note", "")) + '</p></div>'
        '<script type="application/json" id="dvData">' + payload + '</script>'
        '<script>' + CHART_JS + '</script>'
        '</div>'
    )
