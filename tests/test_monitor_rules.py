"""monitor 异动规则单元测试

覆盖:
- price_jump 双向 (急涨/急跌) 触发与阈值边界
- volume_spike 放量倍数 / 最小成交量 / 基线不足
- day_extreme 新高 + 1 分钟涨幅
- notifier.build_payload 结构

运行: python -m unittest discover -s tests -v
"""
import os
import sys
import unittest
from collections import deque
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from monitor.notifier import build_payload
from monitor.rules.day_extreme import DayExtremeRule
from monitor.rules.price_jump import PriceJumpRule
from monitor.rules.volume_spike import VolumeSpikeRule
from monitor.state import IndexState


def make_ctx(prices, price, tick=None, name="沪深300"):
    """prices: [(ts, price)] 升序; 返回规则上下文"""
    state = IndexState()
    state.window = deque(prices, maxlen=state.window.maxlen)
    quote = {"price": price, "name": name, "symbol": "sh000300",
             "prev_close": prices[0][1] if prices else price}
    return SimpleNamespace(quote=quote, state=state, tick=tick or {}, now=1000.0)


class PriceJumpTest(unittest.TestCase):
    def test_rise_within_1m(self):
        rule = PriceJumpRule(rule_id=1, name="价格急涨急跌", params={}, level="warn")
        ctx = make_ctx([(900.0, 100.0), (950.0, 100.0)], price=101.0)
        signal = rule.evaluate(ctx)
        self.assertIsNotNone(signal)
        self.assertIn("急涨", signal.title)
        self.assertAlmostEqual(signal.detail["change_pct"], 1.0, places=3)

    def test_fall_within_1m(self):
        rule = PriceJumpRule(rule_id=1, name="价格急涨急跌", params={}, level="warn")
        ctx = make_ctx([(900.0, 100.0), (950.0, 100.0)], price=99.0)
        signal = rule.evaluate(ctx)
        self.assertIsNotNone(signal)
        self.assertIn("急跌", signal.title)
        self.assertLess(signal.detail["change_pct"], 0)

    def test_below_threshold(self):
        rule = PriceJumpRule(rule_id=1, name="价格急涨急跌", params={}, level="warn")
        ctx = make_ctx([(900.0, 100.0), (950.0, 100.0)], price=100.5)
        self.assertIsNone(rule.evaluate(ctx))

    def test_no_history(self):
        rule = PriceJumpRule(rule_id=1, name="价格急涨急跌", params={}, level="warn")
        ctx = make_ctx([(950.0, 100.0)], price=101.0)
        self.assertIsNone(rule.evaluate(ctx))

    def test_custom_threshold(self):
        rule = PriceJumpRule(rule_id=1, name="价格急涨急跌",
                             params={"pct1": 0.4}, level="warn")
        ctx = make_ctx([(900.0, 100.0), (950.0, 100.0)], price=100.5)
        self.assertIsNotNone(rule.evaluate(ctx))


class VolumeSpikeTest(unittest.TestCase):
    def _state_with_baseline(self, values):
        state = IndexState()
        state.completed = deque(values, maxlen=state.completed.maxlen)
        return state

    def test_spike(self):
        rule = VolumeSpikeRule(rule_id=2, name="成交量突然放大", params={}, level="warn")
        state = self._state_with_baseline([100.0] * 20)
        quote = {"price": 4000.0, "name": "沪深300"}
        tick = {"completed_volume": 2000.0, "completed_minute": "10:00"}
        ctx = SimpleNamespace(quote=quote, state=state, tick=tick, now=1000.0)
        signal = rule.evaluate(ctx)
        self.assertIsNotNone(signal)
        self.assertEqual(signal.dedupe, "minute:10:00")
        self.assertAlmostEqual(signal.detail["ratio"], 20.0, places=2)

    def test_below_multiple(self):
        rule = VolumeSpikeRule(rule_id=2, name="成交量突然放大", params={}, level="warn")
        state = self._state_with_baseline([100.0] * 20)
        quote = {"price": 4000.0, "name": "沪深300"}
        tick = {"completed_volume": 250.0, "completed_minute": "10:00"}
        ctx = SimpleNamespace(quote=quote, state=state, tick=tick, now=1000.0)
        self.assertIsNone(rule.evaluate(ctx))

    def test_below_min_volume(self):
        rule = VolumeSpikeRule(rule_id=2, name="成交量突然放大",
                               params={"min_volume": 5000}, level="warn")
        state = self._state_with_baseline([100.0] * 20)
        quote = {"price": 4000.0, "name": "沪深300"}
        tick = {"completed_volume": 2000.0, "completed_minute": "10:00"}
        ctx = SimpleNamespace(quote=quote, state=state, tick=tick, now=1000.0)
        self.assertIsNone(rule.evaluate(ctx))

    def test_no_baseline(self):
        rule = VolumeSpikeRule(rule_id=2, name="成交量突然放大", params={}, level="warn")
        state = self._state_with_baseline([])
        quote = {"price": 4000.0, "name": "沪深300"}
        tick = {"completed_volume": 2000.0, "completed_minute": "10:00"}
        ctx = SimpleNamespace(quote=quote, state=state, tick=tick, now=1000.0)
        self.assertIsNone(rule.evaluate(ctx))


