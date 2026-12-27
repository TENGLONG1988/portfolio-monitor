#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""A 股红利策略 · 红利 2.0（均衡基准）引擎与自动量化组合。

规范源（Google Drive AI 可读版规范文档）：
https://docs.google.com/document/d/1aZjELwCMaf7Lwxt88a09Obt95dJZx5duGlYl-YJZO_M/edit?usp=drivesdk

核心口诀：持股守息，等待过激；若无过激，持股守息。
核心机制（红利 2.0 均衡基准）：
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
DELIST_LIMIT_DOWN_HAIRCUT = 0.50  # 退市最后交易日若一字跌停封死无法成交，按收盘价 50% 折价保守强平（模拟老三板折损）
SLIPPAGE = 0.0015            # 单边滑点与盘口冲击成本（0.15%）
DIV_TAX_ULTRA_SHORT = 0.20   # 持股 <= 30 自然日红利税（20%，卖出时补扣）
DIV_TAX_SHORT = 0.10         # 持股 31~365 自然日红利税（10%，卖出时补扣；满 1 年免税）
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
    "slippage": SLIPPAGE,
    "div_tax_ultra_short": DIV_TAX_ULTRA_SHORT,
    "div_tax_short": DIV_TAX_SHORT,
    "next_day_exec": True,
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
    "waterfill": True,
    "monthly_sweep": True,
    "sweep_thresh": 0.03,
    "tax_aware_rebal": True,
    "rank_mode": "yield_vol",
}

PRINCIPLES = (
    ("01 买入条件", "股息率 >= 4% 且站上 60 日均线", "高股息打底，同时等趋势企稳再买，不盲目抄底"),
    ("02 排雷底线", "扣非同比 > -10% · 负债 <= 65%", "季报扣非大幅下滑立刻卖出，非金融剔除高杠杆"),
    ("03 专注个股", "不预测大盘与宏观", "只按个股股息率、财报与趋势信号机械执行"),
    ("04 估值止盈", "股息率 < 3% 自动卖出", "股息率跌破 3% 说明估值偏贵，兑现价差换高息股"),
    ("05 分散配权", "25 只 · 季度低波再平衡", "单股 <= 4%、一级行业 <= 20%，按低波配权控回撤"),
    ("06 优中选优", "连续分红 >= 5 年 · 性价比排序", "按「股息率 / 120日波动率」排序，优选稳健高息股"),
)

NOTES = [
    "买卖规则（红利 2.0 均衡基准）：股息率 >= 4% 且含息价 >= 60 日均线买入；股息率 < 3% 或季报扣非 EPS 同比 <= -10%（缺扣非看归母同比）卖出。",
    "准入排雷：连续现金分红 >= 5 年（仅计已完结财年），剔除 ST/退市、股息率 > 15%、3 倍异常特别分红及非金融资产负债率 > 65% 的标的。",
    "仓位与再平衡：按「股息率 / 120日波动率」降序选满 25 只，单股 <= 4%、一级行业 <= 20%；采用水桶注水（Water-filling）逆波动率配权、月初闲置现金 >= 3% 自动清扫加仓及免税期不减仓的税敏季度再平衡（偏离 > 1.5% 触发）。",
    "执行与税费：信号日盘后判定、严格次日收盘价执行（按除权参考价判涨跌停保护，计单边 0.15% 滑点，未建模 100 股整手、成交额过滤与配股）；财报严格取公告次日可见（零盘后前视）；计双边万 2.5 佣金、卖出万 5 印花税及卖出时结算的差异化红利税（≤30天20% / 31~365天10% / >1年免税）。",
    "数据边界：回测已纳入全部历史 ST 股前期数据，并按官方风险警示公告日（notice < day）做 Point-in-Time 戴帽清仓与 5% 跌停板约束（消除 ST 前视偏差）；已纳入北交所 920xxx 与历史高息退市 A 股（退市末日若跌停封死按 50% 折价强平、未跌停按末日收盘价强平，不留僵尸持仓），幸存者偏差已消除，回测仅供参考。",
]


def _esc(s):
    return _html.escape(str(s or ""), quote=True)


def _primary_industry(ind):
    return (ind or "未知").split("-")[0].strip() or "未知"


def _is_st(name):
    t = (name or "").upper()
    return ("ST" in t) or ("退" in (name or ""))


def _build_st_timelines(codes, st_events):
    """构建 Point-in-Time ST 状态时间线：{code: ([notice_date, ...], [is_st, ...])}。"""
    st_events = st_events or {}
    out = {}
    for c in codes:
        raw = st_events.get(c) or []
        pts = sorted(
            (str(ev[0])[:10], bool(ev[1]))
            for ev in raw
            if isinstance(ev, (list, tuple)) and len(ev) >= 2 and len(str(ev[0])) >= 10
        )
        out[c] = ([p[0] for p in pts], [p[1] for p in pts])
    return out


def _is_st_on(st_c, day):
    """严格零前视判定交易日 day 是否处于 ST/风险警示状态（仅使用 notice_date < day 的公告）。"""
    sd, sv = st_c
    if not sd:
        return False
    i = bisect.bisect_left(sd, day) - 1
    return bool(sv[i]) if i >= 0 else False


def survivorship_audit(uni, st_events=None):
    """量化核查股息率样本池的退市股纳入、北交所覆盖与 Point-in-Time ST 覆盖情况。"""
    stocks = (uni or {}).get("stocks") or []
    candidate_total = int((uni or {}).get("candidate_total") or len(stocks))
    excluded_no_price = int((uni or {}).get("excluded_no_price") or max(0, candidate_total - len(stocks)))
    active_count = len(stocks)
    bse_count = sum(1 for s in stocks if str(s.get("code", "")).startswith(("4", "8", "92")))
    delisted_count = sum(1 for s in stocks if s.get("delisted"))
    st_stocks = [s for s in stocks if _is_st(s.get("name", ""))]
    st_codes_set = {s.get("code") for s in st_stocks}
    active_st_stocks = [s for s in st_stocks if not s.get("delisted")]
    delisted_st_stocks = [s for s in st_stocks if s.get("delisted")]
    st_count = len(st_stocks)
    # 2026-12-20 裁决（方案A）：PIT ST 时间线覆盖分母只统计真正带 "ST" 的戴帽股。
    # 纯"退"字命名的直接退市股（创业板早期退市/面值退市）从不经过 ST 戴帽，
    # 客观无 ST 时间线；其风险已由 delisted_included + 退市末日 50% 折价强平覆盖，
    # 不纳入 PIT ST 覆盖分母。_is_st() 仍含"退"字，供回测强平判定使用，不可改。
    pit_stocks = [s for s in st_stocks if "ST" in str(s.get("name", "")).upper()]
    pit_st_count = len(pit_stocks)
    st_events = st_events or {}
    pit_covered = sum(1 for s in pit_stocks if st_events.get(s.get("code")))
    active_st_covered = sum(1 for s in active_st_stocks if st_events.get(s.get("code")))
    delisted_st_covered = sum(1 for s in delisted_st_stocks if st_events.get(s.get("code")))
    formerly_st_covered = sum(
        1 for s in stocks
        if s.get("code") not in st_codes_set and st_events.get(s.get("code"))
    )
    excluded_pct = round(excluded_no_price / candidate_total * 100.0, 2) if candidate_total else 0.0
    st_pct = round(st_count / active_count * 100.0, 2) if active_count else 0.0
    return {
        "candidate_total": candidate_total,
        "active_stocks": active_count,
        "bse_included": bse_count,
        "delisted_included": delisted_count,
        "excluded_no_price": excluded_no_price,
        "excluded_ratio_pct": excluded_pct,
        "st_or_delist_named": st_count,
        "st_ratio_pct": st_pct,
        "pit_st_enabled": True,
        "pit_st_count": pit_st_count,
        "pit_st_covered": pit_covered,
        "active_st_count": len(active_st_stocks),
        "active_st_covered": active_st_covered,
        "delisted_st_count": len(delisted_st_stocks),
        "delisted_st_covered": delisted_st_covered,
        "formerly_st_covered": formerly_st_covered,
        "has_survivorship_bias": bool(excluded_no_price > 0 or delisted_count == 0 or pit_covered < pit_st_count),
        "note": (
            "样本池共 {} 只（含北交所 {} 只、历史已退市 {} 只，缺日线 {} 只/{:.2f}%）；"
            "ST/退市风险股 {} 只（{:.2f}%）已全部纳入历史回测（ST 戴帽 PIT 公告覆盖 {}/{}，在市 {}/{}、退市 {}/{}、曾ST已摘帽 {} 只；"
            "纯退市命名股由退市末日跌停 50% 折价强平覆盖，不计入 ST 时间线分母；"
            "戴帽次日强制清仓）。"
            .format(active_count, bse_count, delisted_count, excluded_no_price, excluded_pct,
                    st_count, st_pct, pit_covered, pit_st_count,
                    active_st_covered, len(active_st_stocks),
                    delisted_st_covered, len(delisted_st_stocks),
                    formerly_st_covered)
        ),
    }


