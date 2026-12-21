#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""免费拉取全量历史已退市 A 股的日线、分红、季报与资产负债率（支持增量续传、限速熔断与 Tushare 回退）。

运行后原子写入 $DATA_DIR/.dividend_delisted_raw.json，随后执行：
    python3 -c "import dividend_data; dividend_data.rebuild_all(use_raw=False)"
即可将「全量在市股 + 184 只北交所 920xxx + 全部历史退市高息 A 股」合并纳入股息率回测。

抗限流与容错特性：
1. 默认增量模式（--full 强制全量）：已退市股票属于不可变历史事实，跳过已抓取/已扫描标的。
2. 原子断点续传：每处理 N 只股票（默认 10 只）以及触发熔断/中断时立即原子落盘。
3. 限速 + 定期重连 + 连续失败熔断：默认请求间隔 0.25s，连续失败达阈值立即熔断，避免触发 IP 拉黑。
4. 多源回退（--source auto|baostock|tushare）：当 BaoStock 不可用且配置 TUSHARE_TOKEN 环境变量时，
   自动通过零依赖 HTTP POST 回退至 Tushare Pro；日线仍保留东财/新浪兜底。
"""
import argparse
import datetime
import json
import os
import socket
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from cache_io import atomic_write_json, data_path, read_json
import dividend_data as dd

OUT_PATH = data_path(".dividend_delisted_raw.json", ROOT)
MIN_DIV_YEARS = dd.MIN_DIV_YEARS

BS_DEFAULT_SLEEP = 0.25
BS_RECONNECT_EVERY = 200
BS_MAX_RETRY = 2
BS_CIRCUIT_BREAKER = 5
TUSHARE_API = "https://api.tushare.pro"
UA = "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"


class BaoStockCircuitOpenError(RuntimeError):
    """连续查询失败达到熔断阈值时抛出，停止继续请求 BaoStock。"""


class BaoStockQueryError(RuntimeError):
    """单次 BaoStock 查询在重试后仍失败：fail-closed 抛出，禁止返回空列表冒充「无数据」。"""


def is_ashare_bs_code(bs_code):
    """仅保留沪深 A 股（60xxxx / 688xxx / 00xxxx / 30xxxx），排除指数、B 股与基金。"""
    s = str(bs_code or "").strip().lower()
    if s.startswith("sh."):
        c = s[3:]
        return c.startswith(("60", "688", "689"))
    if s.startswith("sz."):
        c = s[3:]
        return c.startswith(("00", "30"))
    return False


def is_ashare_ts_code(ts_code):
    """判断 Tushare 代码（如 600001.SH / 000018.SZ）是否为沪深 A 股。"""
    s = str(ts_code or "").strip().upper()
    if "." not in s:
        return False
    c, ex = s.split(".", 1)
    if ex == "SH":
        return c.startswith(("60", "688", "689"))
    if ex == "SZ":
        return c.startswith(("00", "30"))
    return False


def strip_bs_code(bs_code):
    s = str(bs_code or "").strip()
    if "." not in s:
        return s
    left, right = s.split(".", 1)
    # 兼容 sh.600000 与 600000.SH 两种格式
    if left.lower() in ("sh", "sz", "bj"):
        return right
    return left


def to_ts_code(code):
    c = strip_bs_code(code)
    if len(c) != 6 or not c.isdigit():
        return None
    if c.startswith(("6", "9")):
        return c + ".SH"
    if c.startswith(("0", "2", "3")):
        return c + ".SZ"
    return None


def _fmt_ts_date(raw):
    s = str(raw or "").strip()
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        return s[:10]
    return ""


def parse_baostock_dividend(row, year):
    """将 BaoStock query_dividend_data 单行转为 dividend_core 分红事件结构。"""
    notice = str(row.get("dividPlanAnnounceDate") or row.get("dividOperateDate") or "")[:10]
    ex_date = str(row.get("dividOperateDate") or row.get("dividPayDate") or "")[:10]
    if len(notice) != 10 or len(ex_date) != 10:
        return None
    try:
        cash_ps = float(row.get("dividCashPsBeforeTax") or 0.0)
    except (ValueError, TypeError):
        cash_ps = 0.0
    try:
        stock_ps = float(row.get("dividStocksPs") or 0.0)
    except (ValueError, TypeError):
        stock_ps = 0.0
    try:
        reserve_ps = float(row.get("dividReserveToStockPs") or 0.0)
    except (ValueError, TypeError):
        reserve_ps = 0.0
    cash10 = round(cash_ps * 10.0, 6)
    bonus10 = round((stock_ps + reserve_ps) * 10.0, 6)
    if cash10 <= 0 and bonus10 <= 0:
        return None
    return {
        "year": int(year),
        "notice": notice,
        "ex_date": ex_date,
        "cash10": cash10,
        "bonus10": bonus10,
    }


def parse_tushare_dividend(row):
    """将 Tushare dividend 单行转为 dividend_core 分红事件结构。"""
    if str(row.get("div_proc") or "").strip() not in ("", "实施"):
        return None
    notice = _fmt_ts_date(row.get("ann_date") or row.get("imp_ann_date") or row.get("ex_date"))
    ex_date = _fmt_ts_date(row.get("ex_date") or row.get("pay_date"))
    end_dt = _fmt_ts_date(row.get("end_date"))
    if len(notice) != 10 or len(ex_date) != 10:
        return None
    try:
        year = int(end_dt[:4]) if len(end_dt) >= 4 else int(ex_date[:4]) - 1
    except ValueError:
        return None
    try:
        cash_ps = float(row.get("cash_div_tax") or row.get("cash_div") or 0.0)
    except (ValueError, TypeError):
        cash_ps = 0.0
    try:
        bo_ps = float(row.get("stk_bo_rate") or 0.0)
    except (ValueError, TypeError):
        bo_ps = 0.0
    try:
        co_ps = float(row.get("stk_co_rate") or 0.0)
    except (ValueError, TypeError):
        co_ps = 0.0
    cash10 = round(cash_ps * 10.0, 6)
    bonus10 = round((bo_ps + co_ps) * 10.0, 6)
    if cash10 <= 0 and bonus10 <= 0:
        return None
    return {
        "year": int(year),
        "notice": notice,
        "ex_date": ex_date,
        "cash10": cash10,
        "bonus10": bonus10,
    }


def parse_baostock_profit(rows):
    """将 BaoStock query_profit_data 季度行整理为 dividend_core 所需 fin 结构（含同比增速）。"""
    by_rp = {}
    parsed = []
    for r in rows:
        notice = str(r.get("pubDate") or "")[:10]
        report = str(r.get("statDate") or "")[:10]
        if len(notice) != 10 or len(report) != 10:
            continue
        try:
            np_val = float(r.get("netProfit")) if r.get("netProfit") not in (None, "") else None
        except (ValueError, TypeError):
            np_val = None
        try:
            eps_val = float(r.get("epsTTM")) if r.get("epsTTM") not in (None, "") else None
        except (ValueError, TypeError):
            eps_val = None
        if np_val is None and eps_val is None:
            continue
        by_rp[report] = np_val
        parsed.append({"report": report, "notice": notice, "np": np_val, "eps": eps_val})

    out = []
    for item in parsed:
        rp = item["report"]
        prev_rp = str(int(rp[:4]) - 1) + rp[4:]
        cur_np = item["np"]
        prv_np = by_rp.get(prev_rp)
        if cur_np is not None and prv_np is not None and abs(prv_np) > 1e-6:
            yoy = (cur_np - prv_np) / abs(prv_np) * 100.0
        elif cur_np is not None and cur_np <= 0:
            yoy = -100.0
        else:
            yoy = 0.0
        out.append({
            "report": rp,
            "notice": item["notice"],
            "sjltz": round(yoy, 2),
            "deps": item["eps"],
        })
    out.sort(key=lambda x: (x["notice"], x["report"]))
    return out


def parse_tushare_income(rows):
    """将 Tushare income 利润表行整理为 dividend_core 所需 fin 结构。"""
    by_rp = {}
    parsed = []
    for r in (rows or []):
        notice = _fmt_ts_date(r.get("f_ann_date") or r.get("ann_date"))
        report = _fmt_ts_date(r.get("end_date"))
        if len(notice) != 10 or len(report) != 10:
            continue
        raw_np = r.get("n_income_attr_p")
        if raw_np in (None, ""):
            raw_np = r.get("n_income")
        try:
            np_val = float(raw_np) if raw_np not in (None, "") else None
        except (ValueError, TypeError):
            np_val = None
        try:
            eps_val = float(r.get("basic_eps")) if r.get("basic_eps") not in (None, "") else None
        except (ValueError, TypeError):
            eps_val = None
        if np_val is None and eps_val is None:
            continue
        by_rp[report] = np_val
        parsed.append({"report": report, "notice": notice, "np": np_val, "eps": eps_val})

    out = []
    for item in parsed:
        rp = item["report"]
        prev_rp = str(int(rp[:4]) - 1) + rp[4:]
        cur_np = item["np"]
        prv_np = by_rp.get(prev_rp)
        if cur_np is not None and prv_np is not None and abs(prv_np) > 1e-6:
            yoy = (cur_np - prv_np) / abs(prv_np) * 100.0
        elif cur_np is not None and cur_np <= 0:
            yoy = -100.0
        else:
            yoy = 0.0
        out.append({
            "report": rp,
            "notice": item["notice"],
            "sjltz": round(yoy, 2),
            "deps": item["eps"],
        })
    out.sort(key=lambda x: (x["notice"], x["report"]))
    return out


def parse_baostock_balance(rows):
    """将 BaoStock query_balance_data 行整理为 dividend_core 所需 debt 结构（资产负债率 %）。"""
    out = []
    for r in rows:
        notice = str(r.get("pubDate") or "")[:10]
        report = str(r.get("statDate") or "")[:10]
        raw = r.get("liabilityToAsset")
        if len(notice) != 10 or len(report) != 10 or raw in (None, ""):
            continue
        try:
            dar = float(raw)
        except (ValueError, TypeError):
            continue
        if dar <= 1.5:
            dar *= 100.0
        out.append({"report": report, "notice": notice, "dar": round(dar, 2)})
    out.sort(key=lambda x: (x["notice"], x["report"]))
    return out


def parse_tushare_balance(rows):
    """将 Tushare balancesheet 行整理为 dividend_core 所需 debt 结构（资产负债率 %）。"""
    out = []
    for r in (rows or []):
        notice = _fmt_ts_date(r.get("f_ann_date") or r.get("ann_date"))
        report = _fmt_ts_date(r.get("end_date"))
        if len(notice) != 10 or len(report) != 10:
            continue
        try:
            liab = float(r.get("total_liab"))
            assets = float(r.get("total_assets"))
        except (ValueError, TypeError):
            continue
        if assets <= 0:
            continue
        dar = liab / assets * 100.0
        out.append({"report": report, "notice": notice, "dar": round(dar, 2)})
    out.sort(key=lambda x: (x["notice"], x["report"]))
    return out


def _rs_to_dicts(rs):
    fields = list(rs.fields or [])
    out = []
    while rs.error_code == "0" and rs.next():
        vals = rs.get_row_data()
        out.append(dict(zip(fields, vals)))
    return out


def tushare_post(api_name, token, params=None, fields="", timeout=20):
    """零依赖调用 Tushare Pro HTTP API，返回行字典列表。"""
    body = json.dumps({
        "api_name": api_name,
        "token": token,
        "params": params or {},
        "fields": fields or "",
    }).encode("utf-8")
    req = urllib.request.Request(
        TUSHARE_API,
        data=body,
        headers={"Content-Type": "application/json", "User-Agent": UA},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    if data.get("code") != 0:
        raise RuntimeError(f"Tushare {api_name} 失败: code={data.get('code')} msg={data.get('msg')}")
    payload = data.get("data") or {}
    cols = payload.get("fields") or []
    items = payload.get("items") or []
    return [dict(zip(cols, row)) for row in items]


class _BaoStockSession:
    """带限速、定期重连、退避重试与连续失败熔断的单会话 BaoStock 封装。"""

    def __init__(self, bs, sleep_sec=BS_DEFAULT_SLEEP, reconnect_every=BS_RECONNECT_EVERY,
                 max_retry=BS_MAX_RETRY, breaker_limit=BS_CIRCUIT_BREAKER):
        self.bs = bs
        self.sleep_sec = max(0.0, float(sleep_sec))
        self.reconnect_every = max(1, int(reconnect_every))
        self.max_retry = max(0, int(max_retry))
        self.breaker_limit = max(1, int(breaker_limit))
        self.query_count = 0
        self.consecutive_failures = 0
        self.retries = 0
        self.tripped = False
        self.logged_in = False

    def login_with_backoff(self, max_wait=30, interval=5):
        attempts = max(1, max_wait // max(1, interval) + 1)
        for attempt in range(attempts):
            try:
                lg = self.bs.login()
            except Exception:
                lg = None
            if lg is not None and str(getattr(lg, "error_code", "")) == "0":
                self.logged_in = True
                return True
            if attempt < attempts - 1:
                print(
                    f"[delisted] BaoStock 登录失败，冷却 {interval}s 后重试 ({attempt + 1}/{attempts})",
                    flush=True,
                )
                time.sleep(interval)
        return False

    def reconnect(self, delay=1.5):
        try:
            self.bs.logout()
        except Exception:
            pass
        self.logged_in = False
        time.sleep(delay)
        try:
            lg = self.bs.login()
        except Exception:
            return False
        ok = str(getattr(lg, "error_code", "")) == "0"
        self.logged_in = ok
        return ok

    def logout(self):
        if self.logged_in:
            try:
                self.bs.logout()
            except Exception:
                pass
            self.logged_in = False

    def query(self, fn, *args, **kwargs):
        if self.tripped:
            raise BaoStockCircuitOpenError("BaoStock 熔断已开启")
        if self.query_count > 0 and self.query_count % self.reconnect_every == 0:
            self.reconnect(delay=1.0)
        if self.sleep_sec > 0 and self.query_count > 0:
            time.sleep(self.sleep_sec)
        self.query_count += 1

        last_err = None
        for attempt in range(self.max_retry + 1):
            try:
                rs = fn(*args, **kwargs)
                if str(getattr(rs, "error_code", "")) != "0":
                    raise OSError(f"baostock error_code={getattr(rs, 'error_code', '')} {getattr(rs, 'error_msg', '')}")
                rows = _rs_to_dicts(rs)
                self.consecutive_failures = 0
                return rows
            except Exception as exc:
                last_err = exc
                if attempt >= self.max_retry:
                    break
                self.retries += 1
                if not self.reconnect(delay=1.5 * (attempt + 1)):
                    break

        self.consecutive_failures += 1
        if self.consecutive_failures >= self.breaker_limit:
            self.tripped = True
            raise BaoStockCircuitOpenError(
                f"BaoStock 连续失败 {self.consecutive_failures} 次触发熔断（最后错误: {last_err}）"
            )
        raise BaoStockQueryError(f"BaoStock 查询失败（重试 {self.max_retry} 次后放弃）: {last_err}") from last_err


def _discover_delisted(session, start_year=2006):
    """通过按半年抽样全市场在市名单，差集找出全部历史已退市 A 股。"""
    today = datetime.date.today()
    sample_dates = []
    for y in range(start_year, today.year + 1):
        for mm, dd_day in ((6, 15), (12, 15)):
            dt = datetime.date(y, mm, dd_day)
            if dt < today:
                sample_dates.append(dt.isoformat())

    ever_seen = {}
    latest_active = set()
    for back in range(0, 15):
        probe = (today - datetime.timedelta(days=back)).isoformat()
        rows = session.query(session.bs.query_all_stock, day=probe)
        if rows:
            for r in rows:
                c = r.get("code", "")
                if is_ashare_bs_code(c):
                    latest_active.add(c)
            break

    for sd in sample_dates:
        for offset in range(0, 10):
            probe = (datetime.date.fromisoformat(sd) + datetime.timedelta(days=offset)).isoformat()
            rows = session.query(session.bs.query_all_stock, day=probe)
            if rows:
                for r in rows:
                    c = r.get("code", "")
                    if is_ashare_bs_code(c):
                        ever_seen[c] = r.get("code_name") or ever_seen.get(c) or strip_bs_code(c)
                break

    delisted = {c: nm for c, nm in ever_seen.items() if c not in latest_active}
    return delisted


def _init_state(out_path, incremental=True):
    """加载已有退市股缓存用于增量续传，或返回空白状态。"""
    state = {
        "stocks_by_code": {},
        "prices": {},
        "divs": {},
        "fin": {},
        "debt": {},
        "scanned_codes": set(),
    }
    if not incremental:
        return state
    prev = read_json(out_path)
    if not isinstance(prev, dict):
        return state
    for s in (prev.get("stocks") or []):
        c = s.get("code")
        if c:
            state["stocks_by_code"][c] = s
    state["prices"] = dict(prev.get("prices") or {})
    state["divs"] = dict(prev.get("divs") or {})
    state["fin"] = dict(prev.get("fin") or {})
    state["debt"] = dict(prev.get("debt") or {})
    state["scanned_codes"] = set(prev.get("scanned_codes") or []) | set(state["stocks_by_code"].keys())
    return state


def _build_payload(state, source_label, min_div_years, total_scanned, mode, partial=False):
    stocks_out = [state["stocks_by_code"][c] for c in sorted(state["stocks_by_code"].keys())]
    return {
        "updated": datetime.date.today().isoformat(),
        "source": source_label,
        "mode": mode,
        "partial": bool(partial),
        "min_div_years": min_div_years,
        "delisted_scanned": max(int(total_scanned), len(state["scanned_codes"])),
        "delisted_included": len(stocks_out),
        "scanned_codes": sorted(state["scanned_codes"]),
        "stocks": stocks_out,
        "prices": state["prices"],
        "divs": state["divs"],
        "fin": state["fin"],
        "debt": state["debt"],
    }


def _fetch_delisted_via_tushare(state, out_path, token, min_div_years=MIN_DIV_YEARS,
                                only_codes=None, sleep_sec=0.25, checkpoint_every=10,
                                timeout=20, incremental=True):
    """通过 Tushare Pro HTTP API 增量拉取历史已退市高息 A 股。"""
    if only_codes:
        targets = {}
        for raw_c in only_codes:
            ts_c = to_ts_code(raw_c)
            if ts_c:
                targets[ts_c] = {"name": strip_bs_code(raw_c), "industry": "未知"}
    else:
        rows = tushare_post(
            "stock_basic", token,
            params={"list_status": "D"},
            fields="ts_code,symbol,name,industry,list_date,delist_date",
            timeout=timeout,
        )
        targets = {}
        for r in rows:
            ts_c = r.get("ts_code", "")
            if is_ashare_ts_code(ts_c):
                targets[ts_c] = {
                    "name": r.get("name") or strip_bs_code(ts_c),
                    "industry": r.get("industry") or "未知",
                }

    print(f"[delisted][tushare] 发现历史已退市 A 股 {len(targets)} 只（已缓存 {len(state['scanned_codes'])} 只）", flush=True)
    processed_new = 0
    mode = "incremental" if incremental else "full"

    for idx, (ts_code, meta) in enumerate(sorted(targets.items()), 1):
        code = strip_bs_code(ts_code)
        if incremental and not only_codes and code in state["scanned_codes"]:
            continue

        if sleep_sec > 0 and processed_new > 0:
            time.sleep(sleep_sec)

        try:
            raw_divs = tushare_post(
                "dividend", token,
                params={"ts_code": ts_code},
                fields="ts_code,end_date,ann_date,imp_ann_date,div_proc,cash_div_tax,cash_div,stk_bo_rate,stk_co_rate,ex_date,pay_date",
                timeout=timeout,
            )
        except Exception as exc:
            print(f"[delisted][tushare] {ts_code} dividend 失败: {exc}", flush=True)
            continue

        div_rows = []
        cash_years = set()
        for r in raw_divs:
            ev = parse_tushare_dividend(r)
            if ev:
                div_rows.append(ev)
                if ev["cash10"] > 0:
                    cash_years.add(ev["year"])

        if len(cash_years) < min_div_years:
            state["scanned_codes"].add(code)
            processed_new += 1
            if processed_new % checkpoint_every == 0:
                atomic_write_json(out_path, _build_payload(
                    state, "tushare_delisted_ashare", min_div_years, len(targets), mode, partial=True
                ))
            continue

        px = {}
        try:
            krows = tushare_post(
                "daily", token,
                params={"ts_code": ts_code, "start_date": "20010101"},
                fields="trade_date,close",
                timeout=timeout,
            )
            for r in krows:
                dt = _fmt_ts_date(r.get("trade_date"))
                try:
                    v = float(r.get("close") or 0)
                    if dt and v > 0:
                        px[dt] = v
                except (ValueError, TypeError):
                    continue
        except Exception:
            px = {}
        if not px:
            try:
                _, px = dd._fetch_kline(code)
            except Exception:
                px = {}
        if not px:
            state["scanned_codes"].add(code)
            processed_new += 1
            continue

        first_y = max(2005, int(min(px)[:4]))
        fins, debts = [], []
        try:
            inc_rows = tushare_post(
                "income", token,
                params={"ts_code": ts_code},
                fields="ann_date,f_ann_date,end_date,n_income_attr_p,n_income,basic_eps",
                timeout=timeout,
            )
            fins = parse_tushare_income(inc_rows)
        except Exception:
            fins = []
        try:
            bal_rows = tushare_post(
                "balancesheet", token,
                params={"ts_code": ts_code},
                fields="ann_date,f_ann_date,end_date,total_liab,total_assets",
                timeout=timeout,
            )
            debts = parse_tushare_balance(bal_rows)
        except Exception:
            debts = []
        if not fins:
            fins = [{"report": f"{first_y}-12-31", "notice": f"{first_y+1}-04-30", "sjltz": 0.0, "deps": None}]

        div_rows.sort(key=lambda x: (x["ex_date"], x["year"]))
        state["prices"][code] = px
        state["divs"][code] = div_rows
        state["fin"][code] = fins
        state["debt"][code] = debts
        state["stocks_by_code"][code] = {
            "code": code,
            "name": meta["name"],
            "industry": meta["industry"],
            "delisted": True,
            "last_trade_day": max(px),
        }
        state["scanned_codes"].add(code)
        processed_new += 1

        if processed_new % checkpoint_every == 0:
            payload = _build_payload(
                state, "tushare_delisted_ashare", min_div_years, len(targets), mode, partial=True
            )
            atomic_write_json(out_path, payload)
            print(
                f"[delisted][tushare] checkpoint: 已纳入 {len(state['stocks_by_code'])} 只 "
                f"(本轮新增处理 {processed_new}, 扫描 {idx}/{len(targets)})",
                flush=True,
            )

    payload = _build_payload(
        state, "tushare_delisted_ashare", min_div_years, len(targets), mode, partial=False
    )
    atomic_write_json(out_path, payload)
    print(f"[delisted][tushare] 完成：纳入 {payload['delisted_included']} 只高息已退市股 -> {out_path}", flush=True)
    return payload


def fetch_delisted_baostock(out_path=OUT_PATH, start_year=2006, min_div_years=MIN_DIV_YEARS,
                            only_codes=None, timeout=20, incremental=True,
                            sleep_sec=BS_DEFAULT_SLEEP, checkpoint_every=10,
                            source="auto", tushare_token=None,
                            breaker_limit=BS_CIRCUIT_BREAKER):
    socket.setdefaulttimeout(timeout)
    token = (tushare_token or os.environ.get("TUSHARE_TOKEN") or "").strip()
    state = _init_state(out_path, incremental=incremental)
    mode = "incremental" if incremental else "full"

    if source == "tushare":
        if not token:
            raise RuntimeError("指定 --source tushare 时必须提供 TUSHARE_TOKEN 环境变量或 --tushare-token")
        return _fetch_delisted_via_tushare(
            state, out_path, token, min_div_years=min_div_years,
            only_codes=only_codes, sleep_sec=sleep_sec,
            checkpoint_every=checkpoint_every, timeout=timeout, incremental=incremental,
        )

    try:
        import baostock as bs
    except ImportError as exc:
        if source == "auto" and token:
            print("[delisted] 未安装 baostock，自动回退至 Tushare Pro", flush=True)
            return _fetch_delisted_via_tushare(
                state, out_path, token, min_div_years=min_div_years,
                only_codes=only_codes, sleep_sec=sleep_sec,
                checkpoint_every=checkpoint_every, timeout=timeout, incremental=incremental,
            )
        raise RuntimeError("请先安装免费数据源：pip install baostock（或设置 TUSHARE_TOKEN 使用 --source tushare）") from exc

    session = _BaoStockSession(
        bs, sleep_sec=sleep_sec, reconnect_every=BS_RECONNECT_EVERY,
        max_retry=BS_MAX_RETRY, breaker_limit=breaker_limit,
    )
    if not session.login_with_backoff():
        if source == "auto" and token:
            print("[delisted] BaoStock 登录失败（可能被限流/拉黑），自动回退至 Tushare Pro", flush=True)
            return _fetch_delisted_via_tushare(
                state, out_path, token, min_div_years=min_div_years,
                only_codes=only_codes, sleep_sec=sleep_sec,
                checkpoint_every=checkpoint_every, timeout=timeout, incremental=incremental,
            )
        raise RuntimeError("BaoStock 登录失败（可能被服务端限流或 IP 拉黑；可稍后重试或配置 TUSHARE_TOKEN 回退）")

    delisted = {}
    processed_new = 0
    tripped_err = None
    try:
        if only_codes:
            for raw_c in only_codes:
                c = raw_c.strip()
                if "." not in c:
                    c = ("sh." if c.startswith(("6", "9")) else "sz.") + c
                delisted[c] = strip_bs_code(c)
        else:
            delisted = _discover_delisted(session, start_year=start_year)
        print(
            f"[delisted] 发现历史已退市 A 股 {len(delisted)} 只（增量跳过已扫描 {len(state['scanned_codes'])} 只）...",
            flush=True,
        )

        ind_map = {}
        for r in session.query(bs.query_stock_industry):
            if r.get("code") and r.get("industry"):
                ind_map[strip_bs_code(r["code"])] = r["industry"]

        end_year = datetime.date.today().year
        for idx, (bs_code, name) in enumerate(sorted(delisted.items()), 1):
            code = strip_bs_code(bs_code)
            if incremental and not only_codes and code in state["scanned_codes"]:
                continue

            # 1. 拉取历史分红，按与在市池一致的「历史现金分红 >= 5 年」超集裁剪
            div_rows = []
            cash_years = set()
            for y in range(2001, end_year + 1):
                for r in session.query(bs.query_dividend_data, code=bs_code, year=str(y), yearType="report"):
                    ev = parse_baostock_dividend(r, y)
                    if ev:
                        div_rows.append(ev)
                        if ev["cash10"] > 0:
                            cash_years.add(y)
            if len(cash_years) < min_div_years:
                state["scanned_codes"].add(code)
                processed_new += 1
                if processed_new % checkpoint_every == 0:
                    atomic_write_json(out_path, _build_payload(
                        state, "baostock_delisted_ashare", min_div_years, len(delisted), mode, partial=True
                    ))
                continue

            # 2. 未复权日线（BaoStock 优先，失败回退东财/新浪）
            krows = session.query(
                bs.query_history_k_data_plus,
                bs_code, "date,close",
                start_date="2001-01-01", end_date=datetime.date.today().isoformat(),
                frequency="d", adjustflag="3",
            )
            px = {}
            for r in krows:
                try:
                    v = float(r.get("close") or 0)
                    if v > 0:
                        px[str(r["date"])[:10]] = v
                except (ValueError, TypeError):
                    continue
            if not px:
                try:
                    _, px = dd._fetch_kline(code)
                except Exception:
                    px = {}
            if not px:
                state["scanned_codes"].add(code)
                processed_new += 1
                continue

            last_y = int(max(px)[:4])
            first_y = max(2005, int(min(px)[:4]))
            # 3. 季报利润与资产负债率
            prof_rows, bal_rows = [], []
            for y in range(first_y, last_y + 1):
                for q in (1, 2, 3, 4):
                    prof_rows.extend(session.query(bs.query_profit_data, code=bs_code, year=y, quarter=q))
                    if q in (2, 4):
                        bal_rows.extend(session.query(bs.query_balance_data, code=bs_code, year=y, quarter=q))
            fins = parse_baostock_profit(prof_rows)
            debts = parse_baostock_balance(bal_rows)
            if not fins:
                fins = [{"report": f"{first_y}-12-31", "notice": f"{first_y+1}-04-30", "sjltz": 0.0, "deps": None}]

            div_rows.sort(key=lambda x: (x["ex_date"], x["year"]))
            state["prices"][code] = px
            state["divs"][code] = div_rows
            state["fin"][code] = fins
            state["debt"][code] = debts
            state["stocks_by_code"][code] = {
                "code": code,
                "name": name,
                "industry": ind_map.get(code, "未知"),
                "delisted": True,
                "last_trade_day": max(px),
            }
            state["scanned_codes"].add(code)
            processed_new += 1

            if processed_new % checkpoint_every == 0:
                payload = _build_payload(
                    state, "baostock_delisted_ashare", min_div_years, len(delisted), mode, partial=True
                )
                atomic_write_json(out_path, payload)
                print(
                    f"[delisted] checkpoint: 已纳入高息退市股 {len(state['stocks_by_code'])} 只 "
                    f"(扫描 {idx}/{len(delisted)}, queries={session.query_count}, retries={session.retries})",
                    flush=True,
                )

        payload = _build_payload(
            state, "baostock_delisted_ashare", min_div_years, len(delisted), mode, partial=False
        )
        atomic_write_json(out_path, payload)
        print(f"[delisted] 完成：纳入 {payload['delisted_included']} 只高息已退市股 -> {out_path}", flush=True)
        return payload

    except (BaoStockCircuitOpenError, BaoStockQueryError, KeyboardInterrupt) as exc:
        tripped_err = exc
        payload = _build_payload(
            state, "baostock_delisted_ashare", min_div_years, len(delisted), mode, partial=True
        )
        atomic_write_json(out_path, payload)
        print(
            f"[delisted] 中断/熔断已保存断点（已纳入 {payload['delisted_included']} 只，已扫描 {len(state['scanned_codes'])} 只）: {exc}",
            flush=True,
        )
        if isinstance(exc, BaoStockCircuitOpenError) and source == "auto" and token:
            print("[delisted] 自动切换 Tushare Pro 继续补齐剩余标的...", flush=True)
            return _fetch_delisted_via_tushare(
                state, out_path, token, min_div_years=min_div_years,
                only_codes=only_codes, sleep_sec=sleep_sec,
                checkpoint_every=checkpoint_every, timeout=timeout, incremental=True,
            )
        if isinstance(exc, BaoStockQueryError):
            raise
        return payload
    finally:
        session.logout()


def main():
    ap = argparse.ArgumentParser(description="增量拉取历史已退市高息 A 股数据（BaoStock 优先，支持限速熔断与 Tushare 回退）")
    ap.add_argument("--start-year", type=int, default=2006)
    ap.add_argument("--min-div-years", type=int, default=MIN_DIV_YEARS)
    ap.add_argument("--codes", default="", help="可选：逗号分隔的指定代码列表（如 600614,000018）")
    ap.add_argument("--out", default=OUT_PATH)
    ap.add_argument("--timeout", type=int, default=20)
    ap.add_argument("--full", action="store_true", help="强制全量重建（默认增量跳过已扫描退市股）")
    ap.add_argument("--sleep", type=float, default=BS_DEFAULT_SLEEP, help="单次请求间隔秒数（默认 0.25）")
    ap.add_argument("--checkpoint-every", type=int, default=10, help="每处理 N 只股票原子落盘一次（默认 10）")
    ap.add_argument("--breaker-limit", type=int, default=BS_CIRCUIT_BREAKER, help="连续失败熔断阈值（默认 5）")
    ap.add_argument("--source", choices=("auto", "baostock", "tushare"), default="auto", help="数据源策略（默认 auto）")
    ap.add_argument("--tushare-token", default="", help="可选 Tushare Token（默认读取环境变量 TUSHARE_TOKEN）")
    args = ap.parse_args()
    only = [x.strip() for x in args.codes.split(",") if x.strip()] if args.codes else None
    fetch_delisted_baostock(
        out_path=args.out,
        start_year=args.start_year,
        min_div_years=args.min_div_years,
        only_codes=only,
        timeout=args.timeout,
        incremental=not args.full,
        sleep_sec=args.sleep,
        checkpoint_every=args.checkpoint_every,
        source=args.source,
        tushare_token=args.tushare_token or None,
        breaker_limit=args.breaker_limit,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
