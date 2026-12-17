"""monitor 异动规则单元测试

覆盖:
- price_jump 双向 (急涨/急跌) 触发与阈值边界
- volume_spike 放量倍数 / 最小成交量 / 基线不足 / 集合竞价与开盘初期过滤
- day_extreme 新高 + 1 分钟涨幅
- notifier.build_payload 结构
- Webhook 推送: 按通道配置 (默认/模板/请求头/签名/失败) 实际发送到本地回环服务
- 集成推送: 读取数据库已启用的 Webhook 通道, 真实推送到远端地址
- 分时图回填: 分钟K收盘价生成 spark, 刷新/非交易时段重启后仍有走势

运行: python -m unittest discover -s tests -v
"""
import hashlib
import hmac
import json
import os
import sys
import threading
import unittest
from collections import deque
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from monitor import feed
from monitor.engine import MonitorEngine
from monitor.notifier import Notifier, build_message, build_payload, send_webhook
from monitor.rules.day_extreme import DayExtremeRule
from monitor.rules.price_jump import PriceJumpRule
from monitor.rules.volume_spike import VolumeSpikeRule
from monitor.state import IndexState, sample_spark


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

    def test_skip_auction_and_open_noise(self):
        """集合竞价 (含盘前) 与开盘后前 5 分钟不触发放量告警"""
        rule = VolumeSpikeRule(rule_id=2, name="成交量突然放大", params={}, level="warn")
        state = self._state_with_baseline([100.0] * 20)
        quote = {"price": 4000.0, "name": "沪深300"}
        for minute in ("09:15", "09:20", "09:25", "09:29", "09:30", "09:31", "09:34"):
            tick = {"completed_volume": 5000.0, "completed_minute": minute}
            ctx = SimpleNamespace(quote=quote, state=state, tick=tick, now=1000.0)
            self.assertIsNone(rule.evaluate(ctx), minute)
        # 09:35 起恢复正常判定
        tick = {"completed_volume": 5000.0, "completed_minute": "09:35"}
        ctx = SimpleNamespace(quote=quote, state=state, tick=tick, now=1000.0)
        self.assertIsNotNone(rule.evaluate(ctx))


class OpenNoiseStateTest(unittest.TestCase):
    """开盘噪声过滤: 集合竞价/开盘初期分钟不写入量能基线"""

    @staticmethod
    def _quote(minute, volume):
        return {"date": "2026-12-15", "source": "tencent", "price": 4000.0,
                "volume": volume, "minute": minute, "prev_close": 3990.0,
                "open": 4000.0, "high": 4010.0, "low": 3990.0, "name": "沪深300"}

    def test_update_skips_noise_minutes(self):
        state = IndexState()
        state.update(self._quote("09:25", 1000), now=100.0)
        state.update(self._quote("09:30", 5000), now=200.0)   # 竞价->连续竞价, 重置
        state.update(self._quote("09:31", 6000), now=300.0)   # 完成 09:30
        state.update(self._quote("09:32", 6500), now=350.0)   # 完成 09:31
        state.update(self._quote("09:33", 7000), now=400.0)   # 完成 09:32
        state.update(self._quote("09:34", 7500), now=450.0)   # 完成 09:33
        state.update(self._quote("09:35", 8000), now=500.0)   # 完成 09:34
        state.update(self._quote("09:36", 8500), now=600.0)   # 完成 09:35
        state.update(self._quote("09:37", 9500), now=700.0)   # 完成 09:36
        self.assertEqual(list(state.completed), [500.0, 1000.0])

    def test_seed_skips_noise_minutes(self):
        state = IndexState()
        state.seed_minutes([
            ("09:25", 900.0), ("09:30", 5000.0), ("09:34", 800.0),
            ("09:35", 100.0), ("09:36", 200.0), ("10:00", 300.0),
        ])
        self.assertEqual(list(state.completed), [100.0, 200.0, 300.0])


