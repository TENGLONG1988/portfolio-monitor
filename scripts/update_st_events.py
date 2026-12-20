#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""按第一性原理更新全市场 A 股 ST/退市风险警示 Point-in-Time 历史时间线（原子写入 dividend_st_events.json）。

数据源与零未来函数原则：
1. 主数据源（沪深全部在市股 + 曾 ST 已摘帽股 + 已退市股）：
   使用 Baostock 交易所官方逐日 isST 字段（0/1），直接提取真实的每日状态跳变：
   - 第 t 日由非 ST 变为 ST（isST: 0→1），记录 [prev_trade_day, True]；
   - 第 t 日由 ST 变为非 ST（isST: 1→0），记录 [prev_trade_day, False]；
   - 若首个交易日即处于 ST，记录 [first_day - 1d, True]。
   与 dividend_core._is_st_on() 的 bisect_left(sd, day) - 1（notice < day）严格对齐：
   prev_trade_day 当日仍为旧状态，跳变日 t 当日精准生效新状态，零前视、零正则猜测、零事后倒推。
2. 补充数据源（仅用于 Baostock 不覆盖的北交所标的或单股查询失败时的只读补充）：
   东方财富官方风险警示公告接口（np-anotice-stock.eastmoney.com），严禁使用任何“退市日倒推”伪造日期。
