"""
ETF 资金流看板 — 独立 API (Blueprint: /flow)

与现有国家队看板完全独立的接口与页面:
- 页面      /flow
- 总览      /flow/api/overview?include_t0=0
- 六档预警  /flow/api/alerts?type=day|week|month|quarter|year|abs
- 搜索      /flow/api/etf?q=
- 单只详情  /flow/api/etf/<code>?range=1y|3y|all
- 热门基准  /flow/api/benchmark/hot
- 基准详情  /flow/api/benchmark/<code>?range=1y|3y|all

说明:
- 份额 (flow_etf_share) 为权威数据, 沪深两市均可回填近 3 年;
- 行情 (flow_etf_quote) 为采集日快照, 用于规模与资金流估算 (Δ份额 × 最新收盘价);
- 资金流为估算值, 单位: 元。
"""
import os
import time
from datetime import date, datetime, timedelta, timezone

import requests
from flask import Blueprint, request, send_from_directory

bp = Blueprint("flow_api", __name__, url_prefix="/flow")

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
STATIC_FLOW = os.path.join(PROJECT_ROOT, "static", "flow")

FLOW_KEYS = ("day", "week", "month", "quarter", "year", "abs")
RANGE_DAYS = {"1y": 366, "3y": 366 * 3 + 15, "all": None}
CATEGORIES = ("宽基", "行业", "主题", "跨境", "商品", "债券")

_get_db = None
_release_db = None
_cached_json = None


# ─── 工具 ────────────────────────────────────────────────────

def _latest_dates(cur):
    cur.execute("SELECT MAX(trade_date) FROM flow_etf_share")
    share_date = cur.fetchone()[0]
    cur.execute("SELECT MAX(trade_date) FROM flow_etf_quote")
    quote_date = cur.fetchone()[0]
    return share_date, quote_date


def _base_dates(share_date):
    return {
        "week": share_date - timedelta(days=7),
        "month": share_date - timedelta(days=30),
        "quarter": share_date - timedelta(days=91),
        "year": share_date - timedelta(days=365),
    }


def _fetch_rows(cur, share_date, quote_date, include_t0=False, code=None, benchmark=None,
                category=None):
    """读取单只/全部 ETF 的最新份额、收盘价与各周期基期份额

    基期只取窗口内最近一天 (窗口 + 容差), 避免份额数据断档时把跨月的
    Δ份额误当成当日/当周资金流。
    """
    bd = _base_dates(share_date)
    where = []
    params = {
        "sdate": share_date,
        "qdate": quote_date or share_date,
        "week": bd["week"],
        "month": bd["month"],
        "quarter": bd["quarter"],
        "year": bd["year"],
        "day_lo": share_date - timedelta(days=10),
        "week_lo": bd["week"] - timedelta(days=7),
        "month_lo": bd["month"] - timedelta(days=15),
        "quarter_lo": bd["quarter"] - timedelta(days=19),
        "year_lo": bd["year"] - timedelta(days=30),
    }
    if not include_t0:
        where.append("i.is_t0 = FALSE")
    if code:
        where.append("i.ts_code = %(code)s")
        params["code"] = code
    if benchmark:
        where.append("i.benchmark_code = %(benchmark)s")
        params["benchmark"] = benchmark
    if category:
        where.append("i.category = %(category)s")
        params["category"] = category
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""

    cur.execute("""
        SELECT i.ts_code, i.name, i.exchange, i.is_t0,
               i.benchmark_code, i.benchmark_name, i.category,
               s.total_share, q.close,
               p.total_share, p.trade_date,
               w.total_share, m.total_share, qt.total_share, y.total_share,
               e.total_share, e.trade_date
        FROM flow_etf_info i
        JOIN flow_etf_share s
          ON s.ts_code = i.ts_code AND s.trade_date = %(sdate)s
        LEFT JOIN LATERAL (
            SELECT close FROM flow_etf_quote x
            WHERE x.ts_code = i.ts_code AND x.trade_date <= %(qdate)s
            ORDER BY x.trade_date DESC LIMIT 1
        ) q ON TRUE
        LEFT JOIN LATERAL (
            SELECT total_share, trade_date FROM flow_etf_share x
            WHERE x.ts_code = i.ts_code AND x.trade_date < %(sdate)s
              AND x.trade_date >= %(day_lo)s
            ORDER BY x.trade_date DESC LIMIT 1
        ) p ON TRUE
        LEFT JOIN LATERAL (
            SELECT total_share FROM flow_etf_share x
            WHERE x.ts_code = i.ts_code AND x.trade_date <= %(week)s
              AND x.trade_date >= %(week_lo)s
            ORDER BY x.trade_date DESC LIMIT 1
        ) w ON TRUE
        LEFT JOIN LATERAL (
            SELECT total_share FROM flow_etf_share x
            WHERE x.ts_code = i.ts_code AND x.trade_date <= %(month)s
              AND x.trade_date >= %(month_lo)s
            ORDER BY x.trade_date DESC LIMIT 1
        ) m ON TRUE
        LEFT JOIN LATERAL (
            SELECT total_share FROM flow_etf_share x
            WHERE x.ts_code = i.ts_code AND x.trade_date <= %(quarter)s
              AND x.trade_date >= %(quarter_lo)s
            ORDER BY x.trade_date DESC LIMIT 1
        ) qt ON TRUE
        LEFT JOIN LATERAL (
            SELECT total_share FROM flow_etf_share x
            WHERE x.ts_code = i.ts_code AND x.trade_date <= %(year)s
              AND x.trade_date >= %(year_lo)s
            ORDER BY x.trade_date DESC LIMIT 1
        ) y ON TRUE
        LEFT JOIN LATERAL (
            SELECT total_share, trade_date FROM flow_etf_share x
            WHERE x.ts_code = i.ts_code
            ORDER BY x.trade_date ASC LIMIT 1
        ) e ON TRUE
        {where}
    """.format(where=where_sql), params)

    rows = []
    for r in cur.fetchall():
        (ts_code, name, exchange, is_t0, bm_code, bm_name, category,
         share, close, prev, prev_date, wk, mo, qt, yr, first, first_date) = r
        share = float(share) if share is not None else None
        close = float(close) if close is not None else None
        item = {
            "ts_code": ts_code,
            "name": name,
            "exchange": exchange or "",
            "is_t0": bool(is_t0),
            "benchmark_code": bm_code or "OTHER",
            "benchmark_name": bm_name or "其他",
            "category": category or "其他",
            "share": share,
            "close": close,
            "scale": (share * close) if (share is not None and close is not None) else None,
            "flows": {},
            "base_dates": {
                "day": prev_date.isoformat() if prev_date else None,
                "first": first_date.isoformat() if first_date else None,
            },
        }
        for key, base in (("day", prev), ("week", wk), ("month", mo),
                          ("quarter", qt), ("year", yr), ("abs", first)):
            base = float(base) if base is not None else None
            if base and share is not None and close is not None:
                value = (share - base) * close
                pct = (share - base) / base * 100 if base else None
            else:
                value, pct = None, None
            item["flows"][key] = {"value": value, "pct": pct, "base_share": base}
        rows.append(item)
    return rows


