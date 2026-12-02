#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
双擎组合（IC 滚期指 + 永久组合）—— 独立派生模块，与偏离监控 / 永久组合口径隔离。

结构（用户 2026-11-28 拍板账户分离，A07 单一信源）：
- 名称：双擎组合（与现有「永康策略」SSOT 区分，不改写该 SSOT）。
- IC 腿：1 手 IC 多头，真实月合约按点差分位择时滚动，非连续主力壳。
- 证券账户：5ETF 永久组合（原生策略档，口径直接复用 permanent_core.compute），
  初始市值 SECURITIES_CNY，完全不参与期货保证金。
- 期货账户：独立现金 FUTURES_CASH_CNY，专用于保证金与逐日盯市结算；
  不与证券账户 ETF 共用同一笔钱。旧「合并担保」口径作废。
- 保证金率 12%（中金所投机口径），合约乘数 200 元/点（IC 合约规格）。
- 组合净值 = 证券账户市值 + 期货账户现金 + IC 累计盯市盈亏 − 手续费，
  以总初始资金（两账户之和）归一化；两条单独线按初始资金权重加权即双擎线。

数据源（线上 Python 直连，已实测）：
- IC 真实月合约日线：新浪 InnerFuturesNewService.getDailyKLine（JSONP）。
- 现货 000905 日线：新浪 CN_MarketDataService.getKLineData。
- 永久组合净值：复用 permanent_core（东财 lsjz，本应用同一事实源）。

风控口径（页面如实标注，不粉饰）：
- 期货现金路径约束：C_f ≥ max(当日保证金 − 当日累计净盈亏)。
  回测派生 12% 下最低 172471 元（2019-08-09）；15% / 18% 提保压力为
  199543 / 226615 元；取 254291 元留缓冲。均由 audit_dual 独立复算，不写死判定。
- 起点组合杠杆 = 名义 / 总初始 ≈ 1.94 倍；期货账户杠杆 = 名义 / 期货现金 ≈ 3.87 倍。
- IC 亏损只吃期货账户现金，证券账户回撤独立；两者合计仍是双擎回撤。
- 不做强平模拟、不做保证金追缴模拟；页面明示这是不可交易的策略推演。

