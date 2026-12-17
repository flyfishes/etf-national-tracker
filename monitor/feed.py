"""行情抓取: 腾讯批量快照 + 腾讯分钟K, 失败回退新浪快照

- 快照: 腾讯 https://qt.gtimg.cn/q=sh000001,sz399001 (GBK)
- 回退: 新浪 https://hq.sinajs.cn/list=...  (需 Referer)
- 分钟K: 腾讯 https://ifzq.gtimg.cn/appstock/app/kline/mkline?param=sh000300,m1,,60
  仅用于启动时回填分钟量能基线, 失败不影响主流程。
"""
import logging
import re
from datetime import datetime, timedelta, timezone

import requests

logger = logging.getLogger("monitor.feed")

CST = timezone(timedelta(hours=8))

QQ_QUOTE_URL = "https://qt.gtimg.cn/q="
SINA_QUOTE_URL = "https://hq.sinajs.cn/list="
QQ_MINUTE_URL = "https://ifzq.gtimg.cn/appstock/app/kline/mkline?param=%s,m1,,%d"

QQ_HEADERS = {"User-Agent": "Mozilla/5.0", "Referer": "https://gu.qq.com/"}
SINA_HEADERS = {"User-Agent": "Mozilla/5.0", "Referer": "https://finance.sina.com.cn/"}

# 行情源直连, 忽略系统/环境代理
_HTTP = requests.Session()
_HTTP.trust_env = False

_TS_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})$")


def _f(value, default=None):
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    return v


def _parse_ts(raw):
    """腾讯 yyyymmddHHMMSS -> (date, minute, quote_time)"""
    raw = (raw or "").strip()
    m = _TS_RE.match(raw)
    if not m:
        now = datetime.now(CST)
        return now.date().isoformat(), now.strftime("%H:%M"), now.strftime("%Y-%m-%d %H:%M:%S")
    y, mo, d, hh, mi, ss = m.groups()
    return (f"{y}-{mo}-{d}", f"{hh}:{mi}", f"{y}-{mo}-{d} {hh}:{mi}:{ss}")


def _pack(symbol, name, code, price, prev_close, open_, high, low, volume, amount,
          date, minute, quote_time, source):
    prev_close = prev_close if prev_close else None
    change = (price - prev_close) if (price is not None and prev_close) else None
    pct = (change / prev_close * 100) if (change is not None and prev_close) else None
    return {
        "symbol": symbol,
        "code": code,
        "name": name,
        "price": price,
        "prev_close": prev_close,
        "open": open_,
        "high": high,
        "low": low,
        "volume": volume,       # 手
        "amount": amount,       # 元
        "change": round(change, 3) if change is not None else None,
        "pct": round(pct, 3) if pct is not None else None,
        "date": date,
        "minute": minute,
        "quote_time": quote_time,
        "source": source,
    }


def fetch_quotes(symbols, timeout=6):
    """批量快照 {symbol: quote}; 腾讯失败时回退新浪, 均失败返回 {}"""
    syms = []
    for s in symbols:
        s = (s or "").strip()
        if s and s not in syms:
            syms.append(s)
    if not syms:
        return {}
    try:
        quotes = _fetch_qq_quotes(syms, timeout)
        if quotes:
            return quotes
    except Exception as exc:
        logger.warning("[feed] 腾讯快照失败: %s", exc)
    try:
        return _fetch_sina_quotes(syms, timeout)
    except Exception as exc:
        logger.warning("[feed] 新浪快照失败: %s", exc)
    return {}


def _fetch_qq_quotes(syms, timeout):
    resp = _HTTP.get(QQ_QUOTE_URL + ",".join(syms), headers=QQ_HEADERS, timeout=timeout)
    resp.raise_for_status()
    text = resp.content.decode("gbk", "ignore")
    out = {}
    for line in text.split(";"):
        line = line.strip()
        if not line.startswith("v_"):
            continue
        head, _, payload = line.partition("=")
        symbol = head[2:].strip()
        fields = payload.strip().strip('"').split("~")
        if len(fields) < 38:
            continue
        price = _f(fields[3])
        if price is None or price <= 0:
            continue
        date, minute, quote_time = _parse_ts(fields[30])
        amount_wan = _f(fields[37], 0.0) or 0.0
        out[symbol] = _pack(
            symbol=symbol,
            name=fields[1] or symbol,
            code=fields[2] or symbol[2:],
            price=price,
            prev_close=_f(fields[4]),
            open_=_f(fields[5]),
            high=_f(fields[33]),
            low=_f(fields[34]),
            volume=_f(fields[6], 0.0) or 0.0,
            amount=round(amount_wan * 1e4, 2),
            date=date, minute=minute, quote_time=quote_time, source="tencent",
        )
    return out


def _fetch_sina_quotes(syms, timeout):
    resp = _HTTP.get(SINA_QUOTE_URL + ",".join(syms), headers=SINA_HEADERS, timeout=timeout)
    resp.raise_for_status()
    text = resp.content.decode("gbk", "ignore")
    out = {}
    for line in text.split(";"):
        line = line.strip()
        if not line.startswith("var hq_str_"):
            continue
        head, _, payload = line.partition("=")
        symbol = head[len("var hq_str_"):].strip()
        fields = payload.strip().strip('"').split(",")
        if len(fields) < 32:
            continue
        price = _f(fields[3])
        if price is None or price <= 0:
            continue
        date = fields[30] or ""
        minute = (fields[31] or "")[:5]
        quote_time = f"{date} {fields[31]}" if date else ""
        out[symbol] = _pack(
            symbol=symbol,
            name=fields[0] or symbol,
            code=symbol[2:],
            price=price,
            prev_close=_f(fields[2]),
            open_=_f(fields[1]),
            high=_f(fields[4]),
            low=_f(fields[5]),
            volume=_f(fields[8], 0.0) or 0.0,
            amount=_f(fields[9], 0.0) or 0.0,
            date=date, minute=minute, quote_time=quote_time, source="sina",
        )
    return out


def fetch_minute_bars(symbol, count=240, timeout=6):
    """腾讯 1 分钟K: [{date, minute, close, volume}], 失败返回 []"""
    try:
        resp = _HTTP.get(QQ_MINUTE_URL % (symbol, count), headers=QQ_HEADERS, timeout=timeout)
        resp.raise_for_status()
        data = ((resp.json() or {}).get("data") or {}).get(symbol) or {}
        rows = data.get("m1") or []
        out = []
        for row in rows:
            try:
                raw = str(row[0])
                if len(raw) < 12:
                    continue
                close = _f(row[2])
                if close is None:
                    continue
                volume = _f(row[5], 0.0) or 0.0
                out.append({
                    "date": f"{raw[0:4]}-{raw[4:6]}-{raw[6:8]}",
                    "minute": f"{raw[8:10]}:{raw[10:12]}",
                    "close": close,
                    "volume": volume,
                })
            except (IndexError, TypeError, ValueError):
                continue
        return out
    except Exception as exc:
        logger.warning("[feed] 分钟K获取失败 %s: %s", symbol, exc)
        return []


def fetch_minute_volumes(symbol, count=60, timeout=6):
    """腾讯 1 分钟K 成交量 [(minute, volume)], 用于回填量能基线; 失败返回 []"""
    return [(bar["minute"], bar["volume"])
            for bar in fetch_minute_bars(symbol, count=count, timeout=timeout)]
