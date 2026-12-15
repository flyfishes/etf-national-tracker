"""热门指数监控 — 页面与 API (Blueprint)"""
import json
import logging
import os
import queue
import threading
import time
from datetime import datetime, timedelta, timezone

from flask import Blueprint, Response, jsonify, request, send_from_directory

from config import FLASK_DEBUG, MONITOR_ENABLED

from . import store
from .engine import engine, is_trading_time, session_label
from .notifier import send_webhook
from .rules import rule_types

logger = logging.getLogger("monitor.api")

CST = timezone(timedelta(hours=8))
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATIC_MONITOR = os.path.join(PROJECT_ROOT, "static", "monitor")

bp = Blueprint("monitor_api", __name__)

_fetch_cache = {"ts": 0.0}


# ─── 工具 ────────────────────────────────────────────────────

def _json(payload, status=200):
    resp = jsonify(payload)
    resp.status_code = status
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _error(message, status=400):
    return _json({"error": message}, status)


def _body():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _bool(value, default=True):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).lower() in ("1", "true", "yes", "on")


def _int(value, default, minimum=0, maximum=86400):
    try:
        v = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(v, maximum))


def _normalize_symbol(code, symbol=None):
    symbol = (symbol or "").strip().lower()
    if symbol:
        return symbol
    code = (code or "").strip().lower()
    if code.startswith(("sh", "sz", "bj")):
        return code
    if code.startswith(("000", "880", "999")):
        return "sh" + code
    if code.startswith(("399", "159")):
        return "sz" + code
    if code.startswith(("4", "8", "9")):
        return "bj" + code
    return "sz" + code


def _clean_headers(headers):
    if not isinstance(headers, dict):
        return {}
    return {str(k): str(v) for k, v in headers.items() if str(k).strip()}


# ─── SSE 推送 ────────────────────────────────────────────────

class _StreamHub:
    """单后台线程向所有 SSE 连接广播变化, 避免前端轮询

    - 行情: 快照变化时推送 (交易时段约每 5 秒一次);
    - 状态: 每 15 秒补推一次 (服务端时间/会话状态/今日告警数);
    - 告警: 每 10 秒检查最新 ID, 有新增才通知页面拉取。
    """

    STATUS_INTERVAL = 15.0
    ALERT_CHECK_INTERVAL = 10.0

    def __init__(self):
        self._lock = threading.Lock()
        self._subs = set()
        self._thread = None
        self._last_snapshot = None
        self._last_alert_id = None

    def subscribe(self):
        q = queue.Queue(maxsize=16)
        with self._lock:
            self._subs.add(q)
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(
                    target=self._run, name="monitor-sse", daemon=True)
                self._thread.start()
        return q

    def unsubscribe(self, q):
        with self._lock:
            self._subs.discard(q)

    # ─── 数据组装 ───
    def snapshot_payload(self):
        items = engine.snapshot()
        # 引擎尚未取到行情时 (如非交易时段重启) 直取一次快照
        if not any(item.get("price") for item in items) and time.time() - _fetch_cache["ts"] > 10:
            _fetch_cache["ts"] = time.time()
            try:
                items = engine.fetch_once()
            except Exception:
                logger.exception("[monitor] 快照获取失败")
        return items

    def status_payload(self):
        status = engine.status()
        try:
            status["alerts_today"] = store.count_alerts_today()
        except Exception:
            status["alerts_today"] = None
        return status

    def _broadcast(self, event, data):
        message = {"event": event, "data": data}
        with self._lock:
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait(message)
            except queue.Full:
                pass

    def _run(self):
        last_status_at = 0.0
        last_alert_at = 0.0
        self._last_snapshot = None
        try:
            self._last_alert_id = store.latest_alert_id()
        except Exception:
            self._last_alert_id = None
        while True:
            with self._lock:
                if not self._subs:
                    break
            now = time.time()
            quotes = self.snapshot_payload()
            status = self.status_payload()
            key = tuple(
                (q.get("code"), q.get("updated_at"), q.get("price"),
                 q.get("minute_volume"), q.get("pct_1m"), q.get("pct_5m"))
                for q in quotes
            )
            if key != self._last_snapshot:
                self._last_snapshot = key
                last_status_at = now
                self._broadcast("snapshot", {"quotes": quotes, "status": status})
            elif now - last_status_at >= self.STATUS_INTERVAL:
                last_status_at = now
                self._broadcast("status", {"status": status})

            if now - last_alert_at >= self.ALERT_CHECK_INTERVAL:
                last_alert_at = now
                try:
                    alert_id = store.latest_alert_id()
                except Exception:
                    alert_id = self._last_alert_id
                if alert_id is not None and alert_id != self._last_alert_id:
                    self._last_alert_id = alert_id
                    self._broadcast("alerts", {"alerts_today": status.get("alerts_today")})

            time.sleep(1.0 if status.get("in_session") else 3.0)