def _flow_sum(rows, key):
    total = 0.0
    for r in rows:
        v = r["flows"][key]["value"]
        if v is not None:
            total += v
    return total


def _cover(rows, key):
    return sum(1 for r in rows if r["flows"][key]["value"] is not None)


def _benchmark_agg(rows):
    out = {}
    for r in rows:
        key = r["benchmark_code"] or "OTHER"
        item = out.get(key)
        if item is None:
            item = out[key] = {
                "benchmark_code": key,
                "benchmark_name": r["benchmark_name"] or "其他",
                "count": 0,
                "share": 0.0,
                "scale": 0.0,
                "flows": {k: 0.0 for k in FLOW_KEYS},
                "cover": {k: 0 for k in FLOW_KEYS},
                "top_code": None,
                "top_name": None,
                "top_scale": -1.0,
            }
        item["count"] += 1
        if r["share"] is not None:
            item["share"] += r["share"]
        if r["scale"] is not None:
            item["scale"] += r["scale"]
            if r["scale"] > item["top_scale"]:
                item["top_scale"] = r["scale"]
                item["top_code"] = r["ts_code"]
                item["top_name"] = r["name"]
        for k in FLOW_KEYS:
            v = r["flows"][k]["value"]
            if v is not None:
                item["flows"][k] += v
                item["cover"][k] += 1
    return out


BIG_MOVE_FLOOR = 2e9   # 单日净流入/流出 ≥ 20 亿直接入选


def _large_threshold(scale):
    """隔夜大额门槛: 按 ETF 规模分档 (元)"""
    if scale is None:
        return BIG_MOVE_FLOOR
    if scale < 5e9:
        return 3e7
    if scale < 2e10:
        return 1e8
    if scale < 1e11:
        return 3e8
    return 1e9


def _large_moves(rows, share_date, limit=20):
    """最近一日份额变动对应的净流入, 超过规模分档门槛或 20 亿兜底

    基期份额必须与最新份额日相邻 (间隔 ≤10 天), 避免回填缺失期间被误判为隔夜异动。
    """
    out = []
    for r in rows:
        flow = r["flows"]["day"]["value"]
        scale = r["scale"]
        base = r["base_dates"]["day"]
        if flow is None or not scale or not base:
            continue
        if (share_date - date.fromisoformat(base)).days > 10:
            continue
        threshold = _large_threshold(scale)
        if abs(flow) < threshold and abs(flow) < BIG_MOVE_FLOOR:
            continue
        out.append({
            "ts_code": r["ts_code"],
            "name": r["name"],
            "category": r["category"],
            "is_t0": r["is_t0"],
            "share": r["share"],
            "prev_share": r["flows"]["day"]["base_share"],
            "base_date": r["base_dates"]["day"],
            "close": r["close"],
            "scale": scale,
            "flow": flow,
            "flow_pct": flow / scale * 100 if scale else None,
            "threshold": threshold,
        })
    out.sort(key=lambda x: abs(x["flow"]), reverse=True)
    return out[:limit]


def _breadth(cur, share_date, quote_date, include_t0, category=None):
    """当日成交额与涨跌家数 (限定在有最新份额的 ETF 范围)"""
    empty = {"amount": None, "up": 0, "down": 0, "flat": 0, "quote_count": 0}
    if not quote_date:
        return empty
    where = ["s.trade_date = %(sdate)s", "q.trade_date = %(qdate)s"]
    params = {"sdate": share_date, "qdate": quote_date}
    if not include_t0:
        where.append("i.is_t0 = FALSE")
    if category:
        where.append("i.category = %(category)s")
        params["category"] = category
    cur.execute("""
        SELECT SUM(q.amount),
               COUNT(*) FILTER (WHERE q.pct_chg > 0),
               COUNT(*) FILTER (WHERE q.pct_chg < 0),
               COUNT(*) FILTER (WHERE q.pct_chg = 0),
               COUNT(*)
        FROM flow_etf_share s
        JOIN flow_etf_info i ON i.ts_code = s.ts_code
        JOIN flow_etf_quote q
          ON q.ts_code = s.ts_code AND q.trade_date = %(qdate)s
        WHERE """ + " AND ".join(where) + """
    """, params)
    amount, up, down, flat, cnt = cur.fetchone()
    return {
        "amount": float(amount) if amount is not None else None,
        "up": int(up or 0),
        "down": int(down or 0),
        "flat": int(flat or 0),
        "quote_count": int(cnt or 0),
    }


def _slim(row):
    """列表用的精简结构"""
    return {
        "ts_code": row["ts_code"],
        "name": row["name"],
        "exchange": row["exchange"],
        "is_t0": row["is_t0"],
        "benchmark_code": row["benchmark_code"],
        "benchmark_name": row["benchmark_name"],
        "category": row.get("category", "其他"),
        "share": row["share"],
        "close": row["close"],
        "scale": row["scale"],
        "flows": row["flows"],
    }


def _range_cutoff(range_key):
    days = RANGE_DAYS.get(range_key, 366)
    if days is None:
        return None
    return date.today() - timedelta(days=days)


