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
    "rank_mode": "yield_vol",
    "waterfill_rebal": False,
    "slot_budget": None,
    "earn_cap_1y": None,
    "earn_cap_3y": None,
    "use_downside_vol": False,
    "max_payout_1y": None,
    "max_payout_3y": None,
    "require_pos_ann_deps": False,
    "smooth_3y_weight": 0.0,
    "min_sust_yield": 0.0,
    "min_div_retention": 0.0,
    "exclude_bse": False,
    "max_zero_ret_ratio": None,
    "max_vol_span_days": None,
    "min_adv20_wan": None,
}

# D9 v2 最佳实践对照参数（基于全市场 4,098 只 A 股 Control+1 消融与双十年样本外验证定稿）
BEST_PRACTICE_PARAMS = {
    **DEFAULTS,
    "rank_mode": "earned_yield_vol",
    "waterfill_rebal": True,
    "slot_budget": 0.04,
    "stock_cap": 0.055,
    "require_pos_ann_deps": True,
    "earn_cap_1y": 1.20,
    "earn_cap_3y": 1.00,
    "max_vol_span_days": 260,
    "min_adv20_wan": 2500.0,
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
    "买卖规则（D8 红利低波版）：股息率 >= 4% 且含息价 >= 60 日均线买入；股息率 < 3% 或季报扣非 EPS 同比 <= -10%（缺扣非看归母同比）卖出。",
    "准入排雷：连续现金分红 >= 5 年（仅计已完结财年），剔除 ST/退市、股息率 > 15%、3 倍异常特别分红及非金融资产负债率 > 65% 的标的。",
    "仓位与再平衡：按「股息率 / 120日波动率」降序选满 25 只，单股 <= 4%、一级行业 <= 20%；每季初用分红现金按低波权重（1/Vol120）再平衡（偏离 > 1.5% 触发）。",
    "执行与税费：信号日盘后判定、严格次日执行（含涨跌停不可成交保护与单边 0.15% 滑点）；财报严格取公告次日可见（零盘后前视）；计双边万 2.5 佣金、卖出万 5 印花税及卖出时结算的差异化红利税（≤30天20% / 31~365天10% / >1年免税）。",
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
    """严格取公告日 < day 的最新资产负债率（杜绝盘后公告当日盘中偷看）。"""
    dd_dates, dd_vals = d_c
    i = bisect.bisect_left(dd_dates, day) - 1
    return dd_vals[i] if i >= 0 else None


def _eval_div_state(vis_c, day, px, max_yield=MAX_SUSTAINABLE_YIELD,
                    spike_ratio=MAX_DIV_SPIKE_RATIO, _memo=None):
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
    if _memo is not None:
        mk = (k, min_fy, max_fy, spike_ratio)
        if mk in _memo:
            cached = _memo[mk]
            if cached is None:
                return 0.0, 0, False, None
            cash_now, n, spike_unsust, fy = cached
            yld = cash_now / px * 100.0
            return yld, n, (spike_unsust or yld > max_yield), fy
    by_y = {}
    for i in range(k):
        y = vy[i]
        if y <= max_fy:
            by_y[y] = vc[i]
    if not by_y:
        if _memo is not None:
            _memo[mk] = None
        return 0.0, 0, False, None
    fy = max(by_y)
    if fy < min_fy:
        if _memo is not None:
            _memo[mk] = None
        return 0.0, 0, False, None
    n, yy = 0, fy
    while yy in by_y:
        n += 1
        yy -= 1
    cash_now = by_y[fy]
    priors = sorted(by_y[y] for y in range(fy - 3, fy) if y in by_y)
    spike_unsust = (len(priors) >= 2 and cash_now > spike_ratio * priors[len(priors) // 2])
    if _memo is not None:
        _memo[mk] = (cash_now, n, spike_unsust, fy)
    yld = cash_now / px * 100.0
    unsust = spike_unsust or (yld > max_yield)
    return yld, n, unsust, fy


def _qtr_state(q_c, day):
    """严格取公告日 < day 的最新季报状态（杜绝盘后公告当日收盘偷看卖出）。"""
    qd, qbad_v, qyoy_v = q_c
    i = bisect.bisect_left(qd, day) - 1
    if i < 0:
        return False, None
    return bool(qbad_v[i]), qyoy_v[i]


def _prepare_market_ctx(prices, divs, fin, stocks, debt=None, st_events=None,
                        amounts=None, ma_days=ENTRY_MA_DAYS, vol_window=VOL_WINDOW,
                        qtr_sell=QTR_SELL, use_deduct=True):
    """单遍共享市场预计算：供 D8 基线、D9 最佳实践与纯股息率对照线零重复复用。"""
    debt = debt or {}
    amounts = amounts or {}
    valid_stocks = list(stocks)
    codes = [s["code"] for s in valid_stocks]
    info = {
        s["code"]: {
            **s,
            "ind1": _primary_industry(s.get("industry", "")),
            "is_bse": str(s["code"]).startswith(("4", "8", "92")),
        }
        for s in valid_stocks
    }
    delisted_set = {s["code"] for s in valid_stocks if s.get("delisted")}
    last_trade_day = {c: max(prices[c]) for c in codes if prices.get(c)}
    evs = {c: _div_events(c, divs) for c in codes}
    tbl = {c: _year_table(evs[c]) for c in codes}
    fins = {c: sorted(fin.get(c, []), key=lambda x: (x["notice"], x.get("report", "")))
            for c in codes}
    debts = {c: sorted(debt.get(c, []), key=lambda x: (x["notice"], x.get("report", "")))
             for c in codes}
    vis_tl, q_tl, debt_tl = _build_timelines(
        codes, tbl, fins, debts, qtr_sell, use_deduct=bool(use_deduct), evs=evs)
    st_tl = _build_st_timelines(codes, st_events)

    ex_by_date = {}
    px_by_date = {}
    ma_ok, vol_map, down_vol_map = {}, {}, {}
    zero_ret_map, vol_span_map, adv20_map = {}, {}, {}
    split_tl, div0_tl, ann_eps_tl = {}, {}, {}
    ord_cache = {}

    def _to_ord(ds_s):
        ov = ord_cache.get(ds_s)
        if ov is None:
            ov = datetime.date.fromisoformat(ds_s).toordinal()
            ord_cache[ds_s] = ov
        return ov

    for c in codes:
        c_evs = evs[c]
        for e in c_evs:
            ex_by_date.setdefault(e["ex_date"], []).append((c, e["cash_ps_raw"], e["ratio"]))

        # 扩股守恒因子时间线 S(t)（零外部总股本接口依赖）
        sp = sorted((e["ex_date"], 1.0 + e["ratio"]) for e in c_evs if e["ratio"] > 0)
        sp_d, sp_cum = [], []
        acc = 1.0
        j = 0
        while j < len(sp):
            ed = sp[j][0]
            while j < len(sp) and sp[j][0] == ed:
                acc *= sp[j][1]
                j += 1
            sp_d.append(ed)
            sp_cum.append(acc)
        split_tl[c] = (sp_d, sp_cum)

        def _s_at(t, strict_before=False):
            idx = (bisect.bisect_left(sp_d, t) - 1) if strict_before else (bisect.bisect_right(sp_d, t) - 1)
            return sp_cum[idx] if idx >= 0 else 1.0

        dpts = sorted(
            (max(e["notice"], e["ex_date"]), e["year"], e["cash_ps_raw"] * _s_at(e["ex_date"], True))
            for e in c_evs if e["cash_ps_raw"] > 0
        )
        div0_tl[c] = ([p[0] for p in dpts], [p[1] for p in dpts], [p[2] for p in dpts])

        apts = []
        for f in fins[c]:
            rp = f.get("report", "")
            if rp.endswith("-12-31") and len(rp) == 10 and f.get("deps") is not None:
                yr = int(rp[:4])
                dv = float(f["deps"])
                # 2007 新企业会计准则前，东财对未披露扣非 EPS 的年报填 0.0 哨兵（非真实亏损）
                if yr <= 2006 and dv == 0.0:
                    continue
                apts.append((f["notice"], yr, dv * _s_at(rp, False)))
        apts.sort(key=lambda x: (x[0], x[1]))
        ann_eps_tl[c] = ([p[0] for p in apts], [p[1] for p in apts], [p[2] for p in apts])

        pm = prices.get(c, {})
        ds_c = sorted(pm.keys())
        for d in ds_c:
            val = pm[d]
            if d >= "2006-01-01" and val and val > 0:
                bucket = px_by_date.get(d)
                if bucket is None:
                    px_by_date[d] = {c: val}
                else:
                    bucket[c] = val
        if len(ds_c) < 2:
            continue

        vs = [pm[d] for d in ds_c]
        ex_map = {}
        for e in c_evs:
            pc_c, pc_r = ex_map.get(e["ex_date"], (0.0, 0.0))
            ex_map[e["ex_date"]] = (pc_c + e["cash_ps_raw"], pc_r + e["ratio"])
        lim = _board_limit(c)
        tr, rets, dn2, zfl = [vs[0]], [0.0], [0.0], [0]
        for i in range(1, len(vs)):
            cps, rat = ex_map.get(ds_c[i], (0.0, 0.0))
            r = ((vs[i] * (1.0 + rat) + cps) / vs[i - 1] - 1.0) if vs[i - 1] > 0 else 0.0
            if r > lim:
                r = lim
            elif r < -lim:
                r = -lim
            rets.append(r)
            dn2.append(r * r if r < 0.0 else 0.0)
            zfl.append(1 if abs(r) < 1e-8 else 0)
            tr.append(tr[-1] * (1.0 + r))

        am_c = amounts.get(c) or {}
        has_amt = bool(am_c)
        m_d, v_d, dv_d, zr_d, sp_d_map, adv_d = {}, {}, {}, {}, {}, {}
        s_ma = sv1 = sv2 = sdn2 = 0.0
        szr = 0
        samt = 0.0
        cnt_amt = 0
        amt_vals = None
        amt_flags = None
        if has_amt:
            amt_vals = []
            amt_flags = []
            for d in ds_c:
                av = am_c.get(d)
                if av is not None and av >= 0:
                    amt_vals.append(float(av))
                    amt_flags.append(1)
                else:
                    amt_vals.append(0.0)
                    amt_flags.append(0)

        for i, d in enumerate(ds_c):
            s_ma += tr[i]
            sv1 += rets[i]
            sv2 += rets[i] * rets[i]
            sdn2 += dn2[i]
            szr += zfl[i]
            if ma_days > 0 and i >= ma_days:
                s_ma -= tr[i - ma_days]
            if i >= vol_window:
                sv1 -= rets[i - vol_window]
                sv2 -= rets[i - vol_window] * rets[i - vol_window]
                sdn2 -= dn2[i - vol_window]
                szr -= zfl[i - vol_window]
            if has_amt:
                samt += amt_vals[i]
                cnt_amt += amt_flags[i]
                if i >= 20:
                    samt -= amt_vals[i - 20]
                    cnt_amt -= amt_flags[i - 20]
            if d >= "2006-01-01":
                if ma_days > 0 and i >= ma_days - 1:
                    m_d[d] = (tr[i] >= s_ma / ma_days)
                if i >= vol_window:
                    mn = sv1 / vol_window
                    v_d[d] = math.sqrt(max(1e-10, sv2 / vol_window - mn * mn) * 252.0)
                    # 等效年化下行半波动率：对称正态下与总年化波动率同量纲，且不惩罚上涨突破
                    dv_d[d] = math.sqrt(max(1e-10, 2.0 * (sdn2 / vol_window) * 252.0))
                    zr_d[d] = szr / float(vol_window)
                    sp_d_map[d] = _to_ord(d) - _to_ord(ds_c[i - vol_window])
                if has_amt and i >= 19 and cnt_amt >= 15:
                    adv_d[d] = (samt / cnt_amt) / 1e4  # 万元
        ma_ok[c] = m_d
        vol_map[c] = v_d
        down_vol_map[c] = dv_d
        zero_ret_map[c] = zr_d
        vol_span_map[c] = sp_d_map
        if adv_d:
            adv20_map[c] = adv_d

    dates = sorted(px_by_date.keys())
    return {
        "key": (int(ma_days), int(vol_window), float(qtr_sell), bool(use_deduct)),
        "valid_stocks": valid_stocks,
        "codes": codes,
        "info": info,
        "delisted_set": delisted_set,
        "last_trade_day": last_trade_day,
        "evs": evs,
        "tbl": tbl,
        "fins": fins,
        "debts": debts,
        "vis_tl": vis_tl,
        "q_tl": q_tl,
        "debt_tl": debt_tl,
        "st_tl": st_tl,
        "div_memo": {c: {} for c in codes},
        "ma_ok": ma_ok,
        "vol_map": vol_map,
        "down_vol_map": down_vol_map,
        "zero_ret_map": zero_ret_map,
        "vol_span_map": vol_span_map,
        "adv20_map": adv20_map,
        "has_amounts": bool(adv20_map),
        "split_tl": split_tl,
        "div0_tl": div0_tl,
        "ann_eps_tl": ann_eps_tl,
        "ex_by_date": ex_by_date,
        "px_by_date": px_by_date,
        "dates": dates,
    }


def _eval_bp_fundamentals(code, day, px_c, fy, ctx):
    """零前视评估扩股守恒口径下的当期/3Y平滑股息率、扣非分红率与分红留存比。

    返回 (y_now_adj, y_3y, pr_1y, pr_3y, ann_loss, ret_ratio)。
    pr_1y / pr_3y 为负数（-1.0）表示对应期间扣非净利润 <= 0（亏损分红陷阱）。
    """
    if fy is None or px_c <= 0:
        return 0.0, 0.0, None, None, False, None
    sp_d, sp_cum = ctx["split_tl"][code]
    si = bisect.bisect_right(sp_d, day) - 1
    s_now = sp_cum[si] if si >= 0 else 1.0

    dd0, dy0, dc0 = ctx["div0_tl"][code]
    k = bisect.bisect_right(dd0, day)
    max_fy = int(day[:4]) - 1
    div0_by_y = {}
    for idx in range(k):
        yr = dy0[idx]
        if yr <= max_fy:
            div0_by_y[yr] = div0_by_y.get(yr, 0.0) + dc0[idx]
    if fy not in div0_by_y:
        return 0.0, 0.0, None, None, False, None

    y_now_adj = (div0_by_y[fy] / s_now) / px_c * 100.0
    y_3y = (sum(div0_by_y.get(yr, 0.0) / s_now for yr in (fy - 2, fy - 1, fy)) / 3.0) / px_c * 100.0

    ad, ay, ae = ctx["ann_eps_tl"][code]
    ka = bisect.bisect_left(ad, day)
    eps0_by_y = {}
    for idx in range(ka):
        eps0_by_y[ay[idx]] = ae[idx]

    if fy in eps0_by_y:
        if eps0_by_y[fy] <= 0:
            ann_loss, pr_1y = True, -1.0
        else:
            ann_loss, pr_1y = False, div0_by_y[fy] / eps0_by_y[fy] * 100.0
    else:
        ann_loss, pr_1y = False, None

    yrs_p = [yr for yr in (fy - 2, fy - 1, fy) if yr in eps0_by_y]
    if len(yrs_p) >= 2:
        se = sum(eps0_by_y[yr] for yr in yrs_p)
        sd = sum(div0_by_y.get(yr, 0.0) for yr in yrs_p)
        pr_3y = (sd / se * 100.0) if se > 0 else -1.0
    else:
        pr_3y = None

    priors0 = sorted(div0_by_y[yr] for yr in range(fy - 3, fy) if yr in div0_by_y)
    if len(priors0) >= 2 and priors0[len(priors0) // 2] > 0:
        ret_ratio = div0_by_y[fy] / priors0[len(priors0) // 2]
    else:
        ret_ratio = None
    return y_now_adj, y_3y, pr_1y, pr_3y, ann_loss, ret_ratio


def _eval_earned_yield(code, day, px_c, y, fy, ctx, earn_cap_1y=None, earn_cap_3y=None,
                       req_pos_deps=False):
    """扩股守恒与零前视连续盈利覆盖股息率（Earned Yield）。

    返回 (ok, y_earned)。严格仅使用 notice < day 的年报 DEDUCT_BASIC_EPS。
    - 单年盈利 <= 0 拦截亏损硬撑派息股；
    - 3 年扣非均值为负拦截持续亏损派息股；
    - 按 y_earned = min(y, cap_1y * EY_1Y, cap_3y * EY_3Y) 连续折算真实盈利覆盖，
      避免 PR_3Y=103% 等微超 100% 的优质现金牛被二值悬崖误杀。
    """
    if not (req_pos_deps or earn_cap_1y is not None or earn_cap_3y is not None):
        return True, y
    if fy is None or px_c <= 0:
        return False, 0.0
    sp_d, sp_cum = ctx["split_tl"][code]
    si = bisect.bisect_right(sp_d, day) - 1
    s_now = sp_cum[si] if si >= 0 else 1.0
    ad, ay, ae = ctx["ann_eps_tl"][code]
    ka = bisect.bisect_left(ad, day)
    eps0 = {}
    for idx in range(ka):
        eps0[ay[idx]] = ae[idx]
    y_eff = y
    if fy in eps0:
        if eps0[fy] <= 0:
            return False, 0.0
        if earn_cap_1y is not None:
            ey1 = (eps0[fy] / s_now) / px_c * 100.0
            y_eff = min(y_eff, float(earn_cap_1y) * ey1)
    if earn_cap_3y is not None:
        yrs_p = [yr for yr in (fy - 2, fy - 1, fy) if yr in eps0]
        if len(yrs_p) >= 2:
            e_avg0 = sum(eps0[yr] for yr in yrs_p) / len(yrs_p)
            if e_avg0 <= 0:
                return False, 0.0
            ey3 = (e_avg0 / s_now) / px_c * 100.0
            y_eff = min(y_eff, float(earn_cap_3y) * ey3)
    return True, y_eff


def _waterfill_targets(tradable, raw_w, avail, total, stock_cap, ind_cap, info, ind_frozen):
    """精确盒式约束 + 一级行业组约束单纯形注水投影。

    在单股 <= total * stock_cap、同行业含冻结仓 <= total * ind_cap 约束下，
    按 raw_w 比例将 avail 满额分配并把截断溢额迭代重分配给未封顶持仓，
    彻底消除 D8 单次截断产生的死现金漏损。
    """
    s_cap_mv = total * stock_cap
    i_cap_mv = {
        ic: max(0.0, total * ind_cap - ind_frozen.get(ic, 0.0))
        for ic in {info[c]["ind1"] for c in tradable}
    }
    alloc = {c: 0.0 for c in tradable}
    ind_used = {ic: 0.0 for ic in i_cap_mv}
    rem = avail
    active = [c for c in tradable if raw_w.get(c, 0.0) > 0]
    for _ in range(16):
        if rem <= 1e-7 or not active:
            break
        sw = sum(raw_w[c] for c in active)
        if sw <= 1e-12:
            break
        prop = {c: rem * (raw_w[c] / sw) for c in active}
        s_hit = [c for c in active if prop[c] >= (s_cap_mv - alloc[c]) - 1e-7]
        if s_hit:
            by_ind_hit = {}
            for c in s_hit:
                by_ind_hit.setdefault(info[c]["ind1"], []).append(c)
            added = 0.0
            locked = set()
            for ic, cs in by_ind_hit.items():
                ic_room = max(0.0, i_cap_mv[ic] - ind_used[ic])
                want = sum(max(0.0, s_cap_mv - alloc[c]) for c in cs)
                sc = min(1.0, ic_room / want) if want > 1e-12 else 0.0
                for c in cs:
                    add_c = max(0.0, s_cap_mv - alloc[c]) * sc
                    alloc[c] += add_c
                    ind_used[ic] += add_c
                    added += add_c
                    locked.add(c)
            rem = max(0.0, rem - added)
            active = [
                c for c in active
                if c not in locked and (i_cap_mv[info[c]["ind1"]] - ind_used[info[c]["ind1"]]) > 1e-7
            ]
            continue
        by_ind = {}
        for c in active:
            by_ind.setdefault(info[c]["ind1"], []).append(c)
        i_hit = [
            ic for ic, cs in by_ind.items()
            if sum(prop[c] for c in cs) >= (i_cap_mv[ic] - ind_used[ic]) - 1e-7
        ]
        if i_hit:
            added = 0.0
            locked_ic = set(i_hit)
            for ic in i_hit:
                cs = by_ind[ic]
                ic_room = max(0.0, i_cap_mv[ic] - ind_used[ic])
                ic_sw = sum(raw_w[c] for c in cs)
                for c in cs:
                    add_c = min(
                        ic_room * (raw_w[c] / ic_sw) if ic_sw > 0 else 0.0,
                        max(0.0, s_cap_mv - alloc[c]),
                    )
                    alloc[c] += add_c
                    ind_used[ic] += add_c
                    added += add_c
            rem = max(0.0, rem - added)
            active = [c for c in active if info[c]["ind1"] not in locked_ic]
            continue
        for c in active:
            ic = info[c]["ind1"]
            alloc[c] += prop[c]
            ind_used[ic] += prop[c]
        rem = 0.0
        break
    return alloc


def _rank_score(y, y_sust, v, p):
    vf = max(p["vol_floor"], v if v else 0.45)
    mode = p.get("rank_mode", "yield_vol")
    if mode == "yield":
        return y
    if mode == "yield_sqrt_vol":
        return y / math.sqrt(vf)
    if mode == "ysust_sqrt_downvol":
        return y_sust / math.sqrt(vf)
    if mode == "earned_yield_vol":
        return y_sust / vf
    return y / vf


def simulate(prices, divs, fin, stocks, params=None, debt=None, st_events=None,
             amounts=None, _ctx=None):
    """按 D8 基线或 D9 最佳实践规则跑通全市场自动量化组合（含 Point-in-Time ST 历史纳入）。"""
    p = dict(DEFAULTS)
    p.update(params or {})

    ctx_key = (int(p["entry_ma_days"]), int(p["vol_window"]), float(p["qtr_sell"]), bool(p["use_deduct"]))
    if _ctx is not None and _ctx.get("key") == ctx_key:
        ctx = _ctx
    else:
        if not stocks:
            return None
        ctx = _prepare_market_ctx(
            prices, divs, fin, stocks, debt=debt, st_events=st_events,
            amounts=amounts, ma_days=ctx_key[0], vol_window=ctx_key[1],
            qtr_sell=ctx_key[2], use_deduct=ctx_key[3],
        )

    codes = ctx["codes"]
    if not codes:
        return None
    dates = ctx["dates"]
    if len(dates) < 2:
        return None

    info = ctx["info"]
    delisted_set = ctx["delisted_set"]
    last_trade_day = ctx["last_trade_day"]
    vis_tl = ctx["vis_tl"]
    q_tl = ctx["q_tl"]
    debt_tl = ctx["debt_tl"]
    st_tl = ctx["st_tl"]
    div_memo = ctx["div_memo"]
    ma_ok = ctx["ma_ok"]
    vol_map = ctx["down_vol_map"] if p.get("use_downside_vol") else ctx["vol_map"]
    raw_vol_map = ctx["vol_map"]
    down_vol_map = ctx["down_vol_map"]
    zero_ret_map = ctx["zero_ret_map"]
    vol_span_map = ctx["vol_span_map"]
    adv20_map = ctx["adv20_map"]
    ex_by_date = ctx["ex_by_date"]
    px_by_date = ctx["px_by_date"]

    use_bp_fund = bool(
        p.get("require_pos_ann_deps")
        or p.get("earn_cap_1y") is not None
        or p.get("earn_cap_3y") is not None
        or p.get("max_payout_1y") is not None
        or p.get("max_payout_3y") is not None
        or float(p.get("smooth_3y_weight") or 0.0) > 0.0
        or float(p.get("min_sust_yield") or 0.0) > 0.0
        or float(p.get("min_div_retention") or 0.0) > 0.0
    )
    w3 = float(p.get("smooth_3y_weight") or 0.0)
    use_wf = bool(p.get("waterfill_rebal"))
    slot_budget = float(p["slot_budget"]) if p.get("slot_budget") is not None else (1.0 / float(p["slots"]))
    earn_cap_1y = p.get("earn_cap_1y")
    earn_cap_3y = p.get("earn_cap_3y")
    is_bp = (p.get("rank_mode") in ("earned_yield_vol", "ysust_sqrt_downvol"))
    buy_reason = "D9达标（盈利覆盖股息/注水低波/流动性达标）" if is_bp else "D8达标（TR>=MA60/低杠杆/高Yield/Vol）"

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

    next_day_exec = bool(p.get("next_day_exec", True))
    slip = float(p.get("slippage", 0.0))
    pending_sells = {}       # {code: (reason, sig_yield)}
    pending_buys = []        # [(code, sig_yield)]
    pending_rebal = False

    def _is_limit_down(code, cur_p, prev_p, day=None):
        if not prev_p or prev_p <= 0:
            return False
        st_flag = _is_st_on(st_tl[code], day) if day else False
        lim = _board_limit(code, is_st=st_flag)
        guard = (lim - 0.008) if st_flag and lim < 0.1 else (lim - 0.015)
        return (cur_p / prev_p - 1.0) <= -guard

    def _is_limit_up(code, cur_p, prev_p, day=None):
        if not prev_p or prev_p <= 0:
            return False
        st_flag = _is_st_on(st_tl[code], day) if day else False
        lim = _board_limit(code, is_st=st_flag)
        guard = (lim - 0.008) if st_flag and lim < 0.1 else (lim - 0.015)
        return (cur_p / prev_p - 1.0) >= guard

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

    def _exec_rebal(d, px, prev_px_map, total):
        nonlocal cash, rebal_count
        tradable = [c for c in shares if c in px]
        if not tradable:
            return
        if use_wf:
            target_invest = total * min(1.0, len(shares) * slot_budget)
        else:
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
        if use_wf:
            tgt_mv = _waterfill_targets(
                tradable, raw_w, avail, total, p["stock_cap"], p["industry_cap"], info, ind_frozen)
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
        band_mv = total * p["rebal_band"]
        q_trims, q_adds = [], []
        for c in tradable:
            if next_day_exec and _is_limit_down(c, px[c], prev_px_map.get(c), d):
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
        target = min(total * slot_budget, total * p["stock_cap"]) if use_wf else total * p["stock_cap"]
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
            "reason": buy_reason,
        })
        return True

    max_zr = p.get("max_zero_ret_ratio")
    max_span = p.get("max_vol_span_days")
    min_adv = p.get("min_adv20_wan")
    excl_bse = bool(p.get("exclude_bse"))
    req_pos_deps = bool(p.get("require_pos_ann_deps"))
    max_pr1 = p.get("max_payout_1y")
    max_pr3 = p.get("max_payout_3y")
    min_ret = float(p.get("min_div_retention") or 0.0)
    min_ys = float(p.get("min_sust_yield") or 0.0)

    def _passes_bp_liq(code, day):
        if excl_bse and info[code]["is_bse"]:
            return False
        if max_zr is not None:
            zr = zero_ret_map.get(code, {}).get(day)
            if zr is None or zr > max_zr:
                return False
        if max_span is not None:
            sp_days = vol_span_map.get(code, {}).get(day)
            if sp_days is not None and sp_days > max_span:
                return False
        if min_adv is not None:
            adv = adv20_map.get(code, {}).get(day)
            if adv is not None and adv < min_adv:
                return False
        return True

    def _eval_bp_gate(code, day, px_c, y, fy):
        if not use_bp_fund:
            return True, y
        y_sust = y
        if earn_cap_1y is not None or earn_cap_3y is not None:
            ok_e, y_earned = _eval_earned_yield(
                code, day, px_c, y, fy, ctx,
                earn_cap_1y=earn_cap_1y, earn_cap_3y=earn_cap_3y, req_pos_deps=req_pos_deps,
            )
            if not ok_e or y_earned < p["buy_yield"]:
                return False, y_earned
            y_sust = y_earned
        if (max_pr1 is not None or max_pr3 is not None or w3 > 0
                or min_ret > 0 or min_ys > 0
                or (req_pos_deps and earn_cap_1y is None and earn_cap_3y is None)):
            y_now_adj, y_3y, pr_1y, pr_3y, ann_loss, ret_ratio = _eval_bp_fundamentals(
                code, day, px_c, fy, ctx)
            if w3 > 0:
                y_sust = min(y_now_adj, (1.0 - w3) * y_now_adj + w3 * y_3y)
            if req_pos_deps and ann_loss:
                return False, y_sust
            if max_pr1 is not None and pr_1y is not None and (pr_1y < 0 or pr_1y > max_pr1):
                return False, y_sust
            if max_pr3 is not None and pr_3y is not None and (pr_3y < 0 or pr_3y > max_pr3):
                return False, y_sust
            if min_ret > 0 and ret_ratio is not None and ret_ratio < min_ret:
                return False, y_sust
            if min_ys > 0 and y_sust < min_ys:
                return False, y_sust
        return True, y_sust

    for d in dates:
        prev_px_map = dict(last_px)
        px = px_by_date.get(d, {})
        if px:
            last_px.update(px)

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
                _exec_rebal(d, px, prev_px_map, cur_total_pre)
                pending_rebal = False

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

        # 盘后信号判定
        cur_q = d[:4] + "-" + str((int(d[5:7]) - 1) // 3)
        if p["rebal_qtr"] and started and cur_q != last_q and len(shares) >= 5:
            last_q = cur_q
            if next_day_exec:
                pending_rebal = True
            else:
                _exec_rebal(d, px, prev_px_map, total)

        sold_today = False
        # 退市股在最后交易日强制结算清仓，避免已退市标的永久占用槽位与僵尸估值；
        # 若最后交易日跌停封死无法正常成交，按 50% 折价保守强平（模拟老三板流动折损，杜绝乐观偏差）
        for code in list(shares):
            if code in delisted_set and d == last_trade_day.get(code) and code in px:
                y_del, _, _, _ = _eval_div_state(vis_tl[code], d, px[code],
                                                 p["max_yield"], p["spike_ratio"],
                                                 _memo=div_memo.get(code))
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
                                         p["max_yield"], p["spike_ratio"],
                                         _memo=div_memo.get(code))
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
        for code in px:
            if code in shares:
                continue
            if ma_days > 0 and not ma_ok.get(code, {}).get(d, False):
                continue
            if not _passes_bp_liq(code, d):
                continue
            if _is_st_on(st_tl[code], d):
                continue
            if code in delisted_set and d >= last_trade_day.get(code, ""):
                continue
            qbad, _ = _qtr_state(q_tl[code], d)
            if qbad:
                continue
            ind1 = info[code]["ind1"]
            if p["max_debt"] is not None and ind1 != "金融":
                dar = _debt_at(debt_tl[code], d)
                if dar is not None and dar > p["max_debt"]:
                    continue
            y, yrs, unsust, fy = _eval_div_state(
                vis_tl[code], d, px[code], p["max_yield"], p["spike_ratio"],
                _memo=div_memo.get(code))
            if yrs < p["min_years"] or unsust or y < p["buy_yield"]:
                continue
            ok_bp, y_sust = _eval_bp_gate(code, d, px[code], y, fy)
            if not ok_bp:
                continue
            v = vol_map.get(code, {}).get(d)
            score = _rank_score(y, y_sust, v, p)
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
            vis_tl[code], end_day, p_now, p["max_yield"], p["spike_ratio"],
            _memo=div_memo.get(code))
        _, qyoy = _qtr_state(q_tl[code], end_day)
        dar = _debt_at(debt_tl[code], end_day)
        v_now = raw_vol_map.get(code, {}).get(end_day)
        dv_now = down_vol_map.get(code, {}).get(end_day)
        zr_now = zero_ret_map.get(code, {}).get(end_day)
        sp_now = vol_span_map.get(code, {}).get(end_day)
        adv_now = adv20_map.get(code, {}).get(end_day)
        y_now_adj, y_3y, pr_1y, pr_3y, _, _ = _eval_bp_fundamentals(code, end_day, p_now, fy, ctx)
        ok_ey, y_earned = _eval_earned_yield(
            code, end_day, p_now, yld, fy, ctx,
            earn_cap_1y=(earn_cap_1y if earn_cap_1y is not None else 1.20),
            earn_cap_3y=(earn_cap_3y if earn_cap_3y is not None else 1.00),
            req_pos_deps=True,
        )
        y_earned_disp = y_earned if ok_ey else 0.0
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
            "yield": round(yld, 2), "sust_yield": round(y_earned_disp, 2),
            "earned_yield": round(y_earned_disp, 2),
            "div_years": yrs,
            "qtr_yoy": round(qyoy, 1) if qyoy is not None else None,
            "debt_ratio": round(dar, 1) if dar is not None else None,
            "vol": round(v_now * 100.0, 1) if v_now is not None else None,
            "down_vol": round(dv_now * 100.0, 1) if dv_now is not None else None,
            "payout_1y": round(pr_1y, 1) if pr_1y is not None else None,
            "payout_3y": round(pr_3y, 1) if pr_3y is not None else None,
            "zero_ret_pct": round(zr_now * 100.0, 1) if zr_now is not None else None,
            "vol_span_days": int(sp_now) if sp_now is not None else None,
            "adv20_wan": round(adv_now, 0) if adv_now is not None else None,
            "fy": fy, "status": status,
        })
    holdings.sort(key=lambda x: (-x["weight"], -x["yield"]))
    industry_exposure = sorted(
        [{"industry": k, "weight": round(v[0], 2), "count": v[1]}
         for k, v in ind_map.items()],
        key=lambda x: -x["weight"],
    )

    # 全市场实时候补池（最新交易日满足当前参数全部准入条件的非持仓标的）
    wl_all = []
    ma_days = int(p["entry_ma_days"])
    for code in codes:
        if code in shares:
            continue
        if ma_days > 0 and not ma_ok.get(code, {}).get(end_day, False):
            continue
        if not _passes_bp_liq(code, end_day):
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
            vis_tl[code], end_day, p_now, p["max_yield"], p["spike_ratio"],
            _memo=div_memo.get(code))
        if yrs < p["min_years"] or unsust or yld < p["buy_yield"]:
            continue
        ok_bp, y_sust_gate = _eval_bp_gate(code, end_day, p_now, yld, fy)
        if not ok_bp:
            continue
        v_score = vol_map.get(code, {}).get(end_day)
        v_now = raw_vol_map.get(code, {}).get(end_day)
        dv_now = down_vol_map.get(code, {}).get(end_day)
        zr_now = zero_ret_map.get(code, {}).get(end_day)
        sp_now = vol_span_map.get(code, {}).get(end_day)
        adv_now = adv20_map.get(code, {}).get(end_day)
        y_now_adj, y_3y, pr_1y, pr_3y, _, _ = _eval_bp_fundamentals(code, end_day, p_now, fy, ctx)
        ok_ey, y_earned = _eval_earned_yield(
            code, end_day, p_now, yld, fy, ctx,
            earn_cap_1y=(earn_cap_1y if earn_cap_1y is not None else 1.20),
            earn_cap_3y=(earn_cap_3y if earn_cap_3y is not None else 1.00),
            req_pos_deps=True,
        )
        y_earned_disp = y_earned if ok_ey else 0.0
        score = _rank_score(yld, y_sust_gate, v_score, p)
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
            "sust_yield": round(y_earned_disp, 2),
            "earned_yield": round(y_earned_disp, 2),
            "div_years": yrs, "qtr_yoy": round(qyoy, 1) if qyoy is not None else None,
            "debt_ratio": round(dar, 1) if dar is not None else None,
            "vol": round(v_now * 100.0, 1) if v_now is not None else None,
            "down_vol": round(dv_now * 100.0, 1) if dv_now is not None else None,
            "payout_1y": round(pr_1y, 1) if pr_1y is not None else None,
            "payout_3y": round(pr_3y, 1) if pr_3y is not None else None,
            "zero_ret_pct": round(zr_now * 100.0, 1) if zr_now is not None else None,
            "vol_span_days": int(sp_now) if sp_now is not None else None,
            "adv20_wan": round(adv_now, 0) if adv_now is not None else None,
            "score": round(score, 2), "fy": fy, "eligible": elig,
        })
    wl_all.sort(key=lambda x: (-x["score"], -x["yield"], x["code"]))

    stats = nav_stats(values_out, dates_out)
    price_stats = nav_stats(price_values_out, dates_out)
    total_w = sum(h["weight"] for h in holdings) or 1.0
    avg_yield = sum(h["weight"] * h["yield"] for h in holdings) / total_w if holdings else 0.0
    avg_years = sum(h["div_years"] for h in holdings) / len(holdings) if holdings else 0.0
    pr3_vals = [h["payout_3y"] for h in holdings if h.get("payout_3y") is not None and h["payout_3y"] > 0]
    adv_vals = [h["adv20_wan"] for h in holdings if h.get("adv20_wan") is not None]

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
            "avg_payout_3y": round(sum(pr3_vals) / len(pr3_vals), 1) if pr3_vals else None,
            "avg_adv20_wan": round(sum(adv_vals) / len(adv_vals), 0) if adv_vals else None,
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


