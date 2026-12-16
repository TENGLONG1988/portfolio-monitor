#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生产工程化回归审计（鉴权、安全头、主动告警、原子备份、实盘对账、PIT ST 时间线）。"""
import base64
import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import alert_watchdog
import backup_data
import dividend_data as dd
import fetch_delisted_baostock
import reconcile_positions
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


def main():
    print("=== 生产工程化回归审计 ===")
    test_server_auth()
    test_watchdog()
    test_backup()
    test_reconcile()
    test_pit_st_data()
    test_deploy_files()
    test_delisted_parsers()
    print("=== 结论 ===", "PASS" if not FAILS else "FAIL " + str(FAILS))
    return 0 if not FAILS else 1


if __name__ == "__main__":
    raise SystemExit(main())