_hub = _StreamHub()


def _sse(event, data):
    return "event: %s\ndata: %s\n\n" % (
        event, json.dumps(data, ensure_ascii=False, default=str))


@bp.route("/api/monitor/stream")
def api_stream():
    """SSE 实时推送: snapshot / status / alerts 三类事件"""
    def generate():
        q = _hub.subscribe()
        try:
            yield _sse("snapshot", {"quotes": _hub.snapshot_payload(),
                                    "status": _hub.status_payload()})
            while True:
                try:
                    message = q.get(timeout=15)
                except queue.Empty:
                    yield ": ping\n\n"
                    continue
                yield _sse(message["event"], message["data"])
        finally:
            _hub.unsubscribe(q)

    resp = Response(generate(), mimetype="text/event-stream")
    resp.headers["Cache-Control"] = "no-cache"
    resp.headers["X-Accel-Buffering"] = "no"
    return resp


# ─── 页面 ────────────────────────────────────────────────────

@bp.route("/monitor")
def monitor_page():
    return send_from_directory(STATIC_MONITOR, "index.html")


# ─── 引擎状态 / 行情 ─────────────────────────────────────────

@bp.route("/api/monitor/status")
def api_status():
    payload = engine.status()
    try:
        payload["alerts_today"] = store.count_alerts_today()
    except Exception:
        payload["alerts_today"] = None
    return _json(payload)


@bp.route("/api/monitor/quotes")
def api_quotes():
    items = engine.snapshot()
    # 引擎未启动或尚未轮询到行情时 (如非交易时段重启), 直取一次快照用于展示
    if not any(item.get("price") for item in items) and time.time() - _fetch_cache["ts"] > 10:
        _fetch_cache["ts"] = time.time()
        try:
            items = engine.fetch_once()
        except Exception:
            logger.exception("[monitor] 快照获取失败")
            items = []
    now_dt = datetime.now(CST)
    return _json({
        "data": items,
        "in_session": is_trading_time(now_dt),
        "session_label": session_label(now_dt),
        "server_time": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
    })


# ─── 监控指数 ────────────────────────────────────────────────

@bp.route("/api/monitor/indices", methods=["GET"])
def api_indices():
    return _json({"data": store.list_indices()})


@bp.route("/api/monitor/indices", methods=["POST"])
def api_index_create():
    data = _body()
    code = (data.get("code") or "").strip()
    name = (data.get("name") or "").strip()
    if not code or not name:
        return _error("code 与 name 必填")
    try:
        row = store.upsert_index(
            code=code,
            name=name,
            symbol=_normalize_symbol(code, data.get("symbol")),
            enabled=_bool(data.get("enabled"), True),
            sort_order=_int(data.get("sort_order"), 100, 0, 9999),
        )
    except Exception as exc:
        return _error(f"保存失败: {exc}", 500)
    engine.request_reload()
    return _json({"data": row}, 201)


@bp.route("/api/monitor/indices/<code>", methods=["PUT"])
def api_index_update(code):
    data = _body()
    fields = {}
    for key in ("name", "symbol", "enabled", "sort_order"):
        if key in data:
            fields[key] = data[key]
    if "enabled" in fields:
        fields["enabled"] = _bool(fields["enabled"], True)
    if "sort_order" in fields:
        fields["sort_order"] = _int(fields["sort_order"], 100, 0, 9999)
    try:
        row = store.update_index(code, fields)
    except Exception as exc:
        return _error(f"保存失败: {exc}", 500)
    if not row:
        return _error("指数不存在", 404)
    engine.request_reload()
    return _json({"data": row})


