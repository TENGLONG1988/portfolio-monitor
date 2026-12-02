#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""抓取容错回归闸门：python3 test_retry.py

验证两件事：
1. 瞬时故障（网络异常 / HTTP 200 但内容不可解析）能在有界重试内自愈；
2. 重试耗尽仍失败时保持 fail-closed（标失败/返回空），绝不静默当正常。

全部用 mock 注入，不依赖外网；每项都必须能被反向注入证伪。
退出码 0 = 全部通过。
"""
import json
import os
import sys
import time
from unittest.mock import patch

PROJ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJ)
import manager_watch as mw
import monitor_core as core

FAILED = []
GJJL_GOOD = ('<html><table><tr><td>2020-01-01</td><td>至今</td>'
             '<td><a href="/x">张三</a></td></tr></table></html>').encode("utf-8")
GJJL_EMPTY = b"<html><body>too many requests</body></html>"
NAV_GOOD = json.dumps({"Data": {"LSJZList": [
    {"FSRQ": "2026-11-23", "DWJZ": "1.2345"}]}}).encode("utf-8")
NAV_EMPTY = json.dumps({"Data": {"LSJZList": []}}).encode("utf-8")


class Resp:
    def __init__(self, body):
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def check(name, cond, detail=""):
    print("  %s %s %s" % ("PASS" if cond else "FAIL", name, detail))
    if not cond:
        FAILED.append(name)


def test_fetch_current():
    print("[1] 经理页：解析为空 / 网络异常 / 持续失败")
    # 1a 限流页（HTTP 200 但无经理字段）→ 前两次失败，第三次成功
    with patch.object(mw.urllib.request, "urlopen",
                      side_effect=[Resp(GJJL_EMPTY), Resp(GJJL_EMPTY), Resp(GJJL_GOOD)]) as u:
        got = mw.fetch_current("T1")
        check("解析为空进入重试并自愈", got == "张三", "got=%r calls=%d" % (got, u.call_count))
        check("尝试次数=3", u.call_count == 3)
    # 1b 网络异常 → 第三次成功
    with patch.object(mw.urllib.request, "urlopen",
                      side_effect=[OSError("timeout"), OSError("timeout"), Resp(GJJL_GOOD)]) as u:
        got = mw.fetch_current("T2")
        check("网络异常进入重试并自愈", got == "张三")
    # 1c 持续失败 → 返回空（fail-closed），调用 3 次后停
    with patch.object(mw.urllib.request, "urlopen",
                      side_effect=[Resp(GJJL_EMPTY)] * 8) as u:
        got = mw.fetch_current("T3")
        check("重试耗尽返回空串", got == "", "got=%r" % got)
        check("重试有界不会无限打", u.call_count == 3, "calls=%d" % u.call_count)


def _seed_cache(n_failed=3):
    meta = mw._load_meta()
    result = {}
    for i, (code, info) in enumerate(meta["funds"].items()):
        result[code] = {
            "name": info.get("name", ""), "ftype": info.get("ftype", ""),
            "baseline": info.get("manager", ""), "since": info.get("since", ""),
            "current": "" if i < n_failed else info.get("manager", ""),
            "status": "failed" if i < n_failed else "normal",
        }
    failed = [c for c, v in result.items() if v["status"] == "failed"]
    mw._CACHE = {"result": result, "ts": time.time() - 61, "any_failed": True}
    return result, failed


def test_check_all_selfheal():
    print("[2] 失败缓存：60 秒后只重探失败项并自愈")
    result, failed = _seed_cache(3)
    calls = []

    def fake(code):
        calls.append(code)
        return result[code]["baseline"]  # 重探成功

    with patch.object(mw, "fetch_current", side_effect=fake):
        got = mw.check_all()
    check("只重探失败项", len(calls) == 3 and set(calls) == set(failed),
          "calls=%d (应为 3，而非 %d)" % (len(calls), len(result)))
    check("失败项恢复为 normal", all(got[c]["status"] == "normal" for c in failed))
    check("any_failed 回落到 False", mw._CACHE["any_failed"] is False)
    calls.clear()
    with patch.object(mw, "fetch_current", side_effect=fake):
        mw.check_all()
    check("恢复后回到 1 小时常态缓存", len(calls) == 0)


def test_check_all_fail_closed():
    print("[3] 持续失败：仍标 failed，不静默当正常")
    _, failed = _seed_cache(3)
    with patch.object(mw, "fetch_current", return_value=""):
        got = mw.check_all()
    check("重探失败仍为 failed", all(got[c]["status"] == "failed" for c in failed))
    check("any_failed 保持 True", mw._CACHE["any_failed"] is True)
    # 60 秒内不重复重探
    calls = []
    with patch.object(mw, "fetch_current", side_effect=lambda c: calls.append(c) or ""):
        mw.check_all()
    check("失败缓存有效期内不重复打接口", len(calls) == 0)


def test_nav_retry():
    print("[4] 净值：单次请求内有界重试")
    with patch.object(core.urllib.request, "urlopen",
                      side_effect=[OSError("timeout"), Resp(NAV_GOOD)]) as u:
        cache = {}
        got = core._fetch_nav("T1", cache)
        check("网络异常重试后成功", got == {"2026-11-23": 1.2345}, "got=%r" % got)
        check("成功结果写入局部缓存", cache.get("T1") == got)
    with patch.object(core.urllib.request, "urlopen",
                      side_effect=[Resp(NAV_EMPTY), Resp(NAV_GOOD)]) as u:
        got = core._fetch_nav("T2", {})
        check("空净值行进入重试并成功", got == {"2026-11-23": 1.2345})
    with patch.object(core.urllib.request, "urlopen",
                      side_effect=[OSError("timeout")] * 6) as u:
        cache = {}
        got = core._fetch_nav("T3", cache)
        check("重试耗尽返回空（上层标滞后）", got == {})
        check("失败不写缓存，下次请求可重抓", "T3" not in cache)
        check("净值重试有界", u.call_count == 2)


if __name__ == "__main__":
    test_fetch_current()
    test_check_all_selfheal()
    test_check_all_fail_closed()
    test_nav_retry()
    print("=== RESULT: %s (%d failures) ===" % ("PASS" if not FAILED else "FAIL", len(FAILED)))
    sys.exit(0 if not FAILED else 1)