# ─── 同类型指数价格 (叠加到基准份额走势图) ──────────────────
# 基准代码 → (数据源符号, 显示名)
# 符号约定: sh000300 / sz399001 / bj899050 走新浪日线, qq:hkHSI / qq:us.NDX 走腾讯日线
# (新浪无港股/美股指数), xq:CSI931151 / xq:SZ399365 走雪球日线 (中证/国证系列新浪腾讯均无数据);
# 新浪停更的 A 股指数由腾讯自动兜底。
BENCHMARK_INDEX = {
    "CSI300": ("sh000300", "沪深300"),
    "CSI_A500": ("sh000510", "中证A500"),
    "CSI500": ("sh000905", "中证500"),
    "CSI1000": ("sh000852", "中证1000"),
    "CSI800": ("sh000906", "中证800"),
    "CSI100": ("sh000903", "中证A100"),
    "SSE50": ("sh000016", "上证50"),
    "SSE180": ("sh000010", "上证180"),
    "SSE380": ("sh000009", "上证380"),
    "STAR50": ("sh000688", "科创50"),
    "STAR100": ("sh000698", "科创100"),
    "STAR_COMP": ("sh000680", "科创综指"),
    "CYB50": ("sz399673", "创业板50"),
    "CYB": ("sz399006", "创业板指"),
    "SZ100": ("sz399330", "深证100"),
    "SZ_COMP": ("sz399001", "深证成指"),
    "BSE50": ("bj899050", "北证50"),
    "DIVIDEND": ("sh000922", "中证红利"),
    "BROKER": ("sz399975", "证券公司"),
    "MED": ("sz399989", "中证医疗"),
    "BANK": ("sz399986", "中证银行"),
    "NEW_ENERGY": ("sh000941", "新能源"),
    "FOOD": ("sh000807", "食品饮料"),
    "TELECOM": ("sh000994", "全指通信"),
    "HSI": ("qq:hkHSI", "恒生指数"),
    "HSTECH": ("qq:hkHSTECH", "恒生科技"),
    "NDX100": ("qq:us.NDX", "纳斯达克100"),
    "SPX500": ("qq:us.INX", "标普500"),
    "DJI": ("qq:us.DJI", "道琼斯"),
    # 中证/国证系列指数新浪与腾讯均无日线, 走雪球 (xq: 前缀)
    "CSI_A50": ("xq:CSI930050", "中证A50"),
    "CSI2000": ("xq:CSI932000", "中证2000"),
    "SC50": ("xq:CSI931643", "科创创业50"),
    "TECH": ("xq:CSI931087", "科技龙头"),
    "AI": ("xq:CSI931071", "人工智能"),
    "CHIP": ("xq:CSIH30007", "芯片产业"),
    "SEMI": ("xq:CSIH30184", "半导体"),
    "CONSUMER": ("xq:CSI000932", "主要消费"),
    "DIV_LOWVOL": ("xq:CSIH30269", "红利低波"),
    "PV": ("xq:CSI931151", "光伏产业"),
    "BATTERY": ("xq:CSI931719", "电池"),
    "CLOUD": ("xq:CSI930851", "云计算"),
    "ROBOT": ("xq:CSIH30590", "机器人"),
    "MILITARY": ("xq:SZ399967", "中证军工"),
    "LIQUOR": ("xq:SZ399997", "中证白酒"),
    "CARBON": ("xq:CSI931755", "碳中和"),
    "ESG": ("xq:CSI000970", "中证ESG40"),
    "CB": ("xq:CSI000832", "中证转债"),
    "BOND": ("xq:CSIH11001", "中证全债"),
}

# 兜底: 基准名称关键词 → (符号, 显示名)
# 采集时业绩基准未命中 BENCHMARK_RULES 会落成 X+哈希 代码, 这里按名称关键字补映射。
INDEX_BY_NAME = (
    ("上证科创板50", "sh000688", "科创50"),
    ("上证科创板100", "sh000698", "科创100"),
    ("上证科创板200", "sh000699", "科创200"),
    ("上证科创板综合价格", "sh000681", "科创价格"),
    ("上证科创板综合", "sh000680", "科创综指"),
    ("上证科创板新一代信息技术", "sh000682", "科创信息"),
    ("上证科创板芯片", "sh000685", "科创芯片"),
    ("上证科创板生物医药", "sh000683", "科创生物"),
    ("上证科创板高端装备", "sh000687", "科创高装"),
    ("上证科创板新材料", "sh000689", "科创材料"),
    ("上证科创板新能源", "sh000692", "科创新能"),
    ("上证科创板工业机械", "sh000693", "科创机械"),
    ("上证科创板成长", "sh000690", "科创成长"),
    ("上证科创板ESG", "sh000691", "科创ESG"),
    ("中证红利低波动", "xq:CSIH30269", "红利低波"),
    ("中证科创创业50", "xq:CSI931643", "科创创业50"),
    ("中证全指电力公用事业", "xq:CSIH30199", "电力指数"),
    ("中证工程机械主题", "xq:CSI931752", "工程机械"),
    ("中证全指自由现金流", "xq:CSI932365", "中证现金流"),
    ("国证粮食产业", "xq:SZ399365", "国证粮食"),
    ("中证稀有金属主题", "xq:CSI930632", "稀有金属"),
    ("中证有色金属矿业主题", "xq:CSI931892", "有色矿业"),
    ("国证石油天然气", "xq:SZ399439", "国证油气"),
    ("中证畜牧养殖产业", "xq:CSI931946", "畜牧养殖"),
    ("中证畜牧养殖", "xq:CSI930707", "中证畜牧"),
    ("中证卫星产业", "xq:CSI931594", "卫星产业"),
    ("中证全指食品", "xq:CSIH30192", "食品"),
    ("国证航天航空", "xq:SZ399959", "国证航天航空"),
    ("国证自由现金流", "xq:SZ980092", "自由现金流"),
    ("中证创新药产业", "xq:CSI931152", "创新药"),
    ("中证全指家用电器", "xq:CSI930697", "家用电器"),
    ("中证A股", "xq:CSI930903", "中证A股"),
    ("中证农业主题", "xq:CSI000949", "中证农业"),
    ("中证内地低碳", "xq:CSI000977", "内地低碳"),
    ("中证软件服务", "xq:CSI930601", "中证软件"),
    ("中证稀土产业", "xq:CSI930598", "稀土产业"),
    ("中证中药", "xq:CSI930641", "中证中药"),
    ("中证全指软件", "xq:CSIH30202", "软件指数"),
    ("中证电信主题", "xq:CSI931235", "中证电信"),
    ("中证动漫游戏", "xq:CSI930901", "动漫游戏"),
    ("中证数字经济", "xq:CSI931582", "数字经济"),
    ("中证基建指数", "xq:CSI930608", "中证基建"),
    ("中证环保产业", "xq:CSI000827", "中证环保"),
    ("中证钢铁", "xq:CSI930606", "中证钢铁"),
    ("中证机床", "xq:CSI931866", "中证机床"),
    ("中证旅游主题", "xq:CSI930633", "中证旅游"),
    ("中证影视主题", "xq:CSI930781", "中证影视"),
    ("上证中盘", "xq:CSI000044", "上证中盘"),
    ("中证能源指数", "xq:CSI000928", "中证能源"),
    ("中证金融地产", "xq:CSI000934", "中证金融地产"),
    ("中证主要消费", "xq:CSI000932", "主要消费"),
    ("中证军工", "xq:SZ399967", "中证军工"),
    ("中证白酒", "xq:SZ399997", "中证白酒"),
    ("中证人工智能", "xq:CSI931071", "人工智能"),
    ("中证芯片", "xq:CSIH30007", "芯片产业"),
    ("中证半导体", "xq:CSIH30184", "半导体"),
    ("中证云计算", "xq:CSI930851", "云计算"),
    ("中证光伏产业", "xq:CSI931151", "光伏产业"),
    ("中证电池主题", "xq:CSI931719", "电池"),
    ("中证红利", "sh000922", "中证红利"),
    ("中证A500", "sh000510", "中证A500"),
    ("中证A100", "sh000903", "中证A100"),
    ("中证A50", "xq:CSI930050", "中证A50"),
    ("中证2000", "xq:CSI932000", "中证2000"),
    ("上证综合指数", "sh000001", "上证指数"),
    ("上证综指", "sh000001", "上证指数"),
    ("深证成份", "sz399001", "深证成指"),
    ("国证2000", "sz399303", "国证2000"),
    ("中小企业100", "sz399005", "中小100"),
    ("深证50", "sz399850", "深证50"),
    ("中创400", "sz399624", "中创400"),
    ("物联网", "sz399285", "物联网50"),
    ("智能汽车", "sz399432", "智能汽车"),
    ("绿色电力", "sz399438", "绿色电力"),
    ("细分化工", "sh000813", "细分化工"),
    ("中证细分机械", "sh000812", "细分机械"),
    ("中证细分有色", "sh000811", "细分有色"),
    ("中证全指能源", "sh000986", "全指能源"),
    ("中证全指公用事业", "sh000995", "全指公用"),
    ("中证全指信息技术", "sh000993", "全指信息"),
    ("中证全指通信", "sh000994", "全指通信"),
    ("中证煤炭", "sh000820", "煤炭指数"),
    ("中证食品饮料", "sh000807", "食品饮料"),
    ("中证有色金属指数", "sh000819", "有色金属"),
    ("央企", "xq:CSI000861", "央企创新"),
    ("国企", "xq:SZ399974", "国企改革"),
    ("机器人", "xq:CSIH30590", "机器人"),
    ("新能源", "sh000941", "新能源"),
    ("恒生科技", "qq:hkHSTECH", "恒生科技"),
    ("恒生指数", "qq:hkHSI", "恒生指数"),
    ("纳斯达克100", "qq:us.NDX", "纳斯达克100"),
    ("标普500", "qq:us.INX", "标普500"),
    ("道琼斯", "qq:us.DJI", "道琼斯"),
)

