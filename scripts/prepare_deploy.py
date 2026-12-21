#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""部署前瘦身与还原脚本（防上传 EPIPE / 体积超限，零第三方依赖）。

用法：
  python3 scripts/prepare_deploy.py --check     # 只读体检：统计目录体积与待暂存大文件
  python3 scripts/prepare_deploy.py --stage     # 压缩 .dividend_cache.json -> .xz，并将大文件/raw/bak 移至同级暂存目录
  python3 scripts/prepare_deploy.py --restore   # 将暂存目录中的文件原样还原回仓库根目录
"""
import argparse
import fnmatch
import json
import lzma
import os
import shutil
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_STAGE_DIR = os.path.join(os.path.dirname(ROOT), ".portfolio_deploy_staging")
MANIFEST_NAME = ".manifest.json"
CACHE_JSON = ".dividend_cache.json"
CACHE_XZ = ".dividend_cache.json.xz"

# 需在部署前移出仓库根目录的大体积/临时文件匹配模式（仅限根目录，绝不触碰源码与 tests）。
# 用 fnmatch 而非 glob：glob 的 "*" 不匹配隐藏文件，会漏掉真实存在的 .dividend_price_raw.json / .*.bak。
BULKY_PATTERNS = (
    ".dividend_cache.json",
    ".dividend_*_raw*.json",
    "*.bak",
    "*.bak.*",
    "*.orig",
)


def _dir_size_bytes(root):
    total = 0
    for dp, dns, fns in os.walk(root):
        if ".git" in dns:
            dns.remove(".git")
        for fn in fns:
            p = os.path.join(dp, fn)
            try:
                if not os.path.islink(p):
                    total += os.path.getsize(p)
            except OSError:
                pass
    return total


def _fmt_mb(n_bytes):
    return "{:.1f} MB".format(n_bytes / (1024.0 * 1024.0))


def _find_bulky_files(root):
    found = set()
    try:
        names = os.listdir(root)
    except OSError:
        return []
    for name in names:
        p = os.path.join(root, name)
        if os.path.isfile(p) and any(fnmatch.fnmatch(name, pat) for pat in BULKY_PATTERNS):
            found.add(name)
    return sorted(found)


def ensure_xz_cache(root):
    """若存在明文 .dividend_cache.json 且 .xz 缺失或更旧，则原子压缩生成 .dividend_cache.json.xz。"""
    src = os.path.join(root, CACHE_JSON)
    dst = os.path.join(root, CACHE_XZ)
    if not os.path.isfile(src):
        return os.path.isfile(dst), "skip (no plain json)"
    need = (not os.path.isfile(dst)) or (os.path.getmtime(src) > os.path.getmtime(dst))
    if not need:
        return True, "up-to-date ({})".format(_fmt_mb(os.path.getsize(dst)))
    tmp = dst + ".tmp.{}".format(os.getpid())
    try:
        with open(src, "rb") as fin, lzma.open(tmp, "wb", preset=6) as fout:
            shutil.copyfileobj(fin, fout, length=1024 * 1024)
        os.replace(tmp, dst)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
    return True, "compressed ({} -> {})".format(
        _fmt_mb(os.path.getsize(src)), _fmt_mb(os.path.getsize(dst))
    )


def stage_for_deploy(root=ROOT, stage_dir=DEFAULT_STAGE_DIR):
    """压缩缓存并将大文件安全移至暂存目录，返回操作摘要 dict。"""
    xz_ok, xz_msg = ensure_xz_cache(root)
    os.makedirs(stage_dir, exist_ok=True)
    manifest_path = os.path.join(stage_dir, MANIFEST_NAME)
    existing = []
    if os.path.isfile(manifest_path):
        try:
            with open(manifest_path, "r", encoding="utf-8") as f:
                existing = json.load(f).get("files") or []
        except Exception:
            existing = []

    moved = []
    for name in _find_bulky_files(root):
        src = os.path.join(root, name)
        dst = os.path.join(stage_dir, name)
        if os.path.exists(dst):
            os.remove(dst)
        shutil.move(src, dst)
        moved.append(name)

    all_staged = sorted(set(existing) | set(moved))
    tmp_m = manifest_path + ".tmp"
    with open(tmp_m, "w", encoding="utf-8") as f:
        json.dump({"root": root, "files": all_staged}, f, ensure_ascii=False, indent=2)
    os.replace(tmp_m, manifest_path)
    size_after = _dir_size_bytes(root)
    return {
        "xz_ok": xz_ok,
        "xz_msg": xz_msg,
        "moved": moved,
        "staged_total": len(all_staged),
        "size_after_bytes": size_after,
        "stage_dir": stage_dir,
    }


def restore_from_stage(root=ROOT, stage_dir=DEFAULT_STAGE_DIR):
    """将暂存目录中的文件原样还原回仓库根目录。"""
    manifest_path = os.path.join(stage_dir, MANIFEST_NAME)
    if not os.path.isfile(manifest_path):
        return {"restored": [], "stage_dir": stage_dir}
    with open(manifest_path, "r", encoding="utf-8") as f:
        files = json.load(f).get("files") or []
    restored = []
    remaining = []
    for name in files:
        src = os.path.join(stage_dir, name)
        dst = os.path.join(root, name)
        if os.path.isfile(src):
            if os.path.exists(dst):
                os.remove(dst)
            shutil.move(src, dst)
            restored.append(name)
        else:
            remaining.append(name)
    if not remaining:
        try:
            os.remove(manifest_path)
            if not os.listdir(stage_dir):
                os.rmdir(stage_dir)
        except OSError:
            pass
    return {"restored": restored, "stage_dir": stage_dir}


def check_status(root=ROOT):
    bulky = _find_bulky_files(root)
    bulky_bytes = sum(os.path.getsize(os.path.join(root, b)) for b in bulky)
    total_bytes = _dir_size_bytes(root)
    xz_path = os.path.join(root, CACHE_XZ)
    return {
        "total_bytes": total_bytes,
        "bulky_files": bulky,
        "bulky_bytes": bulky_bytes,
        "xz_exists": os.path.isfile(xz_path),
        "xz_bytes": os.path.getsize(xz_path) if os.path.isfile(xz_path) else 0,
    }


def main():
    ap = argparse.ArgumentParser(description="部署前目录瘦身与还原工具（防 EPIPE）")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--check", action="store_true", help="只读检查当前体积与待移出大文件")
    g.add_argument("--stage", action="store_true", help="生成/更新 .xz 并移出大文件至暂存目录")
    g.add_argument("--restore", action="store_true", help="从暂存目录还原全部文件")
    ap.add_argument("--stage-dir", default=DEFAULT_STAGE_DIR, help="自定义暂存目录路径")
    args = ap.parse_args()

    if args.check:
        st = check_status(ROOT)
        print("[prepare_deploy] total={} bulky={} ({} files) xz_exists={} ({})".format(
            _fmt_mb(st["total_bytes"]), _fmt_mb(st["bulky_bytes"]),
            len(st["bulky_files"]), st["xz_exists"], _fmt_mb(st["xz_bytes"]),
        ))
        for b in st["bulky_files"]:
            print("  - {} ({})".format(b, _fmt_mb(os.path.getsize(os.path.join(ROOT, b)))))
        return 0
    if args.stage:
        res = stage_for_deploy(ROOT, args.stage_dir)
        print("[prepare_deploy] xz={} ({}) moved={} size_after={} stage_dir={}".format(
            res["xz_ok"], res["xz_msg"], len(res["moved"]),
            _fmt_mb(res["size_after_bytes"]), res["stage_dir"],
        ))
        return 0 if res["xz_ok"] else 1
    res = restore_from_stage(ROOT, args.stage_dir)
    print("[prepare_deploy] restored={} files from {}".format(len(res["restored"]), res["stage_dir"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
