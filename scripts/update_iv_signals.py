#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""VIX / GVZ / MOVE 隐含波动率自动增量更新脚本（原子写入 .iv_signals_raw.json）。

用法：
    python3 scripts/update_iv_signals.py            # 拉取近 3 个月并原子合并到 .iv_signals_raw.json
    python3 scripts/update_iv_signals.py --range 1y # 拉取近 1 年
    python3 scripts/update_iv_signals.py --dry-run  # 仅试抓打印，不写盘
"""
import argparse
import datetime
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from cache_io import DEFAULT_UA, atomic_write_json, data_path, http_get_text, read_json

SYMBOLS = {
    "vix": "%5EVIX",
    "gvz": "%5EGVZ",
    "move": "%5EMOVE",
}
YF_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{sym}?range={rng}&interval=1d"


def fetch_yahoo_series(sym, rng="3mo", timeout=15):
    """抓取 Yahoo Finance 日线收盘序列 -> {YYYY-MM-DD: float}；失败返回 None。"""
    raw = http_get_text(
        YF_URL.format(sym=sym, rng=rng),
        headers={"User-Agent": DEFAULT_UA, "Accept": "application/json"},
        timeout=timeout, retries=3, pause=0.3,
    )
    if not raw:
        return None
    try:
        payload = json.loads(raw)
        res = (payload.get("chart") or {}).get("result") or []
        if not res:
            return None
        r0 = res[0]
        ts = r0.get("timestamp") or []
        closes = ((r0.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
    except Exception:
        return None
    out = {}
    for t, c in zip(ts, closes):
        if t is None or c is None:
            continue
        try:
            val = round(float(c), 4)
            if val <= 0:
                continue
            day = datetime.datetime.fromtimestamp(int(t), tz=datetime.timezone.utc).strftime("%Y-%m-%d")
            out[day] = val
        except Exception:
            continue
    return out or None


def update_iv_file(target_path=None, rng="3mo", dry_run=False):
    """抓取 VIX/GVZ/MOVE 最新日线并原子合并写入目标文件。返回统计 dict；全部失败返回 None。"""
    path = target_path or data_path(".iv_signals_raw.json", base_dir=ROOT, fallback_to_base=True)
    existing = read_json(path)
    if not isinstance(existing, dict):
        existing = {}
    merged = {k: dict(existing.get(k) or {}) for k in SYMBOLS}
    added = {}
    failed = []
    for k, sym in SYMBOLS.items():
        fresh = fetch_yahoo_series(sym, rng=rng)
        if not fresh:
            failed.append(k)
            continue
        before = len(merged[k])
        merged[k].update(fresh)
        # 按日期升序重排，保持文件整洁
        merged[k] = dict(sorted(merged[k].items()))
        added[k] = {
            "fetched": len(fresh),
            "new_days": len(merged[k]) - before,
            "last": max(merged[k]) if merged[k] else "",
        }
    if len(failed) == len(SYMBOLS):
        return None
    if not dry_run:
        write_target = target_path or data_path(".iv_signals_raw.json", base_dir=ROOT, fallback_to_base=False)
        if not atomic_write_json(write_target, merged):
            return None
    return {"path": path, "added": added, "failed": failed, "dry_run": dry_run}


def main():
    ap = argparse.ArgumentParser(description="增量更新 VIX/GVZ/MOVE 隐含波动率数据")
    ap.add_argument("--range", dest="rng", default="3mo", help="Yahoo Finance 回看区间（默认 3mo）")
    ap.add_argument("--output", default=None, help="输出文件路径（默认自动解析 DATA_DIR/.iv_signals_raw.json）")
    ap.add_argument("--dry-run", action="store_true", help="仅抓取验证不写盘")
    args = ap.parse_args()
    res = update_iv_file(target_path=args.output, rng=args.rng, dry_run=args.dry_run)
    if not res:
        print("update_iv_signals FAILED: all series unavailable", file=sys.stderr)
        sys.exit(1)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    if res["failed"]:
        sys.exit(2)


if __name__ == "__main__":
    main()