SINA_KLINE_URL = ("https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
                  "CN_MarketData.getKLineData?symbol=%s&scale=240&ma=no&datalen=%d")
QQ_KLINE_URL = ("https://ifzq.gtimg.cn/appstock/app/fqkline/get"
                "?param=%s,day,,,%d,qfq")
XQ_HOME_URL = "https://xueqiu.com/"
XQ_KLINE_URL = "https://stock.xueqiu.com/v5/stock/chart/kline.json"
EM_KLINE_URL = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
# 东方财富全A (代码 800000, 东财行情 secid=47.800000) — 资金流趋势/份额走势叠加基准
ALL_A_SYMBOL = "em:47.800000"
ALL_A_NAME = "东方财富全A"
_INDEX_CACHE = {}
_INDEX_CACHE_TTL = 3600
_INDEX_FAIL_TTL = 600      # 取数失败缓存, 避免接口被拖慢
_INDEX_STALE_DAYS = 30     # 新浪最新日线超过该天数视为停更, 改用腾讯
# 行情源直连, 忽略系统/环境代理 (代理失效时会导致取数失败)
_HTTP = requests.Session()
_HTTP.trust_env = False
_XQ_SESSION = None
_CST = timezone(timedelta(hours=8))   # 雪球时间戳为 UTC 毫秒, 按东八区折算日期


def _fetch_sina_series(symbol, datalen=780):
    """新浪指数日线: [{"date": "2026-12-10", "value": 3985.5}]"""
    r = _HTTP.get(SINA_KLINE_URL % (symbol, datalen),
                  headers={"User-Agent": "Mozilla/5.0",
                           "Referer": "https://finance.sina.com.cn/"},
                  timeout=8)
    out = []
    for row in r.json() or []:
        try:
            out.append({"date": row["day"], "value": float(row["close"])})
        except (KeyError, TypeError, ValueError):
            continue
    return out


def _fetch_qq_series(symbol, datalen=780):
    """腾讯指数日线: 每行 [日期, 开, 收, 高, 低, 量]"""
    r = _HTTP.get(QQ_KLINE_URL % (symbol, datalen),
                  headers={"User-Agent": "Mozilla/5.0",
                           "Referer": "https://gu.qq.com/"},
                  timeout=8)
    data = ((r.json() or {}).get("data") or {}).get(symbol) or {}
    out = []
    for row in data.get("day") or data.get("qfqday") or []:
        try:
            out.append({"date": row[0], "value": float(row[2])})
        except (IndexError, TypeError, ValueError):
            continue
    return out


def _xq_session():
    """雪球接口需先访问首页拿 cookie"""
    global _XQ_SESSION
    if _XQ_SESSION is None:
        sess = requests.Session()
        sess.trust_env = False
        sess.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
        try:
            sess.get(XQ_HOME_URL, timeout=8)
        except Exception:
            pass
        _XQ_SESSION = sess
    return _XQ_SESSION


def _fetch_xq_series(symbol, count=800):
    """雪球指数日线 (中证/国证系列): item 每行 [时间戳, 量, 开, 高, 低, 收, ...]"""
    r = _xq_session().get(XQ_KLINE_URL, timeout=8, params={
        "symbol": symbol, "begin": int(time.time() * 1000), "period": "day",
        "type": "before", "count": -count, "indicator": "kline"})
    item = ((r.json() or {}).get("data") or {}).get("item") or []
    out = []
    for row in item:
        try:
            d = datetime.fromtimestamp(int(row[0]) / 1000, _CST).date().isoformat()
            out.append({"date": d, "value": float(row[5])})
        except (IndexError, TypeError, ValueError):
            continue
    return out


