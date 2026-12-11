"""
flow_api 预警 / 基准模块单元测试

使用标准库 unittest, 通过伪造 DB 游标验证:
- 连续流入/流出天数 (_streak)
- 预警金额阈值、分类过滤、排序、limit
- 基准聚合 (_benchmark_agg)
- 基准详情日度资金流曲线与 404

运行: python -m unittest discover -s tests -v
"""
import os
import sys
import unittest
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from flask import Flask, jsonify

import flow_api

SHARE_DATE = date(2026, 12, 9)
QUOTE_DATE = date(2026, 12, 10)
D1 = date(2026, 12, 8)


def cached_json(payload, max_age=60):
    return jsonify(payload)


def make_info_row(code, name, bm_code, bm_name, category, share, close, prev,
                  week=None, month=None, quarter=None, year=None,
                  first=None, exchange="SH"):
    """构造 _fetch_rows 返回的 17 列元组"""
    return (
        code, name, exchange, False, bm_code, bm_name, category,
        share, close, prev, D1,
        week, month, quarter, year,
        first, date(2023, 11, 27),
    )


class FakeCursor:
    """按 SQL 特征返回预置结果, 并记录执行参数"""

    def __init__(self, data):
        self.data = data
        self.calls = []
        self._rows = []

    def execute(self, sql, params=None):
        self.calls.append((sql, params))
        if "MAX(trade_date) FROM flow_etf_share" in sql:
            self._rows = [(self.data["share_date"],)]
        elif "MAX(trade_date) FROM flow_etf_quote" in sql:
            self._rows = [(self.data["quote_date"],)]
        elif "GROUP BY d.trade_date" in sql:            # 基准日度资金流
            self._rows = self.data.get("bench_flow", [])
        elif "ORDER BY d.ts_code, d.trade_date" in sql:  # 每只 ETF 近 N 日资金流
            self._rows = self.data.get("daily", [])
        elif "SUM(s.total_share)" in sql:               # 基准份额序列
            self._rows = self.data.get("bench_series", [])
        elif "COUNT(*) FROM flow_etf_quote" in sql:
            self._rows = [(self.data.get("quote_rows", 0),)]
        elif "GROUP BY i.exchange" in sql:
            self._rows = self.data.get("coverage", [])
        elif "FROM flow_etf_info WHERE ts_code" in sql:
            self._rows = self.data.get("info", [])
        elif "SELECT i.ts_code" in sql and "JOIN flow_etf_share s" in sql:
            self._rows = self.data.get("fetch_rows", [])
        else:
            self._rows = []

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def find(self, keyword):
        """返回包含关键字的最后一次调用 (sql, params)"""
        for sql, params in reversed(self.calls):
            if keyword in sql:
                return sql, params
        return None, None


class FakeConn:
    def __init__(self, data):
        self.data = data
        self.cur = FakeCursor(data)

    def cursor(self):
        return self.cur


def build_app(data):
    """构建注册了 flow Blueprint 的测试应用, 并保留伪造连接以便断言 SQL 参数"""
    conns = []

    def get_db():
        conn = FakeConn(data)
        conns.append(conn)
        return conn

    app = Flask(__name__)
    flow_api.register_flow(app, get_db, lambda conn: None, cached_json)
    app.conns = conns
    return app


def alerts_data():
    return {
        "share_date": SHARE_DATE,
        "quote_date": QUOTE_DATE,
        "fetch_rows": [
            make_info_row("588080", "科创50ETF易方达", "STAR50", "科创50", "宽基",
                          200.0, 2.0, 100.0, week=150, month=120, year=80, first=50),
            make_info_row("512100", "中证1000ETF南方", "CSI1000", "中证1000", "宽基",
                          100.0, 3.0, 120.0, week=110, month=130, year=150, first=90),
            make_info_row("510300", "沪深300ETF", "CSI300", "沪深300", "宽基",
                          1000.0, 4.0, 900.0, week=950, month=900, year=700, first=500),
        ],
        "daily": [
            ("588080", date(2026, 12, 5), -50.0),
            ("588080", date(2026, 12, 8), 100.0),
            ("588080", SHARE_DATE, 100.0),
            ("512100", D1, -20.0),
            ("512100", SHARE_DATE, -40.0),
        ],
    }


class StreakTest(unittest.TestCase):
    def test_consecutive_inflow(self):
        flows = [(date(2026, 12, 5), -1.0), (D1, 2.0), (SHARE_DATE, 3.0)]
        self.assertEqual(flow_api._streak(flows), (1, 2))

    def test_consecutive_outflow(self):
        flows = [(D1, -2.0), (SHARE_DATE, -3.0), (date(2026, 12, 10), -1.0)]
        self.assertEqual(flow_api._streak(flows), (-1, 3))

    def test_direction_break(self):
        flows = [(date(2026, 12, 5), -1.0), (D1, -2.0), (SHARE_DATE, 3.0)]
        self.assertEqual(flow_api._streak(flows), (1, 1))

    def test_none_and_zero_break(self):
        self.assertEqual(flow_api._streak([(D1, 5.0), (SHARE_DATE, None)]), (0, 0))
        self.assertEqual(flow_api._streak([(D1, 5.0), (SHARE_DATE, 0.0)]), (0, 0))

    def test_empty(self):
        self.assertEqual(flow_api._streak([]), (0, 0))
        self.assertEqual(flow_api._streak(None), (0, 0))


