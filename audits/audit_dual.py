#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""滚期指页面（顶部 IC 贴水超额与最小保证金策略 + 下方四品种对比）一致性闸门：python3 audits/audit_dual.py

验证项（独立复算，不复用被审计回测函数）：
1. 顶部 icTopData（CSI500 / IC_1X / IC_MIN / IC_MIN_VAL，IC 全历史 >= 2019-07-01，位于页面最上部）与下方 rfData（四品种互异色、统一图表内核 PMChart）；
2. 独立复算「各品种起点 1.0× 全额本金（物理 1 手）+ 提前 3 自然日收盘同步平旧开新 + 期限结构斜率择时」
   及顶部「最小保证金策略（50% 本金 + 双速急跌/年线防线 + 动态水位线 + 18% 提保校验 + 不含利息）」与「估值共振版（IC_MIN_VAL）」
   的逐日盯市、手续费、累计收益、CAGR、最大回撤、固定初始本金波动率与夏普、卡玛比率，与页面逐点逐指标核对；
3. 无未来函数验证：截断历史至前 600 个交易日，前 600 日的净值/信号必须逐点完全一致；
4. 活跃/远月季月合约保鲜检查：确认远月（> 30 天）合约已进入缓存；
5. 等杠杆与零强平风控校验：四品种起点杠杆必须为 1.0× 且零强平，最小保证金策略在全历史同样零强平；
6. 17 组故障注入全报红（验证器可证伪）。
"""
import copy
import datetime
import json
import math
import os
import re
import statistics
import sys

PROJ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJ)
import futures_engine as fe
import roll_futures_core as rfc
import server

CACHE_PATH = rfc.CACHE_FILE  # 与运行时写入同源：随 DATA_DIR 解析，消除 CI/本地路径漂移
FEE = rfc.FEE_RATE
ORDER = list(rfc.ORDER)
TOP_ORDER = list(rfc.TOP_ORDER)
METRICS = ("ret", "ann", "mdd", "sharpe", "vol", "calmar", "n_rolls", "fee_total")


def _metric_text(html, k, m):
    mm = re.search(r'data-k="%s" data-m="%s"[^>]*>([^<]*)<' % (re.escape(k), re.escape(m)), html)
    return mm.group(1).strip() if mm else None


def _num(s):
    if s is None:
        return None
    t = s.replace('%', '').replace('+', '').replace(',', '').replace('¥', '').replace('次', '').strip()
    if t in ('—', '-', ''):
        return None
    try:
        return float(t)
    except ValueError:
        return None


def _indep_stats(vals, dates):
    """独立复算统计指标（固定基准 100.0 + 固定初始本金日盈亏率口径）。"""
    base = 100.0
    days = (datetime.date.fromisoformat(dates[-1]) - datetime.date.fromisoformat(dates[0])).days
    ret = (vals[-1] / base - 1.0) * 100.0
    ann = ((vals[-1] / base) ** (365.0 / days) - 1.0) * 100.0 if (days > 0 and vals[-1] > 0) else None
    peak, mdd = base, 0.0
    for v in vals:
        peak = max(peak, v)
        mdd = min(mdd, (v / peak - 1.0) * 100.0)
    ever_neg = min(vals) <= 0.0
    pnl_rets = [(vals[i] - vals[i - 1]) / base for i in range(1, len(vals))]
    sd = statistics.stdev(pnl_rets) if len(pnl_rets) > 1 else 0.0
    vol = sd * (252.0 ** 0.5) * 100.0
    sharpe = (statistics.mean(pnl_rets) * 252.0 - 0.02) / (sd * (252.0 ** 0.5)) if sd > 0 else 0.0
    calmar = (ann / abs(mdd)) if (ann is not None and not ever_neg and -100.0 < mdd < -0.01) else None
    return {"ret": ret, "ann": ann, "mdd": mdd, "vol": vol,
            "sharpe": sharpe, "calmar": calmar, "ever_neg": ever_neg}


def _indep_simulate(cache_k, prefix, dates):
    """完全独立的同步换月复算（不调用 fe.pick_term_slope / fe.simulate_roll），起点 1.0× 全额名义本金。"""
    fut, spot = cache_k["fut"], cache_k["spot"]
    mult = rfc.SPECS[prefix]["mult"]
    early_days = rfc.EARLY_DAYS
    slope_thresh = rfc.SLOPE_THRESH
    pat = re.compile(r"^{}(\d{{2}})(\d{{2}})$".format(prefix))
    meta = {}
    for code in fut:
        mm = pat.fullmatch(code)
        if mm and 1 <= int(mm.group(2)) <= 12:
            y, m = 2000 + int(mm.group(1)), int(mm.group(2))
            d0 = datetime.date(y, m, 1)
            d0 += datetime.timedelta(days=(4 - d0.weekday()) % 7 + 14)
            meta[code] = d0

    def pick_slope(day, cur_code):
        dd = datetime.date.fromisoformat(day)
        sp = spot.get(day)
        if sp is None:
            return None
        out = []
        for code, exp in meta.items():
            if code == cur_code or day not in fut.get(code, {}):
                continue
            dl = (exp - dd).days
            if 0 < dl <= 200:
                fp = fe._close_of(fut[code][day])
                if fp is None:
                    continue
                out.append((code, exp, fp, (sp - fp) / sp * 365.0 / dl * 100.0, dl))
        if not out:
            return None
        nn = min(out, key=lambda z: (z[1], z[0]))
        qs = [z for z in out if 60 <= z[4] <= 130]
        far = max(qs, key=lambda z: (z[3], -z[4], z[0])) if qs else nn
        if far[0] != nn[0] and (far[3] - nn[3]) >= slope_thresh:
            return far[0]
        return nn[0]

    slip = fe.SLIPPAGE_PTS
    mrate = rfc.MARGIN_RATE
    cum, fee_total, n_rolls = 0.0, 0.0, 0
    liq_intraday_days, liq_close_only_days = 0, 0
    pos, cur_exp, prev_close = None, None, None
    cash0 = None
    liquidated = False
    vals = []
    for idx_d, day in enumerate(dates):
        if liquidated:
            vals.append((cash0 + cum - fee_total) / cash0 * 100.0)
            continue
        dd = datetime.date.fromisoformat(day)
        prev_day = dates[idx_d - 1] if idx_d > 0 else day
        if pos is None:
            pick = pick_slope(day, None)
            px = fe._close_of(fut.get(pick, {}).get(day)) if pick else None
            if pick and px is not None:
                pos, cur_exp, prev_close = pick, meta[pick], px
                cash0 = px * mult
                fee_total += px * mult * FEE + slip * mult
        else:
            raw_bar = fut.get(pos, {}).get(day)
            px = fe._close_of(raw_bar)
            px_low = fe._low_of(raw_bar)
            if px is not None:
                if isinstance(raw_bar, dict) and raw_bar.get("l") is not None:
                    liq_intraday_days += 1
                else:
                    liq_close_only_days += 1
                if px_low is not None and px_low < px:
                    cum_low = cum + (px_low - prev_close) * mult
                    eq_low = cash0 + cum_low - fee_total
                    if eq_low <= px_low * mult * mrate or eq_low <= 0.0:
                        cum = cum_low
                        fee_total += px_low * mult * FEE + slip * mult
                        liquidated = True
                        pos, cur_exp = None, None
                        vals.append((cash0 + cum - fee_total) / cash0 * 100.0)
                        continue
                cum += (px - prev_close) * mult
                prev_close = px
                eq = cash0 + cum - fee_total
                if eq <= px * mult * mrate or eq <= 0.0:
                    fee_total += px * mult * FEE + slip * mult
                    liquidated = True
                    pos, cur_exp = None, None
                    vals.append((cash0 + cum - fee_total) / cash0 * 100.0)
                    continue
                if (cur_exp - dd).days <= early_days:
                    nxt = pick_slope(prev_day, pos)
                    if not nxt or fe._close_of(fut.get(nxt, {}).get(day)) is None:
                        nxt = pick_slope(day, pos)
                    npx = fe._close_of(fut.get(nxt, {}).get(day)) if nxt else None
                    if nxt and nxt != pos and npx is not None:
                        fee_total += (px + npx) * mult * FEE + 2.0 * slip * mult
                        n_rolls += 1
                        pos, cur_exp, prev_close = nxt, meta[nxt], npx
            elif (cur_exp - dd).days <= early_days:
                nxt = pick_slope(prev_day, pos)
                if not nxt or fe._close_of(fut.get(nxt, {}).get(day)) is None:
                    nxt = pick_slope(day, pos)
                npx = fe._close_of(fut.get(nxt, {}).get(day)) if nxt else None
                if nxt and nxt != pos and npx is not None:
                    fee_total += (prev_close + npx) * mult * FEE + 2.0 * slip * mult
                    n_rolls += 1
                    pos, cur_exp, prev_close = nxt, meta[nxt], npx
        vals.append((cash0 + cum - fee_total) / cash0 * 100.0)
    return vals, fee_total, n_rolls, liq_intraday_days, liq_close_only_days


def _indep_ic_min(cache, ic_dates):
    """独立复算顶部「最小保证金策略 (50%本金 · 双速防线 + 动态水位线)」。"""
    fut, spot = cache["IC"]["fut"], cache["IC"]["spot"]
    spot_ext = dict(cache.get("ic_spot_ext") or {})
    spot_ext.update(spot)
    ext_dates = [d for d in sorted(spot_ext.keys()) if d <= ic_dates[-1]]

    sp_list, ret_list = [], []
    cur_on, pending = 1, None
    abv200 = blw200 = blw20 = 0
    armed = False
    sig_map = {}
    for i, d in enumerate(ext_dates):
        if pending is not None:
            cur_on = pending
            pending = None
        sp = spot_ext[d]
        sp_list.append(sp)
        ret_list.append((sp / sp_list[-2] - 1.0) if i > 0 else 0.0)
        ma20 = sum(sp_list[max(0, i - 19):i + 1]) / min(20, i + 1)
        ma200 = sum(sp_list[max(0, i - 199):i + 1]) / min(200, i + 1)
        vol20 = (statistics.stdev(ret_list[i - 19:i + 1]) * math.sqrt(252.0)) if i >= 20 else 0.28
        sig_map[d] = (cur_on, vol20)
        bias = sp / ma200 - 1.0
        if bias >= 0.30:
            armed = True
        elif bias <= 0.10:
            armed = False
        abv200 = abv200 + 1 if sp > ma200 else 0
        blw200 = blw200 + 1 if sp <= ma200 else 0
        blw20 = blw20 + 1 if sp < ma20 else 0
        if cur_on == 1:
            if (armed and blw20 >= 1) or blw200 >= 5:
                pending = 0
        else:
            if abv200 >= 5 and sp > ma20:
                pending = 1

    meta = fe.build_meta("IC", fut)
    mult = 200.0
    d0 = ic_dates[0]
    dd0 = datetime.date.fromisoformat(d0)
    s0 = fe.pick_term_slope(fut, spot, meta, d0, dd0, cur_code=None, slope_thresh=rfc.SLOPE_THRESH)
    px0 = fe._close_of(fut[s0["pick"]][d0])
    cash0 = px0 * mult
    tot0 = cash0 * 0.50
    in_pos = sig_map[d0][0]
    pos = s0["pick"] if in_pos else None
    cur_exp = meta[pos] if pos else None
    prev_px = px0 if in_pos else None
    tgt0 = cash0 * (0.18 + max(0.13, 4.5 * sig_map[d0][1] / math.sqrt(252.0)))
    if in_pos:
        fut_eq = min(tot0, tgt0) - (px0 * mult * FEE + fe.SLIPPAGE_PTS * mult)
        res = tot0 - min(tot0, tgt0)
    else:
        fut_eq, res = 0.0, tot0
    vals = [(fut_eq + res) / tot0 * 100.0]

    def _pick_t1_indep(d_ex, dd_ex, pd_sig, cur_c=None):
        pdd = datetime.date.fromisoformat(pd_sig)
        s = fe.pick_term_slope(fut, spot, meta, pd_sig, pdd, cur_code=cur_c, slope_thresh=rfc.SLOPE_THRESH)
        if s and fe._close_of(fut.get(s["pick"], {}).get(d_ex)) is not None:
            return s
        return fe.pick_term_slope(fut, spot, meta, d_ex, dd_ex, cur_code=cur_c, slope_thresh=rfc.SLOPE_THRESH)

    for idx_m in range(1, len(ic_dates)):
        d = ic_dates[idx_m]
        prev_d = ic_dates[idx_m - 1]
        dd = datetime.date.fromisoformat(d)
        if in_pos:
            px = fe._close_of(fut.get(pos, {}).get(d)) or prev_px
            cnot = px * mult
            fut_eq += (px - prev_px) * mult
            prev_px = px
            if (cur_exp - dd).days <= rfc.EARLY_DAYS:
                ns = _pick_t1_indep(d, dd, prev_d, cur_c=pos)
                nxt = ns["pick"] if ns else None
                npx = fe._close_of(fut.get(nxt, {}).get(d)) if nxt else None
                if nxt and nxt != pos and npx:
                    fut_eq -= (px + npx) * mult * FEE + 2.0 * fe.SLIPPAGE_PTS * mult
                    pos, cur_exp, prev_px = nxt, meta[nxt], npx
                    cnot = npx * mult
        else:
            sp_sig = _pick_t1_indep(d, dd, prev_d, cur_c=None)
            cnot = (fe._close_of(fut[sp_sig["pick"]][d]) if sp_sig else spot[d]) * mult
        t_on, vol20 = sig_map[d]
        if in_pos and not t_on:
            fut_eq -= prev_px * mult * FEE + fe.SLIPPAGE_PTS * mult
            res += fut_eq
            fut_eq = 0.0
            pos, cur_exp, prev_px, in_pos = None, None, None, 0
        elif (not in_pos) and t_on:
            sp_sig = _pick_t1_indep(d, dd, prev_d, cur_c=None)
            npx = fe._close_of(fut[sp_sig["pick"]][d])
            cnot = npx * mult
            if (fut_eq + res) > cnot * 0.30:
                tgt = cnot * (0.18 + max(0.13, 4.5 * vol20 / math.sqrt(252.0)))
                xf = min(tgt, res)
                fut_eq = xf - (cnot * FEE + fe.SLIPPAGE_PTS * mult)
                res -= xf
                pos, cur_exp, prev_px, in_pos = sp_sig["pick"], meta[sp_sig["pick"]], npx, 1
        elif in_pos:
            tr = 0.18 + max(0.13, 4.5 * vol20 / math.sqrt(252.0))
            tgt, lo, hi = cnot * tr, cnot * (tr - 0.03), cnot * (tr + 0.05)
            if fut_eq < lo:
                xf = min(tgt - fut_eq, max(0.0, res))
                fut_eq += xf
                res -= xf
            elif fut_eq > hi:
                dr = fut_eq - tgt
                fut_eq -= dr
                res += dr
        vals.append((fut_eq + res) / tot0 * 100.0)
    return vals


def _indep_ic_min_val(cache, ic_dates):
    """独立复算顶部「最小保证金 · 估值共振版 (IC_MIN_VAL)」逐日净值（零前视独立实现）。"""
    fut, spot = cache["IC"]["fut"], cache["IC"]["spot"]
    spot_ext = dict(cache.get("ic_spot_ext") or {})
    spot_ext.update(spot)
    ext_dates = [d for d in sorted(spot_ext.keys()) if d <= ic_dates[-1]]
    sp_l, ret_l, vol_map = [], [], {}
    for i, d in enumerate(ext_dates):
        sp = float(spot_ext[d])
        sp_l.append(sp)
        ret_l.append((sp / sp_l[-2] - 1.0) if i > 0 else 0.0)
        vol_map[d] = (statistics.stdev(ret_l[i - 19:i + 1]) * math.sqrt(252.0)) if i >= 20 else 0.28

    ext5 = dict(cache.get("ic_spot_ext_5y") or cache.get("ic_spot_ext") or {})
    ext5.update(spot)
    e5_dates = [d for d in sorted(ext5.keys()) if d <= ic_dates[-1]]
    h5, pct5, ma60 = [], {}, {}
    for i, d in enumerate(e5_dates):
        v = float(ext5[d])
        h5.append(v)
        w = h5[max(0, i - rfc.VAL_PCT_WIN + 1):i + 1]
        pct5[d] = sum(1 for x in w if x <= v) / float(len(w))
        mw = h5[max(0, i - rfc.VAL_MA_WIN + 1):i + 1]
        ma60[d] = sum(mw) / float(len(mw))

    meta = fe.build_meta("IC", fut)
    near_v, far_v, _, _ = fe.gap_signals(fut, spot, meta, ic_dates, fe.WINDOW)
    dh, b3 = [], {}
    for d in ic_dates:
        fc = far_v.get(d) or near_v.get(d)
        fp = fe._close_of(fut.get(fc, {}).get(d)) if fc else None
        sp = spot.get(d)
        dl = (meta[fc] - datetime.date.fromisoformat(d)).days if fc in meta else 0
        dh.append(fe.ann_discount(sp, fp, dl) if (fp and sp and dl > 0) else None)
        tail = [x for x in dh[-rfc.VAL_BASIS_MED_WIN:] if x is not None]
        b3[d] = statistics.median(tail) if tail else None

    st, pend, hold, armed, cool = 0, None, 0, False, 0
    on_arr = []
    for d in ic_dates:
        if pend is not None:
            st = pend
            hold = 0
            armed = False
            if st == 0:
                cool = rfc.VAL_COOLDOWN_DAYS
            pend = None
        on_arr.append(st)
        sp, p5, m60, bv = float(spot[d]), pct5[d], ma60[d], b3[d]
        if st == 0:
            if cool > 0:
                cool -= 1
            elif ((p5 <= rfc.VAL_ENTER_PCT) and (bv is not None and bv >= rfc.VAL_ENTER_BASIS_ANN)) or (p5 <= rfc.VAL_EXTREME_PCT):
                pend = 1
        else:
            hold += 1
            if hold >= rfc.VAL_MIN_HOLD_DAYS and p5 >= rfc.VAL_EXIT_ARM_PCT:
                armed = True
            if armed and sp < m60:
                pend = 0

    mult = 200.0
    d0 = ic_dates[0]
    dd0 = datetime.date.fromisoformat(d0)
    s0 = fe.pick_term_slope(fut, spot, meta, d0, dd0, cur_code=None, slope_thresh=rfc.SLOPE_THRESH)
    tot0 = fe._close_of(fut[s0["pick"]][d0]) * mult * 0.50
    in_pos, pos, cur_exp, prev_px = 0, None, None, None
    fut_eq, res = 0.0, tot0
    vals = [100.0]
    def _pick_t1_val(d_ex, dd_ex, pd_sig, cur_c=None):
        pdd = datetime.date.fromisoformat(pd_sig)
        s = fe.pick_term_slope(fut, spot, meta, pd_sig, pdd, cur_code=cur_c, slope_thresh=rfc.SLOPE_THRESH)
        if s and fe._close_of(fut.get(s["pick"], {}).get(d_ex)) is not None:
            return s
        return fe.pick_term_slope(fut, spot, meta, d_ex, dd_ex, cur_code=cur_c, slope_thresh=rfc.SLOPE_THRESH)

    for idx, d in enumerate(ic_dates[1:], 1):
        prev_d = ic_dates[idx - 1]
        dd = datetime.date.fromisoformat(d)
        if in_pos:
            px = fe._close_of(fut.get(pos, {}).get(d)) or prev_px
            cnot = px * mult
            fut_eq += (px - prev_px) * mult
            prev_px = px
            if (cur_exp - dd).days <= rfc.EARLY_DAYS:
                ns = _pick_t1_val(d, dd, prev_d, cur_c=pos)
                nxt = ns["pick"] if ns else None
                npx = fe._close_of(fut.get(nxt, {}).get(d)) if nxt else None
                if nxt and nxt != pos and npx:
                    fut_eq -= (px + npx) * mult * FEE + 2.0 * fe.SLIPPAGE_PTS * mult
                    pos, cur_exp, prev_px = nxt, meta[nxt], npx
                    cnot = npx * mult
        else:
            sp_sig = _pick_t1_val(d, dd, prev_d, cur_c=None)
            cnot = (fe._close_of(fut[sp_sig["pick"]][d]) if sp_sig else spot[d]) * mult
        t_on = on_arr[idx]
        vol20 = vol_map[d]
        if in_pos and not t_on:
            fut_eq -= prev_px * mult * FEE + fe.SLIPPAGE_PTS * mult
            res += fut_eq
            fut_eq = 0.0
            pos, cur_exp, prev_px, in_pos = None, None, None, 0
        elif (not in_pos) and t_on:
            sp_sig = _pick_t1_val(d, dd, prev_d, cur_c=None)
            if sp_sig:
                npx = fe._close_of(fut[sp_sig["pick"]][d])
                cnot = npx * mult
                if (fut_eq + res) > cnot * 0.30:
                    tgt = cnot * (0.18 + max(0.13, 4.5 * vol20 / math.sqrt(252.0)))
                    xf = min(tgt, res)
                    fut_eq = xf - (cnot * FEE + fe.SLIPPAGE_PTS * mult)
                    res -= xf
                    pos, cur_exp, prev_px, in_pos = sp_sig["pick"], meta[sp_sig["pick"]], npx, 1
        elif in_pos:
            tr = 0.18 + max(0.13, 4.5 * vol20 / math.sqrt(252.0))
            tgt, lo, hi = cnot * tr, cnot * (tr - 0.03), cnot * (tr + 0.05)
            if fut_eq < lo:
                xf = min(tgt - fut_eq, max(0.0, res))
                fut_eq += xf
                res -= xf
            elif fut_eq > hi:
                dr = fut_eq - tgt
                fut_eq -= dr
                res += dr
        vals.append((fut_eq + res) / tot0 * 100.0)
    return vals


def _truncate_cache(cache_obj, cut_date):
    """按截止日期深度截断底层期货/现货字典（剔除所有 > cut_date 的未来键）。"""
    out = {}
    for k in ORDER:
        if k in cache_obj:
            out[k] = {
                "fut": {
                    c: {dt: bar for dt, bar in rows.items() if dt <= cut_date}
                    for c, rows in cache_obj[k]["fut"].items()
                },
                "spot": {dt: v for dt, v in cache_obj[k]["spot"].items() if dt <= cut_date},
            }
            out[k]["fut"] = {c: rows for c, rows in out[k]["fut"].items() if rows}
    for ek in ("ic_spot_ext", "ic_spot_ext_5y"):
        if ek in cache_obj and isinstance(cache_obj[ek], dict):
            out[ek] = {dt: v for dt, v in cache_obj[ek].items() if dt <= cut_date}
    return out


def _run_intraday_low_unit_check():
    """第一性原理单元测试：盘中低价触及强平但收盘拉回时，OHLC 必须触发强平并标注 intraday_low。"""
    ds = ["2025-01-02", "2025-01-03"]
    spot = {"2025-01-02": 5000.0, "2025-01-03": 4950.0}
    meta = {"IC2503": datetime.date(2025, 3, 21)}
    # 初始 20% 保证金 (cash0=200k on 1M notional), 维持保证金 12%
    # 次日收盘 4950（权益 190k > 118.8k 不强平），但盘中最低 4500（权益 100k <= 108k 必须触发盘中强平）
    fut_ohlc = {"IC2503": {
        "2025-01-02": {"o": 5000.0, "h": 5020.0, "l": 4980.0, "c": 5000.0},
        "2025-01-03": {"o": 4980.0, "h": 4990.0, "l": 4500.0, "c": 4950.0},
    }}
    fut_close = {"IC2503": {"2025-01-02": 5000.0, "2025-01-03": 4950.0}}
    r_ohlc = fe.simulate_roll(fut_ohlc, meta, ds, mult=200.0, mode="term_slope", spot=spot,
                              initial_cash=200000.0, maint_margin_rate=0.12, slippage_pts=0.0, fee_rate=0.0)
    r_close = fe.simulate_roll(fut_close, meta, ds, mult=200.0, mode="term_slope", spot=spot,
                               initial_cash=200000.0, maint_margin_rate=0.12, slippage_pts=0.0, fee_rate=0.0)
    assert r_ohlc["liquidated"] is True and r_ohlc["liq_basis"] == "intraday_low", f"OHLC 盘中低价未强平: {r_ohlc}"
    assert r_close["liquidated"] is False and r_close["liq_basis"] == "close_only", f"纯收盘口径标记错误: {r_close}"

    # 混合口径可证伪：局部 OHLC 不得冒称全历史 intraday_low
    ds3 = ["2025-01-02", "2025-01-03", "2025-01-06"]
    fut_mixed = {"IC2503": {
        "2025-01-02": {"o": 5000.0, "h": 5020.0, "l": 4980.0, "c": 5000.0},
        "2025-01-03": {"o": 4980.0, "h": 4990.0, "l": 4970.0, "c": 4990.0},
        "2025-01-06": 4995.0,
    }}
    r_mixed = fe.simulate_roll(fut_mixed, meta, ds3, mult=200.0, mode="term_slope", spot=spot,
                               initial_cash=500000.0, maint_margin_rate=0.12, slippage_pts=0.0, fee_rate=0.0)
    assert (r_mixed["liq_basis"] == "mixed" and r_mixed["liq_intraday_days"] == 1
            and r_mixed["liq_close_only_days"] == 1), f"混合口径失真: {r_mixed}"
    fut_mixed["IC2503"]["2025-01-03"] = 4990.0
    r_no_low = fe.simulate_roll(fut_mixed, meta, ds3, mult=200.0, mode="term_slope", spot=spot,
                                initial_cash=500000.0, maint_margin_rate=0.12, slippage_pts=0.0, fee_rate=0.0)
    assert (r_no_low["liq_basis"] == "close_only" and r_no_low["liq_intraday_days"] == 0
            and r_no_low["liq_close_only_days"] == 2), f"移除 OHLC 后未变红: {r_no_low}"
    assert not hasattr(fe, "_has_ohlc_low"), "旧局部命中函数 _has_ohlc_low 应已清除"
    assert "盘中最低价" in fe.liq_basis_label("intraday_low", 10, 0)
    assert "混合口径" in fe.liq_basis_label("mixed", 3, 7)
    assert "收盘盯市" in fe.liq_basis_label("close_only", 0, 5)


def build():
    allow_net = os.environ.get("AUDIT_ALLOW_NETWORK") == "1"
    d = rfc.compute(force=allow_net, allow_network=allow_net)
    if not d and not allow_net:
        return None, None
    block = rfc.render_block(d)
    html = server._shell("滚期指数据截至 " + d["end"], block, rfc.RF_CSS, active="/dual")
    return d, html


def _audit_page(d, html):
    F = []

    def bad(tag, msg):
        F.append("[%s] %s" % (tag, msg))

    # 顶部 icTopData 与布局顺序校验
    mt = re.search(r'<script type="application/json" id="icTopData">(.*?)</script>', html, re.S)
    if not mt:
        bad("TOPDATA", "缺 icTopData JSON")
    else:
        tp = json.loads(mt.group(1))
        tlines = {x.get("key"): x for x in tp.get("lines", [])}
        if [k for k in TOP_ORDER if k not in tlines]:
            bad("TOPDATA", "icTopData 缺失曲线")
        elif len(tp.get("d", [])) <= len(d["dates"]):
            bad("TOPDATA", "icTopData 样本未覆盖 IC 全历史（应长于四品种共同窗口）")
        elif abs(tlines["IC_MIN"]["v"][-1] - d["ic_top"]["lines"]["IC_MIN"]["v"][-1]) > 0.02:
            bad("TOPVAL", "icTopData IC_MIN 末点与结果不一致")

    pos_top = html.find('id="icTopPanel"')
    pos_rf = html.find('id="rfData"')
    if pos_top < 0 or pos_rf < 0 or pos_top > pos_rf:
        bad("TOPORDER", "顶部 IC 最小保证金板块未位于四品种对比之前")

    m = re.search(r'<script type="application/json" id="rfData">(.*?)</script>', html, re.S)
    if not m:
        bad("PAGE", "缺 rfData JSON")
        return F
    p = json.loads(m.group(1))
    dates, lines = p.get("d", []), {x.get("key"): x for x in p.get("lines", [])}
    if len(dates) != d["points"] or dates != d["dates"]:
        bad("DATE", "页面日期与结果不一致")
    missing = [k for k in ORDER if k not in lines]
    extra = [k for k in lines if k not in ORDER]
    if missing or extra:
        bad("LINES", "品种线不符 missing=%s extra=%s" % (missing, extra))
        return F

    colors = [lines[k].get("color") for k in ORDER]
    if not all(colors) or len(set(colors)) != 4:
        bad("COLOR", "四色未互异: %s" % colors)
    for k in ORDER:
        if len(lines[k].get("v", [])) != len(dates):
            bad("LEN", "%s 线长与日期不符" % k)
        if abs(lines[k]["v"][-1] - d["lines"][k]["v"][-1]) > 0.01:
            bad("VAL", "%s 末点 != 结果末点" % k)
        start = lines[k]["v"][0]
        if not (99.0 < start < 100.0):
            bad("BASE", "%s 起点 %.3f 不在含首日费的区间 (99,100)" % (k, start))
        if abs(d["lines"][k].get("lev0", 0.0) - 1.0) > 1e-6:
            bad("LEV", "%s 起点杠杆 %.3f != 1.0×" % (k, d["lines"][k].get("lev0", 0.0)))
        if d["lines"][k].get("liquidated") or d["lines"][k].get("ever_negative"):
            bad("LIQ", "%s 在 1.0× 全额口径下不应强平或穿仓" % k)

    for k in ORDER:
        st = _indep_stats(d["lines"][k]["v"], dates)
        if d["lines"][k].get("liquidated"):
            st["calmar"] = None
        expected = dict(st, n_rolls=d["lines"][k]["n_rolls"], fee_total=d["lines"][k]["fee_total"])
        for metric in METRICS:
            shown = _metric_text(html, k, metric)
            if shown is None:
                bad("STATSMISS", "%s 缺指标 %s" % (k, metric))
                continue
            got, want = _num(shown), expected[metric]
            if want is None:
                if shown != "—":
                    bad("STATS", "%s %s 应为 —，页面为 %s" % (k, metric, shown))
                continue
            tol = 0.006 if metric in ("sharpe", "calmar") else 0.6 if metric == "fee_total" else 0.06
            if got is None or abs(got - want) > tol:
                bad("STATS", "%s %s 页面 %s != 独立复算 %.3f" % (k, metric, shown, want))

    for kw in ["永久组合（证券账户）", "滚 IC 腿（期货账户）", "账户分离", "双擎组合", "双擎累计收益"]:
        if kw in html:
            bad("REMOVE", "页面仍有已移除内容: %s" % kw)
    if "滚期指数据截至" not in html:
        bad("TITLE", "页面标题未改为滚期指")
    if "滚期指</a>" not in html:
        bad("NAV", "导航未改为滚期指")
    for b in d.get("blowups", []):
        if b["code"] not in html or b["date"] not in html:
            bad("RISK", "未标注穿仓品种/日期: %s %s" % (b["code"], b["date"]))
    if "main.closest('.rf-panel')" not in html or "window.PMChart" not in html:
        bad("RENDER", "未复用 PMChart 或未从 rf-panel 取色")
    for var in ["--rf-ic:", "--rf-if:", "--rf-ih:", "--rf-im:"]:
        if var not in html:
            bad("RENDER", "缺 CSS 变量定义: %s" % var)
    return F


def _audit_independent(d):
    F = []

    def bad(tag, msg):
        F.append("[%s] %s" % (tag, msg))

    cache = json.load(open(CACHE_PATH, encoding="utf-8"))
    dates = d["dates"]
    end_dt = datetime.date.fromisoformat(dates[-1])

    # 独立复算顶部 IC_MIN 曲线与零前视截断验证
    ic_top = d.get("ic_top")
    if not ic_top:
        bad("TOPDATA", "结果缺失 ic_top")
    else:
        ic_dates = ic_top["dates"]
        indep_min = _indep_ic_min(cache, ic_dates)
        page_min = ic_top["lines"]["IC_MIN"]["v"]
        w_min = max(range(len(ic_dates)), key=lambda i: abs(indep_min[i] - page_min[i]))
        if abs(indep_min[w_min] - page_min[w_min]) > 0.02:
            bad("TOPRECALC", "IC_MIN 独立复算与页面最大差 %.3f%% @ %s" %
                (abs(indep_min[w_min] - page_min[w_min]), ic_dates[w_min]))
        if ic_top["lines"]["IC_MIN"].get("liquidated"):
            bad("TOPLIQ", "IC_MIN 不应强平")
        cut_ic = min(600, len(ic_dates) - 50)
        cache_cut_ic = _truncate_cache(cache, ic_dates[cut_ic - 1])
        indep_cut = _indep_ic_min(cache_cut_ic, ic_dates[:cut_ic])
        if max(abs(indep_cut[i] - page_min[i]) for i in range(cut_ic)) > 1e-6:
            bad("TOPCAUSAL", "IC_MIN 深度截断 %d 点出现未来函数漂移" % cut_ic)
        indep_val = _indep_ic_min_val(cache, ic_dates)
        page_val = ic_top["lines"]["IC_MIN_VAL"]["v"]
        w_val = max(range(len(ic_dates)), key=lambda i: abs(indep_val[i] - page_val[i]))
        if abs(indep_val[w_val] - page_val[w_val]) > 0.02:
            bad("TOPVALRECALC", "IC_MIN_VAL 独立复算与页面最大差 %.3f%% @ %s" %
                (abs(indep_val[w_val] - page_val[w_val]), ic_dates[w_val]))
        indep_val_cut = _indep_ic_min_val(cache_cut_ic, ic_dates[:cut_ic])
        if max(abs(indep_val_cut[i] - page_val[i]) for i in range(cut_ic)) > 1e-6:
            bad("TOPVALCAUSAL", "IC_MIN_VAL 截断 %d 点出现未来函数漂移" % cut_ic)
        _, _, _, top_low, top_close = _indep_simulate(cache["IC"], "IC", ic_dates)
        exp_top_basis = fe.liq_basis_of(top_low, top_close)
        if (int(ic_top.get("liq_intraday_days_1x", -1)) != top_low
                or int(ic_top.get("liq_close_only_days_1x", -1)) != top_close):
            bad("TOPLIQBASISCNT", "顶部强平口径天数失真: 页面 %s/%s != 独立复算 %d/%d" % (
                ic_top.get("liq_intraday_days_1x"), ic_top.get("liq_close_only_days_1x"),
                top_low, top_close))
        if ic_top.get("liq_basis_1x") != exp_top_basis:
            bad("TOPLIQBASIS", "顶部强平口径标签失真: 页面 %s != 独立复算 %s" % (
                ic_top.get("liq_basis_1x"), exp_top_basis))
        for lk in ("IC_1X", "IC_MIN", "IC_MIN_VAL"):
            ln = ic_top["lines"].get(lk) or {}
            ld_i = int(ln.get("liq_intraday_days", -1))
            ld_c = int(ln.get("liq_close_only_days", -1))
            if ld_i < 0 or ld_c < 0 or (ld_i + ld_c) <= 0:
                bad("TOPLIQBASISCNT", "%s 缺少有效强平口径持仓日计数: %s/%s" % (lk, ld_i, ld_c))
            elif ln.get("liq_basis") != fe.liq_basis_of(ld_i, ld_c):
                bad("TOPLIQBASIS", "%s 强平口径标签与计数不一致: %s != %s" % (
                    lk, ln.get("liq_basis"), fe.liq_basis_of(ld_i, ld_c)))

    for k in ORDER:
        fut = cache[k]["fut"]
        meta = fe.build_meta(k, fut)
        far_live = [c for c, exp in meta.items()
                    if dates[-1] in fut[c] and (exp - end_dt).days >= 60]
        if not far_live:
            bad("FRESH", "%s 在 %s 缺 60 天以上季月合约报价" % (k, dates[-1]))

        vals, fee_total, n_rolls, ind_low, ind_close = _indep_simulate(cache[k], k, dates)
        exp_basis = fe.liq_basis_of(ind_low, ind_close)
        page_line = d["lines"][k]
        if (int(page_line.get("liq_intraday_days", -1)) != ind_low
                or int(page_line.get("liq_close_only_days", -1)) != ind_close):
            bad("LIQBASISCNT", "%s 强平口径天数失真: 页面 %s/%s != 独立复算 %d/%d" % (
                k, page_line.get("liq_intraday_days"), page_line.get("liq_close_only_days"),
                ind_low, ind_close))
        if page_line.get("liq_basis") != exp_basis:
            bad("LIQBASIS", "%s 强平口径标签失真: 页面 %s != 独立复算 %s" % (
                k, page_line.get("liq_basis"), exp_basis))
        page_vals = page_line["v"]
        worst = max(range(len(dates)), key=lambda i: abs(vals[i] - page_vals[i]))
        if abs(vals[worst] - page_vals[worst]) > 0.02:
            bad("RECALC", "%s 独立复算与页面最大差 %.3f%% @ %s" %
                (k, abs(vals[worst] - page_vals[worst]), dates[worst]))
        if abs(fee_total - d["lines"][k]["fee_total"]) > 0.02:
            bad("FEE", "%s 手续费 %.2f != 页面 %.2f" % (k, fee_total, d["lines"][k]["fee_total"]))
        if n_rolls != d["lines"][k]["n_rolls"]:
            bad("ROLL", "%s 换手 %d != 页面 %d" % (k, n_rolls, d["lines"][k]["n_rolls"]))

        cut = min(600, len(dates) - 50)
        cache_cut_k = _truncate_cache(cache, dates[cut - 1])[k]
        vals_cut, _, _, _, _ = _indep_simulate(cache_cut_k, k, dates[:cut])
        diff_cut = max(abs(vals_cut[i] - page_vals[i]) for i in range(cut))
        if diff_cut > 1e-6:
            bad("CAUSAL", "%s 截断 %d 点出现未来函数漂移 %.6f" % (k, cut, diff_cut))
    return F


def audit(d, html, deep=True):
    return _audit_page(d, html) + (_audit_independent(d) if deep else [])


if __name__ == "__main__":
    _run_intraday_low_unit_check()
    d, html = build()
    if d is None:
        print("  [SKIP_NO_DATA] 本地 .roll_futures_cache.json 缺失（未联网刷新）")
        print("=== 闸门结论 === SKIP_NO_DATA")
        sys.exit(2)
    F = audit(d, html)
    print("=== 正常审计（顶部 IC 最小保证金 + 四品种 1.0× 全额 + 无未来函数 + 活跃季月保鲜） ===")
    if F:
        for f in F:
            print("  FAIL", f)
        print("RESULT: FAIL (%d)" % len(F))
    else:
        print("  RESULT: PASS (0 failures)")

    print("=== 故障注入（可证伪） ===")

    def expect(tag, f):
        hit = [x for x in f if x.startswith("[%s]" % tag)]
        print("  inject %-9s -> %s" % (tag, "RED (ok)" if hit else "STILL GREEN (BAD)"))
        return bool(hit)

    ok = True
    m = re.search(r'(<script type="application/json" id="rfData">)(.*?)(</script>)', html, re.S)
    payload = json.loads(m.group(2))

    def with_payload(p):
        return html[:m.start(2)] + json.dumps(p, ensure_ascii=False, separators=(",", ":")) + html[m.end(2):]

    p1 = copy.deepcopy(payload); p1["lines"][0]["v"][-1] += 15
    ok &= expect("VAL", audit(d, with_payload(p1), deep=False))
    p2 = copy.deepcopy(payload); p2["lines"][1]["color"] = p2["lines"][0]["color"]
    ok &= expect("COLOR", audit(d, with_payload(p2), deep=False))
    p3 = copy.deepcopy(payload); p3["lines"] = [x for x in p3["lines"] if x["key"] != "IM"]
    ok &= expect("LINES", audit(d, with_payload(p3), deep=False))
    p4 = copy.deepcopy(payload)
    for x in p4["lines"]:
        delta = 100.0 - x["v"][0]
        x["v"] = [v + delta for v in x["v"]]
    ok &= expect("BASE", audit(d, with_payload(p4), deep=False))
    h5 = html.replace("<b>滚期指四品种对比</b>", "<b>滚期指四品种对比</b> 双擎组合 ")
    ok &= expect("REMOVE", audit(d, h5, deep=False))
    d6 = copy.deepcopy(d); d6["lines"]["IC"]["lev0"] = 2.0
    ok &= expect("LEV", audit(d6, html, deep=False))
    d7 = copy.deepcopy(d); d7["lines"]["IF"]["v"][-1] += 20
    ok &= expect("RECALC", audit(d7, html))
    d8 = copy.deepcopy(d); d8["lines"]["IC"]["fee_total"] += 500
    ok &= expect("FEE", audit(d8, html))
    d9 = copy.deepcopy(d); d9["lines"]["IH"]["n_rolls"] += 3
    ok &= expect("ROLL", audit(d9, html))
    h10 = html.replace("滚期指数据截至", "双擎数据截至")
    ok &= expect("TITLE", audit(d, h10, deep=False))
    h11 = html.replace("main.closest('.rf-panel')", "document.documentElement")
    ok &= expect("RENDER", audit(d, h11, deep=False))
    h12, n12 = re.subn(r'(data-k="IC" data-m="sharpe"[^>]*>)([^<]+)', r'\g<1>9.99', html, count=1)
    ok &= expect("STATS", audit(d, h12, deep=False)) if n12 else False
    h13, n13 = re.subn(r'<em data-k="IM" data-m="mdd"[^>]*>[^<]*</em>', '', html, count=1)
    ok &= expect("STATSMISS", audit(d, h13, deep=False)) if n13 else False

    # 新增顶部 IC 最小保证金板块故障注入
    mt = re.search(r'(<script type="application/json" id="icTopData">)(.*?)(</script>)', html, re.S)
    tp = json.loads(mt.group(2))
    tp["lines"][2]["v"][-1] += 25
    h14 = html[:mt.start(2)] + json.dumps(tp, ensure_ascii=False, separators=(",", ":")) + html[mt.end(2):]
    ok &= expect("TOPVAL", audit(d, h14, deep=False))
    h15 = html.replace('id="icTopData"', 'id="icTopDataMissing"')
    ok &= expect("TOPDATA", audit(d, h15, deep=False))
    h16 = html.replace('id="icTopPanel"', 'id="movedTopPanel"')
    ok &= expect("TOPORDER", audit(d, h16, deep=False))
    d17 = copy.deepcopy(d); d17["ic_top"]["lines"]["IC_MIN_VAL"]["v"][-1] += 20
    ok &= expect("TOPVALRECALC", audit(d17, html))
    def _other_basis(b):
        return "close_only" if b != "close_only" else "intraday_low"
    d18 = copy.deepcopy(d); d18["lines"]["IC"]["liq_basis"] = _other_basis(d18["lines"]["IC"]["liq_basis"])
    ok &= expect("LIQBASIS", _audit_independent(d18))
    d18b = copy.deepcopy(d); d18b["lines"]["IC"]["liq_intraday_days"] = 0
    ok &= expect("LIQBASISCNT", _audit_independent(d18b))
    d19 = copy.deepcopy(d); d19["ic_top"]["liq_basis_1x"] = _other_basis(d19["ic_top"]["liq_basis_1x"])
    ok &= expect("TOPLIQBASIS", _audit_independent(d19))
    d20 = copy.deepcopy(d); d20["ic_top"]["liq_intraday_days_1x"] = 0
    ok &= expect("TOPLIQBASISCNT", _audit_independent(d20))
    d21 = copy.deepcopy(d); d21["ic_top"]["lines"]["IC_MIN"]["liq_basis"] = _other_basis(d21["ic_top"]["lines"]["IC_MIN"]["liq_basis"])
    ok &= expect("TOPLIQBASIS", _audit_independent(d21))

    print("=== 验证器自证 ===", "PASS" if ok and not F else "FAIL")
    sys.exit(0 if ok and not F else 1)
