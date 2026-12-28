#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""「红利增强」策略引擎（/regime）：常态持有红利 2.0，中证 500 进入低谷区切换至「滚 IC + 去短债 3 资产永久双池」。

经全周期消融对比（V0 → V1 → V2 → V2b → V3 → V4）+ 18% 提保压测 + 整数手定仓 + 红蓝对抗门禁审计定稿
（详见 docs/strategies/dividend_enhance_v2_research.md）：
1. 实盘主线（V2b · 单档 1.0×，适配 150–250 万及稳健优先资金）：
   - 防守态（DIVIDEND，常态）：满仓执行红利 2.0 策略（高股息防守复利）。
   - 进攻态（IC_DUAL，低谷）：按当期总资金独立复位 1.0× 名义切入「IC（term_slope + 提前 3 日换月）+ 去短债 3 资产永久底仓」
     （35% 期货保证金现金垫常驻期货户 + 65% 去短债 3 资产 ETF：513500 1/6、513100 1/6、511260 1/3、518880 1/3，511010 = 0%）。
2. 两档弹性对照（V4 · 对称 5 日 MA60 两档 1.0× → STAGE2_LEV（当前 1.7×），适配 ≥ 300 万高弹性资金）：
   - 处于左侧 1.0× 底仓且连续 5 个交易日收盘 > MA60 → T+1 升至 STAGE2_LEV（1.7× ≈ 59.5% 期货户 + 40.5% 3 资产 ETF，档内摩擦 0.20%）；
   - 处于右侧 STAGE2_LEV 且连续 5 个交易日收盘 < MA60 → T+1 对称降回 1.0×；
   - 最高优先级退出（E3a）：持仓满 20 交易日且真 5 年分位 >= 65% 开启止盈开关，此后任意 1 日收盘 < MA60 立即 T+1 退出回 D8。
3. 严格因果、真 5 年分位 Fail-Closed 与现实放行门：
   - 扩展拉取自 2014-07-01 起的中证 500 现货计算真 5 年滚动分位（PCT_WIN=1260），拉取失败或缺失锚点即 fail-closed 拒出；
   - t 日收盘触发信号，严格于次一交易日 t+1 收盘执行换仓（零同日收盘前视）；
   - 防守⇄进攻完整切换扣 0.50% 双边摩擦，进攻态内 1.0×⇄STAGE2_LEV 扣 0.20% 摩擦；
   - 页面同步展示「1.0× 主线」与「STAGE2_LEV 两档对照」相对真实红利 2.0 的独立现实放行门，由实盘 D8 净值直接裁决。
