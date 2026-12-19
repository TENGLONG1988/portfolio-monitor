#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""VIX / GVZ / MOVE 隐含波动率自动增量更新脚本（原子写入 .iv_signals_raw.json）。

数据源（均为 .iv_signals_raw.json meta 标注的原始源，国内网络可达）：
    VIX / GVZ -> CBOE 官方 CSV（cdn.cboe.com/.../VIX_History.csv、GVZ_History.csv，取 CLOSE）
    MOVE     -> thetrading.tools/data/indicators/move-index.csv（取 move_value，源 ICE BofA）
旧 Yahoo Finance 源在国内网络超时不可达，已弃用。

用法：
    python3 scripts/update_iv_signals.py            # 拉取全量历史并原子合并到 .iv_signals_raw.json
    python3 scripts/update_iv_signals.py --dry-run  # 仅试抓打印，不写盘
    python3 scripts/update_iv_signals.py --output P # 指定输出路径
"""
import argparse
import csv
import datetime
import io
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from cache_io import DEFAULT_UA, atomic_write_json, data_path, http_get_text, read_json

# 源定义：CBOE 官方 CSV 取 CLOSE 列；thetrading.tools 取 move_value 列。
SOURCES = {
    "vix": ("https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv", "%m/%d/%Y", 4),
    "gvz": ("https://cdn.cboe.com/api/global/us_indices/daily_prices/GVZ_History.csv", "%m/%d/%Y", 1),
    "move": ("https://www.thetrading.tools/data/indicators/move-index.csv", "%Y-%m-%d", 1),
}


def _fetch_csv_series(key, timeout=20):
    """按 SOURCES 定义抓取单个序列的 CSV -> {YYYY-MM-DD: float}；失败返回 None。"""
    url, date_fmt, val_col = SOURCES[key]
    raw = http_get_text(
        url,
        headers={"User-Agent": DEFAULT_UA, "Accept": "text/csv,*/*"},
        timeout=timeout, retries=3, pause=0.3,
    )
    if not raw:
        return None
    out = {}
    try:
        for row in csv.reader(io.StringIO(raw)):
            if len(row) <= val_col or not row[0]:
                continue
            try:
                day = datetime.datetime.strptime(row[0].strip(), date_fmt).date().isoformat()
                val = round(float(row[val_col]), 4)
                if val <= 0:
                    continue
                out[day] = val
            except (ValueError, IndexError):
                continue  # 跳过表头/空值/异常行
    except Exception:
        return None
    return out or None


def update_iv_file(target_path=None, dry_run=False):
    """抓取 VIX/GVZ/MOVE 最新日线并原子合并写入目标文件。返回统计 dict；全部失败返回 None。"""
    path = target_path or data_path(".iv_signals_raw.json", base_dir=ROOT, fallback_to_base=True)
    existing = read_json(path)
    if not isinstance(existing, dict):
        existing = {}
    # 原样保留 meta 等顶层字段（原实现只复制三个序列键会丢 meta），仅逐键合并序列。
    merged = {k: v for k, v in existing.items() if k not in SOURCES}
    for k in SOURCES:
        merged[k] = dict(existing.get(k) or {})
    added = {}
    failed = []
    for k in SOURCES:
        fresh = _fetch_csv_series(k)
        if not fresh:
            failed.append(k)
            continue
        before = len(merged[k])
        merged[k].update(fresh)  # 新数据覆盖同日值，历史逐日并集保留
        merged[k] = dict(sorted(merged[k].items()))
        added[k] = {
            "fetched": len(fresh),
            "new_days": len(merged[k]) - before,
            "last": max(merged[k]) if merged[k] else "",
        }
    if len(failed) == len(SOURCES):
        return None
    if not dry_run:
        write_target = target_path or data_path(".iv_signals_raw.json", base_dir=ROOT, fallback_to_base=False)
        if not atomic_write_json(write_target, merged):
            return None
    return {"path": path, "added": added, "failed": failed, "dry_run": dry_run}


def main():
    ap = argparse.ArgumentParser(description="增量更新 VIX/GVZ/MOVE 隐含波动率数据")
    ap.add_argument("--output", default=None, help="输出文件路径（默认自动解析 DATA_DIR/.iv_signals_raw.json）")
    ap.add_argument("--dry-run", action="store_true", help="仅抓取验证不写盘")
    args = ap.parse_args()
    res = update_iv_file(target_path=args.output, dry_run=args.dry_run)
    if not res:
        print("update_iv_signals FAILED: all series unavailable", file=sys.stderr)
        sys.exit(1)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    if res["failed"]:
        sys.exit(2)


if __name__ == "__main__":
    main()
