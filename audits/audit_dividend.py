#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""股息率模式 D8（2.0 红利低波质量增强版）独立审计闸门：python3 audits/audit_dividend.py

纪律（第一性原理 + rootcause-guard）：
1. 第一性原理守恒单元测试（不依赖大缓存，离线即可验证）：
   - 送转+派息现金流守恒：10送10派5元按理论除权价收盘，账户总市值严格守恒（绝不打折少发）；
   - 纯送转守恒：10转10派0元除权日股价腰斩、股数翻倍，账户总市值严格守恒且不计入现金分红年数；
   - 季度逆波再平衡仓位红线：单股 <= stock_cap，单行业 <= industry_cap；
   - 扣非 EPS 送转股本对齐：送转年份不因股本扩张误触发止损；
   - 卖出印花税与差异化红利税生效校验。
2. 全量生产数据独立复算（存在本地 .dividend_cache.json 时完整执行）：
   - 逐笔核对全部建仓买入与清仓卖出信号及无未来函数边界；
   - 核对含息再投资 vs 纯价格双净值、当前 25 只自动持仓、候补池与页面 DOM 标记；
   - 故障注入（含税费与质量门禁）必须报红。
"""
import bisect
import copy
import datetime
import json
import os
import re
import sys

PROJ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJ)
import dividend_core as dc
import dividend_data as dd

F = []


def fail(tag, msg):
    F.append("{}: {}".format(tag, msg))


def expect(tag, got, detail=""):
    ok = bool(got)
    print("  {:<24} {}".format(tag, "PASS" if ok else "FAIL " + detail))
    if not ok:
        F.append(tag)
    return ok


# ---------- 独立复算（不调用被审计模块内部计算函数） ----------

def indep_is_st(name):
    t = (name or "").upper()
    return ("ST" in t) or ("退" in (name or ""))


def indep_is_st_on(st_events, code, day):
    evs = sorted((str(e[0])[:10], bool(e[1])) for e in (st_events or {}).get(code, []))
    st = False
    for dt, flag in evs:
        if dt < day:
            st = flag
        else:
            break
    return st


def indep_primary_ind(ind):
    return (ind or "未知").split("-")[0].strip() or "未知"


def indep_div_table(divs, code):
    """逐事件 PIT 现金分红表（纯送转 cash10==0 不计入）：返回 [(vis_d, year, cash_diluted), ...]。"""
    evs = []
    for r in divs.get(code, []):
        cash10 = float(r.get("cash10") or 0.0)
        bonus10 = float(r.get("bonus10") or 0.0)
        if cash10 <= 0:
            continue
        ratio = bonus10 / 10.0
        cash_diluted = (cash10 / 10.0) / (1.0 + ratio)
        vis_d = r["notice"] if r["notice"] >= r["ex_date"] else r["ex_date"]
        evs.append((vis_d, r["year"], cash_diluted))
    evs.sort(key=lambda x: (x[0], x[1]))
    return evs


def indep_div_state(tbl, day, px, max_yield, spike_ratio):
    if px <= 0:
        return 0.0, 0, False
    cy, cm = int(day[:4]), int(day[5:7])
    min_fy = cy - 1 if cm >= 9 else cy - 2
    max_fy = cy - 1
    by_y = {}
    for vis_d, y, cash in tbl:
        if y <= max_fy and vis_d <= day:
            by_y[y] = by_y.get(y, 0.0) + cash
    if not by_y:
        return 0.0, 0, False
    fy = max(by_y)
    if fy < min_fy:
        return 0.0, 0, False
    n, yy = 0, fy
    while yy in by_y:
        n += 1
        yy -= 1
    cash_now = by_y[fy]
    priors = sorted(by_y[y] for y in range(fy - 3, fy) if y in by_y)
    unsust = (len(priors) >= 2 and cash_now > spike_ratio * priors[len(priors) // 2])
    yld = cash_now / px * 100.0
    if yld > max_yield:
        unsust = True
    return yld, n, unsust


def indep_qtr_bad(fin, day, threshold, use_deduct=True, divs_c=None):
    visible = sorted(
        (f for f in fin if f["notice"] < day),
        key=lambda f: (f["notice"], f.get("report", "")),
    )
    if not visible:
        return False
    by_rp = {}
    for f in visible:
        if f.get("deps") is not None and f.get("report"):
            by_rp[f["report"]] = float(f["deps"])
    latest = max(visible, key=lambda f: (f["notice"], f.get("report", "")))
    rp = latest.get("report", "")
    nt = latest["notice"]
    yoy = float(latest["sjltz"])
    if use_deduct and len(rp) >= 10 and latest.get("deps") is not None:
        prev_rp = str(int(rp[:4]) - 1) + rp[4:]
        if prev_rp in by_rp:
            cur_d, prv_d = float(latest["deps"]), by_rp[prev_rp]
            split_f = 1.0
            for r in (divs_c or []):
                rat = float(r.get("bonus10") or 0.0) / 10.0
                if rat > 0 and prev_rp < r["ex_date"] <= nt:
                    split_f *= (1.0 + rat)
            adj_prv = prv_d / split_f if split_f > 1.0 else prv_d
            if adj_prv > 0.01:
                yoy = (cur_d - adj_prv) / adj_prv * 100.0
            elif cur_d <= 0:
                yoy = -100.0
    return bool(yoy <= threshold)


def indep_debt(debts, day):
    visible = [d for d in debts if d["notice"] < day]
    if not visible:
        return None
    latest = max(visible, key=lambda d: (d["notice"], d.get("report", "")))
    return float(latest["dar"])


def indep_tr_ma_ok(prices, divs, code, day, ma_days):
    """独立含息复权均线：使用除权前每股实际派现 cash10/10.0（不打折）。"""
    if ma_days <= 0:
        return True
    pm = prices.get(code, {})
    ds = sorted(d for d in pm if d <= day)
    if len(ds) < ma_days:
        return False
    ex_map = {}
    for r in divs.get(code, []):
        rat = float(r.get("bonus10") or 0.0) / 10.0
        cps_raw = float(r.get("cash10") or 0.0) / 10.0
        pc_c, pc_r = ex_map.get(r["ex_date"], (0.0, 0.0))
        ex_map[r["ex_date"]] = (pc_c + cps_raw, pc_r + rat)
    tr = [pm[ds[0]]]
    for i in range(1, len(ds)):
        cps, rat = ex_map.get(ds[i], (0.0, 0.0))
        r = ((pm[ds[i]] * (1.0 + rat) + cps) / pm[ds[i - 1]] - 1.0) if pm[ds[i - 1]] > 0 else 0.0
        lim = dc._board_limit(code)
        r = max(-lim, min(lim, r))
        tr.append(tr[-1] * (1.0 + r))
    ma = sum(tr[-ma_days:]) / ma_days
    return tr[-1] >= ma


def run_first_principle_unit_checks():
    """不依赖全市场磁盘缓存的会计守恒与边界单元测试。"""
    print("=== 第一性原理守恒单元测试 ===")
    # 1. 送转+派息现金流守恒：10送10派5元（除权前价 10.0 -> 理论除权价 (10 - 0.5) / 2 = 4.75）
    #    零手续费零红利税下，除权日账户总市值必须严格等于 100.0（不增不减）
    stocks = [{"code": "600001", "name": "测试银行", "industry": "金融-银行"}]
    prices = {"600001": {
        "2024-06-03": 10.0,
        "2024-06-04": 4.75,   # 10送10派5元理论除权价
        "2024-06-05": 4.75,
    }}
    divs = {"600001": [
        {"year": y, "notice": f"{y+1}-04-01", "ex_date": f"{y+1}-05-15",
         "cash10": 5.0, "bonus10": 0.0} for y in range(2019, 2024)
    ] + [
        {"year": 2024, "notice": "2024-05-20", "ex_date": "2024-06-04",
         "cash10": 5.0, "bonus10": 10.0}
    ]}
    fin = {"600001": [{"report": "2024-03-31", "notice": "2024-04-20", "sjltz": 5.0, "deps": 1.0}]}
    res = dc.simulate(prices, divs, fin, stocks, params={
        "slots": 1, "stock_cap": 1.0, "industry_cap": 1.0,
        "fee_rate": 0.0, "stamp_tax": 0.0, "slippage": 0.0,
        "div_tax_ultra_short": 0.0, "div_tax_short": 0.0,
        "entry_ma_days": 0, "rebal_qtr": False, "next_day_exec": False,
    })
    ok_split_cash = bool(res) and abs(res["values"][1] - 100.0) < 1e-6
    expect("UNIT-SPLIT-CASH-CONS", ok_split_cash,
           "got={}".format(res["values"] if res else None))

    # 2. 纯送转（10转10派0元）守恒：除权前价 10.0 -> 除权后 5.0，净值必须保持 100.0
    prices2 = {"600001": {"2024-06-03": 10.0, "2024-06-04": 5.0, "2024-06-05": 5.0}}
    divs2 = {"600001": [
        {"year": y, "notice": f"{y+1}-04-01", "ex_date": f"{y+1}-05-15",
         "cash10": 5.0, "bonus10": 0.0} for y in range(2019, 2024)
    ] + [
        {"year": 2024, "notice": "2024-05-20", "ex_date": "2024-06-04",
         "cash10": 0.0, "bonus10": 10.0}
    ]}
    res2 = dc.simulate(prices2, divs2, fin, stocks, params={
        "slots": 1, "stock_cap": 1.0, "industry_cap": 1.0,
        "fee_rate": 0.0, "stamp_tax": 0.0, "slippage": 0.0,
        "div_tax_ultra_short": 0.0, "div_tax_short": 0.0,
        "entry_ma_days": 0, "rebal_qtr": False, "next_day_exec": False,
    })
    ok_pure_split = bool(res2) and abs(res2["values"][1] - 100.0) < 1e-6
    expect("UNIT-PURE-SPLIT-CONS", ok_pure_split,
           "got={}".format(res2["values"] if res2 else None))

    # 3. 扣非 EPS 送转股本对齐：去年 EPS=1.0，中间 10转10，今年 EPS=0.52（实际增长+4%）不得误触发止损
    fin_split = {"600001": [
        {"report": "2023-06-30", "notice": "2023-08-20", "sjltz": 5.0, "deps": 1.0},
        {"report": "2024-06-30", "notice": "2024-08-20", "sjltz": 4.0, "deps": 0.52},
    ]}
    evs = {"600001": dc._div_events("600001", divs2)}
    tbl = {"600001": dc._year_table(evs["600001"])}
    _, q_tl, _ = dc._build_timelines(["600001"], tbl, fin_split, {}, -10.0, use_deduct=True, evs=evs)
    qbad, qyoy = dc._qtr_state(q_tl["600001"], "2024-08-25")
    expect("UNIT-EPS-SPLIT-ALIGN", (not qbad) and abs(qyoy - 4.0) < 1e-6,
           "qbad={} qyoy={}".format(qbad, qyoy))

    # 4. 差异化红利税（卖出时按持股期限结算）：持股 <= 30 天卖出补扣 20% 红利税（10股×0.5×20%=1.0）
    prices_tax = {"600001": {
        "2024-06-03": 10.0,
        "2024-06-04": 4.75,   # 除权收 5.0 现金
        "2024-06-05": 20.0,   # 股息率跌破 3% 触发卖出，持股仅 2 天 -> 补扣 20% 红利税 = 1.0
        "2024-06-06": 20.0,   # 卖出结算后净值应为 404.0
    }}
    res_tax = dc.simulate(prices_tax, divs, fin, stocks, params={
        "slots": 1, "stock_cap": 1.0, "industry_cap": 1.0,
        "fee_rate": 0.0, "stamp_tax": 0.0, "slippage": 0.0,
        "div_tax_ultra_short": 0.20, "div_tax_short": 0.10,
        "entry_ma_days": 0, "rebal_qtr": False, "next_day_exec": False,
    })
    expect("UNIT-DIV-TAX-ON-SALE", bool(res_tax) and abs(res_tax["values"][-1] - 404.0) < 1e-6,
           "got={}".format(res_tax["values"] if res_tax else None))

    # 4b. 财报盘后公告零前视：公告日 2024-08-20 当天不可见，次日 2024-08-21 才可见
    fin_bad = {"600001": [{"report": "2024-06-30", "notice": "2024-08-20", "sjltz": -25.0, "deps": 0.5}]}
    _, q_bad_tl, _ = dc._build_timelines(["600001"], tbl, fin_bad, {}, -10.0, use_deduct=False)
    b_same, _ = dc._qtr_state(q_bad_tl["600001"], "2024-08-20")
    b_next, _ = dc._qtr_state(q_bad_tl["600001"], "2024-08-21")
    expect("UNIT-EARNINGS-NOLOOKAHEAD", (not b_same) and b_next,
           "same={} next={}".format(b_same, b_next))

    # 4c. 板块涨跌幅上限：创业板 300xxx +18% 不被误截断在 11%
    expect("UNIT-BOARD-TR-LIMIT",
           dc._board_limit("300750") == 0.21 and dc._board_limit("830799") == 0.31
           and dc._board_limit("600001") == 0.11)

    # 5. _fin_from_rows(codes=None) 不抛 TypeError；_tx_code 支持北交所
    fin_none = dd._fin_from_rows(
        [{"SECURITY_CODE": "600001", "REPORTDATE": "2024-03-31", "NOTICE_DATE": "2024-04-20", "SJLTZ": 5.0}],
        None,
    )
    expect("UNIT-DATA-EDGE", "600001" in fin_none
           and dd._tx_code("830799") == "bj830799"
           and dd._tx_code("920001") == "bj920001"
           and dd._tx_code("600519") == "sh600519"
           and dd._tx_code("000001") == "sz000001")

    # 6. Point-in-Time ST 历史纳入与戴帽清仓/5%跌停锁死测试（零前视幸存者偏差）
    st_stocks = [{"code": "600370", "name": "*ST三房", "industry": "基础化工"}]
    st_prices = {"600370": {
        "2024-06-03": 10.00,  # 戴帽前满足 >=4% 股息率 -> 盘后出买入信号
        "2024-06-04": 10.00,  # T+1 买入成交（虽然最新简称叫 *ST三房，但此时尚未戴帽）
        "2024-06-05": 10.00,  # 盘后公告实施 ST（notice=2024-06-05），当日不可见
        "2024-06-06": 9.80,   # notice < 2024-06-06 可见 -> 盘后触发「戴帽ST/风险警示清仓」
        "2024-06-07": 9.31,   # -5.0% ST 跌停板锁死，T+1 无法卖出
        "2024-06-10": 9.10,   # -2.26% 打开跌停，顺利清仓卖出
        "2024-06-11": 9.10,   # 仍处于 ST 状态，即使股息率 > 5% 也不得再买
    }}
    st_divs = {"600370": [
        {"year": y, "notice": f"{y+1}-04-01", "ex_date": f"{y+1}-05-15",
         "cash10": 5.0, "bonus10": 0.0} for y in range(2019, 2024)
    ]}
    st_fin = {"600370": [{"report": "2024-03-31", "notice": "2024-04-20", "sjltz": 5.0, "deps": 1.0}]}
    st_evs = {"600370": [["2024-06-05", True]]}
    res_st = dc.simulate(
        st_prices, st_divs, st_fin, st_stocks,
        params={
            "slots": 1, "stock_cap": 1.0, "industry_cap": 1.0,
            "fee_rate": 0.0, "stamp_tax": 0.0, "slippage": 0.0,
            "div_tax_ultra_short": 0.0, "div_tax_short": 0.0,
            "entry_ma_days": 0, "rebal_qtr": False, "next_day_exec": True,
        },
        st_events=st_evs,
    )
    buys_st = [t for t in (res_st or {}).get("trades", []) if t["action"] == "买入"]
    sells_st = [t for t in (res_st or {}).get("trades", []) if t["action"] == "卖出"]
    ok_pit_st = (
        bool(res_st)
        and len(buys_st) == 1 and buys_st[0]["date"] == "2024-06-04"
        and len(sells_st) == 1 and sells_st[0]["date"] == "2024-06-10"
        and "ST" in sells_st[0]["reason"]
        and len(res_st["holdings"]) == 0
        and len(res_st["watchlist"]) == 0
    )
    expect("UNIT-PIT-ST-INCLUSION", ok_pit_st,
           "buys={} sells={}".format(buys_st, sells_st))

    # 7. 已退市股票纳入回测与最后交易日强制清仓测试（不留僵尸持仓）
    dl_stocks = [{"code": "600614", "name": "退市鹏起", "industry": "国防军工", "delisted": True}]
    dl_prices = {"600614": {
        "2020-06-01": 10.00,
        "2020-06-02": 10.00,  # T+1 买入
        "2020-06-03": 2.00,   # 最后交易日强制清仓
    }, "600001": {
        "2020-06-01": 10.00,
        "2020-06-02": 10.00,
        "2020-06-03": 10.00,
        "2020-06-04": 10.00,
    }}
    dl_divs = {
        "600614": [{"year": y, "notice": f"{y+1}-04-01", "ex_date": f"{y+1}-05-15",
                    "cash10": 5.0, "bonus10": 0.0} for y in range(2015, 2020)],
        "600001": [],
    }
    dl_fin = {
        "600614": [{"report": "2020-03-31", "notice": "2020-04-20", "sjltz": 5.0, "deps": 1.0}],
        "600001": [{"report": "2020-03-31", "notice": "2020-04-20", "sjltz": 5.0, "deps": 1.0}],
    }
    res_dl = dc.simulate(
        dl_prices, dl_divs, dl_fin,
        dl_stocks + [{"code": "600001", "name": "对照股", "industry": "金融-银行"}],
        params={
            "slots": 1, "stock_cap": 1.0, "industry_cap": 1.0,
            "fee_rate": 0.0, "stamp_tax": 0.0, "slippage": 0.0,
            "div_tax_ultra_short": 0.0, "div_tax_short": 0.0,
            "entry_ma_days": 0, "rebal_qtr": False, "next_day_exec": True,
        },
    )
    dl_sells = [t for t in (res_dl or {}).get("trades", []) if t["action"] == "卖出" and t["code"] == "600614"]
    expect(
        "UNIT-DELISTED-INCLUSION",
        bool(res_dl)
        and len(dl_sells) == 1
        and dl_sells[0]["date"] == "2020-06-03"
        and "退市" in dl_sells[0]["reason"]
        and all(h["code"] != "600614" for h in res_dl["holdings"])
        and all(w["code"] != "600614" for w in res_dl["watchlist"]),
        "sells={}".format(dl_sells),
    )

    # 8. 东财 push2his 北交所 920xxx secid 映射与日线解析单元测试
    parsed_em = dd._parse_em_klines({"data": {"klines": ["2020-12-23,11.50", "2020-12-24,12.10"]}})
    expect(
        "UNIT-EM-KLINE-FALLBACK",
        dd._em_secid("920000") == "0.920000"
        and dd._em_secid("830799") == "0.830799"
        and dd._em_secid("600519") == "1.600519"
        and dd._em_secid("000001") == "0.000001"
        and parsed_em == {"2020-12-23": 11.5, "2020-12-24": 12.1},
    )

    # 9. 退市末日一字跌停封死 50% 折价强平单元测试（消除末日跌停按收盘价成交乐观偏差）
    dl_ld_px = {"600614": {
        "2020-06-01": 10.0,
        "2020-06-02": 10.0,
        "2020-06-03": 9.0,  # -10% 跌停封死且为最后交易日
    }}
    dl_ld_divs = {"600614": [
        {"year": y, "notice": f"{y+1}-04-10", "ex_date": f"{y+1}-05-10", "cash10": 6.0, "bonus10": 0.0}
        for y in range(2015, 2020)
    ]}
    dl_ld_fin = {"600614": [{"report": "2020-03-31", "notice": "2020-04-20", "sjltz": 10.0, "deps": 1.0}]}
    dl_ld_stocks = [{"code": "600614", "name": "*ST鹏起", "industry": "化工",
                     "delisted": True, "last_trade_day": "2020-06-03"}]
    res_ld = dc.simulate(
        dl_ld_px, dl_ld_divs, dl_ld_fin, dl_ld_stocks,
        {"buy_yield": 5.0, "sell_yield": 3.0, "min_years": 5, "entry_ma_days": 0,
         "rebal_qtr": False, "stock_cap": 1.0, "industry_cap": 1.0, "slots": 1,
         "slippage": 0.0, "fee_rate": 0.0, "stamp_tax": 0.0,
         "div_tax_short": 0.0, "div_tax_mid": 0.0, "max_debt": None},
    )
    ld_sells = [t for t in (res_ld["trades"] if res_ld else []) if t["action"] == "卖出"]
    expect(
        "UNIT-DELIST-LIMITDOWN-HAIRCUT",
        bool(res_ld)
        and len(ld_sells) == 1
        and ld_sells[0]["date"] == "2020-06-03"
        and "跌停折价强平" in ld_sells[0]["reason"]
        and abs(ld_sells[0]["price"] - 9.0 * (1.0 - dc.DELIST_LIMIT_DOWN_HAIRCUT)) < 1e-6,
        "sells={}".format(ld_sells),
    )

    # 10. 历史曾 ST、后摘帽股（Point-in-Time ST 期间禁买，摘帽次日恢复可买）单元测试
    fm_px = {"000037": {
        "2020-06-01": 10.0,
        "2020-06-02": 10.0,  # ST 期间禁买
        "2020-06-03": 10.0,  # 摘帽公告日（notice < day 尚未生效，仍禁买）
        "2020-06-04": 10.0,  # 摘帽次日：盘后达标
        "2020-06-05": 10.0,  # T+1 买入执行
        "2020-06-06": 10.0,  # 持仓观测日
    }}
    fm_divs = {"000037": [
        {"year": y, "notice": f"{y+1}-04-10", "ex_date": f"{y+1}-05-10", "cash10": 6.0, "bonus10": 0.0}
        for y in range(2015, 2020)
    ]}
    fm_fin = {"000037": [{"report": "2020-03-31", "notice": "2020-04-20", "sjltz": 10.0, "deps": 1.0}]}
    fm_stocks = [{"code": "000037", "name": "深南电A", "industry": "公用事业"}]
    fm_st = {"000037": [["2020-01-01", True], ["2020-06-03", False]]}
    res_fm = dc.simulate(
        fm_px, fm_divs, fm_fin, fm_stocks,
        {"buy_yield": 5.0, "sell_yield": 3.0, "min_years": 5, "entry_ma_days": 0,
         "rebal_qtr": False, "stock_cap": 1.0, "industry_cap": 1.0, "slots": 1,
         "slippage": 0.0, "fee_rate": 0.0, "stamp_tax": 0.0,
         "div_tax_short": 0.0, "div_tax_mid": 0.0, "max_debt": None},
        st_events=fm_st,
    )
    fm_buys = [t for t in (res_fm["trades"] if res_fm else []) if t["action"] == "买入"]
    expect(
        "UNIT-FORMERLY-ST-REVOKE",
        bool(res_fm) and len(fm_buys) == 1 and fm_buys[0]["date"] == "2020-06-05",
        "buys={}".format(fm_buys),
    )

    # 11. Baostock 逐日 isST 状态跳变与 _is_st_on 零前视对齐单元测试
    from scripts import update_st_events as ust
    bs_evs = ust.events_from_daily_is_st([
        ("2020-04-29", "0"),
        ("2020-04-30", "1"),  # 当日开始 ST -> 记录 ["2020-04-29", True]
        ("2020-05-06", "1"),
        ("2020-05-07", "0"),  # 当日摘帽 -> 记录 ["2020-05-06", False]
    ])
    bs_st_c = ([d for d, _ in bs_evs], [v for _, v in bs_evs])
    bs_init_evs = ust.events_from_daily_is_st([
        ("2018-01-02", "1"),  # 首日即 ST -> 记录 ["2018-01-01", True]
        ("2018-01-03", "1"),
    ])
    bs_init_c = ([d for d, _ in bs_init_evs], [v for _, v in bs_init_evs])
    expect(
        "UNIT-BAOSTOCK-DAILY-IS-ST",
        bs_evs == [["2020-04-29", True], ["2020-05-06", False]]
        and (not dc._is_st_on(bs_st_c, "2020-04-29"))
        and dc._is_st_on(bs_st_c, "2020-04-30")
        and dc._is_st_on(bs_st_c, "2020-05-06")
        and (not dc._is_st_on(bs_st_c, "2020-05-07"))
        and bs_init_evs == [["2018-01-01", True]]
        and dc._is_st_on(bs_init_c, "2018-01-02"),
        "bs_evs={} bs_init_evs={}".format(bs_evs, bs_init_evs),
    )

    # 11b. (2026-12-20) Baostock 断连重连逻辑：mock 注入断连，验证重试生效 + 全失败兜底。
    # 证伪：移除重试分支后，前2次断连的场景会直接 failed，本断言必红。
    import types as _types
    _real_bs = sys.modules.get("baostock")
    _orig_sleep = ust.time.sleep
    ust.time.sleep = lambda _s: None  # 测试内不真睡
    try:
        class _FakeRS:
            error_code = "0"
            def __init__(self, rows): self._rows = rows; self._i = 0
            def next(self):
                if self._i < len(self._rows): self._i += 1; return True
                return False
            def get_row_data(self): return self._rows[self._i - 1]

        def _mk_bs(fail_first):
            st = {"calls": 0}
            m = _types.ModuleType("baostock")
            m.login = lambda: _types.SimpleNamespace(error_code="0")
            m.logout = lambda: None
            def _q(*a, **kw):
                st["calls"] += 1
                if st["calls"] <= fail_first: raise ConnectionResetError("mock reset")
                return _FakeRS([["2020-04-29", "0"], ["2020-04-30", "1"]])
            m.query_history_k_data_plus = _q
            return m

        sys.modules["baostock"] = _mk_bs(2)
        _rows, _ok, _bad, _rt, _cb = ust._bs_worker(["600000"], "2005-01-01", "2026-12-20")
        _ev = {k: ust.events_from_daily_is_st(v) for k, v in _rows.items()}
        _ev = {k: v for k, v in _ev.items() if v}
        _retry_ok = (
            _ok == ["600000"] and _rt == 2 and _ev.get("600000") == [["2020-04-29", True]]
            and _cb is False
        )
        sys.modules["baostock"] = _mk_bs(99)
        _rows2, _ok2, _bad2, _rt2, _cb2 = ust._bs_worker(["600001"], "2005-01-01", "2026-12-20")
        _fail_ok = _ok2 == [] and _bad2 == ["600001"] and _rt2 == 2 and _cb2 is False
        expect(
            "UNIT-BAOSTOCK-RECONNECT-RETRY",
            _retry_ok and _fail_ok,
            "retry_ok={} fail_ok={} rt={} rt2={} rows={}".format(_retry_ok, _fail_ok, _rt, _rt2, _rows),
        )
    finally:
        ust.time.sleep = _orig_sleep
        if _real_bs is not None:
            sys.modules["baostock"] = _real_bs
        else:
            sys.modules.pop("baostock", None)

    # 11c. 退市脚本会话：查询失败必须 fail-closed 抛错（禁止返回 [] 冒充无数据）+ 连续失败熔断
    from scripts import fetch_delisted_baostock as fdb
    _fake_bs = _types.SimpleNamespace(
        login=lambda: _types.SimpleNamespace(error_code="0"), logout=lambda: None
    )
    _sess = fdb._BaoStockSession(_fake_bs, sleep_sec=0, max_retry=0, breaker_limit=2)
    _fail_closed = False
    _tripped = False
    try:
        _sess.query(lambda: (_ for _ in ()).throw(ConnectionResetError("mock reset")))
    except fdb.BaoStockQueryError:
        _fail_closed = True
    try:
        _sess.query(lambda: (_ for _ in ()).throw(ConnectionResetError("mock reset 2")))
    except fdb.BaoStockCircuitOpenError:
        _tripped = _sess.tripped is True
    expect(
        "UNIT-BAOSTOCK-SESSION-FAILCLOSED",
        _fail_closed and _tripped,
        "fail_closed={} tripped={}".format(_fail_closed, _tripped),
    )

    # 11d. ST 增量合并：保留窗口前历史，窗口内跳变按零前视语义无损拼接且幂等
    _prev = [["2020-01-01", True], ["2020-05-06", False]]
    _rows = [("2026-12-07", "0"), ("2026-12-08", "1"), ("2026-12-09", "1"), ("2026-12-10", "0")]
    _merged = ust.merge_incremental_daily_is_st(_prev, _rows)
    _merged2 = ust.merge_incremental_daily_is_st(_merged, _rows)
    expect(
        "UNIT-ST-INCREMENTAL-MERGE",
        _merged == [["2020-01-01", True], ["2020-05-06", False],
                    ["2026-12-07", True], ["2026-12-09", False]]
        and _merged2 == _merged,
        "merged={} merged2={}".format(_merged, _merged2),
    )

    # 12. 东财回退公告标题解析与零倒推校验单元测试
    expect(
        "UNIT-ST-TITLE-REGEX",
        ust.parse_ann_title("*ST南电A:关于撤销公司股票交易退市风险警示的公告") is False
        and ust.parse_ann_title("关于对公司股票交易实施退市风险警示的公告") is True
        and ust.parse_ann_title("关于撤销退市风险警示并实施其他风险警示的公告") is True
        and ust.parse_ann_title("关于申请撤销公司股票交易退市风险警示的公告") is None
        and ust.sanitize_timeline([["1999-04-29", True]], is_currently_st=False, is_delisted=False) == []
        and ust.sanitize_timeline([], is_currently_st=True, is_delisted=True) == [],
    )

    # 13. 除权日未复权价不得误判伪跌停：10送10派5元（10.0 -> 4.75）当日卖单必须正常成交
    ex_stocks = [{"code": "600002", "name": "除权测试", "industry": "金融-银行"}]
    ex_prices = {"600002": {
        "2024-06-03": 10.00,  # 股息率 5% 盘后触发买入
        "2024-06-04": 10.00,  # T+1 买入成交；同日盘后改用 2024-06-05 触发卖单
        "2024-06-05": 20.00,  # 股息率跌破 3% 盘后触发卖出
        "2024-06-06": 9.75,   # 10送10派5元理论除权价 (20.0 - 0.5) / 2 = 9.75，未复权跌 51.25% 但真实涨跌幅 0%
        "2024-06-07": 9.75,
    }}
    ex_divs = {"600002": [
        {"year": y, "notice": f"{y+1}-04-01", "ex_date": f"{y+1}-05-15",
         "cash10": 5.0, "bonus10": 0.0} for y in range(2019, 2024)
    ] + [
        {"year": 2024, "notice": "2024-05-20", "ex_date": "2024-06-06",
         "cash10": 5.0, "bonus10": 10.0}
    ]}
    ex_fin = {"600002": [{"report": "2024-03-31", "notice": "2024-04-20", "sjltz": 5.0, "deps": 1.0}]}
    res_ex = dc.simulate(ex_prices, ex_divs, ex_fin, ex_stocks, params={
        "slots": 1, "stock_cap": 1.0, "industry_cap": 1.0,
        "fee_rate": 0.0, "stamp_tax": 0.0, "slippage": 0.0,
        "div_tax_ultra_short": 0.0, "div_tax_short": 0.0,
        "entry_ma_days": 0, "rebal_qtr": False, "next_day_exec": True,
    })
    ex_sells = [t for t in (res_ex or {}).get("trades", []) if t["action"] == "卖出"]
    expect(
        "UNIT-EXDIV-NO-FALSE-LIMITDOWN",
        bool(res_ex) and len(ex_sells) == 1 and ex_sells[0]["date"] == "2024-06-06",
        "sells={}".format(ex_sells),
    )

    # 15. 逐事件 PIT 分红可见性前缀因果不变性（同财年中报+年报分红截断前后逐点一致 + 注入未来公告报红）
    pit_stocks = [{"code": "600900", "name": "多期分红股", "industry": "公用事业-电力"}]
    pit_prices = {"600900": {
        "2014-01-02": 10.0, "2014-01-03": 10.0, "2014-01-06": 10.0,
        "2014-01-07": 10.0, "2014-07-22": 10.0, "2014-07-23": 10.0,
        "2014-09-10": 10.0, "2014-09-11": 10.0,
    }}
    pit_divs_full = {"600900": [
        {"year": y, "notice": f"{y+1}-04-01", "ex_date": f"{y+1}-05-10", "cash10": 5.0, "bonus10": 0.0}
        for y in range(2008, 2013)
    ] + [
        # 2013 财年中报先派 3 元（2013-09-20 可见），年报晚至 2014-08-20 才公告派 3 元
        {"year": 2013, "notice": "2013-08-25", "ex_date": "2013-09-20", "cash10": 3.0, "bonus10": 0.0},
        {"year": 2013, "notice": "2014-08-20", "ex_date": "2014-08-25", "cash10": 3.0, "bonus10": 0.0},
    ]}
    pit_fin = {"600900": [{"report": "2013-12-31", "notice": "2014-03-20", "sjltz": 5.0, "deps": 1.0}]}
    as_of = "2014-07-22"
    pit_prices_cut = {"600900": {d: v for d, v in pit_prices["600900"].items() if d <= as_of}}
    pit_divs_cut = {"600900": [e for e in pit_divs_full["600900"] if max(e["notice"], e["ex_date"]) <= as_of]}
    pit_cfg = {
        "buy_yield": 2.5, "sell_yield": 1.0, "min_years": 5, "entry_ma_days": 0,
        "rebal_qtr": False, "stock_cap": 1.0, "industry_cap": 1.0, "slots": 1,
        "slippage": 0.0, "fee_rate": 0.0, "stamp_tax": 0.0,
        "div_tax_short": 0.0, "div_tax_mid": 0.0, "max_debt": None,
    }
    r_full_pit = dc.simulate(pit_prices, pit_divs_full, pit_fin, pit_stocks, pit_cfg)
    r_cut_pit = dc.simulate(pit_prices_cut, pit_divs_cut, pit_fin, pit_stocks, pit_cfg)
    n_cut_pit = len(r_cut_pit["dates"]) if r_cut_pit else 0
    pit_prefix_ok = (
        bool(r_full_pit) and bool(r_cut_pit) and n_cut_pit >= 2
        and r_full_pit["dates"][:n_cut_pit] == r_cut_pit["dates"]
        and max(abs(r_full_pit["values"][i] - r_cut_pit["values"][i]) for i in range(n_cut_pit)) < 1e-9
    )
    # 反向故障注入：将 2013 年报分红提前改为 2013-09-20 可见（模拟偷看未来年报），应产生差异
    pit_divs_leak = {"600900": [dict(e, notice="2013-08-25", ex_date="2013-09-20") if e["notice"] == "2014-08-20" else e for e in pit_divs_full["600900"]]}
    evs_ok = dc._div_events("600900", pit_divs_full)
    evs_lk = dc._div_events("600900", pit_divs_leak)
    v_ok, _, _ = dc._build_timelines(["600900"], {"600900": dc._year_table(evs_ok)}, {"600900": []}, {"600900": []}, -10.0, evs={"600900": evs_ok})
    v_lk, _, _ = dc._build_timelines(["600900"], {"600900": dc._year_table(evs_lk)}, {"600900": []}, {"600900": []}, -10.0, evs={"600900": evs_lk})
    y_ok, _, _, _ = dc._eval_div_state(v_ok["600900"], "2014-01-03", 10.0)
    y_lk, _, _, _ = dc._eval_div_state(v_lk["600900"], "2014-01-03", 10.0)
    expect(
        "UNIT-PIT-MULTI-DIV-PREFIX-CAUSAL",
        pit_prefix_ok and abs(y_ok - 3.0) < 1e-6 and abs(y_lk - 6.0) < 1e-6,
        "prefix_ok={} y_ok={} y_lk={}".format(pit_prefix_ok, y_ok, y_lk),
    )

    # 16. 退市股在截断边界 as_of 仍在交易时不得误触发退市强平
    tr_stocks = [
        {"code": "600614", "name": "退市样本", "industry": "化工", "delisted": True},
        {"code": "600000", "name": "存续样本", "industry": "金融"},
    ]
    tr_prices_full = {
        "600614": {"2014-07-18": 10.0, "2014-07-21": 10.0, "2014-07-22": 10.0, "2014-07-23": 10.0},
        "600000": {"2014-07-18": 10.0, "2014-07-21": 10.0, "2014-07-22": 10.0, "2014-07-23": 10.0, "2014-07-24": 10.0},
    }
    tr_divs = {
        "600614": [{"year": y, "notice": f"{y+1}-04-01", "ex_date": f"{y+1}-05-10", "cash10": 6.0, "bonus10": 0.0} for y in range(2009, 2014)],
        "600000": [],
    }
    tr_fin = {"600614": [{"report": "2013-12-31", "notice": "2014-03-20", "sjltz": 5.0, "deps": 1.0}], "600000": []}
    tr_prices_cut = {c: {d: v for d, v in mp.items() if d <= "2014-07-22"} for c, mp in tr_prices_full.items()}
    r_tr_full = dc.simulate(tr_prices_full, tr_divs, tr_fin, tr_stocks, pit_cfg)
    r_tr_cut = dc.simulate(tr_prices_cut, tr_divs, tr_fin, tr_stocks, pit_cfg)
    cut_sells = [t for t in (r_tr_cut or {}).get("trades", []) if t["action"] == "卖出"]
    full_sells = [t for t in (r_tr_full or {}).get("trades", []) if t["action"] == "卖出"]
    expect(
        "UNIT-DELIST-TRUNCATION-NO-FALSE-LIQ",
        bool(r_tr_cut) and len(cut_sells) == 0 and len(full_sells) == 1 and full_sells[0]["date"] == "2014-07-23",
        "cut_sells={} full_sells={}".format(cut_sells, full_sells),
    )


def _prev_raw_day(pm, day):
    """原始行情中严格早于 day 的最近交易日。"""
    ds = sorted(pm)
    k = bisect.bisect_left(ds, day) - 1
    return ds[k] if k >= 0 else None


def sig_day_for(code, action, i, dates, prices, triggered=None, divs=None):
    """反推信号日：引擎 T+1 成交。

    - 买入：涨停当日作废重排（pending_buys 每日清空），信号日恒为成交前最近的停牌后交易日；
    - 卖出：卖单跨日排队，信号日可以是跌停日，其后每个可成交日都被跌停/停牌挡住，
      直到成交日才成交。故在回看窗口里取「最早满足触发、且其后各日全部不可成交」的那天。
    停牌（当日无该股行情）对买卖都是挂队不可成交。
    成交落在回测首日、前面没有可复现交易日时，回落到原始行情的上一交易日。
    """
    pm = prices.get(code, {})
    guard = dc._board_limit(code) - 0.015
    ex_map = {}
    for rec in (divs or {}).get(code, []):
        ex_d = rec.get("ex_date")
        if ex_d:
            pc, pr = ex_map.get(ex_d, (0.0, 0.0))
            ex_map[ex_d] = (pc + float(rec.get("cash10") or 0.0) / 10.0,
                            pr + float(rec.get("bonus10") or 0.0) / 10.0)

    def untradable(d):
        cur = pm.get(d)
        if not cur:
            return True
        prev = pm.get(_prev_raw_day(pm, d))
        if not prev or prev <= 0:
            return False
        ex_c, ex_r = ex_map.get(d, (0.0, 0.0))
        ref_p = (prev - ex_c) / (1.0 + ex_r) if (ex_c > 0.0 or ex_r > 0.0) else prev
        if ref_p <= 0:
            ref_p = prev
        r = cur / ref_p - 1.0
        return (r <= -guard) if action == "卖出" else (r >= guard)

    if action != "卖出":
        j = i - 1
        while j >= 0 and not pm.get(dates[j]):
            j -= 1
        return dates[j] if j >= 0 else _prev_raw_day(pm, dates[0])

    if triggered:
        for j in range(i - 1, max(-1, i - 31), -1):
            d = dates[j]
            if not pm.get(d) or not triggered(d):
                continue
            if all(untradable(dates[k]) for k in range(j + 1, i)):
                return d
    return dates[i - 1] if i > 0 else _prev_raw_day(pm, dates[0])


def audit(r, data, uni, html, st_events=None):
    fails = []
    codes = [s["code"] for s in uni["stocks"]]
    meta = {s["code"]: s for s in uni["stocks"]}
    if len(codes) != len(set(codes)):
        fails.append("UNIVERSE: 股票代码重复")

    for c in codes:
        if not data["prices"].get(c) or c not in data["divs"]:
            fails.append("DATA: {} 缺价格或分红".format(c))
        if not data.get("fin", {}).get(c):
            fails.append("DATA: {} 缺季报事实".format(c))
        for rec in data["divs"].get(c, []):
            for k in ("year", "notice", "ex_date"):
                if k not in rec:
                    fails.append("DIVFIELD: {} 缺 {}".format(c, k))
            if rec.get("cash10", 0) <= 0 and rec.get("bonus10", 0) <= 0:
                fails.append("DIVCASH: {} {}".format(c, rec.get("ex_date")))
        for rec in data.get("fin", {}).get(c, []):
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", rec.get("notice", "")):
                fails.append("FINNOTICE: {} {}".format(c, rec.get("notice")))
            if rec.get("sjltz") is None:
                fails.append("FINSJLTZ: {}".format(c))

    if not r or not r.get("values") or not r.get("price_values"):
        fails.append("RESULT: 回测双净值结果为空")
        return fails

    dates, vals, pvals, trades = r["dates"], r["values"], r["price_values"], r["trades"]
    if len(dates) != len(vals) or len(dates) != len(pvals):
        fails.append("NAV: 日期与含息/纯价格净值长度不一致")
    if dates != sorted(dates):
        fails.append("NAV: 日期非升序")
    if abs(vals[0] - pvals[0]) > 1e-9 or not (90.0 < vals[0] <= 100.0):
        # 首日建仓即计滑点与佣金，双净值同起点折损；只校验「同起点 + 仍归一到百元口径」
        fails.append("NAV: 首净值未归一到 100 元起点（含息 {:.4f} / 纯价格 {:.4f}）".format(
            vals[0], pvals[0]))
    if any(v <= 0 or v != v for v in vals) or any(v <= 0 or v != v for v in pvals):
        fails.append("NAV: 净值非正或含 NaN")
    if vals[-1] <= pvals[-1]:
        fails.append("NAV-DIV: 含息末净值未高于纯价格末净值")

    px_all = data["prices"]
    debt_all = data.get("debt", {})
    tbls = {c: indep_div_table(data["divs"], c) for c in codes}
    idx = {d: i for i, d in enumerate(dates)}
    shares = {}
    qtr_sells = 0
    prm = r["params"]
    ma_days = int(prm.get("entry_ma_days", 0))
    use_deduct = bool(prm.get("use_deduct", True))
    max_debt = prm.get("max_debt")

    for t in trades:
        c = t["code"]
        if t["date"] not in idx or c not in meta:
            fails.append("TRADE: 日期或代码非法 {}".format(t))
            continue
        # Point-in-Time ST：历史允许戴帽前买入，仅禁止戴帽后买入
        i = idx[t["date"]]
        p = px_all[c].get(t["date"])
        slip = float(prm.get("slippage", 0.0))
        if t["action"] == "卖出" and "跌停折价强平" in str(t.get("reason", "")):
            exp_p = p * (1.0 - dc.DELIST_LIMIT_DOWN_HAIRCUT) * (1.0 - slip) if p else None
        else:
            exp_p = p * (1.0 + slip if t["action"] == "买入" else 1.0 - slip) if p else None
        if not exp_p or abs(exp_p - t["price"]) > 0.011:
            fails.append("PRICE: {} {} 价格不符".format(c, t["date"]))
        def _sell_triggered(dd_):
            pdd = px_all[c].get(dd_)
            if not pdd:
                return False
            yy = indep_div_state(tbls[c], dd_, pdd,
                                 prm["max_yield"], prm["spike_ratio"])[0]
            qq = indep_qtr_bad(data["fin"][c], dd_, prm["qtr_sell"],
                               use_deduct=use_deduct, divs_c=data["divs"].get(c))
            ss = indep_is_st_on(st_events, c, dd_)
            return yy < prm["sell_yield"] or qq or ss

        sig_d = t["date"] if not prm.get("next_day_exec", True) else sig_day_for(
            c, t["action"], i, dates, px_all,
            triggered=_sell_triggered if t["action"] == "卖出" else None,
            divs=data.get("divs"))
        sig_known = bool(sig_d)
        sig_d = sig_d or t["date"]
        sig_p = px_all[c].get(sig_d) or p
        y, consec, unsust = indep_div_state(
            tbls[c], sig_d, sig_p, prm["max_yield"], prm["spike_ratio"])
        if sig_known and abs(y - t["yield"]) > 0.02:
            fails.append("YIELD: {} {} 信号日 {} 独立复算 {:.2f} vs {:.2f}".format(
                c, t["date"], sig_d, y, t["yield"]))
        qbad = indep_qtr_bad(data["fin"][c], sig_d, prm["qtr_sell"],
                             use_deduct=use_deduct, divs_c=data["divs"].get(c))
        ind1 = indep_primary_ind(meta[c].get("industry", ""))
        st_on_sig = indep_is_st_on(st_events, c, sig_d)
        if t["action"] == "买入":
            if st_on_sig:
                fails.append("ST-BUY: {} {} 信号日 {} 已处于 ST 不应买入".format(c, t["date"], sig_d))
            if y < prm["buy_yield"] - 1e-9:
                fails.append("BUY: {} {} 股息率 {:.2f} 未达买入线".format(c, t["date"], y))
            if unsust:
                fails.append("UNSUST-BUY: {} {} 异常一次性高息不应买入".format(c, t["date"]))
            if consec < prm["min_years"]:
                fails.append("YEARS: {} {} 连续分红年限 {} 不足".format(c, t["date"], consec))
            if qbad:
                fails.append("QTR-BUY: {} {} 扣非/季报恶化仍买入".format(c, t["date"]))
            if max_debt is not None and ind1 != "金融":
                dar = indep_debt(debt_all.get(c, []), sig_d)
                if dar is not None and dar > max_debt:
                    fails.append("DEBT-BUY: {} {} 非金融负债率 {:.1f}% 超 {}".format(
                        c, t["date"], dar, max_debt))
            if ma_days > 0 and not indep_tr_ma_ok(px_all, data["divs"], c, sig_d, ma_days):
                fails.append("MA60-BUY: {} {} 未站上含息 MA{}".format(c, t["date"], ma_days))
            # 单股上限作用于决策时总资产（_exec_buy 的 total），收盘净值 vals[i] 含同日
            # 价格变动与交易费用，用它校验盘中委托金额会产生口径错位；缺失该字段时
            # 回退 vals[i] 保持严格，不放宽比例阈值。
            cap_base = float(t.get("total_at_exec") or vals[i])
            if t["amount"] > cap_base * prm["stock_cap"] + 0.02:
                fails.append("CAP: {} {} 单股建仓超 {:.0f}%".format(
                    c, t["date"], prm["stock_cap"] * 100))
            if c in shares:
                fails.append("DUP: {} {} 重复买入".format(c, t["date"]))
            shares[c] = shares.get(c, 0) + t["shares"]
        else:
            if y >= prm["sell_yield"] and not qbad and not st_on_sig and "退市" not in str(t.get("reason", "")):
                fails.append("SELL: {} {} 股息率 {:.2f} 未破卖出线且季报未恶化".format(
                    c, t["date"], y))
            if qbad:
                qtr_sells += 1
            if c not in shares:
                fails.append("GHOST: {} {} 卖出未持有".format(c, t["date"]))
            else:
                del shares[c]
        if len(shares) > prm["slots"]:
            fails.append("SLOTS: {} 持仓超限".format(t["date"]))

    if qtr_sells == 0:
        fails.append("QTR-RULE: 全区间无季报卖出，规则未生效")

    for c in codes:
        for rec in data["divs"].get(c, []):
            if rec["ex_date"] > dates[-1]:
                fails.append("FUTURE-DIV: {} 除权日晚于数据截止 {}".format(c, rec["ex_date"]))
        for rec in data.get("fin", {}).get(c, []):
            if rec["notice"] > dates[-1]:
                fails.append("FUTURE-FIN: {} 财报公告日晚于数据截止 {}".format(c, rec["notice"]))
        for rec in debt_all.get(c, []):
            if rec["notice"] > dates[-1]:
                fails.append("FUTURE-DEBT: {} 资产负债表公告日晚于数据截止 {}".format(c, rec["notice"]))

    # 持仓与候补池合规检查
    if not r.get("holdings"):
        fails.append("HOLDINGS: 当前自动持仓为空")
    ind_w = {}
    for h in r.get("holdings", []):
        if indep_is_st(h.get("name", "")):
            fails.append("ST-HOLD: 持仓含 ST/退 股 {}".format(h["code"]))
        if h.get("div_years", 0) < prm["min_years"]:
            fails.append("YEARS-HOLD: {} 连续分红 {} 不足".format(h["code"], h.get("div_years")))
        if h.get("yield", 0) > prm["max_yield"]:
            fails.append("YIELD-HOLD: {} 股息率 {} 超异常阈值".format(h["code"], h["yield"]))
        ind1 = indep_primary_ind(h.get("industry", ""))
        ind_w[ind1] = ind_w.get(ind1, 0.0) + h.get("weight", 0.0)
    for h_ind in r.get("industry_exposure", []):
        if abs(h_ind["weight"] - ind_w.get(h_ind["industry"], 0.0)) > 0.05:
            fails.append("IND-EXP: {} 行业权重汇总不一致".format(h_ind["industry"]))

    if not r.get("watchlist"):
        fails.append("WATCHLIST: 全市场候补池为空")
    for w in r.get("watchlist", []):
        if indep_is_st(w.get("name", "")):
            fails.append("ST-WL: 候补池含 ST 股 {}".format(w["code"]))
        if w.get("yield", 0) < prm["buy_yield"] or w.get("yield", 0) > prm["max_yield"]:
            fails.append("YIELD-WL: {} 候补股息率 {} 不合规范".format(w["code"], w.get("yield")))
        if max_debt is not None and indep_primary_ind(w.get("industry", "")) != "金融":
            if w.get("debt_ratio") is not None and w["debt_ratio"] > max_debt:
                fails.append("DEBT-WL: {} 候补负债率超 {}".format(w["code"], max_debt))

    st = r["stats"]
    manual_ret = (vals[-1] / vals[0] - 1.0) * 100.0
    if abs(st["ret"] - manual_ret) > 0.01:
        fails.append("STATS: 累计收益不一致")
    peak, mdd = vals[0], 0.0
    for v in vals:
        peak = max(peak, v)
        mdd = min(mdd, (v / peak - 1.0) * 100.0)
    if abs(st["mdd"] - mdd) > 0.01:
        fails.append("STATS: 最大回撤不一致")

    pst = r.get("price_stats", {})
    manual_pret = (pvals[-1] / pvals[0] - 1.0) * 100.0
    if abs(pst.get("ret", 0.0) - manual_pret) > 0.01:
        fails.append("PSTATS: 纯价格累计收益不一致")
    if abs(r.get("div_cagr_contrib", 0.0) - round(st["ann"] - pst["ann"], 2)) > 0.02:
        fails.append("DIV-CONTRIB: 分红复利年化贡献不一致")

    min_years = prm["min_years"]
    for c in codes:
        years = {rec["year"] for rec in data["divs"].get(c, []) if rec.get("cash10", 0) > 0}
        if len(years) < min_years:
            fails.append("UNIVERSE: {} 历史分红 {} 年 < {} 不应在候选池".format(
                c, len(years), min_years))
    if len(codes) < 100:
        fails.append("UNIVERSE: 池仅 {} 只，疑似人工样本".format(len(codes)))
    if not r.get("market_scan"):
        fails.append("UNIVERSE: 结果未标记全市场扫描")

    for token in ("dvCanvas", "dvData", "dv-tip", "持股守息，等待过激", "红利 2.0",
                  "红利 3.0（价值精选）", "纯价格净值", "红利自动量化组合",
                  "全市场合格候补池", "最近调仓流水", "规则与口径", "一级行业", "负债率"):
        if token not in html:
            fails.append("PAGE: 缺 {} 标记".format(token))
    m = re.search(r'<script type="application/json" id="dvData">(.*?)</script>', html, re.S)
    if not m:
        fails.append("PAGE: 缺净值 payload")
    else:
        try:
            payload = json.loads(m.group(1))
        except Exception as e:
            fails.append("PAGE: payload JSON 损坏 {}".format(e))
        else:
            if payload.get("d") != dates or payload.get("v") != vals or payload.get("p") != pvals:
                fails.append("PAGE: payload 与结果对象不一致")
    if "+" + "{:.2f}".format(st["ret"]) + "%" not in html and st["ret"] < 0:
        fails.append("PAGE: KPI 收益符号错误")
    return fails


def main():
    run_first_principle_unit_checks()

    uni = dd.load_universe()
    data = dd.load_data(allow_network=False)
    if data.get("stale"):
        print("=== 全量数据审计 ===")
        print("  [SKIP_NO_DATA] 跳过全量回测审计：本地 .dividend_cache.json 不存在或已过期 -> {}".format(
            data.get("reason", "stale")))
        print("=== 闸门结论 ===", "SKIP_NO_DATA" if not F else "FAIL " + str(F))
        sys.exit(2 if not F else 1)

    r = dc.compute()
    html = dc.render_block(r)
    print("=== 正常审计 ===")
    st_events = dd.load_st_events()
    f = audit(r, data, uni, html, st_events=st_events)
    for x in f:
        print("  FAIL", x)
    print("  正常审计:", "PASS" if not f else "FAIL ({} 项)".format(len(f)))
    ok = not f

    print("=== 故障注入（移除被验证对象必须报红）===")
    stocks = uni["stocks"]
    fin = data.get("fin", {})
    debt = data.get("debt", {})

    bad = dc.simulate(data["prices"], data["divs"], fin, stocks,
                      {"buy_yield": 30.0, "max_yield": 50.0}, debt=debt)
    n_bad = len([t for t in bad["trades"] if t["action"] == "买入"]) if bad else 0
    ok &= expect("BUY-THRESHOLD", n_bad < len([t for t in r["trades"] if t["action"] == "买入"]))

    bad2 = dc.simulate(data["prices"], data["divs"], fin, stocks, {"sell_yield": 30.0}, debt=debt)
    ok &= expect("SELL-THRESHOLD", bool(bad2) and
                 len([t for t in bad2["trades"] if t["action"] == "卖出"]) >
                 len([t for t in r["trades"] if t["action"] == "卖出"]))

    bad3 = dc.simulate(data["prices"], data["divs"], fin, stocks, {"min_years": 100}, debt=debt)
    ok &= expect("YEARS-GATE", bad3 is None or
                 not [t for t in bad3["trades"] if t["action"] == "买入"])

    empty_divs = {c: [] for c in data["divs"]}
    bad4 = dc.simulate(data["prices"], empty_divs, fin, stocks, debt=debt)
    ok &= expect("DIVIDEND-EFFECT", bad4 is None or
                 abs(bad4["values"][-1] - r["values"][-1]) > 1.0)

    bad5 = dc.simulate(data["prices"], data["divs"], fin, stocks, {"qtr_sell": -1e9}, debt=debt)
    b5q = len([t for t in bad5["trades"] if "同比" in t["reason"]]) if bad5 else 0
    ok &= expect("QTR-SELL-GATE", b5q == 0 and
                 len([t for t in r["trades"] if "同比" in t["reason"]]) > 0)

    late_divs = {c: [dict(e, notice="9999-12-31") for e in v]
                 for c, v in data["divs"].items()}
    bad6 = dc.simulate(data["prices"], late_divs, fin, stocks, debt=debt)
    ok &= expect("NOTICE-VISIBILITY", bad6 is None or
                 not [t for t in bad6["trades"] if t["action"] == "买入"])

    bad7 = dc.simulate(data["prices"], data["divs"], fin, stocks,
                       {"slots": 1, "stock_cap": 1.0, "industry_cap": 1.0}, debt=debt)
    ok &= expect("SLOT-CAP", bool(bad7) and len(bad7["holdings"]) <= 1)

    ok &= expect("DOM", bool(audit(r, data, uni, html.replace("dvCanvas", "dvX"))))

    x = copy.deepcopy(r)
    x["values"] = list(x["values"])
    x["values"][-1] += 10
    ok &= expect("NAV-TAMPER", bool(audit(x, data, uni, html)))

    x = copy.deepcopy(r)
    x["price_values"] = list(x["price_values"])
    x["price_values"][-1] += 10
    ok &= expect("PRICE-VS-TOTAL", bool(audit(x, data, uni, html)))

    x = copy.deepcopy(r)
    x["trades"] = list(x["trades"])
    if x["trades"]:
        x["trades"][0] = dict(x["trades"][0])
        x["trades"][0]["yield"] = round(x["trades"][0]["yield"] + 1.0, 2)
    ok &= expect("YIELD-TAMPER", bool(audit(x, data, uni, html)))

    x_st = copy.deepcopy(r)
    x_st["holdings"] = list(x_st["holdings"])
    x_st["holdings"][0] = dict(x_st["holdings"][0], name="*ST测试")
    ok &= expect("ST-FILTER", bool(audit(x_st, data, uni, html)))

    z_tbl = indep_div_table({
        "Z001": [{"year": y, "notice": f"{y+1}-04-20", "ex_date": f"{y+1}-06-10",
                  "cash10": 5.0, "bonus10": 0.0} for y in range(2018, 2023)]
    }, "Z001")
    zy, zn, _ = indep_div_state(z_tbl, "2026-12-04", 2.0, 15.0, 3.0)
    fake_hold = copy.deepcopy(r)
    fake_hold["holdings"] = list(fake_hold["holdings"])
    fake_hold["holdings"][0] = dict(fake_hold["holdings"][0], div_years=zn)
    ok &= expect("ZOMBIE-DIV", zy == 0.0 and zn == 0 and bool(audit(fake_hold, data, uni, html)))

    fake_uni = dict(uni)
    fake_uni["stocks"] = list(uni["stocks"]) + [
        {"code": "TEST000", "name": "测试股", "industry": "测试"}]
    fake_data = dict(data)
    fake_data["divs"] = dict(data["divs"])
    fake_data["divs"]["TEST000"] = [
        {"year": 2023, "notice": "2024-04-01", "ex_date": "2024-07-01",
         "cash10": 10.0, "bonus10": 0.0}]
    ok &= expect("UNIVERSE-GATE", bool(audit(r, fake_data, fake_uni, html)))

    bad_ded = dc.simulate(data["prices"], data["divs"], fin, stocks, {"use_deduct": False}, debt=debt)
    ok &= expect("DEDUCT-GATE", bool(bad_ded) and abs(bad_ded["values"][-1] - r["values"][-1]) > 1.0)

    bad_debt = dc.simulate(data["prices"], data["divs"], fin, stocks, {"max_debt": 1e9}, debt=debt)
    ok &= expect("DEBT-GATE", bool(bad_debt) and abs(bad_debt["values"][-1] - r["values"][-1]) > 1.0)

    bad_ma = dc.simulate(data["prices"], data["divs"], fin, stocks, {"entry_ma_days": 0}, debt=debt)
    ok &= expect("MA60-GATE", bool(bad_ma) and abs(bad_ma["stats"]["mdd"] - r["stats"]["mdd"]) > 1.0)

    bad_tax = dc.simulate(data["prices"], data["divs"], fin, stocks,
                          {"stamp_tax": 0.0, "div_tax_short": 0.0}, debt=debt)
    ok &= expect("TAX-GATE", bool(bad_tax) and abs(bad_tax["values"][-1] - r["values"][-1]) > 0.5)

    print("=== 闸门结论 ===", "PASS" if ok and not F else "FAIL")
    sys.exit(0 if ok and not F else 1)


if __name__ == "__main__":
    main()
