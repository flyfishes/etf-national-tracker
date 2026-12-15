"""Webhook 推送: 通用 JSON POST + 可选 HMAC-SHA256 签名 + 失败退避重试

- 消息体默认直接发送告警 payload, 也可按通道配置 payload_template 模板转换;
- 推送在独立线程中执行, 不阻塞行情轮询;
- 全局限流 (默认 10 条/分钟), 超限任务延后执行;
- 失败重试 3 次, 退避 1 / 5 / 15 分钟, 结果回写 monitor_alert。
"""
import hashlib
import hmac
import json
import logging
import re
import threading
import time
from collections import deque

import requests

logger = logging.getLogger("monitor.notifier")

RETRY_BACKOFF = (60, 300, 900)
MAX_RETRIES = len(RETRY_BACKOFF)
RATE_WINDOW = 60.0

_HTTP = requests.Session()
_HTTP.trust_env = False


def build_payload(alert):
    """告警 -> Webhook JSON"""
    triggered_at = alert.get("triggered_at")
    if hasattr(triggered_at, "isoformat"):
        triggered_at = triggered_at.isoformat()
    payload = dict(alert.get("payload") or {})
    payload.update({
        "event": "market_anomaly",
        "level": alert.get("level"),
        "title": alert.get("title"),
        "message": alert.get("message"),
        "triggered_at": triggered_at,
    })
    return payload


_PLACEHOLDER = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")


def _resolve(payload, path):
    """按点路径从 payload 取值; {{payload}} 返回整个 payload, 缺失返回 None"""
    if path == "payload":
        return payload
    cur = payload
    for key in path.split("."):
        if isinstance(cur, dict) and key in cur:
            cur = cur[key]
        else:
            return None
    return cur


def _to_text(value):
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


def _render(value, payload):
    if isinstance(value, dict):
        return {k: _render(v, payload) for k, v in value.items()}
    if isinstance(value, list):
        return [_render(v, payload) for v in value]
    if not isinstance(value, str):
        return value
    whole = _PLACEHOLDER.fullmatch(value)
    if whole:
        # 整串仅一个占位符: 对象/数组转 JSON 字符串, 其他标量保留原类型
        resolved = _resolve(payload, whole.group(1))
        if isinstance(resolved, (dict, list)):
            return _to_text(resolved)
        return resolved
    return _PLACEHOLDER.sub(lambda m: _to_text(_resolve(payload, m.group(1))), value)


def build_message(payload, template=None):
    """按通道模板生成消息体; 模板为空时保持默认 payload 不变"""
    if not template:
        return payload
    return _render(template, payload)


def send_webhook(channel, payload, timeout=8):
    """发送到单个通道, 返回 (ok, 描述)"""
    name = channel.get("name") or channel.get("url") or "webhook"
    url = channel.get("url")
    if not url:
        return False, f"{name}: 未配置 URL"
    method = (channel.get("method") or "POST").upper()
    headers = dict(channel.get("headers") or {})
    headers.setdefault("Content-Type", "application/json")
    headers.setdefault("User-Agent", "etf-national-tracker-monitor/1.0")
    message = build_message(payload, channel.get("payload_template"))
    body = json.dumps(message, ensure_ascii=False).encode("utf-8")
    secret = channel.get("secret")
    if secret:
        digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
        headers["X-Signature"] = f"sha256={digest}"
        headers["X-Monitor-Event"] = str(payload.get("event") or "")
    try:
        if method in ("GET", "DELETE"):
            resp = _HTTP.request(method, url, headers=headers, timeout=timeout)
        else:
            resp = _HTTP.request(method, url, data=body, headers=headers, timeout=timeout)
    except Exception as exc:
        return False, f"{name}: {type(exc).__name__} {exc}"
    ok = 200 <= resp.status_code < 300
    detail = f"{name}: HTTP {resp.status_code}"
    if not ok:
        detail += f" {resp.text[:200]}"
    return ok, detail


class Notifier:
    """异步推送队列"""

    def __init__(self, channels_provider, status_cb=None, rate_limit=10):
        self._channels_provider = channels_provider
        self._status_cb = status_cb
        self._rate_limit = max(int(rate_limit or 0), 1)
        self._tasks = []
        self._sent_times = deque()
        self._cv = threading.Condition()
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="monitor-notifier", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        with self._cv:
            self._cv.notify_all()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3)
        self._thread = None

    def submit(self, alert_id, payload):
        task = {"alert_id": alert_id, "payload": payload,
                "attempts": 0, "next_at": time.time(), "results": []}
        with self._cv:
            self._tasks.append(task)
            self._cv.notify()

    # ─── 内部 ────────────────────────────────────────────────
    def _allow(self, now):
        while self._sent_times and now - self._sent_times[0] > RATE_WINDOW:
            self._sent_times.popleft()
        return len(self._sent_times) < self._rate_limit

    def _run(self):
        while not self._stop.is_set():
            task = None
            with self._cv:
                while not self._tasks and not self._stop.is_set():
                    self._cv.wait(1.0)
                if self._stop.is_set():
                    break
                task = min(self._tasks, key=lambda t: t["next_at"])
                wait = task["next_at"] - time.time()
                if wait > 0:
                    self._cv.wait(wait)
                    continue
                self._tasks.remove(task)
            try:
                self._process(task)
            except Exception:
                # 单条任务异常不应终止推送线程
                logger.exception("[notifier] 推送任务异常 alert=%s", task.get("alert_id"))
                self._report(task.get("alert_id"), "failed", "推送任务内部异常")

    def _requeue(self, task):
        with self._cv:
            self._tasks.append(task)
            self._cv.notify()

    def _report(self, alert_id, status, result):
        if not self._status_cb:
            return
        try:
            self._status_cb(alert_id, status, result)
        except Exception:
            logger.exception("[notifier] 推送结果回写失败 alert=%s", alert_id)

    def _process(self, task):
        now = time.time()
        if not self._allow(now):
            task["next_at"] = now + 6
            self._requeue(task)
            return
        channels = self._channels_provider() or []
        if not channels:
            self._report(task["alert_id"], "no_channel", "未配置启用的 Webhook 通道")
            return
        self._sent_times.append(now)
        ok_count = 0
        for channel in channels:
            ok, detail = send_webhook(channel, task["payload"])
            if ok:
                ok_count += 1
            task["results"].append(("OK " if ok else "FAIL ") + detail)

        total = len(channels)
        if ok_count == total:
            self._report(task["alert_id"], "success", "; ".join(task["results"]))
            return
        status = "partial" if ok_count else "failed"
        if task["attempts"] < MAX_RETRIES:
            task["attempts"] += 1
            task["next_at"] = time.time() + RETRY_BACKOFF[task["attempts"] - 1]
            logger.warning("[notifier] 推送失败 (%s), 第 %s 次重试已排期",
                           status, task["attempts"])
            self._requeue(task)
            return
        self._report(task["alert_id"], status, "; ".join(task["results"]))