class AlertsApiTest(unittest.TestCase):
    def test_min_amount_filter_and_sort(self):
        app = build_app(alerts_data())
        with app.test_client() as client:
            resp = client.get("/flow/api/alerts?type=day&include_t0=1&min_amount=150")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        # 200 / -60 / 400 中只保留 |值| >= 150 的两只, 按绝对值降序
        self.assertEqual(data["count"], 2)
        self.assertEqual(data["inflow"], 2)
        self.assertEqual(data["outflow"], 0)
        self.assertAlmostEqual(data["total"], 600.0)
        self.assertEqual([r["ts_code"] for r in data["rows"]], ["510300", "588080"])
        self.assertAlmostEqual(data["rows"][0]["value"], 400.0)
        self.assertEqual(data["min_amount"], 150.0)

    def test_streak_attached(self):
        app = build_app(alerts_data())
        with app.test_client() as client:
            resp = client.get("/flow/api/alerts?type=day&include_t0=1")
        rows = {r["ts_code"]: r for r in resp.get_json()["rows"]}
        self.assertEqual(rows["588080"]["streak"], {"dir": 1, "days": 2})
        self.assertEqual(rows["512100"]["streak"], {"dir": -1, "days": 2})
        self.assertIsNone(rows["510300"]["streak"])

    def test_category_filter_param(self):
        app = build_app(alerts_data())
        with app.test_client() as client:
            resp = client.get("/flow/api/alerts?type=day&category=宽基")
        self.assertEqual(resp.get_json()["category"], "宽基")
        # 分类条件应下推到份额查询
        sql, params = app.conns[0].cur.find("SELECT i.ts_code")
        self.assertIn("i.category = %(category)s", sql)
        self.assertEqual(params["category"], "宽基")

    def test_invalid_category_ignored(self):
        app = build_app(alerts_data())
        with app.test_client() as client:
            resp = client.get("/flow/api/alerts?type=day&category=不存在")
        self.assertEqual(resp.get_json()["category"], "")
        sql, params = app.conns[0].cur.find("SELECT i.ts_code")
        self.assertNotIn("category", params)

    def test_default_excludes_t0(self):
        app = build_app(alerts_data())
        with app.test_client() as client:
            client.get("/flow/api/alerts?type=day")
        sql, _ = app.conns[0].cur.find("SELECT i.ts_code")
        self.assertIn("i.is_t0 = FALSE", sql)

    def test_invalid_type_fallback(self):
        app = build_app(alerts_data())
        with app.test_client() as client:
            resp = client.get("/flow/api/alerts?type=bogus")
        self.assertEqual(resp.get_json()["type"], "day")

    def test_limit_keeps_count(self):
        app = build_app(alerts_data())
        with app.test_client() as client:
            resp = client.get("/flow/api/alerts?type=day&include_t0=1&limit=1")
        data = resp.get_json()
        self.assertEqual(data["count"], 3)
        self.assertEqual(len(data["rows"]), 1)
        # 按资金流绝对值排序, 首位为 510300 (400)
        self.assertEqual(data["rows"][0]["ts_code"], "510300")

    def test_no_share_data(self):
        data = alerts_data()
        data["share_date"] = None
        app = build_app(data)
        with app.test_client() as client:
            resp = client.get("/flow/api/alerts?type=day")
        body = resp.get_json()
        self.assertIsNone(body["share_date"])
        self.assertEqual(body["rows"], [])


class BenchmarkAggTest(unittest.TestCase):
    def _row(self, code, bm_code, bm_name, share, scale, day, month):
        flows = {k: {"value": None, "pct": None, "base_share": None}
                 for k in flow_api.FLOW_KEYS}
        flows["day"]["value"] = day
        flows["month"]["value"] = month
        return {
            "ts_code": code, "name": code, "benchmark_code": bm_code,
            "benchmark_name": bm_name, "share": share, "scale": scale,
            "flows": flows,
        }

    def test_aggregate(self):
        rows = [
            self._row("510300", "CSI300", "沪深300", 100.0, 400.0, 5.0, 20.0),
            self._row("159919", "CSI300", "沪深300", 50.0, 250.0, -2.0, 10.0),
        ]
        agg = flow_api._benchmark_agg(rows)["CSI300"]
        self.assertEqual(agg["count"], 2)
        self.assertAlmostEqual(agg["share"], 150.0)
        self.assertAlmostEqual(agg["scale"], 650.0)
        self.assertAlmostEqual(agg["flows"]["day"], 3.0)
        self.assertAlmostEqual(agg["flows"]["month"], 30.0)
        self.assertEqual(agg["cover"]["day"], 2)
        self.assertEqual(agg["top_code"], "510300")
        self.assertAlmostEqual(agg["top_scale"], 400.0)


