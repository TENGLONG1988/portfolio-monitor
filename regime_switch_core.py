#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""低谷轮动策略引擎（/regime）：常态持有股息率策略 D8，中证 500 进入低谷区切换至「滚 IC + 场内永久组合双池」。

第一性原理设计（红蓝对抗有条件放行版 · 严格因果、零未来函数、T+1 执行）：
1. 两种运行态：
   - 防守态（DIVIDEND，常态）：满仓执行股息率策略 D8（高股息防守复利）。
   - 进攻态（IC_DUAL，低谷）：按当期总资金独立复位 1.0× 名义切入「IC + 场内永久投资组合双池 v1」
     （35% 期货保证金池 + 65% 场内永久投资组合，15% 公司保证金、波动率自适应目标水位、T+1 严格交收、零快赎限额死穴）。
2. 严格因果的进出场判定（仅用 <= t 日已收盘数据）：
   - 入场（A2 升级版）：满足预热期（>=250 日）与退出冷却期（>=60 交易日）后，
     满足「中证 500 5Y 滚动分位 <= 25% 且 近 3 日 IC 季月年化贴水中位数 >= 8.0%」，或触发极端深坑兜底「5Y 分位 <= 10%」。
   - 出场（E3a 右侧均线止盈）：持有至少 20 交易日后，一旦中证 500 站上「5Y 滚动分位 >= 65%」即打开右侧止盈开关；
     此后中证 500 收盘跌破「60 日均线（MA60）」触发退出。
3. 物理执行、保守摩擦与现实放行门：
   - t 日收盘触发信号，严格于次一交易日 t+1 收盘执行换仓（零同日收盘前视）；
   - 每次完整切换扣除 0.50% 保守双边摩擦（覆盖股息率卖出冲击/印花税 + QDII ETF 溢价 + IC 建仓滑点）；
   - 页面显式输出「相对纯股息率 D8 净超额」与「逐轮进攻窗口 IC 双池 vs 同期股息率 D8 胜率」，供实盘证伪核验。