def _align_nav(target_dates, src_dates, src_vals, base=100.0):
    """把对比策略净值严格按交易日对齐到基准日期轴（早于起算日填 base，缺失日沿用前值）。"""
    if not target_dates:
        return []
    if not src_dates or not src_vals:
        return [base] * len(target_dates)
    m = dict(zip(src_dates, src_vals))
    first_d = src_dates[0]
    out = []
    last_v = base
    for d in target_dates:
        if d < first_d:
            out.append(base)
        else:
            v = m.get(d)
            if v is not None:
                last_v = v
            out.append(last_v)
    return out


def _slice_nav_stats(dates_s, vals_s, start_from="2016-01-01", end_to="9999-99-99"):
    """计算指定起止日区间的收益与风险指标（零前视）。"""
    if not dates_s or not vals_s:
        return {}
    sub_d, sub_v = [], []
    for d, v in zip(dates_s, vals_s):
        if start_from <= d <= end_to:
            sub_d.append(d)
            sub_v.append(v)
    if len(sub_d) < 2:
        return {}
    return nav_stats(sub_v, sub_d)


def _stat_diff(a, b):
    """计算策略 a 相对策略 b 的关键指标差值。"""
    if not a or not b:
        return {}
    return {
        "ret_diff": round((a.get("ret") or 0.0) - (b.get("ret") or 0.0), 2),
        "ann_diff": round((a.get("ann") or 0.0) - (b.get("ann") or 0.0), 2),
        "mdd_diff": round((a.get("mdd") or 0.0) - (b.get("mdd") or 0.0), 2),
        "sharpe_diff": round((a.get("sharpe") or 0.0) - (b.get("sharpe") or 0.0), 3),
        "calmar_diff": round((a.get("calmar") or 0.0) - (b.get("calmar") or 0.0), 3),
    }


