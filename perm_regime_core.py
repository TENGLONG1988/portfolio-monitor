#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""「永久增强 · 两档 IC 进攻策略」引擎（永久投资组合 ⇄ 左侧 1.0× IC + 3 资产永久 ⇄ 右侧 1.7× IC + 3 资产永久）。

经 15 年全周期网格（2011-12 → 2026-12）+ 前后半段样本外 + 7.4 年真实合约级 + 整数手实盘模拟
四重红蓝对抗审计定稿（详见 docs/strategies/perm_regime_v2_research.md）。实盘主线杠杆单一事实源为
STAGE2_LIVE_LEV（当前 1.7×），18% 提保 + 4.5σ 动态水位 + 急跌阀压测下守住 >=10% ETF 余粮。
1. 防守态（PERMANENT）：常态 100% 持有场内永久投资组合（/permanent 主策略），吃全天候低波复利。
2. 左侧 1.0× 底仓态（IC_1X）：冷却期（60 日）满且满足「真 5 年分位 <= 25% 且 IC 季月 3 日中位年化贴水 >= +8.0%」
   或极端深坑兜底「真 5 年分位 <= 10%」时，次一交易日（T+1）切入 1.0× IC + 65% 去短债 3 资产永久底仓
   （513500 1/6 + 513100 1/6 + 511260 1/3 + 518880 1/3，511010 = 0% 去重短债），35% 现金垫全额常驻期货户。
3. 右侧高杠杆态（IC_HIGH：实盘主线 STAGE2_LIVE_LEV = 1.7×，旧的 2.0×/2.5× 上限对比已移除）：
   - 处于 IC_1X 且中证 500 连续 5 个交易日收盘 > MA60（1 个完整交易周趋势确认）→ T+1 升至目标杠杆；
   - 处于 IC_HIGH 且连续 5 个交易日收盘 < MA60 → T+1 对称降回 1.0×（保留底仓、防范 2012 级假突破）；
   - 急跌阀门：偏离 MA200 ≥ +30% 武装后任意 1 日收盘破 MA20 → T+1 立即降回 1.0×（强绑定主线）。
   - 现金垫按每 1.0× 名义配 35% 全额常驻期货户（1.7× ≈ 59.5% 期货户 + 40.5% 3 资产 ETF）。
4. 最高优先级退出（E3a）：持股满 20 交易日且真 5 年分位 >= 65% 后开启止盈开关（armed_exit=True），
   此后任意 1 日收盘 < MA60 立即（优先于 5 日降杠杆）于 T+1 全部退出回 PERMANENT，进入 60 日冷却期。
5. 整数手定仓铁律：任何升档/换月按当日实时总权益向下取整：手数 = floor(当前总权益 × 目标杠杆 / 单手IC名义)，
   严禁按初始本金固定翻倍；建议实盘资金门槛 >= 150 万元。
