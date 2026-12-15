"""监控模块数据库访问 (表结构 + CRUD)"""
import os

import psycopg2.extras

_SCHEMA_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "schema.sql")

_get_db = None
_release_db = None
_schema_ready = False

LEVELS = ("info", "warn", "critical")


def configure(get_db, release_db):
    global _get_db, _release_db
    _get_db = get_db
    _release_db = release_db


def _cursor(conn):
    return conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)


def ensure_schema(force=False):
    """幂等建表 + 写入默认指数/规则"""
    global _schema_ready
    if _schema_ready and not force:
        return
    conn = _get_db()
    try:
        with open(_SCHEMA_PATH, "r", encoding="utf-8") as fh:
            sql = fh.read()
        cur = conn.cursor()
        cur.execute(sql)
        conn.commit()
        _schema_ready = True
    except Exception:
        conn.rollback()
        raise
    finally:
        _release_db(conn)


# ─── 指数 ────────────────────────────────────────────────────

def list_indices(enabled_only=False):
    conn = _get_db()
    try:
        cur = _cursor(conn)
        sql = "SELECT code, name, symbol, enabled, sort_order FROM monitor_index"
        if enabled_only:
            sql += " WHERE enabled = TRUE"
        sql += " ORDER BY sort_order, code"
        cur.execute(sql)
        return [dict(r) for r in cur.fetchall()]
    finally:
        _release_db(conn)


def upsert_index(code, name, symbol, enabled=True, sort_order=0):
    conn = _get_db()
    try:
        cur = _cursor(conn)
        cur.execute("""
            INSERT INTO monitor_index (code, name, symbol, enabled, sort_order)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (code) DO UPDATE SET
                name = EXCLUDED.name, symbol = EXCLUDED.symbol,
                enabled = EXCLUDED.enabled, sort_order = EXCLUDED.sort_order
            RETURNING code, name, symbol, enabled, sort_order
        """, (code, name, symbol, enabled, sort_order))
        row = dict(cur.fetchone())
        conn.commit()
        return row
    except Exception:
        conn.rollback()
        raise
    finally:
        _release_db(conn)


def update_index(code, fields):
    allowed = ("name", "symbol", "enabled", "sort_order")
    sets = [(k, fields[k]) for k in allowed if k in fields]
    if not sets:
        return None
    conn = _get_db()
    try:
        cur = _cursor(conn)
        clause = ", ".join(f"{k} = %s" for k, _ in sets)
        cur.execute(
            f"UPDATE monitor_index SET {clause} WHERE code = %s "
            "RETURNING code, name, symbol, enabled, sort_order",
            [v for _, v in sets] + [code])
        row = cur.fetchone()
        conn.commit()
        return dict(row) if row else None
    except Exception:
        conn.rollback()
        raise
    finally:
        _release_db(conn)


def delete_index(code):
    conn = _get_db()
    try:
        cur = conn.cursor()
        cur.execute("DELETE FROM monitor_index WHERE code = %s", (code,))
        deleted = cur.rowcount > 0
        conn.commit()
        return deleted
    except Exception:
        conn.rollback()
        raise
    finally:
        _release_db(conn)


# ─── 规则 ────────────────────────────────────────────────────

def list_rules(enabled_only=False):
    conn = _get_db()
    try:
        cur = _cursor(conn)
        sql = """SELECT id, name, type, params, level, cooldown_sec, enabled, updated_at
                 FROM monitor_rule"""
        if enabled_only:
            sql += " WHERE enabled = TRUE"
        sql += " ORDER BY id"
        cur.execute(sql)
        return [dict(r) for r in cur.fetchall()]
    finally:
        _release_db(conn)


def create_rule(name, rule_type, params, level="warn", cooldown_sec=300, enabled=True):
    conn = _get_db()
    try:
        cur = _cursor(conn)
        cur.execute("""
            INSERT INTO monitor_rule (name, type, params, level, cooldown_sec, enabled)
            VALUES (%s, %s, %s::jsonb, %s, %s, %s)
            RETURNING id, name, type, params, level, cooldown_sec, enabled, updated_at
        """, (name, rule_type, psycopg2.extras.Json(params), level, cooldown_sec, enabled))
        row = dict(cur.fetchone())
        conn.commit()
        return row
    except Exception:
        conn.rollback()
        raise
    finally:
        _release_db(conn)


def update_rule(rule_id, fields):
    allowed = ("name", "params", "level", "cooldown_sec", "enabled")
    sets = []
    values = []
    for key in allowed:
        if key not in fields:
            continue
        if key == "params":
            sets.append("params = %s::jsonb")
            values.append(psycopg2.extras.Json(fields[key]))
        else:
            sets.append(f"{key} = %s")
            values.append(fields[key])
    if not sets:
        return None
    sets.append("updated_at = NOW()")
    conn = _get_db()
    try:
        cur = _cursor(conn)
        cur.execute(
            f"UPDATE monitor_rule SET {', '.join(sets)} WHERE id = %s "
            "RETURNING id, name, type, params, level, cooldown_sec, enabled, updated_at",
            values + [rule_id])
        row = cur.fetchone()
        conn.commit()
        return dict(row) if row else None
    except Exception:
        conn.rollback()
        raise
    finally:
        _release_db(conn)


def delete_rule(rule_id):
    conn = _get_db()
    try:
        cur = conn.cursor()
        cur.execute("DELETE FROM monitor_rule WHERE id = %s", (rule_id,))
        deleted = cur.rowcount > 0
        conn.commit()
        return deleted
    except Exception:
        conn.rollback()
        raise
    finally:
        _release_db(conn)


# ─── 推送通道 ────────────────────────────────────────────────