def _d9_filter_reason(item):
    """给出 D8 上榜股未被 D9 v2 最佳实践纳入的精确客观原因。"""
    pr1 = item.get("payout_1y")
    pr3 = item.get("payout_3y")
    if pr1 is not None and pr1 < 0:
        return "单年扣非亏损"
    if pr3 is not None and pr3 < 0:
        return "3Y扣非亏损"
    ey = item.get("earned_yield")
    if ey is not None and ey < 4.0:
        return "盈利覆盖股息<4.0%(分红率过高)"
    adv = item.get("adv20_wan")
    if adv is not None and adv < 2500.0:
        return "20日均成交额<2500万"
    sp = item.get("vol_span_days")
    if sp is not None and sp > 260:
        return "长期停牌跨度>260日"
    return "盈利覆盖股息/Vol120排序优胜替换"


def _build_reality_gate_and_diff(d8_out, bp_out, py_out, has_amounts, bpy_out=None):
    """汇总红蓝对抗现实闸门抽检、全周期/双十年多线消融与 D8/D9 v2 持仓差异。"""
    d8_full = d8_out.get("stats") or {}
    bp_full = bp_out.get("stats") or {}
    py_full = py_out.get("stats") or {} if py_out else {}

    d8_06_15 = _slice_nav_stats(d8_out.get("dates"), d8_out.get("values"), "2006-01-01", "2015-12-31")
    bp_06_15 = _slice_nav_stats(bp_out.get("dates"), bp_out.get("values"), "2006-01-01", "2015-12-31")
    bpy_06_15 = _slice_nav_stats(bpy_out.get("dates"), bpy_out.get("values"), "2006-01-01", "2015-12-31") if bpy_out else {}
    py_06_15 = _slice_nav_stats(py_out.get("dates"), py_out.get("values"), "2006-01-01", "2015-12-31") if py_out else {}

    d8_10y = _slice_nav_stats(d8_out.get("dates"), d8_out.get("values"), "2016-01-01")
    bp_10y = _slice_nav_stats(bp_out.get("dates"), bp_out.get("values"), "2016-01-01")
    bpy_10y = _slice_nav_stats(bpy_out.get("dates"), bpy_out.get("values"), "2016-01-01") if bpy_out else {}
    py_10y = _slice_nav_stats(py_out.get("dates"), py_out.get("values"), "2016-01-01") if py_out else {}

    flagged_items = []
    audit_pool = [("持仓", h) for h in (d8_out.get("holdings") or [])] + [
        ("候补", w) for w in (d8_out.get("watchlist") or [])
    ]
    for pool_lbl, it in audit_pool:
        reasons = []
        code = str(it.get("code") or "")
        pr1 = it.get("payout_1y")
        pr3 = it.get("payout_3y")
        ey = it.get("earned_yield")
        zr = it.get("zero_ret_pct")
        sp = it.get("vol_span_days")
        adv = it.get("adv20_wan")
        if pr1 is not None and pr1 < 0:
            reasons.append("单年扣非亏损")
        elif pr1 is not None and pr1 > 120.0:
            reasons.append("单年分红率{:.0f}%".format(pr1))
        if pr3 is not None and pr3 < 0:
            reasons.append("3Y扣非亏损")
        elif pr3 is not None and pr3 > 100.0:
            reasons.append("3Y分红率{:.0f}%".format(pr3))
        if ey is not None and ey < 4.0:
            reasons.append("盈利覆盖股息{:.2f}%<4%".format(ey))
        if sp is not None and sp > 260:
            reasons.append("停牌跨度{}日".format(int(sp)))
        if adv is not None and adv < 2000.0:
            reasons.append("ADV20仅{:.0f}万".format(adv))
        if reasons:
            flagged_items.append({
                "code": code,
                "name": it.get("name", ""),
                "pool": pool_lbl,
                "yield": it.get("yield"),
                "earned_yield": ey,
                "payout_1y": pr1,
                "payout_3y": pr3,
                "adv20_wan": adv,
                "vol_span_days": sp,
                "zero_ret_pct": zr,
                "reasons": reasons,
            })

    d8_vs_py_calmar_10y = (
        round((d8_10y.get("calmar") or 0.0) - (py_10y.get("calmar") or 0.0), 3)
        if d8_10y and py_10y else None
    )
    gate1_triggered = len(flagged_items) >= 3
    gate2_weak = (d8_vs_py_calmar_10y is not None and d8_vs_py_calmar_10y < 0.05)

    d8_map = {h["code"]: h for h in (d8_out.get("holdings") or [])}
    bp_map = {h["code"]: h for h in (bp_out.get("holdings") or [])}
    consensus_codes = sorted(set(d8_map) & set(bp_map))
    removed_from_d8 = [
        {
            "code": c,
            "name": d8_map[c].get("name", ""),
            "industry": d8_map[c].get("industry", ""),
            "yield": d8_map[c].get("yield"),
            "earned_yield": d8_map[c].get("earned_yield"),
            "payout_3y": d8_map[c].get("payout_3y"),
            "reason": _d9_filter_reason(d8_map[c]),
        }
        for c in sorted(set(d8_map) - set(bp_map))
    ]
    added_in_d9 = [
        {
            "code": c,
            "name": bp_map[c].get("name", ""),
            "industry": bp_map[c].get("industry", ""),
            "yield": bp_map[c].get("yield"),
            "sust_yield": bp_map[c].get("sust_yield"),
            "earned_yield": bp_map[c].get("earned_yield"),
            "payout_3y": bp_map[c].get("payout_3y"),
        }
        for c in sorted(set(bp_map) - set(d8_map))
    ]

    return {
        "has_amounts": bool(has_amounts),
        "liquidity_mode": "双层（全板块 · 停牌跨度<=260日 + ADV20>=2500万）" if has_amounts
        else "第一层（全板块 · 停牌跨度<=260日；日更后自动点亮ADV20>=2500万）",
        "pool_checked": len(audit_pool),
        "flagged_count": len(flagged_items),
        "flagged_items": flagged_items,
        "gate1_trap_triggered": gate1_triggered,
        "calmar_diff_d8_vs_py_10y": d8_vs_py_calmar_10y,
        "gate2_d8_calmar_weak": gate2_weak,
        "d9_vs_d8_full": _stat_diff(bp_full, d8_full),
        "d9_vs_d8_06_15": _stat_diff(bp_06_15, d8_06_15),
        "d9_vs_d8_10y": _stat_diff(bp_10y, d8_10y),
        "d8_06_15": d8_06_15,
        "bp_06_15": bp_06_15,
        "bpy_06_15": bpy_06_15,
        "py_06_15": py_06_15,
        "d8_10y": d8_10y,
        "bp_10y": bp_10y,
        "bpy_10y": bpy_10y,
        "py_10y": py_10y,
        "consensus_codes": consensus_codes,
        "removed_from_d8": removed_from_d8,
        "added_in_d9": added_in_d9,
    }


