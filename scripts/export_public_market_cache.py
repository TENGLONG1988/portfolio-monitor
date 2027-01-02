#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Zero-PII public market data cache exporter & verifier.

Strictly allowlists ONLY public market data cache files produced by the
quantitative research modules and hard-blocks any private/account path.
Packages matched files into a compact `.tar.gz` alongside a `manifest.json`
containing SHA-256 checksums, byte sizes, and a UTC+8 timestamp.

Usage:
    python3 scripts/export_public_market_cache.py --out public_cache.tar.gz
    python3 scripts/export_public_market_cache.py --out public_cache.tar.gz --source-dir /path/to/data
    python3 scripts/export_public_market_cache.py --verify public_cache.tar.gz
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import io
import json
import os
import posixpath
import sys
import tarfile
import tempfile
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

TZ_CN = datetime.timezone(datetime.timedelta(hours=8))
MANIFEST_NAME = "manifest.json"
SCHEMA_VERSION = 1

# Exact public market data cache filenames referenced in this repository.
PUBLIC_MARKET_CACHE_ALLOWLIST: Tuple[str, ...] = (
    ".roll_futures_cache.json",
    ".dividend_cache.json",
    ".dividend_cache.json.xz",
    ".dividend_refresh_state.json",
    ".perm_nav_cache.json",
    ".newgen_nav_cache.json",
    ".combo_bt_nav_cache.json",
    ".gold_macro_cache.json",
    ".iv_signals_raw.json",
    ".ic_bars_cache.json",
    ".ic_nav_cache.json",
    ".dividend_div_raw.json",
    ".dividend_universe_raw.json",
    ".dividend_fin_raw.json",
    ".dividend_debt_raw.json",
    ".dividend_industry_raw.json",
    ".dividend_price_raw.json",
    ".dividend_delisted_raw.json",
)

ALLOWLIST_SET = frozenset(PUBLIC_MARKET_CACHE_ALLOWLIST)

# Any path or filename matching any of these substrings (case-insensitive)
# is strictly refused as potentially private/account/credential data.
FORBIDDEN_TOKENS: Tuple[str, ...] = (
    "snapshot",
    "broker",
    "position",
    "account",
    "config.local",
    "local_store",
    ".env",
    "secret",
    "key",
    "token",
)


def _now_cn_iso() -> str:
    return datetime.datetime.now(TZ_CN).isoformat(timespec="seconds")


def validate_public_path(path_str: str) -> str:
    """Validate that *path_str* is an allowlisted public market cache file.

    Raises ValueError immediately if the path contains any forbidden private/
    credential token, path traversal, or a filename outside the allowlist.
    Returns the validated basename.
    """
    if not path_str or not isinstance(path_str, str):
        raise ValueError("Empty or invalid cache path")

    normalized = path_str.replace("\\", "/")
    lowered = normalized.lower()

    for token in FORBIDDEN_TOKENS:
        if token in lowered:
            raise ValueError(
                f"Refused private/sensitive path matching '{token}': {path_str}"
            )

    parts = [p for p in normalized.split("/") if p]
    if ".." in parts:
        raise ValueError(f"Refused path traversal in cache path: {path_str}")

    basename = posixpath.basename(normalized)
    if basename not in ALLOWLIST_SET:
        raise ValueError(
            f"Refused non-allowlisted file '{basename}' (full path: {path_str})"
        )
    return basename


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _sha256_stream(stream: io.BufferedReader | io.IOBase) -> Tuple[str, int]:
    h = hashlib.sha256()
    size = 0
    while True:
        chunk = stream.read(1024 * 1024)
        if not chunk:
            break
        h.update(chunk)
        size += len(chunk)
    return h.hexdigest(), size


def _default_source_dirs() -> List[str]:
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    dirs: List[str] = []
    data_dir = os.environ.get("DATA_DIR", "").strip()
    if data_dir:
        dirs.append(os.path.abspath(data_dir))
    dirs.append(repo_root)
    # Deduplicate while preserving priority order (DATA_DIR before repo root).
    seen = set()
    unique: List[str] = []
    for d in dirs:
        if d not in seen:
            seen.add(d)
            unique.append(d)
    return unique


def collect_public_cache_files(
    source_dirs: Optional[Sequence[str]] = None,
    extra_files: Optional[Iterable[str]] = None,
) -> Dict[str, str]:
    """Return mapping `{basename: abs_path}` of validated public cache files."""
    collected: Dict[str, str] = {}

    if extra_files:
        for raw_path in extra_files:
            basename = validate_public_path(raw_path)
            if os.path.islink(raw_path):
                raise ValueError(f"Refused symlink cache file: {raw_path}")
            abs_path = os.path.abspath(raw_path)
            if not os.path.isfile(abs_path):
                raise FileNotFoundError(f"Included cache file not found: {raw_path}")
            collected[basename] = abs_path

    dirs = list(source_dirs) if source_dirs is not None else _default_source_dirs()
    for d in dirs:
        if not d or not os.path.isdir(d):
            continue
        for name in PUBLIC_MARKET_CACHE_ALLOWLIST:
            if name in collected:
                continue
            candidate = os.path.join(d, name)
            if os.path.islink(candidate):
                continue
            if os.path.isfile(candidate):
                # Re-verify through guard even though name comes from allowlist.
                validated = validate_public_path(name)
                collected[validated] = os.path.abspath(candidate)

    return dict(sorted(collected.items()))


