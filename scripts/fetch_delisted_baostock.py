#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""免费拉取全量历史已退市 A 股的日线、分红、季报与资产负债率（基于 BaoStock，零 API Key）。

运行后原子写入 $DATA_DIR/.dividend_delisted_raw.json，随后执行：
    python3 -c "import dividend_data; dividend_data.rebuild_all(use_raw=False)"
即可将「全量在市股 + 184 只北交所 920xxx + 全部历史退市高息 A 股」合并纳入股息率回测。

依赖：pip install baostock（免费免注册，无 Token；若服务器防火墙拦截 TCP 10030 将立即超时退出）。
"""
import argparse
import datetime
import os
import socket
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from cache_io import atomic_write_json, data_path
import dividend_data as dd

OUT_PATH = data_path(".dividend_delisted_raw.json", ROOT)
MIN_DIV_YEARS = dd.MIN_DIV_YEARS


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


def strip_bs_code(bs_code):
    s = str(bs_code or "").strip()
    return s.split(".", 1)[1] if "." in s else s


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


def _rs_to_dicts(rs):
    fields = list(rs.fields or [])
    out = []
    while rs.error_code == "0" and rs.next():
        vals = rs.get_row_data()
        out.append(dict(zip(fields, vals)))
    return out


def _discover_delisted(bs, start_year=2006):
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
    # 先找最近一个有效交易日的在市名单
    for back in range(0, 15):
        probe = (today - datetime.timedelta(days=back)).isoformat()
        rows = _rs_to_dicts(bs.query_all_stock(day=probe))
        if rows:
            for r in rows:
                c = r.get("code", "")
                if is_ashare_bs_code(c):
                    latest_active.add(c)
            break

    for sd in sample_dates:
        for offset in range(0, 10):
            probe = (datetime.date.fromisoformat(sd) + datetime.timedelta(days=offset)).isoformat()
            rows = _rs_to_dicts(bs.query_all_stock(day=probe))
            if rows:
                for r in rows:
                    c = r.get("code", "")
                    if is_ashare_bs_code(c):
                        ever_seen[c] = r.get("code_name") or ever_seen.get(c) or strip_bs_code(c)
                break

    delisted = {c: nm for c, nm in ever_seen.items() if c not in latest_active}
    return delisted


def fetch_delisted_baostock(out_path=OUT_PATH, start_year=2006, min_div_years=MIN_DIV_YEARS,
                            only_codes=None, timeout=20):
    socket.setdefaulttimeout(timeout)
    try:
        import baostock as bs
    except ImportError as exc:
        raise RuntimeError("请先安装免费数据源：pip install baostock") from exc

    lg = bs.login()
    if lg.error_code != "0":
        raise RuntimeError(f"BaoStock 登录失败: {lg.error_code} {lg.error_msg}")

    try:
        if only_codes:
            delisted = {}
            for raw_c in only_codes:
                c = raw_c.strip()
                if "." not in c:
                    c = ("sh." if c.startswith(("6", "9")) else "sz.") + c
                delisted[c] = strip_bs_code(c)
        else:
            delisted = _discover_delisted(bs, start_year=start_year)
        print(f"[delisted] 发现历史已退市 A 股 {len(delisted)} 只，开始筛选连续分红候选...", flush=True)

        # 行业映射（尽力获取，缺失默认未知）
        ind_map = {}
        for r in _rs_to_dicts(bs.query_stock_industry()):
            if r.get("code") and r.get("industry"):
                ind_map[strip_bs_code(r["code"])] = r["industry"]

        end_year = datetime.date.today().year
        stocks_out = []
        prices_out, divs_out, fin_out, debt_out = {}, {}, {}, {}

        for idx, (bs_code, name) in enumerate(sorted(delisted.items()), 1):
            code = strip_bs_code(bs_code)
            # 1. 拉取历史分红，按与在市池一致的「历史现金分红 >= 5 年」超集裁剪
            div_rows = []
            cash_years = set()
            for y in range(2001, end_year + 1):
                for r in _rs_to_dicts(bs.query_dividend_data(code=bs_code, year=str(y), yearType="report")):
                    ev = parse_baostock_dividend(r, y)
                    if ev:
                        div_rows.append(ev)
                        if ev["cash10"] > 0:
                            cash_years.add(y)
            if len(cash_years) < min_div_years:
                continue

            # 2. 未复权日线（BaoStock 优先，失败回退东财/新浪）
            krows = _rs_to_dicts(bs.query_history_k_data_plus(
                bs_code, "date,close",
                start_date="2001-01-01", end_date=datetime.date.today().isoformat(),
                frequency="d", adjustflag="3",
            ))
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
                continue

            last_y = int(max(px)[:4])
            first_y = max(2005, int(min(px)[:4]))
            # 3. 季报利润与资产负债率
            prof_rows, bal_rows = [], []
            for y in range(first_y, last_y + 1):
                for q in (1, 2, 3, 4):
                    prof_rows.extend(_rs_to_dicts(bs.query_profit_data(code=bs_code, year=y, quarter=q)))
                    if q in (2, 4):
                        bal_rows.extend(_rs_to_dicts(bs.query_balance_data(code=bs_code, year=y, quarter=q)))
            fins = parse_baostock_profit(prof_rows)
            debts = parse_baostock_balance(bal_rows)
            if not fins:
                # 极少数早期退市股缺季报数据时写入占位基准，不阻塞日线与分红回测
                fins = [{"report": f"{first_y}-12-31", "notice": f"{first_y+1}-04-30", "sjltz": 0.0, "deps": None}]

            div_rows.sort(key=lambda x: (x["ex_date"], x["year"]))
            prices_out[code] = px
            divs_out[code] = div_rows
            fin_out[code] = fins
            debt_out[code] = debts
            stocks_out.append({
                "code": code,
                "name": name,
                "industry": ind_map.get(code, "未知"),
                "delisted": True,
                "last_trade_day": max(px),
            })
            if len(stocks_out) % 10 == 0:
                print(f"[delisted] 已纳入高息退市股 {len(stocks_out)} 只 (扫描 {idx}/{len(delisted)})", flush=True)

        payload = {
            "updated": datetime.date.today().isoformat(),
            "source": "baostock_delisted_ashare",
            "min_div_years": min_div_years,
            "delisted_scanned": len(delisted),
            "delisted_included": len(stocks_out),
            "stocks": stocks_out,
            "prices": prices_out,
            "divs": divs_out,
            "fin": fin_out,
            "debt": debt_out,
        }
        atomic_write_json(out_path, payload)
        print(f"[delisted] 完成：纳入 {len(stocks_out)} 只高息已退市股 -> {out_path}", flush=True)
        return payload
    finally:
        try:
            bs.logout()
        except Exception:
            pass


def main():
    ap = argparse.ArgumentParser(description="通过免费 BaoStock 拉取历史已退市高息 A 股数据")
    ap.add_argument("--start-year", type=int, default=2006)
    ap.add_argument("--min-div-years", type=int, default=MIN_DIV_YEARS)
    ap.add_argument("--codes", default="", help="可选：逗号分隔的指定代码列表（如 600614,000018）")
    ap.add_argument("--out", default=OUT_PATH)
    ap.add_argument("--timeout", type=int, default=20)
    args = ap.parse_args()
    only = [x.strip() for x in args.codes.split(",") if x.strip()] if args.codes else None
    fetch_delisted_baostock(
        out_path=args.out,
        start_year=args.start_year,
        min_div_years=args.min_div_years,
        only_codes=only,
        timeout=args.timeout,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