"""
import datetime
import math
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

PCT_WIN = 1260                 # 真 5 年滚动价格分位窗口（交易日，与永久增强统一）
MA_WIN = 60                    # 右侧趋势止盈与两档升降均线窗口（60 日均线）
MA_CONFIRM_DAYS = 5            # 对称两档升降档连续确认交易日数
BASIS_MED_WIN = 3              # 入场 IC 季月年化贴水中位数窗口（过滤单日尾盘毛刺）
MIN_WARMUP = 250               # 最少 1 年预热期
ENTER_PCT = 0.25               # 入场：中证 500 真 5 年滚动分位 <= 25%
ENTER_BASIS_ANN = 8.0          # 入场：近 3 日 IC 季月年化贴水中位数 >= 8.0%
EXTREME_PCT = 0.10             # 极端深坑兜底：真 5 年分位 <= 10% 无条件入场
EXIT_ARM_PCT = 0.65            # 出场启动开关：真 5 年分位 >= 65% 开启右侧 MA60 跟踪
MIN_HOLD_DAYS = 20             # 最小持仓天数（防入场初期噪声）
COOLDOWN_DAYS = 60             # 退出后冷却期（交易日，约 1 季度）
SWITCH_FRICTION = 0.0050       # 防守⇄进攻完整切换保守双边摩擦（0.50%，含股息股印花税/冲击）
STAGE_SWITCH_FRICTION = 0.0020 # 进攻态内 1.0×⇄1.7× 升降档双边摩擦（0.20%，仅 ETF+IC）
STAGE1_LEV = 1.0
STAGE2_LEV = 1.7               # 18% 提保 + 4.5σ 动态水线 + 急跌阀压测下守住 >=10% ETF 余粮的实盘两档上限
GATE_MAX_MDD = -35.0           # 现实放行门最大回撤底线（跌破 -35% 即一票否决）
FIRST_LOT_MAX_LEV = 1.5        # 0→1 首手容差：多手带降档上限 1.7×，单手无降档上限 1.5×（>=1手仍严格 floor）
PANIC_MA_WIN = 20              # 急跌阀门短均线窗口
PANIC_MA200_WIN = 200          # 偏离度锚定均线窗口
PANIC_BUBBLE_ARM = 0.30        # 偏离 MA200 >= +30% 武装急跌阀门
PANIC_BUBBLE_DISARM = 0.10     # 偏离 MA200 <= +10% 解除急跌阀门
MIN_CAPITAL_1X_WAN = 150.0
MIN_CAPITAL_2X_WAN = 250.0
EXT_SPOT_START = datetime.date(2014, 7, 1)

# 进攻态去短债 3 资产永久底仓（期货 35% 现金垫已替代 511010 短债/现金腿）
OFFENSE_PERM_WEIGHTS = {
    "513500": 1.0 / 6.0,
    "513100": 1.0 / 6.0,
    "511260": 1.0 / 3.0,
    "518880": 1.0 / 3.0,
    "511010": 0.0,
}

_CACHE = TTLCache(ttl=1800)

RS_CSS = """
<style>
.rs-panel{--rs-main:#0038d1;--rs-div:#047857;--rs-dual:#b45309;--rs-perm:#64748b;--rs-ref2:#7c3aed;
background:var(--card);border:1px solid var(--line);border-radius:8px;
padding:18px 20px;margin-bottom:16px;box-shadow:var(--shadow)}
html[data-theme="dark"] .rs-panel{--rs-main:#6b9eff;--rs-div:#34d399;--rs-dual:#fbbf24;--rs-perm:#94a3b8;--rs-ref2:#c084fc}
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
margin-bottom:10px;font-size:12.5px;font-variant-numeric:tabular-nums}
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
.rs-spec{background:var(--surface);border:1px solid var(--line);border-left:3.5px solid var(--futu);border-radius:8px;padding:14px 16px;margin-top:16px}
.rs-spec-h{font-size:14px;font-weight:700;color:var(--ink);margin:0 0 10px}
.rs-spec-h span{display:block;font-size:11.5px;font-weight:500;color:var(--muted);margin-top:2px}
.rs-spec-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px}
.rs-spec-item{background:var(--card);border:1px solid var(--line);border-radius:7px;padding:10px 12px}
.rs-spec-item b{display:block;font-size:12px;color:var(--ink);margin-bottom:3px}
.rs-spec-item small{display:block;font-size:11px;color:var(--muted);line-height:1.5}
@media(max-width:900px){.rs-spec-grid{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media(max-width:560px){.rs-spec-grid{grid-template-columns:1fr}}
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


def _build_indicator_arrays(spot_map, dates, ic_ann_disc_map=None, ext_spot_map=None,
                            pct_win=PCT_WIN, ma_win=MA_WIN, basis_med_win=BASIS_MED_WIN):
    """严格因果计算每日真 5 年分位、MA60 与 IC 季月 3 日中位贴水（支持 2014 扩展现货历史）。"""
    ic_ann_disc_map = ic_ann_disc_map or {}
    if ext_spot_map:
        merged = {}
        for d, v in ext_spot_map.items():
            if v is not None:
                merged[d] = float(v)
        for d in dates:
            merged[d] = float(spot_map[d])
        all_dates = sorted(merged.keys())
        all_px = [merged[d] for d in all_dates]
        pos_map = {d: idx for idx, d in enumerate(all_dates)}
    else:
        all_px = [float(spot_map[d]) for d in dates]
        pos_map = {d: idx for idx, d in enumerate(dates)}

    discs = [ic_ann_disc_map.get(d) for d in dates]
    vals, pct_arr, lb_arr, ma_arr, b3_arr = [], [], [], [], []
    for i, d in enumerate(dates):
        idx = pos_map[d]
        v = all_px[idx]
        win_pct = all_px[max(0, idx - pct_win + 1): idx + 1]
        lb = len(win_pct)
        p5 = sum(1 for x in win_pct if x <= v) / float(lb)

        win_ma = all_px[max(0, idx - ma_win + 1): idx + 1]
        m60 = sum(win_ma) / float(len(win_ma))

        win_b = [x for x in discs[max(0, i - basis_med_win + 1): i + 1] if x is not None]
        b3 = _median(win_b)

        vals.append(v)
        pct_arr.append(p5)
        lb_arr.append(lb)
        ma_arr.append(m60)
        b3_arr.append(b3)
    return vals, pct_arr, lb_arr, ma_arr, b3_arr


def compute_regime_signals(spot_map, dates, ic_ann_disc_map=None, ext_spot_map=None,
                           pct_win=PCT_WIN, ma_win=MA_WIN,
                           basis_med_win=BASIS_MED_WIN, min_warmup=MIN_WARMUP,
                           enter_pct=ENTER_PCT, enter_basis_ann=ENTER_BASIS_ANN,
                           extreme_pct=EXTREME_PCT, exit_arm_pct=EXIT_ARM_PCT,
                           min_hold_days=MIN_HOLD_DAYS, cooldown_days=COOLDOWN_DAYS):
    """基于中证 500 现货与 IC 季月贴水序列，严格因果输出每日指标与目标状态（零未来函数）。

    当提供 ext_spot_map（自 2014-07 起）时，按真 5 年滚动窗口计算分位并基于 lookback_days >= min_warmup 判定预热完成；
    未提供时退回 dates 自身窗口（兼容离线单元测试）。
    """
    vals, pct_arr, lb_arr, ma_arr, b3_arr = _build_indicator_arrays(
        spot_map, dates, ic_ann_disc_map=ic_ann_disc_map, ext_spot_map=ext_spot_map,
        pct_win=pct_win, ma_win=ma_win, basis_med_win=basis_med_win,
    )

    daily_meta = []
    signal_events = []
    regime = "DIVIDEND"
    armed_exit = False
    enter_idx = -9999
    last_exit_idx = -9999

    for i, d in enumerate(dates):
        v = vals[i]
        pct_5y = pct_arr[i]
        lookback_days = lb_arr[i]
        ma60 = ma_arr[i]
        basis_med3 = b3_arr[i]

        warmed = (lookback_days >= min_warmup) if ext_spot_map is not None else (i >= min_warmup)
        if warmed:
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
                           dual_leg_runner=None, ext_spot_map=None, **signal_kwargs):
    """严格 T+1 执行的「红利增强 1.0× 主线」回测内核（零未来函数 + 0.50% 双边摩擦 + 每轮独立 1.0× 复位）。"""
    ic_ann_disc_map = ic_ann_disc_map or {}
    daily_meta, sig_events = compute_regime_signals(
        spot_map, dates, ic_ann_disc_map=ic_ann_disc_map,
        ext_spot_map=ext_spot_map, **signal_kwargs,
    )
    sig_by_idx = {e["signal_idx"]: e for e in sig_events}

    n = len(dates)
    div_norm = [div_nav_map[d] / div_nav_map[dates[0]] * 100.0 for d in dates]
    dual_norm = [dual_nav_map[d] / dual_nav_map[dates[0]] * 100.0 for d in dates]

    active = "DIVIDEND"
    pending_ev = None
    exec_events = []
    regime_path = []
    offense_spans = []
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

    span_leg_navs = {}
    cycle_reports = []
    any_liq = False
    liq_intraday_total = 0
    liq_close_total = 0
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
                liq_intraday_total += int(leg_res.get("liq_intraday_days", 0))
                liq_close_total += int(leg_res.get("liq_close_only_days", 0))
                if leg_res.get("liquidated"):
                    any_liq = True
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
            "lookback_yrs": round(ent_ev["lookback_days"] / 252.0, 1),
        })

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
    mdd_val = rot_st["mdd"]
    mdd_ok = (mdd_val is not None) and (mdd_val >= GATE_MAX_MDD)
    gate_pass = (
        ann_alpha >= 1.5
        and sharpe_diff >= 0.0
        and mdd_ok
        and (not any_liq)
        and (len(cycle_reports) == 0 or wins * 2 > len(cycle_reports))
    )

    latest_meta = daily_meta[-1]
    one_lot_wan = round(float(latest_meta["spot"]) * 200.0 / 10000.0, 1)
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
            "mdd": mdd_val,
            "mdd_ok": mdd_ok,
            "any_liq": any_liq,
            "wins": wins,
            "total": len(cycle_reports),
        },
        "liq_basis": fe.liq_basis_of(liq_intraday_total, liq_close_total),
        "liq_intraday_days": liq_intraday_total,
        "liq_close_only_days": liq_close_total,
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
            "lookback_yrs": round(latest_meta["lookback_days"] / 252.0, 1),
            "one_lot_wan": one_lot_wan,
        },
    }


