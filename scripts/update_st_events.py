#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""增量更新 A 股 ST/退市风险警示 Point-in-Time 历史时间线（原子写入 dividend_st_events.json）。

从东方财富官方公告接口（np-anotice-stock.eastmoney.com）提取全部 ST/退市风险股的
「实施/叠加实施风险警示或特别处理」与「撤销/解除风险警示或特别处理」公告日期，
供 dividend_core.simulate() 在历史回测中做严格零前视（notice_date < day）判定。
"""
import datetime
import json
import os
import re
import sys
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

_IGNORE_KWS = (
    "核查", "回复", "问询", "申请撤销", "预计", "无法在预约",
    "风险提示公告", "可能被实施", "可能实施", "进展",
)
_RE_APPLY = re.compile(
    r"(将被实施|被实施|实施|叠加实施|实行)(股票交易)?(退市|其他)?(风险警示|特别处理)"
)
_RE_REVOKE = re.compile(
    r"(撤销|解除)(股票交易)?(退市|其他)?(风险警示|特别处理)"
)
_RE_STILL_ST = re.compile(
    r"(并实施|及实施|仍实施|叠加实施)(股票交易)?(退市|其他)?(风险警示|特别处理)"
)


def _is_st_name(name):
    t = (name or "").upper()
    return ("ST" in t) or ("退" in (name or ""))


def parse_ann_title(title):
    """从单条公告标题判定 ST 状态变更：True(戴帽) / False(摘帽) / None(无关)。"""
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


def fetch_st_timeline(code, timeout=10):
    """抓取单只股票的 Point-in-Time ST 状态变更序列：[[date, is_st], ...]。"""
    events = []
    # 主查「风险警示」，并对早期 2006–2013 年公告补查「特别处理」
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

    # 若严格过滤无命中（如公告标题含“暨可能被实施退市风险警示相关事项的进展公告”但确实已被实施），
    # 回退取最早一条明确出现“被实施其他风险警示/被实施退市风险警示”的公告日期作为戴帽起点
    if not events:
        fallback_dts = []
        for item in all_rows:
            dt = str(item.get("notice_date") or "")[:10]
            clean = re.sub(r"<[^>]+>", "", str(item.get("title") or ""))
            if len(dt) == 10 and re.search(r"被实施(其他|退市)风险警示", clean):
                fallback_dts.append(dt)
        if fallback_dts:
            events.append((min(fallback_dts), True))

    events.sort(key=lambda x: (x[0], 1 if x[1] else 0))
    dedup = []
    for dt, st in events:
        if not dedup or dedup[-1][1] != st:
            dedup.append([dt, st])
    return code, dedup


def update_st_events(out_path=OUT_PATH, workers=10):
    uni = read_json(UNIVERSE_PATH)
    if not uni or not uni.get("stocks"):
        raise RuntimeError("dividend_stock_universe.json 不可用")
    st_codes = [s["code"] for s in uni["stocks"] if _is_st_name(s.get("name", ""))]
    prev = read_json(out_path) or {}
    events_map = dict(prev.get("events") or {})
    fetched = 0
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for code, dedup in ex.map(fetch_st_timeline, st_codes):
            if dedup:
                events_map[code] = dedup
                fetched += 1
    payload = {
        "updated": datetime.date.today().isoformat(),
        "source": "eastmoney_ann_risk_warning_and_special_treatment",
        "st_count": len(st_codes),
        "covered": len([c for c in st_codes if c in events_map]),
        "events": dict(sorted(events_map.items())),
    }
    atomic_write_json(out_path, payload)
    return payload


def main():
    res = update_st_events()
    print(
        "[update_st_events] updated={} covered={}/{} out={}".format(
            res["updated"], res["covered"], res["st_count"], OUT_PATH
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