def _board_limit(code, is_st=False):
    """按 A 股板块与 ST 状态返回涨跌幅上限（含容差）：北交所 31%、双创 21%、主板 ST 5.5%、主板普通 11%。"""
    c = str(code or "")
    if c.startswith(("4", "8", "92")):
        return 0.31
    if c.startswith(("300", "301", "688", "689")):
        return 0.21
    return 0.055 if is_st else 0.11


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
            lim = _board_limit(c)
            if r > lim:
                r = lim
            elif r < -lim:
                r = -lim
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
    """构建离散可见时间线（分红、扣非季报、负债率），保证 O(log n) 严格前缀因果、零未来函数。

    分红可见日采用逐事件 PIT（Point-in-Time）口径：每笔现金分红在 vis_d = max(notice, ex_date)
    起立即计入该财年累计每股现金，绝不等待同财年未来公告日，保证任意截断日 as_of 的前缀完全不变。
    """
    vis_tl, q_tl, debt_tl = {}, {}, {}
    for c in codes:
        if evs is not None and c in evs:
            ev_pts = []
            for e in evs[c]:
                if e["cash_ps_diluted"] <= 0:
                    continue
                vis_d = e["notice"] if e["notice"] >= e["ex_date"] else e["ex_date"]
                ev_pts.append((vis_d, e["year"], e["cash_ps_diluted"]))
            ev_pts.sort(key=lambda x: (x[0], x[1]))
            vd, vy, vc = [], [], []
            cum_by_y = {}
            for vis_d, y, cash in ev_pts:
                cum_by_y[y] = cum_by_y.get(y, 0.0) + cash
                vd.append(vis_d)
                vy.append(y)
                vc.append(cum_by_y[y])
            vis_tl[c] = (vd, vy, vc)
        else:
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
                            if ev["ratio"] > 0 and prev_rp < ev["ex_date"] <= nt and ev["notice"] <= nt:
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
    """严格取公告日 < day 的最新资产负债率（杜绝盘后公告当日盘中偷看）。"""
    dd_dates, dd_vals = d_c
    i = bisect.bisect_left(dd_dates, day) - 1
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
    """严格取公告日 < day 的最新季报状态（杜绝盘后公告当日收盘偷看卖出）。"""
    qd, qbad_v, qyoy_v = q_c
    i = bisect.bisect_left(qd, day) - 1
    if i < 0:
        return False, None
    return bool(qbad_v[i]), qyoy_v[i]


def _waterfill_targets(tradable, raw_w, avail, total, stock_cap, industry_cap, info, ind_frozen):
    """水桶注水迭代配权：逆波动率权重触及单股/行业上限时将剩余权重再分配至未触顶标的，消除闲置现金漏损。"""
    tgt = {c: 0.0 for c in tradable}
    active = list(tradable)
    rem = avail
    cap_stock = total * stock_cap
    ind_cap_avail = {}
    for c in tradable:
        ic = info[c]["ind1"]
        if ic not in ind_cap_avail:
            ind_cap_avail[ic] = max(0.0, total * industry_cap - ind_frozen.get(ic, 0.0))

    for _ in range(12):
        if rem <= 1e-6 or not active:
            break
        sw = sum(raw_w[c] for c in active)
        if sw <= 1e-12:
            break
        prop = {c: tgt[c] + rem * (raw_w[c] / sw) for c in active}
        capped_any = False
        new_active = []
        used = 0.0
        for c in active:
            if prop[c] >= cap_stock - 1e-9:
                used += cap_stock - tgt[c]
                tgt[c] = cap_stock
                capped_any = True
            else:
                new_active.append(c)
        if capped_any:
            rem = max(0.0, rem - used)
            active = new_active
            continue

        by_ind = {}
        for c in tradable:
            by_ind.setdefault(info[c]["ind1"], []).append(c)
        ind_over = set()
        for ic, cs in by_ind.items():
            ic_sum = sum(prop[c] if c in prop else tgt[c] for c in cs)
            if ic_sum > ind_cap_avail[ic] + 1e-9:
                ind_over.add(ic)
        if ind_over:
            used = 0.0
            new_active = []
            for ic in ind_over:
                cs_all = by_ind[ic]
                fixed_sum = sum(tgt[c] for c in cs_all if c not in prop)
                act_cs = [c for c in cs_all if c in prop]
                room = max(0.0, ind_cap_avail[ic] - fixed_sum)
                sw_ic = sum(raw_w[c] for c in act_cs)
                for c in act_cs:
                    add_c = min(cap_stock - tgt[c], room * (raw_w[c] / sw_ic) if sw_ic > 0 else 0.0)
                    tgt[c] += add_c
                    used += add_c
            for c in active:
                if info[c]["ind1"] not in ind_over:
                    new_active.append(c)
            rem = max(0.0, rem - used)
            active = new_active
            continue

        for c in active:
            tgt[c] = prop[c]
        rem = 0.0
        break
    return tgt


