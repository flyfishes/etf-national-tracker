"""监控引擎: 交易时段轮询 / 规则热加载 / 冷却去重 / 单实例文件锁"""
import atexit
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from config import (MONITOR_ALERT_RATE_LIMIT, MONITOR_PID_FILE,
                    MONITOR_POLL_SECONDS, MONITOR_RULE_RELOAD_SECONDS)

from . import feed, store
from .notifier import Notifier, build_payload
from .rules import get_rule_class
from .state import IndexState, sample_spark

logger = logging.getLogger("monitor.engine")

CST = timezone(timedelta(hours=8))
SESSIONS = ((9 * 60 + 15, 11 * 60 + 30), (13 * 60, 15 * 60))


def is_trading_time(dt=None):
    """A 股交易时段 (含 9:15 集合竞价): 工作日 9:15-11:30 / 13:00-15:00"""
    dt = dt or datetime.now(CST)
    if dt.weekday() >= 5:
        return False
    minutes = dt.hour * 60 + dt.minute
    return any(start <= minutes <= end for start, end in SESSIONS)


def session_label(dt=None):
    dt = dt or datetime.now(CST)
    if dt.weekday() >= 5:
        return "周末休市"
    minutes = dt.hour * 60 + dt.minute
    if is_trading_time(dt):
        return "交易中"
    if 11 * 60 + 30 < minutes < 13 * 60:
        return "午间休市"
    if minutes < SESSIONS[0][0]:
        return "盘前"
    return "已收盘"


