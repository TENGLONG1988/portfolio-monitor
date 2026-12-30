#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生产工程化回归审计（鉴权、安全头、主动告警、原子备份、实盘对账、PIT ST 时间线）。"""
import base64
import json
import lzma
import os
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import datetime
import alert_watchdog
import backup_data
import dividend_core as dc
import dividend_data as dd
import fetch_delisted_baostock
import reconcile_positions
import scheduler
import server

FAILS = []


def check(name, cond, detail=""):
    print("  {:<26} {}".format(name, "PASS" if cond else "FAIL " + detail))
    if not cond:
        FAILS.append(name)


def test_server_auth():
    old_tok = os.environ.get("PM_AUTH_TOKEN")
    old_basic = os.environ.get("PM_BASIC_AUTH")
    try:
        os.environ["PM_AUTH_TOKEN"] = "secret-xyz"
        os.environ.pop("PM_BASIC_AUTH", None)
        ok_hz, _ = server._check_auth({}, "/healthz")
        ok_no, _ = server._check_auth({}, "/")
        ok_bad, _ = server._check_auth({"Authorization": "Bearer wrong"}, "/")
        ok_good, _ = server._check_auth({"Authorization": "Bearer secret-xyz"}, "/")
        check("PROD-AUTH-BEARER", ok_hz and (not ok_no) and (not ok_bad) and ok_good)

        os.environ.pop("PM_AUTH_TOKEN", None)
        os.environ["PM_BASIC_AUTH"] = "admin:pass123"
        b64 = base64.b64encode(b"admin:pass123").decode("ascii")
        ok_b_no, _ = server._check_auth({}, "/ops-healthz")
        ok_b_ok, _ = server._check_auth({"Authorization": "Basic " + b64}, "/ops-healthz")
        check("PROD-AUTH-BASIC", (not ok_b_no) and ok_b_ok)
    finally:
        if old_tok is None:
            os.environ.pop("PM_AUTH_TOKEN", None)
        else:
            os.environ["PM_AUTH_TOKEN"] = old_tok
        if old_basic is None:
            os.environ.pop("PM_BASIC_AUTH", None)
        else:
            os.environ["PM_BASIC_AUTH"] = old_basic


def test_watchdog():
    issues_ok = alert_watchdog.evaluate_probes(
        {"ok": True, "sample_snapshot": False, "circuit_breakers": {}},
        {"ok": True, "stale_alert": False},
        {"ok": True, "items": []},
    )
    issues_bad = alert_watchdog.evaluate_probes(
        {"ok": True, "sample_snapshot": True, "circuit_breakers": {"eastmoney": {"open": True, "failures": 5}}},
        {"ok": True, "stale_alert": True, "stale_alerts": ["IC 连续缺巴 3 天"]},
        {"ok": True, "items": [{"module": "IV", "level": "warn", "title": "IV 信号已过期降级"}]},
    )
    p_fs = alert_watchdog.build_webhook_payload("feishu", "T", ["L1"])
    p_wc = alert_watchdog.build_webhook_payload("wecom", "T", ["L1"])
    check(
        "PROD-WATCHDOG",
        len(issues_ok) == 0
        and len(issues_bad) >= 4
        and p_fs.get("msg_type") == "text"
        and p_wc.get("msgtype") == "text",
        f"ok={len(issues_ok)} bad={len(issues_bad)}",
    )


def test_backup():
    with tempfile.TemporaryDirectory() as td:
        res = backup_data.run_backup(keep_days=7, backup_root=td)
        man_path = os.path.join(res["backup_dir"], "manifest.json")
        check(
            "PROD-BACKUP-ATOMIC",
            os.path.isdir(res["backup_dir"]) and os.path.exists(man_path) and res["file_count"] >= 1,
            str(res.get("file_count")),
        )


