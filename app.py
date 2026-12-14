"""
ETF 国家队量化看板 — Flask 后端 API
启动: python app.py
"""
import os, sys, json, hashlib
from datetime import datetime, timedelta
from decimal import Decimal
from flask import Flask, jsonify, request, send_from_directory, make_response
import psycopg2
import psycopg2.extras
from psycopg2 import pool as pg_pool

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from config import DB_CONFIG, INDEX_ETFS, ETF_INDEX_MAP, STOCK_LINK, FLASK_HOST, FLASK_PORT, FLASK_DEBUG

app = Flask(__name__, static_folder="static", static_url_path="")

CACHE_MAX_AGE = 60  # 秒; 份额数据 T+1, 60 秒缓存无时效风险

_pool = None

def get_db():
    global _pool
    if _pool is None:
        _pool = pg_pool.ThreadedConnectionPool(1, 5, **DB_CONFIG)
    return _pool.getconn()

def release_db(conn):
    _pool.putconn(conn)

def cached_json(payload, max_age=CACHE_MAX_AGE):
    """输出 JSON 并附带 ETag / Cache-Control, 命中 ETag 时返回 304"""
    body = json.dumps(payload, cls=DecimalEncoder, ensure_ascii=False)
    etag = 'W/"%s"' % hashlib.md5(body.encode("utf-8")).hexdigest()
    if request.headers.get("If-None-Match") == etag:
        resp = make_response("", 304)
    else:
        resp = make_response(body)
        resp.mimetype = "application/json"
    resp.headers["ETag"] = etag
    resp.headers["Cache-Control"] = f"public, max-age={max_age}"
    return resp


class DecimalEncoder(json.JSONEncoder):
    def default(self, o):
        if isinstance(o, Decimal): return float(o)
        return super().default(o)

app.json_provider_class = type('P', (), {'dumps': staticmethod(lambda obj, **kw: json.dumps(obj, cls=DecimalEncoder, ensure_ascii=False, **kw)), 'loads': staticmethod(json.loads)})

def decimal_to_float(rows, desc):
    """Convert psycopg2 rows to list of dicts with Decimal→float"""
    cols = [d[0] for d in desc]
    result = []
    for row in rows:
        d = {}
        for i, v in enumerate(row):
            if isinstance(v, Decimal): v = float(v)
            elif hasattr(v, 'isoformat'): v = v.isoformat()
            d[cols[i]] = v
        result.append(d)
    return result

# ─── 静态页面 ───
@app.route("/")
def index_page():
    return send_from_directory("static", "index.html")

@app.route("/detail/<ts_code>")
def detail_page(ts_code):
    return send_from_directory("static", "detail.html")

# ─── API: 主页图表数据 ───
@app.route("/api/overview/chart")
def api_overview_chart():
    days = int(request.args.get("days", 365))

    # 走势图对比的 ETF 由表格多选传入, 缺省回退到默认 4 只, 最多 5 只
    raw_codes = request.args.get("codes")
    if raw_codes is None:
        chart_codes = list(INDEX_ETFS)
    else:
        chart_codes = []
        for code in raw_codes.split(","):
            code = code.strip()
            if code and code not in chart_codes:
                chart_codes.append(code)
        chart_codes = chart_codes[:5]

    conn = get_db()
    cur = conn.cursor()
    try:
        since = (datetime.now() - timedelta(days=days)).date()

        # 1. 国家队 ETF 总份额 (按日汇总)
        cur.execute("""
            SELECT s.trade_date, SUM(s.total_share) as total
            FROM etf_daily_share s
            JOIN etf_info e ON e.ts_code = s.ts_code
            WHERE e.is_nt_held = TRUE AND s.trade_date >= %s
            GROUP BY s.trade_date ORDER BY s.trade_date
        """, (since,))
        share_data = [{"date": r[0].isoformat(), "total": float(r[1])} for r in cur.fetchall()]

        # 2. 所选 ETF 价格走势
        index_prices = {}
        name_map = {}
        if chart_codes:
            cur.execute("SELECT ts_code, name FROM etf_info WHERE ts_code = ANY(%s)",
                        (chart_codes,))
            name_map = {r[0]: r[1] for r in cur.fetchall() if r[1]}
        for code in chart_codes:
            cur.execute("""
                SELECT trade_date, close FROM etf_daily_price
                WHERE ts_code = %s AND trade_date >= %s ORDER BY trade_date
            """, (code, since))
            index_prices[code] = {
                "name": name_map.get(code) or INDEX_ETFS.get(code) or code,
                "data": [{"date": r[0].isoformat(), "close": float(r[1])} for r in cur.fetchall()]
            }

        return cached_json({"share_total": share_data, "index_prices": index_prices})
    finally:
        release_db(conn)

