import datetime
import json
import unittest
from unittest import mock

import futures_engine


class _FakeDate(datetime.date):
    @classmethod
    def today(cls):
        return cls(2025, 12, 31)


class TestFuturesTimezone(unittest.TestCase):
    def test_fetch_index_uses_today_cn(self):
        fake_cn_date = datetime.date(2026, 1, 1)
        captured_urls = []

        def _fake_http_get(url, **_kwargs):
            captured_urls.append(url)
            return json.dumps({"data": {"sh000905": {"qfqday": [["2025-12-31", "0", "5000.0"]]}}})

        with mock.patch.object(futures_engine, "today_cn", return_value=fake_cn_date), \
             mock.patch.object(futures_engine.datetime, "date", _FakeDate), \
             mock.patch.object(futures_engine, "http_get_text", side_effect=_fake_http_get):
            out = futures_engine.fetch_index("sh000905", datetime.date(2025, 12, 30))

        self.assertEqual(out, {"2025-12-31": 5000.0})
        self.assertEqual(len(captured_urls), 1)
        self.assertIn("2025-12-30,2026-01-01", captured_urls[0])

    def test_fetch_product_uses_today_cn(self):
        fake_cn_date = datetime.date(2026, 1, 1)
        seen_to_ym = []

        orig_contract_codes = futures_engine.contract_codes

        def _spy_contract_codes(prefix, from_ym, to_ym):
            seen_to_ym.append(to_ym)
            return orig_contract_codes(prefix, from_ym, to_ym)

        with mock.patch.object(futures_engine, "today_cn", return_value=fake_cn_date), \
             mock.patch.object(futures_engine.datetime, "date", _FakeDate), \
             mock.patch.object(futures_engine, "contract_codes", side_effect=_spy_contract_codes), \
             mock.patch.object(futures_engine, "fetch_index", return_value={"2019-07-01": 5000.0}), \
             mock.patch.object(futures_engine, "fetch_contract", return_value={"2019-07-01": 5000.0}):
            res = futures_engine.fetch_product("IC", max_workers=2)

        self.assertIsNotNone(res)
        # 2026-01 + FORWARD_MONTHS (7) = 2026-08 (vs fake local 2025-12 + 7 = 2026-07)
        expected_to_ym = futures_engine.add_months(fake_cn_date.year, fake_cn_date.month, futures_engine.FORWARD_MONTHS)
        self.assertEqual(seen_to_ym, [expected_to_ym])


if __name__ == "__main__":
    unittest.main()