def test_reconcile():
    sample_path = os.path.join(ROOT, "deploy", "broker_positions.sample.json")
    with open(sample_path, encoding="utf-8") as f:
        acct = json.load(f)
    # 250万 * 1.0 / (6150 * 200 = 123万) = floor(2.03) = 2 手 -> 无差异
    r_ok = reconcile_positions.reconcile_account(
        acct, target_leverage=1.0, ic_spot=6150.0, target_weights=acct.get("target_weights")
    )
    # 若目标 2.0x -> 目标 4 手，实盘仅 2 手 -> 必须报 P0 差异
    r_drift = reconcile_positions.reconcile_account(
        acct, target_leverage=2.0, ic_spot=6150.0, target_weights=acct.get("target_weights")
    )
    check(
        "PROD-RECONCILE-LOTS",
        r_ok["ok"] and r_ok["target_lots"] == 2 and (not r_drift["ok"]) and r_drift["lot_diff"] == -2,
        f"ok={r_ok['ok']} drift={r_drift['lot_diff']}",
    )


def test_pit_st_data():
    st_evs = dd.load_st_events()
    check(
        "PROD-PIT-ST-TIMELINE",
        isinstance(st_evs, dict) and len(st_evs) >= 130 and "600370" in st_evs and "002538" in st_evs,
        f"covered={len(st_evs) if isinstance(st_evs, dict) else 0}",
    )


def test_deploy_files():
    required = (
        "Dockerfile",
        ".dockerignore",
        "docker-compose.yml",
        "deploy/Caddyfile",
        "deploy/.env.example",
        "deploy/README.md",
        "deploy/systemd/portfolio-monitor.service",
        "deploy/systemd/portfolio-monitor-ops.service",
        "deploy/systemd/portfolio-monitor-ops.timer",
    )
    missing = [p for p in required if not os.path.exists(os.path.join(ROOT, p))]
    check("PROD-DEPLOY-FILES", not missing, "missing=" + ",".join(missing))



def test_delisted_parsers():
    ev = fetch_delisted_baostock.parse_baostock_dividend(
        {"dividPlanAnnounceDate": "2018-04-20", "dividOperateDate": "2018-06-05",
         "dividCashPsBeforeTax": "0.5", "dividStocksPs": "0.2", "dividReserveToStockPs": "0.3"},
        2017,
    )
    fins = fetch_delisted_baostock.parse_baostock_profit([
        {"pubDate": "2017-04-20", "statDate": "2016-12-31", "netProfit": "100", "epsTTM": "1.0"},
        {"pubDate": "2018-04-20", "statDate": "2017-12-31", "netProfit": "80", "epsTTM": "0.8"},
    ])
    debts = fetch_delisted_baostock.parse_baostock_balance([
        {"pubDate": "2018-04-20", "statDate": "2017-12-31", "liabilityToAsset": "0.52"},
    ])
    ok = (
        fetch_delisted_baostock.is_ashare_bs_code("sh.600614")
        and fetch_delisted_baostock.is_ashare_bs_code("sz.000018")
        and not fetch_delisted_baostock.is_ashare_bs_code("sh.000001")
        and ev is not None and ev["cash10"] == 5.0 and ev["bonus10"] == 5.0
        and len(fins) == 2 and fins[-1]["sjltz"] == -20.0
        and len(debts) == 1 and debts[0]["dar"] == 52.0
    )
    check("PROD-DELISTED-PARSERS", ok)




