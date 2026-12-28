#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""「滚期指 + 场内永久投资组合」双池 Return Stacking 量化追保与资金调度引擎。

第一性原理物理建模（v2 精简终版：1 + 3 + 4 + 5，不跨品种切 IH）：
1. 三层资金池严格记账（消灭 T+1 银证转账盲区）：
   - 期货账户池 W_f：初始 25% 名义价值，承担盯市盈亏、手续费、每腿 1.0 点滑点与 15% 期货公司保证金占用（0% 活期息）。
   - 银行 T+0 过桥池 W_b：初始 10% 名义价值（年化 1.8% 现金理财息），盘中/当日可 T+0 瞬时补入期货账户，次日由卖 ETF 到账资金优先回填。
   - 场内永久组合池 W_p：初始 65% 名义价值（按 513500/513100/511260/518880/511010 目标权重建仓），卖 ETF 扣 0.15% 摩擦且严格 T+1 日到账（当日绝不可用）。
2. 动态水位 + 滞回冷却期（Rule 3，严格因果无未来函数）：
   - 目标期货水位 W_f*(t) = N_t * clip(m_broker + 3.5 * sigma_20d(t-1) * sqrt(2), 25%, 45%)，sigma_20d 严格只用 <= t-1 日收益。
   - 5 个交易日反向冷却期，防止震荡市抽血/回血来回拉锯磨损。
3. 抽血 / 回血双瀑布（顺手免费再平衡）：
   - 抽血（L1 触发：公司风险度 >= 55%，IV 双 stress 时收紧至 48%）：
     ① 优先由银行 T+0 过桥池当日补足期货账户；
     ② 同步在 T 日卖出永久组合 ETF 补足过桥池与目标水位，优先卖「相对目标超配最多」的腿，均衡/齐跌时按低波到高波（511010 -> 511260 -> 518880 -> 513500/513100）依次卖出，资金 T+1 到账。
   - 回血（期货浮盈超目标水位 +12% 名义且非冷却/非 IV 双 stress）：
     优先填满 10% 过桥池，多余浮盈 T+0 划回证券账户，定向买入永久组合当前「低配最严重」的腿。
4. IV+动量双 stress 联动（Rule 4）：
   - 严格使用前一日（<= t-1）美股 + 黄金同时处于 stress 状态，收紧 L1 至 48% 并暂停向风险资产回血。
5. L3 极端熔断（防穿仓）：
   - 当 T+0 过桥池耗尽后，期货公司风险度仍 >= 90% 或权益 <= 12% 交易所维持保证金时，按收盘价 + 1 腿滑点强制平仓冻结期货腿（不复活），永久组合池继续独立运作。