def _fetch_em_series(secid, lmt=10000):
    """东方财富 kline 日线: 每行 "日期,开盘,收盘,最高,最低,量,额,振幅,涨跌幅,涨跌额,换手\""""
    r = _HTTP.get(EM_KLINE_URL, timeout=8, headers={
        "User-Agent": "Mozilla/5.0", "Referer": "https://quote.eastmoney.com/"},
        params={
            "secid": secid, "klt": "101", "fqt": "1", "beg": "0",
            "end": "20500101", "lmt": str(lmt),
            "fields1": "f1,f2,f3,f4,f5,f6",
            "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
        })
    data = (r.json() or {}).get("data") or {}
    out = []
    for line in data.get("klines") or []:
        parts = line.split(",")
        try:
            out.append({"date": parts[0], "value": float(parts[2])})
        except (IndexError, TypeError, ValueError):
            continue
    return out


def _load_index_series(symbol):
    """按符号取日线 (带缓存); 新浪停更或缺失时回退腾讯"""
    hit = _INDEX_CACHE.get(symbol)
    if hit:
        ttl = _INDEX_FAIL_TTL if hit[1] is None else _INDEX_CACHE_TTL
        if time.time() - hit[0] < ttl:
            return hit[1]
    series = None
    try:
        if symbol.startswith("xq:"):
            series = _fetch_xq_series(symbol[3:])
        elif symbol.startswith("qq:"):
            series = _fetch_qq_series(symbol[3:])
        elif symbol.startswith("em:"):
            series = _fetch_em_series(symbol[3:])
        else:
            series = _fetch_sina_series(symbol)
            stale = (date.today() - timedelta(days=_INDEX_STALE_DAYS)).isoformat()
            if not series or series[-1]["date"] < stale:
                series = _fetch_qq_series(symbol) or series
    except Exception:
        series = None
    _INDEX_CACHE[symbol] = (time.time(), series or None)
    return series or None


def _all_a_series(cutoff=None):
    """东方财富全A (800000) 日线; 按 cutoff 截断, 取数失败返回 None"""
    series = _load_index_series(ALL_A_SYMBOL)
    if not series:
        return None
    if cutoff:
        c = cutoff.isoformat()
        series = [p for p in series if p["date"] >= c]
    if not series:
        return None
    return {"name": ALL_A_NAME, "symbol": "800000", "series": series}


def _index_by_name(benchmark_name):
    for key, symbol, name in INDEX_BY_NAME:
        if key in (benchmark_name or ""):
            return symbol, name
    return None


def _index_series(benchmark_code, cutoff=None, benchmark_name=None):
    """基准对应的同类型指数价格序列; 无映射或取数失败返回 None"""
    item = BENCHMARK_INDEX.get(benchmark_code or "")
    if not item and benchmark_name:
        item = _index_by_name(benchmark_name)
    if not item:
        return None
    symbol, name = item
    series = _load_index_series(symbol)
    if not series:
        return None
    if cutoff:
        c = cutoff.isoformat()
        series = [p for p in series if p["date"] >= c]
    if not series:
        return None
    return {"name": name, "symbol": symbol, "series": series}


def load_index_series_for(index_code, index_name=None):
    """按指数代码/名称取指数日线; 无映射或取数失败返回 None

    指数代码先与沪深京行情符号做精确后缀匹配, 未命中再按名称关键字回退。
    """
    item = None
    if index_code:
        for symbol, name in BENCHMARK_INDEX.values():
            if ":" in symbol:
                prefix, _, bare = symbol.partition(":")
            else:
                prefix, bare = symbol[:2], symbol[2:]
            if prefix in ("sh", "sz", "bj") and bare == index_code:
                item = (symbol, name)
                break
    if not item and index_name:
        item = _index_by_name(index_name)
    if not item:
        return None
    symbol, name = item
    series = _load_index_series(symbol)
    if not series:
        return None
    return {"name": name, "symbol": symbol, "series": series}


def _include_t0():
    return request.args.get("include_t0", "0") in ("1", "true", "True")


def _category():
    c = (request.args.get("category") or "").strip()
    return c if c in CATEGORIES else None


def _streak(flows):
    """连续同向净流入/流出天数; flows 按日期升序 [(date, value)]"""
    sign = 0
    days = 0
    for _d, v in reversed(flows or []):
        if v is None or v == 0:
            break
        s = 1 if v > 0 else -1
        if sign == 0:
            sign = s
        if s != sign:
            break
        days += 1
    return sign, days


def _recent_daily_flows(cur, share_date, include_t0, category=None, lookback=45):
    """近若干日每只 ETF 的日度资金流 {code: [(date, value)]}"""
    cutoff = share_date - timedelta(days=lookback)
    where = ["s.trade_date <= %(sdate)s", "s.trade_date >= %(cutoff)s"]
    params = {"sdate": share_date, "cutoff": cutoff}
    if not include_t0:
        where.append("i.is_t0 = FALSE")
    if category:
        where.append("i.category = %(category)s")
        params["category"] = category
    cur.execute("""
        WITH d AS (
            SELECT s.ts_code, s.trade_date, s.total_share,
                   LAG(s.total_share) OVER (
                       PARTITION BY s.ts_code ORDER BY s.trade_date
                   ) AS prev
            FROM flow_etf_share s
            JOIN flow_etf_info i ON i.ts_code = s.ts_code
            WHERE """ + " AND ".join(where) + """
        )
        SELECT d.ts_code, d.trade_date,
               (d.total_share - d.prev) * q.close
        FROM d
        JOIN flow_etf_quote q
          ON q.ts_code = d.ts_code AND q.trade_date = d.trade_date
        WHERE d.prev IS NOT NULL
        ORDER BY d.ts_code, d.trade_date
    """, params)
    out = {}
    for code, d, flow in cur.fetchall():
        out.setdefault(code, []).append(
            (d, float(flow) if flow is not None else None))
    return out


