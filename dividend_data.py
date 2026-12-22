#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""股息率模式（原文 1.0/2.0 D8 版）全市场公开事实源抓取层。

与旧版（人工指定 20 只样本股）的本质区别：
候选池不再硬编码，而是从全市场分红数据派生 —— 「历史累计现金分红 >= 5 年」
的股票全集。历史分红年数 < 5 的股票在任何时点都不可能满足原文的
「连续分红 5 年」买入门槛，故把它排除是逻辑严格的超集裁剪，等价于全市场扫描，
不是抽样。（候选池在审计中独立复算验证。）

事实源（全部东方财富公开接口，零第三方依赖）：
1. RPT_SHAREBONUS_DET  分红送配：按 REPORT_DATE 报告期批量拉全市场
   - REPORT_DATE        分红归属年度
   - NOTICE_DATE        方案公告日（「最近已公布年报」可见性判据）
   - EX_DIVIDEND_DATE   除权除息日（送转摊薄 / 现金到账）
   - PRETAX_BONUS_RMB   每 10 股税前派息（除权前口径）
   - BONUS_IT_RATIO     每 10 股送+转合计（含纯送转记录，确保未复权股价除权守恒）
   - ASSIGN_PROGRESS    仅取「实施分配」
2. RPT_LICO_FN_CPD     业绩报表：按 REPORTDATE 报告期批量拉
   - NOTICE_DATE        财报公告日（季报卖出可见性判据）
   - SJLTZ              归母净利润同比 %
   - DEDUCT_BASIC_EPS   扣非每股收益（计算同季扣非同比，<= -10% 卖出）
3. RPT_DMSK_FN_BALANCE 资产负债表：按 REPORT_DATE 报告期批量拉
   - NOTICE_DATE        公告日
   - DEBT_ASSET_RATIO   资产负债率 %（非金融 <= 65% 安全底线）
4. RPT_F10_BASIC_ORGINFO  行业：EM2016（单行业 20% 上限）
5. push2his / 新浪 K 线  未复权日线收盘价（真实成交价，股息率分母）

