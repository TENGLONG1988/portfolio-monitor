#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""D9-V 优选对比策略（剔除北交所 · Clean TTM · 3.5% 估值止盈 · 水漫金山再平衡）。

基于 11 阶段约 205 组全市场 4,098 股零前视消融与红蓝对抗审计（有条件放行 + 12/12 现实闸门通过）：
- 标的池：剔除北交所（4/8/92 开头），仅保留主板/创业板/科创板；建议实盘叠加 20 日均成交额 >= 2000 万。
- 选股排序：(DY + 1.0 * Clean_TTM_EY) / Vol120，要求连续分红 >= 3 年、TR >= MA60、扣非同比 > -10%、
  非金融负债率 <= 65%、派息率 DPS/TTM_deps <= 90%（杜绝借债分红陷阱）。
- 估值止盈：股息率 < 3.5%（T+1 执行），锁住均值回归收益并大幅削减高位回吐。
- 资金效率：12 槽、水漫金山配权（消除 1/Vol120 截顶造成的现金漏水）、月度闲置现金扫入（>=3%）、
  红利免税再平衡（持股 <=365 天且有未结算分红时不主动减仓）。
"""
import bisect
import datetime
import html as _html
import json

import dividend_core as dc

D9V_DEFAULTS = {
    **dc.DEFAULTS,
    "exclude_bse": True,
    "slots": 12,
    "stock_cap": 1.0 / 12.0,
    "min_years": 3,
    "buy_yield": 4.0,
    "sell_yield": 3.5,
    "ey_weight": 1.0,
    "ey_cap": 25.0,
    "max_payout": 0.90,
    "waterfill": True,
    "monthly_sweep": True,
    "sweep_thresh": 0.03,
    "tax_aware_rebal": True,
}


def build_clean_ttm_timelines(codes, fins, evs):
    """严格 Point-in-Time 4 季度滚动扣非 EPS（Clean TTM，零 Q1*4 外推失真）。"""
    ttm_tl = {}
    for c in codes:
        fs = fins[c]
        splits = [(e["ex_date"], e["ratio"]) for e in evs[c] if e["ratio"] > 0]
        by_rp = {}
        latest_fy = None
        ndates, nvals = [], []
        i = 0
        while i < len(fs):
            nt = fs[i]["notice"]
            batch = []
            while i < len(fs) and fs[i]["notice"] == nt:
                batch.append(fs[i])
                i += 1
            for x in batch:
                rp_x = x.get("report", "")
                if x.get("deps") is not None and len(rp_x) >= 10:
                    by_rp[rp_x] = (float(x["deps"]), nt)
                    if rp_x[5:10] == "12-31":
                        if latest_fy is None or rp_x > latest_fy[0]:
                            latest_fy = (rp_x, float(x["deps"]), nt)
            latest = max(batch, key=lambda f: f.get("report", ""))
            rp = latest.get("report", "")
            if len(rp) < 10 or latest.get("deps") is None:
                continue
            cur_d = float(latest["deps"])
            mmdd = rp[5:10]
            yr = int(rp[:4])
            ttm = None
            if mmdd == "12-31":
                ttm = cur_d
            else:
                prev_fy = "{}-12-31".format(yr - 1)
                prev_same = "{}-{}".format(yr - 1, mmdd)
                if prev_fy in by_rp and prev_same in by_rp:
                    pf_v, _ = by_rp[prev_fy]
                    ps_v, _ = by_rp[prev_same]
                    sf_fy = sf_sm = 1.0
                    for ex_d, rat in splits:
                        if prev_fy < ex_d <= nt:
                            sf_fy *= (1.0 + rat)
                        if prev_same < ex_d <= nt:
                            sf_sm *= (1.0 + rat)
                    ttm = cur_d + (pf_v / sf_fy) - (ps_v / sf_sm)
                elif latest_fy is not None:
                    fy_rp, fy_v, _ = latest_fy
                    sf_fy = 1.0
                    for ex_d, rat in splits:
                        if fy_rp < ex_d <= nt:
                            sf_fy *= (1.0 + rat)
                    ttm = fy_v / sf_fy
            if ttm is not None:
                ndates.append(nt)
                nvals.append((ttm, nt))
        ttm_tl[c] = (ndates, nvals, splits)
    return ttm_tl


def ttm_deps_at(ttm_c, day):
    """严格零前视（notice_date < day）查询扣非 TTM EPS，并按后续送转摊薄还原。"""
    ndates, nvals, splits = ttm_c
    i = bisect.bisect_left(ndates, day) - 1
    if i < 0:
        return None
    val, nt = nvals[i]
    if splits:
        sf = 1.0
        for ex_d, rat in splits:
            if nt < ex_d <= day:
                sf *= (1.0 + rat)
        if sf > 1.0:
            val /= sf
    return val


waterfill_targets = dc._waterfill_targets


def align_series(ref_dates, cmp_dates, cmp_values):
    """将 D9-V 净值曲线对齐至主曲线交易日轴（按对齐起点归一至 100）。"""
    if not ref_dates or not cmp_dates or not cmp_values:
        return []
    m = dict(zip(cmp_dates, cmp_values))
    aligned = []
    last_v = None
    base_v = None
    for d in ref_dates:
        if d in m:
            last_v = m[d]
        if last_v is None:
            aligned.append(100.0)
        else:
            if base_v is None:
                base_v = last_v if last_v > 0 else 100.0
            aligned.append(round(last_v / base_v * 100.0, 4))
    return aligned


def simulate_d9v(prices, divs, fin, stocks, debt=None, st_events=None, params=None):
    """运行 D9-V 优选策略全市场点时回测（复用 dividend_core 底层交易/税费/除权/ST原语）。"""
    p = dict(D9V_DEFAULTS)
    if params:
        p.update(params)
    debt = debt or {}
    if p.get("exclude_bse"):
        valid_stocks = [s for s in stocks if not str(s.get("code", "")).startswith(("4", "8", "92"))]
    else:
        valid_stocks = list(stocks)
    codes = [s["code"] for s in valid_stocks]
    if not codes:
        return None
    info = {s["code"]: {**s, "ind1": dc._primary_industry(s.get("industry", ""))} for s in valid_stocks}
    delisted_set = {s["code"] for s in valid_stocks if s.get("delisted")}
    explicit_last_day = {s["code"]: s["last_trade_day"] for s in valid_stocks if s.get("last_trade_day")}
    raw_last_day = {c: max(prices[c]) for c in codes if prices.get(c)}
    evs = {c: dc._div_events(c, divs) for c in codes}
    tbl = {c: dc._year_table(evs[c]) for c in codes}
    fins = {c: sorted(fin.get(c, []), key=lambda x: (x["notice"], x.get("report", ""))) for c in codes}
    debts = {c: sorted(debt.get(c, []), key=lambda x: (x["notice"], x.get("report", ""))) for c in codes}
    vis_tl, q_tl, debt_tl = dc._build_timelines(codes, tbl, fins, debts, p["qtr_sell"], use_deduct=True, evs=evs)
    st_tl = dc._build_st_timelines(codes, st_events)
    ttm_tl = build_clean_ttm_timelines(codes, fins, evs)
    ma_ok, vol_map = dc._build_tr_signals(codes, prices, evs, int(p["entry_ma_days"]), int(p["vol_window"]))

    ex_by_date = {}
    ex_cd = {}
    for c in codes:
        for e in evs[c]:
            ex_by_date.setdefault(e["ex_date"], []).append((c, e["cash_ps_raw"], e["ratio"]))
            k_ex = (c, e["ex_date"])
            pc, pr = ex_cd.get(k_ex, (0.0, 0.0))
            ex_cd[k_ex] = (pc + e["cash_ps_raw"], pr + e["ratio"])

    prices_by_date = {}
    for c in codes:
        for d, val in prices.get(c, {}).items():
            if d >= "2006-01-01" and val and val > 0:
                prices_by_date.setdefault(d, {})[c] = val
    dates = sorted(prices_by_date.keys())
    if len(dates) < 2:
        return None
    global_last_day = dates[-1]
    last_trade_day = {}
    for c in delisted_set:
        if c in explicit_last_day:
            last_trade_day[c] = explicit_last_day[c]
        elif c in raw_last_day and raw_last_day[c] < global_last_day:
            last_trade_day[c] = raw_last_day[c]
    date_ord = {d: datetime.date.fromisoformat(d).toordinal() for d in dates}

    cash = dc.INITIAL
    shares, buy_meta, unsettled_divs, last_px = {}, {}, {}, {}
    dates_out, values_out, price_values_out, trades = [], [], [], []
    started = False
    px_nav = dc.INITIAL
    prev_total = dc.INITIAL
    last_q = last_m = ""
    slip = float(p.get("slippage", 0.0015))
    pending_sells, pending_buys = {}, []
    pending_rebal = pending_sweep = False

    def _ex_ref_p(c, pp, d):
        if not d or not pp or pp <= 0:
            return pp
        ex_c, ex_r = ex_cd.get((c, d), (0.0, 0.0))
        if ex_c > 0.0 or ex_r > 0.0:
            adj = (pp - ex_c) / (1.0 + ex_r)
            if adj > 0:
                return adj
        return pp

    def _is_ld(c, cp, pp, d):
        rp = _ex_ref_p(c, pp, d)
        if not rp or rp <= 0:
            return False
        sf = dc._is_st_on(st_tl[c], d)
        lim = dc._board_limit(c, is_st=sf)
        g = (lim - 0.008) if sf and lim < 0.1 else (lim - 0.015)
        return (cp / rp - 1.0) <= -g

    def _is_lu(c, cp, pp, d):
        rp = _ex_ref_p(c, pp, d)
        if not rp or rp <= 0:
            return False
        sf = dc._is_st_on(st_tl[c], d)
        lim = dc._board_limit(c, is_st=sf)
        g = (lim - 0.008) if sf and lim < 0.1 else (lim - 0.015)
        return (cp / rp - 1.0) >= g

    def _held_days(c, d):
        bd = buy_meta.get(c, {}).get("date")
        if not bd:
            return 9999
        return date_ord.get(d, datetime.date.fromisoformat(d).toordinal()) - \
               date_ord.get(bd, datetime.date.fromisoformat(bd).toordinal())

    def _settle_tax(c, d, frac=1.0):
        raw = unsettled_divs.get(c, 0.0)
        if raw <= 0 or frac <= 0:
            return 0.0
        port = raw * min(1.0, frac)
        unsettled_divs[c] = max(0.0, raw - port)
        hd = _held_days(c, d)
        rate = float(p["div_tax_ultra_short"]) if hd <= 30 else (float(p["div_tax_short"]) if hd <= 365 else 0.0)
        return port * rate

    def _exec_rebal(d, px, prev_px, total, add_only=False):
        nonlocal cash
        tr = [c for c in shares if c in px]
        if not tr:
            return
        target_inv = total * min(1.0, len(shares) / float(p["slots"]))
        frz = sum(shares[c] * last_px[c] for c in shares if c not in px)
        avail = max(0.0, target_inv - frz)
        rw = {c: 1.0 / max(p["vol_floor"], vol_map.get(c, {}).get(d, 0.30)) for c in tr}
        ind_f = {}
        for c in shares:
            if c not in px and c in last_px:
                ic = info[c]["ind1"]
                ind_f[ic] = ind_f.get(ic, 0.0) + shares[c] * last_px[c]
        tgt = waterfill_targets(tr, rw, avail, total, p["stock_cap"], p["industry_cap"], info, ind_f)
        sc = p["fee_rate"] + p.get("stamp_tax", 0.0)
        bmv = total * (0.003 if add_only else p["rebal_band"])
        if not add_only:
            for c in tr:
                if _is_ld(c, px[c], prev_px.get(c), d):
                    continue
                if p.get("tax_aware_rebal") and unsettled_divs.get(c, 0.0) > 0 and _held_days(c, d) <= 365:
                    continue
                cmv = shares[c] * px[c]
                diff = cmv - tgt[c]
                if diff > bmv and cmv > 0:
                    frac = min(1.0, diff / cmv)
                    sq = shares[c] * frac
                    proc = sq * px[c] * (1.0 - slip)
                    shares[c] -= sq
                    cash += proc * (1.0 - sc) - _settle_tax(c, d, frac)
        for c in tr:
            if _is_lu(c, px[c], prev_px.get(c), d):
                continue
            need = tgt[c] - shares[c] * px[c]
            if need > bmv and cash > 1e-6:
                spend = min(need, cash / (1.0 + p["fee_rate"]))
                ep = px[c] * (1.0 + slip)
                oq, aq = shares[c], spend / ep
                if c in buy_meta and oq + aq > 0:
                    buy_meta[c]["price"] = (buy_meta[c]["price"] * oq + spend) / (oq + aq)
                    d0 = date_ord.get(buy_meta[c]["date"], datetime.date.fromisoformat(buy_meta[c]["date"]).toordinal())
                    w0 = int(round((d0 * oq + date_ord[d] * aq) / (oq + aq)))
                    buy_meta[c]["date"] = datetime.date.fromordinal(w0).isoformat()
                shares[c] = oq + aq
                cash -= spend * (1.0 + p["fee_rate"])

    for d in dates:
        prev_px = dict(last_px)
        px = prices_by_date[d]
        last_px.update(px)
        div_today = 0.0
        for c, cps, rat in ex_by_date.get(d, []):
            if c in shares:
                if cps > 0:
                    dcash = shares[c] * cps
                    cash += dcash
                    div_today += dcash
                    unsettled_divs[c] = unsettled_divs.get(c, 0.0) + dcash
                if rat:
                    shares[c] *= (1.0 + rat)
                    if c in buy_meta:
                        buy_meta[c]["price"] /= (1.0 + rat)
        bought_any = False
        if pending_sells:
            still = {}
            for c, (rs, sy) in pending_sells.items():
                if c not in shares:
                    continue
                if c not in px or _is_ld(c, px[c], prev_px.get(c), d):
                    still[c] = (rs, sy)
                    continue
                ep = px[c] * (1.0 - slip)
                qty = shares[c]
                amt = qty * ep
                cost = amt * (p["fee_rate"] + p.get("stamp_tax", 0.0))
                div_tax = _settle_tax(c, d, 1.0)
                cash += amt - cost - div_tax
                trades.append({
                    "date": d, "code": c, "name": info[c]["name"], "action": "卖出",
                    "price": round(ep, 3), "shares": round(qty, 2), "amount": round(amt, 2),
                    "fee": round(cost + div_tax, 2), "yield": round(sy, 2), "reason": rs,
                })
                del shares[c]
                buy_meta.pop(c, None)
                unsettled_divs.pop(c, None)
            pending_sells = still
        tot_pre = cash + sum(shares[c] * last_px[c] for c in shares if c in last_px)
        if pending_rebal and started and len(shares) >= 5:
            _exec_rebal(d, px, prev_px, tot_pre, False)
            pending_rebal = pending_sweep = False
        elif pending_sweep and started and len(shares) >= 5:
            if cash / max(1e-9, tot_pre) >= float(p["sweep_thresh"]):
                _exec_rebal(d, px, prev_px, tot_pre, True)
            pending_sweep = False
        if pending_buys:
            tot_b = cash + sum(shares[c] * last_px[c] for c in shares if c in last_px)
            for c, sy in pending_buys:
                if len(shares) >= p["slots"]:
                    break
                if c in shares or c not in px or _is_lu(c, px[c], prev_px.get(c), d):
                    continue
                tgt = tot_b * p["stock_cap"]
                ind = info[c]["ind1"]
                imv = sum(shares[x] * last_px[x] for x in shares if x in last_px and info[x]["ind1"] == ind)
                if imv + tgt > tot_b * p["industry_cap"] + 1e-9:
                    continue
                spend = min(tgt, cash / (1.0 + p["fee_rate"]))
                if spend <= 1e-6:
                    continue
                ep = px[c] * (1.0 + slip)
                qty = spend / ep
                fee = spend * p["fee_rate"]
                shares[c] = qty
                cash -= spend + fee
                buy_meta[c] = {"date": d, "price": ep}
                trades.append({
                    "date": d, "code": c, "name": info[c]["name"], "action": "买入",
                    "price": round(ep, 3), "shares": round(qty, 2), "amount": round(spend, 2),
                    "fee": round(fee, 2), "yield": round(sy, 2),
                    "reason": "红利3.0达标（Clean TTM EY/派息率<=90%/TR>=MA60）",
                })
                bought_any = True
            pending_buys = []

        tot = cash + sum(shares[c] * last_px[c] for c in shares if c in last_px)
        if started:
            px_nav *= max(0.0, (tot - div_today) / max(1e-9, prev_total))
            dates_out.append(d)
            values_out.append(tot)
            price_values_out.append(px_nav)
            prev_total = tot
        elif bought_any:
            started = True
            dates_out.append(d)
            values_out.append(tot)
            price_values_out.append(tot)
            prev_total = tot
            last_q = d[:4] + "-" + str((int(d[5:7]) - 1) // 3)
            last_m = d[:7]

        cur_q = d[:4] + "-" + str((int(d[5:7]) - 1) // 3)
        cur_m = d[:7]
        if started and cur_q != last_q:
            last_q = cur_q
            if p["rebal_qtr"] and len(shares) >= 5:
                pending_rebal = True
        if started and cur_m != last_m:
            last_m = cur_m
            if p["monthly_sweep"] and not pending_rebal and len(shares) >= 5:
                if cash / max(1e-9, tot) >= float(p["sweep_thresh"]):
                    pending_sweep = True

        sold_today = False
        for c in list(shares):
            if c in delisted_set and d == last_trade_day.get(c) and c in px:
                pending_sells.pop(c, None)
                is_ld_dl = _is_ld(c, px[c], prev_px.get(c), d)
                ep = (px[c] * (1.0 - dc.DELIST_LIMIT_DOWN_HAIRCUT) if is_ld_dl else px[c]) * (1.0 - slip)
                qty = shares[c]
                amt = qty * ep
                cost = amt * (p["fee_rate"] + p.get("stamp_tax", 0.0))
                div_tax = _settle_tax(c, d, 1.0)
                cash += amt - cost - div_tax
                y_dl, _, _, _ = dc._eval_div_state(vis_tl[c], d, px[c], p["max_yield"], p["spike_ratio"])
                trades.append({
                    "date": d, "code": c, "name": info[c]["name"], "action": "卖出",
                    "price": round(ep, 3), "shares": round(qty, 2), "amount": round(amt, 2),
                    "fee": round(cost + div_tax, 2), "yield": round(y_dl, 2),
                    "reason": "退市末日跌停折价强平" if is_ld_dl else "退市末日强制清仓",
                })
                del shares[c]
                buy_meta.pop(c, None)
                unsettled_divs.pop(c, None)
                sold_today = True
        for c in list(shares):
            if c not in px or c in pending_sells:
                continue
            y, _, _, _ = dc._eval_div_state(vis_tl[c], d, px[c], p["max_yield"], p["spike_ratio"])
            qbad, _ = dc._qtr_state(q_tl[c], d)
            if dc._is_st_on(st_tl[c], d):
                pending_sells[c] = ("戴帽ST/风险警示清仓", y)
                sold_today = True
            elif y < p["sell_yield"]:
                pending_sells[c] = ("股息率跌破 {:.1f}% 止盈".format(p["sell_yield"]), y)
                sold_today = True
            elif qbad:
                pending_sells[c] = ("季报扣非同比恶化止损", y)
                sold_today = True
        if (len(shares) - len(pending_sells)) >= p["slots"] and not sold_today:
            continue

        cands = []
        for c in codes:
            if c in shares or c not in px:
                continue
            if dc._is_st_on(st_tl[c], d):
                continue
            if c in delisted_set and last_trade_day.get(c) and d >= last_trade_day[c]:
                continue
            qbad, _ = dc._qtr_state(q_tl[c], d)
            if qbad:
                continue
            ind1 = info[c]["ind1"]
            if p["max_debt"] is not None and ind1 != "金融":
                dar = dc._debt_at(debt_tl[c], d)
                if dar is not None and dar > p["max_debt"]:
                    continue
            y, yrs, unsust, _ = dc._eval_div_state(vis_tl[c], d, px[c], p["max_yield"], p["spike_ratio"])
            if yrs < p["min_years"] or unsust or y < p["buy_yield"]:
                continue
            if p.get("entry_ma_days", 0) > 0 and not ma_ok.get(c, {}).get(d, False):
                continue
            ttm = ttm_deps_at(ttm_tl[c], d)
            # 注：2007 新会计准则前（2006-2008）A 股财报普遍缺扣非 EPS（deps）；
            # ttm 为 None 时仅退化为 ey=0.0（不给 EY 加分，排序天然劣后于有 deps 标的），避免 2006-2008 整段空仓。
            ey = 0.0
            if ttm is not None and px[c] > 0:
                ey_raw = ttm / px[c] * 100.0
                if ttm <= 0 or (y / max(1e-6, ey_raw)) > float(p["max_payout"]):
                    continue
                ey = max(0.0, min(float(p["ey_cap"]), ey_raw))
            v = vol_map.get(c, {}).get(d)
            sc = (y + float(p["ey_weight"]) * ey) / max(p["vol_floor"], v if v else 0.45)
            cands.append((sc, y, c))
        cands.sort(key=lambda x: (-x[0], x[2]))
        if (len(shares) - len(pending_sells)) < p["slots"] or sold_today:
            pending_buys = [(c, y) for _, y, c in cands[:p["slots"] * 2]]

    if not started or len(dates_out) < 2:
        return None
    end_day, end_total = dates_out[-1], values_out[-1]
    holdings = []
    for c, qty in shares.items():
        p_now = last_px.get(c)
        if not p_now:
            continue
        mv = qty * p_now
        yld, yrs, _, _ = dc._eval_div_state(vis_tl[c], end_day, p_now, p["max_yield"], p["spike_ratio"])
        _, qyoy = dc._qtr_state(q_tl[c], end_day)
        dar = dc._debt_at(debt_tl[c], end_day)
        ttm = ttm_deps_at(ttm_tl[c], end_day)
        bp = buy_meta.get(c, {}).get("price")
        holdings.append({
            "code": c, "name": info[c]["name"], "industry": info[c]["ind1"],
            "weight": round(mv / end_total * 100.0, 2), "price": round(p_now, 3),
            "yield": round(yld, 2),
            "ey": round(ttm / p_now * 100.0, 2) if (ttm and p_now > 0) else None,
            "div_years": yrs,
            "qtr_yoy": round(qyoy, 1) if qyoy is not None else None,
            "debt_ratio": round(dar, 1) if dar is not None else None,
            "pnl_pct": round((p_now / bp - 1.0) * 100.0, 2) if bp and bp > 0 else 0.0,
        })
    holdings.sort(key=lambda x: (-x["weight"], -x["yield"]))
    tot_w = sum(h["weight"] for h in holdings) or 1.0
    return {
        "name": "红利 3.0（价值精选 · 沪深）",
        "start": dates_out[0], "end": end_day,
        "dates": dates_out,
        "values": [round(v / dc.INITIAL * 100.0, 4) for v in values_out],
        "price_values": [round(v / dc.INITIAL * 100.0, 4) for v in price_values_out],
        "stats": dc.nav_stats(values_out, dates_out),
        "price_stats": dc.nav_stats(price_values_out, dates_out),
        "holdings": holdings,
        "summary": {
            "avg_yield": round(sum(h["weight"] * h["yield"] for h in holdings) / tot_w, 2) if holdings else 0.0,
            "holding_count": len(holdings),
            "invested_pct": round(sum(h["weight"] for h in holdings), 1),
        },
        "trades": trades,
        "trade_count": len(trades),
        "stocks": len(codes),
    }


def _d9v_ind_exp(holdings):
    """统计红利 3.0 持仓一级行业权重分布。"""
    acc = {}
    for h in holdings or []:
        ind = h.get("industry") or "其他"
        w, cnt = acc.get(ind, (0.0, 0))
        acc[ind] = (w + float(h.get("weight") or 0.0), cnt + 1)
    return [
        {"industry": k, "weight": round(v[0], 1), "count": v[1]}
        for k, v in sorted(acc.items(), key=lambda x: -x[1][0])
    ]


def attach_d9v(out, data, uni, st_events):
    """将 D9-V（剔北交所）对比曲线与实盘 12 只持仓挂载到 dividend_core.compute() 结果上。"""
    if not out or not out.get("dates"):
        return out
    d9v = simulate_d9v(
        data["prices"], data["divs"], data.get("fin", {}),
        uni["stocks"], debt=data.get("debt", {}), st_events=st_events,
    )
    if d9v and d9v.get("values"):
        aligned_vals = align_series(out["dates"], d9v["dates"], d9v["values"])
        aligned_pvals = align_series(out["dates"], d9v["dates"], d9v.get("price_values") or [])
        out["d9v"] = {
            "name": d9v["name"], "start": out["dates"][0], "end": out["dates"][-1],
            "raw_start": d9v["start"],
            "values": aligned_vals,
            "price_values": aligned_pvals,
            "stats": dc.nav_stats(aligned_vals, out["dates"]),
            "raw_stats": d9v["stats"],
            "holdings": d9v["holdings"],
            "industry_exposure": _d9v_ind_exp(d9v["holdings"]),
            "summary": d9v["summary"],
            "trades": d9v.get("trades", []),
            "trade_count": d9v["trade_count"],
            "stocks": d9v["stocks"],
        }
    return out


def render_d9v_overlay(r, html):
    """在 dividend_core.render_block() 输出上无侵入叠加 D9-V 对比曲线、图例、指标条与 12 股持仓表。"""
    d9v = (r or {}).get("d9v") or {}
    d9v_vals = d9v.get("values") or []
    if not html or 'data-dv-native-v3="1"' in html or not d9v_vals or len(d9v_vals) != len(r.get("dates") or []):
        return html
    st = r.get("stats") or {}
    dst = d9v.get("stats") or {}
    dsm = d9v.get("summary") or {}
    esc = lambda s: _html.escape(str(s or ""), quote=True)

    cmp_css = (
        '<style>.dv-legend i.d9v{background:#d97706}.dv-cmp{display:flex;align-items:center;'
        'justify-content:space-between;gap:12px;flex-wrap:wrap;margin:0 0 12px;padding:10px 14px;'
        'border-radius:8px;background:var(--surface);border:1px solid var(--line);'
        'border-left:3.5px solid #d97706;font-size:var(--text-sm);color:var(--strong)}'
        '.dv-cmp b{color:#b45309;font-weight:700}.dv-cmp-m{display:flex;gap:14px;flex-wrap:wrap}</style>'
    )
    cmp_strip = cmp_css + (
        '<div class="dv-cmp"><div><b>红利 3.0（价值精选 · 12 槽）</b> · Clean TTM EY + 派息率&lt;=90% + 3.5% 止盈 · 剔北交所 · 同起对齐轴</div>'
        '<div class="dv-cmp-m">'
        '<span>年化 <b>{:+.2f}%</b>（较红利2.0 {:+.2f}%）</span>'
        '<span>回撤 <b>{:.2f}%</b></span>'
        '<span>夏普 <b>{:.2f}</b></span>'
        '<span>Calmar <b>{:.2f}</b></span>'
        '<span>均息 <b>{:.2f}%</b>（{}只）</span></div></div>'
    ).format(
        dst.get("ann", 0.0), dst.get("ann", 0.0) - st.get("ann", 0.0),
        dst.get("mdd", 0.0), dst.get("sharpe", 0.0), dst.get("calmar", 0.0),
        dsm.get("avg_yield", 0.0), dsm.get("holding_count", len(d9v.get("holdings") or [])),
    )

    rows = []
    for h in d9v.get("holdings") or []:
        rows.append(
            '<tr><td>{} {}</td><td>{}</td><td>{:.2f}%</td><td>{:.2f}</td>'
            '<td><b>{:.2f}%</b></td><td>{}</td><td>{}年</td><td class="{}">{:+.1f}%</td></tr>'.format(
                esc(h["code"]), esc(h["name"]), esc(h["industry"]),
                h["weight"], h["price"], h["yield"],
                ("{:.1f}%".format(h["ey"]) if h.get("ey") is not None else "—"),
                h.get("div_years", "—"),
                "buy" if (h.get("pnl_pct") or 0) >= 0 else "sell", h.get("pnl_pct") or 0.0,
            )
        )
    hold_card = (
        '<div class="dv-card"><details><summary style="cursor:pointer;font-weight:680;color:var(--ink)">'
        '红利 3.0（价值精选） · 当前 12 只持仓对照（沪深主板/双创 · 历史回测未扣成交额，实盘建议叠加 20 日均成交额 &gt;= 2000 万）</summary>'
        '<div class="dv-tbl-wrap" style="margin-top:10px"><table class="dv-tbl"><thead><tr>'
        '<th>代码 / 名称</th><th>一级行业</th><th>权重</th><th>现价</th>'
        '<th>股息率</th><th>盈利收益率EY</th><th>连续分红</th><th>建仓浮盈</th>'
        '</tr></thead><tbody>' + "".join(rows) + '</tbody></table></div></details></div>'
    )

    html = html.replace('<div class="dv-ctrl">', cmp_strip + '<div class="dv-ctrl">', 1)
    html = html.replace(
        '<span><i></i>含息再投资净值（Total Return）</span>',
        '<span><i></i>红利 2.0（均衡基准）</span><span><i class="d9v"></i>红利 3.0（价值精选）</span>',
        1,
    )
    html = html.replace('<div class="dv-cols">', hold_card + '<div class="dv-cols">', 1)
    d9v_json = json.dumps(d9v_vals, separators=(",", ":"))
    html = html.replace('}</script><script>', ',"d9v":' + d9v_json + '}</script><script>', 1)
    html = html.replace(
        'var dates = D.d || [], vals = D.v || [], pvals = D.p || [], n = dates.length;',
        'var dates = D.d || [], vals = D.v || [], pvals = D.p || [], d9v = D.d9v || [], n = dates.length;',
        1,
    )
    html = html.replace(
        'var arrs = pvals.length === n ? [vals, pvals] : [vals];',
        'var arrs = [vals]; if (pvals.length === n) arrs.push(pvals); if (d9v.length === n) arrs.push(d9v);',
        1,
    )
    html = html.replace(
        'if (ppts.length) C.strokePts(ctx, ppts, pxCol, 1.7, [5, 4]);',
        'var d9pts = []; if (d9v.length === n) { for (var j = i0; j <= i1; j++) d9pts.push({ x: X(j), y: Y(d9v[j]) }); }'
        ' if (ppts.length) C.strokePts(ctx, ppts, pxCol, 1.7, [5, 4]);'
        ' if (d9pts.length) C.strokePts(ctx, d9pts, "#d97706", 2.2, null);',
        1,
    )
    html = html.replace(
        "pxLine;",
        "pxLine + (d9v.length === n ? ('<div>红利 3.0（价值精选） <em style=\"font-style:normal;font-weight:700;margin-left:8px;color:#d97706\">' + d9v[hover].toFixed(2) + ' (' + (d9v[hover]-100>=0?'+':'') + (d9v[hover]-100).toFixed(2) + '%)</em></div>') : '');",
        1,
    )
    return html