class MonitorEngine:
    def __init__(self):
        self._stop = threading.Event()
        self._thread = None
        self._config_lock = threading.Lock()
        self._reload_requested = False

        self.indices = []
        self.rules = []
        self.channels = []
        self.states = {}
        self.latest = {}

        self._loaded_at = 0.0
        self._cooldown = {}
        self._dedupe = {}

        self.last_poll = None
        self.last_error = None
        self.poll_count = 0
        self.started_at = None
        self.pid = None

        self._lock_handle = None
        self._notifier = Notifier(
            channels_provider=lambda: self.channels,
            status_cb=store.update_alert_push,
            rate_limit=MONITOR_ALERT_RATE_LIMIT,
        )

    # ─── 生命周期 ────────────────────────────────────────────
    def start(self):
        if self._thread and self._thread.is_alive():
            return False
        if not self._acquire_lock():
            logger.warning("[monitor] 已有监控进程在运行 (PID 文件被锁定): %s", MONITOR_PID_FILE)
            return False
        try:
            store.ensure_schema()
        except Exception:
            logger.exception("[monitor] 建表失败, 引擎继续启动并自动重试")
        self._stop.clear()
        self._notifier.start()
        self._thread = threading.Thread(target=self._run, name="monitor-engine", daemon=True)
        self._thread.start()
        self.started_at = datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S")
        self.pid = os.getpid()
        atexit.register(self.stop)
        logger.info("[monitor] 引擎已启动 pid=%s 轮询=%ss", self.pid, MONITOR_POLL_SECONDS)
        return True

    def stop(self):
        self._stop.set()
        try:
            self._notifier.stop()
        except Exception:
            pass
        thread = self._thread
        if thread and thread.is_alive():
            thread.join(timeout=5)
        self._thread = None
        self._release_lock()

    def request_reload(self):
        self._reload_requested = True

    # ─── 单实例文件锁 ────────────────────────────────────────
    def _acquire_lock(self):
        path = MONITOR_PID_FILE
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            handle = open(path, "a+", encoding="utf-8")
        except OSError:
            logger.exception("[monitor] 无法创建 PID 文件 %s", path)
            return False
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return False
        handle.seek(0)
        handle.truncate()
        handle.write(str(os.getpid()))
        handle.flush()
        self._lock_handle = handle
        return True

    def _release_lock(self):
        handle = self._lock_handle
        if not handle:
            return
        self._lock_handle = None
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            handle.close()
        except OSError:
            pass
        try:
            os.remove(MONITOR_PID_FILE)
        except OSError:
            pass

    # ─── 配置热加载 ──────────────────────────────────────────
    def reload_config(self):
        with self._config_lock:
            self.indices = store.list_indices()
            rules = []
            for row in store.list_rules(enabled_only=True):
                cls = get_rule_class(row.get("type"))
                if cls is None:
                    logger.warning("[monitor] 未知规则类型: %s", row.get("type"))
                    continue
                rules.append(cls.from_row(row))
            self.rules = rules
            self.channels = store.list_channels(enabled_only=True)
            codes = {item["code"] for item in self.indices}
            for code in list(self.states):
                if code not in codes:
                    self.states.pop(code, None)
            for code in list(self.latest):
                if code not in codes:
                    self.latest.pop(code, None)
            self._loaded_at = time.time()
            self._reload_requested = False

    # ─── 主循环 ──────────────────────────────────────────────
    def _run(self):
        logger.info("[monitor] 轮询线程启动")
        while not self._stop.is_set():
            started = time.time()
            try:
                if (self._reload_requested
                        or time.time() - self._loaded_at >= MONITOR_RULE_RELOAD_SECONDS):
                    self.reload_config()
                if not is_trading_time():
                    self._stop.wait(30)
                    continue
                self._poll_once()
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                logger.exception("[monitor] 轮询异常")
                self._stop.wait(3)
            elapsed = time.time() - started
            self._stop.wait(max(0.5, MONITOR_POLL_SECONDS - elapsed))
        logger.info("[monitor] 轮询线程退出")

    def _poll_once(self):
        symbols = [item["symbol"] for item in self.indices if item.get("enabled")]
        if not symbols:
            raise RuntimeError("未配置启用的监控指数")
        quotes = feed.fetch_quotes(symbols)
        now = time.time()
        now_dt = datetime.now(CST)
        self.poll_count += 1
        self.last_poll = now_dt.strftime("%Y-%m-%d %H:%M:%S")
        if not quotes:
            raise RuntimeError("行情获取失败 (腾讯/新浪均无数据)")
        self.last_error = None
        today = now_dt.date().isoformat()

        for index in self.indices:
            if not index.get("enabled"):
                continue
            quote = quotes.get(index["symbol"])
            if not quote:
                continue
            state = self.states.get(index["code"])
            if state is None:
                state = self.states[index["code"]] = IndexState()
            tick = state.update(quote, now)

            # 当日首次: 用分钟K回填量能基线与分时图底色 (失败则 60 秒后重试)
            if state.seeded_day != quote.get("date") and now - state.seed_attempted_at > 60:
                state.seed_attempted_at = now
                bars = feed.fetch_minute_bars(index["symbol"])
                day_bars = [b for b in bars if b.get("date") == quote.get("date")]
                if day_bars:
                    volumes = [(b["minute"], b["volume"]) for b in day_bars]
                    current_minute = quote.get("minute")
                    current_volume = None
                    if volumes[-1][0] == current_minute:
                        current_volume = volumes[-1][1]
                    state.seed_minutes(volumes, current_minute=current_minute,
                                       current_volume=current_volume,
                                       cumulative_volume=quote.get("volume"))
                    state.seed_spark([b["close"] for b in day_bars])
                    state.seeded_day = quote.get("date")

            self.latest[index["code"]] = {
                "code": index["code"],
                "name": index["name"],
                "symbol": index["symbol"],
                "source": quote.get("source"),
                "price": quote.get("price"),
                "prev_close": quote.get("prev_close"),
                "open": quote.get("open"),
                "high": quote.get("high"),
                "low": quote.get("low"),
                "volume": quote.get("volume"),
                "amount": quote.get("amount"),
                "change": quote.get("change"),
                "pct": quote.get("pct"),
                "date": quote.get("date"),
                "minute": quote.get("minute"),
                "quote_time": quote.get("quote_time"),
                "stale": quote.get("date") != today,
                "pct_1m": tick.get("pct_1m"),
                "pct_5m": tick.get("pct_5m"),
                "day_high": state.day_high,
                "day_low": state.day_low,
                "minute_volume": tick.get("minute_volume"),
                "updated_at": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
                "spark": state.spark(),
            }

            # 非今日行情 (节假日/收盘后残留) 不参与规则判定
            if quote.get("date") != today:
                continue
            ctx = SimpleNamespace(quote=quote, state=state, tick=tick, now=now)
            for rule in list(self.rules):
                try:
                    signal = rule.evaluate(ctx)
                except Exception:
                    logger.exception("[monitor] 规则执行异常 %s", rule.type)
                    continue
                if signal:
                    self._handle_signal(rule, index, quote, signal, now)

    def _handle_signal(self, rule, index, quote, signal, now):
        key = (rule.id, index["code"])
        if now - self._cooldown.get(key, 0.0) < rule.cooldown_sec:
            return
        dedupe = getattr(signal, "dedupe", "") or ""
        if dedupe and self._dedupe.get(key) == dedupe:
            return
        self._cooldown[key] = now
        if dedupe:
            self._dedupe[key] = dedupe

        triggered_at = datetime.now(CST)
        alert = {
            "rule_id": rule.id,
            "rule_name": rule.name,
            "rule_type": rule.type,
            "index_code": index["code"],
            "index_name": index["name"],
            "level": signal.level or rule.level,
            "title": f"{index['name']} {signal.title}",
            "message": signal.message,
            "payload": {
                "rule": {"type": rule.type, "name": rule.name},
                "index": {
                    "code": index["code"], "name": index["name"],
                    "price": quote.get("price"), "pct": quote.get("pct"),
                },
                "detail": signal.detail,
            },
            "price": quote.get("price"),
            "pct": quote.get("pct"),
            "triggered_at": triggered_at,
        }
        try:
            alert_id = store.insert_alert(alert)
        except Exception:
            logger.exception("[monitor] 告警入库失败")
            return
        self._notifier.submit(alert_id, build_payload(alert))
        logger.info("[monitor] 触发告警 %s: %s", alert_id, alert["title"])

    # ─── 查询接口 ────────────────────────────────────────────
    def snapshot(self):
        """当前指数行情卡片数据 (按配置顺序)"""
        items = []
        for index in self.indices:
            item = self.latest.get(index["code"])
            if item:
                items.append(dict(item))
            else:
                items.append({
                    "code": index["code"], "name": index["name"],
                    "symbol": index["symbol"], "price": None, "pct": None,
                    "spark": [],
                })
        return items

    def fetch_once(self):
        """页面在引擎尚未取到行情时 (如非交易时段重启) 拉一次快照用于展示"""
        if self.latest:
            return self.snapshot()
        symbols = [item["symbol"] for item in self.indices if item.get("enabled")]
        if not symbols:
            return []
        quotes = feed.fetch_quotes(symbols)
        now_dt = datetime.now(CST)
        today = now_dt.date().isoformat()

        # 并发拉取各指数分钟K, 用于回填分时图 (刷新/重启后不使用内存采样窗口时也有走势)
        enabled = [item for item in self.indices if item.get("enabled") and item.get("symbol")]
        bars_by_code = {}
        if enabled:
            with ThreadPoolExecutor(max_workers=min(6, len(enabled))) as pool:
                futures = {
                    pool.submit(feed.fetch_minute_bars, item["symbol"]): item["code"]
                    for item in enabled
                }
                for future, code in futures.items():
                    try:
                        bars_by_code[code] = future.result()
                    except Exception:
                        bars_by_code[code] = []

        for index in self.indices:
            quote = quotes.get(index["symbol"])
            if not quote:
                continue
            bars = bars_by_code.get(index["code"]) or []
            closes = [b["close"] for b in bars if b.get("date") == quote.get("date")]
            self.latest[index["code"]] = {
                "code": index["code"], "name": index["name"], "symbol": index["symbol"],
                "source": quote.get("source"), "price": quote.get("price"),
                "prev_close": quote.get("prev_close"), "open": quote.get("open"),
                "high": quote.get("high"), "low": quote.get("low"),
                "volume": quote.get("volume"), "amount": quote.get("amount"),
                "change": quote.get("change"), "pct": quote.get("pct"),
                "date": quote.get("date"), "minute": quote.get("minute"),
                "quote_time": quote.get("quote_time"),
                "stale": quote.get("date") != today,
                "pct_1m": None, "pct_5m": None,
                "day_high": quote.get("high"), "day_low": quote.get("low"),
                "minute_volume": None,
                "updated_at": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
                "spark": sample_spark(closes),
            }
        return self.snapshot()

    def status(self):
        now_dt = datetime.now(CST)
        return {
            "running": bool(self._thread and self._thread.is_alive()),
            "pid": self.pid,
            "started_at": self.started_at,
            "in_session": is_trading_time(now_dt),
            "session_label": session_label(now_dt),
            "poll_seconds": MONITOR_POLL_SECONDS,
            "last_poll": self.last_poll,
            "poll_count": self.poll_count,
            "last_error": self.last_error,
            "index_count": len(self.indices),
            "enabled_index_count": sum(1 for i in self.indices if i.get("enabled")),
            "rule_count": len(self.rules),
            "channel_count": len(self.channels),
            "server_time": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
        }


engine = MonitorEngine()
