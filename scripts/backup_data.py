#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生产运行态数据原子备份与过期清理脚本。

备份目标（存在即备份）：
- snapshot.json（实盘组合基准快照）
- .iv_signals_raw.json（VIX/GVZ/MOVE 原始序列）
- dividend_st_events.json（ST Point-in-Time 历史时间线）
- .roll_futures_cache.json / .perm_nav_cache.json / .newgen_nav_cache.json

输出至 $DATA_DIR/backups/YYYY-MM-DD_HHMMSS/ 并附带 SHA-256 校验清单 manifest.json，
自动按 BACKUP_KEEP_DAYS（默认 30 天）清理过期备份目录。
"""
import argparse
import datetime
import hashlib
import os
import shutil
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from cache_io import atomic_write_json, data_path, get_data_dir, parse_int_env

BACKUP_TARGETS = (
    "snapshot.json",
    ".iv_signals_raw.json",
    "dividend_st_events.json",
    ".ops_history.json",
    ".dividend_cache.json",
    ".roll_futures_cache.json",
    ".perm_nav_cache.json",
    ".newgen_nav_cache.json",
)


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def run_backup(keep_days=30, backup_root=None):
    broot = backup_root or os.path.join(get_data_dir(ROOT), "backups")
    os.makedirs(broot, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y-%m-%d_%H%M%S")
    dest = os.path.join(broot, ts)
    tmp_dest = dest + ".tmp"
    os.makedirs(tmp_dest, exist_ok=True)

    files_meta = []
    for name in BACKUP_TARGETS:
        src = data_path(name, ROOT)
        if not os.path.exists(src):
            fallback = os.path.join(ROOT, name)
            src = fallback if os.path.exists(fallback) else None
        if not src:
            continue
        dst_file = os.path.join(tmp_dest, name)
        shutil.copy2(src, dst_file)
        files_meta.append({
            "name": name,
            "size": os.path.getsize(dst_file),
            "sha256": _sha256(dst_file),
        })

    manifest = {
        "created_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "file_count": len(files_meta),
        "files": files_meta,
    }
    atomic_write_json(os.path.join(tmp_dest, "manifest.json"), manifest)
    os.replace(tmp_dest, dest)

    # 清理超过保留天数的旧备份目录
    cutoff = datetime.datetime.now() - datetime.timedelta(days=max(1, int(keep_days)))
    pruned = []
    for entry in sorted(os.listdir(broot)):
        full = os.path.join(broot, entry)
        if not os.path.isdir(full) or entry == ts or entry.endswith(".tmp"):
            continue
        try:
            dt = datetime.datetime.strptime(entry[:17], "%Y-%m-%d_%H%M%S")
        except ValueError:
            continue
        if dt < cutoff:
            shutil.rmtree(full, ignore_errors=True)
            pruned.append(entry)

    return {"backup_dir": dest, "file_count": len(files_meta), "pruned": pruned, "manifest": manifest}


def main():
    ap = argparse.ArgumentParser(description="Portfolio Monitor 生产数据原子备份")
    ap.add_argument("--keep-days", type=int, default=parse_int_env("BACKUP_KEEP_DAYS", 30, minimum=1))
    ap.add_argument("--backup-root", default="")
    args = ap.parse_args()
    res = run_backup(keep_days=args.keep_days, backup_root=args.backup_root or None)
    print(f"[backup_data] dir={res['backup_dir']} files={res['file_count']} pruned={len(res['pruned'])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