def _compute_uncached(force=False, params=None, allow_network=False):
    """事实源失效或数据陈旧时返回 None，由上层 fail-closed。

    默认 allow_network=False：绝不在 Web 请求路径内同步执行 300s+ 全量联网重建，
    杜绝占住 Singleflight 锁导致 /dividend、/regime 与健康探针级联超时。
    若开启环境变量 PORTFOLIO_BG_DIVIDEND_REFRESH=1（由 server.py 启动时设置），
    遇到陈旧缓存会非阻塞拉起后台刷新线程并立即返回 None。
    """
    data = dd.load_data(force=force, allow_network=allow_network)
    if data.get("stale"):
        if (not allow_network) and os.environ.get("PORTFOLIO_BG_DIVIDEND_REFRESH") == "1":
            dd.trigger_async_refresh(reason="stale_request")
        return None
    uni = dd.load_universe()
    if not all(data.get("fin", {}).get(s["code"]) for s in uni["stocks"]):
        return None
    st_events = dd.load_st_events()
    amounts = data.get("amounts")
    if params is not None:
        out = simulate(data["prices"], data["divs"], data.get("fin", {}),
                       uni["stocks"], params, debt=data.get("debt", {}),
                       st_events=st_events, amounts=amounts)
    else:
        ctx = _prepare_market_ctx(
            data["prices"], data["divs"], data.get("fin", {}), uni["stocks"],
            debt=data.get("debt", {}), st_events=st_events, amounts=amounts,
        )
        out = simulate(data["prices"], data["divs"], data.get("fin", {}),
                       uni["stocks"], None, debt=data.get("debt", {}),
                       st_events=st_events, amounts=amounts, _ctx=ctx)
        if not out:
            return None
        bp = simulate(data["prices"], data["divs"], data.get("fin", {}),
                      uni["stocks"], BEST_PRACTICE_PARAMS, debt=data.get("debt", {}),
                      st_events=st_events, amounts=amounts, _ctx=ctx)
        bpy = simulate(data["prices"], data["divs"], data.get("fin", {}),
                       uni["stocks"], BEST_PRACTICE_YIELD_PARAMS, debt=data.get("debt", {}),
                       st_events=st_events, amounts=amounts, _ctx=ctx)
        py = simulate(data["prices"], data["divs"], data.get("fin", {}),
                      uni["stocks"], {"rank_mode": "yield"}, debt=data.get("debt", {}),
                      st_events=st_events, amounts=amounts, _ctx=ctx)
        if bp:
            aligned_bp_v = _align_nav(out["dates"], bp["dates"], bp["values"], 100.0)
            aligned_bp_p = _align_nav(out["dates"], bp["dates"], bp["price_values"], 100.0)
            aligned_bpy_v = _align_nav(out["dates"], bpy["dates"], bpy["values"], 100.0) if bpy else []
            aligned_py_v = _align_nav(out["dates"], py["dates"], py["values"], 100.0) if py else []
            rg = _build_reality_gate_and_diff(out, bp, py, ctx.get("has_amounts"), bpy_out=bpy)
            out["best_practice"] = {
                "name": "D9 v2 最佳实践版（盈利覆盖股息 · 注水低波再平衡 · 全板块流动性）",
                "params": dict(BEST_PRACTICE_PARAMS),
                "start": bp["start"],
                "end": bp["end"],
                "values": aligned_bp_v,
                "price_values": aligned_bp_p,
                "bp_yield_values": aligned_bpy_v,
                "pure_yield_values": aligned_py_v,
                "stats": bp["stats"],
                "price_stats": bp["price_stats"],
                "bp_yield_stats": bpy["stats"] if bpy else {},
                "bp_yield_trade_count": bpy["trade_count"] if bpy else 0,
                "bp_yield_summary": bpy["summary"] if bpy else {},
                "pure_yield_stats": py["stats"] if py else {},
                "pure_yield_trade_count": py["trade_count"] if py else 0,
                "pure_yield_summary": py["summary"] if py else {},
                "div_cagr_contrib": bp["div_cagr_contrib"],
                "summary": bp["summary"],
                "trade_count": bp["trade_count"],
                "holdings": bp["holdings"],
                "industry_exposure": bp["industry_exposure"],
                "watchlist": bp["watchlist"],
                "reality_gate": rg,
            }
    if not out:
        return None
    out["source"] = uni["source"]
    out["spec_url"] = SPEC_URL
    out["strategy"] = "A 股红利低波质量增强策略（D8）"
    out["universe_note"] = uni["note"]
    out["survivorship_audit"] = survivorship_audit(uni, st_events=st_events)
    out["price_end"] = data.get("price_end", "")
    out["market_scan"] = bool(data.get("market_scan"))
    out["candidate_total"] = uni.get("candidate_total", len(uni["stocks"]))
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
.dv-card.bp{border-top:2.5px solid var(--under)}
.dv-card h3{margin:0 0 12px;padding-bottom:10px;border-bottom:1px solid var(--line);font-size:var(--text-heading);font-weight:680;letter-spacing:-.015em;color:var(--ink);display:flex;align-items:center;justify-content:space-between;gap:9px;flex-wrap:wrap}
.dv-card h3 span.sub{font-size:11.5px;font-weight:500;color:var(--muted)}
.dv-ctrl{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;margin-bottom:10px}
.dv-legend{display:flex;gap:8px;flex-wrap:wrap;color:var(--muted);font-size:var(--text-sm);align-items:center}
.dv-legend i{display:inline-block;width:14px;height:2.5px;vertical-align:middle;margin-right:6px;background:var(--futu)}
.dv-legend i.bp{background:var(--under)}
.dv-legend i.py{background:none;border-top:2px dotted var(--flat)}
.dv-legend i.px{background:none;border-top:2px dashed var(--over)}
.dv-legend i.bpp{background:none;border-top:2px dashed var(--accent)}
.dv-legend i.dash{background:none;border-top:1.5px dotted var(--faint2)}
.dv-leg-btn{display:inline-flex;align-items:center;gap:6px;background:var(--surface);border:1px solid var(--line-strong);
border-radius:6px;padding:4px 10px;font-size:11.5px;font-weight:600;color:var(--ink);cursor:pointer;transition:opacity .16s,border-color .16s}
.dv-leg-btn:hover{border-color:var(--futu)}
.dv-leg-btn i{margin-right:0}
.dv-leg-btn.off{opacity:.36}
.dv-chart{position:relative;height:360px;background:var(--surface);border:1px solid var(--line);border-radius:7px;overflow:hidden}
.dv-chart canvas{width:100%;height:100%;display:block;touch-action:none}
.dv-tip{display:none;position:absolute;z-index:5;pointer-events:none;background:var(--glass);border:1px solid var(--line-strong);
border-top:2px solid var(--under);border-radius:8px;padding:9px 12px;font-size:var(--text-sm);color:var(--strong);line-height:1.65;box-shadow:var(--shadow-lg);min-width:210px}
.dv-hint{color:var(--faint2);font-size:var(--text-sm);margin:8px 2px 0}
.dv-gate-grid{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-bottom:12px}
.dv-gate{padding:10px 13px;border-radius:7px;border:1px solid var(--line);background:var(--surface);font-size:12px;line-height:1.55;color:var(--strong)}
.dv-gate.pass{border-left:3.5px solid var(--under);background:var(--soft-ok)}
.dv-gate.warn{border-left:3.5px solid var(--accent)}
.dv-gate.fail{border-left:3.5px solid var(--over);background:var(--soft-bad)}
.dv-gate b{color:var(--ink);display:block;margin-bottom:2px;font-weight:680}
.dv-diff-pills{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:12px}
.dv-diff-pill{font-size:11.5px;padding:3px 10px;border-radius:16px;background:var(--surface);border:1px solid var(--line);color:var(--strong)}
.dv-diff-pill.good{border-color:var(--under);color:var(--under);background:var(--soft-ok)}
.dv-diff-pill.warn{border-color:var(--accent);color:var(--accent)}
.dv-inds{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:12px}
.dv-ind{font-size:11px;padding:3px 9px;border-radius:6px;background:var(--surface);border:1px solid var(--line);color:var(--strong)}
.dv-ind b{color:var(--futu)}
.dv-card.bp .dv-ind b{color:var(--under)}
.dv-tbl-wrap{overflow-x:auto}
.dv-tbl{width:100%;border-collapse:collapse;font-size:var(--text-sm)}
.dv-tbl th{text-align:right;color:var(--muted);font-weight:600;padding:8px 9px;border-bottom:1px solid var(--line);white-space:nowrap;background:var(--surface)}
.dv-tbl th:first-child,.dv-tbl td:first-child{text-align:left}
.dv-tbl td{text-align:right;padding:8px 9px;border-bottom:1px solid var(--grid-line);color:var(--ink);white-space:nowrap}
.dv-tbl tbody tr:hover{background:var(--row-hover)}
.dv-tbl tr.hl td{background:var(--soft-ok);font-weight:620}
.dv-tbl tr:last-child td{border-bottom:0}
.dv-tbl .buy{color:var(--over);font-weight:620}.dv-tbl .sell{color:var(--under);font-weight:620}
.dv-tbl .pos{color:var(--under);font-weight:640}.dv-tbl .neg{color:var(--over);font-weight:640}
.dv-tag{display:inline-block;padding:2px 7px;border-radius:12px;font-size:10.5px;font-weight:600;background:var(--surface);color:var(--muted);border:1px solid var(--line)}
.dv-tag.ok{color:var(--under);border-color:var(--under);background:var(--soft-ok)}
.dv-tag.warn{color:var(--accent);border-color:var(--accent);background:var(--surface)}
.dv-tag.bad{color:var(--over);border-color:var(--over);background:var(--soft-bad)}
.dv-cols{display:grid;grid-template-columns:1fr 1fr;gap:16px}
.dv-method-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px;margin-top:8px}
.dv-method-box{background:var(--surface);border:1px solid var(--line);border-top:2px solid var(--under);border-radius:8px;padding:12px 14px;font-size:12px;line-height:1.65;color:var(--strong)}
.dv-method-box h4{margin:0 0 6px;font-size:13px;font-weight:700;color:var(--ink)}
.dv-formula{font:600 11.5px/1.55 var(--num);background:var(--card);border:1px solid var(--line);border-radius:6px;padding:6px 10px;margin:6px 0;color:var(--ink);overflow-x:auto}
.dv-note{font-size:var(--text-sm);color:var(--muted);line-height:1.8;margin:0;padding-left:18px}
.dv-note li{margin-bottom:4px}
.dv-note a{color:var(--futu);text-decoration:none;font-weight:550}
.dv-note a:hover{text-decoration:underline}
@media(max-width:900px){.dv-prins{grid-template-columns:repeat(2,minmax(0,1fr))}.dv-cols,.dv-gate-grid,.dv-method-grid{grid-template-columns:1fr}}
@media(max-width:600px){.dv-prins{grid-template-columns:1fr}.dv-chart{height:270px}.dv-kpis{grid-template-columns:repeat(2,minmax(0,1fr))}.dv-kpi{border-bottom:1px solid var(--line)}.dv-kpi b{font-size:18px}.dv-card{padding:14px 12px}}
"""

CHART_JS = r"""
(function () {
  var C = window.PMChart, el = document.getElementById('dvData');
  if (!C || !el || !window.CanvasRenderingContext2D) return;
  var D; try { D = JSON.parse(el.textContent); } catch (e) { return; }
  var dates = D.d || [], vals = D.v || [], pvals = D.p || [], n = dates.length;
  var bpv = D.bp_v || [], bpyv = D.bpy_v || [], bpp = D.bp_p || [], pyv = D.py_v || [];
  if (!n) return;
  var canvas = document.getElementById('dvCanvas'), tip = document.getElementById('dvTip');
  if (!canvas) return;
  var host = canvas.closest('.dv-panel') || document.documentElement;
  var view = { a: 0, b: n - 1 }, hover = -1, geom = null;
  var MINSPAN = Math.min(15, n - 1);
  var vis = { bp_v: true, bpy_v: true, v: true, py_v: true, p: true, bp_p: false };

  var legBtns = host.querySelectorAll('.dv-leg-btn[data-ser]');
  Array.prototype.forEach.call(legBtns, function (btn) {
    var k = btn.getAttribute('data-ser');
    if (vis[k] === false) btn.classList.add('off');
    btn.addEventListener('click', function () {
      var next = !vis[k];
      if (!next) {
        var onCnt = 0;
        for (var kk in vis) { if (vis[kk]) onCnt++; }
        if (onCnt <= 1) return;
      }
      vis[k] = next;
      btn.classList.toggle('off', !next);
      draw();
    });
  });

  function draw() {
    var env = C.prepCanvas(canvas); if (!env) return;
    var ctx = env.ctx, w = env.w, h = env.h;
    var padL = w < 420 ? 46 : 54, padR = 16, padT = 14, padB = 28;
    var pw = w - padL - padR, ph = h - padT - padB;
    var i0 = Math.max(0, Math.floor(view.a)), i1 = Math.min(n - 1, Math.ceil(view.b));
    var arrs = [];
    if (vis.bp_v && bpv.length === n) arrs.push(bpv);
    if (vis.bpy_v && bpyv.length === n) arrs.push(bpyv);
    if (vis.v && vals.length === n) arrs.push(vals);
    if (vis.py_v && pyv.length === n) arrs.push(pyv);
    if (vis.p && pvals.length === n) arrs.push(pvals);
    if (vis.bp_p && bpp.length === n) arrs.push(bpp);
    if (!arrs.length) arrs.push(vals);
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

    var cD9 = C.cv(host, '--under') || '#047857';
    var cBPY = C.cv(host, '--accent') || '#b45309';
    var cD8 = C.cv(host, '--futu') || '#0038d1';
    var cPY = C.cv(host, '--flat') || '#526071';
    var cPX = C.cv(host, '--over') || '#c81e1e';
    var cBPP = C.cv(host, '--faint2') || '#64748b';

    function mkPts(arr) {
      var out = [];
      for (var i = i0; i <= i1; i++) out.push({ x: X(i), y: Y(arr[i]) });
      return out;
    }

    var ptsBP = (vis.bp_v && bpv.length === n) ? mkPts(bpv) : [];
    var ptsBPY = (vis.bpy_v && bpyv.length === n) ? mkPts(bpyv) : [];
    var ptsD8 = (vis.v && vals.length === n) ? mkPts(vals) : [];
    var ptsPY = (vis.py_v && pyv.length === n) ? mkPts(pyv) : [];
    var ptsPX = (vis.p && pvals.length === n) ? mkPts(pvals) : [];
    var ptsBPP = (vis.bp_p && bpp.length === n) ? mkPts(bpp) : [];

    if (ptsBP.length) C.fillArea(ctx, ptsBP, padT + ph, padT, cD9, 0.11);
    else if (ptsD8.length) C.fillArea(ctx, ptsD8, padT + ph, padT, cD8, 0.11);

    if (ptsPX.length) C.strokePts(ctx, ptsPX, cPX, 1.5, [5, 4]);
    if (ptsBPP.length) C.strokePts(ctx, ptsBPP, cBPP, 1.5, [5, 4]);
    if (ptsPY.length) C.strokePts(ctx, ptsPY, cPY, 1.6, [2, 3]);
    if (ptsD8.length) C.strokePts(ctx, ptsD8, cD8, 2.1, null);
    if (ptsBPY.length) C.strokePts(ctx, ptsBPY, cBPY, 2.0, null);
    if (ptsBP.length) C.strokePts(ctx, ptsBP, cD9, 2.4, null);

    if (i1 === n - 1) {
      if (ptsD8.length) C.drawEndDot(ctx, host, ptsD8[ptsD8.length - 1].x, ptsD8[ptsD8.length - 1].y, cD8, 2.8);
      if (ptsBPY.length) C.drawEndDot(ctx, host, ptsBPY[ptsBPY.length - 1].x, ptsBPY[ptsBPY.length - 1].y, cBPY, 2.8);
      if (ptsBP.length) C.drawEndDot(ctx, host, ptsBP[ptsBP.length - 1].x, ptsBP[ptsBP.length - 1].y, cD9, 3.1);
    }

    if (hover >= i0 && hover <= i1) {
      var hx = X(hover);
      C.drawCrosshair(ctx, host, hx, padT, ph, dates[hover], w, h, padB, padL, padR);
      if (vis.v && vals.length === n) C.drawFocusDot(ctx, host, hx, Y(vals[hover]), cD8, 3.0);
      if (vis.bpy_v && bpyv.length === n) C.drawFocusDot(ctx, host, hx, Y(bpyv[hover]), cBPY, 3.0);
      if (vis.bp_v && bpv.length === n) C.drawFocusDot(ctx, host, hx, Y(bpv[hover]), cD9, 3.2);
      if (tip) {
        var html = '<div style="font-weight:700;color:var(--ink)">' + dates[hover] + '</div>';
        if (bpv.length === n) {
          var bv = bpv[hover], bchg = bv - 100;
          html += '<div>D9 v2 最佳实践含息 <em style="font-style:normal;font-weight:700;margin-left:8px;color:var(--under)">' +
            bv.toFixed(2) + ' (' + (bchg >= 0 ? '+' : '') + bchg.toFixed(2) + '%)</em></div>';
        }
        if (bpyv.length === n) {
          var byv = bpyv[hover], bychg = byv - 100;
          html += '<div>D9 v2 股息率排序含息 <em style="font-style:normal;font-weight:700;margin-left:8px;color:var(--accent)">' +
            byv.toFixed(2) + ' (' + (bychg >= 0 ? '+' : '') + bychg.toFixed(2) + '%)</em></div>';
        }
        var chg = vals[hover] - 100;
        html += '<div>D8 基线含息 <em style="font-style:normal;font-weight:700;margin-left:8px;color:var(--futu)">' +
          vals[hover].toFixed(2) + ' (' + (chg >= 0 ? '+' : '') + chg.toFixed(2) + '%)</em></div>';
        if (bpv.length === n) {
          var diff = bpv[hover] - vals[hover];
          html += '<div>D9 v2 相对 D8 净值差 <em style="font-style:normal;font-weight:700;margin-left:8px;color:' +
            (diff >= 0 ? 'var(--under)' : 'var(--over)') + '">' + (diff >= 0 ? '+' : '') + diff.toFixed(2) + '</em></div>';
        }
        if (pyv.length === n) {
          var yv = pyv[hover], ychg = yv - 100;
          html += '<div>纯股息率含息(D8) <em style="font-style:normal;font-weight:700;margin-left:8px;color:var(--flat)">' +
            yv.toFixed(2) + ' (' + (ychg >= 0 ? '+' : '') + ychg.toFixed(2) + '%)</em></div>';
        }
        if (pvals.length === n) {
          var pv = pvals[hover], pchg = pv - 100;
          html += '<div>D8 纯价格净值 <em style="font-style:normal;font-weight:700;margin-left:8px;color:var(--over)">' +
            pv.toFixed(2) + ' (' + (pchg >= 0 ? '+' : '') + pchg.toFixed(2) + '%)</em></div>' +
            '<div>D8 分红复利差 <em style="font-style:normal;font-weight:700;margin-left:8px">' +
            '+' + (vals[hover] - pv).toFixed(2) + '</em></div>';
        }
        tip.innerHTML = html;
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


def _fmt_payout_cell(pr):
    if pr is None:
        return "—"
    if pr < 0:
        return '<span class="dv-tag bad">亏损派息</span>'
    if pr > 100.0:
        return '<span class="dv-tag warn">{:.0f}%</span>'.format(pr)
    return "{:.1f}%".format(pr)


def _fmt_adv_cell(adv, sp_days=None):
    if adv is not None:
        if adv < 2000.0:
            return '<span class="dv-tag warn">{:.0f}万</span>'.format(adv)
        return "{:.0f}万".format(adv)
    if sp_days is not None:
        if sp_days > 260:
            return '<span class="dv-tag warn">跨度{}日</span>'.format(int(sp_days))
        return "跨度{}日".format(int(sp_days))
    return "待日更ADV20"


def _render_ablation_card(r, bp):
    if not bp:
        return ""
    rg = bp.get("reality_gate") or {}
    st_d8 = r.get("stats") or {}
    st_bp = bp.get("stats") or {}
    st_py = bp.get("pure_yield_stats") or {}
    d8_06 = rg.get("d8_06_15") or {}
    bp_06 = rg.get("bp_06_15") or {}
    bpy_06 = rg.get("bpy_06_15") or {}
    py_06 = rg.get("py_06_15") or {}
    d8_10y = rg.get("d8_10y") or {}
    bp_10y = rg.get("bp_10y") or {}
    bpy_10y = rg.get("bpy_10y") or {}
    py_10y = rg.get("py_10y") or {}
    st_bpy = bp.get("bp_yield_stats") or {}
    sm_d8 = r.get("summary") or {}
    sm_bp = bp.get("summary") or {}
    sm_bpy = bp.get("bp_yield_summary") or {}
    sm_py = bp.get("pure_yield_summary") or {}

    g1_bad = bool(rg.get("gate1_trap_triggered"))
    g1_cls = "fail" if g1_bad else "pass"
    g1_title = "证伪信号①（D8 {}只上榜股排雷）：{} · 检出 {} / {} 只".format(
        rg.get("pool_checked", 0),
        "已触发（需补盈利覆盖/流动性门禁）" if g1_bad else "未触发（风险可控）",
        rg.get("flagged_count", 0), rg.get("pool_checked", 0),
    )
    flagged = rg.get("flagged_items") or []
    if flagged:
        f_txt = "；".join(
            "{} {}（{}：{}）".format(
                _esc(x["code"]), _esc(x["name"]), _esc(x["pool"]),
                _esc("、".join(x["reasons"])),
            )
            for x in flagged[:6]
        )
        if len(flagged) > 6:
            f_txt += " 等共 {} 只".format(len(flagged))
    else:
        f_txt = "当前上榜持仓与候补股均未出现扣非分红率>120%(1Y)/>100%(3Y)、亏损派息、盈利覆盖股息<4%或长期停牌异常。"

    cdiff = rg.get("calmar_diff_d8_vs_py_10y")
    g2_bad = bool(rg.get("gate2_d8_calmar_weak"))
    g2_cls = "warn" if g2_bad else "pass"
    g2_txt = (
        "2016–今 D8 相对纯股息率 Calmar 增量 {}（阈值 +0.050）{}".format(
            _num(cdiff, 3, True),
            "：未达增量门槛，建议切换参考 D9 v2（盈利覆盖股息 + 注水低波）" if g2_bad else "：具备稳定风控增量",
        )
        if cdiff is not None else "样本不足 2016 以来近 10 年区间，暂不判定。"
    )

    def _row(name, is_hl, full, y06, y10, tr_cnt, sm_x):
        return (
            '<tr class="{}"><td>{}</td>'
            '<td>{}%</td><td>{}%</td><td>{}%</td><td>{}</td><td>{}</td>'
            '<td>{}%</td><td>{}%</td><td>{}</td><td>{}</td>'
            '<td>{}%</td><td>{}%</td><td>{}</td><td>{}</td>'
            '<td>{}</td><td>{}%</td><td>{}</td></tr>'
        ).format(
            "hl" if is_hl else "", _esc(name),
            _num(full.get("ret"), 1, True), _num(full.get("ann"), 2, True),
            _num(full.get("mdd"), 2), _num(full.get("sharpe"), 3), _num(full.get("calmar"), 3),
            _num(y06.get("ann"), 2, True) if y06 else "—",
            _num(y06.get("mdd"), 2) if y06 else "—",
            _num(y06.get("sharpe"), 3) if y06 else "—",
            _num(y06.get("calmar"), 2) if y06 else "—",
            _num(y10.get("ann"), 2, True) if y10 else "—",
            _num(y10.get("mdd"), 2) if y10 else "—",
            _num(y10.get("sharpe"), 3) if y10 else "—",
            _num(y10.get("calmar"), 2) if y10 else "—",
            tr_cnt if tr_cnt is not None else "—",
            _num(sm_x.get("avg_yield"), 2),
            (_num(sm_x.get("avg_payout_3y"), 1) + "%") if sm_x.get("avg_payout_3y") is not None else "—",
        )

    rows_html = (
        _row("D9 v2 最佳实践版（推荐对比）", True, st_bp, bp_06, bp_10y, bp.get("trade_count"), sm_bp)
        + (_row("D9 v2 股息率排序版（第三步纯股息）", False, st_bpy, bpy_06, bpy_10y, bp.get("bp_yield_trade_count"), sm_bpy) if st_bpy else "")
        + _row("D8 基线版（当前线上）", False, st_d8, d8_06, d8_10y, r.get("trade_count"), sm_d8)
        + _row("纯股息率版（D8无波动惩罚）", False, st_py, py_06, py_10y, bp.get("pure_yield_trade_count"), sm_py)
    )
    return (
        '<div class="dv-card bp">'
        '<h3>红蓝对抗现实闸门与三线消融对照（全周期 vs 双十年）'
        '<span class="sub">流动性核验模式：' + _esc(rg.get("liquidity_mode", "")) + '</span></h3>'
        '<div class="dv-gate-grid">'
        '<div class="dv-gate ' + g1_cls + '"><b>' + _esc(g1_title) + '</b>' + f_txt + '</div>'
        '<div class="dv-gate ' + g2_cls + '"><b>证伪信号②（2016–今 Calmar 增量核验）</b>'
        + _esc(g2_txt) + '</div></div>'
        '<div class="dv-tbl-wrap"><table class="dv-tbl"><thead><tr>'
        '<th>策略版本</th>'
        '<th>全周期累计</th><th>全周期年化</th><th>全周期回撤</th><th>全周期夏普</th><th>全周期Calmar</th>'
        '<th>前10年(2006–2015)年化</th><th>前10年回撤</th><th>前10年夏普</th><th>前10年Calmar</th>'
        '<th>近10年(2016–今)年化</th><th>近10年回撤</th><th>近10年夏普</th><th>近10年Calmar</th>'
        '<th>交易笔数</th><th>均息率</th><th>3Y扣非分红率</th>'
        '</tr></thead><tbody>' + rows_html + '</tbody></table></div></div>'
    )


def _render_bp_holdings_card(bp):
    if not bp:
        return ""
    rg = bp.get("reality_gate") or {}
    sm_bp = bp.get("summary") or {}
    bp_p = bp.get("params") or BEST_PRACTICE_PARAMS
    cons = rg.get("consensus_codes") or []
    rem = rg.get("removed_from_d8") or []
    ind_bars = "".join(
        '<span class="dv-ind">{} <b>{:.1f}%</b>（{}只）</span>'.format(
            _esc(x["industry"]), x["weight"], x["count"])
        for x in bp.get("industry_exposure", [])
    )
    if rem:
        rem_txt = '<div class="dv-diff-pills">' + (
            '<span class="dv-diff-pill good">双版本共同核心持仓 <b>{}</b> 只</span>'.format(len(cons))
            + '<span class="dv-diff-pill warn">D9 v2 拦截或替换 D8 持仓 <b>{}</b> 只</span>'.format(len(rem))
            + "".join(
                '<span class="dv-diff-pill">{} {} · {}</span>'.format(
                    _esc(x["code"]), _esc(x["name"]), _esc(x["reason"]))
                for x in rem[:8]
            )
            + ('<span class="dv-diff-pill">等共 {} 只</span>'.format(len(rem)) if len(rem) > 8 else "")
            + '</div>'
        )
    else:
        rem_txt = (
            '<div class="dv-diff-pills">'
            '<span class="dv-diff-pill good">双版本共同核心持仓 <b>{}</b> 只 · 当前无分歧</span>'
            '</div>'
        ).format(len(cons))

    rows = []
    for h in bp.get("holdings") or []:
        st_cls = "warn" if "3%" in h["status"] else ("ok" if "高息" in h["status"] else "")
        vol_txt = _num(h.get("vol"), 1) + "%" if h.get("vol") is not None else "—"
        ey_val = h.get("earned_yield") if h.get("earned_yield") is not None else h.get("sust_yield")
        pnl_txt = _num(h.get("pnl_pct"), 1, True) + "%"
        rows.append(
            '<tr><td>{} {}</td><td>{}</td><td>{}%</td><td>{}</td>'
            '<td><b>{}%</b></td><td>{}%</td><td>{}</td><td>{}</td><td>{}</td>'
            '<td class="{}">{}</td><td><span class="dv-tag {}">{}</span></td></tr>'.format(
                _esc(h["code"]), _esc(h["name"]), _esc(h["industry"]),
                _num(h["weight"]), _num(h["price"], 2),
                _num(h["yield"]), _num(ey_val, 2),
                _fmt_payout_cell(h.get("payout_3y")),
                vol_txt,
                _fmt_adv_cell(h.get("adv20_wan"), h.get("vol_span_days")),
                "buy" if (h.get("pnl_pct") or 0) >= 0 else "sell", pnl_txt,
                st_cls, _esc(h["status"]),
            )
        )
    return (
        '<div class="dv-card bp">'
        '<h3>D9 v2 最佳实践自动组合 · 当前持仓与排雷差异'
        '<span class="sub">均息 {}% · {} 只仓位 {:.1f}% · 均连续 {} 年 · 1/Vol120 注水季调（单股&lt;={:.1f}%）</span></h3>'.format(
            _num(sm_bp.get("avg_yield")), sm_bp.get("holding_count", len(bp.get("holdings") or [])),
            sm_bp.get("invested_pct", 0.0), _num(sm_bp.get("avg_div_years"), 1),
            (bp_p.get("stock_cap") or 0.055) * 100.0)
        + rem_txt
        + '<div class="dv-inds">' + ind_bars + '</div>'
        '<div class="dv-tbl-wrap"><table class="dv-tbl"><thead><tr>'
        '<th>代码 / 名称</th><th>一级行业</th><th>权重</th><th>现价</th>'
        '<th>当期股息率</th><th>盈利覆盖股息</th><th>3Y扣非分红率</th><th>总波动率</th><th>流动性/跨度</th><th>建仓浮盈</th><th>状态</th>'
        '</tr></thead><tbody>' + "".join(rows) + '</tbody></table></div></div>'
    )


def _render_methodology_card(bp=None):
    bp_p = (bp.get("params") if bp else None) or BEST_PRACTICE_PARAMS
    c1y = float(bp_p.get("earn_cap_1y") or 1.20) * 100.0
    c3y = float(bp_p.get("earn_cap_3y") or 1.00) * 100.0
    bud = float(bp_p.get("slot_budget") or 0.04) * 100.0
    scap = float(bp_p.get("stock_cap") or 0.055) * 100.0
    icap = float(bp_p.get("industry_cap") or 0.20) * 100.0
    sp_max = int(bp_p.get("max_vol_span_days") or 260)
    adv_min = float(bp_p.get("min_adv20_wan") or 2500.0)
    byld = float(bp_p.get("buy_yield") or 4.0)
    return (
        '<div class="dv-card bp">'
        '<h3>D9 v2 最佳实践 · 科学计算方案与第一性原理优化说明'
        '<span class="sub">基于全市场 4,098 只 A 股（含北交所与 147 只退市股）Control+1 消融与双十年验证定稿</span></h3>'
        '<div class="dv-method-grid">'
        '<div class="dv-method-box"><h4>01 扩股守恒 S(t) 与连续盈利覆盖股息率（Earned Yield）</h4>'
        '采用未追溯重述的 Point-in-Time 扣非 EPS（<code>DEDUCT_BASIC_EPS</code>，跳过 2006 年及以前 <code>0.0</code> 缺失哨兵），'
        '并以累计扩股因子 <code>S(t)</code> 精确对齐跨年送转股本。摒弃易误杀优质股的二元 <code>PR_3Y&lt;=100%</code> 悬崖，改用连续截顶：'
        '<div class="dv-formula">Y_earned = min(Y_now, {c1y:.0f}% × EY_1Y, {c3y:.0f}% × EY_3Y)（EY = 扩股对齐扣非EPS / 现价）<br>'
        '准入门槛：E_0(fy) &gt; 0 且 Y_earned &gt;= {byld:.1f}% · 排序：Y_earned / max(0.15, Vol120)</div>'
        '股息率 5.36% 且 PR_3Y=103% 的稳健现金牛仍达 5.20% 平滑保留；而脉冲高分红陷阱（如 PR_1Y=227%）折算后自动拦截。</div>'
        '<div class="dv-method-box"><h4>02 单纯形注水逆波动再平衡（修复固定 4% 截断死现金漏损）</h4>'
        'D8 季度再平衡采用单次截断 <code>min(avail × w/Σw, total × 4%)</code>，未将低波股溢出的预算重分配，导致全周期平均仓位仅 60.6%。'
        'D9 v2 维持单槽基准预算 <b>{bud:.1f}%</b>，仅将截断溢额按 <code>1/Vol120</code> 迭代注水投影至未满额持仓：'
        '<div class="dv-formula">单股上限 &lt;= {scap:.1f}% · 一级行业含冻结仓 &lt;= {icap:.0f}%<br>'
        'Σ target_mv = avail（可行域内零死现金漏损）</div>'
        '仅修复注水即可把年化自 14.36% 推升至 15.14%–15.47%，再叠加 Earned Yield 将回撤压回优于 D8 水平。</div>'
        '<div class="dv-method-box"><h4>03 全量 4,098 股 Control+1 证伪记录（为何摒弃 zero_ret / DownVol / sqrt）</h4>'
        'D9 v1 曾因依赖 60 股小样本在全市场样本外劣化（2016–今 9.16% vs 11.24%）。经全量单因子消融逐项证伪：'
        '<div class="dv-formula">× zero_ret&lt;=12%（-1.90pp）：0.01元报价步长误杀农行/中行等低价大行<br>'
        '× DownVol120（-1.16pp）与 sqrt(Vol)（-0.57pp）：追逐右侧暴涨并削弱低波防雷<br>'
        '× 一刀切剔除北交所（-1.22pp）与二元 PR&lt;=100%（-1.12pp）：错杀优质现金牛</div>'
        '量化研究坚持“证伪优先”，一切在全量样本外无增量的约束全部剔除。</div>'
        '<div class="dv-method-box"><h4>04 零未来函数执行边界与跨双十年稳健性</h4>'
        '所有分红、扣非 EPS、资产负债表与 Baostock ST 状态均严格执行 <code>notice &lt; day</code> 与 T+1 成交保护。'
        '流动性门禁取消交易所前缀偏见，统一以跨板块客观指标约束：'
        '<div class="dv-formula">第一层（立即可用）：120 根 K 线自然日跨度 &lt;= {sp_max} 日（剔除长期停牌）<br>'
        '第二层（日更成交额后激活）：20 日均成交额 ADV20 &gt;= {adv_min:,.0f} 万元</div>'
        '邻域敏感性（cap=4.5%–6.0%、95/115–105/125）Calmar 全线稳居 0.864–0.924，穿越前10年与近10年双周期。</div>'
        '</div></div>'
    ).format(c1y=c1y, c3y=c3y, bud=bud, scap=scap, icap=icap, sp_max=sp_max, adv_min=adv_min, byld=byld)


def render_block(r):
    """把回测与自动量化组合渲染为独立板块；数据缺失时返回空串，由上层 fail-closed。"""
    if not r or not r.get("values"):
        return ""
    st = r["stats"]
    pst = r.get("price_stats", {})
    sm = r.get("summary", {})
    p = r["params"]
    bp = r.get("best_practice")

    prin_html = "".join(
        '<div class="dv-prin"><b>{}</b><em>{}</em><small>{}</small></div>'.format(
            _esc(t), _esc(sub), _esc(desc))
        for t, sub, desc in PRINCIPLES
    )
    spec_card = (
        '<div class="dv-spec">'
        '<div class="dv-spec-head">'
        '<div class="dv-mantra">核心纪律：持股守息，等待过激；若无过激，持股守息'
        '<span>A 股红利低波质量增强策略（D8 基线）vs D9 v2 最佳实践对照 · 60 日均线过滤 · 季度低波再平衡</span></div>'
        '</div>'
        '<div class="dv-pills">'
        '<span>买入门槛 <b>&gt;= {buy:.1f}% · TR&gt;=MA{ma}</b></span>'
        '<span>过激止盈 <b>&lt; {sell:.1f}%</b></span>'
        '<span>连续分红 <b>&gt;= {yrs} 年</b></span>'
        '<span>质量门禁 <b>扣非&gt;{qtr:.0f}% · 非金融负债&lt;={debt:.0f}%</b></span>'
        '<span>配权分散 <b>{slots} 只 · 1/Vol季调 · 行业&lt;={ic:.0f}%</b></span>'
        '<span>D8 排序 <b>Yield/Vol120 · 剔ST/僵尸/&gt;{my:.0f}%</b></span>'
        '</div>'
        '<div class="dv-prins">{prins}</div>'
        '<div class="dv-ver"><b>D8 策略要点：</b>在 4% 买入、3% 止盈基础上，叠加扣非 EPS 同比 &gt; -10%、'
        '非金融负债率 &lt;= 65%、60 日均线趋势过滤与季度低波再平衡，严控基本面踩雷与极端回撤。'
        '<b>D9 v2 最佳实践对照：</b>经全市场 4,098 股 Control+1 消融定稿，采用连续盈利覆盖股息率'
        '（<code>Y_earned</code> 1Y&lt;=120% / 3Y&lt;=100% 折算）、单纯形注水 <code>1/Vol120</code> 季调（单股&lt;=5.5%）'
        '与全板块停牌/ADV20 流动性门禁。</div>'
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
         "D8 基线 · 纯价格 " + _num(pst.get("ret"), 1, True) + "%", st.get("ret", 0) >= 0),
        ("含息年化收益", _num(st.get("ann"), 2, True) + "%",
         ("D9 v2 最佳实践 " + _num((bp.get("stats") or {}).get("ann"), 2, True) + "%")
         if bp else "含息几何年化（CAGR）", st.get("ann", 0) >= 0),
        ("分红复利贡献", _num(r.get("div_cagr_contrib"), 2, True) + "%/年",
         "纯价格年化 " + _num(pst.get("ann"), 2, True) + "%", True),
        ("最大回撤", _num(st.get("mdd"), 2) + "%",
         ("D9 v2 最佳实践 " + _num((bp.get("stats") or {}).get("mdd"), 2) + "%")
         if bp else ("年化波动 " + _num(st.get("vol"), 1) + "%"), False),
        ("夏普比率", _num(st.get("sharpe"), 3),
         ("Calmar " + _num(st.get("calmar"), 2)
          + (" · D9 v2 " + _num((bp.get("stats") or {}).get("sharpe"), 3) if bp else "")), None),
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
            '<td><b>{}%</b></td><td>{}年</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td>'
            '<td class="{}">{}</td><td><span class="dv-tag {}">{}</span></td></tr>'.format(
                _esc(h["code"]), _esc(h["name"]), _esc(h["industry"]),
                _num(h["weight"]), _num(h["price"], 2), _num(h["yield"]),
                h.get("div_years", "—"), _fmt_payout_cell(h.get("payout_3y")),
                q_txt, dar_txt, vol_txt,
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
    pl_obj = {"d": r["dates"], "v": r["values"], "p": r.get("price_values", r["values"])}
    if bp:
        pl_obj["bp_v"] = bp.get("values") or []
        pl_obj["bp_p"] = bp.get("price_values") or []
        pl_obj["py_v"] = bp.get("pure_yield_values") or []
        if bp.get("bp_yield_values"):
            pl_obj["bpy_v"] = bp.get("bp_yield_values")
    payload = json.dumps(pl_obj, ensure_ascii=False, separators=(",", ":"))

    if bp:
        bpy_btn = (
            '<button type="button" class="dv-leg-btn" data-ser="bpy_v"><i class="bpy"></i>D9 v2 股息率排序含息</button>'
            if bp.get("bp_yield_values") else ""
        )
        legend_html = (
            '<div class="dv-legend">'
            '<button type="button" class="dv-leg-btn" data-ser="bp_v"><i class="bp"></i>D9 最佳实践含息再投资净值</button>'
            + bpy_btn +
            '<button type="button" class="dv-leg-btn" data-ser="v"><i></i>D8 含息再投资净值</button>'
            '<button type="button" class="dv-leg-btn" data-ser="py_v"><i class="py"></i>纯股息率含息对照</button>'
            '<button type="button" class="dv-leg-btn" data-ser="p"><i class="px"></i>纯价格净值（D8）</button>'
            '<button type="button" class="dv-leg-btn" data-ser="bp_p"><i class="bpp"></i>纯价格净值（D9）</button>'
            '<span><i class="dash"></i>基准 100</span></div>'
        )
    else:
        legend_html = (
            '<div class="dv-legend"><span><i></i>含息再投资净值（Total Return）</span>'
            '<span><i class="px"></i>纯价格净值（不含分红再投资）</span>'
            '<span><i class="dash"></i>基准 100</span></div>'
        )

    return (
        '<div class="dv-panel">'
        '<div class="dv-kpis">' + kpi_html + '</div>'
        '<div class="dv-ctrl">'
        + legend_html +
        '<div class="pm-range" id="dvRange" role="group" aria-label="时间区间">'
        '<button type="button" data-span="1y">近1年</button>'
        '<button type="button" data-span="3y">近3年</button>'
        '<button type="button" data-span="5y">近5年</button>'
        '<button type="button" data-from="2016-01-01">近10年(2016)</button>'
        '<button type="button" data-from="2017-02-01">2017起(2.0)</button>'
        '<button type="button" data-span="all" class="on">全部</button>'
        '</div></div>'
        '<div class="dv-chart"><canvas id="dvCanvas" role="img" '
        'aria-label="股息率模式 D8 与 D9 v2 最佳实践含息及纯价格多曲线走势"></canvas>'
        '<div class="dv-tip" id="dvTip"></div></div>'
        '<div class="dv-hint">点击图例显隐曲线 · 滚轮缩放 · 双击复位 · 悬停对比 D9 v2/D9 v2股息率排序/D8/纯股息率与纯价格净值 · 区间 '
        + _esc(r["start"]) + ' 至 ' + _esc(r["end"]) + ' · D8 建仓/清仓 ' + str(r["trade_count"])
        + ' 次（季度逆波再平衡 ' + str(sm.get("rebal_count", 0)) + ' 笔）'
        + ((' · D9 v2 建仓/清仓 ' + str(bp.get("trade_count", 0)) + ' 次') if bp else '')
        + ((' · D9 v2 股息率排序 ' + str(bp.get("bp_yield_trade_count", 0)) + ' 次') if bp and bp.get("bp_yield_stats") else '')
        + '</div>'
        + _render_ablation_card(r, bp)
        + _render_bp_holdings_card(bp) +
        '<div class="dv-card"><h3>股息率自动量化组合 · 当前持仓（D8 基线版）'
        '<span class="sub">目标 {slots} 只 · 季度 1/Vol120 再平衡 · 一级行业 &lt;= {ic:.0f}% · 非金融负债 &lt;= {debt:.0f}%</span></h3>'.format(
            slots=p["slots"], ic=p["industry_cap"] * 100, debt=p["max_debt"]) +
        '<div class="dv-inds">' + ind_bars + '</div>'
        '<div class="dv-tbl-wrap"><table class="dv-tbl"><thead><tr>'
        '<th>代码 / 名称</th><th>一级行业</th><th>权重</th><th>现价</th>'
        '<th>实时股息率</th><th>连续分红</th><th>3Y扣非分红率</th><th>扣非同比</th><th>负债率</th><th>波动率</th><th>建仓浮盈</th><th>状态</th>'
        '</tr></thead><tbody>' + "".join(hold_rows) + '</tbody></table></div></div>'
        '<div class="dv-cols">'
        '<div class="dv-card"><h3>全市场合格候补池（Top 12 · 按 Yield/Vol 排序）'
        '<span class="sub">共 ' + str(sm.get("candidate_qualified", 0)) + ' 只达标 · 实时扫描</span></h3>'
        '<div class="dv-tbl-wrap"><table class="dv-tbl"><thead><tr>'
        '<th>代码 / 名称</th><th>一级行业</th><th>现价</th>'
        '<th>股息率</th><th>连续</th><th>扣非同比</th><th>负债率</th><th>替补状态</th>'
        '</tr></thead><tbody>' + "".join(wl_rows) + '</tbody></table></div></div>'
        '<div class="dv-card"><h3>最近调仓流水（近 15 笔）'
        '<span class="sub">收盘信号次日执行（含涨跌停保护与滑点）</span></h3>'
        '<div class="dv-tbl-wrap"><table class="dv-tbl"><thead><tr>'
        '<th>日期</th><th>代码 / 名称</th><th>行业</th><th>动作</th>'
        '<th>价格</th><th>股息率</th><th>触发原因</th>'
        '</tr></thead><tbody>' + trade_rows + '</tbody></table></div></div>'
        '</div>'
        + _render_methodology_card(bp) +
        '<div style="margin-top:16px">' + spec_card + '</div>'
        '<div class="dv-card"><h3>规则与口径</h3>'
        '<ul class="dv-note">' + notes + '</ul>'
        '<p class="dv-note" style="margin-top:9px">' + _esc(r.get("universe_note", "")) + '</p></div>'
        '<script type="application/json" id="dvData">' + payload + '</script>'
        '<script>' + CHART_JS + '</script>'
        '</div>'
    )