class BenchmarkDetailTest(unittest.TestCase):
    def benchmark_data(self):
        return {
            "share_date": SHARE_DATE,
            "quote_date": QUOTE_DATE,
            "fetch_rows": [
                make_info_row("510300", "沪深300ETF", "CSI300", "沪深300", "宽基",
                              1000.0, 4.0, 900.0, week=950, month=900, year=700, first=500),
                make_info_row("159919", "沪深300ETF嘉实", "CSI300", "沪深300", "宽基",
                              500.0, 4.1, 480.0, week=490, month=470, year=400, first=300),
            ],
            "bench_series": [
                (date(2025, 12, 10), 1400.0),
                (SHARE_DATE, 1500.0),
            ],
            "bench_flow": [
                (date(2025, 12, 10), 120.0),
                (SHARE_DATE, None),
                (QUOTE_DATE, -80.0),
            ],
        }

    def test_detail_series_and_flow(self):
        app = build_app(self.benchmark_data())
        with app.test_client() as client:
            resp = client.get("/flow/api/benchmark/CSI300?range=1y&include_t0=1")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["count"], 2)
        self.assertEqual(data["benchmark_name"], "沪深300")
        self.assertEqual(len(data["members"]), 2)
        # 份额序列与日度资金流序列; 资金流过滤掉 None
        self.assertEqual(len(data["series"]), 2)
        self.assertEqual([p["value"] for p in data["flow_series"]], [120.0, -80.0])
        self.assertEqual(data["share_date"], SHARE_DATE.isoformat())

    def test_detail_404_when_no_members(self):
        data = self.benchmark_data()
        data["fetch_rows"] = []
        app = build_app(data)
        with app.test_client() as client:
            resp = client.get("/flow/api/benchmark/CSI300?range=1y")
        self.assertEqual(resp.status_code, 404)
        self.assertIn("error", resp.get_json())

    def test_detail_404_without_share_data(self):
        data = self.benchmark_data()
        data["share_date"] = None
        app = build_app(data)
        with app.test_client() as client:
            resp = client.get("/flow/api/benchmark/CSI300")
        self.assertEqual(resp.status_code, 404)


class TestLargeMoves(unittest.TestCase):
    """隔夜大额: 规模分档门槛、20 亿兜底、基期间隔过滤"""

    @staticmethod
    def row(code, share, prev, close, base="2026-12-08"):
        return {
            "ts_code": code, "name": code, "category": "宽基", "is_t0": False,
            "share": share, "prev_share": prev, "close": close,
            "scale": share * close,
            "base_dates": {"day": base},
            "flows": {"day": {"value": (share - prev) * close, "base_share": prev}},
        }

    def test_threshold_by_scale(self):
        self.assertEqual(flow_api._large_threshold(2e9), 3e7)
        self.assertEqual(flow_api._large_threshold(1e10), 1e8)
        self.assertEqual(flow_api._large_threshold(5e10), 3e8)
        self.assertEqual(flow_api._large_threshold(2e11), 1e9)

    def test_hit_above_bucket_threshold(self):
        # 规模 2000 亿 (门槛 5 亿), 变动 10 亿 -> 命中
        rows = [self.row("510300", 40e9, 40e9 - 0.2e9, 5.0)]
        out = flow_api._large_moves(rows, SHARE_DATE)
        self.assertEqual(len(out), 1)
        self.assertAlmostEqual(out[0]["flow"], 1e9)
        self.assertAlmostEqual(out[0]["flow_pct"], 1e9 / 2e11 * 100)

    def test_floor_20yi(self):
        # 规模 5000 亿 (门槛 10 亿), 变动 25 亿 -> 由 20 亿兜底入选
        rows = [self.row("510500", 50e9, 50e9 - 0.5e9, 10.0)]
        out = flow_api._large_moves(rows, SHARE_DATE)
        self.assertEqual(len(out), 1)

    def test_below_threshold_excluded(self):
        rows = [self.row("510500", 10e9, 10e9 - 0.05e9, 5.0)]  # 2500 万 < 1 亿
        self.assertEqual(flow_api._large_moves(rows, SHARE_DATE), [])

    def test_stale_base_date_excluded(self):
        # 深市回填缺口: 基期 2026-01-30 与 12-09 不相邻, 不参与隔夜异动
        rows = [self.row("159915", 60e9, 18.9e9, 2.5, base="2026-01-30")]
        self.assertEqual(flow_api._large_moves(rows, SHARE_DATE), [])


if __name__ == "__main__":
    unittest.main()