def test_dividend_daily_update():
    today = dd.today_cn()  # 全站统一北京时间基准，避免跨 UTC/北京时间午夜假红
    yest = (today - datetime.timedelta(days=1)).isoformat()
    stale = (today - datetime.timedelta(days=3)).isoformat()
    # 1. CACHE_MAX_AGE_DAYS == 1 & _is_fresh 按 price_end 校验（工作日口径：周末不计滞后）
    #    固定夹具：周五 2026-12-18 收盘价在周六/周日/周一均新鲜，周二滞后 2 个工作日才陈旧
    fri = "2026-12-18"
    ok_age = (dd.CACHE_MAX_AGE_DAYS == 1)
    ok_fresh = (
        dd._is_fresh({"price_end": today.isoformat(), "updated": stale})
        and dd._is_fresh({"price_end": yest, "updated": stale})
        and dd._is_fresh({"price_end": fri, "updated": "2026-12-01"}, today=datetime.date(2026, 12, 19))  # 周六
        and dd._is_fresh({"price_end": fri, "updated": "2026-12-01"}, today=datetime.date(2026, 12, 20))  # 周日
        and dd._is_fresh({"price_end": fri}, today=datetime.date(2026, 12, 21))  # 周一（滞后 1 个工作日）
        and (not dd._is_fresh({"price_end": fri}, today=datetime.date(2026, 12, 22)))  # 周二（滞后 2 个工作日）
        and (not dd._is_fresh({"price_end": stale, "updated": today.isoformat()},
                              today=today + datetime.timedelta(days=7)))
        and (not dd._is_fresh({"updated": today.isoformat()}))
        and (not dd._is_fresh(None))
    )
    check("PROD-DIV-FRESHNESS", ok_age and ok_fresh,
          f"age={dd.CACHE_MAX_AGE_DAYS} fresh={ok_fresh}")

    # 2. scheduler 每日盘后包含股息率全量重建（含超时与失败告警）
    calls_ok = []

    def _fake_ok(cmd, timeout=300):
        calls_ok.append((list(cmd), timeout))
        return 0

    res_ok = scheduler._run_daily_ops(run_fn=_fake_ok, div_timeout=900)
    div_cmds_ok = [c for c in calls_ok if any("rebuild_all(use_raw=False)" in str(x) for x in c[0])]

    calls_fail = []

    def _fake_fail(cmd, timeout=300):
        calls_fail.append((list(cmd), timeout))
        if any("rebuild_all(use_raw=False)" in str(x) for x in cmd):
            return 124
        return 0

    res_fail = scheduler._run_daily_ops(run_fn=_fake_fail, div_timeout=900)
    alert_called = any(
        any("alert_watchdog.py" in str(x) for x in c[0]) for c in calls_fail
    )
    check(
        "PROD-DIV-SCHEDULER",
        res_ok.get("dividend") == 0
        and len(div_cmds_ok) == 1
        and div_cmds_ok[0][1] == 900
        and res_fail.get("dividend") == 124
        and alert_called,
        f"div_cmds={len(div_cmds_ok)} alert={alert_called}",
    )

    # 3. dividend_core._CACHE 在磁盘缓存指纹或 price_end 变化时自动失效
    old_path = dd.CACHE_PATH
    old_meta = dict(dc._CACHE_META)
    old_mem = dict(dd._MEM)
    try:
        with tempfile.TemporaryDirectory() as td:
            fake_cache = os.path.join(td, ".dividend_cache.json")
            with open(fake_cache, "w", encoding="utf-8") as f:
                json.dump({"price_end": yest}, f)
            dd.CACHE_PATH = fake_cache
            dc._CACHE.clear()
            dc._CACHE.get_or_compute(lambda: {"price_end": yest})
            dc._CACHE_META["sig"] = dd._disk_sig(fake_cache)
            dc._CACHE_META["price_end"] = yest
            inv_same = dc._maybe_invalidate_cache()

            # 原子替换为新文件（模拟 scheduler 盘后刷新）
            tmp_cache = fake_cache + ".tmp"
            with open(tmp_cache, "w", encoding="utf-8") as f:
                json.dump({"price_end": today.isoformat(), "extra": "fresh"}, f)
            os.replace(tmp_cache, fake_cache)
            inv_disk = dc._maybe_invalidate_cache()

            # 模拟同指纹下 dd._MEM price_end 推进
            dc._CACHE.get_or_compute(lambda: {"price_end": yest})
            dc._CACHE_META["sig"] = dd._disk_sig(fake_cache)
            dc._CACHE_META["price_end"] = yest
            dd._MEM["data"] = {"price_end": today.isoformat()}
            inv_pe = dc._maybe_invalidate_cache()

            check(
                "PROD-DIV-CACHE-INVAL",
                (not inv_same) and inv_disk and inv_pe and dc._CACHE.peek() is None,
                f"same={inv_same} disk={inv_disk} pe={inv_pe}",
            )
    finally:
        dd.CACHE_PATH = old_path
        dc._CACHE.clear()
        dc._CACHE_META.clear()
        dc._CACHE_META.update(old_meta)
        dd._MEM.clear()
        dd._MEM.update(old_mem)

    # 4. 双源缓存按 price_end 选优（部署随包 xz vs 沙箱持久卷旧明文 / 日更新明文）
    old_path = dd.CACHE_PATH
    old_mem = dict(dd._MEM)
    try:
        with tempfile.TemporaryDirectory() as td:
            fake_json = os.path.join(td, ".dividend_cache.json")
            xz_path = fake_json + ".xz"
            old_day = (today - datetime.timedelta(days=4)).isoformat()
            new_day = today.isoformat()
            xz_payload = {"price_end": new_day, "src": "xz", "prices": {"000001": {new_day: 10.0}},
                          "divs": {}, "fin": {}, "debt": {}}
            plain_payload = {"price_end": old_day, "src": "plain", "prices": {"000001": {old_day: 9.0}},
                             "divs": {}, "fin": {}, "debt": {}}

            def _write_json(path, obj, mt):
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(obj, f)
                os.utime(path, (mt, mt))

            # 仅 xz：可定位并解析
            with lzma.open(xz_path, "wb") as f:
                f.write(json.dumps(xz_payload).encode("utf-8"))
            dd.CACHE_PATH = fake_json
            xz_only = (dd._existing_cache_path() == xz_path
                       and dd._read_cache_disk() == xz_payload
                       and dd._disk_sig() is not None)

            # 沙箱持久卷残留旧明文（即便 mtime 比新 xz 更晚）不得压过随包新 xz
            _write_json(fake_json, plain_payload, time.time() + 60)
            stale_plain = dd._read_cache_disk() == xz_payload
            sig_both = dd._disk_sig()

            # 日更增量写出更新明文后，明文胜出
            fresh_plain = dict(plain_payload, price_end=new_day, src="fresh-plain")
            _write_json(fake_json, fresh_plain, time.time() + 120)
            plain_wins = dd._read_cache_disk() == fresh_plain and dd._disk_sig() != sig_both

            # 新源损坏自动回退另一有效源；两源都损坏则 fail-closed
            with open(fake_json, "w", encoding="utf-8") as f:
                f.write("{broken-plain")
            fallback = dd._read_cache_disk() == xz_payload
            with open(xz_path, "wb") as f:
                f.write(b"broken-xz")
            fail_closed = dd._read_cache_disk() is None

            check("PROD-DIV-CACHE-XZ",
                  all((xz_only, stale_plain, plain_wins, fallback, fail_closed)),
                  f"xz_only={xz_only} stale_plain={stale_plain} plain_wins={plain_wins} "
                  f"fallback={fallback} fail_closed={fail_closed}")
    finally:
        dd.CACHE_PATH = old_path
        dd._MEM.clear()
        dd._MEM.update(old_mem)


def main():
    print("=== 生产工程化回归审计 ===")
    test_server_auth()
    test_watchdog()
    test_backup()
    test_reconcile()
    test_pit_st_data()
    test_deploy_files()
    test_delisted_parsers()
    test_dividend_daily_update()
    print("=== 结论 ===", "PASS" if not FAILS else "FAIL " + str(FAILS))
    return 0 if not FAILS else 1


if __name__ == "__main__":
    raise SystemExit(main())