class SparkFallbackTest(unittest.TestCase):
    """分时图底色回填: 分钟K收盘价 + 实时采样"""

    def test_seed_spark_merges_live_window(self):
        state = IndexState()
        state.seed_spark([10.0, 11.0])
        state.window = deque([(1000.0, 12.0), (1005.0, 13.0)])
        self.assertEqual(state.spark(), [10.0, 11.0, 12.0, 13.0])
        self.assertEqual(state.spark(points=2), [10.0, 12.0, 13.0])

    def test_sample_spark(self):
        self.assertEqual(sample_spark([]), [])
        self.assertEqual(sample_spark([1.0, 2.0, 3.0]), [1.0, 2.0, 3.0])

    def test_fetch_once_fills_spark_from_minute_bars(self):
        eng = MonitorEngine()
        eng.indices = [{"code": "000300", "name": "沪深300",
                        "symbol": "sh000300", "enabled": True}]
        quotes = {"sh000300": {"date": "2026-12-15", "price": 4000.0,
                               "prev_close": 3990.0, "open": 3995.0,
                               "high": 4010.0, "low": 3980.0, "volume": 1000.0,
                               "amount": 1e8, "change": 10.0, "pct": 0.25,
                               "minute": "15:00", "source": "tencent",
                               "quote_time": "2026-12-15 15:00:00"}}
        bars = [
            {"date": "2026-12-15", "minute": "09:31", "close": 3980.0, "volume": 100.0},
            {"date": "2026-12-15", "minute": "15:00", "close": 3990.0, "volume": 200.0},
            {"date": "2026-12-14", "minute": "15:00", "close": 3900.0, "volume": 50.0},
        ]
        with mock.patch.object(feed, "fetch_quotes", return_value=quotes), \
                mock.patch.object(feed, "fetch_minute_bars", return_value=bars):
            items = eng.fetch_once()
        self.assertEqual(items[0]["spark"], [3980.0, 3990.0])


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

    def test_build_message_default(self):
        """未配置模板时消息体保持默认 payload 不变"""
        payload = {"event": "market_anomaly", "title": "沪深300 急涨",
                   "message": "m", "index": {"code": "000300"}}
        self.assertEqual(build_message(payload, None), payload)
        self.assertEqual(build_message(payload, {}), payload)

    def test_build_message_template(self):
        """自定义模板: {{payload}} 转为 JSON 字符串, 标量占位符保留类型"""
        payload = {"event": "market_anomaly", "title": "沪深300 急涨",
                   "message": "m", "index": {"code": "000300"}}
        template = {"title": "{{title}}", "body": "{{payload}}", "code": "{{index.code}}"}
        msg = build_message(payload, template)
        self.assertEqual(msg["title"], "沪深300 急涨")
        self.assertEqual(msg["body"], json.dumps(payload, ensure_ascii=False))
        self.assertEqual(msg["code"], "000300")

    def test_build_message_interpolation(self):
        payload = {"title": "沪深300 急涨", "index": {"name": "沪深300"}}
        msg = build_message(payload, {"msg": "[{{title}}] {{index.name}} {{missing}}"})
        self.assertEqual(msg["msg"], "[沪深300 急涨] 沪深300 ") 


