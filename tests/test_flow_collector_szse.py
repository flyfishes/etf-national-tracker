"""
深市份额回填解析单元测试

验证深交所基金规模报表的解析 (万份 → 份)、分页数与按月切分逻辑。
运行: python -m unittest discover -s tests -v
"""
import os
import sys
import unittest
from datetime import date
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import flow_collector as fc


class FakeResp:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


class SzseShareParseTest(unittest.TestCase):
    def test_parses_wan_share_and_pages(self):
        payload = [{
            "metadata": {"pagecount": 3},
            "data": [
                {"size_date": "2026-12-09", "fund_code": "159919",
                 "security_short_name": "沪深300ETF嘉实",
                 "current_size": "2,128,341.66"},
                {"size_date": "2026-12-09", "fund_code": "<a>159001</a>",
                 "security_short_name": "货币ETF",
                 "current_size": "1,777.53"},
                {"size_date": "2026-12-09", "fund_code": "159000",
                 "security_short_name": "空值样例", "current_size": "--"},
            ],
        }]
        with patch.object(fc, "_get", return_value=FakeResp(payload)):
            rows, pages = fc.fetch_szse_share_page("2026-12-09", "2026-12-09", 1)

        self.assertEqual(pages, 3)
        self.assertEqual(len(rows), 2)  # "--" 的行被丢弃
        self.assertEqual(rows[0], (date(2026, 12, 9), "159919", 21283416600.0))
        self.assertAlmostEqual(rows[1][2], 17775300.0)

    def test_empty_payload(self):
        with patch.object(fc, "_get", return_value=FakeResp([])):
            self.assertEqual(fc.fetch_szse_share_page("2026-12-09", "2026-12-09", 1),
                             ([], 0))


class MonthWindowsTest(unittest.TestCase):
    def test_split_by_month(self):
        windows = list(fc._month_windows(date(2026, 11, 15), date(2027, 2, 3)))
        self.assertEqual(windows, [
            (date(2026, 11, 15), date(2026, 11, 30)),
            (date(2026, 12, 1), date(2026, 12, 31)),
            (date(2027, 1, 1), date(2027, 1, 31)),
            (date(2027, 2, 1), date(2027, 2, 3)),
        ])

    def test_single_day(self):
        self.assertEqual(
            list(fc._month_windows(date(2026, 12, 9), date(2026, 12, 9))),
            [(date(2026, 12, 9), date(2026, 12, 9))])


if __name__ == "__main__":
    unittest.main()
