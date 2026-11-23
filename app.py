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
from config import DB_CONFIG, INDEX_ETFS, STOCK_LINK, FLASK_HOST, FLASK_PORT, FLASK_DEBUG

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

        # 2. 指数 ETF 价格
        index_prices = {}
        for code, name in INDEX_ETFS.items():
            cur.execute("""
                SELECT trade_date, close FROM etf_daily_price
                WHERE ts_code = %s AND trade_date >= %s ORDER BY trade_date
            """, (code, since))
            index_prices[code] = {
                "name": name,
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
            "info": info, "prices": prices, "shares": shares,
            "holders_latest": holders_latest, "holders_prev": holders_prev,
            "latest_report_date": report_dates[0].isoformat() if report_dates else None,
            "prev_report_date": report_dates[1].isoformat() if len(report_dates) > 1 else None,
            "stock_link": STOCK_LINK.format(code=ts_code),
        })
    finally:
        release_db(conn)

# ─── 任务管理 (放在末尾注册, 避免循环 import) ───
from admin_tasks import register_admin
register_admin(app, get_db, release_db)

if __name__ == "__main__":
    app.run(host=FLASK_HOST, port=FLASK_PORT, debug=FLASK_DEBUG)
