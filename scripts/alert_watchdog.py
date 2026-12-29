#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生产级主动健康巡检与多通道告警看门狗（支持飞书 / 企业微信 / 钉钉 / 通用 Webhook 及 Bark iOS 推送）。

检查项：
1. /healthz       服务存活、快照是否回退至脱敏样本、数据源熔断器状态；
2. /dq-healthz    滚期指数据可用性及连续缺巴 > 1 天告警；
3. /ops-healthz   操作中心告警项（含 IV 信号过期/降级、调仓指令等）。

环境变量：
- PM_BASE_URL              服务地址（默认 http://127.0.0.1:3000）
- PM_AUTH_TOKEN            可选 Bearer Token
- PM_BASIC_AUTH            可选 user:pass
- ALERT_WEBHOOK_URL        告警推送 Webhook URL（未配置时仅打印标准输出并返回非零退出码）
- ALERT_WEBHOOK_TYPE       feishu | wecom | dingtalk | webhook（默认 feishu）
- ALERT_COOLDOWN_SEC       相同告警指纹静默冷却秒数（默认 3600）
- BARK_SERVER_URL          Bark 服务地址（默认 https://api.day.app）
- BARK_DEVICE_KEY          Bark 设备密钥（仅配置后启用 iOS 推送；切勿硬编码或提交至仓库）
- BARK_ALERT_COOLDOWN_SEC  Bark 相同告警指纹静默冷却秒数（默认 3600）
"""
import argparse
import base64
import datetime
import hashlib
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from cache_io import atomic_write_json, data_path, parse_int_env, read_json

STATE_PATH = data_path(".alert_watchdog_state.json", ROOT)

DEFAULT_BARK_SERVER_URL = "https://api.day.app"
DEFAULT_BARK_GROUP = "portfolio-monitor"
DEFAULT_BARK_COOLDOWN_SEC = 3600
VALID_BARK_LEVELS = ("active", "timeSensitive", "critical")

_BARK_LOCK = threading.Lock()
_BARK_LAST_SENT = {}


def _redact_secret(text, secret):
    """在日志或错误消息中屏蔽敏感密钥，避免泄漏。"""
    msg = str(text or "")
    if secret and secret in msg:
        msg = msg.replace(secret, "***")
    return msg


_PLACEHOLDER_PAT = re.compile(r"^<[^>]+>$")
_PLACEHOLDER_LITERALS = frozenset({
    "your_bark_key",
    "your_key_here",
    "change_me",
    "replace_me",
    "placeholder",
    "todo",
    "none",
    "null",
    "xxx",
})


def _is_placeholder_secret(value):
    """识别空值或模板占位符（如 <YOUR_BARK_KEY>），避免复制 .env.example 后误发请求。"""
    s = str(value or "").strip()
    if not s:
        return True
    if _PLACEHOLDER_PAT.match(s):
        return True
    if s.lower() in _PLACEHOLDER_LITERALS:
        return True
    return False


def _parse_int_env(name, default):
    return parse_int_env(name, default, minimum=0)


def bark_level_for_severity(severity):
    """将告警严重级别映射为 Bark 推送 level（active / timeSensitive / critical）。"""
    sev = str(severity or "").strip().lower()
    if sev in ("p0", "critical", "fatal"):
        return "critical"
    if sev in ("p1", "high", "warn", "warning", "error", "action"):
        return "timeSensitive"
    return "active"


def _highest_severity(issues):
    """从 issues 列表中提取最高严重级别。"""
    if not issues:
        return "info"
    sevs = [str(x.get("severity") or "").strip().lower() for x in issues]
    if any(s in ("p0", "critical", "fatal") for s in sevs):
        return "P0"
    if any(s in ("p1", "high", "warn", "warning", "error", "action") for s in sevs):
        return "P1"
    return "info"


def build_bark_payload(device_key, title, body, group=DEFAULT_BARK_GROUP, level="active"):
    """构造 Bark JSON 推送载荷。"""
    lvl = level if level in VALID_BARK_LEVELS else bark_level_for_severity(level)
    return {
        "device_key": device_key,
        "title": str(title or ""),
        "body": str(body or ""),
        "group": (group or DEFAULT_BARK_GROUP).strip() or DEFAULT_BARK_GROUP,
        "level": lvl,
    }


def reset_bark_cooldown_cache():
    """清空进程内 Bark 冷却缓存（供单元测试或手动重置使用）。"""
    with _BARK_LOCK:
        _BARK_LAST_SENT.clear()


def _bark_fingerprint(title, group, level, explicit_fp=""):
    if explicit_fp:
        return str(explicit_fp)
    raw = f"{group}|{level}|{title}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def send_bark_alert(
    title,
    body,
    *,
    severity="info",
    level=None,
    group=DEFAULT_BARK_GROUP,
    fingerprint="",
    cooldown_sec=None,
    server_url=None,
    device_key=None,
    timeout=10,
    now_ts=None,
):
    """发送 Bark iOS 推送通知（线程安全冷却去重、自动密钥脱敏、异常不抛出）。

    未配置 BARK_DEVICE_KEY 时静默跳过；遇到网络/超时/HTTP 错误时记录脱敏日志并返回 ok=False。
    """
    key = (os.environ.get("BARK_DEVICE_KEY", "") if device_key is None else device_key).strip()
    if _is_placeholder_secret(key):
        return {"ok": False, "skipped": True, "reason": "disabled", "status": None, "error": ""}

    srv = (
        os.environ.get("BARK_SERVER_URL", DEFAULT_BARK_SERVER_URL)
        if server_url is None
        else server_url
    ).strip() or DEFAULT_BARK_SERVER_URL
    endpoint = srv.rstrip("/") + "/push"

    if cooldown_sec is None:
        cd = _parse_int_env("BARK_ALERT_COOLDOWN_SEC", DEFAULT_BARK_COOLDOWN_SEC)
    else:
        cd = max(0, int(cooldown_sec))

    resolved_level = level if level in VALID_BARK_LEVELS else bark_level_for_severity(severity)
    resolved_group = (group or DEFAULT_BARK_GROUP).strip() or DEFAULT_BARK_GROUP
    fp = _bark_fingerprint(title, resolved_group, resolved_level, fingerprint)
    ts = time.time() if now_ts is None else float(now_ts)

    with _BARK_LOCK:
        last_ts = _BARK_LAST_SENT.get(fp)
        if cd > 0 and last_ts is not None and (ts - last_ts) < cd:
            return {"ok": False, "skipped": True, "reason": "cooldown", "status": None, "error": ""}
        # 占位更新避免并发重复发送；失败时回滚
        prev_ts = _BARK_LAST_SENT.get(fp)
        if cd > 0:
            _BARK_LAST_SENT[fp] = ts

    payload = build_bark_payload(key, title, body, group=resolved_group, level=resolved_level)
    raw_body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=raw_body,
        method="POST",
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "portfolio-monitor-watchdog/1.0",
        },
    )

    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            status = getattr(r, "status", 200)
            resp_bytes = r.read()
        resp_text = resp_bytes.decode("utf-8", errors="replace")[:300]
        if not (200 <= int(status) < 300):
            raise RuntimeError(f"HTTP {status}: {_redact_secret(resp_text, key)}")
        try:
            resp_json = json.loads(resp_text)
        except Exception:
            resp_json = None
        if isinstance(resp_json, dict) and "code" in resp_json:
            code = resp_json.get("code")
            if isinstance(code, (int, float)) and int(code) != 200:
                msg = _redact_secret(resp_json.get("message", resp_text), key)
                raise RuntimeError(f"Bark API error code={int(code)}: {msg}")
        return {"ok": True, "skipped": False, "reason": "sent", "status": int(status), "error": ""}
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read().decode("utf-8", errors="replace")[:200]
        except Exception:
            err_body = ""
        detail = _redact_secret(f"HTTPError {exc.code}: {err_body or exc.reason}", key)
        with _BARK_LOCK:
            if cd > 0 and _BARK_LAST_SENT.get(fp) == ts:
                if prev_ts is None:
                    _BARK_LAST_SENT.pop(fp, None)
                else:
                    _BARK_LAST_SENT[fp] = prev_ts
        print(f"[alert_watchdog] bark_failed: {detail}", file=sys.stderr, flush=True)
        return {"ok": False, "skipped": False, "reason": "error", "status": exc.code, "error": detail}
    except Exception as exc:
        detail = _redact_secret(f"{type(exc).__name__}: {exc}", key)
        with _BARK_LOCK:
            if cd > 0 and _BARK_LAST_SENT.get(fp) == ts:
                if prev_ts is None:
                    _BARK_LAST_SENT.pop(fp, None)
                else:
                    _BARK_LAST_SENT[fp] = prev_ts
        print(f"[alert_watchdog] bark_failed: {detail}", file=sys.stderr, flush=True)
        return {"ok": False, "skipped": False, "reason": "error", "status": None, "error": detail}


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


def run_check(
    base_url,
    webhook_url="",
    webhook_type="feishu",
    cooldown_sec=3600,
    dry_run=False,
    state_path=STATE_PATH,
    bark_server_url=None,
    bark_device_key=None,
    bark_cooldown_sec=None,
    bark_group=DEFAULT_BARK_GROUP,
):
    base = base_url.rstrip("/")
    probes = {}
    for key, ep in (("healthz", "/healthz"), ("dq", "/dq-healthz"), ("ops", "/ops-healthz")):
        try:
            st, data = _fetch_json(base + ep)
            probes[key] = data if st == 200 else None
        except Exception:
            probes[key] = None

    raw_bark_key = (os.environ.get("BARK_DEVICE_KEY", "") if bark_device_key is None else bark_device_key).strip()
    effective_bark_key = "" if _is_placeholder_secret(raw_bark_key) else raw_bark_key
    effective_bark_server = (
        os.environ.get("BARK_SERVER_URL", DEFAULT_BARK_SERVER_URL)
        if bark_server_url is None
        else bark_server_url
    ).strip() or DEFAULT_BARK_SERVER_URL
    if bark_cooldown_sec is None:
        effective_bark_cooldown = _parse_int_env("BARK_ALERT_COOLDOWN_SEC", DEFAULT_BARK_COOLDOWN_SEC)
    else:
        effective_bark_cooldown = max(0, int(bark_cooldown_sec))

    issues = evaluate_probes(probes["healthz"], probes["dq"], probes["ops"])
    fp_keys = sorted((x.get("severity", ""), x.get("code", "")) for x in issues)
    fp = hashlib.sha256(json.dumps(fp_keys, ensure_ascii=False).encode("utf-8")).hexdigest()[:16] if issues else ""
    now = time.time()
    prev = read_json(state_path) or {}
    ts_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    sent = False
    bark_sent = False
    bark_in_cooldown = False
    bark_error = ""

    if issues:
        same_fp = (prev.get("fingerprint") == fp)
        in_cooldown = same_fp and ((now - float(prev.get("last_sent_ts") or 0)) < cooldown_sec)
        bark_same_fp = (prev.get("bark_fingerprint") == fp)
        bark_in_cooldown = bark_same_fp and ((now - float(prev.get("bark_last_sent_ts") or 0)) < effective_bark_cooldown)

        title = f"[Portfolio-Monitor 告警] 发现 {len(issues)} 项异常 ({ts_str})"
        lines = [f"- [{x['severity']}] {x['code']}: {x['message']}" for x in issues]
        webhook_error = ""

        next_state = {
            "fingerprint": prev.get("fingerprint", ""),
            "last_sent_ts": prev.get("last_sent_ts", 0),
            "issue_count": len(issues),
            "bark_fingerprint": prev.get("bark_fingerprint", ""),
            "bark_last_sent_ts": prev.get("bark_last_sent_ts", 0),
        }
        state_dirty = False

        if webhook_url and not dry_run and not in_cooldown:
            try:
                send_webhook(webhook_url, webhook_type, title, lines)
                sent = True
                next_state["fingerprint"] = fp
                next_state["last_sent_ts"] = now
                state_dirty = True
            except Exception as exc:
                webhook_error = _redact_secret(f"{type(exc).__name__}: {exc}", webhook_url)
                print(f"[alert_watchdog] webhook_failed: {webhook_error}", file=sys.stderr, flush=True)
        elif not in_cooldown and not dry_run:
            next_state["fingerprint"] = fp
            next_state["last_sent_ts"] = now
            state_dirty = True

        if effective_bark_key and not dry_run and not bark_in_cooldown:
            bark_res = send_bark_alert(
                title=title,
                body="\n".join(lines),
                severity=_highest_severity(issues),
                group=bark_group,
                fingerprint=fp,
                cooldown_sec=effective_bark_cooldown,
                server_url=effective_bark_server,
                device_key=effective_bark_key,
                now_ts=now,
            )
            if bark_res["ok"]:
                bark_sent = True
                next_state["bark_fingerprint"] = fp
                next_state["bark_last_sent_ts"] = now
                state_dirty = True
            elif bark_res.get("reason") == "cooldown":
                bark_in_cooldown = True
            else:
                bark_error = bark_res.get("error", "")

        if state_dirty and not dry_run:
            atomic_write_json(state_path, next_state)

        return {
            "ok": False,
            "issues": issues,
            "sent": sent,
            "in_cooldown": in_cooldown,
            "webhook_error": webhook_error,
            "bark_sent": bark_sent,
            "bark_in_cooldown": bark_in_cooldown,
            "bark_error": bark_error,
        }

    # 从异常恢复时发送一次恢复通知
    if prev.get("fingerprint") or prev.get("bark_fingerprint"):
        title = f"[Portfolio-Monitor 恢复] 全部健康探针已恢复正常 ({ts_str})"
        lines = ["- /healthz、/dq-healthz、/ops-healthz 均正常"]
        if webhook_url and not dry_run:
            try:
                send_webhook(webhook_url, webhook_type, title, lines)
                sent = True
            except Exception as exc:
                rec_err = _redact_secret(f"{type(exc).__name__}: {exc}", webhook_url)
                print(f"[alert_watchdog] recovery_webhook_failed: {rec_err}", file=sys.stderr, flush=True)
        if effective_bark_key and not dry_run:
            bark_res = send_bark_alert(
                title=title,
                body="\n".join(lines),
                severity="info",
                group=bark_group,
                fingerprint=f"recovery:{prev.get('bark_fingerprint') or prev.get('fingerprint')}",
                cooldown_sec=0,
                server_url=effective_bark_server,
                device_key=effective_bark_key,
                now_ts=now,
            )
            if bark_res["ok"]:
                bark_sent = True
            else:
                bark_error = bark_res.get("error", "")
        if not dry_run:
            atomic_write_json(
                state_path,
                {
                    "fingerprint": "",
                    "last_sent_ts": now,
                    "issue_count": 0,
                    "bark_fingerprint": "",
                    "bark_last_sent_ts": now,
                },
            )
    return {
        "ok": True,
        "issues": [],
        "sent": sent,
        "in_cooldown": False,
        "bark_sent": bark_sent,
        "bark_in_cooldown": False,
        "bark_error": bark_error,
    }


def main():
    ap = argparse.ArgumentParser(description="Portfolio Monitor 主动健康巡检与多通道告警")
    ap.add_argument("--base-url", default=os.environ.get("PM_BASE_URL", "http://127.0.0.1:3000"))
    ap.add_argument("--webhook-url", default=os.environ.get("ALERT_WEBHOOK_URL", ""))
    ap.add_argument("--webhook-type", default=os.environ.get("ALERT_WEBHOOK_TYPE", "feishu"))
    ap.add_argument("--cooldown", type=int, default=_parse_int_env("ALERT_COOLDOWN_SEC", 3600))
    ap.add_argument("--bark-server-url", default=None)
    ap.add_argument("--bark-device-key", default=None)
    ap.add_argument("--bark-cooldown", type=int, default=None)
    ap.add_argument("--bark-group", default=DEFAULT_BARK_GROUP)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    res = run_check(
        base_url=args.base_url,
        webhook_url=args.webhook_url,
        webhook_type=args.webhook_type,
        cooldown_sec=args.cooldown,
        dry_run=args.dry_run,
        bark_server_url=args.bark_server_url,
        bark_device_key=args.bark_device_key,
        bark_cooldown_sec=args.bark_cooldown,
        bark_group=args.bark_group,
    )
    print(json.dumps(res, ensure_ascii=False))
    return 0 if res["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
