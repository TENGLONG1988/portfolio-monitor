#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""主动基金经理变更监控 —— 单一实现。

设计（第一性原理）：
- 事实源：manager_meta.json 的现任经理基准（一次性抓取，随发布带上）+
  东方财富基金经理页「至今」任期行（现抓现任）。
- 主动/被动：基准里已按东方财富 FTYPE 标注（不含「指数」即主动），运行期只读。
- 变更判据：现抓经理 != 基准 → changed；抓不到 → failed（沿用基准，不报警、
  不静默当正常，页面标注「核对失败」）。fail-closed。
- 失败判据统一：网络异常、HTTP 成功但页面无经理字段（限流页/空页）算同等失败，
  有限次数重试；重试耗尽才判 failed，绝不用空值冒充正常。
- 经理变更是低频事件：进程内缓存 + TTL（默认 1 小时），不每次请求都抓。
  但**失败结果不固化 1 小时**：任一项 failed 时缓存有效期降为 60 秒，
  到期只重探失败项（成功项沿用缓存），让瞬时故障能自愈且不增加常态开销。
  缓存只存在于内存，不写文件、不写产物运行态。
"""
import json
import os
import re
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

BASE = os.path.dirname(os.path.abspath(__file__))
META_PATH = os.path.join(BASE, "manager_meta.json")
JJJL_URL = "https://fundf10.eastmoney.com/jjjl_{code}.html"
HEADERS = {"User-Agent": "Mozilla/5.0", "Referer": "https://fundf10.eastmoney.com/"}
_ROW = re.compile(r"<td>(\d{4}-\d{2}-\d{2})</td><td>至今</td><td><a[^>]*>([^<]+)</a>")
_TIMEOUT = 12
_TTL = 3600          # 全部核对成功时的缓存有效期：1 小时
_FAIL_TTL = 60       # 存在核对失败时的缓存有效期：60 秒后可定向重探
_RETRY = 2           # 失败后重试次数（共 3 次尝试）
_RETRY_PAUSE = (0.15, 0.30)  # 有限退避，只对可恢复的瞬时失败
_PAUSE = 0.08        # 单次抓取后的间隔，避免触发限流
_PROBE_WORKERS = 3   # 并发探测度：实测 4 零失败、5 触发限流误标 failed，取 3 留余量

_META = None
_CACHE = {"result": None, "ts": 0.0, "any_failed": False}
_LOCK = threading.Lock()


def _load_meta():
    global _META
    if _META is None:
        with open(META_PATH, encoding="utf-8") as f:
            _META = json.load(f)
    return _META


def fetch_current(code):
    """抓现任经理姓名；重试耗尽仍拿不到有效姓名则返回空串。

    失败判据统一：网络异常与「HTTP 200 但页面无经理字段」是同一种瞬时故障
    （限流页、空页），都进入重试；不再出现「抓到了就算成功」的假正常。
    """
    for attempt in range(_RETRY + 1):
        name = ""
        try:
            req = urllib.request.Request(JJJL_URL.format(code=code), headers=HEADERS)
            html = urllib.request.urlopen(req, timeout=_TIMEOUT).read().decode("utf-8", "ignore")
            row = _ROW.search(html)
            if row:
                name = row.group(2).strip()
            else:
                m = re.search(r"现任基金经理简介.*?姓名：</strong><a[^>]*>([^<]+)</a>", html, re.S)
                name = m.group(1).strip() if m else ""
        except Exception:
            name = ""
        time.sleep(_PAUSE)
        if name:
            return name
        if attempt < _RETRY:
            time.sleep(_RETRY_PAUSE[min(attempt, len(_RETRY_PAUSE) - 1)])
    return ""


def _probe(only=None):
    """探测所有（或 only 指定的）基金经理，返回 (result, any_failed)。

    并发只压缩网络等待：每只仍走同一个 fetch_current（重试/失败判据不变），
    主线程按 meta 原顺序汇总，status 判定逐字不变。失败依旧 any_failed=True，
    fail-closed 行为与串行版完全一致。
    """
    meta = _load_meta()
    items = [(code, info) for code, info in meta["funds"].items()
             if only is None or code in only]
    if not items:
        return {}, False

    def one(code_info):
        code, info = code_info
        return code, info, fetch_current(code)

    currents = {}
    if len(items) == 1:
        c, i, cur = one(items[0])
        currents[c] = (i, cur)
    else:
        with ThreadPoolExecutor(max_workers=min(_PROBE_WORKERS, len(items))) as pool:
            for c, i, cur in pool.map(one, items):
                currents[c] = (i, cur)

    result = {}
    any_failed = False
    for code, info in items:
        _, current = currents[code]
        baseline = info.get("manager", "")
        if not current:
            status = "failed"
            any_failed = True
        elif current != baseline:
            status = "changed"
        else:
            status = "normal"
        result[code] = {
            "name": info.get("name", ""),
            "ftype": info.get("ftype", ""),
            "baseline": baseline,
            "since": info.get("since", ""),
            "current": current,
            "status": status,
        }
    return result, any_failed


def check_all(force=False):
    """返回 {code: {name, baseline, current, status}}，带 TTL 缓存。

    常态：全部成功则缓存 1 小时。
    有失败：缓存仅 60 秒，到期只重探失败项并合并，成功后自动回到常态；
    重试仍失败继续标 failed（fail-closed 不变），不作任何静默降级。
    抓取期间其他线程等待；整体异常沿用上一份结果。
    """
    with _LOCK:
        now = time.time()
        cached = _CACHE["result"]
        had_failed = _CACHE["any_failed"]
        age = now - _CACHE["ts"]
        ttl = _FAIL_TTL if had_failed else _TTL
        if cached is not None and not force and age < ttl:
            return cached

        # 失败项定向重探：只抓 failed 的几只，避免为自愈而全量重抓 59 只
        if cached is not None and not force and had_failed and age < _TTL:
            failed = {c for c, v in cached.items() if v["status"] == "failed"}
            if failed:
                try:
                    partial, _ = _probe(only=failed)
                    merged = dict(cached)
                    merged.update(partial)
                    _CACHE["result"] = merged
                    _CACHE["any_failed"] = any(
                        v["status"] == "failed" for v in merged.values())
                    _CACHE["ts"] = now
                except Exception:
                    return cached  # 重探整体异常：沿用上一份，失败标记保留
                return _CACHE["result"]
            _CACHE["any_failed"] = False  # 无失败项却打了失败标记，自修正
            return cached

        try:
            result, any_failed = _probe()
            _CACHE["result"] = result
            _CACHE["any_failed"] = any_failed
            _CACHE["ts"] = time.time()
        except Exception:
            # 整体抓取失败：沿用上次结果（若有），否则基于基准生成 failed 占位
            if _CACHE["result"] is None:
                meta = _load_meta()
                _CACHE["result"] = {
                    c: {"name": v.get("name", ""), "ftype": v.get("ftype", ""),
                        "baseline": v.get("manager", ""), "since": v.get("since", ""),
                        "current": "", "status": "failed"}
                    for c, v in meta["funds"].items()
                }
            _CACHE["any_failed"] = True
        return _CACHE["result"]


def summary(result=None):
    """从结果聚合 {changed, failed, normal} 计数与变更明细。"""
    r = result if result is not None else check_all()
    ch = [c for c, v in r.items() if v["status"] == "changed"]
    fa = [c for c, v in r.items() if v["status"] == "failed"]
    return {
        "total": len(r), "changed": ch, "failed": fa,
        "normal": len(r) - len(ch) - len(fa),
        "changed_detail": [{"code": c, "name": r[c]["name"],
                            "from": r[c]["baseline"], "to": r[c]["current"]} for c in ch],
    }


if __name__ == "__main__":
    import sys
    result = check_all()
    s = summary(result)
    print("主动基金 {} 只：变更 {} 失败 {} 正常 {}".format(
        s["total"], len(s["changed"]), len(s["failed"]), s["normal"]))
    for d in s["changed_detail"]:
        print("  变更 {} {} : {} -> {}".format(d["code"], d["name"], d["from"], d["to"]))
    for c in s["failed"]:
        print("  失败 {} : 沿用基准 {}".format(c, result[c]["baseline"]))
    sys.exit(0)
