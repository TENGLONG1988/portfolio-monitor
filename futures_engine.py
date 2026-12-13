#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""中金所股指期货单一事实源与统一回测引擎（IC / IF / IH / IM）。

第一性原理设计：
1. 合约与数据保鲜：
   - 合约代码覆盖 [start, today + 7 个月]（正确跨年），确保当月/下月/当季/隔季四腿齐全；
   - 已缓存但未到期（或近期刚到期，expiry >= today - 7d）的活跃合约每次增量都会重新拉取，
     彻底修复「活跃合约入缓存后永久冻结」与「12 月跨年断链」缺陷。
2. 零未来函数 + 零空窗的同步换月盯市：
   - 中金所规则：交割日为当月第三个周五，遇法定节假日顺延至下一交易日。
   - 在任意交易日 d，若当前持仓满足 dd >= cur_exp（精准覆盖常规第三个周五与节假日顺延后的
     实际最后交易日，完全因果、零未来函数），当日先对旧合约完成盯市，再在当日收盘读取
     q_map[d] 决策目标合约，同日收盘平旧开新（2 腿手续费按当日两合约收盘价计）。
   - 次日 d+1 直接从新合约前日收盘价开始盯市，既无 1 日未来函数，也无 1 天收益真空。
"""
import datetime
import json
import re
from concurrent.futures import ThreadPoolExecutor

from cache_io import http_get_text

FUT_URL = ("https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20_x="
           "/InnerFuturesNewService.getDailyKLine?symbol={code}")
IDX_URL = ("https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData"
           "?symbol={index}&scale=240&datalen=1800")
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)",
    "Referer": "https://finance.sina.com.cn/",
}

SPECS = {
    "IC": {"name": "中证500",  "mult": 200.0, "index": "sh000905", "start": (2019, 7)},
    "IF": {"name": "沪深300",  "mult": 300.0, "index": "sh000300", "start": (2019, 7)},
    "IH": {"name": "上证50",   "mult": 300.0, "index": "sh000016", "start": (2019, 7)},
    "IM": {"name": "中证1000", "mult": 200.0, "index": "sh000852", "start": (2022, 8)},
}
ORDER = ("IC", "IF", "IH", "IM")

FEE_RATE = 0.000024     # 万 0.24 单边
WINDOW = 500            # 滚动分位窗口（交易日，兼容旧模式）
HI = 0.60               # 点差分位阈值（兼容旧模式）
EARLY_DAYS = 3          # 提前换月自然日（交割周二~周四收盘，避开交割周五结算/流动性风险）
SLOPE_THRESH = 0.0      # 期限结构斜率阈值%：季月年化贴水 - 下月年化贴水 >= 0 选季月
QUARTER_LO, QUARTER_HI = 60, 130
MAX_TERM_DAYS = 200
FORWARD_MONTHS = 7      # 向前覆盖 7 个月，保证当月/下月/当季/隔季全在缓存内
ACTIVE_GRACE_DAYS = 10  # 到期前及到期后 10 天内的合约每次增量均刷新（覆盖节假日顺延）


def third_friday(y, m):
    """合约名义到期日 = 当月第三个周五。"""
    d = datetime.date(y, m, 1)
    d += datetime.timedelta(days=(4 - d.weekday()) % 7)
    return d + datetime.timedelta(days=14)


def contract_expiry(code):
    """从合约代码（如 IC2612）派生第三个周五。"""
    return third_friday(2000 + int(code[2:4]), int(code[4:6]))


def add_months(y, m, delta):
    """安全跨年月加减，返回 (year, month)。"""
    total = y * 12 + (m - 1) + delta
    return total // 12, total % 12 + 1


def contract_codes(prefix, from_ym, to_ym):
    """生成 [from_ym, to_ym] 的全部月合约代码列表 [(code, y, m), ...]。"""
    out = []
    y, m = from_ym
    while (y, m) <= to_ym:
        out.append(("{}{}{:02d}".format(prefix, y % 100, m), y, m))
        y, m = add_months(y, m, 1)
    return out


def build_meta(prefix, fut_map):
    """从合约池派生 {code: third_friday}。"""
    out = {}
    pat = re.compile(r"^{}(\d{{2}})(\d{{2}})$".format(re.escape(prefix)))
    for code, rows in fut_map.items():
        if not rows:
            continue
        m = pat.fullmatch(code)
        if not m:
            continue
        yy, mm = int(m.group(1)), int(m.group(2))
        if 1 <= mm <= 12:
            out[code] = third_friday(2000 + yy, mm)
    return out


def parse_contract_rows(raw):
    """解析新浪合约 JSONP，返回 {date: {o,h,l,c,v,p}}。"""
    if not raw:
        return None
    m = re.search(r"(\[\{.*\}\])", raw, re.S)
    if not m:
        return None
    try:
        rows = json.loads(m.group(1))
    except Exception:
        return None
    out = {}
    for r in rows:
        d, c = r.get("d"), r.get("c")
        if not (d and c):
            continue
        try:
            close = float(c)
        except (TypeError, ValueError):
            continue
        rec = {"c": close}
        for k in ("o", "h", "l"):
            try:
                rec[k] = float(r[k])
            except (TypeError, ValueError, KeyError):
                rec[k] = close
        for k in ("v", "p"):
            try:
                rec[k] = float(r[k])
            except (TypeError, ValueError, KeyError):
                rec[k] = 0.0
        out[d] = rec
    return out or None


def fetch_contract(code, full=False):
    raw = http_get_text(FUT_URL.format(code=code), headers=HEADERS, timeout=20, retries=3)
    parsed = parse_contract_rows(raw)
    if not parsed:
        return None
    if full:
        return parsed
    return {d: rec["c"] for d, rec in parsed.items()}


def fetch_index(index_code):
    raw = http_get_text(IDX_URL.format(index=index_code), headers=HEADERS, timeout=20, retries=3)
    if not raw:
        return None
    try:
        rows = json.loads(raw)
    except Exception:
        return None
    out = {}
    for r in rows:
        d, c = r.get("day"), r.get("close")
        if d and c:
            try:
                out[d] = float(c)
            except (TypeError, ValueError):
                continue
    return out or None


def _close_of(val):
    return val["c"] if isinstance(val, dict) else val


def close_map(fut_or_bars):
    """把 {code: {date: close | {o,h,l,c,...}}} 归一化为 {code: {date: float}}。"""
    out = {}
    for code, rows in fut_or_bars.items():
        if not rows:
            continue
        out[code] = {d: _close_of(v) for d, v in rows.items() if _close_of(v) is not None}
    return out


def _is_plausible_future_contract(y, m, today):
    """中金所股指期货仅挂牌当月、下月及随后两个季月（3/6/9/12），跳过不可能挂牌的未来非季月以省去无效请求。"""
    ym_diff = (y - today.year) * 12 + (m - today.month)
    if ym_diff <= 2:
        return True
    return m in (3, 6, 9, 12)


def fetch_product(prefix, cached_fut=None, cached_spot=None, full=False, today=None, max_workers=10):
    """抓取并增量刷新单品种全部真实月合约与现货指数（合约与现货并发抓取）。

    保鲜规则：
    - 已过期且到期日早于 today - ACTIVE_GRACE_DAYS 的合约沿用缓存，不重复抓；
    - 尚未在缓存中，或到期日 >= today - ACTIVE_GRACE_DAYS 的活跃/近期合约，一律重抓更新；
    - 未来尚未挂牌的合约接口返回 None 属正常，跳过；增量抓取网络异常时退回缓存并如实由数据日期体现。
    """
    spec = SPECS[prefix]
    today = today or datetime.date.today()
    to_ym = add_months(today.year, today.month, FORWARD_MONTHS)
    all_contracts = contract_codes(prefix, spec["start"], to_ym)
    grace_cutoff = today - datetime.timedelta(days=ACTIVE_GRACE_DAYS)

    fut = {c: dict(v) for c, v in (cached_fut or {}).items() if isinstance(v, dict) and v}
    spot = dict(cached_spot or {})

    to_fetch = []
    for code, y, m in all_contracts:
        exp = third_friday(y, m)
        if exp > today and not _is_plausible_future_contract(y, m, today):
            continue
        if code not in fut or exp >= grace_cutoff:
            to_fetch.append(code)

    workers = min(max(max_workers, 2), len(to_fetch) + 1)
    with ThreadPoolExecutor(max_workers=workers) as ex:
        spot_f = ex.submit(fetch_index, spec["index"])
        fut_fs = [(c, ex.submit(fetch_contract, c, full)) for c in to_fetch]
        for code, f_obj in fut_fs:
            val = f_obj.result()
            if val:
                fut[code] = val
        got_spot = spot_f.result()
        if got_spot:
            spot.update(got_spot)

    if not fut or not spot:
        return None
    return {"fut": fut, "spot": spot}


def ann_discount(spot_price, fut_price, days_left):
    """单合约年化贴水率%（正=贴水）：(S - F) / S × 365 / days_left × 100。"""
    if spot_price <= 0 or days_left <= 0:
        return 0.0
    return (spot_price - fut_price) / spot_price * 365.0 / days_left * 100.0


def candidates(fut, spot, meta, d, dd, max_term_days=MAX_TERM_DAYS):
    """当日有报价、未进入最后交易日（dl > 0）、期限 <= max_term_days 的可开仓候选合约。"""
    sp = spot.get(d)
    if sp is None:
        return []
    out = []
    for code, exp in meta.items():
        row = fut.get(code, {}).get(d)
        if row is None:
            continue
        fp = _close_of(row)
        dl = (exp - dd).days
        if dl <= 0 or dl > max_term_days:
            continue
        out.append({
            "code": code, "exp": exp, "days": dl,
            "fut": fp, "ann": ann_discount(sp, fp, dl),
        })
    return out


def gap_signals(fut, spot, meta, dates, win=WINDOW,
                quarter_lo=QUARTER_LO, quarter_hi=QUARTER_HI):
    """每日近月-季月点差率及滚动历史分位（严格只用 <= d 数据，零未来函数）。"""
    near_map, far_map, gap_map = {}, {}, {}
    for d in dates:
        dd = datetime.date.fromisoformat(d)
        c = candidates(fut, spot, meta, d, dd)
        if not c:
            continue
        near = min(c, key=lambda x: (x["exp"], x["code"]))
        near_map[d] = near["code"]
        others = [x for x in c if x["code"] != near["code"]]
        if not others:
            far_map[d] = near["code"]
            gap_map[d] = 0.0
            continue
        qs = [x for x in c if quarter_lo <= x["days"] <= quarter_hi]
        far = max(qs, key=lambda x: (x["ann"], -x["days"], x["code"])) if qs \
            else min(others, key=lambda x: (x["exp"], x["code"]))
        far_map[d] = far["code"]
        gap_map[d] = (near["fut"] - far["fut"]) / spot[d] * 100.0

    seq = [gap_map.get(d) for d in dates]
    q_map = {}
    for i, d in enumerate(dates):
        v = seq[i]
        if v is None:
            continue
        hist = [x for x in seq[max(0, i - win + 1): i + 1] if x is not None]
        q_map[d] = sum(1 for x in hist if x <= v) / len(hist)
    return near_map, far_map, gap_map, q_map


def pick_term_slope(fut, spot, meta, d, dd, cur_code=None,
                    slope_thresh=SLOPE_THRESH,
                    quarter_lo=QUARTER_LO, quarter_hi=QUARTER_HI):
    """期限结构斜率二选一（零历史窗口、零未来函数）：
    在排除当前持仓 cur_code 后的可开仓候选中，对比下月合约与季月合约（60~130 天年化贴水最高者）：
    若 季月年化贴水 - 下月年化贴水 >= slope_thresh，则选季月，否则选下月。
    """
    c = candidates(fut, spot, meta, d, dd)
    others = [x for x in c if x["code"] != cur_code] if cur_code else c
    if not others:
        return None
    nn = min(others, key=lambda x: (x["exp"], x["code"]))
    qs = [x for x in others if quarter_lo <= x["days"] <= quarter_hi]
    far = max(qs, key=lambda x: (x["ann"], -x["days"], x["code"])) if qs else nn
    slope = far["ann"] - nn["ann"]
    is_far = (far["code"] != nn["code"] and slope >= slope_thresh)
    return {
        "pick": far["code"] if is_far else nn["code"],
        "side": "far" if is_far else "near",
        "near": nn["code"],
        "far": far["code"],
        "near_ann": nn["ann"],
        "far_ann": far["ann"],
        "slope": slope,
    }


def simulate_roll(fut, meta, dates, near_map=None, far_map=None, q_map=None, mult=200.0,
                  hi=HI, fee_rate=FEE_RATE, mode="term_slope",
                  spot=None, early_days=EARLY_DAYS, slope_thresh=SLOPE_THRESH):
    """物理同步换月回测引擎（零未来函数、零换月空窗）。

    支持模式：
    - mode="term_slope"（默认最佳实践）：距到期 <= early_days 个自然日收盘同步换月，
      直接对比候选下月与季月合约当日年化贴水率，季月年化 - 下月年化 >= slope_thresh 选季月，否则选下月。
    - mode="spread_timing" / "near"（兼容旧模式）：沿用 near_map/far_map/q_map 到期日换月。
    返回 dict：{daily_pnl, cum_fee, rolls, holdings}。
    """
    n = len(dates)
    daily_pnl = [0.0] * n
    cum_fee = [0.0] * n
    rolls = []
    holdings_eod = {}

    cum = 0.0
    fee_total = 0.0
    pos = None
    cur_exp = None
    prev_close = None

    roll_lead = early_days if mode == "term_slope" else 0

    def _pick(d, dd, cur_code):
        if mode == "term_slope":
            res = pick_term_slope(fut, spot, meta, d, dd, cur_code=cur_code,
                                  slope_thresh=slope_thresh)
            if not res:
                return None, "near", {}
            return res["pick"], res["side"], {
                "near_ann": round(res["near_ann"], 2),
                "far_ann": round(res["far_ann"], 2),
                "slope": round(res["slope"], 2),
            }
        if mode == "near":
            return (near_map or {}).get(d), "near", {}
        q = (q_map or {}).get(d)
        is_far = (q is not None and q >= hi)
        pick = (far_map or {}).get(d) if is_far else (near_map or {}).get(d)
        return pick, ("far" if is_far else "near"), {}

    for i, d in enumerate(dates):
        dd = datetime.date.fromisoformat(d)
        if pos is None:
            pick, _, _ = _pick(d, dd, None)
            px = _close_of(fut.get(pick, {}).get(d)) if pick else None
            if pick and px is not None:
                pos, cur_exp, prev_close = pick, meta[pick], px
                fee_total += px * mult * fee_rate
            daily_pnl[i] = cum
            cum_fee[i] = fee_total
            holdings_eod[d] = pos
            continue

        px_pos = _close_of(fut.get(pos, {}).get(d))
        if px_pos is not None:
            # 1) 当日正常盯市
            cum += (px_pos - prev_close) * mult
            prev_close = px_pos
            # 2) 进入换月窗口（距到期 <= roll_lead 自然日），收盘同步平旧开新
            if (cur_exp - dd).days <= roll_lead:
                nxt, side, extra = _pick(d, dd, pos)
                nxt_px = _close_of(fut.get(nxt, {}).get(d)) if nxt else None
                if nxt and nxt != pos and nxt_px is not None:
                    spread = nxt_px - px_pos
                    ev = {
                        "d": d, "from": pos, "to": nxt, "side": side,
                        "old": px_pos, "new": nxt_px, "spread": spread,
                        "spread_pct": (spread / px_pos * 100.0) if px_pos else 0.0,
                    }
                    ev.update(extra)
                    rolls.append(ev)
                    fee_total += (px_pos + nxt_px) * mult * fee_rate
                    pos, cur_exp, prev_close = nxt, meta[nxt], nxt_px
        else:
            # 兜底：若持仓合约在 d 日无报价（数据缺口/已退市），切至当日候选
            if dd > cur_exp:
                nxt, side, extra = _pick(d, dd, pos)
                nxt_px = _close_of(fut.get(nxt, {}).get(d)) if nxt else None
                if nxt and nxt != pos and nxt_px is not None:
                    spread = nxt_px - prev_close
                    ev = {
                        "d": d, "from": pos, "to": nxt, "side": side,
                        "old": prev_close, "new": nxt_px, "spread": spread,
                        "spread_pct": (spread / prev_close * 100.0) if prev_close else 0.0,
                    }
                    ev.update(extra)
                    rolls.append(ev)
                    fee_total += (prev_close + nxt_px) * mult * fee_rate
                    pos, cur_exp, prev_close = nxt, meta[nxt], nxt_px

        daily_pnl[i] = cum
        cum_fee[i] = fee_total
        holdings_eod[d] = pos

    return {
        "daily_pnl": daily_pnl,
        "cum_fee": cum_fee,
        "rolls": rolls,
        "holdings": holdings_eod,
    }