class WebhookPushTest(unittest.TestCase):
    """使用配置后的通道做真实 HTTP 推送测试 (本地回环服务接收)"""

    def setUp(self):
        self.received = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length)
                outer.received.append({
                    "path": self.path,
                    "headers": dict(self.headers),
                    "body": raw,
                })
                failed = self.path == "/fail"
                self.send_response(500 if failed else 200)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(b"boom" if failed else b"ok")

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = "http://127.0.0.1:%d" % self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.payload = {
            "event": "market_anomaly",
            "level": "warn",
            "title": "沪深300 1分钟急涨 0.92%",
            "message": "沪深300 1分钟内急涨 0.92%",
            "index": {"code": "000300", "name": "沪深300", "price": 4000.0, "pct": 0.5},
            "rule": {"type": "price_jump", "name": "价格急涨急跌"},
            "detail": {"window": 60},
        }

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def _channel(self, path="/hook", **extra):
        channel = {
            "name": "测试通道", "url": self.base_url + path, "method": "POST",
            "headers": {"X-Token": "abc"}, "secret": None,
            "payload_template": None, "enabled": True,
        }
        channel.update(extra)
        return channel

    def test_push_default_payload(self):
        """未配置模板: 原样发送默认 payload, 附带自定义请求头与默认请求头"""
        ok, detail = send_webhook(self._channel(), self.payload)
        self.assertTrue(ok, detail)
        self.assertEqual(len(self.received), 1)
        req = self.received[0]
        self.assertEqual(json.loads(req["body"].decode("utf-8")), self.payload)
        self.assertEqual(req["headers"].get("X-Token"), "abc")
        self.assertEqual(req["headers"].get("Content-Type"), "application/json")
        self.assertEqual(req["headers"].get("User-Agent"), "etf-national-tracker-monitor/1.0")

    def test_push_with_template_and_signature(self):
        """配置模板+密钥: 消息体按模板渲染, 签名按实际发出的请求体计算"""
        channel = self._channel(
            payload_template={"title": "{{title}}", "body": "{{payload}}"}, secret="s3cret")
        ok, detail = send_webhook(channel, self.payload)
        self.assertTrue(ok, detail)
        req = self.received[0]
        sent = json.loads(req["body"].decode("utf-8"))
        self.assertEqual(set(sent.keys()), {"title", "body"})
        self.assertEqual(sent["title"], self.payload["title"])
        self.assertEqual(sent["body"], json.dumps(self.payload, ensure_ascii=False))
        expected = hmac.new(b"s3cret", req["body"], hashlib.sha256).hexdigest()
        self.assertEqual(req["headers"].get("X-Signature"), "sha256=" + expected)
        self.assertEqual(req["headers"].get("X-Monitor-Event"), "market_anomaly")

    def test_push_failure(self):
        """对方返回非 2xx: 判定失败并带回状态码与响应片段"""
        ok, detail = send_webhook(self._channel("/fail"), self.payload)
        self.assertFalse(ok)
        self.assertIn("HTTP 500", detail)
        self.assertIn("boom", detail)

    def test_notifier_pushes_local_channel(self):
        """Notifier 队列按启用通道的配置推送本地服务, 并回写 success 状态"""
        channel = self._channel(
            payload_template={"title": "{{title}}", "body": "{{payload}}"}, secret="k")
        statuses = []
        done = threading.Event()

        def on_status(alert_id, status, result):
            statuses.append((alert_id, status, result))
            done.set()

        notifier = Notifier(lambda: [channel], status_cb=on_status, rate_limit=10)
        notifier.start()
        try:
            notifier.submit(7, self.payload)
            self.assertTrue(done.wait(5), "推送超时")
        finally:
            notifier.stop()
        self.assertEqual(statuses[0][0], 7)
        self.assertEqual(statuses[0][1], "success")
        self.assertIn("OK 测试通道: HTTP 200", statuses[0][2])
        sent = json.loads(self.received[0]["body"].decode("utf-8"))
        self.assertEqual(sent["title"], self.payload["title"])
        self.assertEqual(sent["body"], json.dumps(self.payload, ensure_ascii=False))


class LiveWebhookPushTest(unittest.TestCase):
    """集成测试: 读取数据库里已启用的 Webhook 通道, 真实推送到远端地址

    依赖本地 PostgreSQL 与可访问的远端 Webhook; 无数据库或无启用通道时自动跳过。
    """

    def test_notifier_pushes_configured_channel(self):
        try:
            import psycopg2
            from config import DB_CONFIG
            from monitor import store
        except Exception as exc:
            self.skipTest(f"无法加载数据库配置: {exc}")

        def get_db():
            return psycopg2.connect(**DB_CONFIG, connect_timeout=3)

        def release_db(conn):
            try:
                conn.close()
            except Exception:
                pass

        store.configure(get_db, release_db)
        try:
            channels = store.list_channels(enabled_only=True)
        except Exception as exc:
            self.skipTest(f"数据库不可用: {exc}")
        if not channels:
            self.skipTest("数据库中没有启用的 Webhook 通道")

        now_dt = datetime.now(timezone(timedelta(hours=8)))
        payload = {
            "event": "monitor_test",
            "level": "info",
            "title": "热门指数监控 Webhook 测试",
            "message": f"Notifier 队列真实推送测试 ({now_dt.strftime('%Y-%m-%d %H:%M:%S')})",
            "triggered_at": now_dt.isoformat(),
            "rule": {"type": "test", "name": "连通性测试"},
            "index": {"code": "000300", "name": "沪深300", "price": 4000.0, "pct": 0.0},
            "detail": {"test": True},
        }
        statuses = []
        done = threading.Event()

        def on_status(alert_id, status, result):
            statuses.append((alert_id, status, result))
            done.set()

        notifier = Notifier(lambda: channels, status_cb=on_status, rate_limit=10)
        notifier.start()
        try:
            notifier.submit(99, payload)
            self.assertTrue(done.wait(20), "远端 Webhook 推送超时")
        finally:
            notifier.stop()
        alert_id, status, result = statuses[0]
        self.assertEqual(alert_id, 99)
        self.assertEqual(status, "success", f"远端 Webhook 推送失败: {result}")


if __name__ == "__main__":
    unittest.main()