6. 严格零依赖 dividend_core，独立缓存与冷启动，避免拖慢页面。
"""
import datetime
import math
import html as _html
import json
import os
import statistics
import sys

_BASE = os.path.dirname(os.path.abspath(__file__))
if _BASE not in sys.path:
    sys.path.insert(0, _BASE)

import dual_pool_core as dpc
import futures_engine as fe
import permanent_core as pc
import regime_switch_core as rs
from cache_io import TTLCache
from metrics import RF, nav_stats

CACHE_TTL = 1800
_CACHE = TTLCache(CACHE_TTL)

# 永久底仓保留主体不动，单次切换保守双边摩擦 0.20%
SWITCH_FRICTION = 0.0020

# 两档杠杆与对称趋势确认参数（经 15 年全网格与样本外实证锁定）
STAGE1_LEV = 1.0
STAGE2_LIVE_LEV = 1.7        # 18% 提保 + 4.5σ 压测下守住 >=10% ETF 余粮的实盘主线
GATE_MAX_MDD = -35.0         # 现实放行门最大回撤底线（跌破 -35% 即一票否决）
FIRST_LOT_MAX_LEV = 1.5      # 0→1 首手容差：多手带降档上限 1.7×，单手无降档上限 1.5×（≥1手仍严格 floor）
PANIC_MA_WIN = 20            # 急跌阀门短均线窗口
PANIC_MA200_WIN = 200        # 偏离度锚定均线窗口
PANIC_BUBBLE_ARM = 0.30      # 偏离 MA200 >= +30% 武装急跌阀门
PANIC_BUBBLE_DISARM = 0.10   # 偏离 MA200 <= +10% 解除急跌阀门
MA_CONFIRM_DAYS = 5
PCT_WIN = 1260
MA_WIN = 60
BASIS_MED_WIN = 3
MIN_WARMUP = 250
ENTER_PCT = 0.25
ENTER_BASIS_ANN = 8.0
EXTREME_PCT = 0.10
EXIT_ARM_PCT = 0.65
MIN_HOLD_DAYS = 20
COOLDOWN_DAYS = 60
MIN_CAPITAL_WAN = 150.0
EXT_SPOT_START = datetime.date(2014, 7, 1)

# 进攻态去短债 3 资产永久底仓（期货 35% 现金垫已替代 511010 短债/现金腿）
OFFENSE_PERM_WEIGHTS = {
    "513500": 1.0 / 6.0,
    "513100": 1.0 / 6.0,
    "511260": 1.0 / 3.0,
    "518880": 1.0 / 3.0,
    "511010": 0.0,
}

# 直接复用 regime_switch_core 的样式与交互图表引擎，零重复代码
PR_CSS = rs.RS_CSS
PR_CHART_JS = rs.RS_CHART_JS


def _esc(s):
    return _html.escape(str(s), quote=True)


def _fmt_pct(v, signed=True):
    if v is None:
        return "—"
    return ("{:+.1f}%" if signed else "{:.1f}%").format(v)


def _fmt_ratio(v):
    return "—" if v is None else "{:.2f}".format(v)


def compute_two_stage_signals(
    dates, spot_map, ic_ann_disc_map=None, ext_spot_map=None,
    pct_win=PCT_WIN, ma_win=MA_WIN, basis_med_win=BASIS_MED_WIN,
):
    """严格因果计算每日真 5 年滚动分位、MA60 与 IC 季月 3 日中位贴水（支持 2014 扩展现货历史）。"""
    # 合并扩展现货历史（严格按日期升序，仅使用 <= d 的历史点，零未来函数）
    merged = {}
    if ext_spot_map:
        for d, v in ext_spot_map.items():
            if v is not None:
                merged[d] = float(v)
    for d in dates:
        merged[d] = float(spot_map[d])

    all_dates = sorted(merged.keys())
    all_px = [merged[d] for d in all_dates]
    pos_map = {d: idx for idx, d in enumerate(all_dates)}

    pct_5y = []
    ma60 = []
    basis_med3 = []
    lookback_days = []
    disc_hist = []

    for d in dates:
        idx = pos_map[d]
        px = all_px[idx]
        # 真 5 年滚动窗口（含扩展历史，避免 2019-2023 早期冷启动截断失真）
        lo_p = max(0, idx - pct_win + 1)
        win_p = all_px[lo_p:idx + 1]
        pct_5y.append(sum(1 for x in win_p if x <= px) / float(len(win_p)))
        lookback_days.append(len(win_p))

        lo_m = max(0, idx - ma_win + 1)
        win_m = all_px[lo_m:idx + 1]
        ma60.append(sum(win_m) / float(len(win_m)))

        raw_d = ic_ann_disc_map.get(d) if ic_ann_disc_map else None
        disc_hist.append(float(raw_d) if raw_d is not None else None)
        recent = [x for x in disc_hist[max(0, len(disc_hist) - basis_med_win):] if x is not None]
        basis_med3.append(statistics.median(recent) if recent else None)

    return {
        "pct_5y": pct_5y,
        "ma60": ma60,
        "basis_med3": basis_med3,
        "lookback_days": lookback_days,
    }


def simulate_perm_regime_v2(
    dates, spot_map, perm_nav_map, dual_ref_map=None,
    ic_ann_disc_map=None, ext_spot_map=None,
    lev_stage2=STAGE2_LIVE_LEV, ma_confirm_days=MA_CONFIRM_DAYS,
    switch_friction=SWITCH_FRICTION,
    pct_win=PCT_WIN, ma_win=MA_WIN, basis_med_win=BASIS_MED_WIN,
    min_warmup=MIN_WARMUP, enter_pct=ENTER_PCT, enter_basis_ann=ENTER_BASIS_ANN,
    extreme_pct=EXTREME_PCT, exit_arm_pct=EXIT_ARM_PCT,
    min_hold_days=MIN_HOLD_DAYS, cooldown_days=COOLDOWN_DAYS,
    leg_runner=None,
    stage_switch_friction=None,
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
    """永久增强两档策略严格 T+1 状态机回测（实盘主线 STAGE2_LIVE_LEV，含急跌阀门；旧 2.0×/2.5× 已移除）。

    状态转移优先级（严格写死，杜绝高位该退不退）：
      1. 最高优先级：若处于进攻态（IC_1X / IC_HIGH）且 armed_exit=True 且 close < MA60（1 日即触发）
         → T+1 全部退出回 PERMANENT，进入 cooldown_days 冷却期；
      2. 第二优先级：未触发退出时，若处于 IC_HIGH 且连续 ma_confirm_days 日收盘 < MA60
         → T+1 降回 IC_1X（保留 1.0× 底仓，防范假突破）；
      3. 第三优先级：若处于 IC_1X 且连续 ma_confirm_days 日收盘 > MA60
         → T+1 升至 IC_HIGH（目标杠杆 lev_stage2）。
    """
    n = len(dates)
    if n < 2:
        return None

    sig = compute_two_stage_signals(
        dates, spot_map, ic_ann_disc_map=ic_ann_disc_map, ext_spot_map=ext_spot_map,
        pct_win=pct_win, ma_win=ma_win, basis_med_win=basis_med_win,
    )
    pct_arr = sig["pct_5y"]
    ma_arr = sig["ma60"]
    b3_arr = sig["basis_med3"]
    lb_arr = sig["lookback_days"]

    p0 = float(perm_nav_map[dates[0]])
    perm_norm = [float(perm_nav_map[d]) / p0 * 100.0 for d in dates]

    # 状态机：严格 T 日收盘生成信号 -> T+1 日收盘执行切换（T+1 当日仍赚旧态，T+2 开始赚新态）
    state = "PERMANENT"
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
    # 记录每次执行后的连续区间 [(state, start_idx, end_idx)]
    segments = []
    seg_start = 0

    for i, d in enumerate(dates):
        sp = float(spot_map[d])
        p5 = pct_arr[i]
        m60 = ma_arr[i]
        b3 = b3_arr[i]

        # 1) 执行前一日触发的 T+1 切换（当日收盘生效，故当日收益仍属旧态）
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
                "spot": round(float(spot_map[dates[pending_sig_idx]]), 1),
                "pct_5y": round(pct_arr[pending_sig_idx] * 100.0, 1),
                "ma60": round(ma_arr[pending_sig_idx], 1),
                "basis_med3": round(b3_arr[pending_sig_idx], 1) if b3_arr[pending_sig_idx] is not None else None,
                "lookback_yrs": round(lb_arr[pending_sig_idx] / 252.0, 1),
            })
            if state == "PERMANENT":
                hold_days = 0
                armed_exit = False
                cooldown_left = cooldown_days
                above_streak = 0
                below_streak = 0
                bubble_armed = False
            elif old_state == "PERMANENT" and state == "IC_1X":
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

        # 2) 当日收盘后生成次日（T+1）信号
        if state == "PERMANENT":
            if cooldown_left > 0:
                cooldown_left -= 1
            elif lb_arr[i] >= min_warmup:
                cond_a2 = (p5 <= enter_pct) and (b3 is not None and b3 >= enter_basis_ann)
                cond_ext = (p5 <= extreme_pct)
                if cond_a2 or cond_ext:
                    pending_to = "IC_1X"
                    pending_sig_idx = i
                    pending_reason = (
                        "左侧低谷共振（5Y分位 {:.1f}% ≤ {:.0f}% 且 3日中位贴水 {:+.1f}% ≥ +{:.0f}%）".format(
                            p5 * 100.0, enter_pct * 100.0, b3, enter_basis_ann)
                        if cond_a2 else
                        "极端深坑兜底（5Y分位 {:.1f}% ≤ {:.0f}%）".format(p5 * 100.0, extreme_pct * 100.0)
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
            # 严格按优先级判定：E3a 全退 > 急跌阀门降档 > 5日破MA60降档 > 5日站MA60升档
            if armed_exit and sp < m60:
                pending_to = "PERMANENT"
                pending_sig_idx = i
                pending_reason = "右侧止盈退出（5Y分位曾 ≥{:.0f}% 且收盘破 MA60）".format(exit_arm_pct * 100.0)
            elif panic_guard and state == "IC_HIGH" and bubble_armed and ma20_arr is not None and sp < ma20_arr[i]:
                pending_to = "IC_1X"
                pending_sig_idx = i
                panic_triggers += 1
                pending_reason = "急跌阀门降档（偏离 MA200 ≥ +{:.0f}% 已武装且收盘破 MA{}，降回 1.0×）".format(panic_arm * 100.0, panic_ma_win)
            elif state == "IC_HIGH" and below_streak >= ma_confirm_days:
                pending_to = "IC_1X"
                pending_sig_idx = i
                pending_reason = "右侧防守降档（连续 {} 日收盘 < MA60，降回 1.0×）".format(ma_confirm_days)
            elif state == "IC_1X" and above_streak >= ma_confirm_days:
                pending_to = "IC_HIGH"
                pending_sig_idx = i
                pending_reason = "右侧趋势确认（连续 {} 日收盘 > MA60，升至 {:.1f}×）".format(
                    ma_confirm_days, lev_stage2)

    segments.append((state, seg_start, n - 1))

    # 3) 按段拼接真实净值曲线（每段进攻窗口按当前杠杆独立复位双池引擎，无外部 runner 时用代理回退）
    rot_nav = [100.0] * n
    cur_val = 100.0
    max_risk_all = 0.0
    total_draws = 0
    any_liq = False
    liq_intraday_total = 0
    liq_close_total = 0
    min_perm_ratio_all = 100.0
    seg_meta = []

    for s_idx, (st, i0, i1) in enumerate(segments):
        prev_st = segments[s_idx - 1][0] if s_idx > 0 else None
        open_fee_scale = 1.0
        if s_idx > 0:
            if prev_st in ("IC_1X", "IC_HIGH") and st in ("IC_1X", "IC_HIGH"):
                prev_lev = STAGE1_LEV if prev_st == "IC_1X" else lev_stage2
                new_lev = STAGE1_LEV if st == "IC_1X" else lev_stage2
                if new_lev > prev_lev:
                    open_fee_scale = max(0.0, (new_lev - prev_lev) / max(new_lev, 1e-9))
                    fric = stage_switch_friction if stage_switch_friction is not None else switch_friction * open_fee_scale
                else:
                    open_fee_scale = 0.0
                    fric = stage_switch_friction if stage_switch_friction is not None else switch_friction * (abs(new_lev - prev_lev) / max(prev_lev, 1e-9))
            else:
                fric = switch_friction
            cur_val *= (1.0 - fric)
        rot_nav[i0] = cur_val
        if i1 <= i0:
            seg_meta.append({"state": st, "i0": i0, "i1": i1, "max_risk": 0.0, "draws": 0, "min_perm": 100.0, "liq": False})
            continue
        if st == "PERMANENT":
            base_p = perm_norm[i0]
            for j in range(i0 + 1, i1 + 1):
                rot_nav[j] = cur_val * (perm_norm[j] / base_p)
            cur_val = rot_nav[i1]
            seg_meta.append({"state": st, "i0": i0, "i1": i1, "max_risk": 0.0, "draws": 0, "min_perm": 100.0, "liq": False})
        else:
            target_lev = STAGE1_LEV if st == "IC_1X" else lev_stage2
            lev = target_lev
            lots_used = None
            if integer_lots:
                equity_rmb = float(account_capital) * (cur_val / 100.0)
                one_lot_notional = float(spot_map[dates[i0]]) * float(ic_mult)
                lots_used = int(math.floor(equity_rmb * target_lev / max(one_lot_notional, 1e-9)))
                if lots_used == 0 and first_lot_max_lev is not None and (one_lot_notional / max(equity_rmb, 1e-9)) <= float(first_lot_max_lev):
                    lots_used = 1
                if lots_used <= 0:
                    base_p = perm_norm[i0]
                    for j in range(i0 + 1, i1 + 1):
                        rot_nav[j] = cur_val * (perm_norm[j] / base_p)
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
                min_perm_ratio_all = min(min_perm_ratio_all, mp)
                any_liq = any_liq or lq
                seg_meta.append({"state": st, "i0": i0, "i1": i1, "max_risk": mr, "draws": dr, "min_perm": mp, "liq": lq, **({"lots": lots_used, "eff_lev": round(lev, 4), "target_lev": target_lev} if integer_lots else {})})
            else:
                # 离线单测无合约引擎时的代理收益：用 dual_ref_map（1.0×）或现货杠杆放大
                base_p = perm_norm[i0]
                for j in range(i0 + 1, i1 + 1):
                    if dual_ref_map is not None and lev == 1.0:
                        r = float(dual_ref_map[dates[j]]) / float(dual_ref_map[dates[j - 1]]) - 1.0
                    else:
                        r_sp = float(spot_map[dates[j]]) / float(spot_map[dates[j - 1]]) - 1.0
                        r_pm = perm_norm[j] / perm_norm[j - 1] - 1.0
                        pw = max(0.0, 1.0 - 0.35 * lev)
                        r = lev * r_sp + pw * r_pm
                    cur_val *= max(0.01, 1.0 + r)
                    rot_nav[j] = cur_val
                seg_meta.append({"state": st, "i0": i0, "i1": i1, "max_risk": 0.0, "draws": 0, "min_perm": 100.0, "liq": False})

    # 4) 汇总完整进攻轮次（从离开 PERMANENT 到回到 PERMANENT 或序列末尾）
    cycles = []
    cyc_no = 0
    in_cyc = False
    c_start_idx = 0
    c_enter_reason = ""
    c_enter_lb = 0.0
    c_max_risk = 0.0
    c_draws = 0
    c_min_perm = 100.0
    c_has_high = False
    c_delev_cnt = 0

    for sm in seg_meta:
        st, i0, i1 = sm["state"], sm["i0"], sm["i1"]
        if st != "PERMANENT":
            if not in_cyc:
                in_cyc = True
                cyc_no += 1
                c_start_idx = i0
                c_max_risk = sm["max_risk"]
                c_draws = sm["draws"]
                c_min_perm = sm["min_perm"]
                c_has_high = (st == "IC_HIGH")
                c_delev_cnt = 0
                ev_match = next((e for e in events if e["exec_idx"] == i0 and e["from"] == "PERMANENT"), None)
                c_enter_reason = ev_match["reason"] if ev_match else "低谷入场"
                c_enter_lb = ev_match["lookback_yrs"] if ev_match else round(lb_arr[i0] / 252.0, 1)
            else:
                c_max_risk = max(c_max_risk, sm["max_risk"])
                c_draws += sm["draws"]
                c_min_perm = min(c_min_perm, sm["min_perm"])
                if st == "IC_HIGH":
                    c_has_high = True
                elif st == "IC_1X" and c_has_high:
                    c_delev_cnt += 1
        elif in_cyc:
            # 结束本轮（在 i0 退出回 PERMANENT）
            sub_nav = rot_nav[c_start_idx:i0 + 1]
            pk = sub_nav[0]
            sub_mdd = 0.0
            for v in sub_nav:
                if v > pk:
                    pk = v
                sub_mdd = min(sub_mdd, (v / pk - 1.0) * 100.0)
            # 本轮净收益（含切入切出摩擦）
            rot_c_ret = (rot_nav[i0] / rot_nav[c_start_idx] - 1.0) * 100.0
            pm_c_ret = (perm_norm[i0] / perm_norm[c_start_idx] - 1.0) * 100.0
            cycles.append({
                "cycle_no": cyc_no,
                "enter_date": dates[c_start_idx],
                "exit_date": dates[i0],
                "days": i0 - c_start_idx,
                "enter_reason": c_enter_reason,
                "rot_ret": round(rot_c_ret, 1),
                "perm_ret": round(pm_c_ret, 1),
                "net_excess": round(rot_c_ret - pm_c_ret, 1),
                "mdd": round(sub_mdd, 1),
                "max_risk": round(c_max_risk, 1),
                "draws": c_draws,
                "min_perm": round(c_min_perm, 1),
                "reached_high": c_has_high,
                "delev_count": c_delev_cnt,
                "lookback_yrs": c_enter_lb,
            })
            in_cyc = False

    if in_cyc:
        i_end = n - 1
        sub_nav = rot_nav[c_start_idx:i_end + 1]
        pk = sub_nav[0]
        sub_mdd = 0.0
        for v in sub_nav:
            if v > pk:
                pk = v
            sub_mdd = min(sub_mdd, (v / pk - 1.0) * 100.0)
        rot_c_ret = (rot_nav[i_end] / rot_nav[c_start_idx] - 1.0) * 100.0
        pm_c_ret = (perm_norm[i_end] / perm_norm[c_start_idx] - 1.0) * 100.0
        cycles.append({
            "cycle_no": cyc_no,
            "enter_date": dates[c_start_idx],
            "exit_date": dates[i_end] + "（持仓中）",
            "days": i_end - c_start_idx,
            "enter_reason": c_enter_reason,
            "rot_ret": round(rot_c_ret, 1),
            "perm_ret": round(pm_c_ret, 1),
            "net_excess": round(rot_c_ret - pm_c_ret, 1),
            "mdd": round(sub_mdd, 1),
            "max_risk": round(c_max_risk, 1),
            "draws": c_draws,
            "min_perm": round(c_min_perm, 1),
            "reached_high": c_has_high,
            "delev_count": c_delev_cnt,
            "lookback_yrs": c_enter_lb,
        })

    rot_stats = nav_stats(rot_nav, dates, rf=RF)
    perm_stats = nav_stats(perm_norm, dates, rf=RF)
    ann_alpha = round((rot_stats["ann"] or 0.0) - (perm_stats["ann"] or 0.0), 2)
    sharpe_diff = round((rot_stats["sharpe"] or 0.0) - (perm_stats["sharpe"] or 0.0), 2)
    if ann_alpha == 0.0:
        ann_alpha = 0.0
    if sharpe_diff == 0.0:
        sharpe_diff = 0.0
    wins = sum(1 for c in cycles if c["net_excess"] > 0)
    mdd_val = rot_stats["mdd"]
    mdd_ok = (mdd_val is not None) and (mdd_val >= GATE_MAX_MDD)
    gate_pass = (ann_alpha >= 1.5) and mdd_ok and (not any_liq) and (len(cycles) == 0 or wins * 2 >= len(cycles))

    def_days = sum(1 for x in regime_path if x == "PERMANENT")
    s1_days = sum(1 for x in regime_path if x == "IC_1X")
    s2_days = sum(1 for x in regime_path if x == "IC_HIGH")
    last_sp = float(spot_map[dates[-1]])
    one_lot_wan = round(last_sp * 200.0 / 10000.0, 1)
    target_lev = 0.0 if state == "PERMANENT" else (STAGE1_LEV if state == "IC_1X" else lev_stage2)

    return {
        "start": dates[0],
        "end": dates[-1],
        "points": n,
        "dates": dates,
        "lev_stage2": lev_stage2,
        "ma_confirm_days": ma_confirm_days,
        "switch_friction": switch_friction,
        "regime_path": regime_path,
        "rot_nav": rot_nav,
        "perm_nav": perm_norm,
        "rot_stats": rot_stats,
        "perm_stats": perm_stats,
        "events": events,
        "seg_meta": seg_meta,
        "integer_lots": bool(integer_lots),
        "cycles": cycles,
        "defense_pct": round(def_days / float(n) * 100.0, 1),
        "stage1_pct": round(s1_days / float(n) * 100.0, 1),
        "stage2_pct": round(s2_days / float(n) * 100.0, 1),
        "offense_pct": round((s1_days + s2_days) / float(n) * 100.0, 1),
        "risk_meta": {
            "max_risk_deg": round(max_risk_all, 1),
            "l1_draws": total_draws,
            "min_perm_ratio": round(min_perm_ratio_all, 1),
            "liquidated": any_liq,
            "liq_basis": fe.liq_basis_of(liq_intraday_total, liq_close_total),
            "liq_intraday_days": liq_intraday_total,
            "liq_close_only_days": liq_close_total,
        },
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
        "latest": {
            "date": dates[-1],
            "active_stage": state,
            "active_regime": "PERMANENT" if state == "PERMANENT" else "IC_DUAL",
            "target_leverage": target_lev,
            "pending_to": pending_to,
            "pending_reason": pending_reason,
            "armed_exit": armed_exit,
            "hold_days": hold_days,
            "cooldown_left": cooldown_left,
            "above_ma_streak": above_streak,
            "below_ma_streak": below_streak,
            "ma_confirm_days": ma_confirm_days,
            "spot": round(last_sp, 1),
            "ma60": round(ma_arr[-1], 1),
            "pct_5y": round(pct_arr[-1] * 100.0, 1),
            "basis_med3": round(b3_arr[-1], 1) if b3_arr[-1] is not None else None,
            "lookback_yrs": round(lb_arr[-1] / 252.0, 1),
            "one_lot_wan": one_lot_wan,
            "min_capital_wan": MIN_CAPITAL_WAN,
        },
        "panic_guard": bool(panic_guard),
        "panic_triggers": panic_triggers,
    }


def simulate_perm_regime(
    dates, spot_map, perm_nav_map, dual_nav_map=None,
    ic_ann_disc_map=None, switch_friction=SWITCH_FRICTION, **kwargs,
):
    """兼容旧调用入口（默认运行 STAGE2_LIVE_LEV 主线对称 5 日 + 急跌阀策略）。"""
    return simulate_perm_regime_v2(
        dates, spot_map, perm_nav_map, dual_ref_map=dual_nav_map,
        ic_ann_disc_map=ic_ann_disc_map, switch_friction=switch_friction, **kwargs,
    )


def _compute_uncached():
    """在线拉取永久组合；IC 合约与 2014 扩展现货复用 roll 缓存单一事实源，产出 STAGE2_LIVE_LEV 主线数据。"""
    import roll_futures_core as rfc
    perm = pc.compute()
    if not perm or not perm.get("dates") or not perm.get("values"):
        return None
    perm_navs = pc._fetch_all()
    if not perm_navs or any(c not in perm_navs for c in dpc.PERM_CODES):
        return None

    rf_cache = rfc._load_cache() or {}
    ic_cached = rf_cache.get("IC") or {}
    if ic_cached.get("fut") and ic_cached.get("spot"):
        ic_data = ic_cached
    else:
        ic_data = fe.fetch_product("IC")
        rf_cache = {}
    if not ic_data or not ic_data.get("fut") or not ic_data.get("spot"):
        return None
    fut, spot = ic_data["fut"], ic_data["spot"]
    meta = fe.build_meta("IC", fut)
    if not meta:
        return None

    # 严格 fail-closed：必须取得自 2014-07-01 起的扩展中证 500 现货（优先复用 roll 缓存同源数据），
    # 保证 2019-07-01 起每日皆为真 5 年分位；缺失或样本未覆盖 2014-07 锚点即整体失败。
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

    perm_strat_map = dict(zip(perm["dates"], perm["values"]))
    perm_common = set.intersection(*[set(perm_navs[c]) for c in dpc.PERM_CODES])
    ic_valid = {
        d for d in (set(spot) & perm_common & set(perm_strat_map))
        if fe.candidates(fut, spot, meta, d, datetime.date.fromisoformat(d))
    }
    common_dates = sorted(ic_valid)
    if len(common_dates) < 260:
        return None

    near, far, _, qmap = fe.gap_signals(fut, spot, meta, common_dates, fe.WINDOW)

    ic_ann_disc = {}
    for d in common_dates:
        f_code = far.get(d) or near.get(d)
        fp = fe._close_of(fut.get(f_code, {}).get(d)) if f_code else None
        sp = spot.get(d)
        dl = (meta[f_code] - datetime.date.fromisoformat(d)).days if f_code in meta else 0
        if fp and sp and dl > 0:
            ic_ann_disc[d] = fe.ann_discount(sp, fp, dl)

    def _run_ic_leg(start_d, end_d, lev, open_fee_scale=1.0):
        sub_d = [d for d in common_dates if start_d <= d <= end_d]
        if len(sub_d) < 2:
            return None
        return dpc.simulate_dual_pool(
            "IC", fut, spot, meta, perm_navs, sub_d, near, far, qmap,
            dual_stress_dates=set(),
            capital_ratio=1.0 / float(lev),
            use_bridge=False,
            dynamic_target=True,
            use_iv_linkage=False,
            perm_weights=OFFENSE_PERM_WEIGHTS,
            roll_mode="term_slope",
            open_fee_scale=open_fee_scale,
        )

    # 实盘执行主策略：两档 1.7×（默认 18% 提保 + 4.5σ 水位线 + 强绑定急跌阀门）
    sim_2x = simulate_perm_regime_v2(
        common_dates, spot, perm_strat_map,
        ic_ann_disc_map=ic_ann_disc, ext_spot_map=ext_spot,
        lev_stage2=STAGE2_LIVE_LEV, ma_confirm_days=MA_CONFIRM_DAYS,
        switch_friction=SWITCH_FRICTION, leg_runner=_run_ic_leg,
        panic_guard=True,
    )
    if not sim_2x:
        return None

    s0 = float(spot[common_dates[0]])
    spot_norm = [float(spot[d]) / s0 * 100.0 for d in common_dates]
    spot_stats = nav_stats(spot_norm, common_dates, rf=RF)

    sim_2x["ready"] = True
    sim_2x["ext_spot_ready"] = bool(ext_spot)
    sim_2x["spot_nav"] = spot_norm
    sim_2x["spot_stats"] = spot_stats
    return sim_2x


def compute(force=False):
    """产出永久增强两档策略回测与当日信号（线程安全 TTL 缓存）。"""
    return _CACHE.get_or_compute(_compute_uncached, force=force)


def _stage_label(stage, armed_exit=False):
    if stage == "IC_HIGH":
        if armed_exit:
            return "右侧 1.7× 满载（过 65% 止盈监控 · 破 MA60 即退）"
        return "右侧 1.7× 进攻态 · 18%提保/4.5σ/急跌阀"
    if stage == "IC_1X":
        if armed_exit:
            return "左侧 1.0× 底仓（过 65% 止盈监控 · 破 MA60 即退）"
        return "左侧 1.0× 底仓态 · 35% 期货池 + 65% 3资产永久"
    return "常态防守态 · 100% 永久投资组合"


def render_block(series):
    """渲染「永久增强 · 两档 IC 进攻策略」完整网页板块（STAGE2_LIVE_LEV 实盘主线 + 急跌阀）。"""
    if not series:
        return ""
    lt = series["latest"]
    st_code = lt.get("active_stage", "PERMANENT")
    is_off = (st_code != "PERMANENT")
    hero_cls = "rs-hero is-offense" if is_off else "rs-hero is-defense"
    state_txt = _stage_label(st_code, lt.get("armed_exit", False))
    if lt.get("pending_to"):
        state_txt += " · 【明日 T+1 切换指令】"

    disc_txt = "{:+.1f}%".format(lt["basis_med3"]) if lt.get("basis_med3") is not None else "—"
    ma_diff = ((lt["spot"] / lt["ma60"] - 1.0) * 100.0) if lt.get("ma60") else 0.0
    fric_pct = series.get("switch_friction", SWITCH_FRICTION) * 100.0
    confirm_d = lt.get("ma_confirm_days", MA_CONFIRM_DAYS)

    if st_code == "IC_1X":
        ma_sub = "连续站上 {}/{} 日升 1.7×".format(lt.get("above_ma_streak", 0), confirm_d)
    elif st_code == "IC_HIGH":
        ma_sub = "连续跌破 {}/{} 日降回 1.0×".format(lt.get("below_ma_streak", 0), confirm_d)
    else:
        ma_sub = "相对 MA60 {:+.1f}%".format(ma_diff)

    hero = (
        '<div class="{cls}">'
        '<div class="rs-state"><small>实盘 1.7× 执行状态（截至 {dt} · 单手 IC ≈ {lot:.1f} 万 · 18%提保+4.5σ）</small>'
        '<strong>{st}</strong></div>'
        '<div class="rs-kpi"><span>中证 500 现货</span><b>{sp:,.1f}</b><em>相对 MA60 {md:+.1f}%</em></div>'
        '<div class="rs-kpi"><span>真 5 年滚动分位</span><b>{pct:.1f}%</b><em>进 ≤25%(兜底10%) / 启退 ≥65%</em></div>'
        '<div class="rs-kpi"><span>IC 季月 3 日中位贴水</span><b>{disc}</b><em>进场共振门槛 ≥ +8.0%</em></div>'
        '<div class="rs-kpi"><span>MA60 对称 5 日计数</span><b>{ma:,.1f}</b><em>{msub}</em></div>'
        '</div>'
    ).format(
        cls=hero_cls, dt=_esc(lt["date"]), lot=lt.get("one_lot_wan", 130.0), st=_esc(state_txt),
        sp=lt["spot"], md=ma_diff, pct=lt["pct_5y"], disc=_esc(disc_txt), ma=lt["ma60"], msub=_esc(ma_sub),
    )

    rg = series["reality_gate"]
    gate_cls = "rs-gate pass" if rg["pass"] else "rs-gate fail"
    gate_lbl = "✓ 现实放行门通过（1.7× 实盘 · 18%提保）" if rg["pass"] else "⚠ 现实放行门未通过（建议死守纯永久组合）"
    gate_bar = (
        '<div class="{cls}">'
        '<span><b>{lbl}</b> · 相对纯永久组合年化净超额 '
        '<span class="{ac}">{aa:+.2f}%</span>（门槛 ≥ +1.50%）</span>'
        '<span>夏普差值 <span class="{sc}">{sd:+.2f}</span> · MDD <b>{mdd:.1f}%</b>（≥-35%）· 逐轮胜率 <b>{w}/{t}</b> · 扣 {fp:.2f}% 摩擦</span>'
        '</div>'
    ).format(
        cls=gate_cls, lbl=gate_lbl,
        ac="up" if rg["ann_alpha"] >= 0 else "down", aa=rg["ann_alpha"],
        sc="up" if rg["sharpe_diff"] >= 0 else "down", sd=rg["sharpe_diff"],
        mdd=rg.get("mdd") if rg.get("mdd") is not None else 0.0,
        w=rg["wins"], t=rg["total"], fp=fric_pct,
    )

    lines_cfg = [
        ("rot2", "两档 1.7×（实盘执行主策略 · 18%+4.5σ+急跌阀）", "var(--rs-main)", 2.5, series["rot_nav"], series["rot_stats"]),
    ]
    lines_cfg.extend([
        ("perm", "纯永久投资组合", "var(--rs-div)", 1.7, series["perm_nav"], series["perm_stats"]),
        ("spot", "中证 500 现货", "var(--rs-perm)", 1.4, series["spot_nav"], series["spot_stats"]),
    ])

    payload = {
        "d": series["dates"],
        "reg": [0 if x == "PERMANENT" else 1 for x in series["regime_path"]],
        "def_lbl": "纯永久组合",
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

    rm2 = series.get("risk_meta") or {}
    cards = []
    for k, lbl, col, _, _, st in lines_cfg:
        if k == "rot2":
            extra_row = '<div class="rs-mrow"><span>防守 / 1× / 1.7× 占比 · 急跌阀</span><em>{d:.0f}% / {s1:.0f}% / {s2:.0f}% · {pt}次</em></div>'.format(
                d=series["defense_pct"], s1=series["stage1_pct"], s2=series["stage2_pct"],
                pt=series.get("panic_triggers", 0))
        elif k == "perm":
            extra_row = '<div class="rs-mrow"><span>策略定位</span><em>常态全天候 4 资产底仓</em></div>'
        else:
            extra_row = '<div class="rs-mrow"><span>策略定位</span><em>A 股标的现货基准</em></div>'

        cards.append(
            '<div class="rs-mcard" style="--sw:{c}">'
            '<div class="rs-mhead"><i></i>{lbl}</div>'
            '<div class="rs-mrow"><span>累计收益</span><em class="{rc}">{ret}</em></div>'
            '<div class="rs-mrow"><span>年化收益</span><em class="{ac}">{ann}</em></div>'
            '<div class="rs-mrow"><span>最大回撤</span><em class="down">{mdd}</em></div>'
            '<div class="rs-mrow"><span>夏普 / 卡玛</span><em>{shp} / {cal}</em></div>'
            '<div class="rs-mrow"><span>年化波动</span><em>{vol:.1f}%</em></div>'
            '{extra}'
            '</div>'.format(
                c=col, lbl=lbl,
                rc="up" if st["ret"] >= 0 else "down", ret=_fmt_pct(st["ret"]),
                ac="up" if (st["ann"] or 0) >= 0 else "down", ann=_fmt_pct(st["ann"]),
                mdd=_fmt_pct(st["mdd"]), shp=_fmt_ratio(st["sharpe"]), cal=_fmt_ratio(st["calmar"]),
                vol=st["vol"], extra=extra_row,
            )
        )

    cyc_rows = []
    for c in series["cycles"]:
        ex_cls = "up" if c["net_excess"] >= 0 else "down"
        cyc_rows.append(
            "<tr><td>第 {no} 轮</td><td>{ent} → {ext}（{days}日）</td><td>{rsn}</td>"
            "<td>{r2:+.1f}%</td><td>{pm:+.1f}%</td>"
            "<td><b class=\"{ec}\">{ex:+.1f}%</b></td><td>{mdd:.1f}%</td>"
            "<td>{mr:.1f}% / {dr}次</td><td>{mp:.1f}%</td></tr>".format(
                no=c["cycle_no"], ent=_esc(c["enter_date"]), ext=_esc(c["exit_date"]),
                days=c["days"], rsn=_esc(c["enter_reason"]),
                r2=c["rot_ret"], pm=c["perm_ret"],
                ec=ex_cls, ex=c["net_excess"], mdd=c["mdd"],
                mr=c["max_risk"], dr=c["draws"], mp=c["min_perm"],
            )
        )
    cyc_table = (
        '<div class="rs-sec-title">逐轮进攻窗口实测（实盘 1.7× · 18%提保+4.5σ+急跌阀 vs 同期纯永久）</div>'
        '<div class="rs-tbl-wrap"><table class="rs-tbl">'
        '<thead><tr><th>轮次</th><th>T+1 执行区间</th><th>入场触发依据</th>'
        '<th>1.7× 收益</th><th>同期永久</th>'
        '<th>1.7× 净超额</th><th>1.7× 段内MDD</th><th>峰值风险/抽血</th><th>最低ETF余粮</th></tr></thead>'
        '<tbody>{}</tbody></table></div>'
    ).format("".join(cyc_rows) if cyc_rows else '<tr><td colspan="9">共同窗口内尚未触发进攻轮次</td></tr>')

    ev_rows = []
    stage_cn = {"PERMANENT": "纯永久防守", "IC_1X": "左侧 1.0× 底仓", "IC_HIGH": "右侧 1.7× 满载"}
    for e in reversed(series["events"]):
        to_s = e["to"]
        tag_cls = "to-defense" if to_s == "PERMANENT" else "to-offense"
        tag = '<span class="rs-tag {}">{} → {}</span>'.format(
            tag_cls, stage_cn.get(e["from"], e["from"]), stage_cn.get(to_s, to_s))
        b_txt = "{:+.1f}%".format(e["basis_med3"]) if e.get("basis_med3") is not None else "—"
        ev_rows.append(
            "<tr><td>{sd}</td><td>{ed}</td><td>{tag}</td><td>{rsn}</td><td>{sp:,.1f}</td>"
            "<td>{pct:.1f}%</td><td>{ma:,.1f}</td><td>{disc}</td></tr>".format(
                sd=_esc(e["signal_date"]), ed=_esc(e["exec_date"]), tag=tag, rsn=_esc(e["reason"]),
                sp=e["spot"], pct=e["pct_5y"], ma=e["ma60"], disc=_esc(b_txt),
            )
        )
    ev_table = (
        '<div class="rs-sec-title">1.7× 实盘状态切换流水（共 {} 次，严格 T+1 收盘执行）</div>'
        '<div class="rs-tbl-wrap"><table class="rs-tbl">'
        '<thead><tr><th>信号日</th><th>T+1 执行日</th><th>状态迁移</th><th>触发条件</th>'
        '<th>中证500</th><th>真5Y分位</th><th>MA60</th><th>3日中位贴水</th></tr></thead>'
        '<tbody>{}</tbody></table></div>'
    ).format(
        len(series["events"]),
        "".join(ev_rows) if ev_rows else '<tr><td colspan="8">共同窗口内尚未触发状态切换</td></tr>',
    )

    ext_ready = bool(series.get("ext_spot_ready"))
    win_desc = (
        "5Y 分位已扩展至 2014-07 起真 5 年窗口"
        if ext_ready
        else "⚠️ 扩展历史现货未就绪（当前仅按共同窗口内历史估算分位，非真 5 年窗口）"
    )
    note = (
        "共同窗口 {start} → {end}（{pts} 日；{win_desc}）。"
        "<b>三态状态机（严格 T+1、对称 5 日 MA60 升降档 + 急跌阀门）</b>：常态 100% 永久组合；"
        "低谷切入 <b>1.0× IC + 65% 去短债 3 资产永久</b>（511010=0%，35% 现钱全放期货户）；"
        "连续 <b>5 日</b>收盘 &gt; MA60 升至 <b>1.7×</b>（约 59.5% 期货户 + 40.5% 3资产 ETF），连续 <b>5 日</b>收盘 &lt; MA60（或偏离 MA200 ≥+30% 武装后破 MA20 急跌阀）对称降回 1.0×；"
        "持股满 20 日且分位 ≥ 65% 后，任意 1 日破 MA60 最高优先级全退回防守（冷却 60 日）。"
        "<b>红蓝审计实测风控底线</b>：① 18% 公司保证金 + 4.5σ 动态水线压测下，1.7× 主线全周期最低 ETF 余粮 {mp:.1f}%（严守 ≥10% 底线），2.0× 会跌穿至 ~3.8%；"
        "② 整数手定仓铁律：<code>手数 = floor(实时总权益 × 目标杠杆 / 单手IC名义)</code>；<b>0→1 首手容差</b>：当 <code>floor=0</code> 但 <code>单手名义 / 总权益 ≤ 1.5×</code>（多手带降档上限 1.7×，单手无降档留 0.2× 缓冲；如 70–100 万低谷遇 100–135 万/手 IC）允许开 <b>1 手</b>，≥1 手后严格 floor 绝不超配；建议常规多手资金 ≥ {mc:.0f} 万；"
        "③ 样本局限：2019–2026 真 5 年分位仅触发 N = {cyc_n} 轮，长期收益预期按 13%–19% 中性看待。"
        "（1.7× 主线全周期峰值风险度 {mrd:.1f}%，抽血 {dr} 次，最低 ETF 余粮 {mp:.1f}%，急跌阀历史触发 {pt} 次；网页曲线为连续杠杆与{liq_lbl}，实盘由作战中心按 floor() 输出整数手指令）。"
    ).format(
        start=series["start"], end=series["end"], pts=series["points"], win_desc=win_desc,
        mc=MIN_CAPITAL_WAN, cyc_n=len(series["cycles"]),
        mrd=rm2.get("max_risk_deg", 0.0), dr=rm2.get("l1_draws", 0), mp=rm2.get("min_perm_ratio", 100.0),
        pt=series.get("panic_triggers", 0),
        liq_lbl=fe.liq_basis_label(rm2.get("liq_basis", "close_only"), rm2.get("liq_intraday_days", 0), rm2.get("liq_close_only_days", 0)),
    )

    return (
        '<section class="rs-panel">'
        '<div class="rs-head"><b>永久增强 · 两档 IC 进攻策略（实盘 1.7× · 18%提保+4.5σ+急跌阀）</b>'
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
        '<canvas id="rsCanvas" role="img" aria-label="永久增强两档策略 1.7x 净值对比"></canvas>'
        '<div class="pf-tip" id="rsTip"></div></div>'
        '<div class="rs-hint">浅红底色 = 低谷进攻态（左侧 1.0× 底仓 / 右侧 1.7× 满载 · 18% 提保 + 4.5σ + 急跌阀）· 滚轮缩放 · 点击锁定读数 · 点击空白全屏</div>'
        '<div class="rs-fs" id="rsFs" hidden>'
        '<div class="rs-fs-bar"><span>永久增强策略走势 · 全屏</span>'
        '<button type="button" id="rsFsReset">复位</button>'
        '<button type="button" id="rsFsClose">关闭 ✕</button></div>'
        '<div class="rs-fs-body"><canvas id="rsFsCanvas"></canvas><div class="pf-tip" id="rsFsTip"></div></div>'
        '</div>'
        '<script type="application/json" id="rsData">{payload}</script>'
        '<script>{js}</script>'
        '<div class="rs-metrics">{cards}</div>'
        '{cyc_table}'
        '{ev_table}'
        '<div class="rs-spec"><div class="rs-spec-h">第一性原理策略框架 · 永久增强（全天候底仓 + 两档 IC 进攻）<span>常态用 4 资产永久组合稳态复利，低谷分两档叠加 IC 期指贴水，严守 18% 提保与 4.5σ 零强平底线</span></div><div class="rs-spec-grid"><div class="rs-spec-item"><b>01 常态全天候防守</b><small>满仓持有 4 资产永久组合（25% 等权），穿越通胀、通缩、繁荣与衰退四象限。</small></div><div class="rs-spec-item"><b>02 左侧 1.0× 底仓</b><small>中证 500 落入真 5 年低谷分位区时，切入 1.0× IC + 65% 去短债 3 资产永久双池。</small></div><div class="rs-spec-item"><b>03 右侧 1.7× 满载</b><small>连续 5 日站上 MA60 升档至 1.7×，连续 5 日破 MA60 或急跌阀触发时对称降回 1.0×。</small></div><div class="rs-spec-item"><b>04 止盈与风控底线</b><small>满 20 日且分位 ≥ 65% 后破 MA60 全退回永久；18% 提保 + 4.5σ 水线保 ≥10% ETF 余粮，实盘 floor() 定仓。</small></div></div></div>'
        '<div class="rs-note"><b>策略口径、红蓝审计风控底线与整数手实盘纪律：</b>{note}</div>'
        '</section>'
    ).format(
        start=series["start"], end=series["end"], hero=hero, gate_bar=gate_bar, legend=legend,
        payload=json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        js=PR_CHART_JS, cards="".join(cards), cyc_table=cyc_table, ev_table=ev_table, note=note,
    )
