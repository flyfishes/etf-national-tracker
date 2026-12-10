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
- 份额 (flow_etf_share) 为权威数据, 上交所可回填 3 年, 深交所自采集日起累积;
- 行情 (flow_etf_quote) 为采集日快照, 用于规模与资金流估算 (Δ份额 × 最新收盘价);
- 资金流为估算值, 单位: 元。
"""
import os
from datetime import date, timedelta

from flask import Blueprint, request, send_from_directory

bp = Blueprint("flow_api", __name__, url_prefix="/flow")

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
STATIC_FLOW = os.path.join(PROJECT_ROOT, "static", "flow")

FLOW_KEYS = ("day", "week", "month", "quarter", "year", "abs")
RANGE_DAYS = {"1y": 366, "3y": 366 * 3 + 15, "all": None}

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


def _fetch_rows(cur, share_date, quote_date, include_t0=False, code=None, benchmark=None):
    """读取单只/全部 ETF 的最新份额、收盘价与各周期基期份额"""
    bd = _base_dates(share_date)
    where = []
    params = {
        "sdate": share_date,
        "qdate": quote_date or share_date,
        "week": bd["week"],
        "month": bd["month"],
        "quarter": bd["quarter"],
        "year": bd["year"],
    }
    if not include_t0:
        where.append("i.is_t0 = FALSE")
    if code:
        where.append("i.ts_code = %(code)s")
        params["code"] = code
    if benchmark:
        where.append("i.benchmark_code = %(benchmark)s")
        params["benchmark"] = benchmark
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""

    cur.execute("""
        SELECT i.ts_code, i.name, i.exchange, i.is_t0,
               i.benchmark_code, i.benchmark_name,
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
            ORDER BY x.trade_date DESC LIMIT 1
        ) p ON TRUE
        LEFT JOIN LATERAL (
            SELECT total_share FROM flow_etf_share x
            WHERE x.ts_code = i.ts_code AND x.trade_date <= %(week)s
            ORDER BY x.trade_date DESC LIMIT 1
        ) w ON TRUE
        LEFT JOIN LATERAL (
            SELECT total_share FROM flow_etf_share x
            WHERE x.ts_code = i.ts_code AND x.trade_date <= %(month)s
            ORDER BY x.trade_date DESC LIMIT 1
        ) m ON TRUE
        LEFT JOIN LATERAL (
            SELECT total_share FROM flow_etf_share x
            WHERE x.ts_code = i.ts_code AND x.trade_date <= %(quarter)s
            ORDER BY x.trade_date DESC LIMIT 1
        ) qt ON TRUE
        LEFT JOIN LATERAL (
            SELECT total_share FROM flow_etf_share x
            WHERE x.ts_code = i.ts_code AND x.trade_date <= %(year)s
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
        (ts_code, name, exchange, is_t0, bm_code, bm_name,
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


def _slim(row):
    """列表用的精简结构"""
    return {
        "ts_code": row["ts_code"],
        "name": row["name"],
        "exchange": row["exchange"],
        "is_t0": row["is_t0"],
        "benchmark_code": row["benchmark_code"],
        "benchmark_name": row["benchmark_name"],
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


def _include_t0():
    return request.args.get("include_t0", "0") in ("1", "true", "True")


# ─── 页面 ────────────────────────────────────────────────────

@bp.route("")
@bp.route("/")
def flow_page():
    return send_from_directory(STATIC_FLOW, "index.html")


# ─── 总览 ────────────────────────────────────────────────────

@bp.route("/api/overview")
def api_overview():
    include_t0 = _include_t0()
    conn = _get_db()
    cur = conn.cursor()
    try:
        share_date, quote_date = _latest_dates(cur)
        if not share_date:
            return _cached_json({
                "share_date": None, "quote_date": None,
                "kpi": None, "inflow": [], "outflow": [], "scale_top": [],
                "benchmarks": [],
            })
        rows = _fetch_rows(cur, share_date, quote_date, include_t0)

        total_share = sum(r["share"] for r in rows if r["share"] is not None)
        total_scale = sum(r["scale"] for r in rows if r["scale"] is not None)
        kpi = {
            "count": len(rows),
            "total_share": total_share,
            "total_scale": total_scale,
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
            "kpi": kpi,
            "inflow": by_flow("day", True)[:10],
            "outflow": by_flow("day", False)[:10],
            "scale_top": [_slim(r) for r in scale_top],
            "benchmarks": bench,
        })
    finally:
        _release_db(conn)


# ─── 六档预警 ────────────────────────────────────────────────

@bp.route("/api/alerts")
def api_alerts():
    type_key = request.args.get("type", "day")
    if type_key not in FLOW_KEYS:
        type_key = "day"
    include_t0 = _include_t0()
    try:
        limit = max(1, min(int(request.args.get("limit", 100)), 300))
    except ValueError:
        limit = 100

    conn = _get_db()
    cur = conn.cursor()
    try:
        share_date, quote_date = _latest_dates(cur)
        if not share_date:
            return _cached_json({"type": type_key, "share_date": None, "rows": []})
        rows = _fetch_rows(cur, share_date, quote_date, include_t0)
        valid = [r for r in rows if r["flows"][type_key]["value"] is not None]
        valid.sort(key=lambda r: abs(r["flows"][type_key]["value"]), reverse=True)

        result = []
        for i, r in enumerate(valid[:limit], 1):
            item = _slim(r)
            item["rank"] = i
            item["value"] = r["flows"][type_key]["value"]
            item["pct"] = r["flows"][type_key]["pct"]
            item["base_share"] = r["flows"][type_key]["base_share"]
            result.append(item)

        return _cached_json({
            "type": type_key,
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
                   benchmark_code, benchmark_name, manager, list_date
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

        return _cached_json({
            "info": {
                "ts_code": info[0], "name": info[1], "exchange": info[2] or "",
                "fund_type": info[3] or "", "is_t0": bool(info[4]),
                "benchmark_code": bm_code, "benchmark_name": info[6] or "其他",
                "manager": info[7] or "",
                "list_date": info[8].isoformat() if info[8] else None,
            },
            "share_date": share_date.isoformat() if share_date else None,
            "quote_date": quote_date.isoformat() if quote_date else None,
            "latest": _slim(row) if row else None,
            "range": range_key,
            "shares": shares,
            "quotes": quotes,
            "benchmark": benchmark,
        })
    finally:
        _release_db(conn)


# ─── 基准查询 ────────────────────────────────────────────────

@bp.route("/api/benchmark/hot")
def api_benchmark_hot():
    include_t0 = _include_t0()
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
        rows = _fetch_rows(cur, share_date, quote_date, include_t0)
        agg = list(_benchmark_agg(rows).values())
        agg.sort(key=lambda b: b["scale"], reverse=True)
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