"""
import datetime
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from cache_io import atomic_write_json, read_json

UA = {
    "User-Agent": "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)",
    "Referer": "https://data.eastmoney.com/",
}
ANN_API = (
    "https://np-anotice-stock.eastmoney.com/api/security/ann"
    "?page_size=50&page_index={pg}&ann_type=A&client_source=web"
    "&stock_list={code}&title={kw}"
)
UNIVERSE_PATH = os.path.join(ROOT, "dividend_stock_universe.json")
OUT_PATH = os.path.join(ROOT, "dividend_st_events.json")
BAOSTOCK_START = "2005-01-01"

_IGNORE_KWS = (
    "核查", "回复", "问询", "申请撤销", "预计", "无法在预约",
    "风险提示公告", "可能被实施", "可能实施", "进展", "申请解除",
)
# 允许“撤销公司股票交易退市风险警示”“对公司股票实施其他风险警示”等中间定语
_RE_APPLY = re.compile(
    r"(将被实施|被实施|实施|叠加实施|实行)[^，。；：]{0,12}(风险警示|特别处理)"
)
_RE_REVOKE = re.compile(
    r"(撤销|解除|取消)[^，。；：]{0,12}(风险警示|特别处理)"
)
_RE_STILL_ST = re.compile(
    r"(并实施|及实施|仍实施|叠加实施|同时实施)[^，。；：]{0,12}(风险警示|特别处理)"
)


def _is_st_name(name):
    t = (name or "").upper()
    return ("ST" in t) or ("退" in (name or ""))


def _to_bs_code(code):
    c = str(code or "").strip()
    if len(c) != 6 or not c.isdigit():
        return None
    if c.startswith(("6", "9")):
        return "sh." + c
    if c.startswith(("0", "2", "3")):
        return "sz." + c
    return None  # 北交所 4/8/92 暂不由 Baostock 覆盖


def events_from_daily_is_st(daily_rows):
    """将交易所逐日 [(date, is_st_flag), ...] 转为严格零前视的状态跳变序列 [[effective_prev_day, bool], ...]。

    与 dividend_core._is_st_on(st_c, day)（bisect_left(sd, day) - 1）一一对齐：
    - 若 day_i 是首次变为 ST（isST: 0 -> 1），则写入 [day_{i-1}, True]：
      在 day_{i-1} 当天 _is_st_on 返回 False，在 day_i 当天精确返回 True；
    - 若 day_i 是首次摘帽（isST: 1 -> 0），则写入 [day_{i-1}, False]：
      在 day_{i-1} 当天仍返回 True，在 day_i 当天精确返回 False；
    - 若首个交易日 day_0 已为 ST，则写入 [day_0 - 1自然日, True]。
    """
    cleaned = []
    for row in (daily_rows or []):
        if not row or len(row) < 2:
            continue
        dt = str(row[0])[:10]
        if len(dt) != 10:
            continue
        raw_flag = str(row[1]).strip()
        if raw_flag not in ("0", "1", "True", "False", "true", "false"):
            continue
        flag = raw_flag in ("1", "True", "true")
        cleaned.append((dt, flag))
    if not cleaned:
        return []
    cleaned.sort(key=lambda x: x[0])

    events = []
    prev_dt = None
    prev_flag = False
    for idx, (dt, flag) in enumerate(cleaned):
        if idx == 0:
            if flag:
                try:
                    d0 = (datetime.date.fromisoformat(dt) - datetime.timedelta(days=1)).isoformat()
                except ValueError:
                    d0 = dt
                events.append([d0, True])
                prev_flag = True
            prev_dt = dt
            continue
        if flag != prev_flag:
            events.append([prev_dt, flag])
            prev_flag = flag
        prev_dt = dt
    return events


def parse_ann_title(title):
    """从东财单条公告标题判定 ST 状态变更（仅用于北交所等 Baostock 未覆盖标的的补充）：True/False/None。"""
    clean = re.sub(r"<[^>]+>", "", str(title or ""))
    if not clean:
        return None
    has_apply = bool(_RE_APPLY.search(clean))
    has_revoke = bool(_RE_REVOKE.search(clean))
    if not has_apply and not has_revoke:
        return None
    if any(k in clean for k in _IGNORE_KWS):
        return None
    if has_revoke and not _RE_STILL_ST.search(clean):
        return False
    if has_apply:
        return True
    return None


def _query_anns(code, kw, max_pages=4, timeout=10):
    q = urllib.parse.quote(kw)
    rows = []
    for pg in range(1, max_pages + 1):
        url = ANN_API.format(pg=pg, code=code, kw=q)
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                d = json.loads(r.read().decode("utf-8", errors="replace"))
        except Exception:
            break
        lst = (d.get("data") or {}).get("list") or []
        if not lst:
            break
        rows.extend(lst)
        if len(lst) < 50:
            break
    return rows


def sanitize_timeline(events, is_currently_st=True, is_delisted=False):
    """整理并校验公告来源的 ST 时间线（零未来函数：绝不用退市日倒推伪造日期）。"""
    pts = sorted(
        [(str(dt)[:10], bool(st)) for dt, st in (events or []) if len(str(dt)) >= 10],
        key=lambda x: (x[0], 1 if x[1] else 0),
    )
    dedup = []
    for dt, st in pts:
        if not dedup or dedup[-1][1] != st:
            dedup.append([dt, st])
    # 在市非 ST 股若因早期非标摘帽标题导致末尾悬挂 True，剥离尾部未闭环的 True 防止永久误杀
    if (not is_currently_st) and (not is_delisted):
        while dedup and dedup[-1][1] is True:
            dedup.pop()
    return dedup


def fetch_st_timeline_eastmoney(code, timeout=10, is_currently_st=True, is_delisted=False):
    """东方财富公告接口补充抓取（仅作 Baostock 未覆盖标的的回退，严禁事后倒推）。"""
    events = []
    raw_rows = _query_anns(code, "风险警示", max_pages=4, timeout=timeout)
    early_rows = _query_anns(code, "特别处理", max_pages=3, timeout=timeout)
    all_rows = raw_rows + early_rows
    for item in all_rows:
        dt = str(item.get("notice_date") or "")[:10]
        if len(dt) != 10:
            continue
        state = parse_ann_title(item.get("title", ""))
        if state is not None:
            events.append((dt, state))

    if not events and is_currently_st:
        fallback_dts = []
        for item in all_rows:
            dt = str(item.get("notice_date") or "")[:10]
            clean = re.sub(r"<[^>]+>", "", str(item.get("title") or ""))
            if len(dt) == 10 and re.search(r"被实施[^，。；：]{0,8}(风险警示|特别处理)", clean):
                fallback_dts.append(dt)
        if fallback_dts:
            events.append((min(fallback_dts), True))

    return code, sanitize_timeline(events, is_currently_st=is_currently_st, is_delisted=is_delisted)


BS_RECONNECT_EVERY = 200  # 每 200 只主动重建会话，避免长连接被静默断开
BS_MAX_RETRY = 2          # 遇断连/非0错误码时 logout→sleep(1)→login 重连重试上限


def _bs_worker(codes, start_date, end_date):
    """子进程：独立 Baostock 会话处理一个 code 分片，返回 (events, ok_list, failed_list, retries)。

    Baostock 是进程级全局 socket（非线程安全），故用多进程并发；每个 worker 独立 login/logout。
    片内保留主动重连 + 故障重连重试，避免长连接被服务端断开导致后续全失败。
    """
    try:
        import baostock as bs
    except ImportError:
        return {}, [], list(codes), 0

    def _reconnect():
        try:
            bs.logout()
        except Exception:
            pass
        time.sleep(1)
        return bs.login()

    lg = bs.login()
    if str(lg.error_code) != "0":
        return {}, [], list(codes), 0

    events_map = {}
    ok_list = []
    failed = []
    retries = 0
    try:
        total = len(codes)
        for idx, c in enumerate(codes, 1):
            bs_code = _to_bs_code(c)
            if not bs_code:
                failed.append(c)
                continue
            if idx > 1 and (idx - 1) % BS_RECONNECT_EVERY == 0:
                _reconnect()
            rows = None
            for attempt in range(BS_MAX_RETRY + 1):
                try:
                    rs = bs.query_history_k_data_plus(
                        bs_code, "date,isST",
                        start_date=start_date, end_date=end_date,
                        frequency="d", adjustflag="3",
                    )
                    if str(rs.error_code) != "0":
                        raise OSError("baostock error_code={}".format(rs.error_code))
                    buf = []
                    while rs.next():
                        buf.append(rs.get_row_data())
                    rows = buf
                    break
                except Exception:
                    if attempt >= BS_MAX_RETRY:
                        break
                    retries += 1
                    re_login = _reconnect()
                    if str(getattr(re_login, "error_code", "0")) != "0":
                        break
            if rows is None:
                failed.append(c)
                continue
            ok_list.append(c)
            evs = events_from_daily_is_st(rows)
            if evs:
                events_map[c] = evs
            if idx % 500 == 0 or idx == total:
                print(
                    "[update_st_events] baostock shard {}/{} (ok={}, st_hits={}, retries={})".format(
                        idx, total, len(ok_list), len(events_map), retries
                    ),
                    flush=True,
                )
    finally:
        try:
            bs.logout()
        except Exception:
            pass
    return events_map, ok_list, failed, retries


def _bs_login_with_backoff(bs, max_wait=30, interval=5):
    """启动前等待 Baostock 服务端限流冷却：login 失败则退避重试，返回是否登录成功。

    2026-12-20 教训：多进程并发 login 会触发服务端会话槽位冲突（login ec=10001011），
    冷却期间任何 login 都失败。串行单会话 + 退避等待是唯一稳定路径。
    """
    for attempt in range(max_wait // interval + 1):
        try:
            lg = bs.login()
        except Exception:
            lg = None
        if lg is not None and str(getattr(lg, "error_code", "")) == "0":
            return True
        if attempt < max_wait // interval:
            print("[update_st_events] baostock login failed, cooldown {s}s (attempt {a})".format(
                s=interval, a=attempt + 1), flush=True)
            time.sleep(interval)
    return False


def fetch_baostock_st_events(codes, start_date=BAOSTOCK_START, end_date=None, workers=1):
    """使用 Baostock 官方逐日 isST 提取全样本池沪深股票的真实 ST 跳变时间线。

    2026-12-20：原串行单连接中途断连后 3802 只全失败（bs_ok=296）。
    修复 = 启动退避等待限流冷却 + 单会话串行（每 RECONNECT_EVERY 只主动重连 +
    断连/非0错误码时 logout→sleep(1)→login 重试 2 次）。
    曾尝试多进程并发加速，但全量并发 login 触发服务端会话槽位冲突、雪崩式 login failed，
    已回退串行——北交所代码由 _to_bs_code 直接判失败，沪深约 3914 只。

    返回 (events_map, queried_ok_set, failed_list)。
    """
    end_date = end_date or datetime.date.today().isoformat()
    codes = list(codes)
    if not codes:
        return {}, set(), []
    try:
        import baostock as bs
    except ImportError:
        return {}, set(), codes

    # 启动前等待限流冷却，确保单会话可用
    if not _bs_login_with_backoff(bs):
        print("[update_st_events] baostock login unavailable after cooldown, fallback all", flush=True)
        return {}, set(), codes
    try:
        bs.logout()
    except Exception:
        pass

    events_map, ok_set, failed, retries = _bs_worker(codes, start_date, end_date)
    print(
        "[update_st_events] baostock DONE ok={}/{} st_hits={} retries={}".format(
            len(ok_set), len(codes), len(events_map), retries
        ),
        flush=True,
    )
    return events_map, set(ok_set), failed


def update_st_events(out_path=OUT_PATH, workers=8, use_baostock=True):
    uni = read_json(UNIVERSE_PATH)
    if not uni or not uni.get("stocks"):
        raise RuntimeError("dividend_stock_universe.json 不可用")
    stock_by_code = {s["code"]: s for s in uni["stocks"]}
    all_codes = sorted(stock_by_code.keys())
    cur_st_codes = {s["code"] for s in uni["stocks"] if _is_st_name(s.get("name", ""))}
    active_st_codes = {c for c in cur_st_codes if not stock_by_code[c].get("delisted")}
    delisted_st_codes = {c for c in cur_st_codes if stock_by_code[c].get("delisted")}

    prev = read_json(out_path) or {}
    events_map = dict(prev.get("events") or {})

    bs_ok = set()
    fallback_codes = []
    if use_baostock:
        bs_events, bs_ok, bs_failed = fetch_baostock_st_events(all_codes)
        # Baostock 查询成功的沪深股票：以官方逐日 isST 为准（无 ST 记录的清空旧脏数据）
        for c in bs_ok:
            if c in bs_events:
                events_map[c] = bs_events[c]
            else:
                events_map.pop(c, None)
        # 仅对 Baostock 未覆盖（如北交所）或查询失败且带 ST 简称的股票走东财公告补充
        fallback_codes = [c for c in bs_failed if c in cur_st_codes]
    else:
        fallback_codes = sorted(cur_st_codes)

    if fallback_codes:
        def _job(c):
            s = stock_by_code[c]
            return fetch_st_timeline_eastmoney(
                c,
                is_currently_st=(c in cur_st_codes),
                is_delisted=bool(s.get("delisted")),
            )

        with ThreadPoolExecutor(max_workers=workers) as ex:
            for code, dedup in ex.map(_job, fallback_codes):
                if dedup:
                    events_map[code] = dedup

    formerly_st_covered = len([c for c in events_map if c not in cur_st_codes and c in stock_by_code])
    payload = {
        "updated": datetime.date.today().isoformat(),
        "source": "baostock_official_daily_isST_with_eastmoney_fallback",
        "universe_scanned": len(all_codes),
        "baostock_covered": len(bs_ok),
        "st_count": len(cur_st_codes),
        "covered": len([c for c in cur_st_codes if c in events_map]),
        "active_st_count": len(active_st_codes),
        "active_st_covered": len([c for c in active_st_codes if c in events_map]),
        "delisted_st_count": len(delisted_st_codes),
        "delisted_st_covered": len([c for c in delisted_st_codes if c in events_map]),
        "formerly_st_covered": formerly_st_covered,
        "events": dict(sorted(events_map.items())),
    }
    atomic_write_json(out_path, payload)
    return payload


def main():
    res = update_st_events()
    print(
        "[update_st_events] updated={} bs_ok={}/{} cur_st={}/{} (active={}/{}, delisted={}/{}) formerly_st={} out={}".format(
            res["updated"], res["baostock_covered"], res["universe_scanned"],
            res["covered"], res["st_count"],
            res["active_st_covered"], res["active_st_count"],
            res["delisted_st_covered"], res["delisted_st_count"],
            res["formerly_st_covered"], OUT_PATH,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
