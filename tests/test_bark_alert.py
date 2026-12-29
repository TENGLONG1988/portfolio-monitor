#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unit tests for Bark iOS push notifications in scripts/alert_watchdog.py (mocked HTTP only)."""
import io
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import alert_watchdog


class _FakeHTTPResponse:
    def __init__(self, status=200, body=b'{"code":200,"message":"success"}'):
        self.status = status
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class TestBarkAlert(unittest.TestCase):
    def setUp(self):
        alert_watchdog.reset_bark_cooldown_cache()

    def test_disabled_when_device_key_unset(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with mock.patch("urllib.request.urlopen") as mock_open:
                res = alert_watchdog.send_bark_alert("Title", "Body")
        self.assertFalse(res["ok"])
        self.assertTrue(res["skipped"])
        self.assertEqual(res["reason"], "disabled")
        mock_open.assert_not_called()

    def test_severity_to_level_mapping(self):
        self.assertEqual(alert_watchdog.bark_level_for_severity("P0"), "critical")
        self.assertEqual(alert_watchdog.bark_level_for_severity("critical"), "critical")
        self.assertEqual(alert_watchdog.bark_level_for_severity("FATAL"), "critical")
        self.assertEqual(alert_watchdog.bark_level_for_severity("P1"), "timeSensitive")
        self.assertEqual(alert_watchdog.bark_level_for_severity("warn"), "timeSensitive")
        self.assertEqual(alert_watchdog.bark_level_for_severity("error"), "timeSensitive")
        self.assertEqual(alert_watchdog.bark_level_for_severity("info"), "active")
        self.assertEqual(alert_watchdog.bark_level_for_severity("recovery"), "active")
        self.assertEqual(alert_watchdog.bark_level_for_severity("P2"), "active")

    def test_payload_format_and_endpoint(self):
        captured = {}

        def fake_urlopen(req, timeout=10):
            captured["url"] = req.full_url
            captured["method"] = req.get_method()
            captured["content_type"] = req.get_header("Content-type")
            captured["body"] = json.loads(req.data.decode("utf-8"))
            captured["timeout"] = timeout
            return _FakeHTTPResponse()

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            res = alert_watchdog.send_bark_alert(
                "Test Title",
                "Test Body",
                severity="P0",
                group="custom-group",
                server_url="https://bark.example.com///",
                device_key="dummy-bark-unit-test-key",
                timeout=7,
            )

        self.assertTrue(res["ok"])
        self.assertEqual(captured["url"], "https://bark.example.com/push")
        self.assertEqual(captured["method"], "POST")
        self.assertIn("application/json", captured["content_type"])
        self.assertEqual(captured["timeout"], 7)
        self.assertEqual(
            captured["body"],
            {
                "device_key": "dummy-bark-unit-test-key",
                "title": "Test Title",
                "body": "Test Body",
                "group": "custom-group",
                "level": "critical",
            },
        )

    def test_default_server_and_group(self):
        captured = {}

        def fake_urlopen(req, timeout=10):
            captured["url"] = req.full_url
            captured["body"] = json.loads(req.data.decode("utf-8"))
            return _FakeHTTPResponse()

        with mock.patch.dict(os.environ, {"BARK_DEVICE_KEY": "dummy-bark-unit-test-key"}, clear=True):
            with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
                res = alert_watchdog.send_bark_alert("Alert", "Details", severity="P1")

        self.assertTrue(res["ok"])
        self.assertEqual(captured["url"], "https://api.day.app/push")
        self.assertEqual(captured["body"]["group"], "portfolio-monitor")
        self.assertEqual(captured["body"]["level"], "timeSensitive")

    def test_cooldown_deduplication_and_expiry(self):
        calls = []

        def fake_urlopen(req, timeout=10):
            calls.append(req.full_url)
            return _FakeHTTPResponse()

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            r1 = alert_watchdog.send_bark_alert(
                "Same Alert", "Body", device_key="dummy-bark-unit-test-key",
                fingerprint="fp-1", cooldown_sec=3600, now_ts=1000.0,
            )
            r2 = alert_watchdog.send_bark_alert(
                "Same Alert", "Body", device_key="dummy-bark-unit-test-key",
                fingerprint="fp-1", cooldown_sec=3600, now_ts=1500.0,
            )
            r3 = alert_watchdog.send_bark_alert(
                "Different Alert", "Body", device_key="dummy-bark-unit-test-key",
                fingerprint="fp-2", cooldown_sec=3600, now_ts=1500.0,
            )
            r4 = alert_watchdog.send_bark_alert(
                "Same Alert", "Body", device_key="dummy-bark-unit-test-key",
                fingerprint="fp-1", cooldown_sec=3600, now_ts=4600.0,
            )

        self.assertTrue(r1["ok"])
        self.assertFalse(r2["ok"])
        self.assertTrue(r2["skipped"])
        self.assertEqual(r2["reason"], "cooldown")
        self.assertTrue(r3["ok"])
        self.assertTrue(r4["ok"])
        self.assertEqual(len(calls), 3)

    def test_thread_safe_cooldown(self):
        call_count = 0
        lock = threading.Lock()

        def fake_urlopen(req, timeout=10):
            nonlocal call_count
            with lock:
                call_count += 1
            return _FakeHTTPResponse()

        results = []

        def worker():
            res = alert_watchdog.send_bark_alert(
                "Concurrent Alert", "Body", device_key="dummy-bark-unit-test-key",
                fingerprint="fp-concurrent", cooldown_sec=3600, now_ts=2000.0,
            )
            results.append(res)

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            threads = [threading.Thread(target=worker) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

        self.assertEqual(call_count, 1)
        self.assertEqual(sum(1 for r in results if r["ok"]), 1)
        self.assertEqual(sum(1 for r in results if r.get("reason") == "cooldown"), 7)

    def test_key_redaction_and_graceful_http_error(self):
        fake_key = "SUPER_SECRET_PLACEHOLDER_KEY_123"
        err_stream = io.StringIO()
        http_err = urllib.error.HTTPError(
            url="https://api.day.app/push",
            code=500,
            msg="Internal Server Error",
            hdrs=None,
            fp=io.BytesIO(f"bad key: {fake_key}".encode("utf-8")),
        )

        with mock.patch("urllib.request.urlopen", side_effect=http_err):
            with mock.patch("sys.stderr", err_stream):
                res = alert_watchdog.send_bark_alert(
                    "Title", "Body", device_key=fake_key, fingerprint="fp-err", cooldown_sec=60,
                )

        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "error")
        self.assertEqual(res["status"], 500)
        self.assertNotIn(fake_key, res["error"])
        self.assertIn("***", res["error"])
        self.assertNotIn(fake_key, err_stream.getvalue())

    def test_graceful_timeout_and_url_error(self):
        fake_key = "PLACEHOLDER_KEY_TIMEOUT_456"
        err_stream = io.StringIO()
        with mock.patch("urllib.request.urlopen", side_effect=TimeoutError(f"timed out with {fake_key}")):
            with mock.patch("sys.stderr", err_stream):
                res = alert_watchdog.send_bark_alert(
                    "Title", "Body", device_key=fake_key, fingerprint="fp-timeout", cooldown_sec=60,
                )

        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "error")
        self.assertNotIn(fake_key, res["error"])
        self.assertNotIn(fake_key, err_stream.getvalue())

    def test_run_check_wires_bark_alongside_webhook(self):
        with tempfile.TemporaryDirectory() as td:
            state_file = os.path.join(td, "state.json")
            webhook_calls = []
            bark_calls = []

            def fake_fetch(url, timeout=15):
                if url.endswith("/healthz"):
                    return 200, {"ok": False}
                return 200, {"ok": True, "stale_alert": False, "items": []}

            def fake_webhook(url, wt, title, lines, timeout=10):
                webhook_calls.append((url, wt, title))
                return 200, "ok"

            def fake_urlopen(req, timeout=10):
                bark_calls.append(json.loads(req.data.decode("utf-8")))
                return _FakeHTTPResponse()

            with mock.patch.object(alert_watchdog, "_fetch_json", side_effect=fake_fetch):
                with mock.patch.object(alert_watchdog, "send_webhook", side_effect=fake_webhook):
                    with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
                        r1 = alert_watchdog.run_check(
                            "http://127.0.0.1:3000",
                            webhook_url="https://hooks.example.com/test",
                            webhook_type="feishu",
                            cooldown_sec=3600,
                            state_path=state_file,
                            bark_server_url="https://api.day.app",
                            bark_device_key="dummy-bark-unit-test-key",
                            bark_cooldown_sec=3600,
                        )
                        r2 = alert_watchdog.run_check(
                            "http://127.0.0.1:3000",
                            webhook_url="https://hooks.example.com/test",
                            webhook_type="feishu",
                            cooldown_sec=3600,
                            state_path=state_file,
                            bark_server_url="https://api.day.app",
                            bark_device_key="dummy-bark-unit-test-key",
                            bark_cooldown_sec=3600,
                        )

            self.assertFalse(r1["ok"])
            self.assertTrue(r1["sent"])
            self.assertTrue(r1["bark_sent"])
            self.assertFalse(r1["bark_in_cooldown"])
            self.assertFalse(r2["ok"])
            self.assertFalse(r2["sent"])
            self.assertTrue(r2["in_cooldown"])
            self.assertFalse(r2["bark_sent"])
            self.assertTrue(r2["bark_in_cooldown"])
            self.assertEqual(len(webhook_calls), 1)
            self.assertEqual(len(bark_calls), 1)
            self.assertEqual(bark_calls[0]["level"], "critical")
            self.assertEqual(bark_calls[0]["group"], "portfolio-monitor")

    def test_run_check_webhook_unaffected_when_bark_fails(self):
        with tempfile.TemporaryDirectory() as td:
            state_file = os.path.join(td, "state.json")

            def fake_fetch(url, timeout=15):
                if url.endswith("/healthz"):
                    return 200, {"ok": False}
                return 200, {"ok": True, "stale_alert": False, "items": []}

            with mock.patch.object(alert_watchdog, "_fetch_json", side_effect=fake_fetch):
                with mock.patch.object(alert_watchdog, "send_webhook", return_value=(200, "ok")):
                    with mock.patch("urllib.request.urlopen", side_effect=urllib.error.URLError("network down")):
                        with mock.patch("sys.stderr", io.StringIO()):
                            res = alert_watchdog.run_check(
                                "http://127.0.0.1:3000",
                                webhook_url="https://hooks.example.com/test",
                                state_path=state_file,
                                bark_device_key="dummy-bark-unit-test-key",
                            )

            self.assertFalse(res["ok"])
            self.assertTrue(res["sent"])
            self.assertFalse(res["bark_sent"])
            self.assertTrue(res["bark_error"])


if __name__ == "__main__":
    unittest.main()