def _coverage(cur, share_date, quote_date):
    """沪深份额与行情覆盖统计"""
    cur.execute("""
        SELECT i.exchange,
               COUNT(*) FILTER (WHERE s.trade_date = %(sdate)s) AS latest_count,
               MIN(s.trade_date) AS first_date
        FROM flow_etf_share s
        JOIN flow_etf_info i ON i.ts_code = s.ts_code
        GROUP BY i.exchange
    """, {"sdate": share_date})
    by_ex = {}
    for ex, latest_count, first_date in cur.fetchall():
        by_ex[ex] = {
            "count": int(latest_count or 0),
            "first_date": first_date.isoformat() if first_date else None,
        }
    quote_rows = 0
    if quote_date:
        cur.execute("SELECT COUNT(*) FROM flow_etf_quote WHERE trade_date = %s",
                    (quote_date,))
        quote_rows = int(cur.fetchone()[0] or 0)
    return {
        "share_date": share_date.isoformat(),
        "quote_date": quote_date.isoformat() if quote_date else None,
        "quote_rows": quote_rows,
        "share_by_exchange": by_ex,
    }


# ─── 页面 ────────────────────────────────────────────────────

@bp.route("")
@bp.route("/")
def flow_page():
    return send_from_directory(STATIC_FLOW, "index.html")


# ─── 总览 ────────────────────────────────────────────────────

@bp.route("/api/overview")
def api_overview():
    include_t0 = _include_t0()
    category = _category()
    conn = _get_db()
    cur = conn.cursor()
    try:
        share_date, quote_date = _latest_dates(cur)
        if not share_date:
            return _cached_json({
                "share_date": None, "quote_date": None,
                "kpi": None, "inflow": [], "outflow": [], "scale_top": [],
                "large_moves": [], "benchmarks": [], "coverage": None,
                "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
            })
        rows = _fetch_rows(cur, share_date, quote_date, include_t0, category=category)

        total_share = sum(r["share"] for r in rows if r["share"] is not None)
        total_scale = sum(r["scale"] for r in rows if r["scale"] is not None)
        breadth = _breadth(cur, share_date, quote_date, include_t0, category)
        kpi = {
            "count": len(rows),
            "total_share": total_share,
            "total_scale": total_scale,
            "amount": breadth["amount"],
            "up": breadth["up"],
            "down": breadth["down"],
            "flat": breadth["flat"],
            "quote_count": breadth["quote_count"],
            "flow_day": _flow_sum(rows, "day"),
            "flow_week": _flow_sum(rows, "week"),
            "flow_month": _flow_sum(rows, "month"),
            "flow_year": _flow_sum(rows, "year"),
            "cover": {k: _cover(rows, k) for k in FLOW_KEYS},
        }

        def by_flow(key, reverse):
            valid = [r for r in rows if r["flows"][key]["value"] is not None]
            valid.sort(key=lambda r: r["flows"][key]["value"], reverse=reverse)
            return [_slim(r) for r in valid]

        scale_top = sorted(
            [r for r in rows if r["scale"] is not None],
            key=lambda r: r["scale"], reverse=True,
        )[:10]

        bench = sorted(_benchmark_agg(rows).values(),
                       key=lambda b: b["scale"], reverse=True)[:12]
        for b in bench:
            b.pop("cover", None)

        return _cached_json({
            "share_date": share_date.isoformat(),
            "quote_date": quote_date.isoformat() if quote_date else None,
            "category": category or "",
            "kpi": kpi,
            "inflow": by_flow("day", True)[:10],
            "outflow": by_flow("day", False)[:10],
            "scale_top": [_slim(r) for r in scale_top],
            "large_moves": _large_moves(rows, share_date),
            "benchmarks": bench,
            "coverage": _coverage(cur, share_date, quote_date),
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        })
    finally:
        _release_db(conn)


# ─── 资金流趋势 ──────────────────────────────────────────────

@bp.route("/api/trend")
def api_trend():
    try:
        days = max(7, min(int(request.args.get("days", 90)), 730))
    except ValueError:
        days = 90
    include_t0 = _include_t0()
    category = _category()
    conn = _get_db()
    cur = conn.cursor()
    try:
        share_date, quote_date = _latest_dates(cur)
        if not share_date:
            return _cached_json({"share_date": None, "series": [], "days": days})
        cutoff = share_date - timedelta(days=days)
        scan_from = cutoff - timedelta(days=20)   # 缓冲, 保证首日有前值
        where = ["s.trade_date <= %(sdate)s", "s.trade_date >= %(scan)s"]
        params = {"sdate": share_date, "scan": scan_from}
        if not include_t0:
            where.append("i.is_t0 = FALSE")
        if category:
            where.append("i.category = %(category)s")
            params["category"] = category
        cur.execute("""
            WITH d AS (
                SELECT s.ts_code, s.trade_date, s.total_share,
                       LAG(s.total_share) OVER (
                           PARTITION BY s.ts_code ORDER BY s.trade_date
                       ) AS prev,
                       LAG(s.trade_date) OVER (
                           PARTITION BY s.ts_code ORDER BY s.trade_date
                       ) AS prev_date
                FROM flow_etf_share s
                JOIN flow_etf_info i ON i.ts_code = s.ts_code
                WHERE """ + " AND ".join(where) + """
            )
            SELECT d.trade_date,
                   SUM((d.total_share - d.prev) * q.close) AS flow,
                   COUNT(*) AS n
            FROM d
            JOIN flow_etf_quote q
              ON q.ts_code = d.ts_code AND q.trade_date = d.trade_date
            WHERE d.prev IS NOT NULL
              AND d.prev_date >= d.trade_date - 10
            GROUP BY d.trade_date
            ORDER BY d.trade_date
        """, params)
        series = []
        cum = 0.0
        for d, flow, n in cur.fetchall():
            if d < cutoff or flow is None:
                continue
            flow = float(flow)
            cum += flow
            series.append({
                "date": d.isoformat(),
                "flow": flow,
                "cum": cum,
                "count": int(n),
            })
        payload = {
            "days": days,
            "category": category or "",
            "share_date": share_date.isoformat(),
            "quote_date": quote_date.isoformat() if quote_date else None,
            "series": series,
        }
        # 叠加东方财富全A指数价格走势, 无取数结果时不返回
        idx = _all_a_series(cutoff)
        if idx:
            payload["index_name"] = idx["name"]
            payload["index_symbol"] = idx["symbol"]
            payload["index_series"] = idx["series"]
        return _cached_json(payload)
    finally:
        _release_db(conn)


# ─── 六档预警 ────────────────────────────────────────────────

