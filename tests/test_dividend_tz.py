import datetime
import os
import tempfile
import unittest
from unittest import mock

import dividend_data


class _FakeDate(datetime.date):
    @classmethod
    def today(cls):
        return cls(2025, 12, 31)


class TestDividendTimezone(unittest.TestCase):
    def test_end_year_exclusive_uses_today_cn(self):
        fake_cn_date = datetime.date(2026, 1, 1)
        with mock.patch.object(dividend_data, "today_cn", return_value=fake_cn_date),              mock.patch.object(dividend_data.datetime, "date", _FakeDate):
            self.assertEqual(dividend_data._end_year_exclusive(), 2027)

    def test_assemble_updated_uses_today_cn(self):
        fake_cn_date = datetime.date(2026, 1, 1)
        prices = {"600000": {"2025-12-31": 10.0}}
        fake_divs = {"600000": [{"ex_date": "2025-06-01", "cash": 0.5}]}
        fake_fin = {"600000": [{"notice": "2025-04-30"}]}
        fake_debt = {"600000": [{"notice": "2025-04-30"}]}

        with tempfile.TemporaryDirectory() as tmpdir:
            uni_path = os.path.join(tmpdir, "universe.json")
            cache_path = os.path.join(tmpdir, "cache.json")
            with mock.patch.object(dividend_data, "UNIVERSE", uni_path),                  mock.patch.object(dividend_data, "CACHE_PATH", cache_path),                  mock.patch.object(dividend_data, "load_delisted_raw", return_value=None),                  mock.patch.object(dividend_data, "_div_records", return_value=fake_divs),                  mock.patch.object(dividend_data, "_fin_from_rows", return_value=fake_fin),                  mock.patch.object(dividend_data, "_debt_from_rows", return_value=fake_debt),                  mock.patch.object(dividend_data, "_disk_sig", return_value=()),                  mock.patch.object(dividend_data, "today_cn", return_value=fake_cn_date),                  mock.patch.object(dividend_data.datetime, "date", _FakeDate):
                data = dividend_data._assemble(
                    cand=["600000"],
                    names={"600000": "浦发银行"},
                    allrows=[],
                    finrows=[],
                    debtrows=[],
                    inds={"600000": "银行"},
                    prices=prices,
                    t0=0.0,
                )
        self.assertEqual(data["updated"], "2026-01-01")


if __name__ == "__main__":
    unittest.main()