@bp.route("/api/monitor/indices/<code>", methods=["DELETE"])
def api_index_delete(code):
    try:
        deleted = store.delete_index(code)
    except Exception as exc:
        return _error(f"删除失败: {exc}", 500)
    if not deleted:
        return _error("指数不存在", 404)
    engine.request_reload()
    return _json({"ok": True})


# ─── 规则 ────────────────────────────────────────────────────

@bp.route("/api/monitor/rule-types")
def api_rule_types():
    return _json({"data": rule_types()})


@bp.route("/api/monitor/rules", methods=["GET"])
def api_rules():
    return _json({"data": store.list_rules()})


@bp.route("/api/monitor/rules", methods=["POST"])
def api_rule_create():
    data = _body()
    name = (data.get("name") or "").strip()
    rule_type = (data.get("type") or "").strip()
    params = data.get("params")
    types = {item["type"] for item in rule_types()}
    if not name:
        return _error("name 必填")
    if rule_type not in types:
        return _error("type 无效")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        return _error("params 必须是 JSON 对象")
    level = data.get("level") or "warn"
    if level not in store.LEVELS:
        return _error("level 必须是 info/warn/critical")
    try:
        row = store.create_rule(
            name=name, rule_type=rule_type, params=params, level=level,
            cooldown_sec=_int(data.get("cooldown_sec"), 300, 0, 86400),
            enabled=_bool(data.get("enabled"), True),
        )
    except Exception as exc:
        return _error(f"保存失败: {exc}", 500)
    engine.request_reload()
    return _json({"data": row}, 201)


@bp.route("/api/monitor/rules/<int:rule_id>", methods=["PUT"])
def api_rule_update(rule_id):
    data = _body()
    fields = {}
    if "name" in data:
        if not (data.get("name") or "").strip():
            return _error("name 不能为空")
        fields["name"] = data["name"].strip()
    if "params" in data:
        if not isinstance(data["params"], dict):
            return _error("params 必须是 JSON 对象")
        fields["params"] = data["params"]
    if "level" in data:
        if data["level"] not in store.LEVELS:
            return _error("level 必须是 info/warn/critical")
        fields["level"] = data["level"]
    if "cooldown_sec" in data:
        fields["cooldown_sec"] = _int(data["cooldown_sec"], 300, 0, 86400)
    if "enabled" in data:
        fields["enabled"] = _bool(data["enabled"], True)
    try:
        row = store.update_rule(rule_id, fields)
    except Exception as exc:
        return _error(f"保存失败: {exc}", 500)
    if not row:
        return _error("规则不存在", 404)
    engine.request_reload()
    return _json({"data": row})


@bp.route("/api/monitor/rules/<int:rule_id>", methods=["DELETE"])
def api_rule_delete(rule_id):
    try:
        deleted = store.delete_rule(rule_id)
    except Exception as exc:
        return _error(f"删除失败: {exc}", 500)
    if not deleted:
        return _error("规则不存在", 404)
    engine.request_reload()
    return _json({"ok": True})


# ─── Webhook 通道 ───────────────────────────────────────────

@bp.route("/api/monitor/channels", methods=["GET"])
def api_channels():
    return _json({"data": store.list_channels()})


def _clean_payload_template(value):
    """通道消息体模板: 空 -> None(默认 payload), 否则必须为 JSON 对象"""
    if value is None:
        return None, None
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return None, None
        try:
            value = json.loads(value)
        except ValueError:
            return None, "消息体模板不是合法 JSON"
    if value in (None, {}, ""):
        return None, None
    if not isinstance(value, dict):
        return None, "消息体模板必须是 JSON 对象"
    return value, None