@bp.route("/api/alerts")
def api_alerts():
    type_key = request.args.get("type", "day")
    if type_key not in FLOW_KEYS:
        type_key = "day"
    include_t0 = _include_t0()
    category = _category()
    try:
        limit = max(1, min(int(request.args.get("limit", 100)), 300))
    except ValueError:
        limit = 100
    try:
        min_amount = max(0.0, float(request.args.get("min_amount", 0) or 0))
    except ValueError:
        min_amount = 0.0

    conn = _get_db()
    cur = conn.cursor()
    try:
        share_date, quote_date = _latest_dates(cur)
        if not share_date:
            return _cached_json({"type": type_key, "share_date": None, "rows": []})
        rows = _fetch_rows(cur, share_date, quote_date, include_t0,
                           category=category)
        valid = [r for r in rows if r["flows"][type_key]["value"] is not None]
        if min_amount > 0:
            valid = [r for r in valid
                     if abs(r["flows"][type_key]["value"]) >= min_amount]
        valid.sort(key=lambda r: abs(r["flows"][type_key]["value"]), reverse=True)

        daily = _recent_daily_flows(cur, share_date, include_t0, category)

        result = []
        for i, r in enumerate(valid[:limit], 1):
            item = _slim(r)
            item["rank"] = i
            item["value"] = r["flows"][type_key]["value"]
            item["pct"] = r["flows"][type_key]["pct"]
            item["base_share"] = r["flows"][type_key]["base_share"]
            sign, days = _streak(daily.get(r["ts_code"]))
            item["streak"] = {"dir": sign, "days": days} if days else None
            result.append(item)

        return _cached_json({
            "type": type_key,
            "category": category or "",
            "min_amount": min_amount,
            "share_date": share_date.isoformat(),
            "quote_date": quote_date.isoformat() if quote_date else None,
            "count": len(valid),
            "inflow": sum(1 for r in valid if r["flows"][type_key]["value"] > 0),
            "outflow": sum(1 for r in valid if r["flows"][type_key]["value"] < 0),
            "total": sum(r["flows"][type_key]["value"] for r in valid),
            "rows": result,
        })
    finally:
        _release_db(conn)


# ─── 搜索 / 单只详情 ────────────────────────────────────────

@bp.route("/api/etf")
def api_etf_search():
    q = (request.args.get("q") or "").strip()
    if not q:
        return _cached_json({"rows": []})
    try:
        limit = max(1, min(int(request.args.get("limit", 20)), 50))
    except ValueError:
        limit = 20

    conn = _get_db()
    cur = conn.cursor()
    try:
        cur.execute("""
            SELECT i.ts_code, i.name, i.exchange, i.is_t0,
                   i.benchmark_code, i.benchmark_name,
                   (SELECT s.total_share FROM flow_etf_share s
                    WHERE s.ts_code = i.ts_code ORDER BY s.trade_date DESC LIMIT 1),
                   (SELECT q.close FROM flow_etf_quote q
                    WHERE q.ts_code = i.ts_code ORDER BY q.trade_date DESC LIMIT 1)
            FROM flow_etf_info i
            WHERE i.ts_code LIKE %(p)s OR i.name ILIKE %(like)s
            ORDER BY (i.ts_code = %(q)s) DESC, (i.ts_code LIKE %(p)s) DESC, i.ts_code
            LIMIT %(limit)s
        """, {"q": q, "p": q + "%", "like": "%" + q + "%", "limit": limit})
        rows = []
        for r in cur.fetchall():
            share = float(r[6]) if r[6] is not None else None
            close = float(r[7]) if r[7] is not None else None
            rows.append({
                "ts_code": r[0], "name": r[1], "exchange": r[2] or "",
                "is_t0": bool(r[3]),
                "benchmark_code": r[4] or "OTHER",
                "benchmark_name": r[5] or "其他",
                "share": share, "close": close,
                "scale": (share * close) if (share is not None and close is not None) else None,
            })
        return _cached_json({"rows": rows})
    finally:
        _release_db(conn)


@bp.route("/api/etf/<code>")
def api_etf_detail(code):
    range_key = request.args.get("range", "1y")
    if range_key not in RANGE_DAYS:
        range_key = "1y"
    conn = _get_db()
    cur = conn.cursor()
    try:
        cur.execute("""
            SELECT ts_code, name, exchange, fund_type, is_t0,
                   benchmark_code, benchmark_name, manager, list_date, category
            FROM flow_etf_info WHERE ts_code = %s
        """, (code,))
        info = cur.fetchone()
        if not info:
            return _cached_json({"error": "ETF 不存在"}, 60), 404

        share_date, quote_date = _latest_dates(cur)
        rows = _fetch_rows(cur, share_date, quote_date, True, code=code) if share_date else []
        row = rows[0] if rows else None

        cutoff = _range_cutoff(range_key)
        share_params = [code]
        share_sql = ("SELECT trade_date, total_share FROM flow_etf_share "
                     "WHERE ts_code = %s")
        if cutoff:
            share_sql += " AND trade_date >= %s"
            share_params.append(cutoff)
        share_sql += " ORDER BY trade_date"
        cur.execute(share_sql, share_params)
        shares = [{"date": r[0].isoformat(), "value": float(r[1])} for r in cur.fetchall()]

        quote_params = [code]
        quote_sql = ("SELECT trade_date, close, pct_chg, amount FROM flow_etf_quote "
                     "WHERE ts_code = %s")
        if cutoff:
            quote_sql += " AND trade_date >= %s"
            quote_params.append(cutoff)
        quote_sql += " ORDER BY trade_date"
        cur.execute(quote_sql, quote_params)
        quotes = [{
            "date": r[0].isoformat(),
            "close": float(r[1]) if r[1] is not None else None,
            "pct_chg": float(r[2]) if r[2] is not None else None,
            "amount": float(r[3]) if r[3] is not None else None,
        } for r in cur.fetchall()]

        benchmark = None
        bm_code = info[5] or "OTHER"
        if row:
            agg = _benchmark_agg(_fetch_rows(cur, share_date, quote_date, True,
                                             benchmark=bm_code))
            benchmark = agg.get(bm_code)
            if benchmark:
                benchmark.pop("cover", None)

        valid_quotes = [q for q in quotes if q["close"] is not None]
        range_stats = None
        if valid_quotes:
            first_q, last_q = valid_quotes[0], valid_quotes[-1]
            closes = [q["close"] for q in valid_quotes]
            range_stats = {
                "pct": ((last_q["close"] / first_q["close"] - 1) * 100
                        if first_q["close"] else None),
                "high": max(closes),
                "low": min(closes),
                "first_date": first_q["date"],
                "last_date": last_q["date"],
                "quote_days": len(valid_quotes),
                "coverage_days": len(shares),
            }

        idx = _all_a_series(cutoff)
        payload = {
            "info": {
                "ts_code": info[0], "name": info[1], "exchange": info[2] or "",
                "fund_type": info[3] or "", "is_t0": bool(info[4]),
                "benchmark_code": bm_code, "benchmark_name": info[6] or "其他",
                "manager": info[7] or "",
                "list_date": info[8].isoformat() if info[8] else None,
                "category": info[9] or "其他",
            },
            "share_date": share_date.isoformat() if share_date else None,
            "quote_date": quote_date.isoformat() if quote_date else None,
            "latest": _slim(row) if row else None,
            "range": range_key,
            "shares": shares,
            "quotes": quotes,
            "range_stats": range_stats,
            "benchmark": benchmark,
        }
        # 份额走势叠加东方财富全A指数价格, 无取数结果时不返回
        if idx:
            payload["index_name"] = idx["name"]
            payload["index_symbol"] = idx["symbol"]
            payload["index_series"] = idx["series"]
        return _cached_json(payload)
    finally:
        _release_db(conn)


