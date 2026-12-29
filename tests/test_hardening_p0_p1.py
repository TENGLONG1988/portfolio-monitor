#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Regression tests for P0/P1 full-codebase audit fixes."""
import io
import math
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import cache_io
import futures_engine as fe
from scripts import alert_watchdog as aw
from scripts import scheduler


class TestFuturesOHLCValidation(unittest.TestCase):
    def test_rejects_non_finite_and_non_positive_close(self):
        raw = (
            'var _x=['
            '{"d":"2026-01-02","o":"5000","h":"5050","l":"4950","c":"NaN","v":"100","p":"50"},'
            '{"d":"2026-01-03","o":"5000","h":"5050","l":"4950","c":"Infinity","v":"100","p":"50"},'
            '{"d":"2026-01-04","o":"5000","h":"5050","l":"4950","c":"0","v":"100","p":"50"},'
            '{"d":"2026-01-05","o":"5000","h":"5050","l":"4950","c":"-10","v":"100","p":"50"},'
            '{"d":"2026-01-06","o":"0","h":"NaN","l":"0","c":"5020","v":"NaN","p":"Infinity"}'
            '];'
        )
        parsed = fe.parse_contract_rows(raw)
        self.assertEqual(list(parsed.keys()), ["2026-01-06"])
        bar = parsed["2026-01-06"]
        self.assertEqual(bar["c"], 5020.0)
        self.assertEqual(bar["o"], 5020.0)
        self.assertEqual(bar["h"], 5020.0)
        self.assertEqual(bar["l"], 5020.0)
        self.assertEqual(bar["v"], 0.0)
        self.assertEqual(bar["p"], 0.0)
        self.assertTrue(all(math.isfinite(bar[k]) for k in ("o", "h", "l", "c", "v", "p")))


class TestEnvIntParsing(unittest.TestCase):
    def test_parse_int_env_empty_and_invalid_and_minimum(self):
        with mock.patch.dict(os.environ, {"PM_TEST_INT": ""}, clear=False):
            self.assertEqual(cache_io.parse_int_env("PM_TEST_INT", 3600), 3600)
        with mock.patch.dict(os.environ, {"PM_TEST_INT": "   "}, clear=False):
            self.assertEqual(cache_io.parse_int_env("PM_TEST_INT", 3600), 3600)
        with mock.patch.dict(os.environ, {"PM_TEST_INT": "abc"}, clear=False):
            self.assertEqual(cache_io.parse_int_env("PM_TEST_INT", 3600), 3600)
        with mock.patch.dict(os.environ, {"PM_TEST_INT": "5"}, clear=False):
            self.assertEqual(cache_io.parse_int_env("PM_TEST_INT", 30, minimum=1), 5)
            self.assertEqual(cache_io.parse_int_env("PM_TEST_INT", 600, minimum=60), 60)

    def test_alert_watchdog_main_handles_empty_cooldown_env(self):
        with mock.patch.dict(os.environ, {"ALERT_COOLDOWN_SEC": ""}, clear=False):
            with mock.patch.object(sys, "argv", ["alert_watchdog.py", "--dry-run"]):
                with mock.patch.object(aw, "run_check", return_value={"ok": True}) as m_run:
                    with mock.patch("sys.stdout", new_callable=io.StringIO):
                        rc = aw.main()
        self.assertEqual(rc, 0)
        self.assertEqual(m_run.call_args.kwargs["cooldown_sec"], 3600)