def export_cache(
    out_path: str,
    source_dirs: Optional[Sequence[str]] = None,
    extra_files: Optional[Iterable[str]] = None,
) -> dict:
    """Package allowlisted public market caches into a `.tar.gz` with manifest."""
    if not out_path:
        raise ValueError("Output archive path must not be empty")

    files = collect_public_cache_files(source_dirs=source_dirs, extra_files=extra_files)
    entries = []
    for name, abs_path in files.items():
        # Double-check basename before adding to archive.
        validate_public_path(name)
        entries.append(
            {
                "name": name,
                "size": os.path.getsize(abs_path),
                "sha256": _sha256_file(abs_path),
            }
        )

    manifest = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": _now_cn_iso(),
        "file_count": len(entries),
        "files": entries,
    }
    manifest_bytes = json.dumps(manifest, indent=2, ensure_ascii=False).encode("utf-8")

    out_abs = os.path.abspath(out_path)
    out_dir = os.path.dirname(out_abs) or "."
    os.makedirs(out_dir, exist_ok=True)

    fd, tmp_path = tempfile.mkstemp(prefix=".pubcache_", suffix=".tar.gz", dir=out_dir)
    os.close(fd)
    try:
        with tarfile.open(tmp_path, mode="w:gz") as tf:
            m_info = tarfile.TarInfo(name=MANIFEST_NAME)
            m_info.size = len(manifest_bytes)
            tf.addfile(m_info, io.BytesIO(manifest_bytes))

            for entry in entries:
                name = entry["name"]
                abs_path = files[name]
                tf.add(abs_path, arcname=name, recursive=False)
        os.replace(tmp_path, out_abs)
    except Exception:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise

    return manifest


def verify_archive(archive_path: str) -> dict:
    """Verify archive safety, allowlist compliance, file sizes, and SHA-256 checksums."""
    if not os.path.isfile(archive_path):
        raise FileNotFoundError(f"Archive not found: {archive_path}")

    with tarfile.open(archive_path, mode="r:gz") as tf:
        members = tf.getmembers()
        by_name: Dict[str, tarfile.TarInfo] = {}

        for info in members:
            member_name = info.name
            if info.issym() or info.islnk():
                raise ValueError(f"Refused symlink/hardlink in archive: {member_name}")
            if not info.isfile():
                raise ValueError(f"Refused non-regular file in archive: {member_name}")
            if member_name.startswith("/") or ".." in member_name.split("/"):
                raise ValueError(f"Refused unsafe archive member path: {member_name}")
            if member_name in by_name:
                raise ValueError(f"Duplicate archive member: {member_name}")

            if member_name != MANIFEST_NAME:
                validated = validate_public_path(member_name)
                if validated != member_name:
                    raise ValueError(
                        f"Archive member must be flat basename, got: {member_name}"
                    )
            by_name[member_name] = info

        if MANIFEST_NAME not in by_name:
            raise ValueError(f"Archive is missing required {MANIFEST_NAME}")

        m_file = tf.extractfile(by_name[MANIFEST_NAME])
        if m_file is None:
            raise ValueError(f"Unable to read {MANIFEST_NAME}")
        manifest = json.loads(m_file.read().decode("utf-8"))

        if not isinstance(manifest, dict) or not isinstance(manifest.get("files"), list):
            raise ValueError("Invalid manifest structure")

        expected_names = set()
        for entry in manifest["files"]:
            if not isinstance(entry, dict):
                raise ValueError("Invalid manifest file entry")
            name = entry.get("name", "")
            expected_size = entry.get("size")
            expected_sha = entry.get("sha256")
            validated = validate_public_path(name)
            if validated != name:
                raise ValueError(f"Invalid manifest filename: {name}")
            if name in expected_names:
                raise ValueError(f"Duplicate entry in manifest: {name}")
            expected_names.add(name)

            if name not in by_name:
                raise ValueError(f"Manifest file missing from archive: {name}")
            f_obj = tf.extractfile(by_name[name])
            if f_obj is None:
                raise ValueError(f"Unable to extract member: {name}")
            actual_sha, actual_size = _sha256_stream(f_obj)
            if actual_size != expected_size:
                raise ValueError(
                    f"Size mismatch for {name}: expected {expected_size}, got {actual_size}"
                )
            if actual_sha != expected_sha:
                raise ValueError(
                    f"SHA-256 mismatch for {name}: expected {expected_sha}, got {actual_sha}"
                )

        extra_members = set(by_name.keys()) - expected_names - {MANIFEST_NAME}
        if extra_members:
            raise ValueError(
                f"Unexpected unmanifested members in archive: {sorted(extra_members)}"
            )

    return manifest


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Export or verify zero-PII public market data cache archives."
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--out", help="Output .tar.gz path to create.")
    mode.add_argument("--verify", help="Existing .tar.gz path to verify.")
    parser.add_argument(
        "--source-dir",
        action="append",
        default=None,
        help="Directory to scan for allowlisted public caches (repeatable).",
    )
    parser.add_argument(
        "--include",
        action="append",
        default=None,
        help="Explicit public cache file to include (strictly validated; refuses private paths).",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        if args.out:
            manifest = export_cache(
                args.out, source_dirs=args.source_dir, extra_files=args.include
            )
            print(
                f"Exported {manifest['file_count']} public cache file(s) -> {args.out} "
                f"(generated_at={manifest['generated_at']})"
            )
            return 0
        manifest = verify_archive(args.verify)
        print(
            f"VERIFIED {manifest.get('file_count', len(manifest['files']))} public cache "
            f"file(s) in {args.verify} (generated_at={manifest.get('generated_at')})"
        )
        return 0
    except (ValueError, FileNotFoundError, tarfile.TarError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