# ─── API: 主页表格数据 ───
@app.route("/api/overview/table")
def api_overview_table():
    days = int(request.args.get("days", 365))
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute("SELECT MAX(trade_date) FROM etf_daily_share")
        latest_date = cur.fetchone()[0]
        if not latest_date:
            return cached_json({"data": [], "latest_share_date": None})

        since = (datetime.now() - timedelta(days=days)).date()

        # 1) 最新份额 + 各周期基期份额 + 区间起点 (单条 SQL)
        cur.execute("""
            SELECT
                e.ts_code, e.name, ls.total_share,
                (SELECT s.total_share FROM etf_daily_share s
                 WHERE s.ts_code = e.ts_code AND s.trade_date <= %s
                 ORDER BY s.trade_date DESC LIMIT 1),
                (SELECT s.total_share FROM etf_daily_share s
                 WHERE s.ts_code = e.ts_code AND s.trade_date <= %s
                 ORDER BY s.trade_date DESC LIMIT 1),
                (SELECT s.total_share FROM etf_daily_share s
                 WHERE s.ts_code = e.ts_code AND s.trade_date <= %s
                 ORDER BY s.trade_date DESC LIMIT 1),
                (SELECT s.total_share FROM etf_daily_share s
                 WHERE s.ts_code = e.ts_code AND s.trade_date <= %s
                 ORDER BY s.trade_date DESC LIMIT 1),
                (SELECT s.total_share FROM etf_daily_share s
                 WHERE s.ts_code = e.ts_code AND s.trade_date <= %s
                 ORDER BY s.trade_date DESC LIMIT 1),
                (SELECT s.trade_date FROM etf_daily_share s
                 WHERE s.ts_code = e.ts_code AND s.trade_date <= %s
                 ORDER BY s.trade_date DESC LIMIT 1)
            FROM (SELECT DISTINCT ts_code, name FROM nt_etf_list) e
            LEFT JOIN etf_daily_share ls
                ON ls.ts_code = e.ts_code AND ls.trade_date = %s
            ORDER BY e.ts_code
        """, (
            latest_date - timedelta(days=1),
            latest_date - timedelta(days=7),
            latest_date - timedelta(days=30),
            latest_date - timedelta(days=90),
            latest_date - timedelta(days=365),
            since,
            latest_date,
        ))
        share_rows = cur.fetchall()

        # 2) 区间涨跌幅所需收盘价 (单条 SQL)
        cur.execute("""
            SELECT
                e.ts_code,
                (SELECT p.close FROM etf_daily_price p
                 WHERE p.ts_code = e.ts_code ORDER BY p.trade_date DESC LIMIT 1),
                (SELECT p.close FROM etf_daily_price p
                 WHERE p.ts_code = e.ts_code AND p.trade_date <= %s
                 ORDER BY p.trade_date DESC LIMIT 1)
            FROM (SELECT DISTINCT ts_code FROM nt_etf_list) e
        """, (since,))
        price_map = {r[0]: (r[1], r[2]) for r in cur.fetchall()}

        # 3) 国家队持仓汇总 (单条 SQL)
        cur.execute("""
            SELECT ts_code,
                   COALESCE(SUM(latest_hold_ratio), 0),
                   COALESCE(SUM(latest_hold_amount), 0),
                   MAX(latest_report_date), MAX(prev_report_date),
                   BOOL_OR(is_new_entry)
            FROM nt_etf_list GROUP BY ts_code
        """)
        nt_map = {r[0]: r for r in cur.fetchall()}

        # 4) 上期国家队持有额 (单条 SQL)
        cur.execute("""
            SELECT n.ts_code, COALESCE(SUM(h.hold_amount), 0)
            FROM (SELECT ts_code, MAX(prev_report_date) AS prev
                  FROM nt_etf_list GROUP BY ts_code) n
            JOIN etf_holder h
              ON h.ts_code = n.ts_code AND h.report_date = n.prev AND h.is_nt = TRUE
            GROUP BY n.ts_code
        """)
        prev_amt_map = {r[0]: float(r[1]) for r in cur.fetchall()}

        # 5) 指数 PE 全历史百分位 (单条 SQL)
        cur.execute("""
            WITH cur AS (
                SELECT DISTINCT ON (index_code) index_code, pe AS current
                FROM index_valuation WHERE pe IS NOT NULL
                ORDER BY index_code, trade_date DESC
            )
            SELECT v.index_code, COUNT(*) FILTER (WHERE v.pe <= c.current), COUNT(*)
            FROM index_valuation v
            JOIN cur c ON c.index_code = v.index_code
            WHERE v.pe IS NOT NULL
            GROUP BY v.index_code, c.current
        """)
        pe_pct_map = {r[0]: (round(r[1] / r[2] * 100, 2) if r[2] else None) for r in cur.fetchall()}

        results = []
        for code, name, latest_share, s1d, s1w, s1m, s3m, s1y, range_start in share_rows:
            latest_share = float(latest_share) if latest_share is not None else None
            row = {"ts_code": code, "name": name, "latest_share": latest_share}
            for label, base in (("1d", s1d), ("1w", s1w), ("1m", s1m), ("3m", s3m), ("1y", s1y)):
                base = float(base) if base is not None else None
                if base and base > 0 and latest_share is not None:
                    row[f"share_chg_{label}"] = round((latest_share - base) / base * 100, 4)
                else:
                    row[f"share_chg_{label}"] = None

            row["range_start"] = range_start.isoformat() if range_start else None
            row["range_end"] = latest_date.isoformat()

            nr = nt_map.get(code)
            nt_amount = 0.0
            if nr:
                row["nt_hold_ratio"] = float(nr[1]) if nr[1] else 0
                nt_amount = float(nr[2]) if nr[2] else 0
                prev_report = nr[4]
                row["nt_is_new"] = bool(nr[5]) if nr[5] else False
                row["latest_report_date"] = nr[3].isoformat() if nr[3] else None
                row["prev_report_date"] = prev_report.isoformat() if prev_report else None
            else:
                row["nt_hold_ratio"] = 0
                row["nt_is_new"] = False
                row["latest_report_date"] = None
                row["prev_report_date"] = None

            prev_nt_amount = prev_amt_map.get(code)
            if nt_amount > 0 and prev_nt_amount:
                row["nt_hold_change"] = round((nt_amount - prev_nt_amount) / prev_nt_amount * 100, 2)
            else:
                row["nt_hold_change"] = None

            close_now, close_base = price_map.get(code, (None, None))
            row["price_chg_period"] = None
            if close_now and close_base and float(close_base) > 0:
                row["price_chg_period"] = round(
                    (float(close_now) - float(close_base)) / float(close_base) * 100, 2)

            index_code, _ = ETF_INDEX_MAP.get(code, (None, None))
            row["pe_pct"] = pe_pct_map.get(index_code) if index_code else None
            row["pe_level"] = _valuation_level(row["pe_pct"])

            results.append(row)

        return cached_json({
            "data": results,
            "latest_share_date": latest_date.isoformat(),
        })
    finally:
        release_db(conn)