def _channel_payload(data):
    url = (data.get("url") or "").strip()
    if not url.startswith(("http://", "https://")):
        return None, "url 必须以 http:// 或 https:// 开头"
    method = (data.get("method") or "POST").upper()
    if method not in ("POST", "PUT", "PATCH", "GET"):
        return None, "method 仅支持 POST/PUT/PATCH/GET"
    headers = _clean_headers(data.get("headers") or {})
    payload_template, err = _clean_payload_template(data.get("payload_template"))
    if err:
        return None, err
    return {
        "name": (data.get("name") or "").strip() or "Webhook",
        "url": url,
        "method": method,
        "headers": headers,
        "secret": (data.get("secret") or "").strip() or None,
        "payload_template": payload_template,
        "enabled": _bool(data.get("enabled"), True),
    }, None


@bp.route("/api/monitor/channels", methods=["POST"])
def api_channel_create():
    payload, err = _channel_payload(_body())
    if err:
        return _error(err)
    try:
        row = store.create_channel(**payload)
    except Exception as exc:
        return _error(f"保存失败: {exc}", 500)
    engine.request_reload()
    return _json({"data": row}, 201)


@bp.route("/api/monitor/channels/<int:channel_id>", methods=["PUT"])
def api_channel_update(channel_id):
    data = _body()
    payload, err = _channel_payload(data)
    if err:
        return _error(err)
    fields = {k: v for k, v in payload.items() if k != "name"}
    fields["name"] = payload["name"]
    try:
        row = store.update_channel(channel_id, fields)
    except Exception as exc:
        return _error(f"保存失败: {exc}", 500)
    if not row:
        return _error("通道不存在", 404)
    engine.request_reload()
    return _json({"data": row})


@bp.route("/api/monitor/channels/<int:channel_id>", methods=["DELETE"])
def api_channel_delete(channel_id):
    try:
        deleted = store.delete_channel(channel_id)
    except Exception as exc:
        return _error(f"删除失败: {exc}", 500)
    if not deleted:
        return _error("通道不存在", 404)
    engine.request_reload()
    return _json({"ok": True})


@bp.route("/api/monitor/channels/test", methods=["POST"])
def api_channel_test():
    data = _body()
    channel = None
    if data.get("id"):
        try:
            channel = next((c for c in store.list_channels() if c["id"] == int(data["id"])), None)
        except (TypeError, ValueError):
            channel = None
        if not channel:
            return _error("通道不存在", 404)
    else:
        payload, err = _channel_payload(data)
        if err:
            return _error(err)
        channel = payload
    now_dt = datetime.now(CST)
    test_payload = {
        "event": "monitor_test",
        "level": "info",
        "title": "热门指数监控 Webhook 测试",
        "message": f"这是一条来自 ETF 国家队看板的测试消息 ({now_dt.strftime('%Y-%m-%d %H:%M:%S')})",
        "triggered_at": now_dt.isoformat(),
        "rule": {"type": "test", "name": "连通性测试"},
        "index": {"code": "000300", "name": "沪深300", "price": 4000.0, "pct": 0.0},
        "detail": {"test": True},
    }
    ok, detail = send_webhook(channel, test_payload)
    body = {"ok": ok, "detail": detail}
    if not ok:
        # 失败时把远端状态码/响应片段带进 error, 前端 toast 可直接展示
        body["error"] = detail
    return _json(body, 200 if ok else 502)


# ─── 告警历史 ────────────────────────────────────────────────

@bp.route("/api/monitor/alerts")
def api_alerts():
    level = request.args.get("level") or None
    if level and level not in store.LEVELS:
        level = None
    index_code = (request.args.get("index") or "").strip() or None
    limit = _int(request.args.get("limit"), 100, 1, 500)
    return _json({"data": store.list_alerts(limit=limit, level=level, index_code=index_code)})


# ─── 注册 ────────────────────────────────────────────────────

def register_monitor(app, get_db, release_db):
    store.configure(get_db, release_db)
    app.register_blueprint(bp)
    try:
        store.ensure_schema()
    except Exception:
        logger.exception("[monitor] 初始化监控表失败")
    # 即使引擎未启动 (禁用/已有实例在跑), 也先加载一次配置供页面展示
    try:
        engine.reload_config()
    except Exception:
        logger.exception("[monitor] 初始化监控配置失败")
    # debug 重载模式下只在真正的工作进程启动引擎
    if MONITOR_ENABLED and (not FLASK_DEBUG
                            or os.environ.get("WERKZEUG_RUN_MAIN") == "true"):
        engine.start()