def simulate_dividend_enhance_2x(
    dates, spot_map, div_nav_map, ic_ann_disc_map=None, ext_spot_map=None,
    lev_stage2=STAGE2_LEV, ma_confirm_days=MA_CONFIRM_DAYS,
    def_switch_friction=SWITCH_FRICTION, stage_switch_friction=STAGE_SWITCH_FRICTION,
    pct_win=PCT_WIN, ma_win=MA_WIN, basis_med_win=BASIS_MED_WIN,
    min_warmup=MIN_WARMUP, enter_pct=ENTER_PCT, enter_basis_ann=ENTER_BASIS_ANN,
    extreme_pct=EXTREME_PCT, exit_arm_pct=EXIT_ARM_PCT,
    min_hold_days=MIN_HOLD_DAYS, cooldown_days=COOLDOWN_DAYS,
    leg_runner=None,
    integer_lots=False,
    account_capital=2_000_000.0,
    ic_mult=200.0,
    panic_guard=False,
    panic_ma_win=PANIC_MA_WIN,
    panic_arm=PANIC_BUBBLE_ARM,
    panic_disarm=PANIC_BUBBLE_DISARM,
    ma200_win=PANIC_MA200_WIN,
    first_lot_max_lev=FIRST_LOT_MAX_LEV,
):
    """「红利增强 · 对称 5 日 MA60 两档 1.7× 实盘引擎（含急跌阀门 + 0→1 首手容差）」（严格 T+1 零未来函数 + 区分防守/档内双摩擦）。"""
    n = len(dates)
    if n < 2:
        return None
    vals, pct_arr, lb_arr, ma_arr, b3_arr = _build_indicator_arrays(
        spot_map, dates, ic_ann_disc_map=ic_ann_disc_map, ext_spot_map=ext_spot_map,
        pct_win=pct_win, ma_win=ma_win, basis_med_win=basis_med_win,
    )
    d0 = float(div_nav_map[dates[0]])
    div_norm = [float(div_nav_map[d]) / d0 * 100.0 for d in dates]

    state = "DIVIDEND"
    pending_to = None
    pending_reason = ""
    pending_sig_idx = None
    hold_days = 0
    armed_exit = False
    cooldown_left = 0
    above_streak = 0
    below_streak = 0
    bubble_armed = False
    panic_triggers = 0
    ma20_arr = None
    ma200_arr = None
    if panic_guard:
        merged_sp = dict(ext_spot_map) if ext_spot_map else {}
        for _d in dates:
            merged_sp[_d] = float(spot_map[_d])
        _ext_ds = sorted(merged_sp.keys())
        _sp_hist = []
        _m20_map = {}
        _m200_map = {}
        for _i, _d in enumerate(_ext_ds):
            _v = float(merged_sp[_d])
            _sp_hist.append(_v)
            _m20_map[_d] = sum(_sp_hist[max(0, _i - panic_ma_win + 1):_i + 1]) / min(panic_ma_win, _i + 1)
            _m200_map[_d] = sum(_sp_hist[max(0, _i - ma200_win + 1):_i + 1]) / min(ma200_win, _i + 1)
        ma20_arr = [_m20_map[d] for d in dates]
        ma200_arr = [_m200_map[d] for d in dates]

    regime_path = []
    events = []
    segments = []
    seg_start = 0

    for i, d in enumerate(dates):
        sp = vals[i]
        p5, m60, b3 = pct_arr[i], ma_arr[i], b3_arr[i]

        regime_path.append(state)
        if pending_to is not None:
            old_state = state
            state = pending_to
            segments.append((old_state, seg_start, i))
            seg_start = i
            events.append({
                "signal_date": dates[pending_sig_idx],
                "exec_date": d,
                "exec_idx": i,
                "from": old_state,
                "to": state,
                "reason": pending_reason,
                "spot": round(vals[pending_sig_idx], 1),
                "pct_5y": round(pct_arr[pending_sig_idx] * 100.0, 1),
                "ma60": round(ma_arr[pending_sig_idx], 1),
                "basis_med3": round(b3_arr[pending_sig_idx], 1) if b3_arr[pending_sig_idx] is not None else None,
                "lookback_yrs": round(lb_arr[pending_sig_idx] / 252.0, 1),
            })
            if state == "DIVIDEND":
                hold_days = 0
                armed_exit = False
                cooldown_left = cooldown_days
                above_streak = 0
                below_streak = 0
                bubble_armed = False
            elif old_state == "DIVIDEND" and state == "IC_1X":
                hold_days = 0
                armed_exit = False
                above_streak = 0
                below_streak = 0
            elif state == "IC_HIGH":
                below_streak = 0
            elif old_state == "IC_HIGH" and state == "IC_1X":
                above_streak = 0
            pending_to = None
            pending_reason = ""
            pending_sig_idx = None

        warmed = (lb_arr[i] >= min_warmup) if ext_spot_map is not None else (i >= min_warmup)
        if state == "DIVIDEND":
            if cooldown_left > 0:
                cooldown_left -= 1
            elif warmed:
                cond_a2 = (p5 <= enter_pct) and (b3 is not None and b3 >= enter_basis_ann)
                cond_ext = (p5 <= extreme_pct)
                if cond_a2 or cond_ext:
                    pending_to = "IC_1X"
                    pending_sig_idx = i
                    pending_reason = (
                        "5Y≤{:.0f}%且3日贴水中位≥{:.0f}%".format(enter_pct * 100.0, enter_basis_ann)
                        if cond_a2 else
                        "极端深坑兜底(5Y≤{:.0f}%)".format(extreme_pct * 100.0)
                    )
        else:
            hold_days += 1
            if hold_days >= min_hold_days and p5 >= exit_arm_pct:
                armed_exit = True
            if sp > m60:
                above_streak += 1
                below_streak = 0
            elif sp < m60:
                below_streak += 1
                above_streak = 0
            else:
                above_streak = 0
                below_streak = 0

            if panic_guard and ma200_arr is not None:
                _bias200 = (sp / ma200_arr[i] - 1.0) if ma200_arr[i] > 0 else 0.0
                if _bias200 >= panic_arm:
                    bubble_armed = True
                elif _bias200 <= panic_disarm:
                    bubble_armed = False
            if armed_exit and sp < m60:
                pending_to = "DIVIDEND"
                pending_sig_idx = i
                pending_reason = "过5Y≥{:.0f}%后破MA{:d}".format(exit_arm_pct * 100.0, ma_win)
            elif panic_guard and state == "IC_HIGH" and bubble_armed and ma20_arr is not None and sp < ma20_arr[i]:
                pending_to = "IC_1X"
                pending_sig_idx = i
                panic_triggers += 1
                pending_reason = "急跌阀门降档(偏离MA200≥+{:.0f}%破MA{},降回1.0×)".format(panic_arm * 100.0, panic_ma_win)
            elif state == "IC_HIGH" and below_streak >= ma_confirm_days:
                pending_to = "IC_1X"
                pending_sig_idx = i
                pending_reason = "连续{}日<MA{:d}降回1.0×".format(ma_confirm_days, ma_win)
            elif state == "IC_1X" and above_streak >= ma_confirm_days:
                pending_to = "IC_HIGH"
                pending_sig_idx = i
                pending_reason = "连续{}日>MA{:d}升至{:.1f}×".format(ma_confirm_days, ma_win, lev_stage2)

    segments.append((state, seg_start, n - 1))

    rot_nav = [100.0] * n
    cur_val = 100.0
    max_risk_all = 0.0
    total_draws = 0
    any_liq = False
    liq_intraday_total = 0
    liq_close_total = 0
    min_perm_all = 100.0
    seg_meta = []

    for s_idx, (st, i0, i1) in enumerate(segments):
        open_fee_scale = 1.0
        if s_idx > 0:
            prev_st = segments[s_idx - 1][0]
            if prev_st == "DIVIDEND" or st == "DIVIDEND":
                fric = def_switch_friction
            else:
                prev_lev = STAGE1_LEV if prev_st == "IC_1X" else lev_stage2
                new_lev = STAGE1_LEV if st == "IC_1X" else lev_stage2
                open_fee_scale = max(0.0, (new_lev - prev_lev) / max(new_lev, 1e-9)) if new_lev > prev_lev else 0.0
                fric = stage_switch_friction
            cur_val *= (1.0 - fric)
        rot_nav[i0] = cur_val
        if i1 <= i0:
            seg_meta.append({"state": st, "i0": i0, "i1": i1, "max_risk": 0.0, "draws": 0, "min_perm": 100.0, "liq": False})
            continue
        if st == "DIVIDEND":
            base_d = div_norm[i0]
            for j in range(i0 + 1, i1 + 1):
                rot_nav[j] = cur_val * (div_norm[j] / base_d)
            cur_val = rot_nav[i1]
            seg_meta.append({"state": st, "i0": i0, "i1": i1, "max_risk": 0.0, "draws": 0, "min_perm": 100.0, "liq": False})
        else:
            target_lev = STAGE1_LEV if st == "IC_1X" else lev_stage2
            lev = target_lev
            lots_used = None
            if integer_lots:
                equity_rmb = float(account_capital) * (cur_val / 100.0)
                one_lot_notional = float(vals[i0]) * float(ic_mult)
                lots_used = int(math.floor(equity_rmb * target_lev / max(one_lot_notional, 1e-9)))
                if lots_used == 0 and first_lot_max_lev is not None and (one_lot_notional / max(equity_rmb, 1e-9)) <= float(first_lot_max_lev):
                    lots_used = 1
                if lots_used <= 0:
                    base_d = div_norm[i0]
                    for j in range(i0 + 1, i1 + 1):
                        rot_nav[j] = cur_val * (div_norm[j] / base_d)
                    cur_val = rot_nav[i1]
                    seg_meta.append({
                        "state": st, "i0": i0, "i1": i1, "max_risk": 0.0, "draws": 0,
                        "min_perm": 100.0, "liq": False, "lots": 0, "eff_lev": 0.0, "target_lev": target_lev,
                    })
                    continue
                lev = (lots_used * one_lot_notional) / max(equity_rmb, 1e-9)
            if leg_runner:
                try:
                    leg_res = leg_runner(dates[i0], dates[i1], lev, open_fee_scale=open_fee_scale)
                except TypeError:
                    leg_res = leg_runner(dates[i0], dates[i1], lev)
            else:
                leg_res = None
            if leg_res and leg_res.get("nav") and len(leg_res["nav"]) == (i1 - i0 + 1):
                lnav = leg_res["nav"]
                base_l = lnav[0]
                for k, j in enumerate(range(i0 + 1, i1 + 1), start=1):
                    rot_nav[j] = cur_val * (lnav[k] / base_l)
                cur_val = rot_nav[i1]
                mr = float(leg_res.get("max_risk_deg", 0.0))
                dr = int(leg_res.get("l1_draws", 0))
                mp = float(leg_res.get("min_perm_ratio", 100.0))
                lq = bool(leg_res.get("liquidated", False))
                liq_intraday_total += int(leg_res.get("liq_intraday_days", 0))
                liq_close_total += int(leg_res.get("liq_close_only_days", 0))
                max_risk_all = max(max_risk_all, mr)
                total_draws += dr
                min_perm_all = min(min_perm_all, mp)
                any_liq = any_liq or lq
                seg_meta.append({"state": st, "i0": i0, "i1": i1, "max_risk": mr, "draws": dr, "min_perm": mp, "liq": lq, **({"lots": lots_used, "eff_lev": round(lev, 4), "target_lev": target_lev} if integer_lots else {})})
            else:
                # 离线单测代理：按现货杠杆 + 剩余底仓近似
                for j in range(i0 + 1, i1 + 1):
                    r_sp = vals[j] / vals[j - 1] - 1.0
                    cur_val *= max(0.01, 1.0 + lev * r_sp)
                    rot_nav[j] = cur_val
                seg_meta.append({"state": st, "i0": i0, "i1": i1, "max_risk": 0.0, "draws": 0, "min_perm": 100.0, "liq": False})

    # 汇总完整进攻轮次
    cycles = []
    cyc_no = 0
    in_cyc = False
    c_start = 0
    c_mr, c_dr, c_mp, c_high, c_delev = 0.0, 0, 100.0, False, 0
    for sm in seg_meta:
        st, i0, i1 = sm["state"], sm["i0"], sm["i1"]
        if st != "DIVIDEND":
            if not in_cyc:
                in_cyc = True
                cyc_no += 1
                c_start = i0
                c_mr, c_dr, c_mp = sm["max_risk"], sm["draws"], sm["min_perm"]
                c_high = (st == "IC_HIGH")
                c_delev = 0
            else:
                c_mr = max(c_mr, sm["max_risk"])
                c_dr += sm["draws"]
                c_mp = min(c_mp, sm["min_perm"])
                if st == "IC_HIGH":
                    c_high = True
                elif st == "IC_1X" and c_high:
                    c_delev += 1
        elif in_cyc:
            sub = rot_nav[c_start:i0 + 1]
            pk, sub_mdd = sub[0], 0.0
            for v in sub:
                pk = max(pk, v)
                sub_mdd = min(sub_mdd, (v / pk - 1.0) * 100.0)
            rot_r = (rot_nav[i0] / rot_nav[c_start] - 1.0) * 100.0
            div_r = (div_norm[i0] / div_norm[c_start] - 1.0) * 100.0
            cycles.append({
                "cycle_no": cyc_no, "enter_date": dates[c_start], "exit_date": dates[i0],
                "closed": True, "days": i0 - c_start,
                "rot_ret": round(rot_r, 1), "div_ret": round(div_r, 1),
                "net_excess": round(rot_r - div_r, 1), "mdd": round(sub_mdd, 1),
                "max_risk": round(c_mr, 1), "draws": c_dr, "min_perm": round(c_mp, 1),
                "reached_high": c_high, "delev_count": c_delev,
            })
            in_cyc = False
    if in_cyc:
        i_end = n - 1
        sub = rot_nav[c_start:i_end + 1]
        pk, sub_mdd = sub[0], 0.0
        for v in sub:
            pk = max(pk, v)
            sub_mdd = min(sub_mdd, (v / pk - 1.0) * 100.0)
        rot_r = (rot_nav[i_end] / rot_nav[c_start] - 1.0) * 100.0
        div_r = (div_norm[i_end] / div_norm[c_start] - 1.0) * 100.0
        cycles.append({
            "cycle_no": cyc_no, "enter_date": dates[c_start], "exit_date": "持仓中",
            "closed": False, "days": i_end - c_start,
            "rot_ret": round(rot_r, 1), "div_ret": round(div_r, 1),
            "net_excess": round(rot_r - div_r, 1), "mdd": round(sub_mdd, 1),
            "max_risk": round(c_mr, 1), "draws": c_dr, "min_perm": round(c_mp, 1),
            "reached_high": c_high, "delev_count": c_delev,
        })

    rot_st = nav_stats(rot_nav, dates, rf=RF)
    div_st = nav_stats(div_norm, dates, rf=RF)
    wins = sum(1 for c in cycles if c["net_excess"] > 0)
    ann_alpha = round((rot_st["ann"] or 0.0) - (div_st["ann"] or 0.0), 2)
    sharpe_diff = round((rot_st["sharpe"] or 0.0) - (div_st["sharpe"] or 0.0), 2)
    mdd_val = rot_st["mdd"]
    mdd_ok = (mdd_val is not None) and (mdd_val >= GATE_MAX_MDD)
    gate_pass = (
        ann_alpha >= 1.5
        and sharpe_diff >= 0.0
        and mdd_ok
        and (not any_liq)
        and (len(cycles) == 0 or wins * 2 > len(cycles))
    )
    target_lev = 0.0 if state == "DIVIDEND" else (STAGE1_LEV if state == "IC_1X" else lev_stage2)
    return {
        "rot_nav": rot_nav,
        "rot_stats": rot_st,
        "events": events,
        "cycles": cycles,
        "regime_path": regime_path,
        "reality_gate": {
            "pass": gate_pass,
            "ann_alpha": ann_alpha,
            "sharpe_diff": sharpe_diff,
            "mdd": mdd_val,
            "mdd_ok": mdd_ok,
            "any_liq": any_liq,
            "wins": wins,
            "total": len(cycles),
        },
        "seg_meta": seg_meta,
        "integer_lots": bool(integer_lots),
        "panic_triggers": panic_triggers,
        "risk_meta": {
            "max_risk_deg": round(max_risk_all, 1),
            "l1_draws": total_draws,
            "min_perm_ratio": round(min_perm_all, 1),
            "liquidated": any_liq,
            "liq_basis": fe.liq_basis_of(liq_intraday_total, liq_close_total),
            "liq_intraday_days": liq_intraday_total,
            "liq_close_only_days": liq_close_total,
            "panic_triggers": panic_triggers,
        },
        "latest": {
            "active_stage": state,
            "target_leverage": target_lev,
            "pending_to": pending_to,
            "pending_reason": pending_reason,
            "above_ma_streak": above_streak,
            "below_ma_streak": below_streak,
            "ma_confirm_days": ma_confirm_days,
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

    # 严格 fail-closed：自 2014-07-01 起的扩展中证 500 现货优先复用 roll 缓存单一事实源；
    # 缺失或样本未覆盖 2014-07 锚点即整体失败，严禁静默降级为短窗口分位。
    ext_spot = rf_cache.get("ic_spot_ext_5y")
    if not ext_spot:
        try:
            ext_spot = fe.fetch_index(fe.SPECS["IC"]["index"], EXT_SPOT_START)
        except Exception:
            ext_spot = None
    if not ext_spot:
        return None
    if datetime.date.fromisoformat(min(ext_spot)) - EXT_SPOT_START > datetime.timedelta(days=fe.ANCHOR_GAP_DAYS):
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
        daily_meta, _ = compute_regime_signals(
            spot, all_ic_dates, ic_ann_disc_map=ic_ann_disc, ext_spot_map=ext_spot,
        )
        lt = daily_meta[-1]
        return {
            "ready": False,
            "ext_spot_ready": True,
            "end": lt["date"],
            "reason": "红利（/dividend）底层缓存尚未就绪，暂不生成红利增强净值（请先访问「红利」页完成预热）。",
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
                "lookback_yrs": round(lt["lookback_days"] / 252.0, 1),
                "one_lot_wan": round(lt["spot"] * 200.0 / 10000.0, 1),
            },
        }

    div_map = dict(zip(div["dates"], div["values"]))
    common_dates = sorted(d for d in all_ic_dates if d in div_map)
    if len(common_dates) < 260:
        return None

    # 1) 全周期连续 IC 双池基准（去短债 3 资产 + term_slope 提前 3 日换月）
    dual_res = dpc.simulate_dual_pool(
        "IC", fut, spot, meta, perm_navs, common_dates, near, far, qmap,
        capital_ratio=1.0, use_bridge=False, dynamic_target=True, use_iv_linkage=False,
        perm_weights=OFFENSE_PERM_WEIGHTS, roll_mode="term_slope",
    )
    if not dual_res:
        return None
    dual_map = dict(zip(common_dates, dual_res["nav"]))

    # 2) 每轮进攻窗口独立按目标杠杆复位模拟（去短债 3 资产 + term_slope 最佳实践）
    def _run_ic_leg(start_d, end_d, lev=1.0, open_fee_scale=1.0):
        sub_d = [d for d in common_dates if start_d <= d <= end_d]
        if len(sub_d) < 2:
            return None
        return dpc.simulate_dual_pool(
            "IC", fut, spot, meta, perm_navs, sub_d, near, far, qmap,
            capital_ratio=1.0 / float(lev), use_bridge=False, dynamic_target=True,
            use_iv_linkage=False, perm_weights=OFFENSE_PERM_WEIGHTS, roll_mode="term_slope",
            open_fee_scale=open_fee_scale,
        )

    # 3) 纯永久组合基准（同窗口）
    sh0 = {c: dpc.PERM_WEIGHTS[c] / perm_navs[c][common_dates[0]] for c in dpc.PERM_CODES}
    perm_norm = [sum(sh0[c] * perm_navs[c][d] for c in dpc.PERM_CODES) * 100.0 for d in common_dates]
    perm_stats = nav_stats(perm_norm, common_dates, rf=RF)

    # 4) 实盘主线（V2b：真 5 年分位 + 去短债 + term_slope + 单档 1.0×）
    sim = simulate_regime_switch(
        common_dates, spot, div_map, dual_map,
        ic_ann_disc_map=ic_ann_disc,
        switch_friction=SWITCH_FRICTION,
        dual_leg_runner=lambda s, e: _run_ic_leg(s, e, 1.0),
        ext_spot_map=ext_spot,
    )

    # 5) 高弹性两档实盘方案（V4：同信号 + 对称 5 日 MA60 两档 1.0×→1.7× + 18%提保/4.5σ + 急跌阀）
    sim_2x = simulate_dividend_enhance_2x(
        common_dates, spot, div_map,
        ic_ann_disc_map=ic_ann_disc, ext_spot_map=ext_spot,
        lev_stage2=STAGE2_LEV, ma_confirm_days=MA_CONFIRM_DAYS,
        def_switch_friction=SWITCH_FRICTION, stage_switch_friction=STAGE_SWITCH_FRICTION,
        leg_runner=_run_ic_leg,
        panic_guard=True,
    )

    sim["ready"] = True
    sim["ext_spot_ready"] = True
    sim["perm_nav"] = perm_norm
    sim["perm_stats"] = perm_stats
    sim["dual_meta"] = {
        "max_risk_deg": dual_res["max_risk_deg"],
        "l1_draws": dual_res["l1_draws"],
        "recycles": dual_res["recycles"],
        "liquidated": dual_res["liquidated"],
        "liq_basis": dual_res.get("liq_basis", "close_only"),
        "liq_intraday_days": dual_res.get("liq_intraday_days", 0),
        "liq_close_only_days": dual_res.get("liq_close_only_days", 0),
        "stale_pos_days": dual_res.get("stale_pos_days", 0),
    }
    if sim_2x:
        sim["ref2x_nav"] = sim_2x["rot_nav"]
        sim["ref2x_stats"] = sim_2x["rot_stats"]
        sim["ref2x_reality_gate"] = sim_2x["reality_gate"]
        sim["ref2x_cycles"] = sim_2x["cycles"]
        sim["ref2x_events"] = sim_2x["events"]
        sim["ref2x_risk_meta"] = sim_2x["risk_meta"]
        sim["ref2x_latest"] = sim_2x["latest"]
        sim["ref2x_panic_triggers"] = sim_2x.get("panic_triggers", 0)
    return sim


def compute(force=False):
    """产出「红利增强」策略回测与当日信号（线程安全 TTL 缓存）。"""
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
      var stLbl = reg[ai] === 1 ? '低谷进攻态 · 滚IC+3资产永久双池' : '常态防守态 · ' + (D.def_lbl || '红利 2.0');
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
    """渲染「红利增强」完整网页板块（温度计 + 1.0×/STAGE2_LEV 双现实放行门 + 交互曲线 + 指标卡 + 逐轮超额表 + 切换流水）。"""
    if not series:
        return ""
    lt = series["latest"]
    is_off = (lt["active_regime"] == "IC_DUAL")
    hero_cls = "rs-hero is-offense" if is_off else "rs-hero is-defense"
    if is_off and lt.get("armed_exit"):
        state_txt = "低谷进攻态（右侧止盈监控中 · 破 MA60 退）"
    elif is_off:
        state_txt = "A 股低谷进攻态 · 滚 IC + 3 资产永久双池"
    else:
        state_txt = "常态防守态 · 红利 2.0（均衡基准）"

    disc_txt = "{:+.1f}%".format(lt["basis_med3"]) if lt.get("basis_med3") is not None else "—"
    ma_diff = ((lt["spot"] / lt["ma60"] - 1.0) * 100.0) if lt.get("ma60") else 0.0
    one_lot = lt.get("one_lot_wan") or round(lt["spot"] * 200.0 / 10000.0, 1)

    hero = (
        '<div class="{cls}">'
        '<div class="rs-state"><small>当前执行状态（截至 {dt} · 1手IC≈{lot:.1f}万）</small><strong>{st}</strong></div>'
        '<div class="rs-kpi"><span>中证 500 现货</span><b>{sp:,.1f}</b><em>相对 MA60 {md:+.1f}%</em></div>'
        '<div class="rs-kpi"><span>真 5 年滚动分位</span><b>{pct:.1f}%</b><em>进 ≤25%(兜底10%) / 启退 ≥65%</em></div>'
        '<div class="rs-kpi"><span>IC 季月 3 日中位贴水</span><b>{disc}</b><em>进场共振门槛 ≥ +8.0%</em></div>'
        '<div class="rs-kpi"><span>60 日均线（MA60）</span><b>{ma:,.1f}</b><em>过 65% 后跌破即退</em></div>'
        '</div>'
    ).format(
        cls=hero_cls, dt=_esc(lt["date"]), lot=one_lot, st=_esc(state_txt),
        sp=lt["spot"], md=ma_diff, pct=lt["pct_5y"], disc=_esc(disc_txt), ma=lt["ma60"],
    )

    if not series.get("ready"):
        return (
            '<section class="rs-panel">'
            '<div class="rs-head"><b>红利增强 · 红利 2.0 + IC 进攻策略</b><span>数据截至 {dt}</span></div>'
            '{hero}'
            '<div class="rs-warn"><b>回测暂未就绪：</b>{msg}</div>'
            '</section>'
        ).format(dt=_esc(series["end"]), hero=hero, msg=_esc(series.get("reason") or "底层数据未就绪"))

    ext_spot_ready = series.get("ext_spot_ready", True)
    ext_warn = ""
    if not ext_spot_ready:
        ext_warn = (
            '<div class="rs-warn"><b>扩展历史回退提示：</b>2014-07 起扩展中证 500 现货未就绪，'
            '当前分位为较短窗口回退结果（非真 5 年窗口），请刷新数据后再参考早期信号。</div>'
        )

    rg = series["reality_gate"]
    gate_cls = "rs-gate pass" if rg["pass"] else "rs-gate fail"
    gate_lbl = "✓ 1.0× 主线现实放行门通过" if rg["pass"] else "⚠ 1.0× 主线现实放行门未通过（建议死守红利 2.0）"
    gate_bar = (
        '<div class="{cls}">'
        '<span><b>{lbl}</b> · 相对红利 2.0 年化净超额 '
        '<span class="{ac}">{aa:+.2f}%</span>（门槛 ≥ +1.50%）</span>'
        '<span>夏普差值 <span class="{sc}">{sd:+.2f}</span> · MDD <b>{mdd:.1f}%</b>（≥-35%）· 逐轮胜率 <b>{w}/{t}</b>（防守切换 0.50% 摩擦）</span>'
        '</div>'
    ).format(
        cls=gate_cls, lbl=gate_lbl,
        ac="up" if rg["ann_alpha"] >= 0 else "down", aa=rg["ann_alpha"],
        sc="up" if rg["sharpe_diff"] >= 0 else "down", sd=rg["sharpe_diff"],
        mdd=rg.get("mdd") if rg.get("mdd") is not None else 0.0,
        w=rg["wins"], t=rg["total"],
    )

    rg2 = series.get("ref2x_reality_gate")
    if rg2:
        g2_cls = "rs-gate pass" if rg2["pass"] else "rs-gate fail"
        g2_lbl = "✓ 1.7× 两档方案放行门通过" if rg2["pass"] else "⚠ 1.7× 两档方案未过放行门（建议锁定 1.0× 主线）"
        gate_bar += (
            '<div class="{cls}">'
            '<span><b>{lbl}</b> · 对称 5 日 MA60 两档相对红利 2.0 年化净超额 '
            '<span class="{ac}">{aa:+.2f}%</span></span>'
            '<span>夏普差值 <span class="{sc}">{sd:+.2f}</span> · MDD <b>{mdd:.1f}%</b>（≥-35%）· 逐轮胜率 <b>{w}/{t}</b>（18%提保+4.5σ+急跌阀 · 常规多手建议≥250万）</span>'
            '</div>'
        ).format(
            cls=g2_cls, lbl=g2_lbl,
            ac="up" if rg2["ann_alpha"] >= 0 else "down", aa=rg2["ann_alpha"],
            sc="up" if rg2["sharpe_diff"] >= 0 else "down", sd=rg2["sharpe_diff"],
            mdd=rg2.get("mdd") if rg2.get("mdd") is not None else 0.0,
            w=rg2["wins"], t=rg2["total"],
        )

    lines_cfg = [
        ("rot", "红利增强 1.0×（主线）", "var(--rs-main)", 2.4, series["rot_nav"], series["rot_stats"]),
    ]
    if series.get("ref2x_nav") and series.get("ref2x_stats"):
        lines_cfg.append(
            ("ref2x", "红利增强 1.7×（两档方案）", "var(--rs-ref2)", 2.0, series["ref2x_nav"], series["ref2x_stats"])
        )
    lines_cfg.extend([
        ("div", "纯红利 2.0", "var(--rs-div)", 1.7, series["div_nav"], series["div_stats"]),
        ("dual", "纯 IC+3资产双池", "var(--rs-dual)", 1.6, series["dual_nav"], series["dual_stats"]),
    ])
    if len(lines_cfg) < 4 and series.get("perm_nav") and series.get("perm_stats"):
        lines_cfg.append(
            ("perm", "纯永久组合", "var(--rs-perm)", 1.5, series["perm_nav"], series["perm_stats"])
        )

    payload = {
        "d": series["dates"],
        "reg": [1 if x == "IC_DUAL" else 0 for x in series["regime_path"]],
        "def_lbl": "红利 2.0",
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
        if k == "rot":
            extra_row = '<div class="rs-mrow"><span>防守 / 进攻占比</span><em>{d:.0f}% / {o:.0f}%</em></div>'.format(
                d=series["defense_pct"], o=series["offense_pct"])
        elif k == "ref2x":
            rm2 = series.get("ref2x_risk_meta") or {}
            extra_row = '<div class="rs-mrow"><span>风险度/抽血/余粮</span><em>{mr:.1f}% / {dr}次 / {mp:.1f}%</em></div>'.format(
                mr=rm2.get("max_risk_deg", 0.0), dr=rm2.get("l1_draws", 0), mp=rm2.get("min_perm_ratio", 100.0))
        elif k == "div":
            extra_row = '<div class="rs-mrow"><span>策略定位</span><em>常态底仓基准</em></div>'
        elif k == "dual":
            extra_row = '<div class="rs-mrow"><span>策略定位</span><em>低谷进攻基准</em></div>'
        else:
            extra_row = '<div class="rs-mrow"><span>策略定位</span><em>全天候底仓基准</em></div>'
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

    c2_by_no = {c["cycle_no"]: c for c in (series.get("ref2x_cycles") or [])}
    cyc_rows = []
    for c in series["cycles"]:
        ex_cls = "up" if c["net_excess"] >= 0 else "down"
        mdd_txt = "{:.1f}%".format(c["ic_mdd"]) if c["ic_mdd"] is not None else "—"
        dr_txt = str(c["ic_draws"]) if c["ic_draws"] is not None else "—"
        c2 = c2_by_no.get(c["cycle_no"])
        c2_txt = "{:+.1f}%（MDD {:.1f}%）".format(c2["rot_ret"], c2["mdd"]) if c2 else "—"
        cyc_rows.append(
            "<tr><td>第 {no} 轮</td><td>{ent} → {ext}（{days}日）</td><td>{rsn}</td>"
            "<td>{ic:+.1f}%</td><td>{c2}</td><td>{dv:+.1f}%</td><td><b class=\"{ec}\">{ex:+.1f}%</b></td>"
            "<td>{mdd}</td><td>{dr}</td><td>{ly:.1f}年</td></tr>".format(
                no=c["cycle_no"], ent=_esc(c["enter_date"]), ext=_esc(c["exit_date"]),
                days=c["days"], rsn=_esc(c["enter_reason"]),
                ic=c["ic_ret"], c2=c2_txt, dv=c["div_ret"], ec=ex_cls, ex=c["net_excess"],
                mdd=mdd_txt, dr=dr_txt, ly=c["lookback_yrs"],
            )
        )
    cyc_table = (
        '<div class="rs-sec-title">逐轮进攻窗口净超额核验（1.0× 主线 / 1.7× 两档方案 vs 同期红利 2.0）</div>'
        '<div class="rs-tbl-wrap"><table class="rs-tbl">'
        '<thead><tr><th>轮次</th><th>T+1 执行区间</th><th>入场触发依据</th>'
        '<th>1.0× 收益</th><th>1.7× 方案</th><th>同期红利 2.0</th><th>1.0× 净超额</th>'
        '<th>1.0× 回撤</th><th>抽血次数</th><th>5Y实看样本</th></tr></thead>'
        '<tbody>{}</tbody></table></div>'
    ).format("".join(cyc_rows) if cyc_rows else '<tr><td colspan="10">共同窗口内尚未触发进攻轮次</td></tr>')

    ev_rows = []
    for e in reversed(series["events"]):
        to_off = (e["to"] == "IC_DUAL")
        tag = '<span class="rs-tag {}">{}</span>'.format(
            "to-offense" if to_off else "to-defense",
            "切入 IC+3资产双池" if to_off else "切回 红利 2.0",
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
        '<th>中证500</th><th>真5年分位</th><th>MA60</th><th>3日中位贴水</th></tr></thead>'
        '<tbody>{}</tbody></table></div>'
    ).format(
        len(series["events"]),
        "".join(ev_rows) if ev_rows else '<tr><td colspan="8">共同窗口内尚未触发状态切换</td></tr>',
    )

    dm = series["dual_meta"]
    win_note = (
        "5Y 分位已扩展至 2014-07 起真 5 年窗口（严格 fail-closed 校验）"
        if ext_spot_ready else
        "当前 5Y 分位处于扩展历史未就绪的短窗口回退状态"
    )
    note = (
        "共同窗口 {start} → {end}（{pts} 个交易日）。常态持有<b>红利 2.0</b>（占比 {dp:.1f}%）；"
        "满足冷却期（退出后 ≥60 交易日）且中证 500 触发<b>「真 5 年分位 ≤ 25% 且 近 3 日 IC 季月年化贴水中位数 ≥ +8.0%」</b>"
        "或极端深坑兜底<b>「真 5 年分位 ≤ 10%」</b>时，次一交易日（T+1）收盘切入"
        "<b>IC（term_slope + 提前 3 日换月）+ 去短债 3 资产永久底仓</b>（35% 期货户现金垫 + 65% 3 资产 ETF，511010=0%，"
        "18% 公司保证金 + 4.5σ 动态水线，全周期最大风险度 {mrd:.1f}%，零强平、换月断档 {st} 天）；"
        "持有满 20 日后若真 5 年分位站上 <b>≥ 65%</b> 则开启右侧止盈开关，此后收盘跌破 <b>MA60</b> 切回红利 2.0。"
        "防守⇄进攻扣 <b>0.50%</b> 双边摩擦，<b>1.7× 两档方案</b>在进攻态内按连续 5 日站上/跌破 MA60 对称升降档（档内摩擦 0.20%，并绑定偏离 MA200 ≥+30% 武装后破 MA20 急跌阀门）。"
        "资金分层与整数手铁律：按 <code>floor(实时总权益 × 目标杠杆 / 单手IC)</code> 定仓；<b>0→1 首手容差</b>：当 <code>floor=0</code> 但 <code>单手IC / 总权益 ≤ 1.5×</code>（多手带降档上限 1.7×，单手无降档留 0.2× 缓冲；如 70–100 万低谷遇 100–135 万/手 IC）允许开 <b>1 手</b>，≥1 手后严格 floor 绝不超配；"
        "常规多手 1.0× 建议 ≥150 万，1.7× 两档建议 ≥250 万且顶部放行门通过（含 MDD ≥ -35% 与零强平）后启用。注：网页曲线为连续杠杆与{liq_lbl}，实盘由作战中心按 floor() 输出整数手指令。{wn}。"
    ).format(
        start=series["start"], end=series["end"], pts=series["points"],
        dp=series["defense_pct"], mrd=dm["max_risk_deg"], st=dm.get("stale_pos_days", 0),
        liq_lbl=fe.liq_basis_label(
            series.get("liq_basis", dm.get("liq_basis", "close_only")),
            series.get("liq_intraday_days", dm.get("liq_intraday_days", 0)),
            series.get("liq_close_only_days", dm.get("liq_close_only_days", 0)),
        ),
        wn=win_note,
    )

    return (
        '<section class="rs-panel">'
        '<div class="rs-head"><b>红利增强 · 红利 2.0 + IC 进攻策略（1.0× 主线 · 1.7× 两档方案）</b>'
        '<span>共同窗口 {start} → {end} · 浅红底色为低谷进攻区间</span></div>'
        '{hero}'
        '{ext_warn}'
        '{gate_bar}'
        '<div class="rs-ctrl">'
        '<div class="rs-legend" id="rsLegend" role="group" aria-label="曲线显示控制">{legend}</div>'
        '<div class="pm-range" id="rsRange" role="group" aria-label="时间区间">'
        '<button type="button" data-span="1y">近1年</button>'
        '<button type="button" data-span="3y">近3年</button>'
        '<button type="button" data-span="all" class="on">全部</button></div>'
        '</div>'
        '<div class="rs-chart" id="rsChart">'
        '<canvas id="rsCanvas" role="img" aria-label="红利增强策略与基准净值对比"></canvas>'
        '<div class="pf-tip" id="rsTip"></div></div>'
        '<div class="rs-hint">浅红底色区间 = 滚 IC+3资产永久双池进攻态（term_slope 提前3日换月）· 滚轮/双指缩放 · 点击曲线锁定当日读数 · 点击空白全屏</div>'
        '<div class="rs-fs" id="rsFs" hidden>'
        '<div class="rs-fs-bar"><span>红利增强策略走势 · 全屏</span>'
        '<button type="button" id="rsFsReset">复位</button>'
        '<button type="button" id="rsFsClose">关闭 ✕</button></div>'
        '<div class="rs-fs-body"><canvas id="rsFsCanvas"></canvas><div class="pf-tip" id="rsFsTip"></div></div>'
        '</div>'
        '<script type="application/json" id="rsData">{payload}</script>'
        '<script>{js}</script>'
        '<div class="rs-metrics">{cards}</div>'
        '{cyc_table}'
        '{ev_table}'
        '<div class="rs-spec"><div class="rs-spec-h">第一性原理策略框架 · 红利增强（红利 2.0 + IC 进攻双池）<span>常态用高股息复利防守，仅在中证 500 估值低谷切入贴水期指 + 3 资产永久双池获取赔率</span></div><div class="rs-spec-grid"><div class="rs-spec-item"><b>01 常态防守底仓</b><small>满仓执行「红利 2.0（均衡基准）」，用高股息现金流与低波分散打底，不预测短期涨跌。</small></div><div class="rs-spec-item"><b>02 低谷切入进攻</b><small>中证 500 真 5 年分位 ≤ 25% 且 3 日中位贴水 ≥ +8%（或 ≤ 10% 深坑兜底）且无冷却期时，T+1 切入「滚 IC + 去短债 3 资产永久」双池。</small></div><div class="rs-spec-item"><b>03 右侧止盈退防</b><small>持仓满 20 日且真 5 年分位 ≥ 65% 开启止盈开关，此后任意 1 日收盘跌破 MA60 即 T+1 全退回红利 2.0（冷却 60 日）。</small></div><div class="rs-spec-item"><b>04 放行门与整数手</b><small>1.0× 为主线，1.7× 两档需过现实放行门（超额、夏普、MDD ≥ -35% 与零强平）；实盘按 floor() 输出整数手。</small></div></div></div>'
        '<div class="rs-note"><b>策略口径、风控纪律与资金分层：</b>{note}</div>'
        '</section>'
    ).format(
        start=series["start"], end=series["end"], hero=hero, ext_warn=ext_warn,
        gate_bar=gate_bar, legend=legend,
        payload=json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        js=RS_CHART_JS, cards="".join(cards), cyc_table=cyc_table, ev_table=ev_table, note=note,
    )