# ─── API: ETF 详情 ───
@app.route("/api/detail/<ts_code>")
def api_detail(ts_code):
    days = int(request.args.get("days", 365))
    conn = get_db()
    cur = conn.cursor()
    try:
        since = (datetime.now() - timedelta(days=days)).date()

        # 基本信息
        cur.execute("SELECT ts_code, name FROM etf_info WHERE ts_code = %s", (ts_code,))
        info_row = cur.fetchone()
        if not info_row:
            return jsonify({"error": "ETF not found"}), 404

        info = {"ts_code": info_row[0], "name": info_row[1]}

        # 价格时序
        cur.execute("""
            SELECT trade_date, open, high, low, close, volume
            FROM etf_daily_price WHERE ts_code=%s AND trade_date>=%s ORDER BY trade_date
        """, (ts_code, since))
        prices = [{"date": r[0].isoformat(), "open": float(r[1]), "high": float(r[2]),
                    "low": float(r[3]), "close": float(r[4]), "volume": int(r[5])} for r in cur.fetchall()]

        # 份额时序
        cur.execute("""
            SELECT trade_date, total_share FROM etf_daily_share
            WHERE ts_code=%s AND trade_date>=%s ORDER BY trade_date
        """, (ts_code, since))
        shares = [{"date": r[0].isoformat(), "total_share": float(r[1])} for r in cur.fetchall()]

        # 跟踪指数价格时序 (按 ETF_INDEX_MAP 映射; 无映射或取数失败则为 None)
        index = None
        mapping = ETF_INDEX_MAP.get(ts_code)
        if mapping:
            idx_code, idx_name = mapping
            idx = load_index_series_for(idx_code, idx_name)
            if idx:
                idx_points = [{"date": p["date"], "close": p["value"]}
                              for p in idx["series"] if p["date"] >= since.isoformat()]
                if idx_points:
                    index = {"code": idx_code, "name": idx["name"], "series": idx_points}

        # 十大持有人 (最新两期)
        cur.execute("""
            SELECT DISTINCT report_date FROM etf_holder
            WHERE ts_code=%s ORDER BY report_date DESC LIMIT 2
        """, (ts_code,))
        report_dates = [r[0] for r in cur.fetchall()]

        holders_latest = []
        holders_prev = []
        if report_dates:
            cur.execute("""
                SELECT rank, holder_name, hold_amount, hold_ratio, is_nt, report_date
                FROM etf_holder WHERE ts_code=%s AND report_date=%s ORDER BY rank
            """, (ts_code, report_dates[0]))
            for r in cur.fetchall():
                holders_latest.append({
                    "rank": r[0], "holder_name": r[1], "hold_amount": float(r[2]),
                    "hold_ratio": float(r[3]), "is_nt": r[4], "report_date": r[5].isoformat()
                })

        if len(report_dates) > 1:
            cur.execute("""
                SELECT rank, holder_name, hold_amount, hold_ratio, is_nt, report_date
                FROM etf_holder WHERE ts_code=%s AND report_date=%s ORDER BY rank
            """, (ts_code, report_dates[1]))
            for r in cur.fetchall():
                holders_prev.append({
                    "rank": r[0], "holder_name": r[1], "hold_amount": float(r[2]),
                    "hold_ratio": float(r[3]), "is_nt": r[4], "report_date": r[5].isoformat()
                })

        return jsonify({
            "info": info, "prices": prices, "shares": shares, "index": index,
            "holders_latest": holders_latest, "holders_prev": holders_prev,
            "latest_report_date": report_dates[0].isoformat() if report_dates else None,
            "prev_report_date": report_dates[1].isoformat() if len(report_dates) > 1 else None,
            "stock_link": STOCK_LINK.format(code=ts_code),
        })
    finally:
        release_db(conn)

