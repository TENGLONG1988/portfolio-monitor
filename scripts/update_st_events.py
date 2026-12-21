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
2. 增量更新 + 限速熔断 + 断点续传：
   - 默认在已有 dividend_st_events.json 时启用 incremental 模式：已扫描退市股跳过（不可变历史），
     在市股仅查询最近回看窗口（prev_updated - 14 天），并与历史时间线无损合并，大幅降低请求量；
   - 单会话串行 + 请求间隔（--sleep）+ 定期重连 + 连续失败熔断（--breaker-limit）+ 定期原子落盘。
3. 多源回退：
   - 当 Baostock 不可用或触发熔断且环境变量 TUSHARE_TOKEN 已配置（或指定 --source tushare）时，
     零依赖通过 HTTP POST 调用 Tushare Pro `namechange` 接口提取 PIT 名称变更时间线；
   - 北交所标的及单股失败的当前 ST 标的，继续回退东方财富官方风险警示公告接口，严禁事后倒推。
"""
import argparse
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
TUSHARE_API = "https://api.tushare.pro"
UNIVERSE_PATH = os.path.join(ROOT, "dividend_stock_universe.json")
OUT_PATH = os.path.join(ROOT, "dividend_st_events.json")
BAOSTOCK_START = "2005-01-01"

BS_RECONNECT_EVERY = 200  # 每 200 只主动重建会话，避免长连接被静默断开
BS_MAX_RETRY = 2          # 遇断连/非0错误码时 logout→sleep→login 重连重试上限
BS_DEFAULT_SLEEP = 0.2    # 单次请求间隔（秒），降低触发服务端限流/拉黑概率
BS_CIRCUIT_BREAKER = 5    # 连续失败达到阈值即熔断，停止继续请求 Baostock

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


def _to_ts_code(code):
    c = str(code or "").strip()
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


def _prev_calendar_day(dt_str):
    try:
        return (datetime.date.fromisoformat(dt_str) - datetime.timedelta(days=1)).isoformat()
    except ValueError:
        return dt_str


def _clean_daily_rows(daily_rows):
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
    cleaned.sort(key=lambda x: x[0])
    return cleaned


def events_from_daily_is_st(daily_rows):
    """将交易所逐日 [(date, is_st_flag), ...] 转为严格零前视的状态跳变序列 [[effective_prev_day, bool], ...]。

    与 dividend_core._is_st_on(st_c, day)（bisect_left(sd, day) - 1）一一对齐：
    - 若 day_i 是首次变为 ST（isST: 0 -> 1），则写入 [day_{i-1}, True]：
      在 day_{i-1} 当天 _is_st_on 返回 False，在 day_i 当天精确返回 True；
    - 若 day_i 是首次摘帽（isST: 1 -> 0），则写入 [day_{i-1}, False]：
      在 day_{i-1} 当天仍返回 True，在 day_i 当天精确返回 False；
    - 若首个交易日 day_0 已为 ST，则写入 [day_0 - 1自然日, True]。
    """
    cleaned = _clean_daily_rows(daily_rows)
    if not cleaned:
        return []

    events = []
    prev_dt = None
    prev_flag = False
    for idx, (dt, flag) in enumerate(cleaned):
        if idx == 0:
            if flag:
                events.append([_prev_calendar_day(dt), True])
                prev_flag = True
            prev_dt = dt
            continue
        if flag != prev_flag:
            events.append([prev_dt, flag])
            prev_flag = flag
        prev_dt = dt
    return events


def merge_incremental_daily_is_st(prev_events, daily_rows):
    """将近期回看窗口的逐日 isST 数据无损合并进既有 PIT 事件时间线（严格零前视、幂等）。"""
    cleaned = _clean_daily_rows(daily_rows)
    if not cleaned:
        return [list(e) for e in (prev_events or [])]

    first_dt = cleaned[0][0]
    base = sorted(
        [[str(dt)[:10], bool(st)] for dt, st in (prev_events or []) if len(str(dt)) >= 10 and str(dt)[:10] < first_dt],
        key=lambda x: x[0],
    )
    # 压缩历史连续同态项
    merged = []
    for dt, st in base:
        if not merged or merged[-1][1] != st:
            merged.append([dt, st])

    prior_flag = merged[-1][1] if merged else False
    prev_dt = None
    prev_flag = prior_flag

    for idx, (dt, flag) in enumerate(cleaned):
        if idx == 0:
            if flag != prior_flag:
                eff = _prev_calendar_day(dt)
                if not merged or merged[-1][1] != flag:
                    merged.append([eff, flag])
            prev_flag = flag
            prev_dt = dt
            continue
        if flag != prev_flag:
            if not merged or merged[-1][1] != flag:
                merged.append([prev_dt, flag])
            prev_flag = flag
        prev_dt = dt
    return merged


def events_from_tushare_namechange(rows):
    """将 Tushare `namechange` 行转为严格零前视的状态跳变序列 [[start_date - 1d, bool], ...]。"""
    parsed = []
    for r in (rows or []):
        start_dt = _fmt_ts_date(r.get("start_date"))
        if len(start_dt) != 10:
            continue
        flag = _is_st_name(r.get("name", ""))
        parsed.append((start_dt, flag))
    if not parsed:
        return []
    parsed.sort(key=lambda x: x[0])

    events = []
    cur_flag = False
    for start_dt, flag in parsed:
        if flag != cur_flag:
            events.append([_prev_calendar_day(start_dt), flag])
            cur_flag = flag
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
    """东方财富公告接口补充抓取（仅作 Baostock/Tushare 未覆盖标的的回退，严禁事后倒推）。"""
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


def _tushare_post(api_name, token, params=None, fields="", timeout=20):
    body = json.dumps({
        "api_name": api_name,
        "token": token,
        "params": params or {},
        "fields": fields or "",
    }).encode("utf-8")
    req = urllib.request.Request(
        TUSHARE_API,
        data=body,
        headers={"Content-Type": "application/json", "User-Agent": UA["User-Agent"]},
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


def fetch_tushare_st_events(codes, token, window_start=None, sleep_sec=0.15,
                            checkpoint_every=100, on_batch=None, timeout=20):
    """使用 Tushare Pro `namechange` 提取沪深股票 PIT ST 时间线。

    若提供 window_start（增量模式），先用 1 次全市场 `namechange(start_date=...)` 找出窗口内有更名的标的，
    仅对这些变更标的拉取完整更名历史，大幅减少 API 消耗。
    返回 (events_map, queried_ok_set, failed_list)。
    """
    codes = list(codes)
    if not codes or not token:
        return {}, set(), codes

    events_map = {}
    ok_set = set()
    failed = []

    target_codes = list(codes)
    if window_start:
        ts_start = window_start.replace("-", "")
        try:
            changed_rows = _tushare_post(
                "namechange", token,
                params={"start_date": ts_start},
                fields="ts_code,name,start_date,end_date",
                timeout=timeout,
            )
            changed_set = set()
            for r in changed_rows:
                tc = str(r.get("ts_code") or "")
                if "." in tc:
                    changed_set.add(tc.split(".", 1)[0])
            # 沪深标的未在窗口内更名者直接视为本轮核验通过（保留历史时间线）
            target_codes = []
            for c in codes:
                if not _to_ts_code(c):
                    failed.append(c)
                elif c in changed_set:
                    target_codes.append(c)
                else:
                    ok_set.add(c)
            print(
                f"[update_st_events][tushare] 增量窗口 {window_start} 起全市场更名命中 {len(target_codes)} 只",
                flush=True,
            )
        except Exception as exc:
            print(f"[update_st_events][tushare] 批量增量查询失败，回退逐股查询: {exc}", flush=True)

    batch_events = {}
    batch_ok = []
    for idx, c in enumerate(target_codes, 1):
        ts_c = _to_ts_code(c)
        if not ts_c:
            failed.append(c)
            continue
        if sleep_sec > 0 and idx > 1:
            time.sleep(sleep_sec)
        try:
            rows = _tushare_post(
                "namechange", token,
                params={"ts_code": ts_c},
                fields="ts_code,name,start_date,end_date",
                timeout=timeout,
            )
            evs = events_from_tushare_namechange(rows)
            ok_set.add(c)
            batch_ok.append(c)
            if evs:
                events_map[c] = evs
                batch_events[c] = evs
        except Exception:
            failed.append(c)
            continue

        if on_batch and (idx % checkpoint_every == 0 or idx == len(target_codes)):
            on_batch(batch_events, batch_ok, is_full_timeline=True)
            batch_events = {}
            batch_ok = []

    return events_map, ok_set, failed


def _bs_login_with_backoff(bs, max_wait=30, interval=5):
    """启动前等待 Baostock 服务端限流冷却：login 失败则退避重试，返回是否登录成功。

    2026-12-20 教训：多进程并发 login 会触发服务端会话槽位冲突（login ec=10001011），
    冷却期间任何 login 都失败。串行单会话 + 退避等待是唯一稳定路径。
    """
    attempts = max(1, max_wait // max(1, interval) + 1)
    for attempt in range(attempts):
        try:
            lg = bs.login()
        except Exception:
            lg = None
        if lg is not None and str(getattr(lg, "error_code", "")) == "0":
            return True
        if attempt < attempts - 1:
            print("[update_st_events] baostock login failed, cooldown {s}s (attempt {a})".format(
                s=interval, a=attempt + 1), flush=True)
            time.sleep(interval)
    return False


def _bs_worker(codes, start_date, end_date, start_date_by_code=None,
               sleep_sec=BS_DEFAULT_SLEEP, checkpoint_every=100,
               breaker_limit=BS_CIRCUIT_BREAKER, on_batch=None):
    """单会话串行抓取 Baostock 逐日 isST，内置限速、定期重连、连续失败熔断与分批回调。

    返回 (daily_rows_map, ok_list, failed_list, retries, circuit_open)。
    """
    try:
        import baostock as bs
    except ImportError:
        return {}, [], list(codes), 0, False

    def _reconnect(delay=1.5):
        try:
            bs.logout()
        except Exception:
            pass
        time.sleep(delay)
        return bs.login()

    if not _bs_login_with_backoff(bs):
        print("[update_st_events] baostock login unavailable after cooldown, fallback all", flush=True)
        return {}, [], list(codes), 0, True

    rows_map = {}
    ok_list = []
    failed = []
    retries = 0
    consec_fail = 0
    circuit_open = False
    batch_rows = {}
    batch_ok = []

    try:
        total = len(codes)
        for idx, c in enumerate(codes, 1):
            bs_code = _to_bs_code(c)
            if not bs_code:
                failed.append(c)
                continue
            if idx > 1 and (idx - 1) % BS_RECONNECT_EVERY == 0:
                _reconnect(delay=1.0)
            if sleep_sec > 0 and idx > 1:
                time.sleep(sleep_sec)

            c_start = (start_date_by_code or {}).get(c, start_date)
            rows = None
            for attempt in range(BS_MAX_RETRY + 1):
                try:
                    rs = bs.query_history_k_data_plus(
                        bs_code, "date,isST",
                        start_date=c_start, end_date=end_date,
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
                    re_login = _reconnect(delay=1.5 * (attempt + 1))
                    if str(getattr(re_login, "error_code", "0")) != "0":
                        break

            if rows is None:
                failed.append(c)
                consec_fail += 1
                if consec_fail >= breaker_limit:
                    circuit_open = True
                    failed.extend(codes[idx:])
                    print(
                        "[update_st_events] baostock 连续失败 {} 次触发熔断，停止后续请求（剩余 {} 只转入回退）".format(
                            consec_fail, len(codes) - idx
                        ),
                        flush=True,
                    )
                    break
                continue

            consec_fail = 0
            ok_list.append(c)
            rows_map[c] = rows
            batch_ok.append(c)
            batch_rows[c] = rows

            if on_batch and len(batch_ok) >= checkpoint_every:
                on_batch(batch_rows, batch_ok)
                batch_rows = {}
                batch_ok = []

            if idx % 500 == 0 or idx == total:
                print(
                    "[update_st_events] baostock progress {}/{} (ok={}, retries={})".format(
                        idx, total, len(ok_list), retries
                    ),
                    flush=True,
                )
        if on_batch and batch_ok:
            on_batch(batch_rows, batch_ok)
    finally:
        try:
            bs.logout()
        except Exception:
            pass
    return rows_map, ok_list, failed, retries, circuit_open


def fetch_baostock_st_events(codes, start_date=BAOSTOCK_START, end_date=None, workers=1,
                             sleep_sec=BS_DEFAULT_SLEEP, breaker_limit=BS_CIRCUIT_BREAKER):
    """兼容旧签名：使用 Baostock 官方逐日 isST 提取全样本池沪深股票的真实 ST 跳变时间线。

    返回 (events_map, queried_ok_set, failed_list)。
    """
    end_date = end_date or datetime.date.today().isoformat()
    codes = list(codes)
    if not codes:
        return {}, set(), []
    rows_map, ok_list, failed, retries, _ = _bs_worker(
        codes, start_date, end_date,
        sleep_sec=sleep_sec, breaker_limit=breaker_limit,
    )
    events_map = {}
    for c, rows in rows_map.items():
        evs = events_from_daily_is_st(rows)
        if evs:
            events_map[c] = evs
    print(
        "[update_st_events] baostock DONE ok={}/{} st_hits={} retries={}".format(
            len(ok_list), len(codes), len(events_map), retries
        ),
        flush=True,
    )
    return events_map, set(ok_list), failed


def update_st_events(out_path=OUT_PATH, workers=8, use_baostock=True,
                     mode="auto", source="auto", sleep_sec=BS_DEFAULT_SLEEP,
                     checkpoint_every=100, breaker_limit=BS_CIRCUIT_BREAKER,
                     lookback_days=14, tushare_token=None, only_codes=None):
    uni = read_json(UNIVERSE_PATH)
    if not uni or not uni.get("stocks"):
        raise RuntimeError("dividend_stock_universe.json 不可用")
    stock_by_code = {s["code"]: s for s in uni["stocks"]}
    all_codes = sorted(stock_by_code.keys())
    if only_codes:
        only_set = {str(c).strip() for c in only_codes if str(c).strip()}
        target_codes = [c for c in all_codes if c in only_set]
    else:
        target_codes = list(all_codes)

    cur_st_codes = {s["code"] for s in uni["stocks"] if _is_st_name(s.get("name", ""))}
    active_st_codes = {c for c in cur_st_codes if not stock_by_code[c].get("delisted")}
    delisted_st_codes = {c for c in cur_st_codes if stock_by_code[c].get("delisted")}

    prev = read_json(out_path) or {}
    events_map = dict(prev.get("events") or {})
    prev_updated = str(prev.get("updated") or "")[:10]
    prev_scanned = set(prev.get("scanned_codes") or [])
    has_prev_baseline = bool(len(prev_updated) == 10 and (prev.get("baostock_covered", 0) > 0 or prev_scanned))

    if mode == "auto":
        effective_mode = "incremental" if (has_prev_baseline and not only_codes) else "full"
    else:
        effective_mode = mode

    if not use_baostock and source == "auto":
        effective_source = "eastmoney"
    else:
        effective_source = source

    token = (tushare_token or os.environ.get("TUSHARE_TOKEN") or "").strip()
    today_str = datetime.date.today().isoformat()
    window_start = None
    if effective_mode == "incremental" and len(prev_updated) == 10:
        try:
            window_start = (
                datetime.date.fromisoformat(prev_updated) - datetime.timedelta(days=max(1, int(lookback_days)))
            ).isoformat()
        except ValueError:
            window_start = None
            effective_mode = "full"

    # 规划每只股票的查询范围：增量模式下跳过不可变的历史退市股，在市股仅查近 14 天窗口
    scanned_codes = set(prev_scanned) if effective_mode == "incremental" else set()
    query_codes = []
    start_date_by_code = {}
    incremental_codes = set()
    skipped_delisted = 0

    for c in target_codes:
        s = stock_by_code[c]
        is_delisted = bool(s.get("delisted"))
        already_known = (c in prev_scanned) or (not prev_scanned and has_prev_baseline)
        if effective_mode == "incremental" and window_start and already_known:
            if is_delisted:
                last_day = str(s.get("last_trade_day") or "")[:10]
                if not last_day or last_day <= prev_updated:
                    skipped_delisted += 1
                    scanned_codes.add(c)
                    continue
            query_codes.append(c)
            start_date_by_code[c] = window_start
            incremental_codes.add(c)
        else:
            query_codes.append(c)
            start_date_by_code[c] = BAOSTOCK_START

    bs_ok = set()
    ts_ok = set()
    circuit_open = False
    fallback_codes = []

    def _build_payload(source_label, partial=False):
        formerly_st_covered = len([c for c in events_map if c not in cur_st_codes and c in stock_by_code])
        return {
            "updated": today_str if not partial else (prev_updated or today_str),
            "source": source_label,
            "mode": effective_mode,
            "partial": bool(partial),
            "baostock_circuit_open": bool(circuit_open),
            "universe_scanned": len(all_codes),
            "baostock_covered": len(bs_ok) + (skipped_delisted if effective_source in ("auto", "baostock") else 0),
            "tushare_covered": len(ts_ok),
            "st_count": len(cur_st_codes),
            "covered": len([c for c in cur_st_codes if c in events_map]),
            "active_st_count": len(active_st_codes),
            "active_st_covered": len([c for c in active_st_codes if c in events_map]),
            "delisted_st_count": len(delisted_st_codes),
            "delisted_st_covered": len([c for c in delisted_st_codes if c in events_map]),
            "formerly_st_covered": formerly_st_covered,
            "scanned_codes": sorted(scanned_codes),
            "events": dict(sorted(events_map.items())),
        }

    def _apply_bs_batch(batch_rows, batch_ok_codes):
        for c in batch_ok_codes:
            rows = batch_rows.get(c, [])
            if c in incremental_codes:
                merged = merge_incremental_daily_is_st(events_map.get(c, []), rows)
                if merged:
                    events_map[c] = merged
                else:
                    events_map.pop(c, None)
            else:
                evs = events_from_daily_is_st(rows)
                if evs:
                    events_map[c] = evs
                else:
                    events_map.pop(c, None)
            bs_ok.add(c)
            scanned_codes.add(c)
        atomic_write_json(out_path, _build_payload("baostock_checkpoint", partial=True))

    def _apply_ts_batch(batch_events, batch_ok_codes, is_full_timeline=True):
        for c in batch_ok_codes:
            if c in batch_events:
                events_map[c] = batch_events[c]
            elif is_full_timeline and c not in incremental_codes:
                events_map.pop(c, None)
            ts_ok.add(c)
            scanned_codes.add(c)
        atomic_write_json(out_path, _build_payload("tushare_checkpoint", partial=True))

    print(
        f"[update_st_events] mode={effective_mode} source={effective_source} "
        f"query={len(query_codes)} skipped_delisted={skipped_delisted} window={window_start or BAOSTOCK_START}",
        flush=True,
    )

    if effective_source in ("auto", "baostock"):
        _, _, bs_failed, _, circuit_open = _bs_worker(
            query_codes,
            start_date=BAOSTOCK_START,
            end_date=today_str,
            start_date_by_code=start_date_by_code,
            sleep_sec=sleep_sec,
            checkpoint_every=checkpoint_every,
            breaker_limit=breaker_limit,
            on_batch=_apply_bs_batch,
        )
        remaining_failed = list(bs_failed)
        if remaining_failed and effective_source == "auto" and token:
            ts_targets = [c for c in remaining_failed if _to_ts_code(c)]
            if ts_targets:
                print(
                    f"[update_st_events] Baostock 未完成 {len(ts_targets)} 只，自动回退 Tushare Pro namechange...",
                    flush=True,
                )
                _, ts_batch_ok, ts_failed = fetch_tushare_st_events(
                    ts_targets, token,
                    window_start=window_start if effective_mode == "incremental" else None,
                    sleep_sec=min(sleep_sec, 0.15),
                    checkpoint_every=checkpoint_every,
                    on_batch=_apply_ts_batch,
                )
                ts_ok.update(ts_batch_ok)
                scanned_codes.update(ts_batch_ok)
                remaining_failed = [c for c in remaining_failed if c not in ts_batch_ok]
        fallback_codes = [c for c in remaining_failed if c in cur_st_codes]
        source_label = (
            "baostock_tushare_eastmoney_pit"
            if ts_ok
            else "baostock_official_daily_isST_with_eastmoney_fallback"
        )
    elif effective_source == "tushare":
        if not token:
            raise RuntimeError("指定 --source tushare 时必须提供 TUSHARE_TOKEN 环境变量或 --tushare-token")
        _, ts_batch_ok, ts_failed = fetch_tushare_st_events(
            query_codes, token,
            window_start=window_start if effective_mode == "incremental" else None,
            sleep_sec=min(sleep_sec, 0.15),
            checkpoint_every=checkpoint_every,
            on_batch=_apply_ts_batch,
        )
        ts_ok.update(ts_batch_ok)
        scanned_codes.update(ts_batch_ok)
        fallback_codes = [c for c in ts_failed if c in cur_st_codes]
        source_label = "tushare_namechange_with_eastmoney_fallback"
    else:
        fallback_codes = sorted([c for c in target_codes if c in cur_st_codes])
        source_label = "eastmoney_ann_only"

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

    payload = _build_payload(source_label, partial=False)
    atomic_write_json(out_path, payload)
    return payload


def main():
    ap = argparse.ArgumentParser(description="增量/全量更新全市场 A 股 PIT ST 时间线（支持限速熔断与 Tushare 回退）")
    ap.add_argument("--mode", choices=("auto", "incremental", "full"), default="auto",
                    help="更新模式：auto（有旧文件时默认 incremental）、incremental、full")
    ap.add_argument("--source", choices=("auto", "baostock", "tushare", "eastmoney"), default="auto",
                    help="数据源策略（默认 auto：Baostock 优先，熔断/失败时自动回退 Tushare/东财）")
    ap.add_argument("--sleep", type=float, default=BS_DEFAULT_SLEEP, help="单次请求间隔秒数（默认 0.2）")
    ap.add_argument("--checkpoint-every", type=int, default=100, help="每处理 N 只股票原子落盘一次（默认 100）")
    ap.add_argument("--breaker-limit", type=int, default=BS_CIRCUIT_BREAKER, help="连续失败熔断阈值（默认 5）")
    ap.add_argument("--lookback-days", type=int, default=14, help="增量模式回看自然日天数（默认 14）")
    ap.add_argument("--workers", type=int, default=8, help="东财公告回退并发线程数（默认 8）")
    ap.add_argument("--codes", default="", help="可选：逗号分隔的指定代码列表")
    ap.add_argument("--out", default=OUT_PATH)
    ap.add_argument("--tushare-token", default="", help="可选 Tushare Token（默认读取环境变量 TUSHARE_TOKEN）")
    args = ap.parse_args()
    only = [x.strip() for x in args.codes.split(",") if x.strip()] if args.codes else None
    res = update_st_events(
        out_path=args.out,
        workers=args.workers,
        use_baostock=(args.source != "eastmoney"),
        mode=args.mode,
        source=args.source,
        sleep_sec=args.sleep,
        checkpoint_every=args.checkpoint_every,
        breaker_limit=args.breaker_limit,
        lookback_days=args.lookback_days,
        tushare_token=args.tushare_token or None,
        only_codes=only,
    )
    print(
        "[update_st_events] mode={} updated={} bs_ok={}/{} ts_ok={} cur_st={}/{} "
        "(active={}/{}, delisted={}/{}) formerly_st={} circuit_open={} out={}".format(
            res.get("mode"), res["updated"], res["baostock_covered"], res["universe_scanned"],
            res.get("tushare_covered", 0), res["covered"], res["st_count"],
            res["active_st_covered"], res["active_st_count"],
            res["delisted_st_covered"], res["delisted_st_count"],
            res["formerly_st_covered"], res.get("baostock_circuit_open", False), args.out,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