"""
import datetime
import math
import os
import statistics
import sys

_BASE = os.path.dirname(os.path.abspath(__file__))
if _BASE not in sys.path:
    sys.path.insert(0, _BASE)

import futures_engine as fe
import iv_momentum_core as ivc
import permanent_core as pc
import roll_futures_core as rfc
from metrics import RF, nav_stats

BROKER_MARGIN = 0.18       # 期货公司节假日/极端提保统一基准保证金率（18%，对齐最小保证金）
EXCHANGE_MARGIN = 0.12     # 中金所维持/强平保证金率（12%）
ETF_FRICTION = 0.0015      # 场内 ETF 单边买卖摩擦（佣金+买卖价差 15bp）
BRIDGE_YIELD = 0.018       # 银行 T+0 过桥理财年化收益率（1.8%）
L1_RISK_NORMAL = 0.55      # 无过桥常态 L1 触发风险度（有过桥垫时放宽至 0.62）
L1_RISK_BRIDGE = 0.68      # 启用 10% T+0 过桥垫后的 L1 触发风险度（因盘中秒级到账）
L1_RISK_STRESS = 0.50      # IV 双 stress 时收紧的 L1 风险度
L3_RISK_BREAKER = 0.90     # L3 熔断线（过桥垫耗尽后仍 >= 90% 强制平仓）
VOL_K = 4.5                # 2日尾部冲击倍数（对齐最小保证金 4.5σ 压测水位）
TARGET_FLOOR = 0.25        # 有过桥垫时期货池目标下限（30%名义 -> 风险度50%，严格低于62% L1）
TARGET_CAP = 0.45          # 期货池目标上限（占名义）
RECYCLE_BAND = 0.12        # 回血滞回带宽（超出目标水位 +12% 名义才回血）
COOLDOWN_DAYS = 5          # 抽血/回血反向操作冷却期（交易日）
BRIDGE_TARGET_RATIO = 0.10 # 银行 T+0 过桥池目标占比（占初始名义）
BASIS_FLOOR_ANN = 1.0      # Rule 5 贴水盈亏平衡门槛（年化 1.0%）

# 永久组合低波到高波兜底抽血顺位
LOW_VOL_WATERFALL = ("511010", "511260", "518880", "513500", "513100")
PERM_WEIGHTS = {leg["code"]: leg["weight"] for leg in pc.LEGS}
PERM_CODES = [leg["code"] for leg in pc.LEGS]


def _build_dual_stress_info(iv_series, dates):
    """返回 (严格因果前一日双 stress 日期集合, iv_degraded 降级标志)。"""
    if (not iv_series or iv_series.get("iv_stale")
            or iv_series.get("signal_blocked") or iv_series.get("iv_degraded")):
        return set(), True
    # 由 iv_series['events'] 重建逐日状态（normal / stress）
    ev_by_date = {}
    for e in iv_series.get("events") or []:
        ev_by_date.setdefault(e["date"], []).append(e)
    cur = {"美股": "normal", "黄金": "normal"}
    dual_on_day = {}
    all_d = sorted(set(dates) | set(ev_by_date.keys()))
    for d in all_d:
        for e in ev_by_date.get(d, []):
            cat = e.get("cat")
            if cat in cur:
                cur[cat] = "stress" if "降权" in (e.get("action") or "") else "normal"
        dual_on_day[d] = (cur["美股"] == "stress" and cur["黄金"] == "stress")
    # 严格滞后 1 日：在 dates[i] 使用 dates[i-1] 的双 stress 状态
    out = set()
    for i in range(1, len(dates)):
        if dual_on_day.get(dates[i - 1], False):
            out.add(dates[i])
    return out, False


def _build_dual_stress_dates(iv_series, dates):
    """返回严格因果的前一日美股+黄金双 stress 集合（向后兼容接口）。"""
    stress_dates, _ = _build_dual_stress_info(iv_series, dates)
    return stress_dates


def _sell_perm_waterfall(shares, nav_today, amount_needed, perm_weights=None):
    """按「超配腿优先 → 低波兜底瀑布」卖出永久组合 ETF，返回实际净到手现金与卖出明细。"""
    if amount_needed <= 1e-6:
        return 0.0, 0.0
    w_map = perm_weights if perm_weights is not None else PERM_WEIGHTS
    mkt = {c: shares[c] * nav_today[c] for c in PERM_CODES}
    total_p = sum(mkt.values())
    if total_p <= 1e-6:
        return 0.0, 0.0

    # 需要卖出总市值 = amount_needed / (1 - ETF_FRICTION)
    gross_need = min(total_p, amount_needed / (1.0 - ETF_FRICTION))
    remaining = gross_need
    gross_sold = 0.0

    # 第一顺位：按超配幅度（实际占比 - 目标占比）从高到低只卖超配部分
    overweights = []
    for c in PERM_CODES:
        excess = mkt[c] - total_p * w_map.get(c, 0.0)
        if excess > 1e-6:
            overweights.append((excess, c))
    overweights.sort(reverse=True)
    for excess, c in overweights:
        if remaining <= 1e-6:
            break
        sell_val = min(remaining, excess, mkt[c])
        shares[c] = max(0.0, shares[c] - sell_val / nav_today[c])
        mkt[c] -= sell_val
        remaining -= sell_val
        gross_sold += sell_val

    # 第二顺位：超配部分卖完仍不够，按低波到高波兜底瀑布卖
    if remaining > 1e-6:
        for c in LOW_VOL_WATERFALL:
            if remaining <= 1e-6:
                break
            avail = mkt[c]
            if avail <= 1e-6:
                continue
            sell_val = min(remaining, avail)
            shares[c] = max(0.0, shares[c] - sell_val / nav_today[c])
            mkt[c] -= sell_val
            remaining -= sell_val
            gross_sold += sell_val

    fee = gross_sold * ETF_FRICTION
    net_cash = gross_sold - fee
    return net_cash, fee


def _buy_perm_underweight(shares, nav_today, cash_in, perm_weights=None):
    """期货回血资金定向买入永久组合当前低配最严重的腿（免费现金流再平衡）。"""
    if cash_in <= 1e-6:
        return 0.0
    w_map = perm_weights if perm_weights is not None else PERM_WEIGHTS
    fee = cash_in * ETF_FRICTION
    net_buy = cash_in - fee
    mkt = {c: shares[c] * nav_today[c] for c in PERM_CODES}
    new_total = sum(mkt.values()) + net_buy
    deficits = []
    for c in PERM_CODES:
        shortfall = new_total * w_map.get(c, 0.0) - mkt[c]
        if shortfall > 1e-6:
            deficits.append((shortfall, c))
    deficits.sort(reverse=True)
    rem = net_buy
    for shortfall, c in deficits:
        if rem <= 1e-6:
            break
        alloc = min(rem, shortfall)
        shares[c] += alloc / nav_today[c]
        rem -= alloc
    if rem > 1e-6:
        for c in PERM_CODES:
            shares[c] += (rem * w_map.get(c, 0.0)) / nav_today[c]
    return fee


def simulate_dual_pool(code, fut, spot, meta, perm_navs, dates, near_map, far_map, q_map,
                       dual_stress_dates=None, capital_ratio=1.0,
                       use_bridge=True, dynamic_target=True, use_iv_linkage=True,
                       perm_weights=None, broker_margin=None, roll_mode="gap",
                       iv_degraded=False, open_fee_scale=1.0, vol_k=None):
    """单品种 1 手双池 Return Stacking 历史回测（严格 T+1 ETF 交收 + 零未来函数）。

    参数：
    - capital_ratio: 总初始资金 / 首日合约名义价值（1.0 = 稳健甜点 1.65x 总敞口；0.8 = 进取上限）。
    - use_bridge: True = v2（25%期货 + 10%银行T+0过桥 + 65%永久）；False = v1（35%期货 + 0%过桥 + 65%永久）。
    - dynamic_target: True = 波动率自适应目标水位 + 5日冷却期；False = 静态 35% 目标水位。
    - use_iv_linkage: True = 启用 IV+动量双 stress 收紧 L1 至 48%。
    """
    spec = fe.SPECS[code]
    mult = spec["mult"]
    dual_stress_dates = dual_stress_dates or set()
    w_map = perm_weights if perm_weights is not None else PERM_WEIGHTS
    b_margin = BROKER_MARGIN if broker_margin is None else float(broker_margin)
    v_k = VOL_K if vol_k is None else float(vol_k)
    lead_td = datetime.timedelta(days=fe.EARLY_DAYS if roll_mode == "term_slope" else fe.ROLL_LEAD_DAYS)

    # 1. 首日建仓与三池初始化
    d0 = dates[0]
    if roll_mode == "term_slope":
        sig0 = fe.pick_term_slope(fut, spot, meta, d0, datetime.date.fromisoformat(d0),
                                  cur_code=None, slope_thresh=fe.SLOPE_THRESH)
        pos = sig0["pick"] if sig0 else None
    else:
        q0 = q_map.get(d0)
        is_far0 = (q0 is not None and q0 >= fe.HI)
        pos = far_map.get(d0) if is_far0 else near_map.get(d0)
    px0 = fe._close_of(fut.get(pos, {}).get(d0)) if pos else None
    if not pos or px0 is None:
        return None
    cur_exp = meta[pos]
    prev_close = px0
    notional0 = px0 * mult
    w_total0 = notional0 * capital_ratio

    bridge_ratio = BRIDGE_TARGET_RATIO if use_bridge else 0.0
    fut_init_ratio = 0.25 if use_bridge else 0.35
    if fut_init_ratio + bridge_ratio >= capital_ratio:
        return None

    fut_cash = notional0 * fut_init_ratio
    bridge_cash = notional0 * bridge_ratio
    perm_init_cash = w_total0 - fut_cash - bridge_cash
    nav0 = {c: perm_navs[c][d0] for c in PERM_CODES}
    perm_shares = {c: (perm_init_cash * w_map.get(c, 0.0)) / nav0[c] for c in PERM_CODES}

    # 首日期货建仓手续费 + 1 腿滑点（升降档仅对增量腿计费：open_fee_scale ∈ [0, 1]）
    scale_open = max(0.0, float(open_fee_scale))
    fut_fee_total = (px0 * mult * fe.FEE_RATE + fe.SLIPPAGE_PTS * mult) * scale_open
    fut_cash -= fut_fee_total
    etf_fee_total = 0.0
    bridge_interest_total = 0.0

    # 状态跟踪
    pending_etf_cash = 0.0   # T 日卖出 ETF，T+1 日初到账
    liquidated = False
    liquidated_date = None
    last_draw_idx = -999
    last_recycle_idx = -999
    fut_rets_hist = []       # 严格历史日收益率序列（用于 <= t-1 波动率计算）

    # 统计指标
    nav_series = []
    max_risk_deg = 0.0
    l1_draws = 0
    bridge_uses = 0
    recycles = 0
    n_rolls = 0
    low_basis_days = 0
    liq_intraday_days = 0
    liq_close_only_days = 0
    stale_pos_days = 0
    min_perm_ratio = 1.0

    for i, d in enumerate(dates):
        dd = datetime.date.fromisoformat(d)
        prev_d = dates[i - 1] if i > 0 else d
        nav_t = {c: perm_navs[c][d] for c in PERM_CODES}

        # Step A: T 日初计提隔夜银行 T+0 过桥息 + 昨日卖 ETF 资金 T+1 到账
        if i > 0:
            day_gap = max(1, (dd - datetime.date.fromisoformat(prev_d)).days)
            interest = bridge_cash * BRIDGE_YIELD * (day_gap / 365.0)
            bridge_cash += interest
            bridge_interest_total += interest

        if pending_etf_cash > 0.0:
            # 优先填满过桥池目标，其余打入期货账户
            bridge_target_amt = (notional0 * bridge_ratio) if use_bridge else 0.0
            if pos is not None:
                px_ref = fe._close_of(fut.get(pos, {}).get(prev_d)) or prev_close
                bridge_target_amt = (px_ref * mult * bridge_ratio) if use_bridge else 0.0
            fill_b = min(pending_etf_cash, max(0.0, bridge_target_amt - bridge_cash))
            bridge_cash += fill_b
            fut_cash += (pending_etf_cash - fill_b)
            pending_etf_cash = 0.0

        # Step B: 期货盯市与换月（首日已建仓，从 i >= 1 开始盯市）
        if i > 0 and not liquidated and pos is not None:
            raw_pos = fut.get(pos, {}).get(d)
            px_pos = fe._close_of(raw_pos)
            px_low = fe._low_of(raw_pos)
            if px_pos is not None:
                if fe._has_day_low(raw_pos):
                    liq_intraday_days += 1
                else:
                    liq_close_only_days += 1
                daily_ret = (px_pos / prev_close - 1.0) if prev_close > 0 else 0.0
                mtm = (px_pos - prev_close) * mult
                fut_cash += mtm
                prev_close = px_pos
                notional_t = px_pos * mult
                req_broker = notional_t * b_margin
                req_exch = notional_t * EXCHANGE_MARGIN

                # 检查 Rule 5 贴水率（仅统计，用于评估是否值得切现货）
                sp_t = spot.get(d)
                dl_t = (cur_exp - dd).days
                if sp_t and dl_t > 0:
                    ann_d = fe.ann_discount(sp_t, px_pos, dl_t)
                    if ann_d < BASIS_FLOOR_ANN:
                        low_basis_days += 1

                # IV 双 stress 联动（严格前一日信号）
                in_dual_stress = use_iv_linkage and (d in dual_stress_dates)
                base_l1 = L1_RISK_BRIDGE if use_bridge else L1_RISK_NORMAL
                l1_thresh = L1_RISK_STRESS if in_dual_stress else base_l1

                # 计算动态目标水位（严格用 <= t-1 的 fut_rets_hist，且强约束目标风险度 <= L1 - 12pp，杜绝自激振荡）
                min_hyst_floor = b_margin / max(0.30, l1_thresh - 0.12)
                if dynamic_target and len(fut_rets_hist) >= 20:
                    sigma_d = statistics.stdev(fut_rets_hist[-20:])
                    raw_tgt = b_margin + v_k * sigma_d * math.sqrt(2.0)
                    tgt_ratio = min(TARGET_CAP, max(TARGET_FLOOR, min_hyst_floor, raw_tgt))
                else:
                    tgt_ratio = max(0.35, min_hyst_floor)
                target_fut_equity = notional_t * tgt_ratio
                bridge_target_t = notional_t * bridge_ratio

                risk_deg = (req_broker / fut_cash) if fut_cash > 0 else 9.99
                max_risk_deg = max(max_risk_deg, min(risk_deg, 9.99))

                # Step C: T 日 14:40 风控引擎 —— 两级解耦（过桥垫纯从期货35%切出，不抢占65%永久组合）
                # 1) 盘中/当日过桥救火：期货单账户风险度 >= 68% 时，T+0 秒转银行过桥池补至目标水位（不动永久组合）
                if use_bridge and risk_deg >= L1_RISK_BRIDGE and bridge_cash > 0:
                    need_bridge = max(0.0, target_fut_equity - fut_cash)
                    if need_bridge > 1e-2:
                        xfr = min(bridge_cash, need_bridge)
                        bridge_cash -= xfr
                        fut_cash += xfr
                        bridge_uses += 1

                # 2) L1 永久组合抽血：按「期货+过桥池」合并可用安全垫计算合并风险度，仅在合并风险度 >= 55%(IV双stress 48%)时卖 ETF
                comb_cash = fut_cash + bridge_cash + pending_etf_cash
                comb_risk = (req_broker / comb_cash) if comb_cash > 0 else 9.99
                comb_l1 = L1_RISK_STRESS if in_dual_stress else L1_RISK_NORMAL
                comb_target = max(0.35, target_fut_equity / notional_t) * notional_t
                if comb_risk >= comb_l1:
                    etf_sell_target = max(0.0, comb_target - comb_cash)
                    if etf_sell_target > 1e-2:
                        got_net, fee_e = _sell_perm_waterfall(perm_shares, nav_t, etf_sell_target, perm_weights=w_map)
                        etf_fee_total += fee_e
                        pending_etf_cash += got_net
                        if got_net > 0:
                            l1_draws += 1
                            last_draw_idx = i

                # Step D: L3 熔断检查（同时校验盘中最低价与收盘价，在 T+0 过桥垫用尽后判定）
                low_hit = False
                if px_low is not None and px_low < px_pos:
                    fut_cash_low = fut_cash - (px_pos - px_low) * mult
                    req_exch_low = px_low * mult * EXCHANGE_MARGIN
                    req_broker_low = px_low * mult * b_margin
                    risk_low = (req_broker_low / fut_cash_low) if fut_cash_low > 0 else 9.99
                    if risk_low >= L3_RISK_BREAKER or fut_cash_low <= req_exch_low or fut_cash_low <= 0.0:
                        low_hit = True
                risk_after = (req_broker / fut_cash) if fut_cash > 0 else 9.99
                if low_hit or risk_after >= L3_RISK_BREAKER or fut_cash <= req_exch or fut_cash <= 0.0:
                    liq_px = px_low if low_hit else px_pos
                    if low_hit:
                        fut_cash -= (px_pos - px_low) * mult
                    liq_fee = liq_px * mult * fe.FEE_RATE + fe.SLIPPAGE_PTS * mult
                    fut_cash -= liq_fee
                    fut_fee_total += liq_fee
                    liquidated = True
                    liquidated_date = d
                    pos = None
                    cur_exp = None
                else:
                    # Step E: 双向棘轮回血（非冷却期、非 IV 双 stress、且合并资金超合并目标 +12% 名义）
                    in_cooldown = dynamic_target and ((i - last_draw_idx) < COOLDOWN_DAYS)
                    comb_now = fut_cash + bridge_cash
                    if (not in_dual_stress) and (not in_cooldown) and (comb_now > comb_target + notional_t * RECYCLE_BAND):
                        surplus = min(max(0.0, fut_cash - notional_t * fut_init_ratio), comb_now - comb_target)
                        if surplus > 1e-2:
                            fut_cash -= surplus
                            fill_b = min(surplus, max(0.0, bridge_target_t - bridge_cash))
                            bridge_cash += fill_b
                            to_perm = surplus - fill_b
                            if to_perm > 1e-2:
                                etf_fee_total += _buy_perm_underweight(perm_shares, nav_t, to_perm, perm_weights=w_map)
                                recycles += 1
                                last_recycle_idx = i

                    # Step F: 提前换月（支持 term_slope 最佳实践提前 3 日 / 兼容旧版 gap 提前 1 日；严格过滤 exp > cur_exp）
                    if dd >= cur_exp - lead_td:
                        if roll_mode == "term_slope":
                            prev_dd = datetime.date.fromisoformat(prev_d)
                            sig_ts = fe.pick_term_slope(fut, spot, meta, prev_d, prev_dd,
                                                        cur_code=pos, slope_thresh=fe.SLOPE_THRESH)
                            if sig_ts and fe._close_of(fut.get(sig_ts["pick"], {}).get(d)) is None:
                                sig_ts = fe.pick_term_slope(fut, spot, meta, d, dd,
                                                            cur_code=pos, slope_thresh=fe.SLOPE_THRESH)
                            nxt = sig_ts["pick"] if sig_ts else None
                            nxt_px = fe._close_of(fut.get(nxt, {}).get(d)) if nxt else None
                            if (not nxt) or (nxt == pos) or (meta.get(nxt, cur_exp) <= cur_exp) or (nxt_px is None):
                                cands = [c for c in fe.candidates(fut, spot, meta, d, dd) if c["exp"] > cur_exp]
                                if cands:
                                    cands.sort(key=lambda c: c["exp"])
                                    nxt, nxt_px = cands[0]["code"], cands[0]["fut"]
                        else:
                            q_sig = q_map.get(prev_d)
                            if q_sig is None:
                                q_sig = q_map.get(d)
                            is_far = (q_sig is not None and q_sig >= fe.HI)
                            nxt = far_map.get(d) if is_far else near_map.get(d)
                            nxt_px = fe._close_of(fut.get(nxt, {}).get(d)) if nxt else None
                            if (not nxt) or (nxt == pos) or (meta.get(nxt, cur_exp) <= cur_exp) or (nxt_px is None):
                                cands = [c for c in fe.candidates(fut, spot, meta, d, dd) if c["exp"] > cur_exp]
                                if cands:
                                    cands.sort(key=lambda c: c["exp"])
                                    picked = cands[-1] if is_far else cands[0]
                                    nxt, nxt_px = picked["code"], picked["fut"]
                        if nxt and nxt != pos and meta.get(nxt, cur_exp) > cur_exp and nxt_px is not None:
                            roll_fee = (px_pos + nxt_px) * mult * fe.FEE_RATE + 2.0 * fe.SLIPPAGE_PTS * mult
                            fut_cash -= roll_fee
                            fut_fee_total += roll_fee
                            pos, cur_exp, prev_close = nxt, meta[nxt], nxt_px
                            n_rolls += 1

                # 更新严格历史日收益（供明日 >= i+1 计算 sigma_20d）
                fut_rets_hist.append(daily_ret)
            else:
                stale_pos_days += 1

        # Step G: 汇总当日双池总净值（含在途资金 pending_etf_cash）
        perm_val = sum(perm_shares[c] * nav_t[c] for c in PERM_CODES)
        total_equity = fut_cash + bridge_cash + pending_etf_cash + perm_val
        if pos is not None:
            cur_n = prev_close * mult
            if cur_n > 0:
                min_perm_ratio = min(min_perm_ratio, perm_val / cur_n)
        nav_series.append(total_equity / w_total0 * 100.0)

    st = nav_stats(nav_series, dates, rf=RF)
    return {
        "code": code,
        "start": dates[0],
        "end": dates[-1],
        "points": len(dates),
        "w_total0": w_total0,
        "notional0": notional0,
        "nav": nav_series,
        "stats": st,
        "liquidated": liquidated,
        "liquidated_date": liquidated_date,
        "liq_basis": fe.liq_basis_of(liq_intraday_days, liq_close_only_days),
        "liq_intraday_days": liq_intraday_days,
        "liq_close_only_days": liq_close_only_days,
        "max_risk_deg": round(max_risk_deg * 100.0, 1),
        "l1_draws": l1_draws,
        "bridge_uses": bridge_uses,
        "recycles": recycles,
        "n_rolls": n_rolls,
        "fut_fee": round(fut_fee_total, 0),
        "etf_fee": round(etf_fee_total, 0),
        "bridge_interest": round(bridge_interest_total, 0),
        "low_basis_pct": round(low_basis_days / max(1, len(dates) - 1) * 100.0, 1),
        "min_perm_ratio": round(min_perm_ratio * 100.0, 1),
        "stale_pos_days": stale_pos_days,
        "iv_degraded": bool(iv_degraded),
    }


def run_benchmark_report():
    """加载本地实盘缓存，输出四品种双池 v2 vs v1 vs 纯永久 vs 纯1x滚期指硬指标对比。"""
    rf_cache = rfc._load_cache()
    perm = pc.compute()
    if not rf_cache or not perm:
        raise RuntimeError("缺少本地期货或永久组合缓存")
    perm_navs = pc.read_json(pc._NAV_CACHE)["navs"]
    iv_series = ivc.compute()

    print(f"{'品种/方案':<22} {'窗口':<23} {'累计%':>7} {'年化%':>7} {'回撤%':>7} {'夏普':>6} {'最大风险度':>9} {'抽血/过桥/回血':>14} {'强平':>4} {'低贴水%':>7}")
    print("-" * 118)

    for code in fe.ORDER:
        fut, spot = rf_cache[code]["fut"], rf_cache[code]["spot"]
        meta = fe.build_meta(code, fut)
        perm_common = set.intersection(*[set(perm_navs[c]) for c in PERM_CODES])
        dates = sorted(
            d for d in (set(spot) & perm_common)
            if fe.candidates(fut, spot, meta, d, datetime.date.fromisoformat(d))
        )
        near, far, _, qmap = fe.gap_signals(fut, spot, meta, dates, fe.WINDOW)
        dual_stress = _build_dual_stress_dates(iv_series, dates)

        # 1) 纯永久组合基准（同窗口）
        sh0 = {c: PERM_WEIGHTS[c] / perm_navs[c][dates[0]] for c in PERM_CODES}
        p_nav = [sum(sh0[c] * perm_navs[c][d] for c in PERM_CODES) * 100.0 for d in dates]
        p_st = nav_stats(p_nav, dates, rf=RF)

        # 2) 双池 v1（T+1 裸抽血，静态 35%）
        r_v1 = simulate_dual_pool(code, fut, spot, meta, perm_navs, dates, near, far, qmap,
                                  dual_stress_dates=dual_stress, capital_ratio=1.0,
                                  use_bridge=False, dynamic_target=False, use_iv_linkage=False)
        # 3) 双池 v2（1+3+4+5 终版，1.0x 稳健甜点）
        r_v2 = simulate_dual_pool(code, fut, spot, meta, perm_navs, dates, near, far, qmap,
                                  dual_stress_dates=dual_stress, capital_ratio=1.0,
                                  use_bridge=True, dynamic_target=True, use_iv_linkage=True)
        # 4) 双池 v2（0.8x 进取上限压力测试）
        r_v2_08 = simulate_dual_pool(code, fut, spot, meta, perm_navs, dates, near, far, qmap,
                                     dual_stress_dates=dual_stress, capital_ratio=0.8,
                                     use_bridge=True, dynamic_target=True, use_iv_linkage=True)

        win = f"{dates[0]}~{dates[-1]}"
        print(f"{code+' 纯永久组合(基准)':<22} {win:<23} {p_st['ret']:+7.1f} {p_st['ann']:+7.1f} {p_st['mdd']:7.1f} {p_st['sharpe']:6.2f} {'—':>9} {'—':>14} {'否':>4} {'—':>7}")
        for tag, r in [(f"{code} 双池v1(T+1裸)", r_v1), (f"{code} 双池v2(1.0x)", r_v2), (f"{code} 双池v2(0.8x)", r_v2_08)]:
            st = r["stats"]
            ops = f"{r['l1_draws']}/{r['bridge_uses']}/{r['recycles']}"
            liq = "是" if r["liquidated"] else "否"
            print(f"{tag:<22} {win:<23} {st['ret']:+7.1f} {st['ann']:+7.1f} {st['mdd']:7.1f} {st['sharpe']:6.2f} {r['max_risk_deg']:8.1f}% {ops:>14} {liq:>4} {r['low_basis_pct']:6.1f}%")
        print("-" * 118)


if __name__ == "__main__":
    run_benchmark_report()
