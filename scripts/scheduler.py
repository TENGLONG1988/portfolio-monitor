#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""零第三方依赖的生产定时运维调度器（供 Docker sidecar 或独立守护进程运行）。

调度策略：
- 每 WATCHDOG_INTERVAL_SEC 秒（默认 600 秒）运行一次主动健康巡检与 Webhook 告警；
- 每日盘后（默认 UTC+8 16:30）执行一次 IV 信号更新 + 原子数据备份；
- 每周六执行一次 ST 历史时间线更新（dividend_st_events.json）。
"""
import datetime
import os
import signal
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_STOP = False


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

    interval = max(60, int(os.environ.get("WATCHDOG_INTERVAL_SEC", "600")))
    daily_hour = int(os.environ.get("DAILY_OPS_HOUR", "16"))
    daily_min = int(os.environ.get("DAILY_OPS_MINUTE", "30"))
    last_daily_date = ""
    last_st_week = ""

    print(
        f"[scheduler] started watchdog_interval={interval}s daily_ops={daily_hour:02d}:{daily_min:02d}",
        flush=True,
    )
    # 启动后等待主服务就绪
    time.sleep(10)

    while not _STOP:
        now = datetime.datetime.now()
        today = now.strftime("%Y-%m-%d")
        week_id = now.strftime("%Y-W%W")

        # 1. 定时健康巡检 + 告警
        _run([sys.executable, "scripts/alert_watchdog.py"], timeout=120)

        # 2. 每日盘后：更新 IV 信号 + 原子备份
        if (now.hour, now.minute) >= (daily_hour, daily_min) and last_daily_date != today:
            _run([sys.executable, "scripts/update_iv_signals.py"], timeout=600)
            _run([sys.executable, "scripts/backup_data.py"])
            last_daily_date = today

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