"""
import datetime
import html as _html
import json
import os
import sys

_BASE = os.path.dirname(os.path.abspath(__file__))
if _BASE not in sys.path:
    sys.path.insert(0, _BASE)

import dividend_core as dvc
import dual_pool_core as dpc
import futures_engine as fe
import permanent_core as pc
import roll_futures_core as rfc
from cache_io import TTLCache
from metrics import RF, nav_stats

PCT_WIN = 1250           # 5 年滚动价格分位窗口（交易日）
MA_WIN = 60              # 右侧趋势止盈均线窗口（60 日均线）
BASIS_MED_WIN = 3        # 入场 IC 季月年化贴水中位数窗口（过滤单日尾盘毛刺）
MIN_WARMUP = 250         # 最少 1 年预热期
ENTER_PCT = 0.25         # 入场：中证 500 5 年滚动分位 <= 25%
ENTER_BASIS_ANN = 8.0    # 入场：近 3 日 IC 季月年化贴水中位数 >= 8.0%
EXTREME_PCT = 0.10       # 极端深坑兜底：5 年分位 <= 10% 无条件入场
EXIT_ARM_PCT = 0.65      # 出场启动开关：5 年分位 >= 65% 开启右侧 MA60 跟踪
MIN_HOLD_DAYS = 20       # 最小持仓天数（防入场初期噪声）
COOLDOWN_DAYS = 60       # 退出后冷却期（交易日，约 1 季度）
SWITCH_FRICTION = 0.0050 # 单次完整切换保守双边摩擦（0.50%）

_CACHE = TTLCache(ttl=1800)

RS_CSS = """
<style>
.rs-panel{--rs-main:#0038d1;--rs-div:#047857;--rs-dual:#b45309;--rs-perm:#64748b;
background:var(--card);border:1px solid var(--line);border-radius:8px;
padding:18px 20px;margin-bottom:16px;box-shadow:var(--shadow)}
html[data-theme="dark"] .rs-panel{--rs-main:#6b9eff;--rs-div:#34d399;--rs-dual:#fbbf24;--rs-perm:#94a3b8}
.rs-head{margin-bottom:14px;padding-bottom:12px;border-bottom:1px solid var(--line);
display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px}
.rs-head b{font-size:var(--text-heading);font-weight:680;letter-spacing:-.015em;color:var(--ink);
display:inline-flex;align-items:center;gap:9px}
.rs-head b::before{content:"";width:3.5px;height:16px;border-radius:2px;background:var(--futu);display:inline-block}
.rs-head span{font:400 var(--text-sm)/1.3 var(--num);color:var(--muted);font-variant-numeric:tabular-nums}
.rs-hero{display:grid;grid-template-columns:1.4fr repeat(4,1fr);gap:10px;margin-bottom:12px;
padding:14px 16px;border-radius:7px;border:1px solid var(--line);background:var(--surface)}
.rs-hero.is-offense{border-left:4px solid var(--over);background:var(--soft-bad)}
.rs-hero.is-defense{border-left:4px solid var(--under);background:var(--soft-ok)}
.rs-state{display:flex;flex-direction:column;justify-content:center;gap:4px}
.rs-state small{font-size:12px;color:var(--muted);font-weight:550}
.rs-state strong{font-size:16px;font-weight:720;color:var(--ink)}
.rs-hero.is-offense .rs-state strong{color:var(--over)}
.rs-hero.is-defense .rs-state strong{color:var(--under)}
.rs-kpi{display:flex;flex-direction:column;justify-content:center;gap:3px;padding-left:10px;border-left:1px solid var(--line)}
.rs-kpi span{font-size:12px;color:var(--muted)}
.rs-kpi b{font:700 15px/1.2 var(--num);color:var(--ink);font-variant-numeric:tabular-nums}
.rs-kpi em{font-size:11.5px;font-style:normal;color:var(--muted)}
.rs-gate{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:10px;
padding:10px 14px;border-radius:7px;border:1px solid var(--line);background:var(--surface);
margin-bottom:14px;font-size:12.5px;font-variant-numeric:tabular-nums}
.rs-gate.pass{border-left:3.5px solid var(--under)}
.rs-gate.fail{border-left:3.5px solid var(--over);background:var(--soft-bad)}
.rs-gate b{color:var(--ink);font-weight:680}
.rs-gate .up{color:var(--over);font-weight:700}
.rs-gate .down{color:var(--under);font-weight:700}
.rs-ctrl{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;margin:4px 0 12px}
.rs-legend{display:flex;gap:8px;flex-wrap:wrap}
.rs-legend button{display:inline-flex;align-items:center;gap:7px;background:var(--surface);
border:1px solid var(--line-strong);border-radius:6px;padding:5px 11px;font-size:var(--text-sm);font-weight:600;
color:var(--ink);cursor:pointer;font-variant-numeric:tabular-nums;transition:border-color .16s,opacity .16s}
.rs-legend button:hover{border-color:var(--sw)}
.rs-legend button i{width:8px;height:8px;border-radius:2px;background:var(--sw);flex-shrink:0}
.rs-legend button em{font:700 var(--text-sm)/1.2 var(--num);font-style:normal;color:var(--sw);margin-left:2px}
.rs-legend button.off{opacity:.36;filter:grayscale(.4)}
.rs-chart{margin:4px 0 2px;position:relative}
.rs-chart canvas{display:block;width:100%;height:320px;touch-action:none}
.rs-hint{color:var(--faint2);font-size:var(--text-sm);margin:6px 0 14px}
.rs-metrics{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px;margin:0 0 16px}
.rs-mcard{border:1px solid var(--line);border-top:2.5px solid var(--sw);border-radius:7px;padding:12px 14px;background:var(--surface)}
.rs-mhead{display:flex;align-items:center;gap:7px;font-size:var(--text-sm);font-weight:700;color:var(--ink);
margin-bottom:8px;padding-bottom:6px;border-bottom:1px solid var(--line)}
.rs-mhead i{width:8px;height:8px;border-radius:2px;background:var(--sw);flex-shrink:0}
.rs-mrow{display:flex;justify-content:space-between;align-items:baseline;padding:3px 0;font-size:12.5px;border-bottom:1px solid var(--line)}
.rs-mrow:last-child{border-bottom:0}
.rs-mrow span{color:var(--muted)}
.rs-mrow em{font:700 12.5px/1.2 var(--num);font-style:normal;color:var(--ink);font-variant-numeric:tabular-nums}
.rs-mrow em.up{color:var(--over)}
.rs-mrow em.down{color:var(--under)}
.rs-sec-title{font-size:var(--text-body);font-weight:680;color:var(--ink);margin:14px 0 8px}
.rs-tbl-wrap{overflow-x:auto;border:1px solid var(--line);border-radius:7px;background:var(--surface);margin-bottom:14px}
.rs-tbl{width:100%;border-collapse:collapse;font-size:12.5px;font-variant-numeric:tabular-nums}
.rs-tbl th,.rs-tbl td{padding:8px 10px;text-align:left;border-bottom:1px solid var(--line);white-space:nowrap}
.rs-tbl th{background:var(--card);color:var(--muted);font-weight:620}
.rs-tbl tr:last-child td{border-bottom:0}
.rs-tag{display:inline-block;padding:2px 7px;border-radius:4px;font-size:11.5px;font-weight:650}
.rs-tag.to-offense{background:var(--soft-bad);color:var(--over)}
.rs-tag.to-defense{background:var(--soft-ok);color:var(--under)}
.rs-note{color:var(--muted);font-size:var(--text-sm);margin-top:12px;padding-top:12px;border-top:1px solid var(--line);line-height:1.72}
.rs-note b{color:var(--strong);font-weight:620}
.rs-warn{background:var(--soft-bad);border:1px solid var(--alert-line);border-left:3.5px solid var(--over);
border-radius:7px;padding:12px 16px;font-size:var(--text-sm);color:var(--strong);line-height:1.68;margin-bottom:12px}
.rs-fs{position:fixed;inset:0;z-index:9999;background:var(--bg);padding:16px 20px;display:flex;flex-direction:column;overflow:auto}
.rs-fs[hidden]{display:none}
.rs-fs-bar{display:flex;align-items:center;gap:10px;padding-bottom:12px;font-size:var(--text-body);font-weight:660;color:var(--ink)}
.rs-fs-bar>span{margin-right:auto}
.rs-fs-bar button{background:var(--surface);color:var(--strong);border:1px solid var(--line-strong);
border-radius:6px;padding:5px 12px;font-size:var(--text-sm);font-weight:580;cursor:pointer;margin-left:8px}
.rs-fs-body{flex:1;position:relative;min-height:320px}
.rs-fs-body canvas{width:100%;height:100%;display:block;touch-action:none}
@media(max-width:960px){.rs-hero{grid-template-columns:repeat(2,1fr)}.rs-metrics{grid-template-columns:repeat(2,1fr)}}
@media(max-width:640px){.rs-panel{padding:14px 12px}.rs-hero,.rs-metrics{grid-template-columns:1fr}.rs-kpi{padding-left:0;border-left:0;border-top:1px solid var(--line);padding-top:6px}.rs-chart canvas{height:240px}}
</style>
"""


def _esc(s):
    return _html.escape(str(s or ""), quote=True)


def _median(vals):
    if not vals:
        return None
    s = sorted(vals)
    m = len(s) // 2
    return s[m] if len(s) % 2 == 1 else (s[m - 1] + s[m]) / 2.0


def compute_regime_signals(spot_map, dates, ic_ann_disc_map=None,
                           pct_win=PCT_WIN, ma_win=MA_WIN,
                           basis_med_win=BASIS_MED_WIN, min_warmup=MIN_WARMUP,
                           enter_pct=ENTER_PCT, enter_basis_ann=ENTER_BASIS_ANN,
                           extreme_pct=EXTREME_PCT, exit_arm_pct=EXIT_ARM_PCT,
                           min_hold_days=MIN_HOLD_DAYS, cooldown_days=COOLDOWN_DAYS):
    """基于中证 500 现货与 IC 季月贴水序列，严格因果输出每日指标与目标状态（零未来函数）。

    返回 (daily_meta, signal_events):
    - daily_meta[i] = {date, spot, pct_5y, lookback_days, ma60, basis_med3, armed_exit, target_regime}
    - signal_events = [{signal_idx, signal_date, from_regime, to_regime, reason, spot, pct_5y, ma60, basis_med3, lookback_days}]
    """
    ic_ann_disc_map = ic_ann_disc_map or {}
    vals = [float(spot_map[d]) for d in dates]
    discs = [ic_ann_disc_map.get(d) for d in dates]

    daily_meta = []
    signal_events = []
    regime = "DIVIDEND"
    armed_exit = False
    enter_idx = -9999
    last_exit_idx = -9999

    for i, d in enumerate(dates):
        v = vals[i]
        win_pct = vals[max(0, i - pct_win + 1): i + 1]
        lookback_days = len(win_pct)
        pct_5y = sum(1 for x in win_pct if x <= v) / lookback_days

        win_ma = vals[max(0, i - ma_win + 1): i + 1]
        ma60 = sum(win_ma) / len(win_ma)

        win_b = [x for x in discs[max(0, i - basis_med_win + 1): i + 1] if x is not None]
        basis_med3 = _median(win_b)

        if i >= min_warmup:
            if regime == "DIVIDEND":
                if (i - last_exit_idx) >= cooldown_days:
                    cond_basis = (pct_5y <= enter_pct and basis_med3 is not None and basis_med3 >= enter_basis_ann)
                    cond_extreme = (pct_5y <= extreme_pct)
                    if cond_basis or cond_extreme:
                        reason = (
                            "5Y≤{:.0f}%且3日贴水中位≥{:.0f}%".format(enter_pct * 100, enter_basis_ann)
                            if cond_basis else
                            "极端深坑兜底(5Y≤{:.0f}%)".format(extreme_pct * 100)
                        )
                        signal_events.append({
                            "signal_idx": i, "signal_date": d,
                            "from_regime": "DIVIDEND", "to_regime": "IC_DUAL",
                            "reason": reason,
                            "spot": v, "pct_5y": pct_5y, "ma60": ma60,
                            "basis_med3": basis_med3, "lookback_days": lookback_days,
                        })
                        regime = "IC_DUAL"
                        armed_exit = False
                        enter_idx = i
            else:
                if (i - enter_idx) >= min_hold_days:
                    if (not armed_exit) and pct_5y >= exit_arm_pct:
                        armed_exit = True
                    if armed_exit and v < ma60:
                        signal_events.append({
                            "signal_idx": i, "signal_date": d,
                            "from_regime": "IC_DUAL", "to_regime": "DIVIDEND",
                            "reason": "过5Y≥{:.0f}%后破MA{:d}".format(exit_arm_pct * 100, ma_win),
                            "spot": v, "pct_5y": pct_5y, "ma60": ma60,
                            "basis_med3": basis_med3, "lookback_days": lookback_days,
                        })
                        regime = "DIVIDEND"
                        armed_exit = False
                        last_exit_idx = i

        daily_meta.append({
            "date": d, "spot": v,
            "pct_5y": pct_5y, "lookback_days": lookback_days,
            "ma60": ma60, "basis_med3": basis_med3,
            "armed_exit": armed_exit, "target_regime": regime,
        })
    return daily_meta, signal_events


def simulate_regime_switch(dates, spot_map, div_nav_map, dual_nav_map,
                           ic_ann_disc_map=None, switch_friction=SWITCH_FRICTION,
                           dual_leg_runner=None, **signal_kwargs):
    """严格 T+1 执行的低谷轮动回测内核（零未来函数 + 0.50% 双边切换摩擦 + 每轮独立 1.0× 仓位复位）。

    执行时序：
    - 日期 t 收盘计算信号；
    - 若 t-1 日收盘触发切换，则在 t 日收盘扣除 switch_friction 并完成切仓
      （t 日当天赚的仍是旧态的收益，从 t+1 日起赚新态收益）；
    - 当提供 dual_leg_runner(start_d, end_d) 时，每轮进攻区间独立按当期总资金复位 1.0× 名义 IC 双池，
      消除多年连续回测中单手合约名义杠杆衰减失真。
    """
    ic_ann_disc_map = ic_ann_disc_map or {}
    daily_meta, sig_events = compute_regime_signals(
        spot_map, dates, ic_ann_disc_map=ic_ann_disc_map, **signal_kwargs
    )
    sig_by_idx = {e["signal_idx"]: e for e in sig_events}

    n = len(dates)
    div_norm = [div_nav_map[d] / div_nav_map[dates[0]] * 100.0 for d in dates]
    dual_norm = [dual_nav_map[d] / dual_nav_map[dates[0]] * 100.0 for d in dates]

    # 先按严格 T+1 确定全部执行事件与每轮进攻区间 [exec_enter, exec_exit]
    active = "DIVIDEND"
    pending_ev = None
    exec_events = []
    regime_path = []
    offense_spans = []  # [(enter_idx, exit_idx_or_last, closed_bool, enter_ev, exit_ev_or_None)]
    cur_span_start = None
    cur_enter_ev = None

    for i, d in enumerate(dates):
        if pending_ev is not None:
            ev_rec = {
                "signal_date": pending_ev["signal_date"],
                "exec_date": d,
                "exec_idx": i,
                "from": pending_ev["from_regime"],
                "to": pending_ev["to_regime"],
                "reason": pending_ev["reason"],
                "spot": round(pending_ev["spot"], 1),
                "pct_5y": round(pending_ev["pct_5y"] * 100.0, 1),
                "ma60": round(pending_ev["ma60"], 1),
                "basis_med3": round(pending_ev["basis_med3"], 1) if pending_ev["basis_med3"] is not None else None,
                "lookback_days": pending_ev["lookback_days"],
            }
            exec_events.append(ev_rec)
            active = pending_ev["to_regime"]
            if active == "IC_DUAL":
                cur_span_start = i
                cur_enter_ev = ev_rec
            elif cur_span_start is not None:
                offense_spans.append((cur_span_start, i, True, cur_enter_ev, ev_rec))
                cur_span_start = None
                cur_enter_ev = None
            pending_ev = None

        regime_path.append(active)
        if i in sig_by_idx:
            pending_ev = sig_by_idx[i]

    if cur_span_start is not None:
        offense_spans.append((cur_span_start, n - 1, False, cur_enter_ev, None))

    # 为每轮进攻窗口构建独立 1.0× 复位的日净值映射（若无 runner 则退回 dual_nav_map）
    span_leg_navs = {}   # span_idx -> dict(date -> nav)
    cycle_reports = []
    for sp_idx, (i_ent, i_ext, closed, ent_ev, ext_ev) in enumerate(offense_spans):
        d_ent, d_ext = dates[i_ent], dates[i_ext]
        leg_mdd = None
        leg_draws = None
        leg_max_risk = None
        if dual_leg_runner is not None and i_ext > i_ent:
            leg_res = dual_leg_runner(d_ent, d_ext)
            if leg_res and leg_res.get("nav"):
                leg_dates = dates[i_ent: i_ext + 1]
                leg_map = dict(zip(leg_dates, leg_res["nav"]))
                span_leg_navs[sp_idx] = leg_map
                leg_mdd = round(leg_res["stats"]["mdd"], 1)
                leg_draws = leg_res["l1_draws"]
                leg_max_risk = round(leg_res["max_risk_deg"], 1)
        if sp_idx not in span_leg_navs:
            leg_dates = dates[i_ent: i_ext + 1]
            span_leg_navs[sp_idx] = {d: dual_nav_map[d] for d in leg_dates}

        lm = span_leg_navs[sp_idx]
        ic_ret = (lm[d_ext] / lm[d_ent] - 1.0) * 100.0
        div_ret = (div_nav_map[d_ext] / div_nav_map[d_ent] - 1.0) * 100.0
        fric_pct = (2.0 if closed else 1.0) * switch_friction * 100.0
        net_excess = ic_ret - div_ret - fric_pct
        cycle_reports.append({
            "cycle_no": sp_idx + 1,
            "enter_date": d_ent,
            "exit_date": d_ext if closed else "持仓中",
            "closed": closed,
            "days": i_ext - i_ent,
            "enter_reason": ent_ev["reason"],
            "ic_ret": round(ic_ret, 1),
            "div_ret": round(div_ret, 1),
            "net_excess": round(net_excess, 1),
            "ic_mdd": leg_mdd,
            "ic_draws": leg_draws,
            "ic_max_risk": leg_max_risk,
            "lookback_yrs": round(ent_ev["lookback_days"] / 250.0, 1),
        })

    # 按 T+1 时序合成轮动主净值（进攻日优先使用当轮独立复位净值）
    day_to_span = {}
    for sp_idx, (i_ent, i_ext, _, _, _) in enumerate(offense_spans):
        for k in range(i_ent + 1, i_ext + 1):
            day_to_span[k] = sp_idx

    exec_idx_set = {e["exec_idx"] for e in exec_events}
    rot_nav = [100.0] * n
    offense_days = sum(1 for x in regime_path if x == "IC_DUAL")

    for i in range(1, n):
        d, prev_d = dates[i], dates[i - 1]
        if i in day_to_span:
            lm = span_leg_navs[day_to_span[i]]
            r_t = lm[d] / lm[prev_d] - 1.0
        else:
            r_t = div_nav_map[d] / div_nav_map[prev_d] - 1.0
        rot_nav[i] = rot_nav[i - 1] * (1.0 + r_t)
        if i in exec_idx_set:
            rot_nav[i] *= (1.0 - switch_friction)

    rot_st = nav_stats(rot_nav, dates, rf=RF)
    div_st = nav_stats(div_norm, dates, rf=RF)
    dual_st = nav_stats(dual_norm, dates, rf=RF)

    wins = sum(1 for c in cycle_reports if c["net_excess"] > 0)
    ann_alpha = round((rot_st["ann"] or 0.0) - (div_st["ann"] or 0.0), 2)
    sharpe_diff = round((rot_st["sharpe"] or 0.0) - (div_st["sharpe"] or 0.0), 2)
    gate_pass = (
        ann_alpha >= 1.5
        and sharpe_diff >= 0.0
        and (len(cycle_reports) == 0 or wins * 2 > len(cycle_reports))
    )

    latest_meta = daily_meta[-1]
    return {
        "dates": dates,
        "start": dates[0],
        "end": dates[-1],
        "points": n,
        "rot_nav": rot_nav,
        "div_nav": div_norm,
        "dual_nav": dual_norm,
        "rot_stats": rot_st,
        "div_stats": div_st,
        "dual_stats": dual_st,
        "events": exec_events,
        "cycles": cycle_reports,
        "reality_gate": {
            "pass": gate_pass,
            "ann_alpha": ann_alpha,
            "sharpe_diff": sharpe_diff,
            "wins": wins,
            "total": len(cycle_reports),
        },
        "pending_signal": pending_ev,
        "regime_path": regime_path,
        "offense_pct": round(offense_days / max(1, n) * 100.0, 1),
        "defense_pct": round((n - offense_days) / max(1, n) * 100.0, 1),
        "latest": {
            "date": latest_meta["date"],
            "active_regime": active,
            "target_regime": latest_meta["target_regime"],
            "armed_exit": latest_meta["armed_exit"],
            "spot": round(latest_meta["spot"], 1),
            "pct_5y": round(latest_meta["pct_5y"] * 100.0, 1),
            "ma60": round(latest_meta["ma60"], 1),
            "basis_med3": round(latest_meta["basis_med3"], 1) if latest_meta["basis_med3"] is not None else None,
            "lookback_days": latest_meta["lookback_days"],
        },
    }


def _compute_uncached():
    rf_cache = rfc._load_cache()
    if not rf_cache:
        rf_res = rfc.compute()
        rf_cache = rfc._load_cache() if rf_res else None
    perm = pc.compute()
    if not rf_cache or not perm:
        return None
    perm_navs = pc.read_json(pc._NAV_CACHE)["navs"]
    div = dvc.compute()

    ic_data = rf_cache.get("IC") or {}
    fut, spot = ic_data.get("fut") or {}, ic_data.get("spot") or {}
    meta = fe.build_meta("IC", fut)
    if not fut or not spot or not meta:
        return None

    perm_common = set.intersection(*[set(perm_navs[c]) for c in dpc.PERM_CODES])
    ic_valid = {
        d for d in (set(spot) & perm_common)
        if fe.candidates(fut, spot, meta, d, datetime.date.fromisoformat(d))
    }

    all_ic_dates = sorted(ic_valid)
    if len(all_ic_dates) < 260:
        return None
    near, far, _, qmap = fe.gap_signals(fut, spot, meta, all_ic_dates, fe.WINDOW)

    # 计算每日 IC 季月年化贴水率（严格仅用当日已收盘远月/季月合约，零未来函数）
    ic_ann_disc = {}
    for d in all_ic_dates:
        f_code = far.get(d) or near.get(d)
        fp = fe._close_of(fut.get(f_code, {}).get(d)) if f_code else None
        sp = spot.get(d)
        dl = (meta[f_code] - datetime.date.fromisoformat(d)).days if f_code in meta else 0
        if fp and sp and dl > 0:
            ic_ann_disc[d] = fe.ann_discount(sp, fp, dl)

    # 若股息率缓存未就绪，fail-closed 返回明确降级状态（不造假净值）
    if not div or not div.get("dates") or not div.get("values"):
        daily_meta, _ = compute_regime_signals(spot, all_ic_dates, ic_ann_disc_map=ic_ann_disc)
        lt = daily_meta[-1]
        return {
            "ready": False,
            "end": lt["date"],
            "reason": "股息率策略（/dividend）底层缓存尚未就绪，暂不生成轮动净值（请先访问「股息率策略」页完成预热）。",
            "latest": {
                "date": lt["date"],
                "active_regime": lt["target_regime"],
                "target_regime": lt["target_regime"],
                "armed_exit": lt["armed_exit"],
                "spot": round(lt["spot"], 1),
                "pct_5y": round(lt["pct_5y"] * 100.0, 1),
                "ma60": round(lt["ma60"], 1),
                "basis_med3": round(lt["basis_med3"], 1) if lt["basis_med3"] is not None else None,
                "lookback_days": lt["lookback_days"],
            },
        }

    div_map = dict(zip(div["dates"], div["values"]))
    common_dates = sorted(d for d in all_ic_dates if d in div_map)
    if len(common_dates) < 260:
        return None

    # 1) 全周期连续 IC 双池 v1 基准（对比用）
    dual_res = dpc.simulate_dual_pool(
        "IC", fut, spot, meta, perm_navs, common_dates, near, far, qmap,
        capital_ratio=1.0, use_bridge=False, dynamic_target=True, use_iv_linkage=False,
    )
    if not dual_res:
        return None
    dual_map = dict(zip(common_dates, dual_res["nav"]))

    # 2) 每轮进攻窗口独立按 1.0× 总资金复位模拟 IC 双池 v1（与实盘建仓 100% 对齐）
    def _run_ic_leg(start_d, end_d):
        sub_d = [d for d in common_dates if start_d <= d <= end_d]
        if len(sub_d) < 2:
            return None
        return dpc.simulate_dual_pool(
            "IC", fut, spot, meta, perm_navs, sub_d, near, far, qmap,
            capital_ratio=1.0, use_bridge=False, dynamic_target=True, use_iv_linkage=False,
        )

    # 3) 纯永久组合基准（同窗口）
    sh0 = {c: dpc.PERM_WEIGHTS[c] / perm_navs[c][common_dates[0]] for c in dpc.PERM_CODES}
    perm_norm = [sum(sh0[c] * perm_navs[c][d] for c in dpc.PERM_CODES) * 100.0 for d in common_dates]
    perm_stats = nav_stats(perm_norm, common_dates, rf=RF)

    sim = simulate_regime_switch(
        common_dates, spot, div_map, dual_map,
        ic_ann_disc_map=ic_ann_disc,
        switch_friction=SWITCH_FRICTION,
        dual_leg_runner=_run_ic_leg,
    )
    sim["ready"] = True
    sim["perm_nav"] = perm_norm
    sim["perm_stats"] = perm_stats
    sim["dual_meta"] = {
        "max_risk_deg": dual_res["max_risk_deg"],
        "l1_draws": dual_res["l1_draws"],
        "recycles": dual_res["recycles"],
        "liquidated": dual_res["liquidated"],
        "stale_pos_days": dual_res.get("stale_pos_days", 0),
    }
    return sim


def compute(force=False):
    """产出低谷轮动策略回测与当日信号（线程安全 TTL 缓存）。"""
    return _CACHE.get_or_compute(_compute_uncached, force=force)


RS_CHART_JS = r"""
(function () {
  var C = window.PMChart;
  var el = document.getElementById('rsData');
  if (!C || !el || !window.CanvasRenderingContext2D) return;
  var D;
  try { D = JSON.parse(el.textContent); } catch (e) { return; }
  var dates = D.d || [], lines = D.lines || [], n = dates.length;
  if (!n) return;
  lines.forEach(function (L) { L.on = true; });
  var main = document.getElementById('rsCanvas');
  var tip = document.getElementById('rsTip');
  var fs = document.getElementById('rsFs');
  var fsCanvas = document.getElementById('rsFsCanvas');
  var fsTip = document.getElementById('rsFsTip');
  if (!main) return;
  var host = main.closest('.rs-panel') || document.documentElement;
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
    var reg = D.reg || [];
    ctx.save();
    ctx.fillStyle = 'rgba(220, 38, 38, 0.065)';
    var runStart = -1;
    for (var i = i0; i <= i1; i++) {
      if (reg[i] === 1 && runStart < 0) runStart = i;
      if ((reg[i] !== 1 || i === i1) && runStart >= 0) {
        var endIdx = (reg[i] === 1 && i === i1) ? i : (i - 1);
        var x1 = X(runStart), x2 = X(endIdx);
        ctx.fillRect(x1, padT, Math.max(2, x2 - x1), ph);
        runStart = -1;
      }
    }
    ctx.restore();
    ctx.font = '500 10.5px "DIN Alternate",ui-monospace,"SF Mono",Menlo,sans-serif'; ctx.lineWidth = 1;
    for (var v = bd.min; v <= bd.max + bd.step * 0.001; v += bd.step) {
      var gy = Y(v);
      var isZ = Math.abs(v - 100) < 0.01;
      C.drawGridY(ctx, host, gy, padL, w, padR, isZ);
      ctx.fillStyle = isZ ? (C.cv(host, '--strong') || '#475569') : (C.cv(host, '--faint2') || '#64748b');
      ctx.textAlign = 'right'; ctx.textBaseline = 'middle';
      ctx.fillText(C.fmt(v - 100, 0) + '%', padL - 8, gy);
    }
    C.drawXAxis(ctx, host, function (i) { return dates[i]; }, view, i0, i1, w, h, padL, padR, padT, padB, ph, X);
    vis.forEach(function (L, idx) {
      var col = C.cv(host, L.color);
      var pts = [];
      for (var i = i0; i <= i1; i++) pts.push({ x: X(i), y: Y(L.v[i]) });
      if (idx === 0 || vis.length === 1) C.fillArea(ctx, pts, padT + ph, padT, col, 0.10);
      C.strokePts(ctx, pts, col, L.width || 1.9);
      if (i1 === n - 1 && pts.length) C.drawEndDot(ctx, host, pts[pts.length - 1].x, pts[pts.length - 1].y, col, 2.7);
    });
    var ai = hover >= 0 ? hover : pinned;
    if (ai >= i0 && ai <= i1) {
      var hx = X(ai);
      C.drawCrosshair(ctx, host, hx, padT, ph, dates[ai], w, h, padB, padL, padR);
      vis.forEach(function (L) { C.drawFocusDot(ctx, host, hx, Y(L.v[ai]), C.cv(host, L.color), 3.3); });
      var stLbl = reg[ai] === 1 ? '低谷进攻态 · 滚IC+永久双池' : '常态防守态 · 股息率D8';
      var rows = ['<div class="pf-tip-d">' + dates[ai] + ' · ' + stLbl + '</div>'];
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
  var rangeCtrl = C.bindRange(document.getElementById('rsRange'), {
    getHi: function () { return n - 1; }, getDate: function (i) { return dates[i]; },
    view: view, getMinSpan: function () { return MINSPAN; },
    onChange: function () { hover = -1; pinned = -1; redraw(); }
  });
  C.bindInteractive({
    main: main, fs: fs, fsCanvas: fsCanvas,
    fsClose: document.getElementById('rsFsClose'), fsReset: document.getElementById('rsFsReset'),
    view: view, getHi: function () { return n - 1; }, getMinSpan: function () { return MINSPAN; },
    getGeom: function (isFs) { return isFs ? gFs : gMain; },
    onHover: function (idx) { hover = idx; },
    onClick: function (p) { pinned = p.idx; hover = -1; return false; },
    onReset: function () { view.a = 0; view.b = n - 1; hover = -1; pinned = -1; },
    onViewport: function () { rangeCtrl.sync(); }, redraw: redraw
  });
  var legend = document.getElementById('rsLegend');
  if (legend) {
    Array.prototype.forEach.call(legend.querySelectorAll('button[data-key]'), function (btn) {
      var L = lines.filter(function (x) { return x.key === btn.getAttribute('data-key'); })[0];
      if (!L) return;
      btn.addEventListener('click', function () {
        L.on = !L.on; btn.classList.toggle('off', !L.on);
        btn.setAttribute('aria-pressed', L.on ? 'true' : 'false'); redraw();
      });
    });
  }
  redraw();
})();
"""


def _fmt_pct(v):
    return "—" if v is None else "{:+.1f}%".format(v)


def _fmt_ratio(v):
    return "—" if v is None else "{:.2f}".format(v)


def render_block(series):
    """渲染「低谷轮动」完整网页板块（温度计 + 现实放行门净超额面板 + 交互曲线 + 指标卡 + 逐轮超额表 + 切换流水）。"""
    if not series:
        return ""
    lt = series["latest"]
    is_off = (lt["active_regime"] == "IC_DUAL")
    hero_cls = "rs-hero is-offense" if is_off else "rs-hero is-defense"
    if is_off and lt.get("armed_exit"):
        state_txt = "低谷进攻态（右侧止盈监控中 · 破 MA60 退）"
    elif is_off:
        state_txt = "A 股低谷进攻态 · 滚 IC + 永久组合双池"
    else:
        state_txt = "常态防守态 · 股息率策略 D8"

    disc_txt = "{:+.1f}%".format(lt["basis_med3"]) if lt.get("basis_med3") is not None else "—"
    ma_diff = ((lt["spot"] / lt["ma60"] - 1.0) * 100.0) if lt.get("ma60") else 0.0

    hero = (
        '<div class="{cls}">'
        '<div class="rs-state"><small>当前执行状态（截至 {dt}）</small><strong>{st}</strong></div>'
        '<div class="rs-kpi"><span>中证 500 现货</span><b>{sp:,.1f}</b><em>相对 MA60 {md:+.1f}%</em></div>'
        '<div class="rs-kpi"><span>5 年滚动分位</span><b>{pct:.1f}%</b><em>进 ≤25%(兜底10%) / 启退 ≥65%</em></div>'
        '<div class="rs-kpi"><span>IC 季月 3 日中位贴水</span><b>{disc}</b><em>进场共振门槛 ≥ +8.0%</em></div>'
        '<div class="rs-kpi"><span>60 日均线（MA60）</span><b>{ma:,.1f}</b><em>过 65% 后跌破即退</em></div>'
        '</div>'
    ).format(
        cls=hero_cls, dt=_esc(lt["date"]), st=_esc(state_txt),
        sp=lt["spot"], md=ma_diff, pct=lt["pct_5y"], disc=_esc(disc_txt), ma=lt["ma60"],
    )

    if not series.get("ready"):
        return (
            '<section class="rs-panel">'
            '<div class="rs-head"><b>低谷轮动策略（股息率 D8 ⇄ 滚 IC+永久双池）</b><span>数据截至 {dt}</span></div>'
            '{hero}'
            '<div class="rs-warn"><b>回测暂未就绪：</b>{msg}</div>'
            '</section>'
        ).format(dt=_esc(series["end"]), hero=hero, msg=_esc(series.get("reason") or "底层数据未就绪"))

    rg = series["reality_gate"]
    gate_cls = "rs-gate pass" if rg["pass"] else "rs-gate fail"
    gate_lbl = "✓ 现实放行门通过" if rg["pass"] else "⚠ 触发证伪信号（建议死守纯股息率 D8）"
    gate_bar = (
        '<div class="{cls}">'
        '<span><b>{lbl}</b> · 相对纯股息率 D8 年化净超额 '
        '<span class="{ac}">{aa:+.2f}%</span>（门槛 ≥ +1.50%）</span>'
        '<span>夏普差值 <span class="{sc}">{sd:+.2f}</span> · 逐轮胜率 <b>{w}/{t}</b>（扣 0.50% 双边切换摩擦）</span>'
        '</div>'
    ).format(
        cls=gate_cls, lbl=gate_lbl,
        ac="up" if rg["ann_alpha"] >= 0 else "down", aa=rg["ann_alpha"],
        sc="up" if rg["sharpe_diff"] >= 0 else "down", sd=rg["sharpe_diff"],
        w=rg["wins"], t=rg["total"],
    )

    lines_cfg = [
        ("rot", "低谷轮动（主策略）", "var(--rs-main)", 2.4, series["rot_nav"], series["rot_stats"]),
        ("div", "纯股息率 D8", "var(--rs-div)", 1.7, series["div_nav"], series["div_stats"]),
        ("dual", "纯 IC+永久双池", "var(--rs-dual)", 1.7, series["dual_nav"], series["dual_stats"]),
        ("perm", "纯永久组合", "var(--rs-perm)", 1.5, series["perm_nav"], series["perm_stats"]),
    ]
    payload = {
        "d": series["dates"],
        "reg": [1 if x == "IC_DUAL" else 0 for x in series["regime_path"]],
        "lines": [
            {"key": k, "label": lbl, "color": col, "width": w, "v": [round(x, 3) for x in v]}
            for k, lbl, col, w, v, _ in lines_cfg
        ],
    }
    legend = "".join(
        '<button type="button" data-key="{k}" aria-pressed="true" style="--sw:{c}">'
        '<i></i>{lbl}<em>{ret:+.1f}%</em></button>'.format(
            k=k, c=col, lbl=lbl, ret=st["ret"])
        for k, lbl, col, _, _, st in lines_cfg
    )
    cards = []
    for k, lbl, col, _, _, st in lines_cfg:
        extra_row = (
            '<div class="rs-mrow"><span>防守 / 进攻占比</span><em>{d:.0f}% / {o:.0f}%</em></div>'.format(
                d=series["defense_pct"], o=series["offense_pct"])
            if k == "rot" else
            '<div class="rs-mrow"><span>策略定位</span><em>{}</em></div>'.format(
                "常态底仓基准" if k == "div" else ("低谷进攻基准" if k == "dual" else "全天候底仓基准"))
        )
        cards.append(
            '<div class="rs-mcard" style="--sw:{c}">'
            '<div class="rs-mhead"><i></i>{lbl}</div>'
            '<div class="rs-mrow"><span>累计收益</span><em class="{rc}">{ret}</em></div>'
            '<div class="rs-mrow"><span>年化收益</span><em class="{ac}">{ann}</em></div>'
            '<div class="rs-mrow"><span>最大回撤</span><em class="down">{mdd}</em></div>'
            '<div class="rs-mrow"><span>夏普率</span><em>{shp}</em></div>'
            '<div class="rs-mrow"><span>年化波动</span><em>{vol:.1f}%</em></div>'
            '{extra}'
            '</div>'.format(
                c=col, lbl=lbl,
                rc="up" if st["ret"] >= 0 else "down", ret=_fmt_pct(st["ret"]),
                ac="up" if (st["ann"] or 0) >= 0 else "down", ann=_fmt_pct(st["ann"]),
                mdd=_fmt_pct(st["mdd"]), shp=_fmt_ratio(st["sharpe"]),
                vol=st["vol"], extra=extra_row,
            )
        )

    cyc_rows = []
    for c in series["cycles"]:
        ex_cls = "up" if c["net_excess"] >= 0 else "down"
        mdd_txt = "{:.1f}%".format(c["ic_mdd"]) if c["ic_mdd"] is not None else "—"
        dr_txt = str(c["ic_draws"]) if c["ic_draws"] is not None else "—"
        cyc_rows.append(
            "<tr><td>第 {no} 轮</td><td>{ent} → {ext}（{days}日）</td><td>{rsn}</td>"
            "<td>{ic:+.1f}%</td><td>{dv:+.1f}%</td><td><b class=\"{ec}\">{ex:+.1f}%</b></td>"
            "<td>{mdd}</td><td>{dr}</td><td>{ly:.1f}年</td></tr>".format(
                no=c["cycle_no"], ent=_esc(c["enter_date"]), ext=_esc(c["exit_date"]),
                days=c["days"], rsn=_esc(c["enter_reason"]),
                ic=c["ic_ret"], dv=c["div_ret"], ec=ex_cls, ex=c["net_excess"],
                mdd=mdd_txt, dr=dr_txt, ly=c["lookback_yrs"],
            )
        )
    cyc_table = (
        '<div class="rs-sec-title">逐轮进攻窗口净超额核验（每轮独立复位 1.0× IC 双池 vs 同期股息率 D8）</div>'
        '<div class="rs-tbl-wrap"><table class="rs-tbl">'
        '<thead><tr><th>轮次</th><th>T+1 执行区间</th><th>入场触发依据</th>'
        '<th>IC双池收益</th><th>同期股息率D8</th><th>扣摩擦净超额</th>'
        '<th>段内回撤</th><th>抽血次数</th><th>5Y实看样本</th></tr></thead>'
        '<tbody>{}</tbody></table></div>'
    ).format("".join(cyc_rows) if cyc_rows else '<tr><td colspan="9">共同窗口内尚未触发进攻轮次</td></tr>')

    ev_rows = []
    for e in reversed(series["events"]):
        to_off = (e["to"] == "IC_DUAL")
        tag = '<span class="rs-tag {}">{}</span>'.format(
            "to-offense" if to_off else "to-defense",
            "切入 IC+永久双池" if to_off else "切回 股息率 D8",
        )
        b_txt = "{:+.1f}%".format(e["basis_med3"]) if e.get("basis_med3") is not None else "—"
        ev_rows.append(
            "<tr><td>{sd}</td><td>{ed}</td><td>{tag}</td><td>{rsn}</td><td>{sp:,.1f}</td>"
            "<td>{pct:.1f}%</td><td>{ma:,.1f}</td><td>{disc}</td></tr>".format(
                sd=_esc(e["signal_date"]), ed=_esc(e["exec_date"]), tag=tag, rsn=_esc(e["reason"]),
                sp=e["spot"], pct=e["pct_5y"], ma=e["ma60"], disc=_esc(b_txt),
            )
        )
    ev_table = (
        '<div class="rs-sec-title">历史状态切换流水（共 {} 次，严格 T+1 收盘执行）</div>'
        '<div class="rs-tbl-wrap"><table class="rs-tbl">'
        '<thead><tr><th>信号日</th><th>T+1 执行日</th><th>切换指令</th><th>触发条件</th>'
        '<th>中证500</th><th>5年分位</th><th>MA60</th><th>3日中位贴水</th></tr></thead>'
        '<tbody>{}</tbody></table></div>'
    ).format(
        len(series["events"]),
        "".join(ev_rows) if ev_rows else '<tr><td colspan="8">共同窗口内尚未触发状态切换</td></tr>',
    )

    dm = series["dual_meta"]
    note = (
        "共同窗口 {start} → {end}（{pts} 个交易日）。常态持有<b>股息率策略 D8</b>（占比 {dp:.1f}%）；"
        "满足冷却期（退出后 ≥60 交易日）且中证 500 触发<b>「5 年分位 ≤ 25% 且 近 3 日 IC 季月年化贴水中位数 ≥ +8.0%」</b>"
        "或极端深坑兜底<b>「5 年分位 ≤ 10%」</b>时，次一交易日（T+1）收盘按当期总资金独立复位 1.0× 切入"
        "<b>IC + 场内永久组合双池 v1</b>（35% 期货 + 65% 永久，15% 公司保证金，全周期最大风险度 {mrd:.1f}%，零强平、换月断档 {st} 天）；"
        "持有满 20 日后若 5 年分位站上 <b>≥ 65%</b> 则开启右侧止盈开关，此后收盘跌破 <b>MA60</b> 切回股息率 D8。"
        "每次完整切换扣除 <b>0.50%</b> 保守双边摩擦。样本局限提示：2019–2024 早期信号 5Y 分位实际回看不足 5 年（2022-04 约 2.7 年），"
        "且历史样本仅含 3 轮大底，请以顶部「现实放行门」逐轮净超额为准。"
    ).format(
        start=series["start"], end=series["end"], pts=series["points"],
        dp=series["defense_pct"], mrd=dm["max_risk_deg"], st=dm.get("stale_pos_days", 0),
    )

    return (
        '<section class="rs-panel">'
        '<div class="rs-head"><b>低谷轮动策略（股息率 D8 ⇄ 滚 IC+永久双池）</b>'
        '<span>共同窗口 {start} → {end} · 浅红底色为低谷进攻区间</span></div>'
        '{hero}'
        '{gate_bar}'
        '<div class="rs-ctrl">'
        '<div class="rs-legend" id="rsLegend" role="group" aria-label="曲线显示控制">{legend}</div>'
        '<div class="pm-range" id="rsRange" role="group" aria-label="时间区间">'
        '<button type="button" data-span="1y">近1年</button>'
        '<button type="button" data-span="3y">近3年</button>'
        '<button type="button" data-span="all" class="on">全部</button></div>'
        '</div>'
        '<div class="rs-chart" id="rsChart">'
        '<canvas id="rsCanvas" role="img" aria-label="低谷轮动策略与基准净值对比"></canvas>'
        '<div class="pf-tip" id="rsTip"></div></div>'
        '<div class="rs-hint">浅红底色区间 = 滚 IC+永久组合双池进攻态（每轮 1.0× 复位）· 滚轮/双指缩放 · 点击曲线锁定当日读数 · 点击空白全屏</div>'
        '<div class="rs-fs" id="rsFs" hidden>'
        '<div class="rs-fs-bar"><span>低谷轮动策略走势 · 全屏</span>'
        '<button type="button" id="rsFsReset">复位</button>'
        '<button type="button" id="rsFsClose">关闭 ✕</button></div>'
        '<div class="rs-fs-body"><canvas id="rsFsCanvas"></canvas><div class="pf-tip" id="rsFsTip"></div></div>'
        '</div>'
        '<script type="application/json" id="rsData">{payload}</script>'
        '<script>{js}</script>'
        '<div class="rs-metrics">{cards}</div>'
        '{cyc_table}'
        '{ev_table}'
        '<div class="rs-note"><b>策略口径、风控纪律与样本局限：</b>{note}</div>'
        '</section>'
    ).format(
        start=series["start"], end=series["end"], hero=hero, gate_bar=gate_bar, legend=legend,
        payload=json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        js=RS_CHART_JS, cards="".join(cards), cyc_table=cyc_table, ev_table=ev_table, note=note,
    )