# ─── 基准查询 ────────────────────────────────────────────────

@bp.route("/api/benchmark/hot")
def api_benchmark_hot():
    include_t0 = _include_t0()
    category = _category()
    # 排序指标: scale=跟踪规模(默认), day=今日净流入, month=近一月净流入
    sort_key = (request.args.get("sort") or "scale").lower()
    if sort_key not in ("scale", "day", "month"):
        sort_key = "scale"
    try:
        limit = max(1, min(int(request.args.get("limit", 24)), 60))
    except ValueError:
        limit = 24
    conn = _get_db()
    cur = conn.cursor()
    try:
        share_date, quote_date = _latest_dates(cur)
        if not share_date:
            return _cached_json({"share_date": None, "rows": []})
        rows = _fetch_rows(cur, share_date, quote_date, include_t0,
                           category=category)
        agg = list(_benchmark_agg(rows).values())
        if sort_key == "scale":
            agg.sort(key=lambda b: b["scale"], reverse=True)
        else:
            agg.sort(key=lambda b: b["flows"][sort_key], reverse=True)
        for b in agg:
            b.pop("cover", None)
        return _cached_json({
            "share_date": share_date.isoformat(),
            "quote_date": quote_date.isoformat() if quote_date else None,
            "rows": agg[:limit],
        })
    finally:
        _release_db(conn)


@bp.route("/api/benchmark/<code>")
def api_benchmark_detail(code):
    range_key = request.args.get("range", "1y")
    if range_key not in RANGE_DAYS:
        range_key = "1y"
    include_t0 = _include_t0()
    conn = _get_db()
    cur = conn.cursor()
    try:
        share_date, quote_date = _latest_dates(cur)
        if not share_date:
            return _cached_json({"error": "暂无数据"}, 60), 404

        rows = _fetch_rows(cur, share_date, quote_date, include_t0, benchmark=code)
        if not rows:
            return _cached_json({"error": "该基准下暂无 ETF"}, 60), 404

        agg = _benchmark_agg(rows).get(code)
        if not agg:
            return _cached_json({"error": "该基准下暂无 ETF"}, 60), 404
        agg.pop("cover", None)

        members = sorted(rows, key=lambda r: (r["scale"] is None, -(r["scale"] or 0)))
        agg["members"] = [_slim(r) for r in members]
        agg["share_date"] = share_date.isoformat()
        agg["quote_date"] = quote_date.isoformat() if quote_date else None

        cutoff = _range_cutoff(range_key)
        params = [code]
        sql = """
            SELECT s.trade_date, SUM(s.total_share)
            FROM flow_etf_share s
            JOIN flow_etf_info i ON i.ts_code = s.ts_code
            WHERE i.benchmark_code = %s
        """
        if not include_t0:
            sql += " AND i.is_t0 = FALSE"
        if cutoff:
            sql += " AND s.trade_date >= %s"
            params.append(cutoff)
        sql += " GROUP BY s.trade_date ORDER BY s.trade_date"
        cur.execute(sql, params)
        agg["series"] = [{"date": r[0].isoformat(), "value": float(r[1])}
                         for r in cur.fetchall()]

        # 同类型指数价格走势 (如沪深300), 无映射/取数失败时不返回
        idx = _index_series(code, cutoff, agg.get("benchmark_name"))
        if idx:
            agg["index_name"] = idx["name"]
            agg["index_symbol"] = idx["symbol"]
            agg["index_series"] = idx["series"]

        # 日度资金流 (Δ份额 × 当日收盘)
        flow_params = [code]
        flow_sql = """
            WITH d AS (
                SELECT s.ts_code, s.trade_date, s.total_share,
                       LAG(s.total_share) OVER (
                           PARTITION BY s.ts_code ORDER BY s.trade_date
                       ) AS prev,
                       LAG(s.trade_date) OVER (
                           PARTITION BY s.ts_code ORDER BY s.trade_date
                       ) AS prev_date
                FROM flow_etf_share s
                JOIN flow_etf_info i ON i.ts_code = s.ts_code
                WHERE i.benchmark_code = %s
        """
        if not include_t0:
            flow_sql += " AND i.is_t0 = FALSE"
        if cutoff:
            flow_sql += " AND s.trade_date >= %s"
            flow_params.append(cutoff)
        flow_sql += """
            )
            SELECT d.trade_date, SUM((d.total_share - d.prev) * q.close)
            FROM d
            JOIN flow_etf_quote q
              ON q.ts_code = d.ts_code AND q.trade_date = d.trade_date
            WHERE d.prev IS NOT NULL
              AND d.prev_date >= d.trade_date - 10
            GROUP BY d.trade_date
            ORDER BY d.trade_date
        """
        cur.execute(flow_sql, flow_params)
        agg["flow_series"] = [
            {"date": r[0].isoformat(), "value": float(r[1])}
            for r in cur.fetchall() if r[1] is not None
        ]
        agg["range"] = range_key
        return _cached_json(agg)
    finally:
        _release_db(conn)


# ─── 注册 ────────────────────────────────────────────────────

def register_flow(app, get_db, release_db, cached_json):
    global _get_db, _release_db, _cached_json
    _get_db = get_db
    _release_db = release_db
    _cached_json = cached_json
    app.register_blueprint(bp)
