#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Regression tests for un-audited quant-core, ops, and server hardening fixes."""
import datetime
import io
import json
import os
import unittest
from unittest import mock

import ops_center
import permanent_core

# server.py loads snapshot.json at import time; allow sample fallback in clean CI checkout
os.environ.setdefault("PORTFOLIO_ALLOW_SAMPLE_SNAPSHOT", "1")
import server


class _FakeWFile(io.BytesIO):
    pass


def _invoke_get(path, headers=None):
    handler = object.__new__(server.Handler)
    handler.path = path
    handler.headers = headers or {}
    handler.wfile = _FakeWFile()
    handler.request_version = "HTTP/1.1"
    sent = {}

    def _capture_send(code, ctype, body, pre_gz=None, etag=None, extra_headers=None):
        sent["code"] = code
        sent["ctype"] = ctype
        sent["body"] = body
        sent["extra_headers"] = extra_headers

    handler._send = _capture_send
    handler.do_GET()
    return sent


class TestChinaTimezoneDates(unittest.TestCase):
    def test_ops_center_today_cn_uses_utc_plus_8(self):
        # 2026-12-29 17:00 UTC == 2026-12-30 01:00 Asia/Shanghai
        fake_now_cn = datetime.datetime(2026, 12, 30, 1, 0, 0, tzinfo=ops_center._CN_TZ)
        with mock.patch("ops_center.datetime") as mock_dt:
            mock_dt.timezone = datetime.timezone
            mock_dt.timedelta = datetime.timedelta
            mock_dt.date = datetime.date
            mock_dt.datetime.now.return_value = fake_now_cn
            self.assertEqual(ops_center.today_cn(), datetime.date(2026, 12, 30))
            self.assertEqual(ops_center._today_str(), "2026-12-30")

    def test_ops_center_eval_roll_futures_uses_today_cn_fallback(self):
        rf = {
            "order": ("IC",),
            "end": "2026-12-29",
            "hi": 0.60,
            "early_days": 3,
            "slope_thresh": 0.0,
            "lines": {
                "IC": {
                    "ev": [],
                    "liquidated": False,
                    "latest": {
                        "date": "2026-12-29",
                        "holding": "IC2701",
                        "expiry": "2027-01-02",
                        "days_left": 4,
                        "near": "IC2701",
                        "far": "IC2703",
                        "target": "IC2703",
                        "target_side": "far",
                    },
                }
            },
        }
        with mock.patch("ops_center.today_cn", return_value=datetime.date(2026, 12, 30)):
            items, _ = ops_center._eval_roll_futures(rf, today=None)
        # On 2026-12-29 (UTC) days_left=4 > early_days=3; on 2026-12-30 (UTC+8) days_left=3 <= 3 -> action
        self.assertTrue(any(x.get("level") == "action" for x in items), msg=repr(items))

    def test_permanent_core_today_cn_uses_utc_plus_8(self):
        # 2026-12-31 18:00 UTC == 2027-01-01 02:00 Asia/Shanghai (year rollover boundary)
        fake_now_cn = datetime.datetime(2027, 1, 1, 2, 0, 0, tzinfo=permanent_core._CN_TZ)
        with mock.patch("permanent_core.datetime") as mock_dt:
            mock_dt.timezone = datetime.timezone
            mock_dt.timedelta = datetime.timedelta
            mock_dt.date = datetime.date
            mock_dt.datetime.now.return_value = fake_now_cn
            self.assertEqual(permanent_core.today_cn(), datetime.date(2027, 1, 1))
            self.assertEqual(permanent_core.today_cn().year, 2027)


class TestHealthzDisclosure(unittest.TestCase):
    def test_healthz_unauthenticated_redacts_internal_errors_when_auth_enabled(self):
        with mock.patch.dict(os.environ, {"PM_AUTH_TOKEN": "secret-token", "PM_BASIC_AUTH": ""}, clear=False):
            with mock.patch("server.ops_errors_status", return_value={"div": {"error": "/secret/path boom", "ts": 1.0}}):
                res = _invoke_get("/healthz", headers={})
        self.assertEqual(res["code"], 200)
        data = json.loads(res["body"].decode("utf-8"))
        self.assertTrue(data["ok"])
        self.assertIn("as_of", data)
        self.assertNotIn("ops_errors", data)
        self.assertNotIn("page_cache", data)
        self.assertNotIn("circuit_breakers", data)

    def test_healthz_authenticated_preserves_full_diagnostics(self):
        with mock.patch.dict(os.environ, {"PM_AUTH_TOKEN": "secret-token", "PM_BASIC_AUTH": ""}, clear=False):
            with mock.patch("server.ops_errors_status", return_value={"div": {"error": "sample", "ts": 1.0}}):
                res = _invoke_get("/healthz", headers={"Authorization": "Bearer secret-token"})
        self.assertEqual(res["code"], 200)
        data = json.loads(res["body"].decode("utf-8"))
        self.assertTrue(data["ok"])
        self.assertIn("ops_errors", data)
        self.assertIn("page_cache", data)
        self.assertIn("circuit_breakers", data)

    def test_healthz_no_auth_configured_preserves_full_diagnostics(self):
        with mock.patch.dict(os.environ, {"PM_AUTH_TOKEN": "", "PM_BASIC_AUTH": ""}, clear=False):
            res = _invoke_get("/healthz", headers={})
        self.assertEqual(res["code"], 200)
        data = json.loads(res["body"].decode("utf-8"))
        self.assertIn("ops_errors", data)
        self.assertIn("page_cache", data)
        self.assertIn("circuit_breakers", data)


class TestServerEnvParsing(unittest.TestCase):
    def test_parse_float_env_handles_empty_invalid_non_finite_and_minimum(self):
        for bad in ("", "   ", "abc", "nan", "NaN", "inf", "-inf"):
            with mock.patch.dict(os.environ, {"REQUEST_TIMEOUT": bad}, clear=False):
                self.assertEqual(server._parse_float_env("REQUEST_TIMEOUT", 15.0, minimum=1.0), 15.0)
        with mock.patch.dict(os.environ, {"REQUEST_TIMEOUT": "0.2"}, clear=False):
            self.assertEqual(server._parse_float_env("REQUEST_TIMEOUT", 15.0, minimum=1.0), 1.0)
        with mock.patch.dict(os.environ, {"REQUEST_TIMEOUT": "22.5"}, clear=False):
            self.assertEqual(server._parse_float_env("REQUEST_TIMEOUT", 15.0, minimum=1.0), 22.5)

    def test_bounded_http_server_handles_malformed_env_vars(self):
        with mock.patch.dict(os.environ, {"MAX_WORKERS": "not-an-int", "REQUEST_TIMEOUT": "inf"}, clear=False):
            srv = server._BoundedHTTPServer(("127.0.0.1", 0), server.Handler)
            try:
                self.assertEqual(srv.max_workers, 32)
                self.assertEqual(srv.socket_timeout, 15.0)
            finally:
                srv.server_close()

        with mock.patch.dict(os.environ, {"MAX_WORKERS": "", "REQUEST_TIMEOUT": ""}, clear=False):
            srv = server._BoundedHTTPServer(("127.0.0.1", 0), server.Handler)
            try:
                self.assertEqual(srv.max_workers, 32)
                self.assertEqual(srv.socket_timeout, 15.0)
            finally:
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
