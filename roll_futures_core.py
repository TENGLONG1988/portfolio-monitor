#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""滚 IC 贴水超额与最小保证金策略 + 四大股指期货滚期指对比引擎（单一回测内核 + 单一图表内核）。

页面结构：
1. 顶部板块（IC 全历史 2019-07-01 → 最新，不被 IM 截断）：
   - 中证 500 指数（1.0× 现货基准）
   - 滚 IC 1.0× 全额（物理 1 手 · 期限结构斜率择时 + 提前 3 自然日换月 · 不含闲置利息）
   - 最小保证金策略（50% 总本金上限 · 双速急跌/年线防线 + 动态期货水位线 · 不含闲置利息）：
     基于 2007–2026 中证 500 20 年全历史 329 个滚动入场日（18% 节假日提保 + 盘中最低价）严格二分验证，
     20 年绝对零强平底线为 42% 名义本金，实盘取 50% 稳健配置（留 8pp 黑天鹅缓冲），期货平均保证金占用约 19.5%。
2. 下方板块（四大股指期货 IC / IF / IH / IM 共同窗口 1.0× 全额同图对比）：
   - 保留全部既有口径、ID 与 13 组故障注入审计契约。
"""
import datetime
import json
import math
import os
import statistics
import sys

_BASE = os.path.dirname(os.path.abspath(__file__))
if _BASE not in sys.path:
    sys.path.insert(0, _BASE)

import futures_engine as fe
from cache_io import TTLCache, atomic_write_json, data_path, http_get_text, read_json
from metrics import RF, futures_stats

SPECS = fe.SPECS
ORDER = fe.ORDER
CASH_MODE = "notional_1x"
FEE_RATE = fe.FEE_RATE
WINDOW = fe.WINDOW
HI = fe.HI
EARLY_DAYS = fe.EARLY_DAYS
SLOPE_THRESH = fe.SLOPE_THRESH
MARGIN_RATE = 0.12

# 最小保证金策略（2007-2026 中证 500 全历史 0 强平验证参数）
MIN_CAP_RATIO = 0.50         # 稳健总本金上限（20年绝对零强平底线 42% + 8pp 缓冲）
MIN_FLOOR_20Y_PCT = 42.0     # 2007-2026 329 滚动起点二分查找零强平精确底线
MIN_MAINT_MARGIN = 0.18      # 节假日提保 18% 维持保证金校验
MIN_FLOOR_BUF = 0.13         # 动态水位线基础缓冲 13%（合计底线 31%）
MIN_K_SIGMA = 4.5            # 4.5σ 波动率放大系数
MIN_BAND_LO = 0.03           # 低水位 -3% 触发从蓄水池补保
MIN_BAND_HI = 0.05           # 高水位 +5% 触发多余利润抽回蓄水池
MIN_BUBBLE_ARM = 0.30        # 偏离 MA200 >= 30% 武装急跌防线
MIN_BUBBLE_DISARM = 0.10     # 偏离 MA200 <= 10% 解除急跌防线
SPOT_WARMUP_ANCHOR = datetime.date(2018, 1, 1)
# 最小保证金 · 估值共振版（对照曲线：吸纳永久增强左侧估值+贴水共振入场与 MA60 止盈，执行/保证金内核完全一致）
VAL_SPOT_WARMUP_ANCHOR = datetime.date(2014, 7, 1)
VAL_PCT_WIN = 1260           # 真 5 年滚动分位窗口
VAL_MA_WIN = 60              # 止盈退出 MA60
VAL_BASIS_MED_WIN = 3        # 季月贴水中位窗口
VAL_ENTER_PCT = 0.25         # 常规左侧低谷分位门槛
VAL_ENTER_BASIS_ANN = 8.0    # 季月 3 日中位贴水年化共振门槛
VAL_EXTREME_PCT = 0.10       # 极端深坑无条件兜底分位门槛
VAL_EXIT_ARM_PCT = 0.65      # 持仓满 20 日后武装止盈分位门槛
VAL_MIN_HOLD_DAYS = 20       # 最短持仓保护期
VAL_COOLDOWN_DAYS = 60       # 止盈退出后冷却期

CACHE_FILE = data_path(".roll_futures_cache.json", base_dir=_BASE)
_CACHE = TTLCache(ttl=1800)
_LIVE_CACHE = TTLCache(ttl=30)

COLORS = {
    "IC": "var(--rf-ic)", "IF": "var(--rf-if)",
    "IH": "var(--rf-ih)", "IM": "var(--rf-im)",
}

TOP_COLORS = {
    "CSI500": "var(--rf-csi)",
    "IC_1X": "var(--rf-ic1x)",
    "IC_MIN": "var(--rf-icmin)",
    "IC_MIN_VAL": "var(--rf-icval)",
}
TOP_ORDER = ("CSI500", "IC_1X", "IC_MIN", "IC_MIN_VAL")

RF_CSS = """
<style>
.rf-panel{--rf-ic:#0038d1;--rf-if:#b45309;--rf-ih:#047857;--rf-im:#6d4aff;
--rf-csi:#64748b;--rf-ic1x:#0038d1;--rf-icmin:#047857;--rf-icval:#d97706;
background:var(--card);border:1px solid var(--line);border-radius:8px;
padding:18px 20px;margin-bottom:16px;box-shadow:var(--shadow)}
html[data-theme="dark"] .rf-panel{--rf-ic:#6b9eff;--rf-if:#fbbf24;--rf-ih:#34d399;--rf-im:#a78bfa;
--rf-csi:#94a3b8;--rf-ic1x:#6b9eff;--rf-icmin:#34d399;--rf-icval:#fbbf24}
.rf-head{margin-bottom:14px;padding-bottom:12px;border-bottom:1px solid var(--line);display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px}
.rf-head b{font-size:var(--text-heading);font-weight:680;letter-spacing:-.015em;color:var(--ink);display:inline-flex;align-items:center;gap:9px}
.rf-head b::before{content:"";width:3.5px;height:16px;border-radius:2px;background:var(--futu);display:inline-block}
.rf-head span{font-weight:400;color:var(--muted);font:400 var(--text-sm)/1.3 var(--num);font-variant-numeric:tabular-nums}
.rf-ctrl{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;margin:4px 0 12px}
.rf-legend{display:flex;gap:8px;flex-wrap:wrap}
.rf-legend button{display:inline-flex;align-items:center;gap:7px;background:var(--surface);
border:1px solid var(--line-strong);border-radius:6px;padding:5px 11px;font-size:var(--text-sm);font-weight:600;
color:var(--ink);cursor:pointer;transition:border-color .16s var(--ease),opacity .16s var(--ease);font-variant-numeric:tabular-nums}
.rf-legend button:hover{border-color:var(--sw)}
.rf-legend button i{width:8px;height:8px;border-radius:2px;background:var(--sw);flex-shrink:0}
.rf-legend button em{font:700 var(--text-sm)/1.2 var(--num);font-style:normal;color:var(--sw);margin-left:2px}
.rf-legend button.off{opacity:.36;filter:grayscale(.4)}
.rf-chart{margin:4px 0 2px;position:relative}
.rf-chart canvas{display:block;width:100%;height:310px;touch-action:none}
.rf-hint{color:var(--faint2);font-size:var(--text-sm);margin:6px 0 14px}
.rf-metrics{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px;margin:0 0 14px}
.rf-metrics.cols-3{grid-template-columns:repeat(3,minmax(0,1fr))}
.rf-metrics.cols-4{grid-template-columns:repeat(4,minmax(0,1fr))}
.rf-mcard{position:relative;overflow:hidden;border:1px solid var(--line);border-top:2.5px solid var(--sw);border-radius:7px;padding:14px 16px;
background:var(--surface);transition:border-color .16s var(--ease)}
.rf-mcard:hover{border-color:var(--line-strong);border-top-color:var(--sw)}
.rf-mhead{display:flex;align-items:center;gap:8px;font-size:var(--text-body);font-weight:680;
color:var(--ink);margin-bottom:4px;flex-wrap:wrap}
.rf-mhead i{width:8px;height:8px;border-radius:2px;background:var(--sw);flex-shrink:0}
.rf-badge{font-size:12px;font-weight:620;padding:2px 7px;border-radius:4px;margin-left:auto}
.rf-badge.is-blow{background:var(--soft-bad);color:var(--over)}
.rf-badge.is-safe{background:var(--soft-ok);color:var(--under)}
.rf-badge.is-bench{background:var(--line);color:var(--muted)}
.rf-msub{font:500 var(--text-sm)/1.4 var(--num);color:var(--muted);margin-bottom:10px;padding-bottom:8px;border-bottom:1px solid var(--line);font-variant-numeric:tabular-nums}
.rf-mgrid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:4px 18px}
.rf-mrow{display:flex;justify-content:space-between;align-items:baseline;gap:6px;
padding:4px 0;font-size:var(--text-sm);border-bottom:1px solid var(--line)}
.rf-mrow:nth-last-child(-n+2){border-bottom:0}
.rf-mrow span{color:var(--muted)}
.rf-mrow em{font:700 var(--text-sm)/1.2 var(--num);font-style:normal;font-variant-numeric:tabular-nums;color:var(--ink)}
.rf-mrow em.up{color:var(--over)}
.rf-mrow em.down{color:var(--under)}
.rf-fs{position:fixed;inset:0;z-index:9999;background:var(--bg);padding:16px 20px;
display:flex;flex-direction:column;overflow:auto}
.rf-fs[hidden]{display:none}
.rf-fs-bar{display:flex;align-items:center;gap:10px;padding-bottom:12px;
font-size:var(--text-body);font-weight:660;color:var(--ink)}
.rf-fs-bar>span{margin-right:auto}
.rf-fs-bar button{background:var(--surface);color:var(--strong);border:1px solid var(--line-strong);
border-radius:6px;padding:5px 12px;font-size:var(--text-sm);font-weight:580;cursor:pointer;margin-left:8px;
transition:color .16s var(--ease),border-color .16s var(--ease),background-color .16s var(--ease)}
.rf-fs-bar button:hover{color:var(--futu);border-color:var(--futu);background:var(--futu-soft)}
.rf-fs-body{flex:1;position:relative;min-height:320px}
.rf-fs-body canvas{width:100%;height:100%;display:block;touch-action:none}
.rf-note{color:var(--muted);font-size:var(--text-sm);margin-top:14px;padding-top:12px;border-top:1px solid var(--line);font-variant-numeric:tabular-nums;line-height:1.72}
.rf-note b{color:var(--strong);font-weight:620}
.rf-risk{background:var(--soft-bad);border:1px solid var(--alert-line);border-left:3.5px solid var(--over);border-radius:7px;padding:12px 16px;
font-size:var(--text-sm);color:var(--strong);line-height:1.68;margin-bottom:12px}
.rf-risk.is-safe{background:var(--surface);border-color:var(--line);border-left-color:var(--under)}
.rf-risk>b{display:block;color:var(--over);font-size:var(--text-body);font-weight:700;margin-bottom:4px}
.rf-risk.is-safe>b{color:var(--ink)}
.rf-risk .warn{color:var(--over);font-weight:600;margin-top:4px}
.rf-risk.is-safe .warn{color:var(--muted);font-weight:500}
.rf-table-wrap{overflow-x:auto;margin-top:12px;border:1px solid var(--line);border-radius:7px;background:var(--surface)}
.rf-table{width:100%;border-collapse:collapse;font:500 var(--text-sm)/1.4 var(--num);font-variant-numeric:tabular-nums}
.rf-table th,.rf-table td{padding:7px 10px;text-align:right;border-bottom:1px solid var(--line);white-space:nowrap}
.rf-table th:first-child,.rf-table td:first-child{text-align:left;font-weight:650;color:var(--ink)}
.rf-table th{background:var(--card);color:var(--muted);font-weight:620;font-size:12px}
.rf-table tr:last-child td{border-bottom:0}
.rf-table td.up{color:var(--over);font-weight:650}
.rf-table td.down{color:var(--under);font-weight:650}
.rf-live{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:10px;
background:var(--surface);border:1px solid var(--line);border-radius:7px;padding:10px 14px;margin-bottom:12px;
font-size:var(--text-sm);color:var(--strong);font-variant-numeric:tabular-nums}
.rf-live-info{display:flex;flex-wrap:wrap;align-items:center;gap:6px 14px;line-height:1.55}
.rf-live-info b{color:var(--ink);font-weight:660}
.rf-live-btn{background:var(--card);color:var(--ink);border:1px solid var(--line-strong);border-radius:6px;
padding:4px 10px;font-size:12px;font-weight:600;cursor:pointer;white-space:nowrap}
.rf-live-btn:hover{border-color:var(--futu);color:var(--futu)}
.rf-spec{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin:12px 0}.rf-spec-card{border:1px solid var(--line);border-radius:10px;padding:10px 12px;background:var(--card)}.rf-spec-card b{display:block;font-size:12px;color:var(--ink);margin-bottom:4px}.rf-spec-card p{margin:0;font-size:11.5px;color:var(--muted);line-height:1.55}@media(max-width:900px){.rf-spec{grid-template-columns:repeat(2,1fr)}}@media(max-width:560px){.rf-spec{grid-template-columns:1fr}}
@media(max-width:1180px){.rf-metrics.cols-4{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media(max-width:960px){.rf-metrics.cols-3{grid-template-columns:1fr}}
@media(max-width:640px){.rf-metrics.cols-4{grid-template-columns:1fr}}
@media(max-width:720px){.rf-panel{padding:14px 12px}.rf-metrics{grid-template-columns:1fr;gap:10px}
.rf-chart canvas{height:240px}.pm-range{margin-left:0}}
</style>
"""


def _load_cache():
    d = read_json(CACHE_FILE)
    if isinstance(d, dict) and all(k in d for k in ORDER):
        return d
    return None


def _fetch_all():
    """抓四品种真实月合约（覆盖至 today+7月且刷新所有活跃合约）+ 现货指数 + 2018年起中证500预热现货。"""
    cached = _load_cache() or {k: {"fut": {}, "spot": {}} for k in ORDER}
    out = {}
    for code in ORDER:
        prev = cached.get(code, {})
        prod = fe.fetch_product(code, cached_fut=prev.get("fut"),
                                cached_spot=prev.get("spot"), full=True)
        if not prod:
            return None
        out[code] = prod

    spot_ext = dict(cached.get("ic_spot_ext") or {})
    got_ext = fe.fetch_index(SPECS["IC"]["index"], SPOT_WARMUP_ANCHOR)
    if got_ext:
        spot_ext.update(got_ext)
    atxt = SPOT_WARMUP_ANCHOR.isoformat()
    spot_ext = {d: v for d, v in spot_ext.items() if d >= atxt}
    if not spot_ext or (datetime.date.fromisoformat(min(spot_ext)) - SPOT_WARMUP_ANCHOR
                        > datetime.timedelta(days=fe.ANCHOR_GAP_DAYS)):
        return None
    out["ic_spot_ext"] = spot_ext
    spot_ext_5y = dict(cached.get("ic_spot_ext_5y") or {})
    try:
        got_ext_5y = fe.fetch_index(SPECS["IC"]["index"], VAL_SPOT_WARMUP_ANCHOR)
    except Exception:
        got_ext_5y = None
    if got_ext_5y:
        spot_ext_5y.update(got_ext_5y)
    atxt5 = VAL_SPOT_WARMUP_ANCHOR.isoformat()
    spot_ext_5y = {d: v for d, v in spot_ext_5y.items() if d >= atxt5}
    if spot_ext_5y and (datetime.date.fromisoformat(min(spot_ext_5y)) - VAL_SPOT_WARMUP_ANCHOR
                        <= datetime.timedelta(days=fe.ANCHOR_GAP_DAYS)):
        out["ic_spot_ext_5y"] = spot_ext_5y
    atomic_write_json(CACHE_FILE, out)
    return out


def _display_term_slope(fut, spot, meta, d, dd, cur_hold, in_roll_window):
    """展示用期限结构斜率：换月窗口内排除旧持仓；非换月日排除 ≤EARLY_DAYS 临期交割月，展示有效近月 vs 季月。"""
    if in_roll_window:
        sig = fe.pick_term_slope(fut, spot, meta, d, dd, cur_code=cur_hold, slope_thresh=SLOPE_THRESH) or {}
        cands = {c["code"]: c for c in fe.candidates(fut, spot, meta, d, dd) if c["code"] != cur_hold}
        return sig, cands
    valid_meta = {c: exp for c, exp in meta.items() if (exp - dd).days > EARLY_DAYS}
    sig = fe.pick_term_slope(fut, spot, valid_meta, d, dd, cur_code=None, slope_thresh=SLOPE_THRESH) or {}
    cands = {c["code"]: c for c in fe.candidates(fut, spot, valid_meta, d, dd)}
    return sig, cands


def _compute_ic_top(fut_ic, spot_ic, spot_ext, spot_ext_5y=None):
    """计算顶部「滚 IC 贴水超额与最小保证金策略」全历史（2019-07-01 → 最新）对比。"""
    meta_ic = fe.build_meta("IC", fut_ic)
    if not meta_ic:
        return None
    ic_dates = sorted(
        d for d in spot_ic
        if fe.candidates(fut_ic, spot_ic, meta_ic, d, datetime.date.fromisoformat(d))
    )
    if len(ic_dates) < 250:
        return None

    # 合并 2018-01-01 起预热现货，零前视计算 MA20 / MA200 / Vol20 与双速防线信号
    merged_spot = dict(spot_ext)
    merged_spot.update(spot_ic)
    ext_dates = sorted(merged_spot.keys())

    sp_list = []
    ret_list = []
    cur_on = 1
    pending = None
    abv200 = blw200 = blw20 = 0
    bubble_armed = False
    sig_map = {}

    for i, d in enumerate(ext_dates):
        if pending is not None:
            cur_on = pending
            pending = None
        sp = merged_spot[d]
        sp_list.append(sp)
        ret_list.append((sp / sp_list[-2] - 1.0) if i > 0 else 0.0)
        ma20 = sum(sp_list[max(0, i - 19):i + 1]) / min(20, i + 1)
        ma200 = sum(sp_list[max(0, i - 199):i + 1]) / min(200, i + 1)
        vol20 = (statistics.stdev(ret_list[i - 19:i + 1]) * math.sqrt(252.0)) if i >= 20 else 0.28
        bias = sp / ma200 - 1.0
        sig_map[d] = {
            "on": cur_on, "sp": sp, "ma20": ma20, "ma200": ma200,
            "vol20": vol20, "bias": bias, "bubble_armed": bubble_armed,
        }
        if bias >= MIN_BUBBLE_ARM:
            bubble_armed = True
        elif bias <= MIN_BUBBLE_DISARM:
            bubble_armed = False
        abv200 = abv200 + 1 if sp > ma200 else 0
        blw200 = blw200 + 1 if sp <= ma200 else 0
        blw20 = blw20 + 1 if sp < ma20 else 0
        if cur_on == 1:
            if (bubble_armed and blw20 >= 1) or blw200 >= 5:
                pending = 0
        else:
            if abv200 >= 5 and sp > ma20:
                pending = 1

    # 1. 中证 500 指数（1.0× 现货基准）
    sp0 = spot_ic[ic_dates[0]]
    vals_sp = [spot_ic[d] / sp0 * 100.0 for d in ic_dates]
    st_sp = futures_stats(vals_sp, ic_dates, rf=RF, base=100.0)

    # 2. 滚 IC 1.0× 全额（物理 1 手）
    d0 = ic_dates[0]
    dd0 = datetime.date.fromisoformat(d0)
    sig0 = fe.pick_term_slope(fut_ic, spot_ic, meta_ic, d0, dd0, cur_code=None, slope_thresh=SLOPE_THRESH)
    c0_init = sig0["pick"] if sig0 else None
    px0 = fe._close_of(fut_ic.get(c0_init, {}).get(d0)) if c0_init else None
    if not px0 or px0 <= 0:
        return None
    mult = SPECS["IC"]["mult"]
    cash0 = px0 * mult
    sim1x = fe.simulate_roll(
        fut_ic, meta_ic, ic_dates, mult=mult, fee_rate=FEE_RATE,
        mode="term_slope", spot=spot_ic, early_days=EARLY_DAYS,
        slope_thresh=SLOPE_THRESH, slippage_pts=fe.SLIPPAGE_PTS,
        initial_cash=cash0, maint_margin_rate=MARGIN_RATE,
    )
    vals_1x = [(cash0 + sim1x["daily_pnl"][i] - sim1x["cum_fee"][i]) / cash0 * 100.0
               for i in range(len(ic_dates))]
    st_1x = futures_stats(vals_1x, ic_dates, rf=RF, base=100.0)
    liq_1x = bool(sim1x.get("liquidated"))
    if liq_1x:
        st_1x["calmar"] = None

    # 3. 最小保证金策略（50% 本金 · 双速防线 + 动态期货水位线 · 不含闲置利息）
    tot0 = cash0 * MIN_CAP_RATIO
    in_pos = sig_map[d0]["on"]
    pos = c0_init if in_pos else None
    cur_exp = meta_ic[pos] if pos else None
    prev_px = px0 if in_pos else None
    sig_d0 = sig_map[d0]["vol20"] / math.sqrt(252.0)
    tgt0 = cash0 * (MIN_MAINT_MARGIN + max(MIN_FLOOR_BUF, MIN_K_SIGMA * sig_d0))
    fee_min = 0.0
    n_rolls_min = 0
    n_switches = 0
    if in_pos:
        fut_eq = min(tot0, tgt0)
        res = tot0 - fut_eq
        f0 = px0 * mult * FEE_RATE + fe.SLIPPAGE_PTS * mult
        fut_eq -= f0
        fee_min += f0
    else:
        fut_eq = 0.0
        res = tot0

    vals_min = [(fut_eq + res) / tot0 * 100.0]
    occ_min = [fut_eq / cash0 * 100.0]
    liq_min = False
    liq_date_min = None
    liq_intraday_min = 0
    liq_close_min = 0
    stale_pos_days_min = 0
    cur_consec_stale_min = 0
    max_consec_stale_min = 0

    def _pick_t1(d_exec, dd_exec, prev_d_sig, cur_code=None):
        prev_dd_sig = datetime.date.fromisoformat(prev_d_sig)
        s = fe.pick_term_slope(fut_ic, spot_ic, meta_ic, prev_d_sig, prev_dd_sig,
                               cur_code=cur_code, slope_thresh=SLOPE_THRESH)
        if s and fe._close_of(fut_ic.get(s["pick"], {}).get(d_exec)) is not None:
            return s
        return fe.pick_term_slope(fut_ic, spot_ic, meta_ic, d_exec, dd_exec,
                                  cur_code=cur_code, slope_thresh=SLOPE_THRESH)

    for i in range(1, len(ic_dates)):
        d = ic_dates[i]
        prev_d = ic_dates[i - 1]
        dd = datetime.date.fromisoformat(d)
        if liq_min:
            vals_min.append(vals_min[-1])
            occ_min.append(0.0)
            continue

        if in_pos:
            raw_bar = fut_ic.get(pos, {}).get(d)
            px_raw = fe._close_of(raw_bar)
            px_low = fe._low_of(raw_bar)
            if px_raw is None:
                stale_pos_days_min += 1
                cur_consec_stale_min += 1
                max_consec_stale_min = max(max_consec_stale_min, cur_consec_stale_min)
                px = prev_px
                px_low = prev_px
                liq_close_min += 1
            else:
                cur_consec_stale_min = 0
                px = px_raw
                if fe._has_day_low(raw_bar):
                    liq_intraday_min += 1
                else:
                    liq_close_min += 1
            if px_low is not None and px_low < px:
                eq_low = fut_eq + (px_low - prev_px) * mult
                if eq_low <= px_low * mult * MIN_MAINT_MARGIN or eq_low <= 0.0:
                    ef = px_low * mult * FEE_RATE + fe.SLIPPAGE_PTS * mult
                    fut_eq = eq_low - ef
                    fee_min += ef
                    liq_min = True
                    liq_date_min = d
                    in_pos = 0
                    pos, cur_exp, prev_px = None, None, None
                    vals_min.append((fut_eq + res) / tot0 * 100.0)
                    occ_min.append(0.0)
                    continue
            cnot = px * mult
            fut_eq += (px - prev_px) * mult
            prev_px = px
            if fut_eq <= cnot * MIN_MAINT_MARGIN or fut_eq <= 0.0:
                ef = px * mult * FEE_RATE + fe.SLIPPAGE_PTS * mult
                fut_eq -= ef
                fee_min += ef
                liq_min = True
                liq_date_min = d
                in_pos = 0
                pos, cur_exp, prev_px = None, None, None
                vals_min.append((fut_eq + res) / tot0 * 100.0)
                occ_min.append(0.0)
                continue
            if (cur_exp - dd).days <= EARLY_DAYS:
                nxt_sig = _pick_t1(d, dd, prev_d, cur_code=pos)
                nxt = nxt_sig["pick"] if nxt_sig else None
                npx = fe._close_of(fut_ic.get(nxt, {}).get(d)) if nxt else None
                if nxt and nxt != pos and npx:
                    rf_cost = (px + npx) * mult * FEE_RATE + 2.0 * fe.SLIPPAGE_PTS * mult
                    fut_eq -= rf_cost
                    fee_min += rf_cost
                    n_rolls_min += 1
                    pos, cur_exp, prev_px = nxt, meta_ic[nxt], npx
                    cnot = npx * mult
        else:
            sig_p = _pick_t1(d, dd, prev_d, cur_code=None)
            px_ref = fe._close_of(fut_ic[sig_p["pick"]][d]) if sig_p else spot_ic[d]
            cnot = px_ref * mult

        t_on = sig_map[d]["on"]
        if in_pos and not t_on:
            ef = prev_px * mult * FEE_RATE + fe.SLIPPAGE_PTS * mult
            fut_eq -= ef
            fee_min += ef
            res += fut_eq
            fut_eq = 0.0
            pos, cur_exp, prev_px = None, None, None
            in_pos = 0
            n_switches += 1
        elif (not in_pos) and t_on:
            sig_p = _pick_t1(d, dd, prev_d, cur_code=None)
            if sig_p:
                npx = fe._close_of(fut_ic[sig_p["pick"]][d])
                cnot = npx * mult
                tot_now = fut_eq + res
                if tot_now > cnot * (MIN_MAINT_MARGIN + 0.12):
                    sig_d = sig_map[d]["vol20"] / math.sqrt(252.0)
                    tgt = cnot * (MIN_MAINT_MARGIN + max(MIN_FLOOR_BUF, MIN_K_SIGMA * sig_d))
                    xf = min(tgt, res)
                    ef = cnot * FEE_RATE + fe.SLIPPAGE_PTS * mult
                    fut_eq = xf - ef
                    fee_min += ef
                    res -= xf
                    pos, cur_exp, prev_px = sig_p["pick"], meta_ic[sig_p["pick"]], npx
                    in_pos = 1
                    n_switches += 1
        elif in_pos:
            sig_d = sig_map[d]["vol20"] / math.sqrt(252.0)
            tr = MIN_MAINT_MARGIN + max(MIN_FLOOR_BUF, MIN_K_SIGMA * sig_d)
            tgt, lo, hi = cnot * tr, cnot * (tr - MIN_BAND_LO), cnot * (tr + MIN_BAND_HI)
            if fut_eq < lo:
                xf = min(tgt - fut_eq, max(0.0, res))
                fut_eq += xf
                res -= xf
            elif fut_eq > hi:
                dr = fut_eq - tgt
                fut_eq -= dr
                res += dr

        occ_min.append(fut_eq / cnot * 100.0 if cnot > 0 else 0.0)
        vals_min.append((fut_eq + res) / tot0 * 100.0)

    st_min = futures_stats(vals_min, ic_dates, rf=RF, base=100.0)
    if liq_min:
        st_min["calmar"] = None


    # 4. 最小保证金 · 估值共振版（50% 本金 · 物理 1 手 · 18% 提保 + 4.5σ 水位线 · 零闲置利息）
    #    仅将入/出场信号替换为永久增强的左侧估值+贴水共振状态机（严格 T 日收盘 → T+1 收盘执行）
    val_spot_ready = bool(spot_ext_5y)
    merged_5y = dict(spot_ext_5y if spot_ext_5y else spot_ext)
    merged_5y.update(spot_ic)
    ext5_dates = sorted(merged_5y.keys())
    sp5_hist = []
    pct5_map = {}
    ma60_map = {}
    for _i, _d in enumerate(ext5_dates):
        _v = float(merged_5y[_d])
        sp5_hist.append(_v)
        _lo = max(0, _i - VAL_PCT_WIN + 1)
        _win = sp5_hist[_lo:_i + 1]
        pct5_map[_d] = sum(1 for x in _win if x <= _v) / float(len(_win))
        _mlo = max(0, _i - VAL_MA_WIN + 1)
        ma60_map[_d] = sum(sp5_hist[_mlo:_i + 1]) / float(_i - _mlo + 1)

    _near_v, _far_v, _, _ = fe.gap_signals(fut_ic, spot_ic, meta_ic, ic_dates, fe.WINDOW)
    _disc_hist = []
    b3_map = {}
    for _d in ic_dates:
        _fc = _far_v.get(_d) or _near_v.get(_d)
        _fp = fe._close_of(fut_ic.get(_fc, {}).get(_d)) if _fc else None
        _sp = spot_ic.get(_d)
        _dl = (meta_ic[_fc] - datetime.date.fromisoformat(_d)).days if _fc in meta_ic else 0
        if _fp and _sp and _dl > 0:
            _disc_hist.append(fe.ann_discount(_sp, _fp, _dl))
        else:
            _disc_hist.append(None)
        _tail = [x for x in _disc_hist[-VAL_BASIS_MED_WIN:] if x is not None]
        b3_map[_d] = statistics.median(_tail) if _tail else None

    val_on_arr = []
    _v_state = 0
    _v_pending = None
    _v_hold = 0
    _v_armed = False
    _v_cool = 0
    _v_live_armed = False
    _v_live_cool = 0
    for _d in ic_dates:
        if _v_pending is not None:
            _v_state = _v_pending
            if _v_state == 0:
                _v_hold = 0
                _v_armed = False
                _v_cool = VAL_COOLDOWN_DAYS
            else:
                _v_hold = 0
                _v_armed = False
            _v_pending = None
        val_on_arr.append(_v_state)
        _sp = float(spot_ic[_d])
        _p5 = pct5_map[_d]
        _m60 = ma60_map[_d]
        _b3 = b3_map[_d]
        if _v_state == 0:
            if _v_cool > 0:
                _v_cool -= 1
            else:
                _c_res = (_p5 <= VAL_ENTER_PCT) and (_b3 is not None and _b3 >= VAL_ENTER_BASIS_ANN)
                _c_ext = (_p5 <= VAL_EXTREME_PCT)
                if _c_res or _c_ext:
                    _v_pending = 1
        else:
            _v_hold += 1
            if _v_hold >= VAL_MIN_HOLD_DAYS and _p5 >= VAL_EXIT_ARM_PCT:
                _v_armed = True
            if _v_armed and _sp < _m60:
                _v_pending = 0
        _v_live_armed = _v_armed
        _v_live_cool = _v_cool

    # 按完全一致的 50% 本金 / 物理 1 手 / 18% 维持保证金 / 4.5σ 水位线 / 零闲置利息 模拟 IC_MIN_VAL
    in_pos_v = 0
    pos_v = None
    cur_exp_v = None
    prev_px_v = None
    fut_eq_v = 0.0
    res_v = tot0
    fee_val = 0.0
    n_rolls_val = 0
    n_switches_val = 0
    vals_val = [100.0]
    occ_val = [0.0]
    liq_val = False
    liq_date_val = None
    liq_intraday_val = 0
    liq_close_val = 0
    on_days_val = 0

    for i in range(1, len(ic_dates)):
        d = ic_dates[i]
        prev_d = ic_dates[i - 1]
        dd = datetime.date.fromisoformat(d)
        if liq_val:
            vals_val.append(vals_val[-1])
            occ_val.append(0.0)
            continue

        if in_pos_v:
            raw_bar_v = fut_ic.get(pos_v, {}).get(d)
            px_raw = fe._close_of(raw_bar_v)
            px_low_v = fe._low_of(raw_bar_v)
            px = prev_px_v if px_raw is None else px_raw
            if px_raw is None:
                px_low_v = prev_px_v
                liq_close_val += 1
            elif fe._has_day_low(raw_bar_v):
                liq_intraday_val += 1
            else:
                liq_close_val += 1
            if px_low_v is not None and px_low_v < px:
                eq_low_v = fut_eq_v + (px_low_v - prev_px_v) * mult
                if eq_low_v <= px_low_v * mult * MIN_MAINT_MARGIN or eq_low_v <= 0.0:
                    ef = px_low_v * mult * FEE_RATE + fe.SLIPPAGE_PTS * mult
                    fut_eq_v = eq_low_v - ef
                    fee_val += ef
                    liq_val = True
                    liq_date_val = d
                    in_pos_v = 0
                    pos_v, cur_exp_v, prev_px_v = None, None, None
                    vals_val.append((fut_eq_v + res_v) / tot0 * 100.0)
                    occ_val.append(0.0)
                    continue
            cnot_v = px * mult
            fut_eq_v += (px - prev_px_v) * mult
            prev_px_v = px
            if fut_eq_v <= cnot_v * MIN_MAINT_MARGIN or fut_eq_v <= 0.0:
                ef = px * mult * FEE_RATE + fe.SLIPPAGE_PTS * mult
                fut_eq_v -= ef
                fee_val += ef
                liq_val = True
                liq_date_val = d
                in_pos_v = 0
                pos_v, cur_exp_v, prev_px_v = None, None, None
                vals_val.append((fut_eq_v + res_v) / tot0 * 100.0)
                occ_val.append(0.0)
                continue
            if (cur_exp_v - dd).days <= EARLY_DAYS:
                nxt_sig = _pick_t1(d, dd, prev_d, cur_code=pos_v)
                nxt = nxt_sig["pick"] if nxt_sig else None
                npx = fe._close_of(fut_ic.get(nxt, {}).get(d)) if nxt else None
                if nxt and nxt != pos_v and npx:
                    rf_cost = (px + npx) * mult * FEE_RATE + 2.0 * fe.SLIPPAGE_PTS * mult
                    fut_eq_v -= rf_cost
                    fee_val += rf_cost
                    n_rolls_val += 1
                    pos_v, cur_exp_v, prev_px_v = nxt, meta_ic[nxt], npx
                    cnot_v = npx * mult
        else:
            sig_p = _pick_t1(d, dd, prev_d, cur_code=None)
            px_ref = fe._close_of(fut_ic[sig_p["pick"]][d]) if sig_p else spot_ic[d]
            cnot_v = px_ref * mult

        t_on_v = val_on_arr[i]
        if in_pos_v and not t_on_v:
            ef = prev_px_v * mult * FEE_RATE + fe.SLIPPAGE_PTS * mult
            fut_eq_v -= ef
            fee_val += ef
            res_v += fut_eq_v
            fut_eq_v = 0.0
            pos_v, cur_exp_v, prev_px_v = None, None, None
            in_pos_v = 0
            n_switches_val += 1
        elif (not in_pos_v) and t_on_v:
            sig_p = _pick_t1(d, dd, prev_d, cur_code=None)
            if sig_p:
                npx = fe._close_of(fut_ic[sig_p["pick"]][d])
                cnot_v = npx * mult
                tot_now_v = fut_eq_v + res_v
                if tot_now_v > cnot_v * (MIN_MAINT_MARGIN + 0.12):
                    sig_d = sig_map[d]["vol20"] / math.sqrt(252.0)
                    tgt = cnot_v * (MIN_MAINT_MARGIN + max(MIN_FLOOR_BUF, MIN_K_SIGMA * sig_d))
                    xf = min(tgt, res_v)
                    ef = cnot_v * FEE_RATE + fe.SLIPPAGE_PTS * mult
                    fut_eq_v = xf - ef
                    fee_val += ef
                    res_v -= xf
                    pos_v, cur_exp_v, prev_px_v = sig_p["pick"], meta_ic[sig_p["pick"]], npx
                    in_pos_v = 1
                    n_switches_val += 1
        elif in_pos_v:
            sig_d = sig_map[d]["vol20"] / math.sqrt(252.0)
            tr = MIN_MAINT_MARGIN + max(MIN_FLOOR_BUF, MIN_K_SIGMA * sig_d)
            tgt, lo, hi = cnot_v * tr, cnot_v * (tr - MIN_BAND_LO), cnot_v * (tr + MIN_BAND_HI)
            if fut_eq_v < lo:
                xf = min(tgt - fut_eq_v, max(0.0, res_v))
                fut_eq_v += xf
                res_v -= xf
            elif fut_eq_v > hi:
                dr = fut_eq_v - tgt
                fut_eq_v -= dr
                res_v += dr

        if in_pos_v:
            on_days_val += 1
        occ_val.append(fut_eq_v / cnot_v * 100.0 if cnot_v > 0 else 0.0)
        vals_val.append((fut_eq_v + res_v) / tot0 * 100.0)

    st_val = futures_stats(vals_val, ic_dates, rf=RF, base=100.0)
    if liq_val:
        st_val["calmar"] = None
    avg_occ_val = sum(occ_val) / len(occ_val)
    on_pct_val = on_days_val / max(1, len(ic_dates) - 1) * 100.0

    # 分年度贴水超额对比
    yearly = []
    years = sorted({d[:4] for d in ic_dates})
    prev_sp_v, prev_1x_v, prev_min_v, prev_val_v = 100.0, 100.0, 100.0, 100.0
    for yr in years:
        idxs = [i for i, d in enumerate(ic_dates) if d[:4] == yr]
        if not idxs:
            continue
        j = idxs[-1]
        sp_r = (vals_sp[j] / prev_sp_v - 1.0) * 100.0
        ic1x_r = (vals_1x[j] / prev_1x_v - 1.0) * 100.0
        min_r = (vals_min[j] / prev_min_v - 1.0) * 100.0
        val_r = (vals_val[j] / prev_val_v - 1.0) * 100.0
        yearly.append({
            "year": yr,
            "spot_ret": sp_r,
            "ic1x_ret": ic1x_r,
            "ic1x_excess": ic1x_r - sp_r,
            "min_ret": min_r,
            "min_excess": min_r - sp_r,
            "val_ret": val_r,
            "val_excess": val_r - sp_r,
        })
        prev_sp_v, prev_1x_v, prev_min_v, prev_val_v = vals_sp[j], vals_1x[j], vals_min[j], vals_val[j]

    last_d = ic_dates[-1]
    last_sig = sig_map[last_d]
    last_dd = datetime.date.fromisoformat(last_d)
    cur_exp_last = meta_ic.get(pos) if pos else None
    dl_ic = (cur_exp_last - last_dd).days if cur_exp_last else None
    in_roll_ic = (dl_ic is not None and dl_ic <= EARLY_DAYS)
    sig_last, cands_ic = _display_term_slope(
        fut_ic, spot_ic, meta_ic, last_d, last_dd, pos, in_roll_ic
    )
    n_ic, f_ic = sig_last.get("near"), sig_last.get("far")
    nc_ic, fc_ic = cands_ic.get(n_ic) or {}, cands_ic.get(f_ic) or {}
    waterline_pct = (MIN_MAINT_MARGIN + max(MIN_FLOOR_BUF, MIN_K_SIGMA * (last_sig["vol20"] / math.sqrt(252.0)))) * 100.0

    excess_1x = st_1x["ret"] - st_sp["ret"]
    excess_min = st_min["ret"] - st_sp["ret"]
    excess_val = st_val["ret"] - st_sp["ret"]
    avg_occ = sum(occ_min) / len(occ_min)

    lines = {
        "CSI500": {
            "key": "CSI500", "label": "中证 500 指数", "color": TOP_COLORS["CSI500"], "width": 1.7,
            "v": vals_sp, "ret": st_sp["ret"], "ann": st_sp["ann"], "mdd": st_sp["mdd"],
            "vol": st_sp["vol"], "sharpe": st_sp["sharpe"], "calmar": st_sp["calmar"],
            "sub": "1.0× 现货基准（不含贴水）", "badge_cls": "is-bench", "badge_txt": "现货基准",
            "extra_label": "起始点位", "extra_val": "{:,.1f}".format(sp0),
            "extra2_label": "最新点位", "extra2_val": "{:,.1f}".format(spot_ic[last_d]),
        },
        "IC_1X": {
            "key": "IC_1X", "label": "滚 IC 1.0× 全额", "color": TOP_COLORS["IC_1X"], "width": 2.0,
            "v": vals_1x, "ret": st_1x["ret"], "ann": st_1x["ann"], "mdd": st_1x["mdd"],
            "vol": st_1x["vol"], "sharpe": st_1x["sharpe"], "calmar": st_1x["calmar"],
            "liquidated": liq_1x, "ever_negative": st_1x["ever_negative"],
            "liq_basis": sim1x.get("liq_basis", "close_only"),
            "liq_intraday_days": sim1x.get("liq_intraday_days", 0),
            "liq_close_only_days": sim1x.get("liq_close_only_days", 0),
            "sub": "物理 1 手 · 1.0× 本金 ¥{:,.0f}".format(cash0),
            "badge_cls": "is-blow" if liq_1x else "is-safe",
            "badge_txt": "已强平" if liq_1x else "1.0× · 零强平",
            "extra_label": "贴水超额", "extra_val": "{:+.1f}pp".format(excess_1x),
            "extra2_label": "展期 / 费", "extra2_val": "{} 次 / ¥{:,.0f}".format(len(sim1x["rolls"]), sim1x["cum_fee"][-1]),
        },
        "IC_MIN": {
            "key": "IC_MIN", "label": "最小保证金策略 (50%本金)", "color": TOP_COLORS["IC_MIN"], "width": 2.1,
            "v": vals_min, "ret": st_min["ret"], "ann": st_min["ann"], "mdd": st_min["mdd"],
            "vol": st_min["vol"], "sharpe": st_min["sharpe"], "calmar": st_min["calmar"],
            "liquidated": liq_min, "liquidated_date": liq_date_min, "ever_negative": st_min["ever_negative"],
            "liq_basis": fe.liq_basis_of(liq_intraday_min, liq_close_min),
            "liq_intraday_days": liq_intraday_min,
            "liq_close_only_days": liq_close_min,
            "sub": "物理 1 手 · 50% 总本金 ¥{:,.0f} · 均占 {:.1f}%".format(tot0, avg_occ),
            "badge_cls": "is-blow" if liq_min else "is-safe",
            "badge_txt": "已强平" if liq_min else "{:.1f}年零强平({}) · 50%本金".format(
                len(ic_dates) / 243.0,
                fe.liq_basis_label(fe.liq_basis_of(liq_intraday_min, liq_close_min), liq_intraday_min, liq_close_min, short=True),
            ),
            "extra_label": "对比指数超额", "extra_val": "{:+.1f}pp".format(excess_min),
            "extra2_label": "展期/启停/费", "extra2_val": "{}/{}次 / ¥{:,.0f}".format(n_rolls_min, n_switches, fee_min),
        },
        "IC_MIN_VAL": {
            "key": "IC_MIN_VAL", "label": "最小保证金 · 估值共振版 (50%)", "color": TOP_COLORS["IC_MIN_VAL"], "width": 2.0,
            "v": vals_val, "ret": st_val["ret"], "ann": st_val["ann"], "mdd": st_val["mdd"],
            "vol": st_val["vol"], "sharpe": st_val["sharpe"], "calmar": st_val["calmar"],
            "liquidated": liq_val, "liquidated_date": liq_date_val, "ever_negative": st_val["ever_negative"],
            "liq_basis": fe.liq_basis_of(liq_intraday_val, liq_close_val),
            "liq_intraday_days": liq_intraday_val,
            "liq_close_only_days": liq_close_val,
            "sub": "5Y≤25%+贴水≥8%进 / ≥65%破MA60退 · 持仓 {:.0f}% · 均占 {:.1f}%".format(on_pct_val, avg_occ_val),
            "badge_cls": "is-blow" if liq_val else "is-bench",
            "badge_txt": "已强平" if liq_val else ("对照 · 真5Y分位" if val_spot_ready else "对照 · 预热短窗"),
            "extra_label": "对比指数超额", "extra_val": "{:+.1f}pp".format(excess_val),
            "extra2_label": "展期/启停/费", "extra2_val": "{}/{}次 / ¥{:,.0f}".format(n_rolls_val, n_switches_val, fee_val),
        },
    }

    return {
        "dates": ic_dates,
        "start": ic_dates[0],
        "end": ic_dates[-1],
        "points": len(ic_dates),
        "order": list(TOP_ORDER),
        "lines": lines,
        "yearly": yearly,
        "cash0": cash0,
        "tot0": tot0,
        "cap_ratio": MIN_CAP_RATIO,
        "floor_20y_pct": MIN_FLOOR_20Y_PCT,
        "avg_occ_pct": avg_occ,
        "n_rolls_min": n_rolls_min,
        "n_switches_min": n_switches,
        "fee_min": fee_min,
        "stale_pos_days": stale_pos_days_min,
        "max_consec_stale_days": max_consec_stale_min,
        "tail_consec_stale_days": cur_consec_stale_min,
        "liq_basis_1x": sim1x.get("liq_basis", "close_only"),
        "liq_intraday_days_1x": sim1x.get("liq_intraday_days", 0),
        "liq_close_only_days_1x": sim1x.get("liq_close_only_days", 0),
        "val_spot_ready": val_spot_ready,
        "avg_occ_val_pct": avg_occ_val,
        "on_pct_val": on_pct_val,
        "live_val": {
            "on": bool(in_pos_v),
            "holding": pos_v or "空仓等待",
            "pct_5y": pct5_map[last_d] * 100.0,
            "ma60": ma60_map[last_d],
            "basis_med3": b3_map[last_d],
            "armed_exit": _v_live_armed,
            "cooldown_left": _v_live_cool,
        },
        "live": {
            "date": last_d,
            "spot": last_sig["sp"],
            "ma20": last_sig["ma20"],
            "ma200": last_sig["ma200"],
            "bias_pct": last_sig["bias"] * 100.0,
            "bubble_armed": last_sig["bubble_armed"],
            "on": bool(in_pos),
            "vol20_pct": last_sig["vol20"] * 100.0,
            "waterline_pct": waterline_pct,
            "holding": pos or "空仓避险",
            "target": sig_last.get("pick") or "—",
            "in_roll_window": in_roll_ic,
            "near": n_ic,
            "far": f_ic,
            "near_days": nc_ic.get("days"),
            "far_days": fc_ic.get("days"),
            "near_pts": (last_sig["sp"] - nc_ic["fut"]) if "fut" in nc_ic else None,
            "far_pts": (last_sig["sp"] - fc_ic["fut"]) if "fut" in fc_ic else None,
            "near_ann": sig_last.get("near_ann"),
            "far_ann": sig_last.get("far_ann"),
            "slope": sig_last.get("slope"),
            "side": sig_last.get("side"),
            "stale_pos_days": stale_pos_days_min,
            "max_consec_stale_days": max_consec_stale_min,
            "tail_consec_stale_days": cur_consec_stale_min,
        },
    }


def _compute_uncached(allow_network=True):
    data = _fetch_all() if allow_network else _load_cache()
    if not data:
        return None

    ic_top = _compute_ic_top(data["IC"]["fut"], data["IC"]["spot"], data["ic_spot_ext"],
                             spot_ext_5y=data.get("ic_spot_ext_5y"))
    if not ic_top:
        return None

    spot_sets = [set(data[k]["spot"]) for k in ORDER]
    common = set.intersection(*spot_sets)
    if not common:
        return None
    max_common = max(common)

    full = {}
    metas = {}
    for k in ORDER:
        fut, spot = data[k]["fut"], data[k]["spot"]
        meta = fe.build_meta(k, fut)
        if not meta:
            return None
        metas[k] = meta
        full[k] = sorted(d for d in spot if d <= max_common
                         and fe.candidates(fut, spot, meta, d, datetime.date.fromisoformat(d)))

    full_sets = {k: set(full[k]) for k in ORDER}
    dates = sorted(d for d in common if all(d in full_sets[k] for k in ORDER))
    if len(dates) < 250:
        return None

    d0 = dates[0]
    dd0 = datetime.date.fromisoformat(d0)
    lines = {}
    blowups = []
    stale_alerts = []
    for code in ORDER:
        spec = SPECS[code]
        fut, spot, meta = data[code]["fut"], data[code]["spot"], metas[code]
        sig0 = fe.pick_term_slope(fut, spot, meta, d0, dd0, cur_code=None, slope_thresh=SLOPE_THRESH)
        c0_init = sig0["pick"] if sig0 else None
        px0_init = fe._close_of(fut.get(c0_init, {}).get(d0)) if c0_init else None
        if not px0_init or px0_init <= 0:
            return None
        cash0 = px0_init * spec["mult"]

        sim = fe.simulate_roll(fut, meta, dates,
                               mult=spec["mult"], fee_rate=FEE_RATE,
                               mode="term_slope", spot=spot,
                               early_days=EARLY_DAYS, slope_thresh=SLOPE_THRESH,
                               slippage_pts=fe.SLIPPAGE_PTS,
                               initial_cash=cash0,
                               maint_margin_rate=MARGIN_RATE)
        daily = sim["daily_pnl"]
        fees = sim["cum_fee"]
        acct = [cash0 + daily[i] - fees[i] for i in range(len(dates))]
        vals = [a / cash0 * 100.0 for a in acct]
        st = futures_stats(vals, dates, rf=RF, base=100.0)
        liq = bool(sim.get("liquidated"))
        liq_d = sim.get("liquidated_date")
        if liq:
            st["calmar"] = None
        if st.get("ever_negative") or liq:
            blowups.append({"code": code, "date": liq_d or st["min_date"],
                            "min_val": st["min_val"], "liquidated": liq})
        notional0 = cash0
        lev0 = notional0 / cash0 if cash0 else 0.0
        last_d = dates[-1]
        last_dd = datetime.date.fromisoformat(last_d)
        cur_hold = sim["holdings"].get(last_d)
        cur_exp = meta.get(cur_hold) if cur_hold else None
        days_left = (cur_exp - last_dd).days if cur_exp else None
        in_roll_win = (days_left is not None and days_left <= EARLY_DAYS)
        sig_last, cands_last = _display_term_slope(
            fut, spot, meta, last_d, last_dd, cur_hold, in_roll_win
        )
        near_last = sig_last.get("near")
        far_last = sig_last.get("far")
        nc_last = cands_last.get(near_last) or {}
        fc_last = cands_last.get(far_last) or {}
        sp_last = spot.get(last_d)
        tgt_side = sig_last.get("side", "near")
        tgt_code = sig_last.get("pick")
        near_ann = round(sig_last["near_ann"], 2) if "near_ann" in sig_last else None
        far_ann = round(sig_last["far_ann"], 2) if "far_ann" in sig_last else None
        slope_last = round(sig_last["slope"], 2) if "slope" in sig_last else None
        near_days = nc_last.get("days")
        far_days = fc_last.get("days")
        near_pts = round(sp_last - nc_last["fut"], 2) if (sp_last is not None and "fut" in nc_last) else None
        far_pts = round(sp_last - fc_last["fut"], 2) if (sp_last is not None and "fut" in fc_last) else None
        rolled_today = next((r for r in reversed(sim["rolls"]) if r["d"] == last_d), None)
        stale_days = int(sim.get("stale_pos_days") or 0)
        max_consec_stale = int(sim.get("max_consec_stale_days") or 0)
        tail_consec_stale = int(sim.get("tail_consec_stale_days") or 0)
        if tail_consec_stale > 1 or max_consec_stale > 1:
            stale_alerts.append({
                "code": code, "holding": cur_hold,
                "stale_pos_days": stale_days,
                "max_consec_stale_days": max_consec_stale,
                "tail_consec_stale_days": tail_consec_stale,
            })
        lines[code] = {
            "key": code, "label": "{} {}".format(code, spec["name"]),
            "color": COLORS[code], "width": 1.9,
            "v": vals, "ev": sim["rolls"],
            "latest": {
                "date": last_d, "holding": cur_hold,
                "expiry": cur_exp.isoformat() if cur_exp else "",
                "days_left": days_left,
                "near": near_last, "far": far_last,
                "near_ann": near_ann, "far_ann": far_ann, "slope": slope_last,
                "near_days": near_days, "far_days": far_days,
                "near_pts": near_pts, "far_pts": far_pts,
                "in_roll_window": in_roll_win,
                "target_side": tgt_side, "target": tgt_code,
                "rolled_today": rolled_today,
                "stale_pos_days": stale_days,
                "max_consec_stale_days": max_consec_stale,
                "tail_consec_stale_days": tail_consec_stale,
            },
            "ret": st["ret"], "ann": st["ann"], "mdd": st["mdd"],
            "vol": st["vol"], "sharpe": st["sharpe"], "calmar": st["calmar"],
            "ever_negative": st["ever_negative"], "liquidated": liq, "liquidated_date": liq_d,
            "liq_basis": sim.get("liq_basis", "close_only"),
            "liq_intraday_days": sim.get("liq_intraday_days", 0),
            "liq_close_only_days": sim.get("liq_close_only_days", 0),
            "min_val": st["min_val"], "min_date": st["min_date"],
            "cash": cash0, "notional0": notional0, "lev0": lev0,
            "n_rolls": len(sim["rolls"]),
            "fee_total": fees[-1] if fees else 0.0,
            "pnl": daily[-1],
            "stale_pos_days": stale_days,
            "max_consec_stale_days": max_consec_stale,
            "tail_consec_stale_days": tail_consec_stale,
        }

    return {
        "name": "滚期指", "dates": dates, "lines": lines,
        "start": dates[0], "end": dates[-1], "points": len(dates),
        "cash_mode": CASH_MODE,
        "cash_by_code": {k: lines[k]["cash"] for k in ORDER},
        "fee_rate": FEE_RATE, "strategy": "term_slope",
        "early_days": EARLY_DAYS, "slope_thresh": SLOPE_THRESH,
        "window": WINDOW, "hi": HI,
        "mult": {k: SPECS[k]["mult"] for k in ORDER},
        "margin_rate": MARGIN_RATE * 100.0, "rf": RF * 100.0,
        "order": list(ORDER), "blowups": blowups,
        "stale_alerts": stale_alerts,
        "ic_top": ic_top,
    }


def compute(force=False, allow_network=True):
    """产出滚 IC 顶部对比 + 四品种对比结果（线程安全 Singleflight TTL 缓存）。失败返回 None。"""
    if not allow_network:
        return _compute_uncached(allow_network=False)
    return _CACHE.get_or_compute(_compute_uncached, force=force)


def _fetch_live_basis_uncached():
    """抓取中证 500 现货与 IC 下月/季月盘中实时快照，计算实时年化贴水率与期限斜率（fail-soft）。"""
    try:
        s = compute()
        if not s:
            return None
        ic_lt = (s.get("lines", {}).get("IC") or {}).get("latest") or {}
        near_code = ic_lt.get("near")
        far_code = ic_lt.get("far")
        if not near_code or not far_code:
            return None
        codes = [near_code] if near_code == far_code else [near_code, far_code]
        syms = ["sh000905"] + ["CFF_RE_" + c for c in codes]
        url = "https://hq.sinajs.cn/list=" + ",".join(syms)
        raw = http_get_text(
            url,
            headers={"Referer": "https://finance.sina.com.cn/",
                     "User-Agent": "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"},
            timeout=4, retries=1,
        )
        if not raw:
            return None
        parsed = {}
        for line in raw.strip().splitlines():
            if "=" not in line or '"' not in line:
                continue
            k_part, v_part = line.split("=", 1)
            key = k_part.replace("var hq_str_", "").strip()
            vals = v_part.split('"')[1].split(",")
            parsed[key] = vals
        sp_vals = parsed.get("sh000905") or []
        if len(sp_vals) < 32:
            return None
        spot_px = float(sp_vals[3])
        ts_date, ts_time = sp_vals[30], sp_vals[31]
        if spot_px <= 0:
            return None
        today = datetime.date.fromisoformat(ts_date)

        def _leg(code):
            fv = parsed.get("CFF_RE_" + code) or []
            if len(fv) < 4:
                return None
            px = float(fv[3])
            if px <= 0:
                return None
            exp = fe.contract_expiry(code)
            dl = (exp - today).days
            if dl <= 0:
                return None
            pts = spot_px - px
            ann = fe.ann_discount(spot_px, px, dl)
            return {"code": code, "px": round(px, 2), "days": dl,
                    "pts": round(pts, 2), "ann": round(ann, 2)}

        near_leg = _leg(near_code)
        far_leg = _leg(far_code)
        if not near_leg or not far_leg:
            return None
        slope = round(far_leg["ann"] - near_leg["ann"], 2)
        side = "far" if (far_leg["code"] != near_leg["code"] and slope >= SLOPE_THRESH) else "near"
        pick = far_leg["code"] if side == "far" else near_leg["code"]
        return {
            "ok": True,
            "ts": "{} {}".format(ts_date, ts_time),
            "spot": round(spot_px, 2),
            "near": near_leg,
            "far": far_leg,
            "slope": slope,
            "side": side,
            "pick": pick,
        }
    except Exception:
        return None


def fetch_live_basis(force=False):
    """返回盘中实时贴水对比快照（30 秒 TTL 缓存），失败返回 None。"""
    return _LIVE_CACHE.get_or_compute(_fetch_live_basis_uncached, force=force)


def _top_chart_payload(ic_top):
    payload = {
        "d": ic_top["dates"],
        "lines": [
            {"key": k, "label": ic_top["lines"][k]["label"],
             "color": TOP_COLORS[k], "width": ic_top["lines"][k]["width"],
             "v": [round(x, 3) for x in ic_top["lines"][k]["v"]]}
            for k in ic_top["order"]
        ],
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _chart_payload(series):
    payload = {
        "d": series["dates"],
        "lines": [
            {"key": k, "label": series["lines"][k]["label"],
             "color": COLORS[k], "width": 1.9,
             "v": [round(x, 3) for x in series["lines"][k]["v"]]}
            for k in series["order"]
        ],
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _fmt_pct(v):
    return "—" if v is None else "{:+.1f}%".format(v)


def _fmt_ratio(v):
    return "—" if v is None else "{:.2f}".format(v)


def _top_metric_cards(ic_top):
    cards = []
    for k in ic_top["order"]:
        L = ic_top["lines"][k]
        rows = [
            ("ret", "累计收益", _fmt_pct(L["ret"]), "up" if L["ret"] >= 0 else "down"),
            ("ann", "年化收益", _fmt_pct(L["ann"]),
             ("up" if L["ann"] >= 0 else "down") if L["ann"] is not None else ""),
            ("mdd", "最大回撤", _fmt_pct(L["mdd"]), "down"),
            ("sharpe", "夏普率", _fmt_ratio(L["sharpe"]), ""),
            ("vol", "年化波动", "{:.1f}%".format(L["vol"]), ""),
            ("calmar", "卡玛比率", _fmt_ratio(L["calmar"]), ""),
            ("extra", L["extra_label"], L["extra_val"],
             "up" if str(L["extra_val"]).startswith("+") else ""),
            ("extra2", L["extra2_label"], L["extra2_val"], ""),
        ]
        body = "".join(
            '<div class="rf-mrow"><span>{label}</span>'
            '<em data-top-k="{k}" data-top-m="{m}"{cls}>{v}</em></div>'.format(
                label=label, k=k, m=m, cls=(' class="' + cls + '"') if cls else '', v=v)
            for m, label, v, cls in rows)
        badge = '<span class="rf-badge {cls}">{txt}</span>'.format(
            cls=L["badge_cls"], txt=L["badge_txt"])
        cards.append(
            '<div class="rf-mcard" data-top-key="{k}" style="--sw:{c}">'
            '<div class="rf-mhead"><i></i><b>{label}</b>{badge}</div>'
            '<div class="rf-msub">{sub}</div>'
            '<div class="rf-mgrid">{body}</div></div>'.format(
                k=k, c=TOP_COLORS[k], label=L["label"], badge=badge,
                sub=L["sub"], body=body))
    cls = "cols-4" if len(ic_top["order"]) == 4 else "cols-3"
    return '<div class="rf-metrics {}" id="icTopMetrics">' .format(cls) + "".join(cards) + '</div>'


def _top_yearly_table(ic_top):
    rows = []
    for y in ic_top["yearly"]:
        def _cls(v):
            return "up" if v > 0 else ("down" if v < 0 else "")
        rows.append(
            '<tr><td>{yr}</td>'
            '<td class="{c1}">{sp:+.1f}%</td>'
            '<td class="{c2}">{ic1x:+.1f}%</td>'
            '<td class="{c3}">{ex1x:+.1f}pp</td>'
            '<td class="{c4}">{mn:+.1f}%</td>'
            '<td class="{c5}">{exmn:+.1f}pp</td>'
            '<td class="{c6}">{vr:+.1f}%</td>'
            '<td class="{c7}">{exv:+.1f}pp</td></tr>'.format(
                yr=y["year"],
                c1=_cls(y["spot_ret"]), sp=y["spot_ret"],
                c2=_cls(y["ic1x_ret"]), ic1x=y["ic1x_ret"],
                c3=_cls(y["ic1x_excess"]), ex1x=y["ic1x_excess"],
                c4=_cls(y["min_ret"]), mn=y["min_ret"],
                c5=_cls(y["min_excess"]), exmn=y["min_excess"],
                c6=_cls(y.get("val_ret", 0.0)), vr=y.get("val_ret", 0.0),
                c7=_cls(y.get("val_excess", 0.0)), exv=y.get("val_excess", 0.0),
            )
        )
    return (
        '<div class="rf-table-wrap"><table class="rf-table" id="icTopTable">'
        '<thead><tr><th>年度</th><th>中证 500</th><th>滚 IC 1.0×</th>'
        '<th>实际贴水超额</th><th>最小保证金 (50%)</th><th>趋势相对指数</th>' 
        '<th>估值共振 (50%)</th><th>估值相对指数</th></tr></thead>'
        '<tbody>' + "".join(rows) + '</tbody></table></div>'
    )


def _render_top_section(ic_top):
    if not ic_top:
        return ""
    dates = ic_top["dates"]
    legend = "".join(
        '<button type="button" data-key="{k}" aria-pressed="true" style="--sw:{c}">'
        '<i></i>{label}<em>{s:+.1f}%</em></button>'.format(
            k=k, c=TOP_COLORS[k], label=ic_top["lines"][k]["label"], s=ic_top["lines"][k]["ret"])
        for k in ic_top["order"])

    live = ic_top["live"]
    pos_txt = "持仓滚 IC（{}）".format(live["holding"]) if live["on"] else "空仓避险（0 保证金占用）"
    lv = ic_top.get("live_val") or {}
    val_pos_txt = "持仓滚 IC（{}）".format(lv.get("holding", "—")) if lv.get("on") else "空仓等待低谷共振"
    val_b3 = "{:+.1f}%".format(lv["basis_med3"]) if lv.get("basis_med3") is not None else "—"
    arm_txt = "已武装（偏离曾≥30%，破MA20次日撤离）" if live["bubble_armed"] else "待命（正常MA200 5日防线）"
    min_line = ic_top["lines"].get("IC_MIN") or {}
    basis_short = fe.liq_basis_label(
        min_line.get("liq_basis", "close_only"),
        min_line.get("liq_intraday_days", 0),
        min_line.get("liq_close_only_days", 0),
        short=True,
    )
    basis_full = fe.liq_basis_label(
        min_line.get("liq_basis", "close_only"),
        min_line.get("liq_intraday_days", 0),
        min_line.get("liq_close_only_days", 0),
        short=False,
    )
    risk = (
        '<b>最小保证金策略实时状态与{bshort}零强平验证（截至 {d}）</b>'
        '<div>当前信号：<b>{pos}</b> · 急跌防线：<b>{arm}</b> · '
        '中证500 {sp:,.1f}（MA20 {ma20:,.1f} / MA200 {ma200:,.1f} / 偏离 {bias:+.1f}%）· '
        '动态期货水位线：<b>{wl:.1f}%</b>（20日年化波动 {vol:.1f}%）</div>'
        '<div>对照「估值共振版」：<b>{vpos}</b> · 真5Y分位 <b>{vpct:.1f}%</b> · ' 
        '季月3日中位贴水 <b>{vb3}</b> · MA60 {vma:,.1f}（进 ≤25%+贴水≥8% 或 ≤10% / 满20日≥65%破MA60退，冷却60日）</div>'
        '<div class="warn">离线 2007–2026 中证 500 指数 329 个滚动入场日压测底线 42% 本金；本页 2019 起 IC 合约曲线按{bfull}（18% 提保）验证：'
        '绝对零强平底线 42% 本金，本页采用 50% 稳健上限（留 8pp 缓冲）、全周期期货平均占用仅 {occ:.1f}%、不含闲置现金利息。'
        '注：2015 年千股跌停流动性冻结等极端情形仍存在次日成交滑点扩大的残余风险。</div>'
    ).format(
        bshort=basis_short, bfull=basis_full,
        d=live["date"], pos=pos_txt, arm=arm_txt,
        sp=live["spot"], ma20=live["ma20"], ma200=live["ma200"], bias=live["bias_pct"],
        wl=live["waterline_pct"], vol=live["vol20_pct"], occ=ic_top["avg_occ_pct"],
        vpos=val_pos_txt, vpct=lv.get("pct_5y", 0.0), vb3=val_b3, vma=lv.get("ma60", 0.0),
    )

    note = (
        "IC 全历史窗口 {start} → {end}（{pts} 个交易日，MA200/Vol20 从 2018-01-01 现货预热，零前视偏差）· "
        "「滚 IC 1.0×」按起点名义价值 ¥{cash0:,.0f} 配足全额本金；「最小保证金策略」按 50% 上限 ¥{tot0:,.0f} 建仓，"
        "触发「高估偏离≥30%武装破MA20次日撤」或「连续5日破MA200次日撤」时全额平仓回流蓄水池，待连续5日站上MA200且站上MA20次日买回；"
        "新增「估值共振版」对照曲线复用完全相同的 50% 本金、物理 1 手、18% 提保 + 4.5σ 动态水位线与零闲置利息底座，"
        "仅将入/出场替换为永久增强的左侧估值+贴水共振状态机（5Y 分位预热自 2014-07-01）；"
        "三条期货曲线均不含闲置现金利息、单边万 {fee:.2f} + 每腿 1.0 点滑点。"
    ).format(
        start=dates[0], end=dates[-1], pts=len(dates),
        cash0=ic_top["cash0"], tot0=ic_top["tot0"], fee=FEE_RATE * 10000,
    )

    chart = (
        '<div class="rf-chart" id="icTopChart">'
        '<canvas id="icTopCanvas" role="img" aria-label="滚 IC 贴水超额与最小保证金策略净值对比"></canvas>'
        '<div class="pf-tip" id="icTopTip"></div></div>'
        '<div class="rf-hint">点击上方曲线胶囊隐藏/显示 · 滚轮/双指缩放 · 拖动平移 · 双击复位 · 点击空白全屏</div>'
        '<div class="rf-fs" id="icTopFs" hidden>'
        '<div class="rf-fs-bar"><span>滚 IC 贴水超额与最小保证金策略 · 全屏</span>'
        '<button type="button" id="icTopFsReset">复位</button>'
        '<button type="button" id="icTopFsClose">关闭 ✕</button></div>'
        '<div class="rf-fs-body"><canvas id="icTopFsCanvas"></canvas><div class="pf-tip" id="icTopFsTip"></div></div>'
        '</div>'
        '<script type="application/json" id="icTopData">' + _top_chart_payload(ic_top) + '</script>'
    )
    head = (
        '<div class="rf-head"><b>滚 IC 贴水超额与最小保证金策略</b>'
        '<span>中证 500 指数 vs 滚 IC 1.0× vs 50% 本金零强平 · {} → {}</span></div>'
    ).format(dates[0], dates[-1])
    range_bar = (
        '<div class="pm-range" id="icTopRange" role="group" aria-label="时间区间">'
        '<button type="button" data-span="1y">近1年</button>'
        '<button type="button" data-span="3y">近3年</button>'
        '<button type="button" data-span="all" class="on">全部</button></div>'
    )
    if live.get("near") and live.get("far") and live.get("near_ann") is not None:
        side_cn = "季月" if live.get("side") == "far" else "下月"
        close_snap_txt = (
            "最新收盘结构（{d}）：下月 <b>{nc}</b>（剩{nd}天，贴 {np:+.1f} 点 / 年化 {na:.2f}%）vs "
            "季月 <b>{fc}</b>（剩{fd}天，贴 {fp:+.1f} 点 / 年化 {fa:.2f}%），斜率 <b>{sl:+.2f}pp</b>（{sc}{tg}）"
        ).format(
            d=live["date"],
            nc=live["near"], nd=live.get("near_days") or 0, np=live.get("near_pts") or 0.0, na=live["near_ann"],
            fc=live["far"], fd=live.get("far_days") or 0, fp=live.get("far_pts") or 0.0, fa=live["far_ann"],
            sl=live.get("slope") or 0.0, sc="偏" if not live.get("in_roll_window") else "换月指向", tg=side_cn,
        )
    else:
        close_snap_txt = "最新收盘结构（{}）：暂无".format(live["date"])

    live_box = (
        '<div class="rf-live" id="icLiveBox">'
        '<div class="rf-live-info" id="icLiveInfo">'
        '<span>' + close_snap_txt + '</span>'
        '<span id="icLiveSnap">盘中实时贴水：点击右侧按钮拉取最新盘口（换月日 14:45–14:55 复核用）</span>'
        '</div>'
        '<button type="button" class="rf-live-btn" id="icLiveBtn">刷新实时贴水</button>'
        '</div>'
    )

    return (
        '<section class="rf-panel" id="icTopPanel">'
        + head +
        '<div class="rf-ctrl">'
        '<div class="rf-legend" id="icTopLegend" role="group" aria-label="曲线显示控制">' + legend + '</div>'
        + range_bar + '</div>'
        + chart
        + _top_metric_cards(ic_top) +
        live_box +
        '<div class="rf-risk is-safe">' + risk + '</div>'
        + _top_yearly_table(ic_top) +
        '<div class="rf-note"><b>策略口径：</b>' + note + '</div>'
        '</section>'
    )


def _metric_cards(series):
    cards = []
    for k in series["order"]:
        L = series["lines"][k]
        rows = [
            ("ret", "累计收益", _fmt_pct(L["ret"]), "up" if L["ret"] >= 0 else "down"),
            ("ann", "年化收益", _fmt_pct(L["ann"]),
             ("up" if L["ann"] >= 0 else "down") if L["ann"] is not None else ""),
            ("mdd", "最大回撤", _fmt_pct(L["mdd"]), "down"),
            ("sharpe", "夏普率", _fmt_ratio(L["sharpe"]), ""),
            ("vol", "年化波动", "{:.1f}%".format(L["vol"]), ""),
            ("calmar", "卡玛比率", _fmt_ratio(L["calmar"]), ""),
            ("n_rolls", "展期次数", "{} 次".format(L["n_rolls"]), ""),
            ("fee_total", "手续费", "¥{:,.0f}".format(L["fee_total"]), ""),
        ]
        body = "".join(
            '<div class="rf-mrow"><span>{label}</span>'
            '<em data-k="{k}" data-m="{m}"{cls}>{v}</em></div>'.format(
                label=label, k=k, m=m, cls=(' class="' + cls + '"') if cls else '', v=v)
            for m, label, v, cls in rows)
        if L.get("liquidated"):
            badge = '<span class="rf-badge is-blow" title="{} 触发 12% 保证金强平，净值最低 {:.1f}">已强平</span>'.format(
                L.get("liquidated_date") or L["min_date"], L["min_val"])
        elif L.get("ever_negative"):
            badge = '<span class="rf-badge is-blow" title="{} 净值最低 {:.1f}">曾穿仓</span>'.format(
                L["min_date"], L["min_val"])
        else:
            badge = '<span class="rf-badge is-safe">1.0× 全额 · 零强平</span>'
        cards.append(
            '<div class="rf-mcard" data-key="{k}" style="--sw:{c}">'
            '<div class="rf-mhead"><i></i><b>{k} {name}</b>{badge}</div>'
            '<div class="rf-msub">物理 1 手 · {mult:g} 元/点 · 1.0× 全额本金 ¥{notional:,.0f}</div>'
            '<div class="rf-mgrid">{body}</div></div>'.format(
                k=k, c=COLORS[k], name=SPECS[k]["name"], badge=badge,
                mult=SPECS[k]["mult"], notional=L.get("notional0", 0.0), body=body))
    return '<div class="rf-metrics" id="rfMetrics">' + "".join(cards) + '</div>'


RF_CHART_JS = r"""
(function () {
  var C = window.PMChart;
  if (!C || !window.CanvasRenderingContext2D) return;
  function initChart(cfg) {
    var dataEl = document.getElementById(cfg.dataId);
    var main = document.getElementById(cfg.canvasId);
    if (!dataEl || !main) return;
    var D;
    try { D = JSON.parse(dataEl.textContent); } catch (e) { return; }
    var dates = D.d, lines = D.lines, n = dates.length;
    if (!n) return;
    lines.forEach(function (L) { L.on = true; });
    var tip = document.getElementById(cfg.tipId);
    var fs = document.getElementById(cfg.fsId);
    var fsCanvas = document.getElementById(cfg.fsCanvasId);
    var fsTip = document.getElementById(cfg.fsTipId);
    var host = main.closest('.rf-panel') || document.documentElement;
    var view = { a: 0, b: n - 1 }, MINSPAN = Math.min(20, n - 1);
    var hover = -1, pinned = -1, gMain = null, gFs = null;
    function shown() { return lines.filter(function (L) { return L.on !== false; }); }
    function draw(canvas, tipEl) {
      var env = C.prepCanvas(canvas); if (!env) return null;
      var ctx = env.ctx, w = env.w, h = env.h;
      var padL = w < 420 ? 48 : 56, padR = 16, padT = 14, padB = 28;
      var pw = w - padL - padR, ph = h - padT - padB;
      var i0 = Math.max(0, Math.floor(view.a)), i1 = Math.min(n - 1, Math.ceil(view.b));
      var vis = shown();
      var bd = C.bounds(vis.map(function (L) { return L.v; }), i0, i1, [100], 5);
      var X = function (i) { return padL + (i - view.a) / Math.max(0.0001, view.b - view.a) * pw; };
      var Y = function (v) { return padT + (bd.max - v) / Math.max(0.0001, bd.max - bd.min) * ph; };
      ctx.font = '500 10.5px "DIN Alternate",ui-monospace,"SF Mono",Menlo,sans-serif'; ctx.lineWidth = 1;
      var hit100 = false;
      for (var v = bd.min; v <= bd.max + bd.step * 0.001; v += bd.step) {
        var gy = Y(v);
        var isZ = Math.abs(v - 100) < 0.01;
        if (isZ) hit100 = true;
        C.drawGridY(ctx, host, gy, padL, w, padR, isZ);
        ctx.fillStyle = isZ ? (C.cv(host, '--strong') || '#475569') : (C.cv(host, '--faint2') || '#64748b');
        ctx.textAlign = 'right'; ctx.textBaseline = 'middle';
        ctx.fillText(C.fmt(v - 100, 0) + '%', padL - 8, gy);
      }
      if (!hit100 && bd.min < 100 && bd.max > 100) {
        C.drawGridY(ctx, host, Y(100), padL, w, padR, true);
      }
      C.drawXAxis(ctx, host, function (i) { return dates[i]; }, view, i0, i1, w, h, padL, padR, padT, padB, ph, X);
      vis.forEach(function (L, idx) {
        var col = C.cv(host, L.color);
        var pts = [];
        for (var i = i0; i <= i1; i++) pts.push({ x: X(i), y: Y(L.v[i]) });
        if (idx === 0 || vis.length === 1) {
          C.fillArea(ctx, pts, padT + ph, padT, col, vis.length === 1 ? 0.17 : 0.085);
        }
        C.strokePts(ctx, pts, col, vis.length === 1 ? 2.2 : L.width);
        if (i1 === n - 1 && pts.length) {
          var lp = pts[pts.length - 1];
          C.drawEndDot(ctx, host, lp.x, lp.y, col, 2.7);
        }
      });
      var ai = hover >= 0 ? hover : pinned;
      if (ai >= i0 && ai <= i1) {
        var hx = X(ai);
        C.drawCrosshair(ctx, host, hx, padT, ph, dates[ai], w, h, padB, padL, padR);
        vis.forEach(function (L) {
          C.drawFocusDot(ctx, host, hx, Y(L.v[ai]), C.cv(host, L.color), 3.3);
        });
        var rows = ['<div class="pf-tip-d">' + dates[ai] + '</div>'];
        vis.forEach(function (L) {
          rows.push('<div><i style="background:' + C.cv(host, L.color) + '"></i>' + L.label +
                    '<em>' + C.fmt(L.v[ai] - 100, 1) + '%</em></div>');
        });
        C.placeTip(tipEl, rows.join(''), hx, w, padT);
      } else if (tipEl) { tipEl.style.display = 'none'; }
      return { padL: padL, pw: pw, padT: padT, ph: ph };
    }
    function redraw() {
      gMain = draw(main, tip);
      if (fs && !fs.hidden) gFs = draw(fsCanvas, fsTip);
    }
    var rangeCtrl = C.bindRange(document.getElementById(cfg.rangeId), {
      getHi: function () { return n - 1; },
      getDate: function (i) { return dates[i]; },
      view: view,
      getMinSpan: function () { return MINSPAN; },
      onChange: function () { hover = -1; pinned = -1; redraw(); }
    });
    C.bindInteractive({
      main: main, fs: fs, fsCanvas: fsCanvas,
      fsClose: document.getElementById(cfg.fsCloseId),
      fsReset: document.getElementById(cfg.fsResetId),
      view: view, getHi: function () { return n - 1; }, getMinSpan: function () { return MINSPAN; },
      getGeom: function (isFs) { return isFs ? gFs : gMain; },
      onHover: function (idx) { hover = idx; },
      onClick: function (p) { pinned = p.idx; hover = -1; return false; },
      onReset: function () { view.a = 0; view.b = n - 1; hover = -1; pinned = -1; },
      onViewport: function () { rangeCtrl.sync(); },
      redraw: redraw
    });
    var legend = document.getElementById(cfg.legendId);
    if (legend) {
      Array.prototype.forEach.call(legend.querySelectorAll('button[data-key]'), function (btn) {
        var L = lines.filter(function (x) { return x.key === btn.getAttribute('data-key'); })[0];
        if (!L) return;
        btn.addEventListener('click', function () {
          L.on = !L.on;
          btn.classList.toggle('off', !L.on);
          btn.setAttribute('aria-pressed', L.on ? 'true' : 'false');
          redraw();
        });
      });
    }
    redraw();
  }
  initChart({
    dataId: 'icTopData', canvasId: 'icTopCanvas', tipId: 'icTopTip',
    fsId: 'icTopFs', fsCanvasId: 'icTopFsCanvas', fsTipId: 'icTopFsTip',
    fsCloseId: 'icTopFsClose', fsResetId: 'icTopFsReset',
    rangeId: 'icTopRange', legendId: 'icTopLegend'
  });
  initChart({
    dataId: 'rfData', canvasId: 'rfCanvas', tipId: 'rfTip',
    fsId: 'rfFs', fsCanvasId: 'rfFsCanvas', fsTipId: 'rfFsTip',
    fsCloseId: 'rfFsClose', fsResetId: 'rfFsReset',
    rangeId: 'rfRange', legendId: 'rfLegend'
  });
  var liveBtn = document.getElementById('icLiveBtn');
  var liveSnap = document.getElementById('icLiveSnap');
  function loadLiveBasis() {
    if (!liveSnap || !window.fetch) return;
    if (liveBtn) liveBtn.disabled = true;
    fetch('/ic-live-basis', { cache: 'no-store' })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (!d || !d.ok) {
          liveSnap.textContent = '盘中实时贴水：当前非交易时段或行情接口暂不可用';
          return;
        }
        var sideTxt = d.side === 'far' ? '季月' : '下月';
        liveSnap.innerHTML = '盘中实时（' + d.ts + ' · 现货 ' + d.spot.toFixed(2) + '）：' +
          '下月 <b>' + d.near.code + '</b>（剩' + d.near.days + '天，贴 ' +
          (d.near.pts >= 0 ? '+' : '') + d.near.pts.toFixed(1) + ' 点 / 年化 ' + d.near.ann.toFixed(2) + '%）vs ' +
          '季月 <b>' + d.far.code + '</b>（剩' + d.far.days + '天，贴 ' +
          (d.far.pts >= 0 ? '+' : '') + d.far.pts.toFixed(1) + ' 点 / 年化 ' + d.far.ann.toFixed(2) + '%），' +
          '实时斜率 <b>' + (d.slope >= 0 ? '+' : '') + d.slope.toFixed(2) + 'pp</b>（实时指向 ' + sideTxt + ' ' + d.pick + '）';
      })
      .catch(function () {
        if (liveSnap) liveSnap.textContent = '盘中实时贴水：拉取失败';
      })
      .finally(function () {
        if (liveBtn) liveBtn.disabled = false;
      });
  }
  if (liveBtn) {
    liveBtn.addEventListener('click', loadLiveBasis);
  }
})();
"""


def render_block(series):
    """生成滚期指完整 HTML 板块：顶部为滚 IC 贴水超额与最小保证金策略，下方为四品种对比。"""
    if not series:
        return ""
    top_html = _render_top_section(series.get("ic_top"))

    dates = series["dates"]
    legend = "".join(
        '<button type="button" data-key="{k}" aria-pressed="true" style="--sw:{c}">'
        '<i></i>{label}<em>{s:+.1f}%</em></button>'.format(
            k=k, c=COLORS[k], label=series["lines"][k]["label"], s=series["lines"][k]["ret"])
        for k in series["order"])

    cash_desc = " / ".join(
        "{} ¥{:,.0f}".format(k, series["lines"][k].get("notional0", 0.0))
        for k in series["order"]
    )
    blowups = series.get("blowups") or []
    if blowups:
        b_txt = "、".join("{} 于 {} 最低跌至 {:.1f}".format(
            b["code"], b["date"], b["min_val"]) for b in blowups)
        risk_cls = "rf-risk"
        risk = (
            "<b>保证金与穿仓警示</b>"
            "<div>历史窗口内 {} 曾触发 12% 维持保证金强平或权益转负，账户强平后冻结权益不再复活。</div>"
            "<div class=\"warn\">已计每腿 1.0 点滑点与 12% 维持保证金强平，未模拟盘中瞬时穿仓与大资金冲击。</div>"
        ).format(b_txt)
    else:
        risk_cls = "rf-risk is-safe"
        risk = (
            "<b>等杠杆全额基准说明（起点 1.0× · 物理 1 手 · 零强平）</b>"
            "<div>四品种均按各自共同起点 1 手合约名义价值配足 1.0× 全额本金（{}），净值统一以 100 起点同图对比；"
            "全周期零强平、不叠加闲置保证金利息，纯粹反映「指数涨跌 + 贴水展期 Alpha − 换月摩擦」。</div>"
            "<div class=\"warn\">注：若实盘额外加杠杆或叠配 ETF（Return Stacking），请参考「永久增强」页的双池与 18% 提保风控测算。</div>"
        ).format(cash_desc)

    note = ("共同窗口 {start} → {end}（{pts} 个交易日，受 IM 2022-07-22 上市限制）· "
            "每品种物理 1 手真实月合约，各自按起点名义价值配足 1.0× 全额现金（{cash_desc}），单边手续费万 {fee:.2f}（IC/IM 乘数 200、IF/IH 300）· "
            "期限结构斜率择时 + 提前 {ed} 自然日换月（距到期 ≤ {ed} 天收盘平旧开新；候选季月年化贴水 − 下月年化贴水 ≥ {st:+.1f}% 选季月，否则选下月，零历史窗口、无未来函数；每腿 1.0 点滑点 + 12% 维持保证金强平校验）· "
            "不叠加闲置资金利息；年化按日历天 CAGR；波动率与夏普按固定初始本金日盈亏率（无风险利率 {rf:.0f}%）计。").format(
                start=dates[0], end=dates[-1], pts=len(dates), cash_desc=cash_desc,
                ed=series.get("early_days", EARLY_DAYS), st=series.get("slope_thresh", SLOPE_THRESH),
                fee=series["fee_rate"] * 10000, rf=series["rf"])
    chart = (
        '<div class="rf-chart" id="rfChart">'
        '<canvas id="rfCanvas" role="img" aria-label="四品种滚期指净值对比：滚轮或双指缩放，点击曲线锁定当日读数"></canvas>'
        '<div class="pf-tip" id="rfTip"></div></div>'
        '<div class="rf-hint">点击上方品种胶囊隐藏/显示曲线 · 滚轮/双指缩放 · 拖动平移 · 双击复位 · 点击空白全屏</div>'
        '<div class="rf-fs" id="rfFs" hidden>'
        '<div class="rf-fs-bar"><span>滚期指走势 · 全屏</span>'
        '<button type="button" id="rfFsReset">复位</button>'
        '<button type="button" id="rfFsClose">关闭 ✕</button></div>'
        '<div class="rf-fs-body"><canvas id="rfFsCanvas"></canvas><div class="pf-tip" id="rfFsTip"></div></div>'
        '</div>'
        '<script type="application/json" id="rfData">' + _chart_payload(series) + '</script>'
        '<script>' + RF_CHART_JS + '</script>'
    )
    head = '<div class="rf-head"><b>滚期指四品种对比</b><span>IC / IF / IH / IM 起点 1.0× 全额本金（物理 1 手）· {} → {}</span></div>'.format(
        dates[0], dates[-1])
    range_bar = (
        '<div class="pm-range" id="rfRange" role="group" aria-label="时间区间">'
        '<button type="button" data-span="1y">近1年</button>'
        '<button type="button" data-span="3y">近3年</button>'
        '<button type="button" data-span="all" class="on">全部</button></div>'
    )
    bottom_html = (
        '<section class="rf-panel">'
        + head +
        '<div class="rf-ctrl">'
        '<div class="rf-legend" id="rfLegend" role="group" aria-label="曲线显示控制">' + legend + '</div>'
        + range_bar + '</div>'
        + chart
        + _metric_cards(series) +
        '<div class="' + risk_cls + '">' + risk + '</div>'
        '<div class="rf-spec"><div class="rf-spec-card"><b>① 第一性原理</b><p>以 1.0× 全额或 50% 最小保证金持续滚动做多股指期货，纯粹赚取“指数 Beta + 深度贴水展期 Alpha − 换月摩擦”（本页不叠加闲置现金利息）。</p></div><div class="rf-spec-card"><b>② 四线对比与跨品种基准</b><p>顶部同窗对比中证 500、滚 IC 1.0×、最小保证金（50% 本金双速防线）与估值共振版（真 5 年分位 + 贴水共振），下方横向对照 IC / IF / IH / IM 四品种物理 1 手表现。</p></div><div class="rf-spec-card"><b>③ 保证金与风控纪律</b><p>按期限结构斜率提前 3 日换月，计入万 0.23 手续费与每腿 1.0 点滑点；最小保证金线按 18% 提保 + 4.5σ 动态水位线与 MA200/MA20 双速防线严控强平底线。</p></div><div class="rf-spec-card"><b>④ 实证与口径边界</b><p>强平校验采用收盘盯市口径（不含盘中瞬间极端穿仓）；物理 1 手门槛高，实盘须与账户总资金及整数手约束匹配。</p></div></div>'
        '<div class="rf-note"><b>回测口径：</b>' + note + '</div>'
        '</section>'
    )
    return top_html + bottom_html


if __name__ == "__main__":
    s = compute(force=True)
    if not s:
        print("compute FAILED")
        raise SystemExit(1)
    top = s.get("ic_top")
    if top:
        print("IC 顶部全历史 {} → {} ({} 点)".format(top["start"], top["end"], top["points"]))
        for k in TOP_ORDER:
            L = top["lines"][k]
            print("  {:<8} 累计 {:>7.2f}%  年化 {:>7s}  回撤 {:>7.2f}%  夏普 {:>5.2f}".format(
                k, L["ret"], _fmt_pct(L["ann"]), L["mdd"], L["sharpe"]))
    print("共同窗口 {} → {} ({} 点)".format(s["start"], s["end"], s["points"]))
    for k in ORDER:
        L = s["lines"][k]
        print("{:<3} 本金 ¥{:>9,.0f}  累计 {:>8.2f}%  年化 {:>8s}  回撤 {:>7.2f}%  波动 {:>6.2f}%  夏普 {:>5.2f}  换手 {:>3d}  费 {:>8.0f}  强平={}".format(
            k, L["notional0"], L["ret"], _fmt_pct(L["ann"]), L["mdd"], L["vol"], L["sharpe"], L["n_rolls"], L["fee_total"], L["liquidated"]))