磁盘缓存只加速、不作为事实源；带新鲜度校验，过期或抓取失败时 fail-closed。
"""
import datetime
import json
import lzma
import os
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

from cache_io import atomic_write_json, data_path, read_json

BASE = os.path.dirname(os.path.abspath(__file__))
UNIVERSE = os.path.join(BASE, "dividend_stock_universe.json")
CACHE_PATH = data_path(".dividend_cache.json", BASE)
ST_EVENTS_PATH = os.path.join(BASE, "dividend_st_events.json")

EM_API = "https://datacenter-web.eastmoney.com/api/data/v1/get"
# 价格源：新浪未复权日线收盘价（东财 push2his 限流封禁；腾讯深市代码 501）。
# 已验证新浪为未复权真实成交价：浦发 2024-07-18 除权日 9.04→8.75 跳空
# 恰等于每股派息 0.321，与腾讯/东财口径一致，不含前复权回放，分红不会重复入账。
SINA_KLINE = ("https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
              "CN_MarketData.getKLineData?symbol={code}&scale=240&ma=no&datalen=6000")
EM_KLINE = ("https://{HOST}/api/qt/stock/kline/get?secid={secid}"
            "&fields1=f1,f2,f3&fields2=f51,f53&klt=101&fqt=0&beg=20010101&end=20500101")
EM_KLINE_AMT = ("https://{HOST}/api/qt/stock/kline/get?secid={secid}"
                "&fields1=f1,f2,f3&fields2=f51,f53,f57&klt=101&fqt=0&beg=20010101&end=20500101")
EM_KLINE_HOSTS = (
    "push2his.eastmoney.com",
    "82.push2his.eastmoney.com",
    "61.push2his.eastmoney.com",
    "push2his.eastmoney.com",
)
START = "20170101"
MIN_DIV_YEARS = 5       # 候选池门槛：历史累计现金分红年数 >= 5
CACHE_MAX_AGE_DAYS = 1  # 磁盘缓存最大容忍的「交易工作日」滞后（按 price_end 校验，周末不计入）
UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)",
      "Referer": "https://data.eastmoney.com/"}

_TTL = 1800
_MEM = {"data": None, "ts": 0.0, "sig": None}
_LOCK = threading.Lock()


# ---------- HTTP 与东财接口原语 ----------

def _http(url, timeout=20, retries=4, hosts=None):
    """有界退避 + 多主机轮询：外部接口偶发限流/断连，重试耗尽才判失败。"""
    last = None
    for i in range(retries):
        target = url
        if hosts:
            host = hosts[i % len(hosts)]
            target = url.replace("{HOST}", host)
        try:
            req = urllib.request.Request(target, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode("utf-8", errors="replace")
        except Exception as e:
            last = e
            if i < retries - 1:
                time.sleep(0.4 * (i + 1))
    raise RuntimeError("数据抓取失败: " + url[:80] + " :: " + str(last)[:60])


def _em_json(params, tries=3):
    url = EM_API + "?" + params
    return json.loads(_http(url, retries=tries))


def _em_paged(report_name, columns, filt, workers=8):
    """按 filter 分页拉全量；先取第一页得 pages，再并发拉其余页。"""
    base = ("reportName=" + report_name + "&columns=" + columns +
            "&filter=" + filt + "&pageNumber={p}&pageSize=500")
    first = _em_json(base.format(p=1))
    res = first.get("result")
    if res is None and first.get("success") is False and "为空" in str(first.get("message") or ""):
        # 东财正常业务语义：该报告期无披露数据（如未发布/无披露的报告期，如 2001-03-31）
        return []
    if not isinstance(res, dict) or not isinstance(res.get("data"), list):
        raise RuntimeError("东财接口无数据 " + report_name + " " + filt)
    pages = res.get("pages", 1) or 1
    out = list(res["data"])
    if pages > 1:
        def one(pg):
            o = _em_json(base.format(p=pg))
            r = o.get("result")
            return r.get("data", []) if isinstance(r, dict) else []
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for rows in ex.map(one, range(2, pages + 1)):
                out.extend(rows)
    return out


def _tx_code(code):
    """按交易所前缀规则映射沪/深/北交所代码，避免北交所(4/8/92)错配为深市/沪市。"""
    s = str(code or "").strip()
    if s.startswith(("4", "8", "92")):
        return "bj" + s
    if s.startswith(("6", "9")):
        return "sh" + s
    return "sz" + s


def _em_secid(code):
    """映射东财 secid：北交所(4/8/92)与深市(0/3)用 0.code，沪市(6/900)用 1.code。"""
    s = str(code or "").strip()
    if s.startswith(("4", "8", "92")):
        return "0." + s
    if s.startswith(("6", "9")):
        return "1." + s
    return "0." + s


def _parse_em_klines(payload):
    """解析东财 push2his 未复权日线返回为 {date: close}。"""
    klines = ((payload or {}).get("data") or {}).get("klines") or []
    out = {}
    for line in klines:
        parts = str(line).split(",")
        if len(parts) < 2:
            continue
        try:
            px = float(parts[1])
            if px > 0:
                out[parts[0][:10]] = px
        except (ValueError, TypeError):
            continue
    return out


def _fetch_kline_em(code):
    """东财 push2his 未复权日线（覆盖北交所 920xxx 全历史与退市股兜底）。"""
    url = EM_KLINE.format(HOST="{HOST}", secid=_em_secid(code))
    txt = _http(url, retries=4, hosts=EM_KLINE_HOSTS)
    return _parse_em_klines(json.loads(txt))


def _fetch_kline_sina(code):
    """新浪未复权日线收盘价（date -> close）。"""
    url = SINA_KLINE.format(code=_tx_code(code))
    txt = _http(url, retries=3)
    rows = json.loads(txt)
    out = {}
    for x in rows:
        try:
            px = float(x["close"])
            if px > 0:
                out[str(x["day"])[:10]] = px
        except (ValueError, TypeError, KeyError):
            continue
    return out


def _fetch_kline(code):
    """未复权日线收盘价：北交所优先东财全历史，沪深优先新浪并自动回退东财。"""
    s = str(code or "").strip()
    is_bse = s.startswith(("4", "8", "92"))
    order = (_fetch_kline_em, _fetch_kline_sina) if is_bse else (_fetch_kline_sina, _fetch_kline_em)
    last_err = None
    for fn in order:
        try:
            out = fn(s)
            if out:
                return code, out
        except Exception as exc:
            last_err = exc
    if last_err is not None:
        raise last_err
    return code, {}


def _fetch_kline_sina_window(code, datalen=40):
    """新浪未复权日线小窗口（增量日更专用）：只取最近 datalen 个交易日，口径与全量一致。"""
    url = ("https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
           "CN_MarketData.getKLineData?symbol={code}&scale=240&ma=no&datalen={n}").format(
        code=_tx_code(code), n=int(datalen))
    txt = _http(url, retries=3)
    rows = json.loads(txt)
    out = {}
    for x in rows:
        try:
            px = float(x["close"])
            if px > 0:
                out[str(x["day"])[:10]] = px
        except (ValueError, TypeError, KeyError):
            continue
    return out


def _fetch_kline_em_window(code, beg):
    """东财 push2his 未复权日线窗口（北交所与新浪失败兜底）：fqt=0 保证未复权口径。"""
    url = ("https://push2his.eastmoney.com/api/qt/stock/kline/get?secid={secid}"
           "&fields1=f1,f2,f3&fields2=f51,f53&klt=101&fqt=0&beg={beg}&end=20500101").format(
        secid=_em_secid(code), beg=str(beg).replace("-", ""))
    txt = _http(url, retries=4, hosts=EM_KLINE_HOSTS)
    return _parse_em_klines(json.loads(txt))


def _fetch_kline_delta(code, since, datalen=40):
    """返回该股在 since 之后的新增未复权日线 {date: close}（增量日更原子单元）。

    沪深以新浪小窗口为主、东财窗口兜底；北交所新浪无数据直接走东财窗口。
    两者均为未复权真实成交价，与 build_prices 的口径完全一致，不引入前视或复权回放。
    """
    s = str(code or "").strip()
    is_bse = s.startswith(("4", "8", "92"))
    if is_bse:
        fns = (lambda: _fetch_kline_em_window(s, since),)
    else:
        fns = (lambda: _fetch_kline_sina_window(s, datalen),
               lambda: _fetch_kline_em_window(s, since))
    last_err = None
    for fn in fns:
        try:
            px = fn()
            if px:
                return {d: v for d, v in px.items() if d > since}
        except Exception as exc:
            last_err = exc
    if last_err is not None:
        raise last_err
    return {}


def _parse_em_klines_with_amt(payload):
    """解析东财 push2his 未复权日线（含成交额 f57，单位元）为 ({date: close}, {date: amount})。"""
    klines = ((payload or {}).get("data") or {}).get("klines") or []
    px_out, amt_out = {}, {}
    for line in klines:
        parts = str(line).split(",")
        if len(parts) < 2:
            continue
        d = parts[0][:10]
        try:
            px = float(parts[1])
            if px > 0:
                px_out[d] = px
                if len(parts) >= 3:
                    amt = float(parts[2])
                    if amt >= 0:
                        amt_out[d] = amt
        except (ValueError, TypeError):
            continue
    return px_out, amt_out


def _parse_sina_klines_with_amt(rows):
    """解析新浪未复权日线 JSON：volume 为股数，close * volume 为当日成交额（元）。"""
    px_out, amt_out = {}, {}
    for x in rows or []:
        try:
            px = float(x["close"])
            if px <= 0:
                continue
            d = str(x["day"])[:10]
            px_out[d] = px
            vol = max(0.0, float(x.get("volume") or 0.0))
            amt_out[d] = px * vol
        except (ValueError, TypeError, KeyError):
            continue
    return px_out, amt_out


def _fetch_kline_em_with_amt(code):
    """东财 push2his 未复权日线及成交额（元）。"""
    url = EM_KLINE_AMT.format(HOST="{HOST}", secid=_em_secid(code))
    txt = _http(url, retries=4, hosts=EM_KLINE_HOSTS)
    return _parse_em_klines_with_amt(json.loads(txt))


def _fetch_kline_sina_with_amt(code):
    """新浪未复权日线及成交额（close * volume，元）。"""
    url = SINA_KLINE.format(code=_tx_code(code))
    txt = _http(url, retries=3)
    return _parse_sina_klines_with_amt(json.loads(txt))


def _fetch_kline_with_amt(code):
    """未复权日线与成交额：北交所优先东财，沪深优先新浪并自动回退东财。"""
    s = str(code or "").strip()
    is_bse = s.startswith(("4", "8", "92"))
    order = (_fetch_kline_em_with_amt, _fetch_kline_sina_with_amt) if is_bse else (
        _fetch_kline_sina_with_amt, _fetch_kline_em_with_amt)
    last_err = None
    for fn in order:
        try:
            px, amt = fn(s)
            if px:
                return code, px, amt
        except Exception as exc:
            last_err = exc
    if last_err is not None:
        raise last_err
    return code, {}, {}


def _fetch_kline_sina_window_with_amt(code, datalen=40):
    """新浪未复权日线小窗口（含成交额元，增量日更回填 ADV20 专用）。"""
    url = ("https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
           "CN_MarketData.getKLineData?symbol={code}&scale=240&ma=no&datalen={n}").format(
        code=_tx_code(code), n=int(datalen))
    txt = _http(url, retries=3)
    return _parse_sina_klines_with_amt(json.loads(txt))


def _fetch_kline_em_window_with_amt(code, beg):
    """东财 push2his 未复权日线窗口（含成交额元，多主机轮询）。"""
    url = ("https://{HOST}/api/qt/stock/kline/get?secid={secid}"
           "&fields1=f1,f2,f3&fields2=f51,f53,f57&klt=101&fqt=0&beg={beg}&end=20500101").format(
        HOST="{HOST}", secid=_em_secid(code), beg=str(beg).replace("-", ""))
    txt = _http(url, retries=4, hosts=EM_KLINE_HOSTS)
    return _parse_em_klines_with_amt(json.loads(txt))


def _fetch_kline_delta_with_amt(code, since, datalen=40):
    """返回 (新增未复权日线 {date>since: close}, 窗口成交额 {date: amount_yuan})。"""
    s = str(code or "").strip()
    is_bse = s.startswith(("4", "8", "92"))
    if is_bse:
        fns = (lambda: _fetch_kline_em_window_with_amt(s, since),)
    else:
        fns = (lambda: _fetch_kline_sina_window_with_amt(s, datalen),
               lambda: _fetch_kline_em_window_with_amt(s, since))
    last_err = None
    for fn in fns:
        try:
            px, amt = fn()
            if px:
                return ({d: v for d, v in px.items() if d > since},
                        {d: a for d, a in amt.items() if a >= 0})
        except Exception as exc:
            last_err = exc
    if last_err is not None:
        raise last_err
    return {}, {}


def _fetch_industry(code):
    filt = "(SECURITY_CODE%3D%22" + code + "%22)"
    try:
        rows = _em_paged("RPT_F10_BASIC_ORGINFO",
                         "SECURITY_CODE,EM2016,INDUSTRYCSRC1", filt, workers=2)
        if rows:
            return code, (rows[0].get("EM2016") or
                          rows[0].get("INDUSTRYCSRC1") or "未知")
    except Exception:
        pass
    return code, "未知"


# ---------- 全市场事实源构建 ----------

def _end_year_exclusive():
    """动态截止年份（含当年），杜绝硬编码 2027 导致跨年静默漏抓。"""
    return datetime.date.today().year + 1


def _years_range():
    # 与价格起点（新浪 datalen=6000，约 2001 年）对齐，避免早期分红缺失
    # 让「连续分红 5 年」判据失真。东财分红接口实测支持 2001 年起。
    return list(range(2001, _end_year_exclusive()))


def build_dividends():
    """全市场分红：按报告期批量拉，返回 (rows, 候选池代码列表, 名称映射)。

    候选池 = 历史累计现金分红 >= MIN_DIV_YEARS 年的股票全集（年报口径）。
    """
    rds = [f"{y}-{mm}-{dd}" for y in _years_range()
           for mm, dd in (("12", "31"), ("06", "30"), ("09", "30"), ("03", "31"))]
    allrows = []
    with ThreadPoolExecutor(max_workers=8) as ex:
        def one(rd):
            filt = "(REPORT_DATE%3D%27" + rd + "%27)"
            return _em_paged("RPT_SHAREBONUS_DET",
                             "SECURITY_CODE,SECURITY_NAME_ABBR,REPORT_DATE,"
                             "PRETAX_BONUS_RMB,BONUS_IT_RATIO,NOTICE_DATE,"
                             "EX_DIVIDEND_DATE,ASSIGN_PROGRESS", filt)
        for rows in ex.map(one, rds):
            allrows.extend(rows)
    by_year, names = {}, {}
    for r in allrows:
        rd = str(r.get("REPORT_DATE") or "")[:10]
        if not rd.endswith("-12-31"):
            continue
        if (r.get("PRETAX_BONUS_RMB") or 0) <= 0:
            continue
        code = r["SECURITY_CODE"]
        by_year.setdefault(code, set()).add(rd[:4])
        names[code] = r.get("SECURITY_NAME_ABBR") or code
    cand = sorted(c for c, ys in by_year.items() if len(ys) >= MIN_DIV_YEARS)
    return allrows, cand, names


def _fin_from_rows(rows, codes):
    """从财报原始行整理为 {code: [{report,notice,sjltz,deps}]}。"""
    want = set(codes) if codes is not None else None
    out = {}
    for r in rows:
        code = r.get("SECURITY_CODE")
        if want is not None and code not in want:
            continue
        notice = str(r.get("NOTICE_DATE") or "")[:10]
        report = str(r.get("REPORTDATE") or "")[:10]
        sjltz = r.get("SJLTZ")
        if len(notice) != 10 or sjltz is None:
            continue
        try:
            sjltz = float(sjltz)
        except (ValueError, TypeError):
            continue
        deps = r.get("DEDUCT_BASIC_EPS")
        try:
            deps = float(deps) if deps is not None else None
        except (ValueError, TypeError):
            deps = None
        out.setdefault(code, []).append({"report": report, "notice": notice,
                                         "sjltz": sjltz, "deps": deps})
    for v in out.values():
        v.sort(key=lambda x: (x["notice"], x.get("report", "")))
    return out


def build_financials(codes=None):
    """全市场业绩：按报告期批量拉；返回 {code: [{report,notice,sjltz,deps}]}。"""
    periods = [f"{y}-{mm}-{dd}" for y in range(2005, _end_year_exclusive())
               for mm, dd in [("03", "31"), ("06", "30"), ("09", "30"), ("12", "31")]]
    rows = []
    with ThreadPoolExecutor(max_workers=8) as ex:
        def one(rd):
            filt = "(REPORTDATE%3D%27" + rd + "%27)"
            return _em_paged("RPT_LICO_FN_CPD",
                             "SECURITY_CODE,REPORTDATE,NOTICE_DATE,SJLTZ,DEDUCT_BASIC_EPS", filt)
        for part in ex.map(one, periods):
            rows.extend(part)
    return _fin_from_rows(rows, codes)


def _debt_from_rows(rows, codes):
    """从资产负债表原始行整理为 {code: [{report,notice,dar}]}。"""
    want = set(codes) if codes is not None else None
    out = {}
    for r in rows:
        code = r.get("SECURITY_CODE")
        if want is not None and code not in want:
            continue
        notice = str(r.get("NOTICE_DATE") or "")[:10]
        report = str(r.get("REPORT_DATE") or "")[:10]
        dar = r.get("DEBT_ASSET_RATIO")
        if len(notice) != 10 or len(report) != 10 or dar is None:
            continue
        try:
            dar = float(dar)
        except (ValueError, TypeError):
            continue
        out.setdefault(code, []).append({"report": report, "notice": notice, "dar": dar})
    for v in out.values():
        v.sort(key=lambda x: (x["notice"], x.get("report", "")))
    return out


def build_debts(codes=None):
    """全市场资产负债率：按半年报/年报批量拉；返回 {code: [{report,notice,dar}]}。"""
    periods = [f"{y}-{mm}-{dd}" for y in range(2005, _end_year_exclusive())
               for mm, dd in [("06", "30"), ("12", "31")]]
    rows = []
    with ThreadPoolExecutor(max_workers=8) as ex:
        def one(rd):
            filt = "(REPORT_DATE%3D%27" + rd + "%27)"
            return _em_paged("RPT_DMSK_FN_BALANCE",
                             "SECURITY_CODE,REPORT_DATE,NOTICE_DATE,DEBT_ASSET_RATIO", filt)
        for part in ex.map(one, periods):
            rows.extend(part)
    return _debt_from_rows(rows, codes)


def build_prices(codes, batch=400, workers=8):
    """全市场未复权日线：分批并发，逐只失败隔离；返回 {code: {date: px}}。"""
    prices, fail = {}, []
    for i in range(0, len(codes), batch):
        chunk = codes[i:i + batch]
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = [ex.submit(_fetch_kline, c) for c in chunk]
            for f in as_completed(futs):
                try:
                    code, px = f.result()
                except Exception:
                    continue
                if px:
                    prices[code] = px
                else:
                    fail.append(code)
    return prices, fail


def build_prices_and_amounts(codes, batch=400, workers=8):
    """全市场未复权日线与成交额（元）：分批并发，逐只失败隔离；返回 (prices, amounts, fail)。"""
    prices, amounts, fail = {}, {}, []
    for i in range(0, len(codes), batch):
        chunk = codes[i:i + batch]
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = [ex.submit(_fetch_kline_with_amt, c) for c in chunk]
            for f in as_completed(futs):
                try:
                    code, px, amt = f.result()
                except Exception:
                    continue
                if px:
                    prices[code] = px
                    if amt:
                        amounts[code] = amt
                else:
                    fail.append(code)
    return prices, amounts, fail


def build_industries(codes, batch=300, workers=10):
    out = {}
    for i in range(0, len(codes), batch):
        chunk = codes[i:i + batch]
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for code, ind in ex.map(_fetch_industry, chunk):
                out[code] = ind
    return out


def _div_records(allrows, codes, as_of=None):
    """按候选代码整理分红与送转记录（原文口径，仅实施分配）。

    - as_of 为数据截止日（价格末日）：除权日在其之后的记录是「未来已公告、
      尚未实施」的事件，东财可能提前标记为实施分配，必须剔除以免未来函数。
    - 保留纯送转记录（cash10 == 0 且 bonus10 > 0）：未复权价格体系下，
      若丢弃纯送转，除权日股价腰斩而股数未翻倍会导致组合净值凭空暴跌。
      纯送转在引擎层仅做股数与复权调整，不计入连续现金分红年数。
    """
    out = {c: [] for c in codes}
    for r in allrows:
        code = r.get("SECURITY_CODE")
        if code not in out or r.get("ASSIGN_PROGRESS") != "实施分配":
            continue
        year_s = str(r.get("REPORT_DATE") or "")[:10]
        notice = str(r.get("NOTICE_DATE") or "")[:10]
        ex_date = str(r.get("EX_DIVIDEND_DATE") or "")[:10]
        if len(year_s) != 10 or len(notice) != 10 or len(ex_date) != 10:
            continue
        if as_of and ex_date > as_of:
            continue
        try:
            cash10 = float(r.get("PRETAX_BONUS_RMB") or 0)
            bonus10 = float(r.get("BONUS_IT_RATIO") or 0)
        except (ValueError, TypeError):
            continue
        if cash10 <= 0 and bonus10 <= 0:
            continue
        out[code].append({"year": int(year_s[:4]), "notice": notice,
                          "ex_date": ex_date, "cash10": cash10,
                          "bonus10": bonus10})
    for v in out.values():
        v.sort(key=lambda x: (x["ex_date"], x["year"]))
    return out


RAW_DIV = data_path(".dividend_div_raw.json", BASE)
RAW_UNI = data_path(".dividend_universe_raw.json", BASE)
RAW_FIN = data_path(".dividend_fin_raw.json", BASE)
RAW_DEBT = data_path(".dividend_debt_raw.json", BASE)
RAW_IND = data_path(".dividend_industry_raw.json", BASE)
RAW_PX = data_path(".dividend_price_raw.json", BASE)
RAW_AMT = data_path(".dividend_amount_raw.json", BASE)
RAW_DELISTED = data_path(".dividend_delisted_raw.json", BASE)


def load_delisted_raw():
    """加载已退市高息 A 股历史事实源（由 scripts/fetch_delisted_baostock.py 生成）。"""
    for path in (RAW_DELISTED, os.path.join(BASE, ".dividend_delisted_raw.json")):
        d = read_json(path)
        if isinstance(d, dict) and isinstance(d.get("stocks"), list):
            return d
    return None


def _assemble(cand, names, allrows, finrows, debtrows, inds, prices, t0, amounts=None):
    """把已落盘的 raw 事实源组装为 universe + cache（不再联网）。"""
    # 数据截止 = 全局价格末日；剔除未来除权事件，杜绝未来函数
    as_of = max(max(p) for p in prices.values() if p)
    divs = _div_records(allrows, cand, as_of=as_of)
    fin = {c: [f for f in fs if f["notice"] <= as_of]
           for c, fs in _fin_from_rows(finrows, cand).items()}
    debt = {c: [d for d in ds if d["notice"] <= as_of]
            for c, ds in _debt_from_rows(debtrows, cand).items()}
    keep = [c for c in cand if prices.get(c) and divs.get(c) and fin.get(c)]
    keep_set = set(keep)
    stocks = [{"code": c, "name": names.get(c, c), "industry": inds.get(c, "未知")}
              for c in keep]
    prices_out = {c: prices[c] for c in keep}
    divs_out = {c: divs[c] for c in keep}
    fin_out = {c: fin[c] for c in keep}
    debt_out = {c: debt.get(c, []) for c in keep}

    # 合并历史已退市高息 A 股（由 scripts/fetch_delisted_baostock.py 免费拉取）
    delisted_included = 0
    delisted_raw = load_delisted_raw()
    if delisted_raw:
        d_px = delisted_raw.get("prices") or {}
        d_dv = delisted_raw.get("divs") or {}
        d_fn = delisted_raw.get("fin") or {}
        d_db = delisted_raw.get("debt") or {}
        for item in delisted_raw.get("stocks") or []:
            c = str(item.get("code") or "").strip()
            if not c or c in keep_set:
                continue
            px_c = d_px.get(c)
            dv_c = [e for e in (d_dv.get(c) or []) if e.get("ex_date", "") <= as_of]
            fn_c = [f for f in (d_fn.get(c) or []) if f.get("notice", "") <= as_of]
            db_c = [x for x in (d_db.get(c) or []) if x.get("notice", "") <= as_of]
            if not (px_c and dv_c and fn_c):
                continue
            keep_set.add(c)
            prices_out[c] = px_c
            divs_out[c] = dv_c
            fin_out[c] = fn_c
            debt_out[c] = db_c
            stocks.append({
                "code": c,
                "name": item.get("name") or c,
                "industry": item.get("industry") or "未知",
                "delisted": True,
                "last_trade_day": item.get("last_trade_day") or max(px_c),
            })
            delisted_included += 1

    bse_included = sum(1 for st_i in stocks if str(st_i["code"]).startswith(("4", "8", "92")))
    uni = {
        "source": "https://xueqiu.com/5956645909/132703196",
        "strategy": "A 股红利低波质量增强策略（D8）",
        "note": ("全市场扫描：候选池由分红数据派生（历史有现金分红≥{}个年度）"
                 "作宽松超集，非人工样本股；回测{}只（含北交所{}只、已退市{}只，缺日线{}只）。实际买入按"
                 "「连续分红≥{}年 + 扣非同比>-10% + 非金融负债率<=65% + TR-MA60」逐日严格判定。"
                 ).format(MIN_DIV_YEARS, len(stocks), bse_included, delisted_included,
                          len(cand) - len(keep), MIN_DIV_YEARS),
        "min_div_years": MIN_DIV_YEARS,
        "candidate_total": len(cand) + delisted_included,
        "excluded_no_price": len(cand) - len(keep),
        "bse_included": bse_included,
        "delisted_included": delisted_included,
        "stocks": stocks,
    }
    atomic_write_json(UNIVERSE, uni)
    data = {"prices": prices_out,
            "divs": divs_out,
            "fin": fin_out,
            "debt": debt_out,
            "price_end": max(max(p) for p in prices_out.values() if p),
            "updated": datetime.date.today().isoformat(),
            "market_scan": True}
    if isinstance(amounts, dict) and amounts:
        amts_out = {c: amounts[c] for c in keep if amounts.get(c)}
        if amts_out:
            data["amounts"] = amts_out
    atomic_write_json(CACHE_PATH, data)
    _MEM["data"], _MEM["ts"], _MEM["sig"] = data, time.time(), _disk_sig()
    print("[dividend] 组装完成: universe {} 只 cache {:.0f}MB ({:.0f}s)".format(
        len(stocks), os.path.getsize(CACHE_PATH) / 1024 / 1024, time.time() - t0), flush=True)
    return data


def incremental_update(today=None, delta_fetcher=None, min_coverage=0.90, max_workers=8, codes=None):
    """增量日更（治本路径）：仅追加 price_end 之后的新交易日价格与窗口成交额，复用缓存其余事实源。

    与 rebuild_all(use_raw=False) 的本质区别：
    - 分红/财报/负债/行业是季度/年度低频数据，日更重抓属浪费且触发东财限流；
    - 全历史价格已在缓存，逐只重抓 6000+ 条是沙箱卡死的根因；
    - 本函数只抓每只窗口内新增日（顺带回填近 40 日成交额），4098 只 × 8 并发约 1-2 分钟即可完成。

    防污染约束：
    - 只接受 date > 旧 price_end 且 <= today 的未复权收盘价（排除未来函数）；
    - 至少 min_coverage 比例的候选股成功取到新价才推进 price_end，否则 fail-closed；
    - 原子写盘，失败不改旧缓存。
    返回 dict(price_end, updated, added, coverage, stale)；异常时向上抛，由后台线程记录。
    """
    today = today or today_cn()
    disk = _read_cache_disk()
    if not isinstance(disk, dict) or not isinstance(disk.get("prices"), dict):
        raise RuntimeError("增量更新失败：磁盘缓存无有效 prices")
    old_pe = str(disk.get("price_end") or "")[:10]
    if len(old_pe) != 10:
        raise RuntimeError("增量更新失败：磁盘缓存无有效 price_end")
    today_s = today.isoformat() if hasattr(today, "isoformat") else str(today)[:10]
    if old_pe >= today_s:
        return {"price_end": old_pe, "updated": 0, "added": 0, "coverage": 1.0, "stale": False}

    fetch = delta_fetcher or _fetch_kline_delta_with_amt
    if codes is None:
        uni = load_universe()
        codes = [s["code"] for s in uni["stocks"]]
    codes = list(codes)
    prices = disk["prices"]
    pending_px = {}
    pending_amts = {}
    new_dates = set()
    updated = 0
    added = 0
    t0 = time.time()

    for i in range(0, len(codes), 400):
        chunk = codes[i:i + 400]
        with ThreadPoolExecutor(max_workers=max_workers) as ex:
            futs = {ex.submit(fetch, c, old_pe): c for c in chunk}
            for f in as_completed(futs):
                c = futs[f]
                try:
                    res = f.result()
                except Exception:
                    continue
                if isinstance(res, tuple) and len(res) == 2:
                    delta, win_amt = res
                elif isinstance(res, dict):
                    delta, win_amt = res, None
                else:
                    continue
                if not isinstance(delta, dict):
                    continue
                accepted = {d: v for d, v in delta.items()
                            if old_pe < d <= today_s and isinstance(v, (int, float)) and v > 0}
                if not accepted:
                    continue
                series = prices.get(c)
                if not isinstance(series, dict):
                    continue
                pending_px[c] = accepted
                if isinstance(win_amt, dict) and win_amt:
                    acc_amt = {
                        str(d)[:10]: float(a)
                        for d, a in win_amt.items()
                        if len(str(d)) >= 10 and str(d)[:10] <= today_s
                        and isinstance(a, (int, float)) and a >= 0
                    }
                    if acc_amt:
                        pending_amts[c] = acc_amt
                new_dates.update(accepted)
                updated += 1
                added += len(accepted)

    coverage = updated / max(1, len(codes))
    if not new_dates or coverage < min_coverage:
        raise RuntimeError(
            "增量更新失败：新增覆盖 {:.1%} < 门槛 {:.0%}，拒绝推进 price_end（fail-closed）".format(
                coverage, min_coverage))
    for c, accepted in pending_px.items():
        prices[c].update(accepted)
    if pending_amts:
        amts = disk.get("amounts")
        if not isinstance(amts, dict):
            amts = {}
            disk["amounts"] = amts
        for c, acc_amt in pending_amts.items():
            cur = amts.get(c)
            if not isinstance(cur, dict):
                cur = {}
            was_full = len(cur) > 160
            cur.update(acc_amt)
            if (not was_full) and len(cur) > 160:
                keep_keys = sorted(cur)[-160:]
                cur = {k: cur[k] for k in keep_keys}
            amts[c] = cur
    new_pe = max(new_dates)
    disk["price_end"] = new_pe
    disk["updated"] = now_cn().isoformat()
    disk["market_scan"] = True
    atomic_write_json(CACHE_PATH, disk)
    with _LOCK:
        _MEM["data"], _MEM["ts"], _MEM["sig"] = disk, time.time(), _disk_sig()
    print("[dividend] 增量更新完成: {} -> {} 更新{}只/{}只 新增{}点 覆盖{:.1%} 成交额回填{}只 ({:.0f}s)".format(
        old_pe, new_pe, updated, len(codes), added, coverage, len(pending_amts), time.time() - t0), flush=True)
    return {"price_end": new_pe, "updated": updated, "added": added,
            "coverage": coverage, "amt_updated": len(pending_amts), "stale": False}


def rebuild_all(use_raw=True):
    """全量重建：分红 -> 候选池 -> 财报/负债/价格/行业 -> 组装 universe + cache。"""
    t0 = time.time()
    if use_raw and all(os.path.exists(p) for p in
                       (RAW_DIV, RAW_UNI, RAW_FIN, RAW_DEBT, RAW_IND, RAW_PX)):
        try:
            with open(RAW_DIV, encoding="utf-8") as f:
                allrows = json.load(f)
            with open(RAW_UNI, encoding="utf-8") as f:
                uni_raw = json.load(f)
            with open(RAW_FIN, encoding="utf-8") as f:
                finrows = json.load(f)
            with open(RAW_DEBT, encoding="utf-8") as f:
                debtrows = json.load(f)
            with open(RAW_IND, encoding="utf-8") as f:
                inds = json.load(f)
            with open(RAW_PX, encoding="utf-8") as f:
                prices = json.load(f)
            amounts = None
            if os.path.exists(RAW_AMT):
                with open(RAW_AMT, encoding="utf-8") as f:
                    amounts = json.load(f)
            cand = uni_raw["cand"]
            names = uni_raw["names"]
            print("[dividend] 复用 raw: 分红{} 候选{} 财报{} 负债{} 行业{} 价格{} ({:.0f}s)".format(
                len(allrows), len(cand), len(finrows), len(debtrows), len(inds), len(prices),
                time.time() - t0), flush=True)
            return _assemble(cand, names, allrows, finrows, debtrows, inds, prices, t0, amounts=amounts)
        except Exception as e:
            print("[dividend] raw 复用失败，转联网重建:", str(e)[:100], flush=True)
    return _rebuild_network(t0)


def _rebuild_network(t0):
    """联网全量重建（raw 缺失时的兜底路径）：抓取后落盘 raw，再统一组装。"""
    allrows, cand, names = build_dividends()
    print("[dividend] 分红记录 {} 候选池 {} 只 ({:.0f}s)".format(
        len(allrows), len(cand), time.time() - t0), flush=True)
    fin = build_financials(cand)
    print("[dividend] 财报 {} 只 ({:.0f}s)".format(len(fin), time.time() - t0), flush=True)
    debt = build_debts(cand)
    print("[dividend] 负债率 {} 只 ({:.0f}s)".format(len(debt), time.time() - t0), flush=True)
    prices, amounts, fail = build_prices_and_amounts(cand)
    print("[dividend] 价格 {} 只 成交额 {} 只 失败 {} ({:.0f}s)".format(
        len(prices), len(amounts), len(fail), time.time() - t0), flush=True)
    inds = build_industries(cand)
    atomic_write_json(RAW_DIV, allrows)
    atomic_write_json(RAW_UNI, {"cand": cand, "names": names})
    fin_raw = [{"SECURITY_CODE": c, "REPORTDATE": f["report"],
                "NOTICE_DATE": f["notice"], "SJLTZ": f["sjltz"],
                "DEDUCT_BASIC_EPS": f.get("deps")}
               for c, fs in fin.items() for f in fs]
    debt_raw = [{"SECURITY_CODE": c, "REPORT_DATE": d["report"],
                 "NOTICE_DATE": d["notice"], "DEBT_ASSET_RATIO": d["dar"]}
                for c, ds in debt.items() for d in ds]
    atomic_write_json(RAW_FIN, fin_raw)
    atomic_write_json(RAW_DEBT, debt_raw)
    atomic_write_json(RAW_IND, inds)
    atomic_write_json(RAW_PX, prices)
    if amounts:
        atomic_write_json(RAW_AMT, amounts)
    return _assemble(cand, names, allrows, fin_raw, debt_raw, inds, prices, t0, amounts=amounts)


# ---------- 对外接口 ----------


def load_st_events():
    """加载 Point-in-Time ST 戴帽/摘帽历史时间线（{code: [[date, is_st], ...]}）。"""
    for p in (data_path("dividend_st_events.json", BASE), ST_EVENTS_PATH):
        d = read_json(p)
        if isinstance(d, dict) and isinstance(d.get("events"), dict):
            return d["events"]
    return {}


def load_universe():
    d = read_json(UNIVERSE)
    if not d or not isinstance(d.get("stocks"), list) or not d["stocks"]:
        raise RuntimeError("股息率股票池事实源不可用，请 rebuild_all()")
    return d


def _existing_cache_path():
    """返回当前实际存在的磁盘缓存路径：优先明文 .json，其次预压缩 .json.xz（部署减小上传体积用）。"""
    if os.path.exists(CACHE_PATH):
        return CACHE_PATH
    xz = CACHE_PATH + ".xz"
    if os.path.exists(xz):
        return xz
    return CACHE_PATH


def _read_cache_disk():
    """读取磁盘缓存：明文 JSON 优先，缺失时回退读取 lzma 压缩的 .json.xz；失败返回 None（fail-closed）。"""
    try:
        if os.path.exists(CACHE_PATH):
            return read_json(CACHE_PATH)
        xz = CACHE_PATH + ".xz"
        if os.path.exists(xz):
            with lzma.open(xz, "rb") as f:
                return json.load(f)
    except Exception:
        return None
    return None


def _disk_sig(path=None):
    """返回磁盘缓存文件的轻量指纹 (mtime_ns, size, ino)，用于 O(1) 检测外部进程刷新。"""
    target = path or _existing_cache_path()
    try:
        st = os.stat(target)
        return (st.st_mtime_ns, st.st_size, st.st_ino)
    except OSError:
        return None


_CN_TZ = datetime.timezone(datetime.timedelta(hours=8))

# 中国 A 股法定休市工作日（2025–2027）；覆盖元旦/春节/清明/劳动节/端午/中秋/国庆，
# 超出范围的年份优雅退化为周一至周五工作日计数，防止长假后误判陈旧触发全量联网重建。
CN_HOLIDAYS = frozenset({
    # 2025
    "2025-01-01",
    "2025-01-28", "2025-01-29", "2025-01-30", "2025-01-31",
    "2025-02-03", "2025-02-04",
    "2025-04-04",
    "2025-05-01", "2025-05-02", "2025-05-05",
    "2025-06-02",
    "2025-10-01", "2025-10-02", "2025-10-03", "2025-10-06", "2025-10-07", "2025-10-08",
    # 2026
    "2026-01-01", "2026-01-02",
    "2026-02-16", "2026-02-17", "2026-02-18", "2026-02-19", "2026-02-20", "2026-02-23",
    "2026-04-06",
    "2026-05-01", "2026-05-04", "2026-05-05",
    "2026-06-19",
    "2026-09-25",
    "2026-10-01", "2026-10-02", "2026-10-05", "2026-10-06", "2026-10-07",
    # 2027
    "2027-01-01",
    "2027-02-05", "2027-02-08", "2027-02-09", "2027-02-10", "2027-02-11", "2027-02-12",
    "2027-04-05",
    "2027-05-03", "2027-05-04", "2027-05-05",
    "2027-06-09",
    "2027-09-15",
    "2027-10-01", "2027-10-04", "2027-10-05", "2027-10-06", "2027-10-07",
})


def today_cn():
    """返回北京时间（Asia/Shanghai, UTC+8）当前日期，避免云端服务器 EST/UTC 时区漂移。"""
    return datetime.datetime.now(_CN_TZ).date()


def now_cn():
    """返回北京时间（Asia/Shanghai, UTC+8）当前 datetime。"""
    return datetime.datetime.now(_CN_TZ)


def is_cn_trading_day(d):
    """判断给定日期是否为 A 股交易日（排除周末及法定休市日）。"""
    return d.weekday() < 5 and d.isoformat() not in CN_HOLIDAYS


def _trading_days_elapsed(price_end, today):
    """price_end 之后至 today（含）之间经过的 A 股交易日数（排除周末与法定节假日）。"""
    if price_end >= today:
        return 0
    n = 0
    d = price_end + datetime.timedelta(days=1)
    while d <= today:
        if is_cn_trading_day(d):
            n += 1
        d += datetime.timedelta(days=1)
    return n


def _weekdays_elapsed(price_end, today):
    """兼容旧调用别名：转发至 A 股交易日计数 _trading_days_elapsed。"""
    return _trading_days_elapsed(price_end, today)


def _is_fresh(disk, max_age_days=CACHE_MAX_AGE_DAYS, today=None):
    """检查磁盘缓存是否在有效窗口内（严格按真实行情截止日 price_end 与 A 股交易日历校验）。

    周末与法定节假日（春节/国庆等）不计入滞后，避免长假后首个交易日误判陈旧
    而触发耗时的全量联网重建。
    """
    if max_age_days is None:
        return True
    if not isinstance(disk, dict):
        return False
    pe = disk.get("price_end") or ""
    if not isinstance(pe, str) or len(pe) < 10:
        return False
    try:
        dt = datetime.date.fromisoformat(pe[:10])
    except ValueError:
        return False
    return _trading_days_elapsed(dt, today or today_cn()) <= max_age_days


_BG_LOCK = threading.Lock()
_BG_COOLDOWN_SEC = 1800.0
_BG_TIMEOUT_SEC = 900.0  # 有界超时：增量正常 1-2 分钟，15 分钟即判卡死并释放占位（防永久 running）
_BG_STATE_PATH = data_path(".dividend_refresh_state.json", BASE)
_BG_STATE = {
    "running": False,
    "reason": "",
    "last_start": 0.0,
    "last_end": 0.0,
    "last_ok": None,
    "last_error": "",
    "last_price_end": "",
    "timed_out": False,
}


def _bg_load_state():
    """启动时从磁盘恢复刷新状态（进程重启不丢 last_ok/last_error/last_end）；running 强制归零。"""
    try:
        d = read_json(_BG_STATE_PATH)
        if isinstance(d, dict):
            for k in ("reason", "last_start", "last_end", "last_ok", "last_error",
                      "last_price_end", "timed_out"):
                if k in d:
                    _BG_STATE[k] = d[k]
    except Exception:
        pass
    # 进程重启后任何在途线程都已消失，running 必须归零，杜绝「僵尸占位」。
    _BG_STATE["running"] = False


def _bg_save_state():
    """原子落盘刷新状态（调用方须持 _BG_LOCK）。"""
    try:
        atomic_write_json(_BG_STATE_PATH, dict(_BG_STATE))
    except Exception:
        pass


_bg_load_state()


def get_refresh_status():
    """返回后台股息增量刷新状态快照（供健康探针与监控排查，绝不阻塞）。"""
    with _BG_LOCK:
        st = dict(_BG_STATE)
    return {
        "running": bool(st["running"]),
        "reason": st["reason"],
        "last_ok": st["last_ok"],
        "last_error": st["last_error"],
        "last_price_end": st["last_price_end"],
        "timed_out": bool(st.get("timed_out")),
        "last_end": time.strftime("%Y-%m-%d %H:%M", time.localtime(st["last_end"])) if st["last_end"] else None,
    }


def trigger_async_refresh(reason="stale", force=False, runner=None, timeout=None):
    """非阻塞触发后台增量刷新（独立锁 + 失败冷却 + 有界超时 + 状态持久化）。

    治本要点：
    - 默认 runner 从 rebuild_all(use_raw=False) 改为 incremental_update()，杜绝全历史重抓卡死；
    - 有界超时：worker 在 timeout 秒内未完成即判失败并释放 running 占位，杜绝永久僵尸；
    - 状态落盘：每次结束原子写 .dividend_refresh_state.json，进程重启后可见 last_ok/last_error。

    返回 True 表示本次成功拉起线程；False 表示已在运行或处于冷却期。
    """
    now = time.time()
    with _BG_LOCK:
        if _BG_STATE["running"]:
            return False
        if (not force) and _BG_STATE["last_end"] > 0 and (now - _BG_STATE["last_end"]) < _BG_COOLDOWN_SEC:
            return False
        _BG_STATE["running"] = True
        _BG_STATE["reason"] = str(reason or "stale")
        _BG_STATE["last_start"] = now
        _BG_STATE["last_error"] = ""
        _BG_STATE["timed_out"] = False
        _bg_save_state()

    fn = runner or incremental_update
    budget = float(timeout) if timeout else _BG_TIMEOUT_SEC

    def _worker():
        ok = False
        err = ""
        pe = ""
        ex = ThreadPoolExecutor(max_workers=1)
        try:
            fut = ex.submit(fn)
            try:
                res = fut.result(timeout=budget)
            except TimeoutError:
                err = "后台刷新超时 >{}s，已释放占位（fail-closed）".format(int(budget))
                fut.cancel()
                with _BG_LOCK:
                    _BG_STATE["timed_out"] = True
                # 关键：wait=False，绝不在 worker 内等待卡死任务，否则超时形同虚设。
                # 卡死子线程随进程退出被回收；running 占位已在 finally 释放，下一轮可重入。
            else:
                if isinstance(res, dict) and not res.get("stale"):
                    ok = True
                    pe = str(res.get("price_end") or "")
                else:
                    err = str((res or {}).get("reason") or "refresh returned stale/empty")
        except Exception as exc:
            err = str(exc)[:200]
        finally:
            ex.shutdown(wait=False)
            with _BG_LOCK:
                _BG_STATE["running"] = False
                _BG_STATE["last_end"] = time.time()
                _BG_STATE["last_ok"] = ok
                _BG_STATE["last_error"] = err
                if pe:
                    _BG_STATE["last_price_end"] = pe
                _bg_save_state()
            print("[dividend-bg-refresh] reason={} ok={} price_end={} err={} timed_out={}".format(
                reason, ok, pe or "-", err or "-", _BG_STATE.get("timed_out")), flush=True)

    threading.Thread(target=_worker, name="dividend-bg-refresh", daemon=True).start()
    return True


def _valid(disk, codes):
    return (isinstance(disk, dict) and isinstance(disk.get("debt"), dict) and all(
        disk.get("prices", {}).get(c) and c in disk.get("divs", {})
        and c in disk.get("fin", {}) for c in codes))


def load_data(force=False, allow_network=True, max_age_days=CACHE_MAX_AGE_DAYS):
    """内存 TTL -> 磁盘缓存；数据缺失、过期或损坏时刷新或 fail-closed。

    allow_network=False 时（如 Web 请求路径防阻塞），缓存缺失或过期直接返回
    {"stale": True, "reason": ...}，由上层 compute() 触发 fail-closed。
    """
    with _LOCK:
        now = time.time()
        cur_sig = _disk_sig()
        if (not force and _MEM["data"] and now - _MEM["ts"] < _TTL
                and _MEM.get("sig") == cur_sig
                and _is_fresh(_MEM["data"], max_age_days)):
            return _MEM["data"]
        uni = load_universe()
        codes = [s["code"] for s in uni["stocks"]]
        disk = _read_cache_disk()
        if not force and _valid(disk, codes) and _is_fresh(disk, max_age_days):
            _MEM["data"], _MEM["ts"], _MEM["sig"] = disk, now, cur_sig
            return disk
        if not allow_network:
            return {"stale": True,
                    "reason": "磁盘缓存缺失或已超过 {} 天有效期".format(max_age_days)}
        try:
            return rebuild_all(use_raw=False)
        except Exception as exc:
            return {"stale": True, "reason": str(exc)}
