#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""零第三方依赖的生产定时运维调度器（供 Docker sidecar 或独立守护进程运行）。

调度策略：
- 每 WATCHDOG_INTERVAL_SEC 秒（默认 600 秒）运行一次主动健康巡检与 Webhook 告警；
- 每日盘后（默认 UTC+8 16:30）执行一次 IV 信号更新 + 股息率全量联网重建 + 原子数据备份；
- 每周六执行一次 ST 历史时间线更新（dividend_st_events.json）。
"""
import datetime
import os
import signal
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from cache_io import parse_int_env

try:
    from zoneinfo import ZoneInfo
    _CN_TZ = ZoneInfo("Asia/Shanghai")
except Exception:
    _CN_TZ = datetime.timezone(datetime.timedelta(hours=8))

_STOP = False


def _now_cn():
    """返回 Asia/Shanghai 当前时间（避免 UTC 容器把 16:30 误算为北京时间 00:30）。"""
    return datetime.datetime.now(tz=_CN_TZ)


def _daily_ops_succeeded(results):
    """仅当关键日更任务（IV 信号与股息率重建）均成功时才标记当日已完成，失败允许下周期重试。"""
    if not isinstance(results, dict):
        return False
    return results.get("iv") == 0 and results.get("dividend") == 0

DIVIDEND_REFRESH_CMD = [
    sys.executable,
    "-c",
    "import dividend_data as dd; dd.rebuild_all(use_raw=False)",
]


def _run_daily_ops(run_fn=None, div_timeout=None):
    """执行每日盘后批处理：IV 信号更新 -> 股息率全量联网重建 -> 原子备份；失败立即告警。"""
    if run_fn is None:
        run_fn = _run
    if div_timeout is None:
        div_timeout = parse_int_env("DIVIDEND_REFRESH_TIMEOUT_SEC", 1800, minimum=60)
    results = {}
    results["iv"] = run_fn([sys.executable, "scripts/update_iv_signals.py"], timeout=600)
    results["dividend"] = run_fn(DIVIDEND_REFRESH_CMD, timeout=div_timeout)
    if results["dividend"] != 0:
        print(
            f"[scheduler] ALERT: dividend refresh failed rc={results['dividend']} timeout={div_timeout}s",
            flush=True,
        )
        run_fn([sys.executable, "scripts/alert_watchdog.py"], timeout=120)
    results["backup"] = run_fn([sys.executable, "scripts/backup_data.py"])
    return results


def _handle_stop(signum, _frame):
    global _STOP
    _STOP = True
    print(f"[scheduler] received signal={signum}, stopping cleanly", flush=True)


def _run(cmd, timeout=300):
    name = cmd[1] if len(cmd) > 1 else cmd[0]
    print(f"[scheduler] exec: {' '.join(cmd)} (timeout={timeout}s)", flush=True)
    try:
        p = subprocess.run(cmd, cwd=ROOT, timeout=timeout)
        print(f"[scheduler] rc={p.returncode} cmd={name}", flush=True)
        return p.returncode
    except subprocess.TimeoutExpired:
        print(f"[scheduler] timeout after {timeout}s cmd={name}", flush=True)
        return 124
    except Exception as exc:
        print(f"[scheduler] error={type(exc).__name__}: {exc} cmd={name}", flush=True)
        return 1


def main():
    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    interval = parse_int_env("WATCHDOG_INTERVAL_SEC", 600, minimum=60)
    daily_hour = min(23, parse_int_env("DAILY_OPS_HOUR", 16, minimum=0))
    daily_min = min(59, parse_int_env("DAILY_OPS_MINUTE", 30, minimum=0))
    last_daily_date = ""
    last_st_week = ""

    print(
        f"[scheduler] started watchdog_interval={interval}s daily_ops={daily_hour:02d}:{daily_min:02d}",
        flush=True,
    )
    # 启动后等待主服务就绪
    time.sleep(10)

    while not _STOP:
        now = _now_cn()
        today = now.strftime("%Y-%m-%d")
        week_id = now.strftime("%Y-W%W")

        # 1. 定时健康巡检 + 告警
        _run([sys.executable, "scripts/alert_watchdog.py"], timeout=120)

        # 2. 每日盘后：更新 IV 信号 + 股息率全量联网重建 + 原子备份
        if (now.hour, now.minute) >= (daily_hour, daily_min) and last_daily_date != today:
            daily_res = _run_daily_ops()
            if _daily_ops_succeeded(daily_res):
                last_daily_date = today
            else:
                print(
                    f"[scheduler] daily_ops incomplete ({daily_res}); will retry next cycle",
                    flush=True,
                )

        # 3. 每周六刷新 ST 历史时间线
        if now.weekday() == 5 and last_st_week != week_id:
            _run([sys.executable, "scripts/update_st_events.py"], timeout=600)
            last_st_week = week_id

        for _ in range(interval):
            if _STOP:
                break
            time.sleep(1)

    print("[scheduler] exited cleanly", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