def simulate(prices, divs, fin, stocks, params=None, debt=None, st_events=None):
    """按红利 2.0（均衡基准）规则跑通全市场自动量化组合（含注水配权、月度清扫、税敏再平衡与 Point-in-Time ST 历史纳入）。"""
    p = dict(DEFAULTS)
    p.update(params or {})
    debt = debt or {}

    # 不再按最新简称静态剔除 ST 股，全部纳入历史回测以消除 ST 前视幸存者偏差
    valid_stocks = list(stocks)
    codes = [s["code"] for s in valid_stocks]
    if not codes:
        return None
    info = {s["code"]: {**s, "ind1": _primary_industry(s.get("industry", ""))}
            for s in valid_stocks}
    delisted_set = {s["code"] for s in valid_stocks if s.get("delisted")}
    explicit_last_day = {s["code"]: s["last_trade_day"] for s in valid_stocks if s.get("last_trade_day")}
    raw_last_day = {c: max(prices[c]) for c in codes if prices.get(c)}
    evs = {c: _div_events(c, divs) for c in codes}
    tbl = {c: _year_table(evs[c]) for c in codes}
    fins = {c: sorted(fin.get(c, []), key=lambda x: (x["notice"], x.get("report", "")))
            for c in codes}
    debts = {c: sorted(debt.get(c, []), key=lambda x: (x["notice"], x.get("report", "")))
             for c in codes}
    vis_tl, q_tl, debt_tl = _build_timelines(
        codes, tbl, fins, debts, p["qtr_sell"], use_deduct=bool(p["use_deduct"]), evs=evs)
    st_tl = _build_st_timelines(codes, st_events)
    ma_ok, vol_map = _build_tr_signals(
        codes, prices, evs, int(p["entry_ma_days"]), int(p["vol_window"]))

    ex_by_date = {}
    ex_cd = {}
    for c in codes:
        for e in evs[c]:
            ex_by_date.setdefault(e["ex_date"], []).append((c, e["cash_ps_raw"], e["ratio"]))
            k_ex = (c, e["ex_date"])
            pc, pr = ex_cd.get(k_ex, (0.0, 0.0))
            ex_cd[k_ex] = (pc + e["cash_ps_raw"], pr + e["ratio"])

    # 全市场高息策略从 2006 年股改后连续派息数据完备期起算
    dates = sorted({d for c in codes for d in prices.get(c, {}) if d >= "2006-01-01"})
    if len(dates) < 2:
        return None
    global_last_day = dates[-1]
    # 严格因果退市末日：优先使用元数据显式 last_trade_day；否则仅当标的停牌日严格早于全市场末日
    # global_last_day 时才视为真实退市末日，避免截断边界 as_of 误触发退市强平。
    last_trade_day = {}
    for c in delisted_set:
        if c in explicit_last_day:
            last_trade_day[c] = explicit_last_day[c]
        elif c in raw_last_day and raw_last_day[c] < global_last_day:
            last_trade_day[c] = raw_last_day[c]

    cash = INITIAL
    shares = {}
    buy_meta = {}
    unsettled_divs = {}      # {code: 累计已收到但尚未卖出结算红利税的税前分红总额}
    last_px = {}
    dates_out, values_out, price_values_out, trades = [], [], [], []
    started = False
    px_nav = INITIAL
    prev_total = INITIAL
    rebal_count = 0
    rebal_events = []
    last_q = ""
    last_m = ""

    next_day_exec = bool(p.get("next_day_exec", True))
    slip = float(p.get("slippage", 0.0))
    pending_sells = {}       # {code: (reason, sig_yield)}
    pending_buys = []        # [(code, sig_yield)]
    pending_rebal = False
    pending_sweep = False

    def _ex_ref_price(code, prev_p, day):
        if not day or not prev_p or prev_p <= 0:
            return prev_p
        ex_c, ex_r = ex_cd.get((code, day), (0.0, 0.0))
        if ex_c > 0.0 or ex_r > 0.0:
            adj = (prev_p - ex_c) / (1.0 + ex_r)
            if adj > 0:
                return adj
        return prev_p

    def _is_limit_down(code, cur_p, prev_p, day=None):
        ref_p = _ex_ref_price(code, prev_p, day)
        if not ref_p or ref_p <= 0:
            return False
        st_flag = _is_st_on(st_tl[code], day) if day else False
        lim = _board_limit(code, is_st=st_flag)
        guard = (lim - 0.008) if st_flag and lim < 0.1 else (lim - 0.015)
        return (cur_p / ref_p - 1.0) <= -guard

    def _is_limit_up(code, cur_p, prev_p, day=None):
        ref_p = _ex_ref_price(code, prev_p, day)
        if not ref_p or ref_p <= 0:
            return False
        st_flag = _is_st_on(st_tl[code], day) if day else False
        lim = _board_limit(code, is_st=st_flag)
        guard = (lim - 0.008) if st_flag and lim < 0.1 else (lim - 0.015)
        return (cur_p / ref_p - 1.0) >= guard

    def _settle_div_tax(code, sell_day, frac=1.0):
        """A 股真实差异化红利税：卖出时按持股自然日补扣（≤30天20% / 31~365天10% / >365天免税）。"""
        raw_div = unsettled_divs.get(code, 0.0)
        if raw_div <= 0 or frac <= 0:
            return 0.0
        portion = raw_div * min(1.0, frac)
        unsettled_divs[code] = max(0.0, raw_div - portion)
        bdate = buy_meta.get(code, {}).get("date")
        if not bdate:
            return 0.0
        held_days = (datetime.date.fromisoformat(sell_day) -
                     datetime.date.fromisoformat(bdate)).days
        if held_days <= 30:
            rate = float(p.get("div_tax_ultra_short", 0.0))
        elif held_days <= 365:
            rate = float(p.get("div_tax_short", 0.0))
        else:
            rate = 0.0
        return portion * rate

    def _held_days(code, day):
        bdate = buy_meta.get(code, {}).get("date")
        if not bdate:
            return 9999
        return (datetime.date.fromisoformat(day) - datetime.date.fromisoformat(bdate)).days

    def _exec_rebal(d, px, prev_px_map, total, add_only=False):
        nonlocal cash, rebal_count
        tradable = [c for c in shares if c in px]
        if not tradable:
            return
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
        ind_frozen = {}
        for c in shares:
            if c not in px and c in last_px:
                ind_c = info[c]["ind1"]
                ind_frozen[ind_c] = ind_frozen.get(ind_c, 0.0) + shares[c] * last_px[c]
        if p.get("waterfill", True):
            tgt_mv = _waterfill_targets(
                tradable, raw_w, avail, total, p["stock_cap"], p["industry_cap"], info, ind_frozen
            )
        else:
            sw = sum(raw_w.values())
            tgt_mv = {c: min(avail * (raw_w[c] / sw), total * p["stock_cap"]) for c in tradable}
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
        band_mv = total * (0.003 if add_only else p["rebal_band"])
        q_trims, q_adds = [], []
        if not add_only:
            for c in tradable:
                if next_day_exec and _is_limit_down(c, px[c], prev_px_map.get(c), d):
                    continue
                if p.get("tax_aware_rebal", True) and unsettled_divs.get(c, 0.0) > 0 and _held_days(c, d) <= 365:
                    continue
                cur_mv = shares[c] * px[c]
                diff = cur_mv - tgt_mv[c]
                if diff > band_mv and cur_mv > 0:
                    frac = min(1.0, diff / cur_mv)
                    exec_p = px[c] * (1.0 - slip)
                    sold_q = shares[c] * frac
                    proceeds = sold_q * exec_p
                    div_tax = _settle_div_tax(c, d, frac)
                    shares[c] -= sold_q
                    cash += proceeds * (1.0 - sell_cost) - div_tax
                    rebal_count += 1
                    q_trims.append("{} {}".format(c, info[c]["name"]))
        for c in tradable:
            if next_day_exec and _is_limit_up(c, px[c], prev_px_map.get(c), d):
                continue
            need = tgt_mv[c] - shares[c] * px[c]
            if need > band_mv and cash > 1e-6:
                spend = min(need, cash / (1.0 + p["fee_rate"]))
                exec_p = px[c] * (1.0 + slip)
                old_q = shares[c]
                add_q = spend / exec_p
                if c in buy_meta and old_q + add_q > 0:
                    buy_meta[c]["price"] = (
                        buy_meta[c]["price"] * old_q + spend
                    ) / (old_q + add_q)
                    # 按持股数量加权更新买入日期，避免新加仓份额错误继承老仓位免税资格
                    d_old = datetime.date.fromisoformat(buy_meta[c]["date"]).toordinal()
                    d_new = datetime.date.fromisoformat(d).toordinal()
                    w_ord = int(round((d_old * old_q + d_new * add_q) / (old_q + add_q)))
                    buy_meta[c]["date"] = datetime.date.fromordinal(w_ord).isoformat()
                shares[c] = old_q + add_q
                cash -= spend * (1.0 + p["fee_rate"])
                rebal_count += 1
                q_adds.append("{} {}".format(c, info[c]["name"]))
        if q_trims or q_adds:
            rebal_events.append({"date": d, "trims": q_trims, "adds": q_adds,
                                 "count": len(q_trims) + len(q_adds)})

    def _exec_sell(d, code, px_c, reason, sig_y):
        nonlocal cash
        exec_p = px_c * (1.0 - slip)
        amount = shares[code] * exec_p
        fee = amount * (p["fee_rate"] + p.get("stamp_tax", 0.0))
        div_tax = _settle_div_tax(code, d, 1.0)
        cash += amount - fee - div_tax
        trades.append({
            "date": d, "code": code, "name": info[code]["name"],
            "industry": info[code]["ind1"],
            "action": "卖出", "price": round(exec_p, 3),
            "shares": round(shares[code], 2),
            "amount": round(amount, 2), "fee": round(fee + div_tax, 2),
            "yield": round(sig_y, 2), "reason": reason,
        })
        del shares[code]
        buy_meta.pop(code, None)
        unsettled_divs.pop(code, None)

    def _exec_buy(d, code, px_c, sig_y, total):
        nonlocal cash
        if code in shares or len(shares) >= p["slots"]:
            return False
        target = total * p["stock_cap"]
        ind = info[code]["ind1"]
        ind_mv = sum(shares[c] * last_px[c] for c in shares
                     if c in last_px and info[c]["ind1"] == ind)
        if ind_mv + target > total * p["industry_cap"] + 1e-9:
            return False
        spend = min(target, cash / (1.0 + p["fee_rate"]))
        if spend <= 1e-6:
            return False
        exec_p = px_c * (1.0 + slip)
        qty = spend / exec_p
        fee = spend * p["fee_rate"]
        cash -= spend + fee
        shares[code] = qty
        buy_meta[code] = {"date": d, "price": exec_p}
        trades.append({
            "date": d, "code": code, "name": info[code]["name"],
            "industry": info[code]["ind1"],
            "action": "买入", "price": round(exec_p, 3),
            "shares": round(qty, 2), "amount": round(spend, 2),
            "fee": round(fee, 2), "yield": round(sig_y, 2),
            "total_at_exec": round(total, 2),
            "reason": "红利2.0达标（TR>=MA60/低杠杆/高Yield/Vol）",
        })
        return True

    for d in dates:
        prev_px_map = dict(last_px)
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
                    # 除权日先按税前到账，卖出时再按实际持股期限结算 20%/10%/0% 差异化红利税
                    dcash = shares[code] * cash_ps_raw
                    cash += dcash
                    div_today += dcash
                    unsettled_divs[code] = unsettled_divs.get(code, 0.0) + dcash
                if ratio:
                    shares[code] *= (1.0 + ratio)
                    if code in buy_meta:
                        buy_meta[code]["price"] /= (1.0 + ratio)

        # 次日执行队列（先卖、再季初再平衡、后买；含涨跌停不可成交保护）
        bought_any = False
        if next_day_exec:
            if pending_sells:
                still_pending = {}
                for code, (reason, sig_y) in pending_sells.items():
                    if code not in shares:
                        continue
                    if code not in px or _is_limit_down(code, px[code], prev_px_map.get(code), d):
                        still_pending[code] = (reason, sig_y)
                        continue
                    _exec_sell(d, code, px[code], reason, sig_y)
                pending_sells = still_pending

            cur_total_pre = cash + sum(shares[c] * last_px[c] for c in shares if c in last_px)
            if pending_rebal and started and len(shares) >= 5:
                _exec_rebal(d, px, prev_px_map, cur_total_pre, add_only=False)
                pending_rebal = False
                pending_sweep = False
            elif pending_sweep and started and len(shares) >= 5:
                if cash / max(1e-9, cur_total_pre) >= float(p.get("sweep_thresh", 0.03)):
                    _exec_rebal(d, px, prev_px_map, cur_total_pre, add_only=True)
                pending_sweep = False

            if pending_buys:
                cur_total_buy = cash + sum(shares[c] * last_px[c] for c in shares if c in last_px)
                for code, sig_y in pending_buys:
                    if len(shares) >= p["slots"]:
                        break
                    if code not in px or _is_limit_up(code, px[code], prev_px_map.get(code), d):
                        continue
                    if _exec_buy(d, code, px[code], sig_y, cur_total_buy):
                        bought_any = True
                pending_buys = []

        mv = sum(shares[c] * last_px[c] for c in shares if c in last_px)
        total = cash + mv
        if started:
            px_nav *= max(0.0, (total - div_today) / max(1e-9, prev_total))
            dates_out.append(d)
            values_out.append(total)
            price_values_out.append(px_nav)
            prev_total = total
        elif bought_any:
            started = True
            dates_out.append(d)
            values_out.append(total)
            price_values_out.append(total)
            prev_total = total
            last_q = d[:4] + "-" + str((int(d[5:7]) - 1) // 3)
            last_m = d[:7]

        # 盘后信号判定
        cur_q = d[:4] + "-" + str((int(d[5:7]) - 1) // 3)
        cur_m = d[:7]
        if started and cur_q != last_q:
            last_q = cur_q
            if p["rebal_qtr"] and len(shares) >= 5:
                if next_day_exec:
                    pending_rebal = True
                else:
                    _exec_rebal(d, px, prev_px_map, total, add_only=False)
        if started and cur_m != last_m:
            last_m = cur_m
            if p.get("monthly_sweep", True) and not pending_rebal and len(shares) >= 5:
                if cash / max(1e-9, total) >= float(p.get("sweep_thresh", 0.03)):
                    if next_day_exec:
                        pending_sweep = True
                    else:
                        _exec_rebal(d, px, prev_px_map, total, add_only=True)

        sold_today = False
        # 退市股在最后交易日强制结算清仓，避免已退市标的永久占用槽位与僵尸估值；
        # 若最后交易日跌停封死无法正常成交，按 50% 折价保守强平（模拟老三板流动折损，杜绝乐观偏差）
        for code in list(shares):
            if code in delisted_set and d == last_trade_day.get(code) and code in px:
                y_del, _, _, _ = _eval_div_state(vis_tl[code], d, px[code],
                                                 p["max_yield"], p["spike_ratio"])
                pending_sells.pop(code, None)
                if _is_limit_down(code, px[code], prev_px_map.get(code), d):
                    settle_px = px[code] * (1.0 - DELIST_LIMIT_DOWN_HAIRCUT)
                    _exec_sell(d, code, settle_px, "退市末日跌停折价强平", y_del)
                else:
                    _exec_sell(d, code, px[code], "退市最后交易日强制清仓", y_del)
                sold_today = True

        for code in list(shares):
            if code not in px or code in pending_sells:
                continue
            y, _, _, _ = _eval_div_state(vis_tl[code], d, px[code],
                                         p["max_yield"], p["spike_ratio"])
            qbad, _ = _qtr_state(q_tl[code], d)
            st_now = _is_st_on(st_tl[code], d)
            if st_now or y < p["sell_yield"] or qbad:
                if st_now:
                    reason = "戴帽ST/风险警示清仓"
                elif qbad:
                    reason = "扣非/季报同比<={:.0f}%".format(p["qtr_sell"])
                elif y <= 0:
                    reason = "年度分红断档停派"
                else:
                    reason = "股息率<{:.1f}%（估值过激止盈）".format(p["sell_yield"])
                if next_day_exec:
                    pending_sells[code] = (reason, y)
                    sold_today = True
                else:
                    _exec_sell(d, code, px[code], reason, y)
                    sold_today = True

        projected_slots = len(shares) - len(pending_sells)
        if projected_slots >= p["slots"] and not sold_today:
            continue

        cands = []
        ma_days = int(p["entry_ma_days"])
        for code in codes:
            if code in shares or code not in px:
                continue
            if _is_st_on(st_tl[code], d):
                continue
            if code in delisted_set and last_trade_day.get(code) and d >= last_trade_day[code]:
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

        if next_day_exec:
            pending_buys = [(code, y) for _, y, code in cands[:p["slots"] * 2]]
        else:
            for _, y, code in cands:
                if len(shares) >= p["slots"]:
                    break
                if _exec_buy(d, code, px[code], y, total):
                    bought_any = True
            if not started and bought_any:
                started = True
                dates_out.append(d)
                values_out.append(INITIAL)
                price_values_out.append(INITIAL)
                prev_total = INITIAL
                last_q = cur_q
                last_m = cur_m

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

    # 全市场实时候补池（最新交易日满足红利 2.0 全部准入条件的非持仓标的）
    wl_all = []
    ma_days = int(p["entry_ma_days"])
    for code in codes:
        if code in shares:
            continue
        if code in delisted_set or _is_st_on(st_tl[code], end_day) or _is_st(info[code]["name"]):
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
_CACHE_META = {"sig": None, "price_end": ""}


def _disk_cache_sig():
    """读取磁盘 .dividend_cache.json 的轻量指纹，用于检测调度刷新并自动失效内存缓存。"""
    return dd._disk_sig(dd.CACHE_PATH)


def _maybe_invalidate_cache():
    """若磁盘缓存文件指纹或已加载数据 price_end 变化，清空进程内 _CACHE。"""
    cached = _CACHE.peek()
    if cached is None:
        return False
    sig = _disk_cache_sig()
    if sig is not None and _CACHE_META.get("sig") is not None and sig != _CACHE_META.get("sig"):
        _CACHE.clear()
        return True
    if sig is not None and _CACHE_META.get("sig") is None:
        _CACHE.clear()
        return True
    mem_data = dd._MEM.get("data")
    if isinstance(mem_data, dict):
        mem_pe = mem_data.get("price_end") or ""
        cached_pe = _CACHE_META.get("price_end") or ""
        if mem_pe and cached_pe and mem_pe != cached_pe:
            _CACHE.clear()
            return True
    return False


def _compute_uncached(force=False, params=None, allow_network=False):
    """事实源缺失/损坏时返回 None（fail-closed）；仅滞后时降级为最近有效快照并显式标注。

    可用性（磁盘缓存结构完整、无前视）与新鲜度（price_end 是否落后）是两件事：
    - 默认 allow_network=False：绝不在 Web 请求路径内同步执行 300s+ 全量联网重建；
    - 缓存滞后时非阻塞拉起后台增量刷新，同时以最近有效快照出数并标注 data_stale /
      data_age_days，绝不冒充当日；仅缓存缺失或损坏才整体不可用。
    """
    data = dd.load_data(force=force, allow_network=allow_network)
    stale_fallback = False
    if data.get("stale"):
        if (not allow_network) and os.environ.get("PORTFOLIO_BG_DIVIDEND_REFRESH") == "1":
            dd.trigger_async_refresh(reason="stale_request")
        uni_check = dd.load_universe()
        disk = dd._read_cache_disk()
        if not isinstance(disk, dict) or not dd._valid(disk, [s["code"] for s in uni_check["stocks"]]):
            return None
        data = disk
        stale_fallback = True
    uni = dd.load_universe()
    if not all(data.get("fin", {}).get(s["code"]) for s in uni["stocks"]):
        return None
    st_events = dd.load_st_events()
    out = simulate(data["prices"], data["divs"], data.get("fin", {}),
                   uni["stocks"], params, debt=data.get("debt", {}),
                   st_events=st_events)
    if not out:
        return None
    out["source"] = uni["source"]
    out["spec_url"] = SPEC_URL
    out["strategy"] = "A 股红利策略 · 红利 2.0（均衡基准）"
    out["universe_note"] = uni["note"]
    out["survivorship_audit"] = survivorship_audit(uni, st_events=st_events)
    out["price_end"] = data.get("price_end", "")
    out["market_scan"] = bool(data.get("market_scan"))
    out["candidate_total"] = uni.get("candidate_total", len(uni["stocks"]))
    if stale_fallback:
        try:
            pe = datetime.date.fromisoformat(str(out["price_end"])[:10])
            age = dd._trading_days_elapsed(pe, dd.today_cn())
        except (ValueError, TypeError):
            age = 0
        out["data_stale"] = True
        out["data_age_days"] = age
        out["data_stale_reason"] = "行情截至 {}，滞后 {} 个交易日，后台增量更新中".format(
            out["price_end"], age)
    else:
        out["data_stale"] = False
        out["data_age_days"] = 0
    if params is None:
        import dividend_d9v as _d9v
        _d9v.attach_d9v(out, data, uni, st_events)
    return out


def compute(force=False, params=None, allow_network=False):
    """统一入口：无自定义参数时命中进程内 Singleflight TTL 缓存；磁盘缓存更新时自动失效。"""
    if params is not None:
        return _compute_uncached(force=force, params=params, allow_network=allow_network)
    _maybe_invalidate_cache()

    def _build():
        out = _compute_uncached(force=force, allow_network=allow_network)
        if isinstance(out, dict):
            _CACHE_META["sig"] = _disk_cache_sig()
            _CACHE_META["price_end"] = out.get("price_end") or ""
        return out

    return _CACHE.get_or_compute(_build, force=force)


DV_CSS = """
.dv-panel{font-variant-numeric:tabular-nums}
.dv-tracks{display:grid;grid-template-columns:1fr 1fr;gap:14px;margin-bottom:16px}
.dv-track{background:var(--card);border:1px solid var(--line);border-top:3px solid var(--futu);
border-radius:10px;padding:16px 18px;box-shadow:var(--shadow);display:flex;flex-direction:column;gap:12px}
.dv-track.v3{border-top-color:#d97706}
.dv-track-hd{display:flex;align-items:flex-start;justify-content:space-between;gap:10px;flex-wrap:wrap}
.dv-track-title{font-size:15px;font-weight:720;color:var(--ink);letter-spacing:-.01em;margin:0}
.dv-track-title small{display:block;font-size:11.5px;font-weight:500;color:var(--muted);margin-top:3px}
.dv-badge{font-size:11px;font-weight:650;padding:3px 9px;border-radius:999px;white-space:nowrap;
background:rgba(0,47,167,.08);color:var(--futu);border:1px solid rgba(0,47,167,.22)}
.dv-track.v3 .dv-badge{background:rgba(217,119,6,.10);color:#b45309;border-color:rgba(217,119,6,.28)}
.dv-grid6{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px}
.dv-m{background:var(--surface);border:1px solid var(--line);border-radius:8px;padding:10px 12px;display:flex;flex-direction:column;gap:3px}
.dv-m span{font-size:11.5px;color:var(--muted);font-weight:500}
.dv-m b{font:700 19px/1.2 var(--num);color:var(--ink);letter-spacing:-.02em}
.dv-m small{font-size:10.5px;color:var(--faint2);line-height:1.35}
.dv-track-ft{font-size:11px;color:var(--muted);padding-top:8px;border-top:1px solid var(--line);line-height:1.55}
.dv-card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:18px 20px;margin-top:16px;box-shadow:var(--shadow)}
.dv-card h3{margin:0 0 12px;padding-bottom:10px;border-bottom:1px solid var(--line);font-size:var(--text-heading);font-weight:680;letter-spacing:-.015em;color:var(--ink);display:flex;align-items:center;justify-content:space-between;gap:9px;flex-wrap:wrap}
.dv-card h3 span.sub{font-size:11.5px;font-weight:500;color:var(--muted)}
.dv-ctrl{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;margin-bottom:10px}
.dv-legend{display:flex;gap:14px;flex-wrap:wrap;color:var(--muted);font-size:var(--text-sm)}
.dv-legend i{display:inline-block;width:14px;height:2.5px;vertical-align:middle;margin-right:6px;background:var(--futu)}
.dv-legend i.v3{background:#d97706}
.dv-legend i.px{background:none;border-top:2px dashed var(--over)}
.dv-legend i.dash{background:none;border-top:1.5px dotted var(--faint2)}
.dv-chart{position:relative;height:350px;background:var(--surface);border:1px solid var(--line);border-radius:8px;overflow:hidden}
.dv-chart canvas{width:100%;height:100%;display:block;touch-action:none}
.dv-tip{display:none;position:absolute;z-index:5;pointer-events:none;background:var(--glass);border:1px solid var(--line-strong);
border-top:2px solid var(--futu);border-radius:8px;padding:9px 12px;font-size:var(--text-sm);color:var(--strong);line-height:1.65;box-shadow:var(--shadow-lg)}
.dv-hint{color:var(--faint2);font-size:var(--text-sm);margin:8px 2px 0}
.dv-tabs{display:inline-flex;gap:4px;background:var(--surface);border:1px solid var(--line);border-radius:8px;padding:3px}
.dv-tab{border:0;background:transparent;color:var(--muted);font-size:12px;font-weight:600;padding:5px 12px;border-radius:6px;cursor:pointer;transition:all .15s}
.dv-tab:hover{color:var(--ink)}
.dv-tab.on{background:var(--card);color:var(--futu);box-shadow:0 1px 2px rgba(0,0,0,.06)}
.dv-tab.v3.on{color:#b45309}
.dv-pane{display:none}
.dv-pane.on{display:block}
.dv-inds{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:12px}
.dv-ind{font-size:11px;padding:3px 9px;border-radius:6px;background:var(--surface);border:1px solid var(--line);color:var(--strong)}
.dv-ind b{color:var(--futu)}
.dv-ind.v3 b{color:#b45309}
.dv-callout{margin:10px 0 0;padding:9px 12px;border-radius:7px;background:var(--surface);border:1px solid var(--line);
border-left:3px solid #d97706;font-size:12px;color:var(--muted);line-height:1.55}
.dv-callout b{color:var(--ink)}
.dv-tbl-wrap{overflow-x:auto}
.dv-tbl{width:100%;border-collapse:collapse;font-size:var(--text-sm)}
.dv-tbl th{text-align:right;color:var(--muted);font-weight:600;padding:8px 9px;border-bottom:1px solid var(--line);white-space:nowrap;background:var(--surface)}
.dv-tbl th:first-child,.dv-tbl td:first-child{text-align:left}
.dv-tbl td{text-align:right;padding:8px 9px;border-bottom:1px solid var(--grid-line);color:var(--ink);white-space:nowrap}
.dv-tbl.wrap td{white-space:normal;text-align:left;vertical-align:top;line-height:1.55}
.dv-tbl.wrap th{text-align:left}
.dv-tbl tbody tr:hover{background:var(--row-hover)}
.dv-tbl tr:last-child td{border-bottom:0}
.dv-tbl .buy{color:var(--over);font-weight:620}.dv-tbl .sell{color:var(--under);font-weight:620}
.dv-tag{display:inline-block;padding:2px 7px;border-radius:12px;font-size:10.5px;font-weight:600;background:var(--surface);color:var(--muted);border:1px solid var(--line)}
.dv-tag.ok{color:var(--over);border-color:rgba(22,163,74,.28);background:rgba(22,163,74,.08)}
.dv-tag.warn{color:#b45309;border-color:rgba(180,83,9,.28);background:rgba(180,83,9,.08)}
.dv-cols{display:grid;grid-template-columns:1fr 1fr;gap:16px}
.dv-spec{background:var(--card);border:1px solid var(--line);border-left:4px solid var(--futu);
border-radius:10px;padding:18px 20px;margin-top:16px;box-shadow:var(--shadow)}
.dv-mantra{font-size:15.5px;font-weight:720;color:var(--ink);letter-spacing:-.01em;margin:0 0 12px}
.dv-mantra span{display:block;font-size:var(--text-sm);font-weight:500;color:var(--muted);margin-top:4px}
.dv-prins{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px;margin-top:14px}
.dv-prin{background:var(--surface);border:1px solid var(--line);border-radius:8px;padding:10px 12px}
.dv-prin b{display:block;font-size:12px;color:var(--ink);margin-bottom:2px}
.dv-prin em{display:block;font-style:normal;font-size:11px;color:var(--futu);font-weight:600;margin-bottom:3px}
.dv-prin small{display:block;font-size:11px;color:var(--muted);line-height:1.45}
.dv-note{font-size:var(--text-sm);color:var(--muted);line-height:1.8;margin:0;padding-left:18px}
.dv-note li{margin-bottom:4px}
@media(max-width:960px){.dv-tracks{grid-template-columns:1fr}.dv-prins{grid-template-columns:repeat(2,minmax(0,1fr))}.dv-cols{grid-template-columns:1fr}}
@media(max-width:600px){.dv-grid6{grid-template-columns:repeat(2,minmax(0,1fr))}.dv-prins{grid-template-columns:1fr}.dv-chart{height:260px}.dv-m b{font-size:16px}.dv-card,.dv-track{padding:14px 12px}}
"""

CHART_JS = r"""
(function () {
  var C = window.PMChart, el = document.getElementById('dvData');
  if (!C || !el || !window.CanvasRenderingContext2D) return;
  var D; try { D = JSON.parse(el.textContent); } catch (e) { return; }
  var dates = D.d || [], vals = D.v || [], pvals = D.p || [], d9v = D.d9v || [], n = dates.length;
  if (!n) return;
  var canvas = document.getElementById('dvCanvas'), tip = document.getElementById('dvTip');
  if (!canvas) return;
  var host = canvas.closest('.dv-panel') || document.documentElement;
  var view = { a: 0, b: n - 1 }, hover = -1, geom = null;
  var MINSPAN = Math.min(15, n - 1);

  function draw() {
    var env = C.prepCanvas(canvas); if (!env) return;
    var ctx = env.ctx, w = env.w, h = env.h;
    var padL = w < 420 ? 46 : 56, padR = 16, padT = 14, padB = 28;
    var pw = w - padL - padR, ph = h - padT - padB;
    var i0 = Math.max(0, Math.floor(view.a)), i1 = Math.min(n - 1, Math.ceil(view.b));
    var arrs = [vals];
    if (pvals.length === n) arrs.push(pvals);
    if (d9v.length === n) arrs.push(d9v);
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
    var v3Col = '#d97706';
    var pxCol = C.cv(host, '--over') || '#16a34a';
    var pts = [], ppts = [], v3pts = [];
    for (var i = i0; i <= i1; i++) {
      pts.push({ x: X(i), y: Y(vals[i]) });
      if (pvals.length === n) ppts.push({ x: X(i), y: Y(pvals[i]) });
      if (d9v.length === n) v3pts.push({ x: X(i), y: Y(d9v[i]) });
    }
    C.fillArea(ctx, pts, padT + ph, padT, col, 0.10);
    if (ppts.length) C.strokePts(ctx, ppts, pxCol, 1.6, [5, 4]);
    C.strokePts(ctx, pts, col, 2.2, null);
    if (v3pts.length) C.strokePts(ctx, v3pts, v3Col, 2.2, null);
    if (i1 === n - 1 && pts.length) {
      var lp = pts[pts.length - 1];
      C.drawEndDot(ctx, host, lp.x, lp.y, col, 3.0);
      if (v3pts.length) {
        var lp3 = v3pts[v3pts.length - 1];
        C.drawEndDot(ctx, host, lp3.x, lp3.y, v3Col, 3.0);
      }
    }
    if (hover >= i0 && hover <= i1) {
      var hx = X(hover), hy = Y(vals[hover]), chg = vals[hover] - 100;
      C.drawCrosshair(ctx, host, hx, padT, ph, dates[hover], w, h, padB, padL, padR);
      C.drawFocusDot(ctx, host, hx, hy, col, 3.2);
      if (d9v.length === n) C.drawFocusDot(ctx, host, hx, Y(d9v[hover]), v3Col, 3.2);
      if (tip) {
        var v3Line = '';
        if (d9v.length === n) {
          var v3 = d9v[hover], v3c = v3 - 100, diff = v3 - vals[hover];
          v3Line = '<div>红利 3.0（价值精选） <em style="font-style:normal;font-weight:700;margin-left:8px;color:#d97706">' +
            v3.toFixed(2) + ' (' + (v3c >= 0 ? '+' : '') + v3c.toFixed(2) + '%)</em></div>' +
            '<div>3.0 相对 2.0 净值差 <em style="font-style:normal;font-weight:700;margin-left:8px">' +
            (diff >= 0 ? '+' : '') + diff.toFixed(2) + '</em></div>';
        }
        var pxLine = '';
        if (pvals.length === n) {
          var pv = pvals[hover], pchg = pv - 100;
          pxLine = '<div>2.0 纯价格净值 <em style="font-style:normal;font-weight:700;margin-left:8px;color:var(--over)">' +
            pv.toFixed(2) + ' (' + (pchg >= 0 ? '+' : '') + pchg.toFixed(2) + '%)</em></div>' +
            '<div>2.0 分红复利差 <em style="font-style:normal;font-weight:700;margin-left:8px">' +
            '+' + (vals[hover] - pv).toFixed(2) + '</em></div>';
        }
        tip.innerHTML = '<div style="font-weight:700;color:var(--ink)">' + dates[hover] + '</div>' +
          '<div>红利 2.0（均衡基准） <em style="font-style:normal;font-weight:700;margin-left:8px;color:var(--futu)">' +
          vals[hover].toFixed(2) + ' (' + (chg >= 0 ? '+' : '') + chg.toFixed(2) + '%)</em></div>' +
          v3Line + pxLine;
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
  Array.prototype.forEach.call(document.querySelectorAll('.dv-tabs[data-group]'), function (grp) {
    var gname = grp.getAttribute('data-group');
    Array.prototype.forEach.call(grp.querySelectorAll('.dv-tab[data-target]'), function (btn) {
      btn.addEventListener('click', function () {
        var tgt = btn.getAttribute('data-target');
        Array.prototype.forEach.call(grp.querySelectorAll('.dv-tab'), function (b) {
          b.classList.toggle('on', b === btn);
        });
        Array.prototype.forEach.call(document.querySelectorAll('.dv-pane[data-group="' + gname + '"]'), function (p) {
          p.classList.toggle('on', p.getAttribute('data-pane') === tgt);
        });
      });
    });
  });
  draw();
})();
"""


def _num(x, digits=2, sign=False):
    try:
        v = float(x)
    except (TypeError, ValueError):
        return "—"
    return ("+" if sign and v >= 0 else "") + ("{:." + str(digits) + "f}").format(v)


def _period_compare(dates, v2, v3):
    """按对齐轴动态分段重归 100，计算样本内/样本外/近5年 2.0 与 3.0 实证对照。"""
    if not dates or len(v2) != len(dates) or len(v3) != len(dates) or len(dates) < 30:
        return []
    end_d = dates[-1]
    try:
        y5_start = "{:04d}{}".format(int(end_d[:4]) - 5, end_d[4:])
    except ValueError:
        y5_start = dates[0]
    segs = [
        ("2006–2015（样本内）", "2006-01-01", "2015-12-31"),
        ("2016–今（样本外）", "2016-01-01", end_d),
        ("近 5 年（{} 起）".format(y5_start[:7]), y5_start, end_d),
    ]
    rows = []
    for label, d0, d1 in segs:
        idxs = [i for i, d in enumerate(dates) if d0 <= d <= d1]
        if len(idxs) < 20:
            continue
        sd = [dates[i] for i in idxs]
        b2, b3 = v2[idxs[0]], v3[idxs[0]]
        if b2 <= 0 or b3 <= 0:
            continue
        s2 = [v2[i] / b2 * 100.0 for i in idxs]
        s3 = [v3[i] / b3 * 100.0 for i in idxs]
        st2 = nav_stats(s2, sd)
        st3 = nav_stats(s3, sd)
        rows.append({
            "label": label,
            "s2": st2, "s3": st3,
            "ann_diff": round((st3.get("ann") or 0.0) - (st2.get("ann") or 0.0), 2),
            "mdd_diff": round((st3.get("mdd") or 0.0) - (st2.get("mdd") or 0.0), 2),
        })
    return rows


def render_block(r):
    """按第一性原理渲染「红利」双轨页面（红利 2.0 均衡基准 + 红利 3.0 价值精选）；数据缺失时返回空串。"""
    if not r or not r.get("values"):
        return ""
    st = r["stats"]
    pst = r.get("price_stats", {})
    sm = r.get("summary", {})
    p = r["params"]
    d9v = r.get("d9v") or {}
    d9v_vals = d9v.get("values") or []
    has_v3 = bool(d9v_vals) and len(d9v_vals) == len(r["dates"])
    dst = d9v.get("stats") or {}
    dsm = d9v.get("summary") or {}
    raw_st = d9v.get("raw_stats") or {}

    # 1. 双轨核心绩效卡片（2.0 均衡基准 vs 3.0 价值精选）
    v2_card = (
        '<div class="dv-track">'
        '<div class="dv-track-hd">'
        '<div class="dv-track-title">红利 2.0（均衡基准）'
        '<small>全市场 {uni} 只 · {slots} 槽逆波注水 · 单股 ≤ {sc:.0f}% · 行业 ≤ {ic:.0f}%</small></div>'
        '<span class="dv-badge">主压舱基石</span></div>'
        '<div class="dv-grid6">'
        '<div class="dv-m"><span>含息累计收益</span><b style="color:var(--over)">{ret}%</b>'
        '<small>纯价格 {pret}%</small></div>'
        '<div class="dv-m"><span>含息年化 CAGR</span><b style="color:var(--over)">{ann}%</b>'
        '<small>分红复利 {contrib}%/年</small></div>'
        '<div class="dv-m"><span>最大回撤 MDD</span><b style="color:var(--under)">{mdd}%</b>'
        '<small>年化波动 {vol}%</small></div>'
        '<div class="dv-m"><span>夏普 / Calmar</span><b>{sh}</b>'
        '<small>Calmar {cal}</small></div>'
        '<div class="dv-m"><span>当前组合均息</span><b>{ay}%</b>'
        '<small>{hc} 只 · 仓位 {inv:.1f}%</small></div>'
        '<div class="dv-m"><span>建仓/清仓笔数</span><b>{tc}</b>'
        '<small>季度再平衡 {rc} 笔</small></div>'
        '</div>'
        '<div class="dv-track-ft"><b>定位：</b>全市场无幸存者偏差（含北交所与历史退市股），按「股息率 / 120日波动率」均衡分散，'
        '股息率 ≥ {buy:.0f}% 且 TR ≥ MA{ma} 买入，&lt; {sell:.1f}% 止盈，作为长期底仓锚。</div>'
        '</div>'
    ).format(
        uni=r.get("stocks", 0), slots=p["slots"], sc=p["stock_cap"] * 100, ic=p["industry_cap"] * 100,
        ret=_num(st.get("ret"), 2, True), pret=_num(pst.get("ret"), 1, True),
        ann=_num(st.get("ann"), 2, True), contrib=_num(r.get("div_cagr_contrib"), 2, True),
        mdd=_num(st.get("mdd"), 2), vol=_num(st.get("vol"), 1),
        sh=_num(st.get("sharpe"), 3), cal=_num(st.get("calmar"), 2),
        ay=_num(sm.get("avg_yield")), hc=sm.get("holding_count", len(r["holdings"])),
        inv=sm.get("invested_pct", 0.0), tc=r.get("trade_count", len(r.get("trades") or [])),
        rc=sm.get("rebal_count", 0), buy=p["buy_yield"], ma=int(p["entry_ma_days"]), sell=p["sell_yield"],
    )

    if has_v3:
        ann_d = (dst.get("ann") or 0.0) - (st.get("ann") or 0.0)
        mdd_d = (dst.get("mdd") or 0.0) - (st.get("mdd") or 0.0)
        raw_note = ""
        if d9v.get("raw_start") and raw_st.get("ann") is not None and d9v.get("raw_start") != r["start"]:
            raw_note = "；独立起点 {} 原始年化 {}%（仅作溯源附注，对照一律用同起对齐轴）".format(
                _esc(d9v["raw_start"]), _num(raw_st.get("ann"), 2, True))
        v3_card = (
            '<div class="dv-track v3">'
            '<div class="dv-track-hd">'
            '<div class="dv-track-title">红利 3.0（价值精选）'
            '<small>沪深主板/双创 {uni} 只（剔北交所）· 12 槽浓缩 · Clean TTM EY + 派息率 ≤ 90%</small></div>'
            '<span class="dv-badge">高赔率卫星 · 同起对齐轴</span></div>'
            '<div class="dv-grid6">'
            '<div class="dv-m"><span>含息累计收益</span><b style="color:#b45309">{ret}%</b>'
            '<small>同起 {st_d} 对齐</small></div>'
            '<div class="dv-m"><span>含息年化 CAGR</span><b style="color:#b45309">{ann}%</b>'
            '<small>较 2.0 {ad}pp</small></div>'
            '<div class="dv-m"><span>最大回撤 MDD</span><b style="color:var(--under)">{mdd}%</b>'
            '<small>较 2.0 {md}pp</small></div>'
            '<div class="dv-m"><span>夏普 / Calmar</span><b>{sh}</b>'
            '<small>Calmar {cal}</small></div>'
            '<div class="dv-m"><span>当前组合均息</span><b>{ay}%</b>'
            '<small>{hc} 只 · 仓位 {inv:.1f}%</small></div>'
            '<div class="dv-m"><span>建仓/清仓笔数</span><b>{tc}</b>'
            '<small>3.5% 止盈轮动</small></div>'
            '</div>'
            '<div class="dv-track-ft"><b>定位：</b>12 槽高盈利收益率（Clean TTM EY）深度价值浓缩卫星，'
            '实盘建议人工叠加 20 日均成交额 ≥ 2000 万{rn}。</div>'
            '</div>'
        ).format(
            uni=d9v.get("stocks", 3914), ret=_num(dst.get("ret"), 2, True), st_d=_esc(r["start"]),
            ann=_num(dst.get("ann"), 2, True), ad=_num(ann_d, 2, True),
            mdd=_num(dst.get("mdd"), 2), md=_num(mdd_d, 2, True),
            sh=_num(dst.get("sharpe"), 3), cal=_num(dst.get("calmar"), 2),
            ay=_num(dsm.get("avg_yield")), hc=dsm.get("holding_count", len(d9v.get("holdings") or [])),
            inv=dsm.get("invested_pct", 0.0), tc=d9v.get("trade_count", len(d9v.get("trades") or [])),
            rn=raw_note,
        )
    else:
        v3_card = (
            '<div class="dv-track v3">'
            '<div class="dv-track-hd"><div class="dv-track-title">红利 3.0（价值精选）'
            '<small>12 槽 · Clean TTM EY + 派息率 ≤ 90% + 3.5% 止盈</small></div>'
            '<span class="dv-badge">待挂载</span></div>'
            '<div class="dv-track-ft">当前快照未附带红利 3.0 对照序列。</div></div>'
        )

    # 2. 样本外三段收敛实证表（动态计算）
    seg_rows = _period_compare(r["dates"], r["values"], d9v_vals) if has_v3 else []
    period_card = ""
    if seg_rows:
        p_trs = []
        for sr in seg_rows:
            s2, s3 = sr["s2"], sr["s3"]
            cls_d = "buy" if sr["ann_diff"] >= 0 else "sell"
            p_trs.append(
                '<tr><td>{}</td>'
                '<td>{}% / {}% / {}</td>'
                '<td>{}% / {}% / {}</td>'
                '<td class="{}">{}pp</td></tr>'.format(
                    _esc(sr["label"]),
                    _num(s2.get("ann"), 2, True), _num(s2.get("mdd"), 2), _num(s2.get("sharpe"), 2),
                    _num(s3.get("ann"), 2, True), _num(s3.get("mdd"), 2), _num(s3.get("sharpe"), 2),
                    cls_d, _num(sr["ann_diff"], 2, True),
                )
            )
        period_card = (
            '<div class="dv-card"><h3>样本外分段收敛检验（红利 2.0 vs 红利 3.0 · 各段重归 100）'
            '<span class="sub">历史实证 · 不得线性外推</span></h3>'
            '<div class="dv-tbl-wrap"><table class="dv-tbl"><thead><tr>'
            '<th>检验区间</th><th>红利 2.0（年化 / 回撤 / 夏普）</th>'
            '<th>红利 3.0（年化 / 回撤 / 夏普）</th><th>3.0 相对 2.0 年化差</th>'
            '</tr></thead><tbody>' + "".join(p_trs) + '</tbody></table></div>'
            '<div class="dv-callout"><b>实盘铁律：</b>3.0 在早期深度价值波动期超额显著，但样本外优势明显收敛、近 5 年阶段性转负；'
            '<b>红利 2.0 仍是长期压舱主基石，红利 3.0 仅作高赔率卫星对照，严禁以 20 年总差距外推全仓替代 2.0。</b></div></div>'
        )

    # 3. 2.0 & 3.0 当前持仓（Tab 切换）
    ind_bars_2 = "".join(
        '<span class="dv-ind">{} <b>{:.1f}%</b>（{}只）</span>'.format(
            _esc(x["industry"]), x["weight"], x["count"])
        for x in r.get("industry_exposure", [])
    )
    hold_rows_2 = []
    for h in r["holdings"]:
        st_cls = "warn" if "3%" in h["status"] else ("ok" if "高息" in h["status"] else "")
        q_txt = _num(h.get("qtr_yoy"), 1, True) + "%" if h.get("qtr_yoy") is not None else "—"
        dar_txt = _num(h.get("debt_ratio"), 1) + "%" if h.get("debt_ratio") is not None else "—"
        vol_txt = _num(h.get("vol"), 1) + "%" if h.get("vol") is not None else "—"
        pnl_txt = _num(h.get("pnl_pct"), 1, True) + "%"
        hold_rows_2.append(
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

    ind_bars_3 = "".join(
        '<span class="dv-ind v3">{} <b>{:.1f}%</b>（{}只）</span>'.format(
            _esc(x["industry"]), x["weight"], x["count"])
        for x in d9v.get("industry_exposure", [])
    )
    hold_rows_3 = []
    for h in d9v.get("holdings") or []:
        hold_rows_3.append(
            '<tr><td>{} {}</td><td>{}</td><td>{:.2f}%</td><td>{:.2f}</td>'
            '<td><b>{:.2f}%</b></td><td>{}</td><td>{}年</td><td class="{}">{:+.1f}%</td></tr>'.format(
                _esc(h["code"]), _esc(h["name"]), _esc(h["industry"]),
                h["weight"], h["price"], h["yield"],
                ("{:.1f}%".format(h["ey"]) if h.get("ey") is not None else "—"),
                h.get("div_years", "—"),
                "buy" if (h.get("pnl_pct") or 0) >= 0 else "sell", h.get("pnl_pct") or 0.0,
            )
        )

    # 4. 候补池 & 2.0/3.0 调仓流水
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

    def _render_trades(tlist):
        if not tlist:
            return '<tr><td colspan="7" style="text-align:center;color:var(--muted)">暂无调仓记录</td></tr>'
        return "".join(
            '<tr><td>{}</td><td>{} {}</td><td>{}</td><td class="{}">{}</td>'
            '<td>{}</td><td>{}%</td><td>{}</td></tr>'.format(
                _esc(t["date"]), _esc(t["code"]), _esc(t["name"]),
                _esc(t.get("industry", "—")),
                "buy" if t["action"] == "买入" else "sell", _esc(t["action"]),
                _num(t["price"], 2), _num(t["yield"]), _esc(t.get("reason", "")))
            for t in reversed(tlist[-15:])
        )

    trade_rows_2 = _render_trades(r.get("trades") or [])
    trade_rows_3 = _render_trades(d9v.get("trades") or [])

    # 5. 第一性原理策略介绍（2.0 vs 3.0 架构对照 + 六大纪律 + 规则与口径）
    prin_html = "".join(
        '<div class="dv-prin"><b>{}</b><em>{}</em><small>{}</small></div>'.format(
            _esc(t), _esc(sub), _esc(desc))
        for t, sub, desc in PRINCIPLES
    )
    arch_rows = [
        ("定位与实盘角色", "长期压舱主基石（均衡低波、宽分散）", "高赔率卫星 / 对照曲线（浓缩深度价值）"),
        ("覆盖股票池", "全市场 A 股（含北交所与历史退市股，无幸存者偏差）", "沪深主板 / 双创（剔除北交所，降低微盘冲击）"),
        ("排序与质量门", "按「股息率 / 120日波动率」降序；非金融负债 ≤ 65%", "按 Clean TTM EY（扣非盈利收益率）降序；派息率 ≤ 90% + 负债 ≤ 65%"),
        ("目标槽位与上限", "25 槽 · 单股 ≤ 4% · 一级行业 ≤ 20%", "12 槽 · 单股 ≤ 10% · 一级行业 ≤ 25%"),
        ("买入与退出纪律", "股息率 ≥ 4.0% 且 TR ≥ MA60 买；< 3.0% 止盈或扣非同比 ≤ -10% 止损", "股息率 ≥ 4.0% 且 TR ≥ MA60 买；< 3.5% 止盈或扣非同比 ≤ -10% 止损"),
        ("配权与现金管理", "水桶注水（1/Vol120）+ 月初现金 ≥ 3% 清扫 + 税敏季度再平衡", "共享同一水桶注水与税敏再平衡引擎，消除死现金漏损"),
        ("成本与实盘边界", "T+1 收盘 + 除权涨跌停保护 + 佣金/印花税/0.15%滑点/差异化红利税", "同源成本口径；历史回测未含成交额过滤，实盘建议叠加 20 日均成交额 ≥ 2000 万"),
    ]
    arch_trs = "".join(
        '<tr><td><b>{}</b></td><td>{}</td><td>{}</td></tr>'.format(_esc(k), _esc(a), _esc(b))
        for k, a, b in arch_rows
    )
    spec_card = (
        '<div class="dv-spec">'
        '<div class="dv-mantra">核心纪律：持股守息，等待过激；若无过激，持股守息'
        '<span>第一性原理双轨架构：用高股息与现金流安全边际打底，用规则化轮动兑现估值均值回归</span></div>'
        '<div class="dv-tbl-wrap"><table class="dv-tbl wrap"><thead><tr>'
        '<th style="width:16%">策略维度</th><th style="width:42%">红利 2.0（均衡基准）</th>'
        '<th style="width:42%">红利 3.0（价值精选）</th>'
        '</tr></thead><tbody>' + arch_trs + '</tbody></table></div>'
        '<div class="dv-prins">' + prin_html + '</div>'
        '</div>'
    )

    notes = "".join("<li>{}</li>".format(_esc(n)) for n in r["notes"])
    payload_obj = {"d": r["dates"], "v": r["values"], "p": r.get("price_values", r["values"])}
    if has_v3:
        payload_obj["d9v"] = d9v_vals
    payload = json.dumps(payload_obj, ensure_ascii=False, separators=(",", ":"))

    stale_banner = (
        '<div class="dv-card" style="border-top:2.5px solid var(--over);margin-top:0;margin-bottom:16px">'
        '<b style="color:var(--over)">行情滞后提示：</b>'
        + _esc(r.get("data_stale_reason", "")) +
        '。以下为最近一次完整有效快照的回测结果，非当日收盘口径。</div>'
    ) if r.get("data_stale") else ""

    return (
        '<div class="dv-panel" data-dv-native-v3="1">'
        + stale_banner +
        '<div class="dv-tracks">' + v2_card + v3_card + '</div>'
        '<div class="dv-card" style="margin-top:0">'
        '<h3>双轨含息净值走势对照（红利 2.0 vs 红利 3.0）'
        '<span class="sub">区间 ' + _esc(r["start"]) + ' 至 ' + _esc(r["end"]) + ' · 同起对齐轴（基准 100）</span></h3>'
        '<div class="dv-ctrl">'
        '<div class="dv-legend">'
        '<span><i></i>红利 2.0（均衡基准）</span>'
        '<span><i class="v3"></i>红利 3.0（价值精选）</span>'
        '<span><i class="px"></i>纯价格净值（2.0 不含分红再投资）</span>'
        '<span><i class="dash"></i>基准 100</span></div>'
        '<div class="pm-range" id="dvRange" role="group" aria-label="时间区间">'
        '<button type="button" data-span="1y">近1年</button>'
        '<button type="button" data-span="3y">近3年</button>'
        '<button type="button" data-span="5y">近5年</button>'
        '<button type="button" data-from="2016-01-01">2016样本外</button>'
        '<button type="button" data-span="all" class="on">全部</button>'
        '</div></div>'
        '<div class="dv-chart"><canvas id="dvCanvas" role="img" '
        'aria-label="红利 2.0 与 3.0 双轨含息及纯价格净值走势"></canvas>'
        '<div class="dv-tip" id="dvTip"></div></div>'
        '<div class="dv-hint">滚轮缩放 · 双击复位 · 悬停对比红利 2.0、红利 3.0 与 2.0 纯价格净值</div></div>'
        + period_card +
        '<div class="dv-card">'
        '<h3><span>红利自动量化组合 · 当前持仓对照</span>'
        '<div class="dv-tabs" data-group="hold">'
        '<button type="button" class="dv-tab on" data-target="h2">红利 2.0（' + str(len(r["holdings"])) + ' 只）</button>'
        '<button type="button" class="dv-tab v3" data-target="h3">红利 3.0（' + str(len(d9v.get("holdings") or [])) + ' 只）</button>'
        '</div></h3>'
        '<div class="dv-pane on" data-group="hold" data-pane="h2">'
        '<div class="dv-inds">' + ind_bars_2 + '</div>'
        '<div class="dv-tbl-wrap"><table class="dv-tbl"><thead><tr>'
        '<th>代码 / 名称</th><th>一级行业</th><th>权重</th><th>现价</th>'
        '<th>实时股息率</th><th>连续分红</th><th>扣非同比</th><th>负债率</th><th>波动率</th><th>建仓浮盈</th><th>状态</th>'
        '</tr></thead><tbody>' + "".join(hold_rows_2) + '</tbody></table></div></div>'
        '<div class="dv-pane" data-group="hold" data-pane="h3">'
        '<div class="dv-inds">' + ind_bars_3 + '</div>'
        '<div class="dv-tbl-wrap"><table class="dv-tbl"><thead><tr>'
        '<th>代码 / 名称</th><th>一级行业</th><th>权重</th><th>现价</th>'
        '<th>股息率</th><th>盈利收益率EY</th><th>连续分红</th><th>建仓浮盈</th>'
        '</tr></thead><tbody>' + "".join(hold_rows_3) + '</tbody></table></div>'
        '<div class="dv-callout"><b>红利 3.0 实盘提示：</b>沪深主板/双创 12 槽浓缩精选，历史回测未扣成交额过滤，实盘建议叠加 20 日均成交额 ≥ 2000 万。</div>'
        '</div></div>'
        '<div class="dv-cols">'
        '<div class="dv-card"><h3>全市场合格候补池（Top 12 · 按 Yield/Vol 排序）'
        '<span class="sub">共 ' + str(sm.get("candidate_qualified", 0)) + ' 只达标 · 实时扫描</span></h3>'
        '<div class="dv-tbl-wrap"><table class="dv-tbl"><thead><tr>'
        '<th>代码 / 名称</th><th>一级行业</th><th>现价</th>'
        '<th>股息率</th><th>连续</th><th>扣非同比</th><th>负债率</th><th>替补状态</th>'
        '</tr></thead><tbody>' + "".join(wl_rows) + '</tbody></table></div></div>'
        '<div class="dv-card"><h3><span>最近调仓流水（近 15 笔）</span>'
        '<div class="dv-tabs" data-group="tr">'
        '<button type="button" class="dv-tab on" data-target="t2">红利 2.0</button>'
        '<button type="button" class="dv-tab v3" data-target="t3">红利 3.0</button>'
        '</div></h3>'
        '<div class="dv-pane on" data-group="tr" data-pane="t2">'
        '<div class="dv-tbl-wrap"><table class="dv-tbl"><thead><tr>'
        '<th>日期</th><th>代码 / 名称</th><th>行业</th><th>动作</th>'
        '<th>价格</th><th>股息率</th><th>触发原因</th>'
        '</tr></thead><tbody>' + trade_rows_2 + '</tbody></table></div></div>'
        '<div class="dv-pane" data-group="tr" data-pane="t3">'
        '<div class="dv-tbl-wrap"><table class="dv-tbl"><thead><tr>'
        '<th>日期</th><th>代码 / 名称</th><th>行业</th><th>动作</th>'
        '<th>价格</th><th>股息率</th><th>触发原因</th>'
        '</tr></thead><tbody>' + trade_rows_3 + '</tbody></table></div></div></div>'
        '</div>'
        + spec_card +
        '<div class="dv-card"><h3>规则与口径</h3>'
        '<ul class="dv-note">' + notes + '</ul>'
        '<p class="dv-note" style="margin-top:9px">' + _esc(r.get("universe_note", "")) + '</p></div>'
        '<script type="application/json" id="dvData">' + payload + '</script>'
        '<script>' + CHART_JS + '</script>'
        '</div>'
    )