class DayExtremeTest(unittest.TestCase):
    def test_new_high_with_gain(self):
        rule = DayExtremeRule(rule_id=3, name="日内新高加速", params={}, level="info")
        quote = {"price": 4000.0, "name": "沪深300"}
        tick = {"new_high": True, "pct_1m": 0.62, "prev_high": 3990.0}
        ctx = SimpleNamespace(quote=quote, state=IndexState(), tick=tick, now=1000.0)
        signal = rule.evaluate(ctx)
        self.assertIsNotNone(signal)
        self.assertIn("日内新高", signal.title)

    def test_new_high_but_slow(self):
        rule = DayExtremeRule(rule_id=3, name="日内新高加速", params={}, level="info")
        quote = {"price": 4000.0, "name": "沪深300"}
        tick = {"new_high": True, "pct_1m": 0.2, "prev_high": 3990.0}
        ctx = SimpleNamespace(quote=quote, state=IndexState(), tick=tick, now=1000.0)
        self.assertIsNone(rule.evaluate(ctx))

    def test_not_new_high(self):
        rule = DayExtremeRule(rule_id=3, name="日内新高加速", params={}, level="info")
        quote = {"price": 4000.0, "name": "沪深300"}
        tick = {"new_high": False, "pct_1m": 1.0}
        ctx = SimpleNamespace(quote=quote, state=IndexState(), tick=tick, now=1000.0)
        self.assertIsNone(rule.evaluate(ctx))


class PayloadTest(unittest.TestCase):
    def test_build_payload(self):
        alert = {
            "level": "warn",
            "title": "沪深300 1分钟急涨 0.92%",
            "message": "沪深300 1分钟内急涨 0.92%",
            "triggered_at": "2026-12-14T10:00:00+08:00",
            "payload": {
                "rule": {"type": "price_jump", "name": "价格急涨急跌"},
                "index": {"code": "000300", "name": "沪深300",
                          "price": 4000.0, "pct": 0.5},
                "detail": {"window": 60},
            },
        }
        payload = build_payload(alert)
        self.assertEqual(payload["event"], "market_anomaly")
        self.assertEqual(payload["level"], "warn")
        self.assertEqual(payload["rule"]["type"], "price_jump")
        self.assertEqual(payload["index"]["code"], "000300")
        self.assertEqual(payload["detail"]["window"], 60)
        self.assertEqual(payload["title"], alert["title"])

    def test_build_payload_datetime(self):
        """内存中的告警 triggered_at 为 datetime 时需可 JSON 序列化"""
        import json
        from datetime import datetime

        alert = {
            "level": "info", "title": "t", "message": "m",
            "triggered_at": datetime(2026, 12, 14, 10, 0, 0),
            "payload": {"index": {"code": "000001", "name": "上证指数"}},
        }
        payload = build_payload(alert)
        self.assertEqual(payload["triggered_at"], "2026-12-14T10:00:00")
        json.dumps(payload, ensure_ascii=False).encode("utf-8")


if __name__ == "__main__":
    unittest.main()
