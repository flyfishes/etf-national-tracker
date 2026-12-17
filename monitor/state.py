"""单指数运行时状态: 价格滑动窗口 / 日内高低 / 分钟成交量基线"""
import time
from collections import deque
from datetime import datetime, timedelta, timezone

CST = timezone(timedelta(hours=8))

WINDOW_MAXLEN = 12000     # 5 秒采样约可覆盖一个交易日
COMPLETED_MAXLEN = 60     # 保留最近 60 个已完成分钟
MINUTE_GAP_LIMIT = 2      # 分钟跳变超过该值 (午休/停牌) 不视为连续分钟
OPEN_NOISE_MINUTES = 5    # 集合竞价 + 开盘后前 N 分钟不纳入量能统计 (开盘波动过滤)


def _minute_number(minute):
    """'09:35' -> 575"""
    try:
        hh, mm = str(minute).split(":")[:2]
        return int(hh) * 60 + int(mm)
    except (TypeError, ValueError):
        return None


def is_open_noise_minute(minute, open_noise_minutes=OPEN_NOISE_MINUTES):
    """集合竞价(含盘前)及开盘后前 N 分钟: 不参与放量基线, 也不触发放量告警"""
    no = _minute_number(minute)
    if no is None:
        return False
    return no < 9 * 60 + 30 + max(int(open_noise_minutes), 0)


def sample_spark(values, points=120):
    """把价格序列等距抽样为不超过 points 个点"""
    if not values:
        return []
    step = max(1, len(values) // points)
    sampled = list(values)[::step]
    if sampled[-1] != values[-1]:
        sampled.append(values[-1])
    return [round(float(v), 3) for v in sampled]


class IndexState:
    def __init__(self):
        self.reset_day(None)

    def reset_day(self, day):
        self.day = day
        self.window = deque(maxlen=WINDOW_MAXLEN)   # [(ts, price)]
        self.spark_seed = []                         # 分钟K收盘价序列 (分时图回填)
        self.day_high = None
        self.day_low = None
        self.prev_close = None
        self.open = None
        self.source = None
        self.minute_key = None
        self.minute_start_volume = None
        self.completed = deque(maxlen=COMPLETED_MAXLEN)
        self.last_quote = None
        self.seed_attempted_at = 0.0
        self.seeded_day = None

    # ─── 数据更新 ────────────────────────────────────────────
    def update(self, quote, now=None):
        """写入一条快照并返回本次 tick 的派生信息 (供规则使用)"""
        now = now or time.time()
        day = quote.get("date") or datetime.now(CST).date().isoformat()
        if day != self.day:
            self.reset_day(day)

        price = quote.get("price")
        if price is None:
            return {}
        info = {"new_high": False, "new_low": False, "pct_1m": None, "pct_5m": None,
                "completed_minute": None, "completed_volume": None,
                "minute_reset": False, "minute_volume": 0.0}

        # 窗口内阶段涨跌幅 (基于采样时间戳, 与轮询间隔无关)
        for seconds, key in ((60, "pct_1m"), (300, "pct_5m")):
            base = self.price_ago(now - seconds)
            if base:
                info[key] = round((price - base) / base * 100, 4)

        self.prev_close = quote.get("prev_close") or self.prev_close
        if self.open is None:
            self.open = quote.get("open")

        # 日内高低 (突破判定基于突破前的高点)
        if self.day_high is None or price > self.day_high + 1e-9:
            info["new_high"] = self.day_high is not None
            info["prev_high"] = self.day_high
        if self.day_low is None or price < self.day_low - 1e-9:
            info["new_low"] = self.day_low is not None
            info["prev_low"] = self.day_low
        high = quote.get("high") or price
        low = quote.get("low") or price
        self.day_high = max([v for v in (self.day_high, high, price) if v is not None])
        self.day_low = min([v for v in (self.day_low, low, price) if v is not None])

        # 分钟成交量: 累计量差分得到每分钟成交量
        source = quote.get("source")
        vol = quote.get("volume")
        minute = quote.get("minute")
        if source != self.source:
            # 行情源切换 (腾讯/新浪) 时累计量口径可能不同, 重置分钟跟踪
            self.source = source
            self.minute_key = None
            self.minute_start_volume = None
        if vol is None or minute is None:
            self.window.append((now, price))
            self.last_quote = quote
            return info
        if self.minute_start_volume is not None and vol < self.minute_start_volume:
            self.minute_key = None
            self.minute_start_volume = None
        if self.minute_key is None:
            self.minute_key = minute
            self.minute_start_volume = vol
        elif minute != self.minute_key:
            prev_vol = max(vol - (self.minute_start_volume or 0.0), 0.0)
            cur_no = _minute_number(minute)
            prev_no = _minute_number(self.minute_key)
            continuous = (cur_no is not None and prev_no is not None
                          and 0 < cur_no - prev_no <= MINUTE_GAP_LIMIT)
            if continuous:
                # 竞价/开盘初期分钟量能波动大, 不写入基线
                if prev_vol > 0 and not is_open_noise_minute(self.minute_key):
                    self.completed.append(prev_vol)
                info["completed_minute"] = self.minute_key
                info["completed_volume"] = prev_vol
            else:
                info["minute_reset"] = True
            self.minute_key = minute
            self.minute_start_volume = vol
        info["minute_volume"] = max(vol - (self.minute_start_volume or 0.0), 0.0)

        self.window.append((now, price))
        self.last_quote = quote
        return info

    # ─── 查询 ────────────────────────────────────────────────
    def price_ago(self, target_ts):
        """窗口内不晚于 target_ts 的最近价格; 无足够历史返回 None"""
        for ts, price in reversed(self.window):
            if ts <= target_ts:
                return price
        return None

    def baseline(self, lookback=20, exclude_completed=None):
        """最近 lookback 个已完成分钟的平均成交量"""
        hist = list(self.completed)
        if exclude_completed is not None and hist:
            hist = hist[:-exclude_completed]
        hist = [v for v in hist[-lookback:] if v is not None]
        if not hist:
            return None
        return sum(hist) / len(hist)

    def seed_spark(self, prices):
        """用分钟K收盘价回填分时图底图 (不参与规则判定)"""
        self.spark_seed = [float(p) for p in prices if p is not None]

    def spark(self, points=120):
        """价格迷你走势 (分钟K底色 + 实时采样, 抽样)"""
        live = [p for _, p in self.window]
        values = list(self.spark_seed) + live
        if not values:
            return []
        return sample_spark(values, points)

    def seed_minutes(self, volumes, current_minute=None, current_volume=None,
                     cumulative_volume=None):
        """用分钟K回填已完成分钟量能; current_minute 为当前未完成分钟

        volumes: [(minute, volume)] 升序
        """
        if not volumes:
            return 0
        self.completed.clear()
        for minute, volume in volumes:
            if current_minute and minute == current_minute:
                continue
            if is_open_noise_minute(minute):
                continue
            if volume is not None and volume > 0:
                self.completed.append(float(volume))
        if current_minute:
            self.minute_key = current_minute
            if (current_volume is not None and cumulative_volume is not None):
                self.minute_start_volume = max(cumulative_volume - current_volume, 0.0)
            else:
                self.minute_start_volume = cumulative_volume or 0.0
        return len(self.completed)