def list_channels(enabled_only=False):
    conn = _get_db()
    try:
        cur = _cursor(conn)
        sql = """SELECT id, name, type, url, method, headers, secret, payload_template,
                        enabled, created_at
                 FROM monitor_channel"""
        if enabled_only:
            sql += " WHERE enabled = TRUE"
        sql += " ORDER BY id"
        cur.execute(sql)
        return [dict(r) for r in cur.fetchall()]
    finally:
        _release_db(conn)


def create_channel(name, url, method="POST", headers=None, secret=None, enabled=True,
                   payload_template=None):
    conn = _get_db()
    try:
        cur = _cursor(conn)
        template = psycopg2.extras.Json(payload_template) if payload_template else None
        cur.execute("""
            INSERT INTO monitor_channel
                (name, url, method, headers, secret, payload_template, enabled)
            VALUES (%s, %s, %s, %s::jsonb, %s, %s::jsonb, %s)
            RETURNING id, name, type, url, method, headers, secret, payload_template,
                      enabled, created_at
        """, (name, url, method, psycopg2.extras.Json(headers or {}), secret, template, enabled))
        row = dict(cur.fetchone())
        conn.commit()
        return row
    except Exception:
        conn.rollback()
        raise
    finally:
        _release_db(conn)


def update_channel(channel_id, fields):
    allowed = ("name", "url", "method", "headers", "secret", "payload_template", "enabled")
    sets = []
    values = []
    for key in allowed:
        if key not in fields:
            continue
        if key == "headers":
            sets.append("headers = %s::jsonb")
            values.append(psycopg2.extras.Json(fields[key] or {}))
        elif key == "payload_template":
            sets.append("payload_template = %s::jsonb")
            values.append(psycopg2.extras.Json(fields[key]) if fields[key] else None)
        else:
            sets.append(f"{key} = %s")
            values.append(fields[key])
    if not sets:
        return None
    conn = _get_db()
    try:
        cur = _cursor(conn)
        cur.execute(
            f"UPDATE monitor_channel SET {', '.join(sets)} WHERE id = %s "
            "RETURNING id, name, type, url, method, headers, secret, payload_template, "
            "enabled, created_at",
            values + [channel_id])
        row = cur.fetchone()
        conn.commit()
        return dict(row) if row else None
    except Exception:
        conn.rollback()
        raise
    finally:
        _release_db(conn)


def delete_channel(channel_id):
    conn = _get_db()
    try:
        cur = conn.cursor()
        cur.execute("DELETE FROM monitor_channel WHERE id = %s", (channel_id,))
        deleted = cur.rowcount > 0
        conn.commit()
        return deleted
    except Exception:
        conn.rollback()
        raise
    finally:
        _release_db(conn)


# ─── 告警 ────────────────────────────────────────────────────

def insert_alert(alert, push_status="pending", push_result=None):
    conn = _get_db()
    try:
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO monitor_alert
                (rule_id, rule_name, rule_type, index_code, index_name, level,
                 title, message, payload, price, pct, triggered_at,
                 push_status, push_result)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s,
                    COALESCE(%s, NOW()), %s, %s)
            RETURNING id
        """, (
            alert.get("rule_id"), alert.get("rule_name"), alert.get("rule_type"),
            alert.get("index_code"), alert.get("index_name"), alert.get("level"),
            alert.get("title"), alert.get("message"),
            psycopg2.extras.Json(alert.get("payload") or {}),
            alert.get("price"), alert.get("pct"), alert.get("triggered_at"),
            push_status, push_result,
        ))
        alert_id = cur.fetchone()[0]
        conn.commit()
        return alert_id
    except Exception:
        conn.rollback()
        raise
    finally:
        _release_db(conn)


def update_alert_push(alert_id, status, result):
    conn = _get_db()
    try:
        cur = conn.cursor()
        cur.execute(
            "UPDATE monitor_alert SET push_status = %s, push_result = %s WHERE id = %s",
            (status, (result or "")[:2000], alert_id))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        _release_db(conn)


def list_alerts(limit=100, level=None, index_code=None):
    conn = _get_db()
    try:
        cur = _cursor(conn)
        where, params = [], []
        if level:
            where.append("level = %s")
            params.append(level)
        if index_code:
            where.append("index_code = %s")
            params.append(index_code)
        sql = """SELECT id, rule_id, rule_name, rule_type, index_code, index_name,
                        level, title, message, payload, price, pct, triggered_at,
                        push_status, push_result
                 FROM monitor_alert"""
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY triggered_at DESC LIMIT %s"
        params.append(max(1, min(int(limit or 100), 500)))
        cur.execute(sql, params)
        rows = []
        for row in cur.fetchall():
            item = dict(row)
            for key in ("triggered_at",):
                if item.get(key) is not None:
                    item[key] = item[key].isoformat()
            if item.get("price") is not None:
                item["price"] = float(item["price"])
            if item.get("pct") is not None:
                item["pct"] = float(item["pct"])
            rows.append(item)
        return rows
    finally:
        _release_db(conn)


def count_alerts_today():
    conn = _get_db()
    try:
        cur = conn.cursor()
        cur.execute("""
            SELECT COUNT(*) FROM monitor_alert
            WHERE triggered_at >= date_trunc('day', now() AT TIME ZONE 'Asia/Shanghai')
                                      AT TIME ZONE 'Asia/Shanghai'
        """)
        return int(cur.fetchone()[0])
    finally:
        _release_db(conn)


def latest_alert_id():
    """最新告警 ID (SSE 判断是否有新告警)"""
    conn = _get_db()
    try:
        cur = conn.cursor()
        cur.execute("SELECT COALESCE(MAX(id), 0) FROM monitor_alert")
        return int(cur.fetchone()[0])
    finally:
        _release_db(conn)