# ─── 历史估值 ───
VALUATION_WINDOWS = {"3y": 1095, "5y": 1825, "10y": 3650, "all": None}

def _valuation_since(anchor, window):
    days = VALUATION_WINDOWS.get(window)
    return None if days is None else anchor - timedelta(days=days)

def _valuation_level(pct):
    if pct is None: return None
    if pct < 20: return "low"
    if pct > 80: return "high"
    return "mid"

@app.route("/valuation")
def valuation_page():
    return send_from_directory("static", "valuation.html")

@app.route("/api/valuation/table")
def api_valuation_table():
    window = request.args.get("window", "5y")
    if window not in VALUATION_WINDOWS:
        window = "5y"
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute("SELECT MAX(trade_date) FROM index_valuation")
        anchor = cur.fetchone()[0]
        if not anchor:
            return cached_json({"data": [], "window": window, "latest_date": None})
        since = _valuation_since(anchor, window)

        def stats(col):
            """窗口内最新值 + 估值百分位 (<= 当前值的样本占比)"""
            cur.execute(f"""
                WITH cur AS (
                    SELECT DISTINCT ON (index_code) index_code, trade_date, {col} AS current
                    FROM index_valuation WHERE {col} IS NOT NULL
                    ORDER BY index_code, trade_date DESC
                )
                SELECT v.index_code, c.trade_date, c.current,
                       COUNT(*) FILTER (WHERE v.{col} <= c.current), COUNT(*)
                FROM index_valuation v
                JOIN cur c ON c.index_code = v.index_code
                WHERE v.{col} IS NOT NULL
                  AND (%s IS NULL OR v.trade_date >= %s)
                GROUP BY v.index_code, c.trade_date, c.current
            """, (since, since))
            return {r[0]: {"date": r[1].isoformat(), "current": float(r[2]),
                           "pct": round(r[3] / r[4] * 100, 2) if r[4] else None}
                    for r in cur.fetchall()}

        pe_stats, pb_stats = stats("pe"), stats("pb")

        cur.execute("SELECT DISTINCT ts_code, name FROM nt_etf_list ORDER BY ts_code")
        results = []
        for ts_code, name in cur.fetchall():
            index_code, index_name = ETF_INDEX_MAP.get(ts_code, (None, None))
            pe = pe_stats.get(index_code) if index_code else None
            pb = pb_stats.get(index_code) if index_code else None
            results.append({
                "ts_code": ts_code, "name": name,
                "index_code": index_code, "index_name": index_name,
                "data_date": (pe or pb or {}).get("date"),
                "pe": pe["current"] if pe else None,
                "pe_pct": pe["pct"] if pe else None,
                "pe_level": _valuation_level(pe["pct"] if pe else None),
                "pb": pb["current"] if pb else None,
                "pb_pct": pb["pct"] if pb else None,
                "pb_level": _valuation_level(pb["pct"] if pb else None),
            })

        return cached_json({
            "data": results,
            "window": window,
            "latest_date": anchor.isoformat(),
        })
    finally:
        release_db(conn)