断网 / 数据不完整 / 缺月合约 -> fail-closed 返回 None，绝不拿残缺序列冒充完整回测。
"""
import datetime
import json
import os
import re
import statistics
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

BASE = os.path.dirname(os.path.abspath(__file__))
CACHE_FILE = os.path.join(BASE, ".ic_nav_cache.json")
BARS_CACHE_FILE = os.path.join(BASE, ".ic_bars_cache.json")
DIVIDEND_YIELD = 0.018  # 中证500 年化股息率假设（可配置）；风险中性贴水剥离用，页面显式标注为假设值
RISK_FREE = 0.02        # 无风险利率假设，与 RF 一致
ROLL_WINDOW = 5         # 换月窗口期：到期前 N 个自然日，标注为非常态贴水信号

FUT_URL = ("https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20_x="
           "/InnerFuturesNewService.getDailyKLine?symbol={code}")
IDX_URL = ("https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData"
           "?symbol=sh000905&scale=240&datalen=1800")
HEADERS = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)",
           "Referer": "https://finance.sina.com.cn/"}

MULT = 200.0        # IC 合约乘数：200 元/点
MARGIN_RATE = 0.12  # 中金所投机保证金率

# 账户分离口径（用户 2026-11-28 拍板"按账户分离方案来做"）。
# 期货账户：现金专户，只用来缴保证金并承受逐日盯市，不与证券账户 ETF 共用。
#   路径最低现金由回测派生，audit_dual 独立复算：
#     12% 保证金 = 172471 元（2019-08-09）；15% = 199543；18% = 226615。
#   取 254291 元，覆盖 18% 提保压力后仍有余量。
# 证券账户：沿用原永久组合 5ETF 规模 254291 元，不改 permanent_core 任何口径。
# 总初始资金 = 期货现金 + 证券账户；双擎净值用总初始资金归一化。
FUTURES_CASH_CNY = 254291.0
SECURITIES_CNY = 254291.0
TOTAL_INIT_CNY = FUTURES_CASH_CNY + SECURITIES_CNY
SEC_W = SECURITIES_CNY / TOTAL_INIT_CNY
FUT_W = FUTURES_CASH_CNY / TOTAL_INIT_CNY
# 旧键名保留为期货现金别名，避免外部调用断裂；语义不再是"合并担保"。
GUARANTEE_CNY = FUTURES_CASH_CNY
RF = 0.02           # 夏普无风险利率，与 permanent_core 一致

_CACHE = {"ts": 0.0, "series": None}
_TTL = 1800


def _http(url, retries=3, pause=0.15):
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.read().decode("utf-8", "replace")
        except Exception:
            if i < retries - 1:
                time.sleep(pause * (i + 1))
    return None


def third_friday(y, m):
    """合约到期日 = 当月第三个周五。"""
    d = datetime.date(y, m, 1)
    d += datetime.timedelta(days=(4 - d.weekday()) % 7)
    return d + datetime.timedelta(days=14)


def _contracts(from_ym, to_ym):
    """生成 [from_ym, to_ym] 的当月合约代码列表，(y,m) 元组。"""
    out = []
    y, m = from_ym
    while (y, m) <= to_ym:
        out.append(("IC{}{:02d}".format(y % 100, m), y, m))
        m += 1
        if m == 13:
            y, m = y + 1, 1
    return out


def _parse_contract_rows(raw):
    """解析新浪合约 JSONP，返回 {date: {o,h,l,c,v,p}}。字段来自接口原始值，不派生。"""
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
                rec[k] = close  # 缺 OHLC 时以收盘价兜底，不造假区间
        for k in ("v", "p"):
            try:
                rec[k] = float(r[k])
            except (TypeError, ValueError, KeyError):
                rec[k] = 0.0
        out[d] = rec
    return out or None


def _fetch_contract(code, full=False):
    raw = _http(FUT_URL.format(code=code))
    if not raw:
        return None
    parsed = _parse_contract_rows(raw)
    if not parsed:
        return None
    if full:
        return parsed
    return {d: rec["c"] for d, rec in parsed.items()}


def _fetch_spot():
    raw = _http(IDX_URL)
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


def _load_cache():
    try:
        with open(CACHE_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict) and isinstance(d.get("fut"), dict) and d["fut"]:
            return d
    except Exception:
        pass
    return None


def _save_cache(fut, spot):
    try:
        tmp = CACHE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"fut": fut, "spot": spot}, f, ensure_ascii=False)
        os.replace(tmp, CACHE_FILE)
    except Exception:
        pass


def _strip_unclosed(series):
    """剔除未收盘占位日：最后一条若与前一条 OHLC 全字段复制，视为占位。

    新浪在午间休市会把当日行复制前一日价，直接取会用假价造信号。这里用
    「最后两行收盘完全相同且日期相邻」的保守判据剔除末点（只对末点生效，
    不误伤真实横盘）。
    """
    if len(series) < 2:
        return series
    a, b = series[-2], series[-1]
    da = datetime.date.fromisoformat(a["d"])
    db = datetime.date.fromisoformat(b["d"])
    if (db - da).days == 1 and a["c"] == b["c"] and a.get("o") == b.get("o") \
            and a.get("h") == b.get("h") and a.get("l") == b.get("l"):
        return series[:-1]
    return series


def _fetch_all():
    """抓全部真实月合约 + 现货；先读磁盘缓存，再增量最近 3 个月。"""
    cached = _load_cache()
    today = datetime.date.today()
    # 起点 2019-07：当月合约与现货共同可见的最早完整窗口（数据派生下界）。
    contracts = _contracts((2019, 7), (today.year, today.month + 1 if today.month < 12 else 12))
    codes = [c[0] for c in contracts]

    if cached:
        fut = {c: dict(v) for c, v in cached.get("fut", {}).items() if isinstance(v, dict)}
        # 增量：最近 3 个月合约重抓（含当月，保证最新收盘日进入回测）
        recent = codes[-3:]
        try:
            with ThreadPoolExecutor(max_workers=3) as ex:
                vals = list(ex.map(_fetch_contract, recent))
            if any(v is None for v in vals):
                raise RuntimeError("增量合约抓取失败")
            for code, v in zip(recent, vals):
                fut[code] = v
            spot_old = cached.get("spot") or {}
            spot_new = _fetch_spot()
            if not spot_new:
                raise RuntimeError("现货抓取失败")
            spot = dict(spot_old)
            spot.update(spot_new)
        except Exception:
            fut = cached.get("fut", {})   # 增量失败退回缓存，end 日如实呈现
            spot = cached.get("spot", {})
    else:
        try:
            with ThreadPoolExecutor(max_workers=6) as ex:
                vals = list(ex.map(_fetch_contract, codes))
        except Exception:
            return None
        if any(v is None for v in vals):
            return None
        fut = dict(zip(codes, vals))
        spot = _fetch_spot()
        if not spot:
            return None

    missing = [c for c in codes if not fut.get(c)]
    if missing:
        return None  # 缺任何一个月合约 -> 滚动链断裂 -> fail-closed
    if not spot:
        return None
    _save_cache(fut, spot)
    return {"fut": fut, "spot": spot, "contracts": contracts}


def _stats(values, dates):
    peak = values[0]
    mdd = 0.0
    for v in values:
        if v > peak:
            peak = v
        dd = (v / peak - 1) * 100.0
        if dd < mdd:
            mdd = dd
    y0, m0, d0 = map(int, dates[0].split("-"))
    y1, m1, d1 = map(int, dates[-1].split("-"))
    days = (datetime.date(y1, m1, d1) - datetime.date(y0, m0, d0)).days
    ann = ((values[-1] / values[0]) ** (365.0 / days) - 1) * 100.0 if days > 0 else 0.0
    rets = [values[i] / values[i - 1] - 1.0 for i in range(1, len(values))]
    sd = statistics.pstdev(rets) if len(rets) > 1 else 0.0
    sharpe = (statistics.mean(rets) * 252.0 - RF) / (sd * (252.0 ** 0.5)) if sd > 0 else 0.0
    vol = sd * (252.0 ** 0.5) * 100.0
    return {"ret": (values[-1] / values[0] - 1) * 100.0, "ann": ann,
            "mdd": mdd, "sharpe": sharpe, "vol": vol}


def _basis_rows(dates, fut_map, spot, contracts):
    """每个交易日的当月合约、基差、年化贴水率（自算，不依赖接口派生字段）。"""
    # 每月合约到期日
    expiry = {code: third_friday(y, m) for code, y, m in contracts}
    rows = []
    for d in dates:
        dd = datetime.date.fromisoformat(d)
        if d not in spot:  # 现货起始晚于永久组合（2019-06），无现货日不产基差
            continue
        cands = [(expiry[c], c) for c, y, m in contracts if d in fut_map.get(c, {}) and expiry[c] >= dd]
        if not cands:
            continue
        exp, code = min(cands)
        fp = fut_map[code][d]
        sp = spot[d]
        days_left = max((exp - dd).days, 1)
        basis = sp - fp  # 正=贴水（期货低于现货）
        ann_disc = (basis / sp) * (365.0 / days_left) * 100.0
        rows.append({"d": d, "code": code, "exp": exp.isoformat(),
                     "fut": fp, "spot": sp, "basis": basis,
                     "basis_pct": basis / sp * 100.0, "ann_disc": ann_disc,
                     "days_left": days_left})
    return rows


def compute(perm_series=None, force=False):
    """返回双擎组合回测结果；失败返回 None。perm_series 复用 permanent_core.compute()。"""
    now = time.time()
    if not force and _CACHE["series"] and now - _CACHE["ts"] < _TTL:
        return _CACHE["series"]

    data = _fetch_all()
    if not data:
        return None
    if perm_series is None:
        try:
            import permanent_core
            perm_series = permanent_core.compute()
        except Exception:
            return None
    if not perm_series or not perm_series.get("dates"):
        return None

    fut_map = data["fut"]
    spot = data["spot"]
    # 共同交易日：现货、永久组合净值、且已有当月合约报价
    basis_rows = _basis_rows(perm_series["dates"], fut_map, spot, data["contracts"])
    if len(basis_rows) < 20:
        return None
    dates = [r["d"] for r in basis_rows]
    perm_vals = perm_series["values"]
    pmap = dict(zip(perm_series["dates"], perm_vals))
    perm_vals = [pmap[d] for d in dates]  # 按 IC 交易日对齐
    perm_start = perm_vals[0]

    # 名义敞口按起点实际点数派生；两个账户初始资金均为固定参数，不随行情重算。
    ic0 = basis_rows[0]["fut"]
    notional0 = ic0 * MULT           # 1 手 IC 总资金 = 名义敞口（元）
    margin0 = notional0 * MARGIN_RATE
    futures_cash0 = FUTURES_CASH_CNY
    securities0 = SECURITIES_CNY
    total0 = TOTAL_INIT_CNY

    # ---- 最优滚期方案接入（用户 2026-11-27 拍板：spread_w500_h60 + 万0.24） ----
    # 单一实现：持仓决策调用 spread_timing_core，计费调用 fee_core，不在此重写择时逻辑。
    # 失败 fail-closed：任一模块不可用或数据源不一致则整体返回 None，不静默退回基线。
    try:
        import roll_core
        import spread_timing_core as stc
        import fee_core as fc
        # 必须同源：复现 roll_core 的日期骨架，与 ic_core 逐日一致（已验证差 0.0）。
        meta = roll_core._meta(fut_map)
        all_days = set(c for code in fut_map for c in fut_map[code])
        rc_dates = [d for d in perm_series["dates"]
                    if d in spot and d in all_days
                    and roll_core._candidates(fut_map, spot, meta, d,
                                              datetime.date.fromisoformat(d))]
        if dates != rc_dates:
            return None
        near_map, far_map, gap_map, q_map = stc._gap_signals(
            fut_map, spot, meta, dates, 500)
        holdings = stc._holdings(fut_map, spot, meta, dates,
                                 near_map, far_map, q_map, 0.60)[0]
        daily_ic, rolls, ic_cum = roll_core._backtest(fut_map, holdings, dates)
        _, cum_fee = fc._fee_events(fut_map, holdings, dates, fc.FEE_RATE)
    except Exception:
        return None

    # 展期事件字段与 render_block / _chart_payload 保持兼容。
    # 旧价/新价取换仓日实际报价，价差单列；年化按当日剩余期限折算。
    roll_events = []
    for r in rolls:
        d = r["d"]                       # 旧合约最后交易日
        old_px = fut_map.get(r["from"], {}).get(d)
        new_px = fut_map.get(r["to"], {}).get(d)
        if old_px is None or new_px is None:
            continue
        spread_pct = r["spread_pct"]
        days_left = 30                   # 保守默认；下方用真实到期日覆盖
        exp = meta.get(r["to"])
        if exp:
            days_left = max((exp - datetime.date.fromisoformat(d)).days, 1)
        spread_ann = -spread_pct * (365.0 / days_left)
        roll_events.append({"d": d, "from": r["from"], "to": r["to"],
                            "old": old_px, "new": new_px,
                            "spread": r["spread"], "spread_pct": spread_pct,
                            "spread_ann": spread_ann})

    # 账户分离：证券账户只买 ETF；期货账户只放现金并承受盯市盈亏。
    # 双擎 = 两账户资产之和，按总初始资金归一化；首日建仓费体现在期货现金里。
    securities_acct, futures_cash, account = [], [], []
    notional_t, net_t = [], []
    for i, pv in enumerate(perm_vals):
        sec = securities0 * (pv / perm_start)
        net = daily_ic[i] - cum_fee[i]
        fcash = futures_cash0 + net
        securities_acct.append(sec)
        futures_cash.append(fcash)
        account.append(sec + fcash)
        notional_t.append(fut_map[holdings[dates[i]]][dates[i]] * MULT)
        net_t.append(net)
    base = total0
    values = [a / base * 100.0 for a in account]
    perm_only = [pv / perm_start * 100.0 for pv in perm_vals]
    ic_only = [(futures_cash0 + net_t[i]) / futures_cash0 * 100.0
               for i in range(len(dates))]

    # 期货账户路径约束与提保压力，全部从逐日序列派生，不写死判定值。
    def _cash_req(rate):
        return [notional_t[i] * rate - net_t[i] for i in range(len(dates))]

    cash_min12 = max(_cash_req(MARGIN_RATE))
    cash_min15 = max(_cash_req(0.15))
    cash_min18 = max(_cash_req(0.18))
    margin_max = max(notional_t) * MARGIN_RATE
    coverage = [futures_cash[i] / (notional_t[i] * MARGIN_RATE)
                for i in range(len(dates)) if notional_t[i] > 0]
    cover_min = min(coverage) if coverage else 0.0

    st = _stats(values, dates)
    st_perm = _stats(perm_only, dates)
    st_ic = _stats(ic_only, dates)
    # 杠杆与风控快照：组合口径与期货账户口径分开列示。
    lev0 = notional0 / total0                 # 组合口径（健康检查沿用此键）
    fut_lev0 = notional0 / futures_cash0      # 期货账户口径
    last_code = holdings[dates[-1]]
    notional_last = fut_map[last_code][dates[-1]] * MULT
    fut_lev_last = notional_last / futures_cash[-1]
    port_lev_last = notional_last / account[-1]
    margin_last = notional_last * MARGIN_RATE
    cover_last = futures_cash[-1] / margin_last if margin_last else 0.0

    events = []
    for e in roll_events:
        events.append(dict(e))
    sp = [e["spread_pct"] for e in events]
    spread_mean = sum(sp) / len(sp) if sp else 0.0
    spread_neg_ratio = sum(1 for x in sp if x < 0) / len(sp) if sp else 0.0

    series = {
        "name": "双擎组合", "dates": dates, "values": values,
        "perm": perm_only, "ic": ic_only, "basis": basis_rows,
        "start": dates[0], "end": dates[-1], "points": len(dates),
        "ret": st["ret"], "ann": st["ann"], "mdd": st["mdd"],
        "sharpe": st["sharpe"], "vol": st["vol"],
        "perm_ret": st_perm["ret"], "perm_ann": st_perm["ann"],
        "perm_mdd": st_perm["mdd"], "perm_sharpe": st_perm["sharpe"],
        "ic_ret": st_ic["ret"], "ic_mdd": st_ic["mdd"],
        "ic_pnl": ic_cum, "ic_pnl_pct": ic_cum / futures_cash0 * 100.0,
        "ic_net_pnl": ic_cum - (cum_fee[-1] if cum_fee else 0.0),
        "ic_net_pct": (ic_cum - (cum_fee[-1] if cum_fee else 0.0))
                      / futures_cash0 * 100.0,
        "fee_total": cum_fee[-1] if cum_fee else 0.0,
        "strategy": "spread_w500_h60", "fee_rate": 0.000024,
        "securities0": securities0, "futures_cash0": futures_cash0,
        "total0": total0, "sec_w": SEC_W, "fut_w": FUT_W,
        "sec_final": securities_acct[-1], "fut_cash_final": futures_cash[-1],
        "guarantee0": futures_cash0,  # 旧键别名：仅指期货现金，不再是合并担保
        "margin0": margin0, "notional0": notional0,
        "lev0": lev0, "fut_lev0": fut_lev0,
        "lev_last": fut_lev_last, "fut_lev_last": fut_lev_last,
        "port_lev_last": port_lev_last,
        "cover_last": cover_last, "cover_min": cover_min,
        "cash_min12": cash_min12, "cash_min15": cash_min15,
        "cash_min18": cash_min18, "margin_max": margin_max,
        "margin_rate": MARGIN_RATE * 100.0, "mult": MULT,
        "guar_mode": "账户分离(期货现金+证券永久)",
        "events": events, "n_rolls": len(events),
        "spread_mean": spread_mean, "spread_neg_ratio": spread_neg_ratio,
        "rf": RF * 100.0,
    }
    _CACHE["ts"] = now
    _CACHE["series"] = series
    return series


if __name__ == "__main__":
    s = compute()
    if not s:
        print("FAIL: compute returned None")
        raise SystemExit(1)
    print("双擎组合 {} -> {}  points={}".format(s["start"], s["end"], s["points"]))
    print("收益 {:.2f}% 年化 {:.2f}% 回撤 {:.2f}% 夏普 {:.2f}".format(
        s["ret"], s["ann"], s["mdd"], s["sharpe"]))
    print("证券账户 {:.0f}元  期货现金 {:.0f}元  总初始 {:.0f}元".format(
        s["securities0"], s["futures_cash0"], s["total0"]))
    print("纯永久 {:.2f}%   IC 单独 {:.2f}%   IC 盈亏 {:.0f}元".format(
        s["perm_ret"], s["ic_ret"], s["ic_pnl"]))
    print("组合杠杆 {:.2f}  期货杠杆 {:.2f}->{:.2f}  最低覆盖 {:.2f}".format(
        s["lev0"], s["fut_lev0"], s["fut_lev_last"], s["cover_min"]))
    print("路径最低现金 12% {:.0f} / 15% {:.0f} / 18% {:.0f}".format(
        s["cash_min12"], s["cash_min15"], s["cash_min18"]))
    print("展期 {} 次".format(s["n_rolls"]))


def _chart_payload(series):
    """输出前端单一绘制引擎所需 JSON：三条净值线 + 展期事件。

    账户分离后两条单独线都从 100 起：
      永久线 = 证券账户市值 / 证券账户初始 × 100；
      IC 线 = (期货现金 + 累计净盈亏) / 期货初始现金 × 100；
      双擎线 = 证券权重 × 永久线 + 期货权重 × IC 线。
    不再需要旧口径的「−100」补基线，避免混淆。
    """
    dates = series["dates"]
    idx = {d: i for i, d in enumerate(dates)}
    basis_by_d = {r["d"]: r for r in series["basis"]}
    events = []
    for e in series["events"]:
        if e["d"] not in idx:
            continue
        b = basis_by_d.get(e["d"], {})
        events.append({
            "i": idx[e["d"]], "d": e["d"], "from": e["from"], "to": e["to"],
            "old": round(e["old"], 2), "new": round(e["new"], 2),
            "spread": round(e["spread"], 2), "spread_pct": round(e["spread_pct"], 3),
            "spread_ann": round(e["spread_ann"], 2),
            "fut": round(b.get("fut", 0), 2), "spot": round(b.get("spot", 0), 2),
            "basis": round(b.get("basis", 0), 2), "ann_disc": round(b.get("ann_disc", 0), 2),
        })
    dual_v = [round(x, 3) for x in series["values"]]
    perm_v = [round(x, 3) for x in series["perm"]]
    ic_v = [round(x, 3) for x in series["ic"]]
    payload = {
        "d": dates,
        "lines": [
            {"key": "dual", "label": "双擎组合", "color": "var(--dq-dual)",
             "width": 2.2, "v": dual_v, "ev": events},
            {"key": "perm", "label": "永久组合（证券账户）", "color": "var(--dq-perm)",
             "width": 1.6, "v": perm_v, "ev": []},
            {"key": "ic", "label": "滚 IC 腿（期货账户）", "color": "var(--dq-ic)",
             "width": 1.8, "v": ic_v, "ev": []},
        ],
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


DUAL_CHART_JS = r"""
(function () {
  var dataEl = document.getElementById('dqData');
  if (!dataEl || !window.CanvasRenderingContext2D) return;
  var D;
  try { D = JSON.parse(dataEl.textContent); } catch (e) { return; }
  var dates = D.d, lines = D.lines, n = dates.length;
  if (!n) return;
  lines.forEach(function (L) { L.on = true; });
  function visibleLines() {
    return lines.filter(function (L) { return L.on !== false; });
  }

  var main = document.getElementById('dqCanvas');
  var tip = document.getElementById('dqTip');
  var snap = document.getElementById('dqSnap');
  var fs = document.getElementById('dqFs');
  var fsCanvas = document.getElementById('dqFsCanvas');
  var fsTip = document.getElementById('dqFsTip');
  var fsSnap = document.getElementById('dqFsSnap');
  if (!main) return;

  // 取 CSS 变量实际色值。两处历史坑（2026-11-29 三线全灰根因）：
  //   1) payload.color 是 "var(--dq-dual)" 包装串，getPropertyValue 只认裸属性名，
  //      传包装串会返回空串 → strokeStyle 沿用上次网格灰色；
  //   2) --dq-* 定义在 .dq-panel 元素上，不在 :root，从 documentElement 读不到。
  // 故：先剥离 var(...) 包装，再从 panel 元素读取（panel 同时继承 :root 变量）。
  var cssHost = (main && main.closest) ? main.closest('.dq-panel') : null;
  if (!cssHost) cssHost = document.documentElement;
  function cv(name) {
    var key = String(name || '').trim();
    var wrapped = key.match(/^var\(\s*(--[A-Za-z0-9_-]+)\s*\)$/);
    if (wrapped) key = wrapped[1];
    if (!key) return '';
    return getComputedStyle(cssHost).getPropertyValue(key).trim();
  }
  function niceStep(range, target) {
    if (!(range > 0)) return 1;
    var raw = range / target;
    var mag = Math.pow(10, Math.floor(Math.log(raw) / Math.LN10));
    var norm = raw / mag;
    var s = norm <= 1 ? 1 : norm <= 2 ? 2 : norm <= 2.5 ? 2.5 : norm <= 5 ? 5 : 10;
    return s * mag;
  }
  function fmt(x, d) { return (x >= 0 ? '+' : '') + x.toFixed(d); }

  var view = { a: 0, b: n - 1 };
  var MINSPAN = Math.min(15, n - 1);
  var hover = -1;
  var pinnedIdx = -1;
  var selected = null;
  function activeIdx() { return hover >= 0 ? hover : pinnedIdx; }

  function clampView() {
    var span = view.b - view.a;
    if (span < MINSPAN) { var m = (view.a + view.b) / 2; span = MINSPAN;
      view.a = m - span / 2; view.b = m + span / 2; }
    if (view.a < 0) { view.a = 0; view.b = span; }
    if (view.b > n - 1) { view.b = n - 1; view.a = n - 1 - span; }
    view.a = Math.max(0, view.a); view.b = Math.min(n - 1, view.b);
  }
  function zoomAt(frac, factor) {
    var a = view.a, b = view.b, span = b - a;
    var m = a + span * frac;
    var ns = Math.max(MINSPAN, Math.min(n - 1, span * factor));
    view.a = m - ns * frac; view.b = view.a + ns;
    clampView(); redraw();
  }
  function panBy(dIndex) {
    var span = view.b - view.a;
    view.a += dIndex; view.b = view.a + span;
    clampView(); redraw();
  }
  function resetView() { view.a = 0; view.b = n - 1; hover = -1; pinnedIdx = -1;
    selected = null; hideSnaps(); redraw(); }

  function draw(canvas, tipEl, hoverIdx) {
    var w = canvas.clientWidth, h = canvas.clientHeight;
    if (!w || !h) return null;
    var dpr = window.devicePixelRatio || 1;
    var bw = Math.round(w * dpr), bh = Math.round(h * dpr);
    if (canvas.width !== bw || canvas.height !== bh) {
      canvas.width = bw; canvas.height = bh;
    }
    var ctx = canvas.getContext('2d');
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);

    var padL = w < 420 ? 44 : 56, padR = 12, padT = 12, padB = 26;
    var pw = w - padL - padR, ph = h - padT - padB;
    var i0 = Math.max(0, Math.floor(view.a)), i1 = Math.min(n - 1, Math.ceil(view.b));
    var shown = visibleLines();
    var lo = Infinity, hi = -Infinity;
    shown.forEach(function (L) {
      for (var i = i0; i <= i1; i++) { var v = L.v[i]; if (v < lo) lo = v; if (v > hi) hi = v; }
    });
    if (!isFinite(lo) || !isFinite(hi)) { lo = 80; hi = 220; }
    var step = niceStep(hi - lo, 5);
    var yMin = Math.floor(lo / step) * step, yMax = Math.ceil(hi / step) * step;
    if (yMax - yMin < step) yMax = yMin + step;
    var X = function (i) { return padL + pw * (i - view.a) / (view.b - view.a); };
    var Y = function (v) { return padT + ph * (1 - (v - yMin) / (yMax - yMin)); };

    ctx.font = '10px -apple-system,system-ui,sans-serif';
    ctx.lineWidth = 1;
    for (var v = yMin; v <= yMax + step * 0.001; v += step) {
      var gy = Y(v);
      ctx.strokeStyle = cv('--line') || '#eee';
      ctx.beginPath(); ctx.moveTo(padL, gy + 0.5); ctx.lineTo(w - padR, gy + 0.5); ctx.stroke();
      ctx.fillStyle = cv('--faint2') || '#aaa';
      ctx.textAlign = 'left'; ctx.textBaseline = 'bottom';
      ctx.fillText((v - 100 >= 0 ? '+' : '') + (v - 100).toFixed(0) + '%', padL + 3, gy - 2);
    }
    var spanDays = view.b - view.a;
    var byMonth = spanDays < 90;
    ctx.textAlign = 'center'; ctx.textBaseline = 'top';
    var lastTick = '', yrStep = (w < 420 ? 2 : 1), seen = 0;
    for (var i = i0; i <= i1; i++) {
      var d = dates[i];
      var key = byMonth ? d.slice(0, 7) : d.slice(0, 4);
      var boundary = byMonth ? (d.slice(8, 10) === '01' || i === i0) : (d.slice(5, 7) === '01' || i === i0);
      if (key !== lastTick) {
        lastTick = key;
        if (!byMonth || boundary) {
          var show = byMonth || (seen++ % yrStep === 0);
          if (show) {
            var gx = X(i);
            ctx.fillStyle = cv('--faint2') || '#aaa';
            ctx.textAlign = i === i0 ? 'left' : (i === i1 ? 'right' : 'center');
            ctx.fillText(byMonth ? key.slice(2).replace('-', '/') : key, gx, h - padB + 6);
            ctx.textAlign = 'center';
            ctx.strokeStyle = cv('--line') || '#eee';
            ctx.beginPath(); ctx.moveTo(gx + 0.5, padT); ctx.lineTo(gx + 0.5, padT + ph); ctx.stroke();
          }
        }
      }
    }
    shown.forEach(function (L) {
      ctx.beginPath();
      for (var i = i0; i <= i1; i++) {
        var px = X(i), py = Y(L.v[i]);
        if (i === i0) ctx.moveTo(px, py); else ctx.lineTo(px, py);
      }
      ctx.strokeStyle = cv(L.color); ctx.lineWidth = L.width;
      ctx.setLineDash(L.key === 'perm' ? [4, 3] : []); ctx.stroke(); ctx.setLineDash([]);
      var dotR = L.key === 'dual' ? 5 : 3.5;
      dotR = Math.min(dotR + (MINSPAN / (view.b - view.a) - 1) * 3, L.key === 'dual' ? 9 : 7);
      L.ev.forEach(function (e) {
        if (e.i < i0 || e.i > i1) return;
        var isSel = selected && selected.ev === e;
        ctx.beginPath(); ctx.arc(X(e.i), Y(L.v[e.i]), isSel ? dotR + 2 : dotR, 0, Math.PI * 2);
        ctx.fillStyle = cv(L.color); ctx.fill();
        ctx.strokeStyle = cv('--card') || '#fff'; ctx.lineWidth = isSel ? 2.4 : 1.8; ctx.stroke();
      });
    });

    var geom = { padL: padL, pw: pw, padT: padT, ph: ph };
    if (hoverIdx >= i0 && hoverIdx <= i1) {
      var hx = X(hoverIdx);
      ctx.strokeStyle = cv('--faint4') || '#888'; ctx.lineWidth = 1;
      ctx.setLineDash([3, 3]);
      ctx.beginPath(); ctx.moveTo(hx, padT); ctx.lineTo(hx, padT + ph); ctx.stroke();
      ctx.setLineDash([]);
      shown.forEach(function (L) {
        ctx.beginPath(); ctx.arc(hx, Y(L.v[hoverIdx]), 3, 0, Math.PI * 2);
        ctx.fillStyle = cv(L.color); ctx.fill();
        ctx.strokeStyle = cv('--card') || '#fff'; ctx.lineWidth = 1.5; ctx.stroke();
      });
      if (tipEl) {
        var rows = ['<div class="pf-tip-d">' + dates[hoverIdx] + '</div>'];
        shown.forEach(function (L) {
          var r = L.v[hoverIdx] - 100;
          var evTag = L.ev.some(function (e) { return e.i === hoverIdx; }) ? ' <b>展期</b>' : '';
          rows.push('<div><i style="background:' + cv(L.color) + '"></i>' +
                    L.label + '<em>' + fmt(r, 1) + '%</em>' + evTag + '</div>');
        });
        tipEl.innerHTML = rows.join('');
        tipEl.style.display = 'block';
        var tw = tipEl.offsetWidth || 150;
        var left = hx + 12;
        if (left + tw > w - 4) left = hx - tw - 12;
        tipEl.style.left = Math.max(4, left) + 'px';
        tipEl.style.top = Math.max(4, padT + 4) + 'px';
      }
    } else if (tipEl) {
      tipEl.style.display = 'none';
    }
    return geom;
  }

  var gMain = null, gFs = null;
  function redraw() {
    var ai = activeIdx();
    gMain = draw(main, tip, ai);
    if (fs && !fs.hidden) gFs = draw(fsCanvas, fsTip, ai);
  }
  function localXY(e, canvas) {
    var r = canvas.getBoundingClientRect();
    return { x: e.clientX - r.left, y: e.clientY - r.top, r: r };
  }
  function idxFromPx(px, geom) {
    return Math.round(view.a + (px - geom.padL) / geom.pw * (view.b - view.a));
  }
  function hitEvent(px, py, canvas, geom) {
    if (!geom) return null;
    var best = null, bestD = 18 * 18;
    visibleLines().forEach(function (L) {
      L.ev.forEach(function (e) {
        if (e.i < view.a || e.i > view.b) return;
        var hx = geom.padL + geom.pw * (e.i - view.a) / (view.b - view.a);
        var i0 = Math.max(0, Math.floor(view.a)), i1 = Math.min(n - 1, Math.ceil(view.b));
        var lo = Infinity, hi = -Infinity;
        for (var i = i0; i <= i1; i++) { var v = L.v[i]; if (v < lo) lo = v; if (v > hi) hi = v; }
        var step = niceStep(hi - lo, 5);
        var yMin = Math.floor(lo / step) * step, yMax = Math.ceil(hi / step) * step;
        if (yMax - yMin < step) yMax = yMin + step;
        var hy = geom.padT + geom.ph * (1 - (L.v[e.i] - yMin) / (yMax - yMin));
        var dd = (px - hx) * (px - hx) + (py - hy) * (py - hy);
        if (dd < bestD) { bestD = dd; best = { line: L, ev: e, x: hx, y: hy }; }
      });
    });
    return best;
  }
  function showSnap(hit, snapEl, canvas) {
    if (!snapEl || !hit) return;
    var e = hit.ev;
    var ref = lines.filter(function (L) { return L.key === 'dual' && L.on !== false; })[0]
              || visibleLines()[0] || lines[0];
    var html = ['<div class="pf-snap-h">' + e.d + ' · 展期 ' + e.from + ' → ' + e.to + '</div>',
                '<div class="pf-snap-sub">' + ref.label + ' ' + fmt(ref.v[e.i] - 100, 1) + '%</div>',
                '<div class="pf-snap-hd"><span>项目</span><span>数值</span><span>说明</span></div>',
                '<div class="pf-snap-row"><span>旧合约收盘</span><span>' + e.old.toFixed(1) +
                  '</span><span>平仓</span></div>',
                '<div class="pf-snap-row"><span>新合约收盘</span><span>' + e.new.toFixed(1) +
                  '</span><span>开仓</span></div>',
                '<div class="pf-snap-row"><span>跨期价差</span><span style="color:' +
                  (e.spread >= 0 ? 'var(--over)' : 'var(--under)') + '">' + fmt(e.spread, 1) +
                  ' 点</span><span>' + fmt(e.spread_pct, 2) + '%</span></div>',
                '<div class="pf-snap-row"><span>年化展期</span><span style="color:' +
                  (e.spread_ann >= 0 ? 'var(--over)' : 'var(--under)') + '">' +
                  fmt(e.spread_ann, 1) + '%</span><span>持有到收敛</span></div>',
                '<div class="pf-snap-row"><span>当日基差</span><span>' + e.basis.toFixed(1) +
                  '</span><span>现货−期货</span></div>',
                '<div class="pf-snap-row"><span>年化贴水</span><span>' + e.ann_disc.toFixed(1) +
                  '%</span><span>剩余到期</span></div>'];
    snapEl.innerHTML = html.join('');
    snapEl.hidden = false;
    var r = canvas.getBoundingClientRect();
    var left = r.left + hit.x + 14, top = r.top + hit.y - 20;
    if (left + 240 > window.innerWidth) left = r.left + hit.x - 248;
    if (top + 230 > window.innerHeight) top = window.innerHeight - 240;
    snapEl.style.left = Math.max(6, left) + 'px';
    snapEl.style.top = Math.max(6, top) + 'px';
  }
  function hideSnaps() {
    if (snap) snap.hidden = true;
    if (fsSnap) fsSnap.hidden = true;
    selected = null;
  }

  function bind(canvas, getGeom, isFs) {
    var snapEl = isFs ? fsSnap : snap;
    var touch = null;
    canvas.addEventListener('mousemove', function (e) {
      if (touch) return;
      hover = idxFromPx(localXY(e, canvas).x, getGeom());
      redraw();
    });
    canvas.addEventListener('mouseleave', function () { hover = -1; redraw(); });
    canvas.addEventListener('click', function (e) {
      if (touch && touch.moved) return;
      var p = localXY(e, canvas);
      var g = getGeom();
      var idx = idxFromPx(p.x, g);
      pinnedIdx = Math.max(0, Math.min(n - 1, idx));
      hover = -1;
      var hit = hitEvent(p.x, p.y, canvas, g);
      if (hit) { selected = { line: hit.line, ev: hit.ev }; showSnap(hit, snapEl, canvas); }
      else { hideSnaps(); }
      if (!isFs && fs && !hit) {
        fs.hidden = false; document.body.style.overflow = 'hidden';
      }
      redraw();
    });
    canvas.addEventListener('dblclick', function (e) {
      e.preventDefault(); resetView(); redraw();
    });
    canvas.addEventListener('wheel', function (e) {
      e.preventDefault();
      var p = localXY(e, canvas), g = getGeom();
      var frac = g ? Math.max(0, Math.min(1, (p.x - g.padL) / g.pw)) : 0.5;
      zoomAt(frac, e.deltaY > 0 ? 1.18 : 1 / 1.18);
    }, { passive: false });
    canvas.addEventListener('touchstart', function (e) {
      if (e.touches.length === 1) {
        touch = { mode: 'pan', x: e.touches[0].clientX, moved: false };
      } else if (e.touches.length === 2) {
        var a = e.touches[0], b = e.touches[1];
        touch = { mode: 'pinch', dist: Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY),
                  mid: (a.clientX + b.clientX) / 2, moved: true };
      }
    }, { passive: true });
    canvas.addEventListener('touchmove', function (e) {
      if (!touch) return;
      e.preventDefault();
      var g = getGeom(); if (!g) return;
      if (touch.mode === 'pinch' && e.touches.length === 2) {
        var a = e.touches[0], b = e.touches[1];
        var dist = Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY);
        var mid = (a.clientX + b.clientX) / 2;
        var r = canvas.getBoundingClientRect();
        var frac = Math.max(0, Math.min(1, (mid - r.left - g.padL) / g.pw));
        if (touch.dist > 0) zoomAt(frac, touch.dist / dist);
        touch.dist = dist; touch.mid = mid;
      } else if (touch.mode === 'pan' && e.touches.length === 1) {
        var dx = e.touches[0].clientX - touch.x;
        if (Math.abs(dx) > 3) touch.moved = true;
        panBy(-dx / g.pw * (view.b - view.a));
        touch.x = e.touches[0].clientX;
      }
    }, { passive: false });
    canvas.addEventListener('touchend', function (e) {
      if (e.touches.length === 0) { setTimeout(function () { touch = null; }, 60); }
      else if (e.touches.length === 1 && touch && touch.mode === 'pinch') {
        touch = { mode: 'pan', x: e.touches[0].clientX, moved: true };
      }
    }, { passive: true });
  }
  bind(main, function () { return gMain; }, false);

  if (fs && fsCanvas) {
    main.style.cursor = 'crosshair';
    fsCanvas.style.cursor = 'crosshair';
    var close = function () { fs.hidden = true; document.body.style.overflow = ''; hideSnaps(); };
    document.getElementById('dqFsClose').addEventListener('click', close);
    document.getElementById('dqFsReset').addEventListener('click', function () { resetView(); });
    fs.addEventListener('click', function (e) { if (e.target === fs) close(); });
    document.addEventListener('keydown', function (e) {
      if (e.key === 'Escape' && !fs.hidden) close();
    });
    bind(fsCanvas, function () { return gFs; }, true);
  }

  var legend = document.getElementById('dqLegend');
  if (legend) {
    Array.prototype.forEach.call(legend.querySelectorAll('button[data-key]'), function (btn) {
      var L = lines.filter(function (x) { return x.key === btn.getAttribute('data-key'); })[0];
      if (!L) return;
      btn.style.setProperty('--sw', cv(L.color));
      btn.addEventListener('click', function () {
        L.on = !L.on;
        btn.classList.toggle('off', !L.on);
        btn.setAttribute('aria-pressed', L.on ? 'true' : 'false');
        redraw();
      });
    });
  }

  window.addEventListener('resize', redraw);
  if (window.MutationObserver) {
    new MutationObserver(redraw).observe(document.documentElement,
      { attributes: true, attributeFilter: ['data-theme'] });
  }
  redraw();
  window.addEventListener('load', redraw);
})();
"""


DUAL_CSS = """
<style>
.dq-panel{--dq-dual:var(--brand);--dq-perm:var(--accent);--dq-ic:#8a63d2;
background:var(--card);border:1px solid var(--line);border-radius:16px;
padding:16px 20px;margin-bottom:18px;box-shadow:var(--shadow)}
html[data-theme="dark"] .dq-panel{--dq-ic:#b795ff}
.dq-head{font-size:13.5px;font-weight:600;margin-bottom:12px;color:var(--ink)}
.dq-head span{font-weight:400;color:var(--muted);font-size:11.5px;margin-left:6px}
.dq-stats{display:flex;gap:24px;flex-wrap:wrap;margin-bottom:8px}
.dq-stats>div{display:flex;flex-direction:column;gap:2px}
.dq-stats span{font-size:11px;color:var(--muted)}
.dq-stats b{font-size:16px;font-weight:600;font-variant-numeric:tabular-nums}
.dq-legend{display:flex;gap:12px;flex-wrap:wrap;margin:2px 0 6px}
.dq-legend button{display:inline-flex;align-items:center;gap:5px;background:none;
border:0;padding:2px 0;font-size:11px;color:var(--muted);cursor:pointer}
.dq-legend button i{width:14px;height:3px;border-radius:2px;background:var(--sw);flex-shrink:0}
.dq-legend button:nth-child(1){--sw:var(--dq-dual)}
.dq-legend button:nth-child(2){--sw:var(--dq-perm)}
.dq-legend button:nth-child(3){--sw:var(--dq-ic)}
.dq-legend button.off{opacity:.42;text-decoration:line-through}
.dq-chart{margin:6px 0 2px;position:relative}
.dq-chart canvas{display:block;width:100%;height:230px;touch-action:none}
.dq-hint{color:var(--faint2);font-size:10px;margin:2px 0 4px}
.dq-fs{position:fixed;inset:0;z-index:9999;background:var(--bg);
display:flex;flex-direction:column;padding:14px 18px 18px}
.dq-fs[hidden]{display:none}
.dq-fs-bar{display:flex;align-items:center;justify-content:space-between;
font-size:13px;font-weight:600;color:var(--ink);padding-bottom:10px}
.dq-fs-bar>span{margin-right:auto}
.dq-fs-bar button{background:var(--track);color:var(--strong);
border:1px solid var(--line);border-radius:8px;padding:5px 12px;
font-size:12px;cursor:pointer;margin-left:8px}
.dq-fs-body{flex:1;position:relative;min-height:0}
.dq-fs-body canvas{display:block;width:100%;height:100%}
.dq-snap{position:fixed;z-index:10000;width:240px;background:var(--card);
border:1px solid var(--line);border-radius:10px;padding:10px 12px;
box-shadow:var(--shadow);font-size:11px;color:var(--strong);
font-variant-numeric:tabular-nums;line-height:1.5}
.dq-snap[hidden]{display:none}
.dq-snap-h{font-size:12px;font-weight:600;color:var(--ink);margin-bottom:2px}
.dq-snap-sub{color:var(--muted);font-size:10.5px;margin-bottom:7px}
.dq-snap-hd,.dq-snap-row{display:flex;justify-content:space-between;gap:6px}
.dq-snap-hd{color:var(--faint2);font-size:10px;border-bottom:1px solid var(--line);padding-bottom:4px;margin-bottom:3px}
.dq-snap-hd span:nth-child(2),.dq-snap-row span:nth-child(2){width:64px;text-align:right}
.dq-snap-hd span:nth-child(3),.dq-snap-row span:nth-child(3){width:56px;text-align:right;font-weight:600}
.dq-snap-row>span:first-child{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.dq-risk{background:var(--track);border-radius:10px;padding:11px 13px;margin-top:12px;
font-size:11px;color:var(--strong);line-height:1.65}
.dq-risk>b{display:block;color:var(--ink);font-size:11.5px;font-weight:600;margin-bottom:5px}
.dq-risk>div+div{margin-top:4px}
.dq-risk .warn{color:var(--over);font-weight:600}
.dq-note{color:var(--faint2);font-size:10.5px;margin-top:10px;font-variant-numeric:tabular-nums;line-height:1.6}
@media(max-width:480px){.dq-panel{padding:14px}.dq-stats{gap:12px}.dq-stats b{font-size:14px}
.dq-chart canvas{height:200px}.dq-fs{padding:10px 10px 14px}.dq-risk{padding:10px}}
</style>
"""


def render_block(series):
    """生成双擎组合完整 HTML 板块（自包含 CSS，变量驱动主题）。"""
    if not series:
        return ""
    chart_html = (
        '<div class="dq-chart" id="dqChart">'
        '<canvas id="dqCanvas" role="img" '
        'aria-label="双擎组合净值走势：滚轮或双指缩放，点击圆点查看展期详情"></canvas>'
        '<div class="pf-tip" id="dqTip"></div>'
        '</div>'
        '<div class="dq-hint">点图例可隐藏/显示单条曲线 · 滚轮/双指缩放 · 拖动平移 · 双击复位 · 点击曲线锁定当日收益 · 点圆点看展期详情 · 点空白放大</div>'
        '<div class="dq-fs" id="dqFs" hidden>'
        '<div class="dq-fs-bar"><span>双擎组合走势 · 全屏</span>'
        '<button type="button" id="dqFsReset">复位</button>'
        '<button type="button" id="dqFsClose">关闭 ✕</button></div>'
        '<div class="dq-fs-body">'
        '<canvas id="dqFsCanvas"></canvas><div class="pf-tip" id="dqFsTip"></div>'
        '</div></div>'
        '<div class="dq-snap" id="dqSnap" hidden></div>'
        '<div class="dq-snap" id="dqFsSnap" hidden></div>'
        '<script type="application/json" id="dqData">' + _chart_payload(series) + '</script>'
        '<script>' + DUAL_CHART_JS + '</script>'
    )
    tone = "var(--over)" if series["ret"] >= 0 else "var(--under)"
    sign = "+" if series["ret"] >= 0 else ""
    permtone = "var(--over)" if series["perm_ret"] >= 0 else "var(--under)"
    psign = "+" if series["perm_ret"] >= 0 else ""
    ic_ret = series["ic_ret"]
    ictone = "var(--over)" if ic_ret >= 0 else "var(--under)"
    isign = "+" if ic_ret >= 0 else ""

    return (
        '<section class="dq-panel">'
        '<div class="dq-head">双擎组合 <span>IC 滚期指 + 永久组合 · 双账户分离推演（非投资建议）</span></div>'
        '<div class="dq-stats">'
        '<div><span>双擎累计收益</span><b style="color:{tone}">{sign}{ret:.1f}%</b></div>'
        '<div><span>年化收益</span><b>{asign}{ann:.1f}%</b></div>'
        '<div><span>最大回撤</span><b style="color:var(--under)">{mdd:.1f}%</b></div>'
        '<div><span>夏普率</span><b>{sharpe:.3f}</b></div>'
        '<div><span>永久组合（证券）</span><b style="color:{permtone}">{psign}{pret:.1f}%</b></div>'
        '<div><span>滚 IC（期货）</span><b style="color:{ictone}">{isign}{iret:.1f}%</b></div>'
        '<div><span>IC 展期次数</span><b>{nroll} 次</b></div>'
        '</div>'
        '<div class="dq-legend" id="dqLegend" role="group" aria-label="曲线显示控制">'
        '<button type="button" data-key="dual" aria-pressed="true"><i></i>双擎组合</button>'
        '<button type="button" data-key="perm" aria-pressed="true"><i></i>永久组合（证券账户）</button>'
        '<button type="button" data-key="ic" aria-pressed="true"><i></i>滚 IC 腿（期货账户）</button>'
        '</div>'
        '{chart}'
        '<div class="dq-risk">'
        '<b>结构与风险（必读）</b>'
        '<div><b>结构</b>：证券账户 {sec:,.0f} 元按永久组合 5ETF 原生档配置；'
        '期货账户现金 {fc:,.0f} 元专用于 1 手 IC 的保证金与逐日盯市，两账户不共用资金。'
        '总初始 {total:,.0f} 元。起点名义 {notional:,.0f} 元，'
        '组合口径杠杆 {lev0:.2f} 倍，期货账户口径 {flev0:.2f} 倍；'
        '起点保证金 {margin:,.0f} 元（保证金率 {mr:.0f}%）。'
        '点位规则：近月与季月点差率的 500 日滚动分位 ≥ 0.60 持季月，否则滚近月，仅在持仓到期日决策。</div>'
        '<div><b>现金约束</b>：期货现金 ≥ max(当日保证金 − 当日累计净盈亏)。'
        '回测派生 12% 最低 {c12:,.0f} 元、15% {c15:,.0f} 元、18% {c18:,.0f} 元；'
        '本方案取 {fc:,.0f} 元，历史最低覆盖 {covmin:.2f} 倍，未穿仓。</div>'
        '<div><b>收益来源</b>：IC 盯市盈亏 {icp:+,.0f} 元 − 手续费 {fee:,.0f} 元'
        ' = IC 净 {icpnet:+,.0f} 元（IC 单独 {iret:+.1f}%）；证券腿自身 {pret:+.1f}%。'
        '双擎 = {secw:.0%} × 永久线 + {futw:.0%} × IC 线。展期价差均值 {spmean:+.3f}%，'
        '{spneg:.0%} 的展期为负（贴水），这是滚期指的主要收益来源。</div>'
        '<div class="warn"><b>杠杆警示</b>：IC 单日跌停 10% 约损失 {dn:.1f}% 期货现金'
        '（总初始的 {dnt:.1f}%）。IC 亏损只吃期货现金，证券账户回撤独立，'
        '两者叠加才是双擎回撤（历史 {mdd:.1f}%）。'
        '本推演不做强平/追保模拟，不可直接用于实盘。</div>'
        '</div>'
        '<div class="dq-note">回测 {start} → {end}（{pts} 个共同交易日）· 归一化 100 · '
        '三线口径：永久线与 IC 线均从 100 起，分别按各自账户初始资金归一；'
        '双擎按两账户初始资金加权（{secw:.0%} / {futw:.0%}），不再做「−100」补基线 · '
        'IC 用真实月合约滚动（近/季月点差分位择时，500 日窗口，阈值 0.60），非连续主力壳 · '
        '基差/年化贴水/展期价差均自算 · 手续费按万 0.24 单边计（建仓 1 腿、换仓 2 腿），'
        '未计滑点、冲击成本与交割差异 · 夏普按日收益年化，无风险利率 {rf:.0f}%</div>'
        '</section>'
    ).format(
        tone=tone, sign=sign, ret=series["ret"],
        asign="+" if series["ann"] >= 0 else "", ann=series["ann"],
        mdd=series["mdd"], sharpe=series["sharpe"],
        permtone=permtone, psign=psign, pret=series["perm_ret"],
        ictone=ictone, isign=isign, iret=ic_ret,
        nroll=series["n_rolls"], chart=chart_html,
        sec=series["securities0"], fc=series["futures_cash0"],
        total=series["total0"], secw=series["sec_w"], futw=series["fut_w"],
        margin=series["margin0"], notional=series["notional0"],
        mr=series["margin_rate"], lev0=series["lev0"], flev0=series["fut_lev0"],
        c12=series["cash_min12"], c15=series["cash_min15"],
        c18=series["cash_min18"], covmin=series["cover_min"],
        dn=series["notional0"] * 0.10 / series["futures_cash0"] * 100.0,
        dnt=series["notional0"] * 0.10 / series["total0"] * 100.0,
        icp=series["ic_pnl"], icpnet=series["ic_net_pnl"],
        fee=series.get("fee_total", 0.0),
        spmean=series.get("spread_mean", 0.0), spneg=series.get("spread_neg_ratio", 0.0),
        start=series["start"], end=series["end"],
        pts=series["points"], rf=series["rf"])


def _basis_chart_payload(series):
    """IC 价差页数据：每日基差 / 年化贴水双线 + 展期事件点。"""
    rows = series["basis"]
    dates = [r["d"] for r in rows]
    idx = {d: i for i, d in enumerate(dates)}
    ev = []
    for e in series["events"]:
        if e["d"] not in idx:
            continue
        ev.append({"i": idx[e["d"]], "d": e["d"], "from": e["from"], "to": e["to"],
                   "spread": round(e["spread"], 2), "spread_pct": round(e["spread_pct"], 3),
                   "spread_ann": round(e["spread_ann"], 2)})
    payload = {
        "d": dates,
        "basis": [round(r["basis"], 2) for r in rows],
        "disc": [round(r["ann_disc"], 2) for r in rows],
        "spot": [round(r["spot"], 2) for r in rows],
        "fut": [round(r["fut"], 2) for r in rows],
        "ev": ev,
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


BASIS_CHART_JS = r"""
(function () {
  var dataEl = document.getElementById('bsData');
  if (!dataEl || !window.CanvasRenderingContext2D) return;
  var D;
  try { D = JSON.parse(dataEl.textContent); } catch (e) { return; }
  var dates = D.d, basis = D.basis, disc = D.disc, spot = D.spot, fut = D.fut;
  var events = D.ev, n = dates.length;
  if (!n) return;

  var main = document.getElementById('bsCanvas');
  var tip = document.getElementById('bsTip');
  var snap = document.getElementById('bsSnap');
  var fs = document.getElementById('bsFs');
  var fsCanvas = document.getElementById('bsFsCanvas');
  var fsTip = document.getElementById('bsFsTip');
  var fsSnap = document.getElementById('bsFsSnap');
  if (!main) return;

  function cv(name) {
    return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  }
  function niceStep(range, target) {
    if (!(range > 0)) return 1;
    var raw = range / target;
    var mag = Math.pow(10, Math.floor(Math.log(raw) / Math.LN10));
    var norm = raw / mag;
    var s = norm <= 1 ? 1 : norm <= 2 ? 2 : norm <= 2.5 ? 2.5 : norm <= 5 ? 5 : 10;
    return s * mag;
  }
  function fmt(x, d) { return (x >= 0 ? '+' : '') + x.toFixed(d); }

  var view = { a: 0, b: n - 1 };
  var MINSPAN = Math.min(15, n - 1);
  var hover = -1, pinnedIdx = -1, selected = null;
  function activeIdx() { return hover >= 0 ? hover : pinnedIdx; }
  function clampView() {
    var span = view.b - view.a;
    if (span < MINSPAN) { var m = (view.a + view.b) / 2; span = MINSPAN;
      view.a = m - span / 2; view.b = m + span / 2; }
    if (view.a < 0) { view.a = 0; view.b = span; }
    if (view.b > n - 1) { view.b = n - 1; view.a = n - 1 - span; }
    view.a = Math.max(0, view.a); view.b = Math.min(n - 1, view.b);
  }
  function zoomAt(frac, factor) {
    var a = view.a, b = view.b, span = b - a;
    var m = a + span * frac;
    var ns = Math.max(MINSPAN, Math.min(n - 1, span * factor));
    view.a = m - ns * frac; view.b = view.a + ns;
    clampView(); redraw();
  }
  function panBy(dIndex) {
    var span = view.b - view.a;
    view.a += dIndex; view.b = view.a + span;
    clampView(); redraw();
  }
  function resetView() { view.a = 0; view.b = n - 1; hover = -1; pinnedIdx = -1;
    selected = null; hideSnaps(); redraw(); }

  function bounds(arr, i0, i1) {
    var lo = Infinity, hi = -Infinity;
    for (var i = i0; i <= i1; i++) { var v = arr[i]; if (v < lo) lo = v; if (v > hi) hi = v; }
    if (!isFinite(lo) || !isFinite(hi)) { lo = 0; hi = 1; }
    var step = niceStep(hi - lo, 5);
    var yMin = Math.floor(lo / step) * step, yMax = Math.ceil(hi / step) * step;
    if (yMax - yMin < step) yMax = yMin + step;
    return { lo: lo, hi: hi, step: step, min: yMin, max: yMax };
  }

  function draw(canvas, tipEl, hoverIdx) {
    var w = canvas.clientWidth, h = canvas.clientHeight;
    if (!w || !h) return null;
    var dpr = window.devicePixelRatio || 1;
    var bw = Math.round(w * dpr), bh = Math.round(h * dpr);
    if (canvas.width !== bw || canvas.height !== bh) { canvas.width = bw; canvas.height = bh; }
    var ctx = canvas.getContext('2d');
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);

    var padL = w < 420 ? 42 : 52, padR = w < 420 ? 40 : 48, padT = 12, padB = 26;
    var pw = w - padL - padR, ph = h - padT - padB;
    var i0 = Math.max(0, Math.floor(view.a)), i1 = Math.min(n - 1, Math.ceil(view.b));
    var bb = bounds(basis, i0, i1), bd = bounds(disc, i0, i1);
    var X = function (i) { return padL + pw * (i - view.a) / (view.b - view.a); };
    var YB = function (v) { return padT + ph * (1 - (v - bb.min) / (bb.max - bb.min)); };
    var YD = function (v) { return padT + ph * (1 - (v - bd.min) / (bd.max - bd.min)); };

    ctx.font = '10px -apple-system,system-ui,sans-serif';
    ctx.lineWidth = 1;
    var gridN = Math.min(6, Math.round((bb.max - bb.min) / bb.step) + 1);
    for (var g = 0; g <= gridN; g++) {
      var val = bb.min + (bb.max - bb.min) * g / gridN;
      var gy = YB(val);
      ctx.strokeStyle = cv('--line') || '#eee';
      ctx.beginPath(); ctx.moveTo(padL, gy + 0.5); ctx.lineTo(w - padR, gy + 0.5); ctx.stroke();
      var dv = bd.min + (bd.max - bd.min) * g / gridN;
      ctx.fillStyle = cv('--brand') || '#3b6fd4';
      ctx.textAlign = 'left'; ctx.textBaseline = 'bottom';
      ctx.fillText(fmt(val, 0), padL + 3, gy - 2);
      ctx.fillStyle = cv('--accent') || '#c8892b';
      ctx.textAlign = 'right';
      ctx.fillText(fmt(dv, 1) + '%', w - padR - 3, gy - 2);
    }
    var spanDays = view.b - view.a;
    var byMonth = spanDays < 90;
    ctx.textAlign = 'center'; ctx.textBaseline = 'top';
    var lastTick = '', yrStep = (w < 420 ? 2 : 1), seen = 0;
    for (var i = i0; i <= i1; i++) {
      var d = dates[i];
      var key = byMonth ? d.slice(0, 7) : d.slice(0, 4);
      var boundary = byMonth ? (d.slice(8, 10) === '01' || i === i0) : (d.slice(5, 7) === '01' || i === i0);
      if (key !== lastTick) {
        lastTick = key;
        if (!byMonth || boundary) {
          var show = byMonth || (seen++ % yrStep === 0);
          if (show) {
            var gx = X(i);
            ctx.fillStyle = cv('--faint2') || '#aaa';
            ctx.textAlign = i === i0 ? 'left' : (i === i1 ? 'right' : 'center');
            ctx.fillText(byMonth ? key.slice(2).replace('-', '/') : key, gx, h - padB + 6);
            ctx.textAlign = 'center';
            ctx.strokeStyle = cv('--line') || '#eee';
            ctx.beginPath(); ctx.moveTo(gx + 0.5, padT); ctx.lineTo(gx + 0.5, padT + ph); ctx.stroke();
          }
        }
      }
    }
    // 年化贴水线先画（底层），基差线后画（上层）
    ctx.beginPath();
    for (var i = i0; i <= i1; i++) {
      var px = X(i), py = YD(disc[i]);
      if (i === i0) ctx.moveTo(px, py); else ctx.lineTo(px, py);
    }
    ctx.strokeStyle = cv('--accent') || '#c8892b'; ctx.lineWidth = 1.6; ctx.stroke();

    ctx.beginPath();
    for (var i = i0; i <= i1; i++) {
      var px = X(i), py = YB(basis[i]);
      if (i === i0) ctx.moveTo(px, py); else ctx.lineTo(px, py);
    }
    ctx.strokeStyle = cv('--brand') || '#3b6fd4'; ctx.lineWidth = 2; ctx.stroke();

    var dotR = Math.min(5 + (MINSPAN / (view.b - view.a) - 1) * 3, 9);
    events.forEach(function (e) {
      if (e.i < i0 || e.i > i1) return;
      var isSel = selected && selected.ev === e;
      ctx.beginPath(); ctx.arc(X(e.i), YB(basis[e.i]), isSel ? dotR + 2 : dotR, 0, Math.PI * 2);
      ctx.fillStyle = cv('--brand'); ctx.fill();
      ctx.strokeStyle = cv('--card') || '#fff'; ctx.lineWidth = isSel ? 2.4 : 1.8; ctx.stroke();
    });

    var geom = { padL: padL, pw: pw, padT: padT, ph: ph };
    if (hoverIdx >= i0 && hoverIdx <= i1) {
      var hx = X(hoverIdx);
      ctx.strokeStyle = cv('--faint4') || '#888'; ctx.lineWidth = 1;
      ctx.setLineDash([3, 3]);
      ctx.beginPath(); ctx.moveTo(hx, padT); ctx.lineTo(hx, padT + ph); ctx.stroke();
      ctx.setLineDash([]);
      [[basis, YB, '--brand'], [disc, YD, '--accent']].forEach(function (spec) {
        ctx.beginPath(); ctx.arc(hx, spec[1](spec[0][hoverIdx]), 3, 0, Math.PI * 2);
        ctx.fillStyle = cv(spec[2]); ctx.fill();
        ctx.strokeStyle = cv('--card') || '#fff'; ctx.lineWidth = 1.5; ctx.stroke();
      });
      if (tipEl) {
        var evTag = events.some(function (e) { return e.i === hoverIdx; }) ? ' <b>展期</b>' : '';
        tipEl.innerHTML = '<div class="pf-tip-d">' + dates[hoverIdx] + evTag + '</div>' +
          '<div><i style="background:' + cv('--brand') + '"></i>基差<em>' + fmt(basis[hoverIdx], 1) + ' 点</em></div>' +
          '<div><i style="background:' + cv('--accent') + '"></i>年化贴水<em>' + fmt(disc[hoverIdx], 2) + '%</em></div>' +
          '<div>现货 <em>' + spot[hoverIdx].toFixed(1) + '</em></div>' +
          '<div>期货 <em>' + fut[hoverIdx].toFixed(1) + '</em></div>';
        tipEl.style.display = 'block';
        var tw = tipEl.offsetWidth || 150;
        var left = hx + 12;
        if (left + tw > w - 4) left = hx - tw - 12;
        tipEl.style.left = Math.max(4, left) + 'px';
        tipEl.style.top = Math.max(4, padT + 4) + 'px';
      }
    } else if (tipEl) {
      tipEl.style.display = 'none';
    }
    return geom;
  }

  var gMain = null, gFs = null;
  function redraw() {
    var ai = activeIdx();
    gMain = draw(main, tip, ai);
    if (fs && !fs.hidden) gFs = draw(fsCanvas, fsTip, ai);
  }
  function localXY(e, canvas) {
    var r = canvas.getBoundingClientRect();
    return { x: e.clientX - r.left, y: e.clientY - r.top };
  }
  function idxFromPx(px, geom) {
    return Math.round(view.a + (px - geom.padL) / geom.pw * (view.b - view.a));
  }
  function hitEvent(px, py, geom) {
    if (!geom) return null;
    var best = null, bestD = 18 * 18;
    var i0 = Math.max(0, Math.floor(view.a)), i1 = Math.min(n - 1, Math.ceil(view.b));
    var bb = bounds(basis, i0, i1);
    events.forEach(function (e) {
      if (e.i < view.a || e.i > view.b) return;
      var hx = geom.padL + geom.pw * (e.i - view.a) / (view.b - view.a);
      var hy = geom.padT + geom.ph * (1 - (basis[e.i] - bb.min) / (bb.max - bb.min));
      var dd = (px - hx) * (px - hx) + (py - hy) * (py - hy);
      if (dd < bestD) { bestD = dd; best = { ev: e, x: hx, y: hy }; }
    });
    return best;
  }
  function showSnap(hit, snapEl, canvas) {
    if (!snapEl || !hit) return;
    var e = hit.ev;
    snapEl.innerHTML = '<div class="bs-snap-h">' + e.d + ' · 展期 ' + e.from + ' → ' + e.to + '</div>' +
      '<div class="bs-snap-hd"><span>项目</span><span>数值</span><span>说明</span></div>' +
      '<div class="bs-snap-row"><span>跨期价差</span><span style="color:' +
        (e.spread >= 0 ? 'var(--over)' : 'var(--under)') + '">' + fmt(e.spread, 1) +
        ' 点</span><span>' + fmt(e.spread_pct, 2) + '%</span></div>' +
      '<div class="bs-snap-row"><span>年化展期</span><span style="color:' +
        (e.spread_ann >= 0 ? 'var(--over)' : 'var(--under)') + '">' + fmt(e.spread_ann, 1) +
        '%</span><span>持有到收敛</span></div>' +
      '<div class="bs-snap-row"><span>当日基差</span><span>' + fmt(basis[e.i], 1) +
        '</span><span>现货−期货</span></div>' +
      '<div class="bs-snap-row"><span>年化贴水</span><span>' + fmt(disc[e.i], 2) +
        '%</span><span>剩余到期</span></div>';
    snapEl.hidden = false;
    var r = canvas.getBoundingClientRect();
    var left = r.left + hit.x + 14, top = r.top + hit.y - 20;
    if (left + 240 > window.innerWidth) left = r.left + hit.x - 248;
    if (top + 200 > window.innerHeight) top = window.innerHeight - 210;
    snapEl.style.left = Math.max(6, left) + 'px';
    snapEl.style.top = Math.max(6, top) + 'px';
  }
  function hideSnaps() {
    if (snap) snap.hidden = true;
    if (fsSnap) fsSnap.hidden = true;
    selected = null;
  }

  function bind(canvas, getGeom, isFs) {
    var snapEl = isFs ? fsSnap : snap;
    var touch = null;
    canvas.addEventListener('mousemove', function (e) {
      if (touch) return;
      hover = idxFromPx(localXY(e, canvas).x, getGeom());
      redraw();
    });
    canvas.addEventListener('mouseleave', function () { hover = -1; redraw(); });
    canvas.addEventListener('click', function (e) {
      if (touch && touch.moved) return;
      var p = localXY(e, canvas);
      var g = getGeom();
      pinnedIdx = Math.max(0, Math.min(n - 1, idxFromPx(p.x, g)));
      hover = -1;
      var hit = hitEvent(p.x, p.y, g);
      if (hit) { selected = hit; showSnap(hit, snapEl, canvas); }
      else { hideSnaps(); }
      if (!isFs && fs && !hit) { fs.hidden = false; document.body.style.overflow = 'hidden'; }
      redraw();
    });
    canvas.addEventListener('dblclick', function (e) { e.preventDefault(); resetView(); });
    canvas.addEventListener('wheel', function (e) {
      e.preventDefault();
      var p = localXY(e, canvas), g = getGeom();
      var frac = g ? Math.max(0, Math.min(1, (p.x - g.padL) / g.pw)) : 0.5;
      zoomAt(frac, e.deltaY > 0 ? 1.18 : 1 / 1.18);
    }, { passive: false });
    canvas.addEventListener('touchstart', function (e) {
      if (e.touches.length === 1) touch = { mode: 'pan', x: e.touches[0].clientX, moved: false };
      else if (e.touches.length === 2) {
        var a = e.touches[0], b = e.touches[1];
        touch = { mode: 'pinch', dist: Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY), moved: true };
      }
    }, { passive: true });
    canvas.addEventListener('touchmove', function (e) {
      if (!touch) return;
      e.preventDefault();
      var g = getGeom(); if (!g) return;
      if (touch.mode === 'pinch' && e.touches.length === 2) {
        var a = e.touches[0], b = e.touches[1];
        var dist = Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY);
        var mid = (a.clientX + b.clientX) / 2;
        var r = canvas.getBoundingClientRect();
        var frac = Math.max(0, Math.min(1, (mid - r.left - g.padL) / g.pw));
        if (touch.dist > 0) zoomAt(frac, touch.dist / dist);
        touch.dist = dist;
      } else if (touch.mode === 'pan' && e.touches.length === 1) {
        var dx = e.touches[0].clientX - touch.x;
        if (Math.abs(dx) > 3) touch.moved = true;
        panBy(-dx / g.pw * (view.b - view.a));
        touch.x = e.touches[0].clientX;
      }
    }, { passive: false });
    canvas.addEventListener('touchend', function (e) {
      if (e.touches.length === 0) setTimeout(function () { touch = null; }, 60);
      else if (e.touches.length === 1 && touch && touch.mode === 'pinch')
        touch = { mode: 'pan', x: e.touches[0].clientX, moved: true };
    }, { passive: true });
  }
  bind(main, function () { return gMain; }, false);

  if (fs && fsCanvas) {
    main.style.cursor = 'crosshair'; fsCanvas.style.cursor = 'crosshair';
    var close = function () { fs.hidden = true; document.body.style.overflow = ''; hideSnaps(); };
    document.getElementById('bsFsClose').addEventListener('click', close);
    document.getElementById('bsFsReset').addEventListener('click', function () { resetView(); });
    fs.addEventListener('click', function (e) { if (e.target === fs) close(); });
    document.addEventListener('keydown', function (e) { if (e.key === 'Escape' && !fs.hidden) close(); });
    bind(fsCanvas, function () { return gFs; }, true);
  }
  window.addEventListener('resize', redraw);
  if (window.MutationObserver) {
    new MutationObserver(redraw).observe(document.documentElement,
      { attributes: true, attributeFilter: ['data-theme'] });
  }
  redraw();
  window.addEventListener('load', redraw);
})();
"""


BASIS_CSS = """
<style>
.bs-panel{background:var(--card);border:1px solid var(--line);border-radius:16px;
padding:16px 20px;margin-bottom:18px;box-shadow:var(--shadow)}
.bs-head{font-size:13.5px;font-weight:600;margin-bottom:12px;color:var(--ink)}
.bs-head span{font-weight:400;color:var(--muted);font-size:11.5px;margin-left:6px}
.bs-stats{display:flex;gap:24px;flex-wrap:wrap;margin-bottom:8px}
.bs-stats>div{display:flex;flex-direction:column;gap:2px}
.bs-stats span{font-size:11px;color:var(--muted)}
.bs-stats b{font-size:16px;font-weight:600;font-variant-numeric:tabular-nums}
.bs-chart{margin:6px 0 2px;position:relative}
.bs-chart canvas{display:block;width:100%;height:250px;touch-action:none}
.bs-hint{color:var(--faint2);font-size:10px;margin:2px 0 4px}
.bs-legend{font-size:11px;color:var(--muted);margin-bottom:4px}
.bs-legend i{display:inline-block;width:14px;height:2px;vertical-align:middle;margin:0 5px 2px 12px}
.bs-legend i:first-child{margin-left:0}
.bs-fs{position:fixed;inset:0;z-index:9999;background:var(--bg);
display:flex;flex-direction:column;padding:14px 18px 18px}
.bs-fs[hidden]{display:none}
.bs-fs-bar{display:flex;align-items:center;justify-content:space-between;
font-size:13px;font-weight:600;color:var(--ink);padding-bottom:10px}
.bs-fs-bar>span{margin-right:auto}
.bs-fs-bar button{background:var(--track);color:var(--strong);
border:1px solid var(--line);border-radius:8px;padding:5px 12px;
font-size:12px;cursor:pointer;margin-left:8px}
.bs-fs-body{flex:1;position:relative;min-height:0}
.bs-fs-body canvas{display:block;width:100%;height:100%}
.bs-snap{position:fixed;z-index:10000;width:240px;background:var(--card);
border:1px solid var(--line);border-radius:10px;padding:10px 12px;
box-shadow:var(--shadow);font-size:11px;color:var(--strong);
font-variant-numeric:tabular-nums;line-height:1.5}
.bs-snap[hidden]{display:none}
.bs-snap-h{font-size:12px;font-weight:600;color:var(--ink);margin-bottom:2px}
.bs-snap-hd,.bs-snap-row{display:flex;justify-content:space-between;gap:6px}
.bs-snap-hd{color:var(--faint2);font-size:10px;border-bottom:1px solid var(--line);padding-bottom:4px;margin-bottom:3px}
.bs-snap-hd span:nth-child(2),.bs-snap-row span:nth-child(2){width:64px;text-align:right}
.bs-snap-hd span:nth-child(3),.bs-snap-row span:nth-child(3){width:56px;text-align:right;font-weight:600}
.bs-note{color:var(--faint2);font-size:10.5px;margin-top:10px;font-variant-numeric:tabular-nums;line-height:1.6}
@media(max-width:480px){.bs-panel{padding:14px}.bs-stats{gap:12px}.bs-stats b{font-size:14px}
.bs-chart canvas{height:210px}.bs-fs{padding:10px 10px 14px}}
</style>
"""


def render_basis_block(series):
    """生成 IC 价差曲线图板块（双 Y 轴：基差 / 年化贴水）。"""
    if not series:
        return ""
    rows = series["basis"]
    basis_vals = [r["basis"] for r in rows]
    disc_vals = [r["ann_disc"] for r in rows]
    neg = sum(1 for x in basis_vals if x > 0)  # 正=贴水
    chart_html = (
        '<div class="bs-legend"><i style="background:var(--brand)"></i>基差（现货−期货，左轴·点）'
        '<i style="background:var(--accent)"></i>年化贴水率（右轴·%）</div>'
        '<div class="bs-chart" id="bsChart">'
        '<canvas id="bsCanvas" role="img" aria-label="IC 基差与年化贴水率曲线，点击读数，点圆点看展期详情"></canvas>'
        '<div class="pf-tip" id="bsTip"></div></div>'
        '<div class="bs-hint">滚轮/双指缩放 · 拖动平移 · 双击复位 · 点击锁定当日读数 · 点圆点看展期详情 · 点空白放大</div>'
        '<div class="bs-fs" id="bsFs" hidden>'
        '<div class="bs-fs-bar"><span>IC 价差曲线 · 全屏</span>'
        '<button type="button" id="bsFsReset">复位</button>'
        '<button type="button" id="bsFsClose">关闭 ✕</button></div>'
        '<div class="bs-fs-body"><canvas id="bsFsCanvas"></canvas><div class="pf-tip" id="bsFsTip"></div></div></div>'
        '<div class="bs-snap" id="bsSnap" hidden></div>'
        '<div class="bs-snap" id="bsFsSnap" hidden></div>'
        '<script type="application/json" id="bsData">' + _basis_chart_payload(series) + '</script>'
        '<script>' + BASIS_CHART_JS + '</script>'
    )
    last_b, last_d = basis_vals[-1], disc_vals[-1]
    btone = "var(--over)" if last_b > 0 else "var(--under)"
    dtone = "var(--accent)" if last_d > 0 else "var(--under)"
    return (
        '<section class="bs-panel">'
        '<div class="bs-head">IC 价差曲线 <span>当月真实合约 · 现货 000905 · 逐日自算</span></div>'
        '<div class="bs-stats">'
        '<div><span>最新基差</span><b style="color:{btone}">{lb:+.1f} 点</b></div>'
        '<div><span>最新年化贴水</span><b style="color:{dtone}">{ld:+.2f}%</b></div>'
        '<div><span>贴水天数占比</span><b>{negp:.0%}</b></div>'
        '<div><span>基差均值</span><b>{bm:+.1f} 点</b></div>'
        '<div><span>展期次数</span><b>{nr} 次</b></div>'
        '</div>'
        '{chart}'
        '<div class="bs-note">区间 {start} → {end}（{pts} 个共同交易日）· 基差 = 现货 − 期货，'
        '正值为贴水 · 年化贴水 = 基差 / 现货 × 365 / 剩余到期天数 · '
        '圆点为当月合约到期换月，点开看跨期价差 · '
        '期货用真实月合约，不用连续主力壳 · 仅作数据观察，不构成投资建议</div>'
        '</section>'
    ).format(
        btone=btone, lb=last_b, dtone=dtone, ld=last_d,
        negp=neg / len(basis_vals), bm=sum(basis_vals) / len(basis_vals),
        nr=series["n_rolls"], chart=chart_html,
        start=series["start"], end=series["end"], pts=series["points"])


# ---------------------------------------------------------------------------
# 跨期结构数据层：完整 OHLC + 持仓量。与回测用的 fut（收盘价）完全隔离，
# 回测链路零改动，双擎数字天然不变。
# ---------------------------------------------------------------------------

_BARS_CACHE = {"bars": None, "ts": 0.0}


def _load_bars_cache():
    try:
        with open(BARS_CACHE_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict) and isinstance(d.get("bars"), dict) and d["bars"]:
            return d["bars"]
    except Exception:
        pass
    return None


def _save_bars_cache(bars):
    try:
        tmp = BARS_CACHE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"bars": bars}, f, ensure_ascii=False)
        os.replace(tmp, BARS_CACHE_FILE)
    except Exception:
        pass


def _all_contract_codes():
    """含季月的全部合约代码，扩展到当前年+1，保证下季合约挂牌可见。"""
    today = datetime.date.today()
    return [c[0] for c in _contracts((2019, 7), (today.year + 1, 12))]


def fetch_bars(force=False):
    """抓全部合约完整 OHLC/持仓量；磁盘缓存 + 增量补最近挂牌合约。失败返回 None（fail-closed）。"""
    now = time.time()
    if not force and _BARS_CACHE["bars"] and now - _BARS_CACHE["ts"] < _TTL:
        return _BARS_CACHE["bars"]
    codes = _all_contract_codes()
    cached = _load_bars_cache()
    if cached:
        bars = {c: dict(v) for c, v in cached.items() if isinstance(v, dict)}
        # 增量：只补缓存里缺失或为空的合约（新挂牌），已有合约历史不再重抓
        missing = [c for c in codes if not bars.get(c)]
        if missing:
            try:
                with ThreadPoolExecutor(max_workers=6) as ex:
                    vals = list(ex.map(lambda x: _fetch_contract(x, full=True), missing))
                if any(v is None for v in vals):
                    raise RuntimeError("增量合约K线抓取失败")
                for c, v in zip(missing, vals):
                    bars[c] = v
                _save_bars_cache(bars)
            except Exception:
                pass  # 增量失败用缓存，end 日如实呈现
    else:
        try:
            with ThreadPoolExecutor(max_workers=8) as ex:
                vals = list(ex.map(lambda x: _fetch_contract(x, full=True), codes))
        except Exception:
            return None
        # 未来合约尚未挂牌，接口返回空属正常；只要有足够有效合约即可。
        # 起点合约必须有数据，否则跨期序列缺乏下界。
        bars = {c: v for c, v in zip(codes, vals) if v}
        if not bars.get(codes[0]) or len(bars) < 60:
            return None
        _save_bars_cache(bars)
    _BARS_CACHE["bars"] = bars
    _BARS_CACHE["ts"] = now
    return bars


def _contract_expiry(code):
    return third_friday(int(code[2:4]) + 2000, int(code[-2:]))


def _term_structure(bars, spot, dates):
    """逐日构造跨期结构：当月/下月/下季合约、跨期价差、年化折算、风险中性贴水。

    返回 list of dict，字段全部自算，不依赖接口派生字段：
      near/next/season 合约代码与其收盘；
      spread_1m = 下月−当月（负=下月更便宜=贴水更深）；
      spread_q  = 下季−当月；
      ann_1m/ann_q = 跨期价差按当月剩余天数年化；
      rn_disc = 风险中性年化贴水 = 原始年化贴水 − (q−r)×100；
      roll_window = 是否处于换月窗口（当月剩余<=ROLL_WINDOW 天）。
    下月/下季当日缺报价时对应字段为 None，不造假。
    """
    code_pool = {c: v for c, v in bars.items() if v}
    out = []
    q_minus_r = (DIVIDEND_YIELD - RISK_FREE) * 100.0
    for d in dates:
        dd = datetime.date.fromisoformat(d)
        live = sorted([c for c, v in code_pool.items() if d in v and _contract_expiry(c) >= dd],
                      key=lambda c: _contract_expiry(c))
        if not live or d not in spot:
            continue
        near = live[0]
        near_exp = _contract_expiry(near)
        days_left = max((near_exp - dd).days, 1)
        sp = spot[d]
        near_c = code_pool[near][d]["c"]
        # 下月 = 到期日次近的合约（不假设月份数字，适应季月跨年）
        nxt = live[1] if len(live) > 1 else None
        # 下季 = 第三个合约；若第三个不是季月，顺延找季月（3/6/9/12）
        season = None
        for c in live[2:]:
            if int(c[-2:]) in (3, 6, 9, 12):
                season = c
                break
        # 风险中性贴水的期限标尺：优先用下季合约剩余天数（稳定、不受近月衰减主导），
        # 无下季时退回近月天数。换月窗口期仍单独标记，统计时排除。
        season_code = None
        for c in live[1:]:
            if int(c[-2:]) in (3, 6, 9, 12):
                season_code = c
                break
        basis_days = max((_contract_expiry(season_code) - dd).days, 1) if season_code else days_left
        rec = {"d": d, "near": near, "near_c": near_c, "spot": sp,
               "days_left": days_left, "exp": near_exp.isoformat(),
               "roll_window": 1 if days_left <= ROLL_WINDOW else 0,
               "basis_days": basis_days,
               "ann_raw": (sp - near_c) / sp * (365.0 / basis_days) * 100.0}
        # q−r：理论贴水率。分红率高于无风险利率时理论上期货升水，
        # 风险中性贴水 = 原始贴水 − 理论贴水，剔除分红确定性收益后的真实对冲成本。
        rec["rn_disc"] = rec["ann_raw"] - q_minus_r
        if nxt:
            nc = code_pool[nxt][d]["c"]
            nxt_days = max((_contract_expiry(nxt) - dd).days, 1)
            rec["next"] = nxt
            rec["next_c"] = nc
            rec["next_days"] = nxt_days
            rec["spread_1m"] = nc - near_c
            # 年化用远月自身剩余天数：跨期价差是持有到远月到期的收益，
            # 用近月剩余天数会在换月窗口把年化放大到失真（到期日历噪声）。
            rec["ann_1m"] = (near_c - nc) / near_c * (365.0 / nxt_days) * 100.0
        else:
            rec.update({"next": None, "next_c": None, "next_days": None,
                        "spread_1m": None, "ann_1m": None})
        if season:
            sc = code_pool[season][d]["c"]
            season_days = max((_contract_expiry(season) - dd).days, 1)
            rec["season"] = season
            rec["season_c"] = sc
            rec["season_days"] = season_days
            rec["spread_q"] = sc - near_c
            rec["ann_q"] = (near_c - sc) / near_c * (365.0 / season_days) * 100.0
        else:
            rec.update({"season": None, "season_c": None, "season_days": None,
                        "spread_q": None, "ann_q": None})
        # 隔季：当季之后的下一个季月合约（挂牌第四腿），供可选合约组合用。
        far = None
        if season:
            sidx = live.index(season)
            for c in live[sidx + 1:]:
                if int(c[-2:]) in (3, 6, 9, 12):
                    far = c
                    break
        if far:
            fc = code_pool[far][d]["c"]
            far_days = max((_contract_expiry(far) - dd).days, 1)
            rec.update({"far": far, "far_c": fc, "far_days": far_days})
        else:
            rec.update({"far": None, "far_c": None, "far_days": None})
        # 四腿（当月/下月/当季/隔季）逐日收盘、剩余天数、OHLC，供价差图自由组合。
        # 任一无报价则该腿为 None，前端据此派生组合起点，不写死日期。
        def leg(code, px, days):
            if not code or px is None or days is None:
                return None
            bb = code_pool[code][d]
            return {"code": code, "c": px, "d": days,
                    "o": bb["o"], "h": bb["h"], "l": bb["l"]}
        rec["legs"] = [
            leg(near, near_c, days_left),
            leg(nxt, rec.get("next_c"), rec.get("next_days")),
            leg(season, rec.get("season_c"), rec.get("season_days")),
            leg(far, rec.get("far_c"), rec.get("far_days")),
        ]
        # 近月 K 线（兼容原有字段，供贴水/持仓视图使用）
        b = code_pool[near][d]
        rec["ohlc"] = {k: b[k] for k in ("o", "h", "l", "c")}
        rec["vol"] = b["v"]
        rec["oi"] = b["p"]
        out.append(rec)
    return out


def compute_structure(force=False):
    """跨期结构完整结果：失败返回 None。与 compute() 独立，互不依赖。"""
    now = time.time()
    if not force and _STRUCT_CACHE["v"] and now - _STRUCT_CACHE["ts"] < _TTL:
        return _STRUCT_CACHE["v"]
    bars = fetch_bars(force=force)
    if not bars:
        return None
    # 现货与交易日对齐：复用 compute 的现货源，保证口径一致
    cached = _load_cache()
    if not cached or not cached.get("spot"):
        return None
    spot = cached["spot"]
    dates = sorted(spot)
    rows = _term_structure(bars, spot, dates)
    if len(rows) < 20:
        return None
    # 统计口径：换月窗口期（到期前 ROLL_WINDOW 天）价差快速收敛，
    # 不作为常态贴水信号，从均值样本中排除（用户框架明确要求）。
    normal = [r for r in rows if not r["roll_window"]]
    valid_1m = [r["ann_1m"] for r in normal if r["ann_1m"] is not None]
    valid_q = [r["ann_q"] for r in normal if r["ann_q"] is not None]
    res = {
        "rows": rows, "bars": bars, "start": rows[0]["d"], "end": rows[-1]["d"],
        "points": len(rows), "q": DIVIDEND_YIELD * 100.0, "r": RISK_FREE * 100.0,
        "roll_window": ROLL_WINDOW,
        "n_1m": len(valid_1m), "n_q": len(valid_q),
        "ann_1m_mean": sum(valid_1m) / len(valid_1m) if valid_1m else 0.0,
        "ann_q_mean": sum(valid_q) / len(valid_q) if valid_q else 0.0,
        "rn_mean": sum(r["rn_disc"] for r in normal) / len(normal) if normal else 0.0,
        "roll_days": sum(r["roll_window"] for r in rows),
        "normal_days": len(normal),
    }
    _STRUCT_CACHE["v"] = res
    _STRUCT_CACHE["ts"] = now
    return res


_STRUCT_CACHE = {"v": None, "ts": 0.0}


# ---------------------------------------------------------------------------
# 跨期结构渲染层：三类视图（贴水对比 / 跨期价差曲线 / 持仓量），单一 Canvas 引擎。
# ---------------------------------------------------------------------------

def _contract_map(bars):
    """全部具体合约的逐日 OHLC + 挂牌/到期元数据（字典形态，供渲染与统计复用）。"""
    contracts = {}
    for code, v in bars.items():
        if not v:
            continue
        days = sorted(v)
        exp = _contract_expiry(code)
        contracts[code] = {
            "first": days[0], "last": days[-1], "exp": exp.isoformat(),
            "bars": [[d, v[d]["o"], v[d]["h"], v[d]["l"], v[d]["c"]] for d in days],
        }
    return contracts


def _contract_payload(bars):
    """全部具体合约的逐日 OHLC + 挂牌/到期元数据，供价差图自由组合。

    起点口径：所选两具体合约的价差序列从「远月合约挂牌首日」起算——
    挂牌日由该合约在 bars 中首个报价日派生，不写死日期。
    OHLC 保留作审计事实源；价差曲线只取收盘价。
    """
    return json.dumps(_contract_map(bars), ensure_ascii=False, separators=(",", ":"))


def _spread_stats_payload(contracts):
    """每个「近腿|远腿」组合的价差均值 / ±1σ 统计（派生自合约收盘事实源）。

    样本与前端 calcSpread 同源：远腿报价日为轴，近腿同日有价才入样，
    价差=远腿收盘−近腿收盘，且远腿剩余天数>0。标准差用总体 σ（除以 n）。
    """
    out = {}
    codes = sorted(contracts)
    for near in codes:
        A = contracts[near]
        map_near = {r[0]: r[4] for r in A["bars"]}
        for far in codes:
            if far == near or A["exp"] >= contracts[far]["exp"]:
                continue
            B = contracts[far]
            exp_far = datetime.date.fromisoformat(B["exp"])
            vals = []
            for r in B["bars"]:
                d, close = r[0], r[4]
                near_close = map_near.get(d)
                if near_close is None or not (near_close > 0) or not (close > 0):
                    continue
                if (exp_far - datetime.date.fromisoformat(d)).days <= 0:
                    continue
                vals.append(close - near_close)
            if len(vals) < 2:
                continue
            mean = sum(vals) / len(vals)
            std = (sum((v - mean) ** 2 for v in vals) / len(vals)) ** 0.5
            out[near + "|" + far] = {
                "mean": round(mean, 3), "std": round(std, 3), "n": len(vals),
            }
    return json.dumps(out, ensure_ascii=False, separators=(",", ":"))


def _structure_payload(st):
    rows = st["rows"]
    dates = [r["d"] for r in rows]
    def seq(key):
        return [round(r[key], 3) if r.get(key) is not None else None for r in rows]
    # 四腿（当月/下月/当季/隔季）逐日收盘价；None 表示该日该腿无报价。
    # 前端按所选两腿同时有价的末个缺失日之后派生起点，避免写死起始日期。
    legs = []
    for k in range(4):
        legs.append([round(r["legs"][k]["c"], 2) if r["legs"][k] else None for r in rows])
    legs_days = []
    for k in range(4):
        legs_days.append([r["legs"][k]["d"] if r["legs"][k] else None for r in rows])
    legs_code = []
    for k in range(4):
        legs_code.append([r["legs"][k]["code"] if r["legs"][k] else None for r in rows])
    legs_ohlc = []
    for k in range(4):
        legs_ohlc.append([({"o": r["legs"][k]["o"], "h": r["legs"][k]["h"],
                            "l": r["legs"][k]["l"], "c": r["legs"][k]["c"]}
                           if r["legs"][k] else None) for r in rows])
    return json.dumps({
        "d": dates,
        "spot": seq("spot"),  # 现货 000905 点位，供价差图点击读数按日期取真值
        "raw": seq("ann_raw"), "rn": seq("rn_disc"),
        "a1": seq("ann_1m"), "aq": seq("ann_q"),
        "s1": seq("spread_1m"), "sq": seq("spread_q"),
        "oi": seq("oi"), "vol": seq("vol"),
        "ohlc": [{"o": r["ohlc"]["o"], "h": r["ohlc"]["h"],
                  "l": r["ohlc"]["l"], "c": r["ohlc"]["c"]} for r in rows],
        "rw": [r["roll_window"] for r in rows],
        "m4": [d[5:7] in ("05", "06", "07") for d in dates],  # 分红集中期标记
        "near": [r["near"] for r in rows], "next": [r["next"] for r in rows],
        "season": [r["season"] for r in rows],
        "far": [r["far"] for r in rows],
        "legs": legs, "legsD": legs_days, "legsCode": legs_code,
        "legsOHLC": legs_ohlc,
    }, ensure_ascii=False, separators=(",", ":"))


STRUCT_JS = r"""
(function () {
  var el = document.getElementById('stData');
  if (!el || !window.CanvasRenderingContext2D) return;
  var D; try { D = JSON.parse(el.textContent); } catch (e) { return; }
  var n = D.d.length; if (!n) return;
  var SPOT = {}; D.d.forEach(function (d, i) { SPOT[d] = D.spot ? D.spot[i] : null; });
  var cv = function (k) { return getComputedStyle(document.documentElement).getPropertyValue(k).trim(); };
  var canvas = document.getElementById('stCanvas');
  var tip = document.getElementById('stTip');
  var fs = document.getElementById('stFs');
  var fsCanvas = document.getElementById('stFsCanvas');
  var fsTip = document.getElementById('stFsTip');
  if (!canvas) return;

  var ce = document.getElementById('stContracts');
  var CT; try { CT = JSON.parse(ce.textContent); } catch (e) { CT = {}; }
  var se = document.getElementById('stSpreadStats');
  var SE; try { SE = JSON.parse(se.textContent); } catch (e) { SE = {}; }
  var mode = 'spread';               // spread | disc | oi；价差图默认位于页面最上方
  var legA = '', legB = '';          // 所选两个具体合约代码（近腿/远腿）
  var segStart = 0, segEnd = n - 1;  // 价差图起止：起=远月合约挂牌首日，止=两腿共同最后报价日
  var SD = [];                       // 价差视图专用日期轴（与 D.d 不同）
  var view = { a: 0, b: 0 }, MINSPAN = 1;
  var hover = -1, pinned = -1, touch = null;
  function active() { var a = hover >= 0 ? hover : pinned; return a >= 0 && a < SD.length ? a : -1; }
  function calcSpread() {
    // 按两个具体合约的真实报价序列复算：价差=远−近（点），年化=(近−远)/近×365/远合约剩余天数。
    // 起点=远月合约挂牌首日（数据派生），终点=两腿都有报价的最后一日；之前不显示。
    var A = CT[legA], B = CT[legB];
    // 点位曲线与价差共用同一日期轴：现货来自 stData，近/远月来自两具体合约收盘。
    D._an = []; D._sp = []; D._spotS = []; D._nearS = []; D._farS = []; SD = [];
    if (!A || !B || A.bars.length < 2 || B.bars.length < 2) { resetView(); return; }
    // 以远腿报价日为基准日轴，近腿按日期建索引
    var mapA = {};
    A.bars.forEach(function (r) { mapA[r[0]] = r[4]; });
    var byDate = {};
    B.bars.forEach(function (r) { byDate[r[0]] = { c: r[4], o: r[1], h: r[2], l: r[3] }; });
    var expB = B.exp;
    B.bars.forEach(function (r) {
      var d = r[0], na = mapA[d];
      if (na == null || !(na > 0) || !(r[4] > 0)) return;
      var dd = new Date(d + 'T00:00:00Z');
      var days = Math.round((new Date(expB + 'T00:00:00Z') - dd) / 86400000);
      if (!(days > 0)) return;
      SD.push(d);
      D._sp.push(+(r[4] - na).toFixed(2));
      D._an.push(+((na - r[4]) / na * (365 / days) * 100).toFixed(3));
      // POINT_SERIES_V1: 三条点位曲线均取当日事实源，不在前端造插值或写死值。
      D._spotS.push(SPOT[d] === undefined ? null : SPOT[d]);
      D._nearS.push(na);
      D._farS.push(r[4]);
      byDate[d].days = days;
      byDate[d].near = na;
    });
    D._farMeta = byDate;
    // SPREAD_CURVE_WITH_REF_V1: 参考线只读同一价差序列的后端派生统计，前端不二次实现口径。
    D._ref = SE[legA + '|' + legB] || null;
    segStart = 0; segEnd = Math.max(0, SD.length - 1);
    MINSPAN = Math.min(20, Math.max(1, segEnd));
    resetView();
  }
  function xday(i) { return SD[i] || D.d[i] || ''; }
  function axisLen() { return mode === 'spread' ? SD.length : n; }
  function resetView() {
    if (mode === 'spread') { view.a = 0; view.b = Math.max(0, SD.length - 1); }
    else { view.a = 0; view.b = n - 1; }
    hover = -1; pinned = -1;
  }
  function clamp() {
    var hi = axisLen() - 1, s = view.b - view.a;
    if (hi < 0) { view.a = 0; view.b = 0; return; }
    if (s < MINSPAN) { var m = (view.a + view.b) / 2; s = MINSPAN; view.a = m - s/2; view.b = m + s/2; }
    if (view.a < 0) { view.a = 0; view.b = s; }
    if (view.b > hi) { view.b = hi; view.a = hi - s; }
    view.a = Math.max(0, view.a); view.b = Math.min(hi, view.b);
  }
  function zoom(frac, f) {
    var m = view.a + (view.b - view.a) * frac;
    var hi = axisLen() - 1;
    var ns = Math.max(mode==='spread'?1:MINSPAN, Math.min(hi, (view.b - view.a) * f));
    view.a = m - ns * frac; view.b = view.a + ns; clamp(); drawAll();
  }
  function series() {
    if (mode === 'disc') return [
      {k:'raw', label:'原始贴水', color:cv('--faint2')||'#aaa', w:1.4},
      {k:'rn',  label:'风险中性贴水', color:cv('--brand')||'#3b6fd4', w:2.1}];
    if (mode === 'spread') return [
      {k:'_sp', label:legB+'−'+legA+'(价差)',
       color:cv('--brand')||'#3b6fd4', w:2.1}];
    return [{k:'oi', label:'主力持仓量', color:cv('--brand')||'#3b6fd4', w:1.8}];
  }
  function niceStep(range, target) {
    if (!(range > 0)) return 1;
    var raw = range/target, mag = Math.pow(10, Math.floor(Math.log(raw)/Math.LN10));
    var nm = raw/mag, s = nm<=1?1:nm<=2?2:nm<=2.5?2.5:nm<=5?5:10;
    return s*mag;
  }
  function bounds(arr, i0, i1, extra) {
    var lo=Infinity, hi=-Infinity;
    for (var i=i0;i<=i1;i++){ var v=arr[i]; if(v===null||v===undefined) continue; if(v<lo)lo=v; if(v>hi)hi=v; }
    if (extra) extra.forEach(function(v){
      if(v===null||v===undefined||!isFinite(v)) return;
      if(v<lo)lo=v; if(v>hi)hi=v;
    });
    if(!isFinite(lo)||!isFinite(hi)){lo=0;hi=1;}
    var st=niceStep(hi-lo,5), mn=Math.floor(lo/st)*st, mx=Math.ceil(hi/st)*st;
    if(mx-mn<st) mx=mn+st;
    return {min:mn,max:mx,step:st};
  }
  // 时间轴刻度口径：近区间按月、远区间按年，移动端稀疏标注。
  function drawXAxis(ctx, w, h, X, i0, i1, padL, padR, padT, padB, ph) {
    var byMonth=(view.b-view.a)<90, last='', seen=0, yrStep=w<420?2:1;
    for(var i=i0;i<=i1;i++){
      var d=xday(i); if(!d) continue;
      var key=byMonth?d.slice(0,7):d.slice(0,4);
      // 近区间按月：跨月即打标（月初遇周末时不漏标）；远区间按年：1 月首交易日打标。
      var tick=byMonth?true:(d.slice(5,7)==='01'||i===i0);
      if(key!==last){ last=key;
        if(!byMonth||tick){ var show=byMonth||(seen++%yrStep===0);
          if(show){ var gx=X(i); ctx.fillStyle=cv('--faint2')||'#aaa';
            ctx.textAlign=i===i0?'left':(i===i1?'right':'center'); ctx.textBaseline='top';
            ctx.fillText(byMonth?key.slice(2).replace('-','/'):key,gx,h-padB+6);
            ctx.textAlign='center'; ctx.strokeStyle=cv('--line')||'#eee';
            ctx.beginPath();ctx.moveTo(gx+0.5,padT);ctx.lineTo(gx+0.5,padT+ph);ctx.stroke(); } } }
    }
  }
  function draw(target, tipEl, idx) {
    var w=target.clientWidth, h=target.clientHeight; if(!w||!h) return null;
    var dpr=window.devicePixelRatio||1, bw=Math.round(w*dpr), bh=Math.round(h*dpr);
    if(target.width!==bw||target.height!==bh){target.width=bw;target.height=bh;}
    var ctx=target.getContext('2d'); ctx.setTransform(dpr,0,0,dpr,0,0); ctx.clearRect(0,0,w,h);
    var padL=w<420?42:54, padR=mode==='spread'?46:12, padT=mode==='spread'?20:12, padB=26;
    var pw=w-padL-padR, ph=h-padT-padB;
    var hi=axisLen()-1; if(hi<0) hi=0;
    var i0=Math.max(0,Math.floor(view.a)), i1=Math.min(hi,Math.ceil(view.b));
    var refVals=(mode==='spread'&&D._ref)?[D._ref.mean,D._ref.mean+D._ref.std,D._ref.mean-D._ref.std]:null;
    var SS=series(), bd=bounds(D[SS[0].k],i0,i1,refVals);
    var X=function(i){return padL+pw*(i-view.a)/(view.b-view.a);};
    var Y=function(v){return padT+ph*(1-(v-bd.min)/(bd.max-bd.min));};
    // 双轴：左轴=价差（点，主曲线），右轴=现货/近月/远月点位（次曲线，弱化显示）。
    var PY=null, pbd=null, PL=null;
    if(mode==='spread'){
      var q1=bounds(D._spotS||[],i0,i1), q2=bounds(D._nearS||[],i0,i1), q3=bounds(D._farS||[],i0,i1);
      var plo=Math.min(q1.min,q2.min,q3.min), pup=Math.max(q1.max,q2.max,q3.max);
      var pst=niceStep(pup-plo,4), pmin=Math.floor(plo/pst)*pst, pmax=Math.ceil(pup/pst)*pst;
      if(pmax-pmin<pst)pmax=pmin+pst;
      pbd={min:pmin,max:pmax,step:pst};
      PY=function(v){return padT+ph*(1-(v-pmin)/(pmax-pmin));};
      PL=[
        {k:'_spotS',color:cv('--accent')||'#c8892b'},
        {k:'_nearS',color:cv('--under')||'#2e9e6b'},
        {k:'_farS',color:cv('--over')||'#d64545'}
      ];
    }
    function strokeSeries(arr, Yfn){
      ctx.beginPath();var started=false;
      for(var i=i0;i<=i1;i++){var v=arr[i];if(v===null||v===undefined){started=false;continue;}
        var px=X(i),py=Yfn(v);if(!started){ctx.moveTo(px,py);started=true;}else ctx.lineTo(px,py);}
      ctx.stroke();
    }
    ctx.font='10px -apple-system,system-ui,sans-serif'; ctx.lineWidth=1;
    // 分红集中期底纹（5-7月）
    ctx.fillStyle='rgba(200,137,43,0.07)';
    var runStart=-1;
    var isM4=function(i){ var d=xday(i); return !!d && d.slice(5,7) in {'05':1,'06':1,'07':1}; };
    for(var i=i0;i<=i1;i++){
      if(isM4(i)&&runStart<0) runStart=i;
      if((!isM4(i)||i===i1)&&runStart>=0){
        var xe=i===i1?X(i):X(i-1);
        ctx.fillRect(X(runStart),padT,Math.max(1,xe-X(runStart)),ph); runStart=-1;
      }
    }
    // 网格与刻度
    var stepN=Math.min(6,Math.round((bd.max-bd.min)/bd.step)+1);
    for(var g=0;g<=stepN;g++){
      var v=bd.min+(bd.max-bd.min)*g/stepN, gy=Y(v);
      ctx.strokeStyle=cv('--line')||'#eee'; ctx.beginPath(); ctx.moveTo(padL,gy+0.5); ctx.lineTo(w-padR,gy+0.5); ctx.stroke();
      ctx.fillStyle=cv('--faint2')||'#aaa'; ctx.textAlign='right'; ctx.textBaseline='bottom';
      ctx.fillText(v.toFixed(0)+(mode==='spread'?'点':'%'), padL-4, gy-2);
    }
    if(mode==='spread'&&pbd){
      // 右轴只画点位刻度，不铺满网格，避免抢主曲线视觉焦点。
      var pn=Math.min(5,Math.round((pbd.max-pbd.min)/pbd.step)+1);
      for(var r=0;r<=pn;r++){
        var rv=pbd.min+(pbd.max-pbd.min)*r/pn, ry=PY(rv);
        ctx.strokeStyle=cv('--line')||'#eee';ctx.beginPath();
        ctx.moveTo(w-padR,ry+0.5);ctx.lineTo(w-padR+4,ry+0.5);ctx.stroke();
        ctx.fillStyle=cv('--faint2')||'#aaa';ctx.textAlign='left';ctx.textBaseline='bottom';
        ctx.fillText(rv.toFixed(0),w-padR+6,ry-2);
      }
      ctx.textAlign='center';
    }
    // 时间轴
    drawXAxis(ctx,w,h,X,i0,i1,padL,padR,padT,padB,ph);
    if(mode==='spread'&&D._ref){
      // 历史均值 ±1σ 通道：来自当前合约组合的同一价差序列，缩放时保持可读。
      var refs=[
        {v:D._ref.mean+D._ref.std, label:'+1σ', color:'rgba(200,137,43,0.85)'},
        {v:D._ref.mean, label:'均值 '+D._ref.mean.toFixed(1), color:cv('--faint4')||'#888'},
        {v:D._ref.mean-D._ref.std, label:'-1σ', color:'rgba(200,137,43,0.85)'}
      ];
      ctx.setLineDash([5,4]); ctx.lineWidth=1;
      refs.forEach(function(R){
        var ry=Y(R.v); ctx.strokeStyle=R.color;
        ctx.beginPath();ctx.moveTo(padL,ry);ctx.lineTo(w-padR,ry);ctx.stroke();
        ctx.fillStyle=R.color;ctx.textAlign='right';ctx.textBaseline='bottom';
        ctx.fillText(R.label,w-padR-2,ry-2);
      });
      ctx.setLineDash([]); ctx.textAlign='center';
    }
    // 点位线先画且降透明度；价差线最后画并加粗，保证一个图里的主次分明。
    if(PL){
      ctx.globalAlpha=0.62; ctx.lineWidth=1.35;
      PL.forEach(function(S){ ctx.strokeStyle=S.color; strokeSeries(D[S.k],PY); });
      ctx.globalAlpha=1;
    }
    SS.forEach(function(S){
      if(mode==='spread'){
        ctx.globalAlpha=0.18; ctx.lineWidth=6; ctx.strokeStyle=S.color; strokeSeries(D[S.k],Y);
        ctx.globalAlpha=1;
      }
      ctx.strokeStyle=S.color; ctx.lineWidth=mode==='spread'?2.8:S.w; strokeSeries(D[S.k],Y);
    });
    if(mode!=='spread'){
      // 换月窗口点：小灰点标记
      ctx.fillStyle=cv('--faint4')||'#888';
      for(var i=i0;i<=i1;i++){ if(D.rw[i]){ ctx.beginPath();ctx.arc(X(i),padT+2,1.6,0,Math.PI*2);ctx.fill(); } }
    }
    // 十字线与读数
    if(idx>=i0&&idx<=i1){
      var hx=X(idx);
      ctx.strokeStyle=cv('--faint4')||'#888'; ctx.setLineDash([3,3]);
      ctx.beginPath();ctx.moveTo(hx,padT);ctx.lineTo(hx,padT+ph);ctx.stroke();ctx.setLineDash([]);
      SS.forEach(function(S){ var v=D[S.k][idx]; if(v!==null){ctx.beginPath();ctx.arc(hx,Y(v),mode==='spread'?3.6:3,0,Math.PI*2);ctx.fillStyle=S.color;ctx.fill();} });
      if(PL) PL.forEach(function(S){var v=D[S.k][idx];if(v!==null&&v!==undefined){ctx.beginPath();ctx.arc(hx,PY(v),2.2,0,Math.PI*2);ctx.fillStyle=S.color;ctx.fill();}});
      if(tipEl){
        var dIdx=xday(idx);
        var m4d=!!dIdx && (dIdx.slice(5,7)==='05'||dIdx.slice(5,7)==='06'||dIdx.slice(5,7)==='07');
        var rows=['<div class="pf-tip-d">'+dIdx+(mode!=='spread'&&D.rw[idx]?' · 换月窗口':'')+(m4d?' · 分红集中期':'')+'</div>'];
        var unit=mode==='spread'?' 点':'%';
        if(mode==='spread'){
          var meta=D._farMeta && D._farMeta[dIdx];
          var f1=function(v){return (v===null||v===undefined)?'—':v.toFixed(1);};
          rows.push('<div><i style="background:'+PL[0].color+'"></i>现货点位 <em>'+f1(D._spotS[idx])+'</em></div>');
          rows.push('<div><i style="background:'+PL[1].color+'"></i>近月点位 '+legA+' <em>'+f1(D._nearS[idx])+'</em></div>');
          rows.push('<div><i style="background:'+PL[2].color+'"></i>远月点位 '+legB+' <em>'+f1(D._farS[idx])+'</em></div>');
          SS.forEach(function(S){ var v=D[S.k][idx];
            rows.push('<div><i style="background:'+S.color+'"></i><b>'+S.label+'<em>'+(v===null?'—':(v>=0?'+':'')+v.toFixed(2)+unit)+'</em></b></div>'); });
          rows.push('<div>跨期年化 <em>'+(D._an[idx]>=0?'+':'')+D._an[idx].toFixed(2)+'%</em></div>');
          if(D._ref) rows.push('<div>均值 <em>'+D._ref.mean.toFixed(2)+' 点</em> · 通道 <em>'+(D._ref.mean-D._ref.std).toFixed(2)+' ~ '+(D._ref.mean+D._ref.std).toFixed(2)+' 点</em></div>');
          if(meta&&meta.days) rows.push('<div>远腿剩余 <em>'+meta.days+' 天</em></div>');
        } else {
          SS.forEach(function(S){ var v=D[S.k][idx];
            rows.push('<div><i style="background:'+S.color+'"></i>'+S.label+'<em>'+(v===null?'—':(v>=0?'+':'')+v.toFixed(2)+unit)+'</em></div>'); });
          rows.push('<div>近月合约 <em>'+D.near[idx]+'</em></div>');
          if(mode==='oi') rows.push('<div>持仓量 <em>'+D.oi[idx].toFixed(0)+'</em></div>');
        }
        tipEl.innerHTML=rows.join(''); tipEl.style.display='block';
        var tw=tipEl.offsetWidth||150, left=hx+12; if(left+tw>w-4)left=hx-tw-12;
        tipEl.style.left=Math.max(4,left)+'px'; tipEl.style.top=Math.max(4,padT+4)+'px';
      }
    } else if(tipEl) tipEl.style.display='none';
    return {padL:padL,pw:pw,padT:padT,ph:ph};
  }
  var g1=null,g2=null;
  function drawAll(){ var a=active(); g1=draw(canvas,tip,a); if(fs&&!fs.hidden)g2=draw(fsCanvas,fsTip,a); }
  function idxPx(px,g){ return Math.round(view.a+(px-g.padL)/g.pw*(view.b-view.a)); }
  function bind(c,gf,isFs,noFs){
    var t=null;
    c.addEventListener('mousemove',function(e){if(t)return;var r=c.getBoundingClientRect();hover=idxPx(e.clientX-r.left,gf());drawAll();});
    c.addEventListener('mouseleave',function(){hover=-1;drawAll();});
    c.addEventListener('click',function(e){if(t&&t.moved)return;var r=c.getBoundingClientRect();pinned=Math.max(0,Math.min(axisLen()-1,idxPx(e.clientX-r.left,gf())));hover=-1;if(!isFs&&!noFs&&fs&&fs.hidden){fs.hidden=false;document.body.style.overflow='hidden';}drawAll();});
    c.addEventListener('dblclick',function(e){e.preventDefault();resetView();drawAll();});
    c.addEventListener('wheel',function(e){e.preventDefault();var r=c.getBoundingClientRect(),g=gf();zoom(g?Math.max(0,Math.min(1,(e.clientX-r.left-g.padL)/g.pw)):0.5,e.deltaY>0?1.18:1/1.18);},{passive:false});
    c.addEventListener('touchstart',function(e){
      if(e.touches.length===1)t={mode:'pan',x:e.touches[0].clientX,moved:false};
      else if(e.touches.length===2){var a=e.touches[0],b=e.touches[1];t={mode:'pinch',dist:Math.hypot(a.clientX-b.clientX,a.clientY-b.clientY),moved:true};}
    },{passive:true});
    c.addEventListener('touchmove',function(e){
      if(!t)return;e.preventDefault();var g=gf();if(!g)return;
      if(t.mode==='pinch'&&e.touches.length===2){var a=e.touches[0],b=e.touches[1],dist=Math.hypot(a.clientX-b.clientX,a.clientY-b.clientY),r=c.getBoundingClientRect();
        zoom(Math.max(0,Math.min(1,((a.clientX+b.clientX)/2-r.left-g.padL)/g.pw)),t.dist/dist);t.dist=dist;}
      else if(t.mode==='pan'&&e.touches.length===1){var dx=e.touches[0].clientX-t.x;if(Math.abs(dx)>3)t.moved=true;
        view.a+=-dx/g.pw*(view.b-view.a);view.b=view.a+(view.b-view.a);clamp();drawAll();t.x=e.touches[0].clientX;}
    },{passive:false});
    c.addEventListener('touchend',function(e){if(e.touches.length===0)setTimeout(function(){t=null;},60);},{passive:true});
  }
  bind(canvas,function(){return g1;},false);
  // 标签切换
  Array.prototype.forEach.call(document.querySelectorAll('[data-st-mode]'),function(btn){
    btn.addEventListener('click',function(){
      mode=btn.getAttribute('data-st-mode');
      Array.prototype.forEach.call(document.querySelectorAll('[data-st-mode]'),function(b){b.classList.toggle('on',b===btn);});
      var sub=document.getElementById('stSpreadSel'); if(sub)sub.hidden=(mode!=='spread');
      var lg=document.getElementById('stLegend'); if(lg)lg.hidden=(mode!=='spread');
      var hint=document.getElementById('stHint');
      if(hint)hint.textContent=(mode==='disc'?'原始贴水 vs 风险中性贴水（剔除分红 q 与无风险利率 r） · 灰点为换月窗口 · 黄底为分红集中期(5-7月)':
        mode==='spread'?'价差曲线（远−近，点，左轴·粗线） · 现货/近月/远月为右轴细线 · 灰虚线=均值，橙虚线=±1σ · 起点为远腿挂牌首日':
        '主力（近月）合约持仓量随到期迁移，观察主力换月时点');
      if(mode==='spread'){calcSpread();syncRange();}
      resetView(); drawAll();
    });
  });
  var legAEl=document.getElementById('stLegA'), legBEl=document.getElementById('stLegB');
  function syncRange(){
    var rng=document.getElementById('stRange');
    if(rng) rng.textContent = SD.length ? ('起始 '+CT[legB].first+' · 至 '+SD[SD.length-1]) : '该组合无共同报价';
  }
  function syncLegs() {
    legA=legAEl.value; legB=legBEl.value;
    // 远腿到期必须晚于近腿；非法时自动纠正
    var expA=CT[legA]?CT[legA].exp:'', expB=CT[legB]?CT[legB].exp:'';
    if(legA===legB || expB<=expA){
      Array.prototype.forEach.call(legBEl.options,function(o){o.disabled=CT[o.value]?CT[o.value].exp<=expA:false;});
      var pick=null;
      Array.prototype.some.call(legBEl.options,function(o){if(!o.disabled){pick=o.value;return true;}return false;});
      if(pick){legB=pick;legBEl.value=pick;}
    }
    Array.prototype.forEach.call(legBEl.options,function(o){o.disabled=CT[o.value]?CT[o.value].exp<=expA:false;});
    var ln=document.getElementById('stLegendNear'), lf=document.getElementById('stLegendFar');
    if(ln) ln.textContent=legA; if(lf) lf.textContent=legB;
    calcSpread(); syncRange(); drawAll();
  }
  if(legAEl&&legBEl){legAEl.addEventListener('change',syncLegs);legBEl.addEventListener('change',syncLegs);}
  if(fs&&fsCanvas){
    canvas.style.cursor='crosshair';fsCanvas.style.cursor='crosshair';
    var close=function(){fs.hidden=true;document.body.style.overflow='';};
    document.getElementById('stFsClose').addEventListener('click',close);
    document.getElementById('stFsReset').addEventListener('click',function(){resetView();drawAll();});
    fs.addEventListener('click',function(e){if(e.target===fs)close();});
    document.addEventListener('keydown',function(e){if(e.key==='Escape'&&!fs.hidden)close();});
    bind(fsCanvas,function(){return g2;},true);
  }
  window.addEventListener('resize',drawAll);
  if(legAEl&&legBEl){ legA=legAEl.value; legB=legBEl.value; calcSpread(); syncRange(); }
  drawAll();
  window.addEventListener('load',drawAll);
})();
"""

STRUCT_CSS = """
<style>
.st-panel{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:16px 20px;margin-bottom:18px;box-shadow:var(--shadow)}
.st-head{font-size:13.5px;font-weight:600;margin-bottom:10px;color:var(--ink)}
.st-head span{font-weight:400;color:var(--muted);font-size:11.5px;margin-left:6px}
.st-stats{display:flex;gap:20px;flex-wrap:wrap;margin-bottom:10px}
.st-stats>div{display:flex;flex-direction:column;gap:2px}
.st-stats span{font-size:11px;color:var(--muted)}
.st-stats b{font-size:15px;font-weight:600;font-variant-numeric:tabular-nums}
.st-tabs{display:flex;gap:6px;flex-wrap:wrap;margin-bottom:6px}
.st-tabs button{background:var(--track);color:var(--muted);border:1px solid var(--line);border-radius:8px;padding:5px 11px;font-size:11.5px;cursor:pointer}
.st-tabs button.on{background:var(--brand);color:#fff;border-color:var(--brand)}
.st-sub{display:flex;gap:6px;margin-bottom:6px;flex-wrap:wrap;align-items:center;max-width:100%}
.st-sub button{background:transparent;color:var(--muted);border:1px solid var(--line);border-radius:6px;padding:3px 9px;font-size:11px;cursor:pointer}
.st-sub button.on{color:var(--brand);border-color:var(--brand);font-weight:600}
.st-sub[hidden]{display:none}
.st-sub label{display:inline-flex;align-items:center;gap:4px;color:var(--muted);font-size:11px;white-space:nowrap}
.st-sub select{background:var(--card);color:var(--strong);border:1px solid var(--line);border-radius:6px;padding:3px 6px;font-size:11px;cursor:pointer;max-width:88px}
.st-range{color:var(--faint2);font-size:10px;flex-basis:100%;font-variant-numeric:tabular-nums;white-space:nowrap}
.st-chart{margin:4px 0 2px;position:relative}
.st-chart canvas{display:block;width:100%;height:240px;touch-action:none}
.st-chart[hidden]{display:none}
.st-legend{display:flex;gap:12px;flex-wrap:wrap;font-size:11px;color:var(--muted);margin:10px 0 2px}
.st-legend i{display:inline-block;width:14px;height:2px;vertical-align:middle;margin:0 5px 2px 0}
.st-legend b{font-weight:500;color:var(--strong)}
.st-hint{color:var(--faint2);font-size:10px;margin:2px 0 4px;line-height:1.5}
.st-note{color:var(--faint2);font-size:10.5px;margin-top:10px;font-variant-numeric:tabular-nums;line-height:1.65}
.st-fs{position:fixed;inset:0;z-index:9999;background:var(--bg);display:flex;flex-direction:column;padding:14px 18px 18px}
.st-fs[hidden]{display:none}
.st-fs-bar{display:flex;align-items:center;justify-content:space-between;font-size:13px;font-weight:600;color:var(--ink);padding-bottom:10px}
.st-fs-bar>span{margin-right:auto}
.st-fs-bar button{background:var(--track);color:var(--strong);border:1px solid var(--line);border-radius:8px;padding:5px 12px;font-size:12px;cursor:pointer;margin-left:8px}
.st-fs-body{flex:1;position:relative;min-height:0}
.st-fs-body canvas{display:block;width:100%;height:100%}
@media(max-width:480px){.st-panel{padding:14px}.st-stats{gap:12px}.st-stats b{font-size:14px}.st-chart canvas{height:230px}.st-fs{padding:10px}}
</style>
"""


def render_structure_block(st):
    """生成跨期结构板块：贴水对比 / 跨期价差曲线 / 持仓量三视图。"""
    if not st:
        return ""
    # 具体合约下拉：按到期排序，默认选最近四个活跃合约（当月/下月/当季/隔季）。
    bars = st.get("bars") or {}
    contracts = _contract_map(bars)
    contracts_json = json.dumps(contracts, ensure_ascii=False, separators=(",", ":"))
    stats_json = _spread_stats_payload(contracts)
    codes = sorted((c for c, v in bars.items() if v), key=lambda c: _contract_expiry(c))
    recent = codes[-4:] if len(codes) >= 4 else codes
    def opts(sel):
        return "".join('<option value="%s"%s>%s</option>' % (
            c, " selected" if c == sel else "", c) for c in codes)
    near0 = recent[0] if recent else ""
    far0 = recent[-1] if len(recent) >= 2 else ""
    chart = (
        '<div class="st-tabs">'
        '<button type="button" data-st-mode="spread" class="on">跨期价差曲线</button>'
        '<button type="button" data-st-mode="disc">贴水时序对比</button>'
        '<button type="button" data-st-mode="oi">持仓量迁移</button></div>'
        '<div class="st-sub" id="stSpreadSel">'
        '<label>近腿 <select id="stLegA">' + opts(near0) + '</select></label>'
        '<label>远腿 <select id="stLegB">' + opts(far0) + '</select></label>'
        '<span class="st-range" id="stRange"></span></div>'
        '<div class="st-legend" id="stLegend">'
        '<span><i style="background:var(--brand);height:3px"></i><b>价差（左轴·粗）</b></span>'
        '<span><i style="background:var(--accent)"></i>现货 000905</span>'
        '<span><i style="background:var(--under)"></i>近月 <b id="stLegendNear">' + near0 + '</b></span>'
        '<span><i style="background:var(--over)"></i>远月 <b id="stLegendFar">' + far0 + '</b></span></div>'
        '<div class="st-chart"><canvas id="stCanvas" role="img" aria-label="跨期价差与现货、近远月点位曲线"></canvas>'
        '<div class="pf-tip" id="stTip"></div></div>'
        '<div class="st-hint" id="stHint">价差曲线（远−近，点，左轴·粗线） · 现货/近月/远月为右轴细线 · 灰虚线=均值，橙虚线=±1σ · 起点为远腿挂牌首日</div>'
        '<div class="st-hint">价差 = 远腿收盘 − 近腿收盘；右轴为当日现货与近/远月点位。点击曲线看日期、三条点位、价差与年化；均值与 ±1σ 随组合重算。</div>'
        '<div class="st-fs" id="stFs" hidden>'
        '<div class="st-fs-bar"><span>IC 跨期结构 · 全屏</span>'
        '<button type="button" id="stFsReset">复位</button>'
        '<button type="button" id="stFsClose">关闭 ✕</button></div>'
        '<div class="st-fs-body"><canvas id="stFsCanvas"></canvas><div class="pf-tip" id="stFsTip"></div></div></div>'
        '<script type="application/json" id="stData">' + _structure_payload(st) + '</script>'
        '<script type="application/json" id="stContracts">' + contracts_json + '</script>'
        '<script type="application/json" id="stSpreadStats">' + stats_json + '</script>'
        '<script>' + STRUCT_JS + '</script>'
    )
    return (
        '<section class="st-panel">'
        '<div class="st-head">IC 跨期结构 <span>当月 / 下月 / 下季真实合约 · 逐日自算</span></div>'
        '<div class="st-stats">'
        '<div><span>风险中性贴水均值</span><b style="color:var(--brand)">{rn:+.2f}%</b></div>'
        '<div><span>当月−下月年化</span><b>{a1:+.2f}%</b></div>'
        '<div><span>当月−下季年化</span><b>{aq:+.2f}%</b></div>'
        '<div><span>常态交易日</span><b>{nd} 天</b></div>'
        '<div><span>换月窗口</span><b>{rd} 天</b></div>'
        '</div>'
        '{chart}'
        '<div class="st-note">口径：风险中性贴水 = 原始年化贴水 − (q−r)；'
        'q={q:.1f}%（中证500 年化股息率<b>假设值</b>，可配置）、r={r:.1f}%（无风险利率假设）。'
        '跨期年化用<b>远月合约剩余天数</b>折算，避免近月到期衰减放大。'
        '换月窗口 = 当月到期前 {rw} 天，价差快速收敛，已从均值样本剔除。'
        '黄底为 5–7 月分红集中期，常数 q 无法刻画其季节性，需单独判断。'
        '贴水时序区间 {start} → {end}（{pts} 个交易日）；价差图起点随所选远月合约挂牌日，见图上标注。'
        '价差通道 = 当前所选合约组合价差全样本均值 ±1 倍总体标准差，随组合切换重算。'
        '同一图内价差用左轴（点），现货与近/远月点位用右轴（点），共用所选合约与日期轴；现货为中证 500 指数点位。'
        '不构成投资建议</div>'
        '</section>'
    ).format(
        rn=st["rn_mean"], a1=st["ann_1m_mean"], aq=st["ann_q_mean"],
        nd=st["normal_days"], rd=st["roll_days"], q=st["q"], r=st["r"],
        rw=st["roll_window"], start=st["start"], end=st["end"],
        pts=st["points"], chart=chart)
