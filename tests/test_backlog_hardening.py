#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Regression tests for Round 2 backlog hardening fixes."""
import datetime
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import basis_core
import monitor_core
import permanent_core

os.environ.setdefault("PORTFOLIO_ALLOW_SAMPLE_SNAPSHOT", "1")
import server


class TestMonitorCoreCacheHardening(unittest.TestCase):
    def test_save_cache_uses_atomic_write_json_and_logs_on_error(self):
        with mock.patch("monitor_core.atomic_write_json") as mock_awj:
            monitor_core._save_cache({"110011": {"2026-12-29": 1.23}})
            mock_awj.assert_called_once_with(monitor_core.NAV_CACHE, {"110011": {"2026-12-29": 1.23}})

        stderr_buf = io.StringIO()
        with mock.patch("monitor_core.atomic_write_json", side_effect=OSError("disk full")), \
                mock.patch("sys.stderr", stderr_buf):
            monitor_core._save_cache({"a": 1})
        self.assertIn("cache write failed", stderr_buf.getvalue())
        self.assertIn("disk full", stderr_buf.getvalue())

    def test_load_cache_logs_to_stderr_on_corrupt_json(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tf:
            tf.write("{bad json")
            tmp_path = tf.name
        try:
            stderr_buf = io.StringIO()
            with mock.patch.object(monitor_core, "NAV_CACHE", tmp_path), \
                    mock.patch("sys.stderr", stderr_buf):
                res = monitor_core._load_cache()
            self.assertEqual(res, {})
            self.assertIn("cache read failed", stderr_buf.getvalue())
        finally:
            os.remove(tmp_path)


class TestChinaTimezoneConsistency(unittest.TestCase):
    def test_dividend_core_uses_today_cn_not_local_date_today(self):
        src = Path("dividend_core.py").read_text(encoding="utf-8")
        self.assertNotIn("datetime.date.today()", src)
        self.assertIn("dd.today_cn().isoformat()", src)

    def test_server_uses_utc_plus_8_for_cache_mtime(self):
        src = Path("server.py").read_text(encoding="utf-8")
        self.assertNotIn("time.localtime(", src)
        self.assertIn("tz=_CN_TZ", src)
        # 2026-12-29 17:30 UTC == 2026-12-30 01:30 CST
        ts = datetime.datetime(2026, 12, 29, 17, 30, tzinfo=datetime.timezone.utc).timestamp()
        formatted = datetime.datetime.fromtimestamp(ts, tz=server._CN_TZ).strftime("%Y-%m-%d %H:%M")
        self.assertEqual(formatted, "2026-12-30 01:30")


class TestBasisSpotDenominatorGuard(unittest.TestCase):
    def test_invalid_spot_values_return_none_without_crash(self):
        for bad_sp in (0.0, -5000.0, float("nan"), float("inf")):
            bars = {"IC2703": {"2026-12-29": {"c": 5800.0, "p": 10000.0}}}
            spot = {"2026-12-29": bad_sp}
            rows, _ = basis_core._basis_and_rolls(bars, spot, ["2026-12-29"])
            self.assertEqual(len(rows), 1)
            self.assertIsNone(rows[0]["ann_disc"], msg=f"bad_sp={bad_sp}")
            self.assertIsNone(rows[0]["basis_pct"], msg=f"bad_sp={bad_sp}")

    def test_valid_spot_computes_ann_disc_and_basis_pct(self):
        bars = {"IC2703": {"2026-12-29": {"c": 5800.0, "p": 10000.0}}}
        spot = {"2026-12-29": 6000.0}
        rows, _ = basis_core._basis_and_rolls(bars, spot, ["2026-12-29"])
        self.assertEqual(len(rows), 1)
        self.assertIsNotNone(rows[0]["ann_disc"])
        self.assertAlmostEqual(rows[0]["basis_pct"], 200.0 / 6000.0 * 100.0, places=6)


class TestPermanentMobileKPICSS(unittest.TestCase):
    def test_pf_kpi_small_wraps_instead_of_ellipsis_clipping(self):
        self.assertIn(".pf-kpi small{", permanent_core.CSS)
        line = [l for l in permanent_core.CSS.splitlines() if l.startswith(".pf-kpi small{")][0]
        self.assertIn("white-space:normal", line)
        self.assertIn("overflow-wrap:break-word", line)
        self.assertNotIn("text-overflow:ellipsis", line)


if __name__ == "__main__":
    unittest.main()