@app.route("/api/valuation/<index_code>")
def api_valuation_index(index_code):
    window = request.args.get("window", "5y")
    if window not in VALUATION_WINDOWS:
        window = "5y"
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute("""
            SELECT MAX(trade_date) FROM index_valuation
            WHERE index_code = %s AND pe IS NOT NULL
        """, (index_code,))
        anchor = cur.fetchone()[0]
        if not anchor:
            return jsonify({"error": "该指数暂无估值数据"}), 404
        since = _valuation_since(anchor, window)

        cur.execute("""
            SELECT trade_date, pe, pb FROM index_valuation
            WHERE index_code = %s AND (%s IS NULL OR trade_date >= %s)
              AND (pe IS NOT NULL OR pb IS NOT NULL)
            ORDER BY trade_date
        """, (index_code, since, since))
        pe_series, pb_series = [], []
        for trade_date, pe, pb in cur.fetchall():
            if pe is not None:
                pe_series.append({"date": trade_date.isoformat(), "value": float(pe)})
            if pb is not None:
                pb_series.append({"date": trade_date.isoformat(), "value": float(pb)})

        def latest(col):
            cur.execute(f"""
                SELECT trade_date, {col} FROM index_valuation
                WHERE index_code = %s AND {col} IS NOT NULL
                ORDER BY trade_date DESC LIMIT 1
            """, (index_code,))
            return cur.fetchone()

        def percentile(series, current):
            if current is None or not series:
                return None
            return round(sum(1 for p in series if p["value"] <= current) / len(series) * 100, 2)

        pe_cur, pb_cur = latest("pe"), latest("pb")
        pe_value = float(pe_cur[1]) if pe_cur else None
        pb_value = float(pb_cur[1]) if pb_cur else None
        pe_pct = percentile(pe_series, pe_value)
        pb_pct = percentile(pb_series, pb_value)

        index_name = next((n for c, n in ETF_INDEX_MAP.values() if c == index_code), index_code)
        return cached_json({
            "index_code": index_code,
            "index_name": index_name,
            "window": window,
            "series": {"pe": pe_series, "pb": pb_series},
            "pe": {
                "current": pe_value,
                "date": pe_cur[0].isoformat() if pe_cur else None,
                "pct": pe_pct, "level": _valuation_level(pe_pct),
            },
            "pb": {
                "current": pb_value,
                "date": pb_cur[0].isoformat() if pb_cur else None,
                "pct": pb_pct, "level": _valuation_level(pb_pct),
            },
        })
    finally:
        release_db(conn)

# ─── 任务管理 (放在末尾注册, 避免循环 import) ───
from admin_tasks import register_admin
register_admin(app, get_db, release_db)

# ─── ETF 资金流看板 (独立 Blueprint, /flow) ───
from flow_api import register_flow, load_index_series_for
register_flow(app, get_db, release_db, cached_json)

# ─── 热门指数监控 (独立 Blueprint, /monitor) ───
from monitor.api import register_monitor
from monitor.engine import engine as monitor_engine
register_monitor(app, get_db, release_db)


if __name__ == "__main__":
    try:
        app.run(host=FLASK_HOST, port=FLASK_PORT, debug=FLASK_DEBUG)
    finally:
        monitor_engine.stop()
