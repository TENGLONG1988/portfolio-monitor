#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生产级主动健康巡检与 Webhook 告警看门狗（支持飞书 / 企业微信 / 钉钉 / 通用 Webhook）。

检查项：
1. /healthz       服务存活、快照是否回退至脱敏样本、数据源熔断器状态；
2. /dq-healthz    滚期指数据可用性及连续缺巴 > 1 天告警；
3. /ops-healthz   操作中心告警项（含 IV 信号过期/降级、调仓指令等）。

环境变量：
- PM_BASE_URL          服务地址（默认 http://127.0.0.1:3000）
- PM_AUTH_TOKEN        可选 Bearer Token
- PM_BASIC_AUTH        可选 user:pass
- ALERT_WEBHOOK_URL    告警推送 Webhook URL（未配置时仅打印标准输出并返回非零退出码）
- ALERT_WEBHOOK_TYPE   feishu | wecom | dingtalk | webhook（默认 feishu）
- ALERT_COOLDOWN_SEC   相同告警指纹静默冷却秒数（默认 3600）
"""
import argparse
import base64
import datetime
import hashlib
import json
import os
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from cache_io import atomic_write_json, data_path, read_json

STATE_PATH = data_path(".alert_watchdog_state.json", ROOT)


def _auth_headers():
    hdrs = {"User-Agent": "portfolio-monitor-watchdog/1.0"}
    token = os.environ.get("PM_AUTH_TOKEN", "").strip()
    basic = os.environ.get("PM_BASIC_AUTH", "").strip()
    if token:
        hdrs["Authorization"] = "Bearer " + token
    elif basic:
        b64 = base64.b64encode(basic.encode("utf-8")).decode("ascii")
        hdrs["Authorization"] = "Basic " + b64
    return hdrs


def _fetch_json(url, timeout=15):
    req = urllib.request.Request(url, headers=_auth_headers())
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, json.loads(r.read().decode("utf-8", errors="replace"))


def evaluate_probes(healthz, dq_healthz, ops_healthz):
    """纯函数评估三路探针载荷，返回 issues 列表（每个元素含 severity/code/message）。"""
    issues = []

    if not healthz or not healthz.get("ok"):
        issues.append({"severity": "P0", "code": "SERVICE_DOWN", "message": "/healthz 探针失败或不可达"})
    else:
        if healthz.get("sample_snapshot"):
            issues.append({"severity": "P1", "code": "SAMPLE_SNAPSHOT", "message": "服务正在使用脱敏样本快照，请检查真实 snapshot.json"})
        breakers = healthz.get("circuit_breakers") or {}
        for host, st in breakers.items():
            if isinstance(st, dict) and st.get("open"):
                issues.append({"severity": "P1", "code": "CIRCUIT_OPEN", "message": f"数据源熔断器打开: {host} (failures={st.get('failures')})"})

    if not dq_healthz or not dq_healthz.get("ok"):
        issues.append({"severity": "P0", "code": "DQ_UNAVAILABLE", "message": "/dq-healthz 不可用或滚期指计算失败"})
    else:
        if dq_healthz.get("stale_alert"):
            alerts = dq_healthz.get("stale_alerts") or []
            issues.append({"severity": "P0", "code": "FUTURES_STALE_BAR", "message": "期货连续缺巴告警: " + "; ".join(str(a) for a in alerts)})

    if not ops_healthz or not ops_healthz.get("ok"):
        issues.append({"severity": "P1", "code": "OPS_UNAVAILABLE", "message": "/ops-healthz 不可用"})
    else:
        for item in (ops_healthz.get("items") or []):
            lvl = str(item.get("level") or "").lower()
            title = str(item.get("title") or "")
            mod = str(item.get("module") or "")
            if lvl in ("warn", "action", "error", "critical") or "过期" in title or "缺巴" in title or "降级" in title:
                sev = "P0" if ("过期" in title or "缺巴" in title or "降级" in title) else "P1"
                issues.append({"severity": sev, "code": f"OPS_{mod.upper()}", "message": f"[{mod}] {title}"})

    return issues


def build_webhook_payload(webhook_type, title, lines):
    """按目标通道格式构造 Webhook JSON 载荷。"""
    text = title + "\n" + "\n".join(lines)
    wt = (webhook_type or "feishu").strip().lower()
    if wt == "feishu":
        return {"msg_type": "text", "content": {"text": text}}
    if wt == "wecom":
        return {"msgtype": "text", "text": {"content": text}}
    if wt == "dingtalk":
        return {"msgtype": "text", "text": {"content": text}}
    return {"title": title, "lines": lines, "text": text}


def send_webhook(url, webhook_type, title, lines, timeout=10):
    payload = build_webhook_payload(webhook_type, title, lines)
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": "application/json; charset=utf-8", "User-Agent": "portfolio-monitor-watchdog/1.0"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read().decode("utf-8", errors="replace")[:200]


def run_check(base_url, webhook_url="", webhook_type="feishu", cooldown_sec=3600, dry_run=False, state_path=STATE_PATH):
    base = base_url.rstrip("/")
    probes = {}
    for key, ep in (("healthz", "/healthz"), ("dq", "/dq-healthz"), ("ops", "/ops-healthz")):
        try:
            st, data = _fetch_json(base + ep)
            probes[key] = data if st == 200 else None
        except Exception:
            probes[key] = None

    issues = evaluate_probes(probes["healthz"], probes["dq"], probes["ops"])
    fp_keys = sorted((x.get("severity", ""), x.get("code", "")) for x in issues)
    fp = hashlib.sha256(json.dumps(fp_keys, ensure_ascii=False).encode("utf-8")).hexdigest()[:16] if issues else ""
    now = time.time()
    prev = read_json(state_path) or {}
    ts_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    sent = False
    if issues:
        same_fp = (prev.get("fingerprint") == fp)
        in_cooldown = same_fp and ((now - float(prev.get("last_sent_ts") or 0)) < cooldown_sec)
        title = f"[Portfolio-Monitor 告警] 发现 {len(issues)} 项异常 ({ts_str})"
        lines = [f"- [{x['severity']}] {x['code']}: {x['message']}" for x in issues]
        webhook_error = ""
        if webhook_url and not dry_run and not in_cooldown:
            try:
                send_webhook(webhook_url, webhook_type, title, lines)
                sent = True
                atomic_write_json(state_path, {"fingerprint": fp, "last_sent_ts": now, "issue_count": len(issues)})
            except Exception as exc:
                webhook_error = f"{type(exc).__name__}: {exc}"
                print(f"[alert_watchdog] webhook_failed: {webhook_error}", file=sys.stderr, flush=True)
        elif not in_cooldown and not dry_run:
            atomic_write_json(state_path, {"fingerprint": fp, "last_sent_ts": now, "issue_count": len(issues)})
        return {"ok": False, "issues": issues, "sent": sent, "in_cooldown": in_cooldown, "webhook_error": webhook_error}

    # 从异常恢复时发送一次恢复通知
    if prev.get("fingerprint"):
        title = f"[Portfolio-Monitor 恢复] 全部健康探针已恢复正常 ({ts_str})"
        lines = ["- /healthz、/dq-healthz、/ops-healthz 均正常"]
        if webhook_url and not dry_run:
            try:
                send_webhook(webhook_url, webhook_type, title, lines)
                sent = True
            except Exception as exc:
                print(f"[alert_watchdog] recovery_webhook_failed: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        if not dry_run:
            atomic_write_json(state_path, {"fingerprint": "", "last_sent_ts": now, "issue_count": 0})
    return {"ok": True, "issues": [], "sent": sent, "in_cooldown": False}


def main():
    ap = argparse.ArgumentParser(description="Portfolio Monitor 主动健康巡检与 Webhook 告警")
    ap.add_argument("--base-url", default=os.environ.get("PM_BASE_URL", "http://127.0.0.1:3000"))
    ap.add_argument("--webhook-url", default=os.environ.get("ALERT_WEBHOOK_URL", ""))
    ap.add_argument("--webhook-type", default=os.environ.get("ALERT_WEBHOOK_TYPE", "feishu"))
    ap.add_argument("--cooldown", type=int, default=int(os.environ.get("ALERT_COOLDOWN_SEC", "3600")))
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    res = run_check(
        base_url=args.base_url,
        webhook_url=args.webhook_url,
        webhook_type=args.webhook_type,
        cooldown_sec=args.cooldown,
        dry_run=args.dry_run,
    )
    print(json.dumps(res, ensure_ascii=False))
    return 0 if res["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