class TestAlertWatchdogHardening(unittest.TestCase):
    def setUp(self):
        aw.reset_bark_cooldown_cache()

    def test_bark_placeholder_keys_treated_as_disabled(self):
        for placeholder in ("", "   ", "<YOUR_BARK_KEY>", "<replace-me>", "YOUR_BARK_KEY", "change_me"):
            with mock.patch("urllib.request.urlopen") as m_open:
                res = aw.send_bark_alert("title", "body", device_key=placeholder)
            self.assertFalse(res["ok"])
            self.assertTrue(res["skipped"])
            self.assertEqual(res["reason"], "disabled")
            m_open.assert_not_called()

    def test_webhook_url_redacted_in_error_output_and_logs(self):
        secret_url = "https://open.feishu.cn/open-apis/bot/v2/hook/SUPER_SECRET_TOKEN_XYZ"
        with tempfile.TemporaryDirectory() as td:
            state_path = os.path.join(td, "state.json")
            stderr_buf = io.StringIO()
            with mock.patch.object(aw, "_fetch_json", side_effect=OSError("down")):
                with mock.patch.object(aw, "send_webhook", side_effect=RuntimeError(f"POST {secret_url} failed")):
                    with mock.patch("sys.stderr", stderr_buf):
                        res = aw.run_check(
                            base_url="http://127.0.0.1:3000",
                            webhook_url=secret_url,
                            state_path=state_path,
                            bark_device_key="<YOUR_BARK_KEY>",
                        )
            self.assertFalse(res["ok"])
            self.assertNotIn(secret_url, res["webhook_error"])
            self.assertIn("***", res["webhook_error"])
            self.assertNotIn(secret_url, stderr_buf.getvalue())
            self.assertIn("***", stderr_buf.getvalue())

    def test_recovery_webhook_url_redacted_in_logs(self):
        secret_url = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=SECRET_WECOM_KEY"
        with tempfile.TemporaryDirectory() as td:
            state_path = os.path.join(td, "state.json")
            cache_io.atomic_write_json(state_path, {"fingerprint": "abc123", "last_sent_ts": 1})
            ok_probes = [
                (200, {"ok": True, "sample_snapshot": False, "circuit_breakers": {}}),
                (200, {"ok": True, "stale_alert": False, "stale_alerts": []}),
                (200, {"ok": True, "items": []}),
            ]
            stderr_buf = io.StringIO()
            with mock.patch.object(aw, "_fetch_json", side_effect=ok_probes):
                with mock.patch.object(aw, "send_webhook", side_effect=RuntimeError(f"failed url={secret_url}")):
                    with mock.patch("sys.stderr", stderr_buf):
                        res = aw.run_check(
                            base_url="http://127.0.0.1:3000",
                            webhook_url=secret_url,
                            state_path=state_path,
                        )
            self.assertTrue(res["ok"])
            self.assertNotIn(secret_url, stderr_buf.getvalue())
            self.assertIn("***", stderr_buf.getvalue())


class TestSchedulerHardening(unittest.TestCase):
    def test_now_cn_is_utc_plus_8(self):
        now = scheduler._now_cn()
        self.assertIsNotNone(now.tzinfo)
        self.assertEqual(now.utcoffset().total_seconds(), 8 * 3600)

    def test_daily_ops_succeeded_requires_iv_and_dividend_ok(self):
        self.assertTrue(scheduler._daily_ops_succeeded({"iv": 0, "dividend": 0, "backup": 0}))
        self.assertTrue(scheduler._daily_ops_succeeded({"iv": 0, "dividend": 0, "backup": 1}))
        self.assertFalse(scheduler._daily_ops_succeeded({"iv": 1, "dividend": 0, "backup": 0}))
        self.assertFalse(scheduler._daily_ops_succeeded({"iv": 0, "dividend": 124, "backup": 0}))
        self.assertFalse(scheduler._daily_ops_succeeded(None))

    def test_run_daily_ops_handles_empty_timeout_env(self):
        seen = {}

        def fake_run(cmd, timeout=300):
            if "dividend_data" in " ".join(cmd):
                seen["div_timeout"] = timeout
            return 0

        with mock.patch.dict(os.environ, {"DIVIDEND_REFRESH_TIMEOUT_SEC": ""}, clear=False):
            res = scheduler._run_daily_ops(run_fn=fake_run)
        self.assertEqual(seen["div_timeout"], 1800)
        self.assertTrue(scheduler._daily_ops_succeeded(res))


if __name__ == "__main__":
    unittest.main()
