"""
ETF 国家队量化看板 — 任务管理 (后台调度 / 手动执行 / 运行日志)

设计说明:
- 调度器使用 APScheduler BackgroundScheduler, 每 30 秒 tick 一次;
  daily 任务在到达配置时间且当天没有成功的 scheduled 运行后补跑一次,
  holder 任务在报告期截止日 (6/30, 12/31) 之后的第 n~m 天窗口内每天执行一次。
- 采集脚本通过 subprocess 在后台线程中执行, stdout/stderr 合并后写库。
- 本项目按单进程部署 (python app.py, 且 FLASK_DEBUG=False)。
  若以多进程方式 (如 gunicorn --workers N) 运行, 每个进程都会启动调度器,
  存在重复调度风险; 此时需改为独立调度进程或加分布式锁。
"""
import os
import sys
import re
import atexit
import logging
import queue
import threading
import time
import subprocess
from datetime import datetime, date, timedelta

from flask import Blueprint, jsonify, request, send_from_directory

try:
    from apscheduler.schedulers.background import BackgroundScheduler
except ImportError:  # 允许依赖缺失时应用仍可启动 (仅失去自动调度)
    BackgroundScheduler = None

logger = logging.getLogger("admin_tasks")

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(PROJECT_ROOT, "static")

# 任务定义: task_key -> (脚本, 默认名称)
TASK_SCRIPTS = {
    "daily": "daily_collector.py",
    "holder": "holder_collector.py",
    "valuation": "valuation_collector.py",
    "nt_list": "nt_list_collector.py",
    "flow_daily": "flow_collector.py",
    "flow_init": "flow_collector.py",
}

OUTPUT_LIMIT = 200000      # 入库 output 最大字符数
RUN_OUTPUT_LIMIT = 2000    # 列表接口 output 截断长度
RUN_SUBPROCESS_TIMEOUT = 6 * 3600  # 单个采集进程最长 6 小时
OUTPUT_FLUSH_INTERVAL = 2.0        # 运行中日志回写间隔(秒)

TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
DATE_RE = re.compile(r"^\d{8}$")

# 由 register_admin 注入
_get_db = None
_release_db = None

bp = Blueprint("admin_tasks", __name__)

_run_lock = threading.Lock()
_scheduler = None
_schema_ready = False
_registered = False


# ─── 数据库工具 ────────────────────────────────────────────────

def _ensure_schema():
    """幂等创建任务表并写入默认配置"""
    global _schema_ready
    conn = _get_db()
    try:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS task_config (
                task_key     VARCHAR(20) PRIMARY KEY,
                task_name    VARCHAR(100) NOT NULL,
                enabled      BOOLEAN NOT NULL DEFAULT TRUE,
                run_time     TIME NOT NULL DEFAULT '19:00',
                window_start INTEGER,
                window_end   INTEGER,
                updated_at   TIMESTAMP NOT NULL DEFAULT NOW()
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS task_run (
                id          BIGSERIAL PRIMARY KEY,
                task_key    VARCHAR(20) NOT NULL,
                "trigger"   VARCHAR(20) NOT NULL,
                params      TEXT,
                command     TEXT,
                status      VARCHAR(20) NOT NULL,
                exit_code   INTEGER,
                output      TEXT,
                started_at  TIMESTAMP NOT NULL DEFAULT NOW(),
                finished_at TIMESTAMP
            )
        """)
        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_task_run_key_id
            ON task_run (task_key, id DESC)
        """)
        cur.execute("""
            INSERT INTO task_config (task_key, task_name, enabled, run_time, window_start, window_end)
            VALUES
                ('daily',     '每日数据采集',     TRUE, '19:00', NULL, NULL),
                ('holder',    '半年报/年报采集', TRUE, '20:00', 1, 60),
                ('valuation', '估值数据采集',     TRUE, '19:30', NULL, NULL),
                ('nt_list',   '国家队ETF名单更新', FALSE, '08:00', NULL, NULL),
                ('flow_daily', 'ETF资金流每日采集', TRUE, '19:10', NULL, NULL),
                ('flow_init',  'ETF资金流初始化回填', FALSE, '08:10', NULL, NULL)
            ON CONFLICT (task_key) DO NOTHING
        """)
        conn.commit()
        _schema_ready = True
    except Exception:
        conn.rollback()
        raise
    finally:
        _release_db(conn)


def _ensure_schema_once():
    """表未就绪时重试 (启动时数据库暂不可用等情况)"""
    if _schema_ready:
        return
    try:
        _ensure_schema()
    except Exception:
        logger.exception("[admin_tasks] 初始化任务表失败")


def _recover_interrupted_runs():
    """启动时清理残留的 running 记录: 进程重启后对应线程必然已消失"""
    conn = _get_db()
    try:
        cur = conn.cursor()
        cur.execute("""
            UPDATE task_run
            SET status = 'failed',
                exit_code = -1,
                finished_at = NOW(),
                output = COALESCE(output, '') || E'\\n[中断] 服务重启, 本次运行未正常结束'
            WHERE status = 'running'
        """)
        count = cur.rowcount
        conn.commit()
        if count:
            logger.warning("[admin_tasks] 已将 %d 条残留 running 记录标记为中断", count)
    except Exception:
        conn.rollback()
        logger.exception("[admin_tasks] 清理残留 running 记录失败")
    finally:
        _release_db(conn)


def _load_tasks():
    conn = _get_db()
    try:
        cur = conn.cursor()
        cur.execute("""
            SELECT task_key, task_name, enabled, run_time, window_start, window_end
            FROM task_config ORDER BY task_key
        """)
        return [
            {
                "task_key": r[0],
                "task_name": r[1],
                "enabled": bool(r[2]),
                "run_time": r[3],
                "window_start": r[4],
                "window_end": r[5],
            }
            for r in cur.fetchall()
        ]
    finally:
        _release_db(conn)


def _has_scheduled_today(task_key):
    """当天是否已自动执行过 (成功或失败都不再重试, 避免 30s tick 反复拉起失败任务)"""
    conn = _get_db()
    try:
        cur = conn.cursor()
        cur.execute("""
            SELECT 1 FROM task_run
            WHERE task_key = %s AND "trigger" = 'scheduled'
              AND started_at::date = CURRENT_DATE
            LIMIT 1
        """, (task_key,))
        return cur.fetchone() is not None
    finally:
        _release_db(conn)


def _running_ids():
    conn = _get_db()
    try:
        cur = conn.cursor()
        cur.execute("SELECT task_key, id FROM task_run WHERE status = 'running' ORDER BY id DESC")
        return [{"task_key": r[0], "id": r[1]} for r in cur.fetchall()]
    finally:
        _release_db(conn)


# ─── 任务执行 ─────────────────────────────────────────────────

def _persist_run(run_id, status, exit_code, output, finished):
    """把运行状态与已采集日志写回 task_run; finished 时同时写入结束时间"""
    conn = None
    try:
        conn = _get_db()
        cur = conn.cursor()
        if finished:
            cur.execute("""
                UPDATE task_run
                SET status = %s, exit_code = %s, output = %s, finished_at = NOW()
                WHERE id = %s
            """, (status, exit_code, output, run_id))
        else:
            cur.execute("""
                UPDATE task_run
                SET status = %s, exit_code = %s, output = %s
                WHERE id = %s
            """, (status, exit_code, output, run_id))
        conn.commit()
    except Exception:
        if conn is not None:
            conn.rollback()
        logger.exception("[admin_tasks] 写回运行结果失败 run_id=%s", run_id)
    finally:
        if conn is not None:
            _release_db(conn)


def _execute_run(task_key, run_id, cmd):
    """后台线程: 执行采集脚本, 运行中按固定间隔回写日志, 结束后回写状态

    日志边跑边入库, 明细页在任务运行期间即可看到进度;
    进程被重启/终止时也能保留中断前已产生的日志。
    """
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=PROJECT_ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            bufsize=1,
        )
    except Exception as e:
        _persist_run(run_id, "failed", -1,
                     "[执行异常] %s: %s" % (type(e).__name__, e), True)
        return

    lines = []
    chars = 0
    truncated = False
    status = "running"
    exit_code = None
    pipe_queue = queue.Queue()

    def _reader(pipe):
        try:
            for line in pipe:
                pipe_queue.put(line)
        except Exception as e:  # 读取异常也要唤醒主循环
            pipe_queue.put("[读取输出异常] %s: %s\n" % (type(e).__name__, e))
        finally:
            pipe_queue.put(None)

    threading.Thread(target=_reader, args=(proc.stdout,), daemon=True,
                     name="task-reader-%s" % run_id).start()

    def _append(line):
        nonlocal chars, truncated
        if chars >= OUTPUT_LIMIT:
            truncated = True
            return
        lines.append(line)
        chars += len(line)
        if chars >= OUTPUT_LIMIT:
            truncated = True

    started = time.monotonic()
    last_flush = started
    while True:
        try:
            line = pipe_queue.get(timeout=0.5)
        except queue.Empty:
            line = ""
        if line is None:
            break
        if line:
            _append(line)

        now = time.monotonic()
        if now - started > RUN_SUBPROCESS_TIMEOUT:
            proc.kill()
            _append("\n[超时] 采集进程超过 %d 秒, 已终止\n" % RUN_SUBPROCESS_TIMEOUT)
            status, exit_code = "failed", -1
            break
        if line and now - last_flush >= OUTPUT_FLUSH_INTERVAL:
            _persist_run(run_id, "running", None, "".join(lines), False)
            last_flush = now

    if status == "running":
        try:
            exit_code = proc.wait(timeout=60)
            status = "success" if exit_code == 0 else "failed"
        except subprocess.TimeoutExpired:
            proc.kill()
            status, exit_code = "failed", -1
            _append("\n[超时] 采集进程未按预期退出, 已强制终止\n")

    output = "".join(lines)
    if truncated:
        output += "\n[输出超过 %d 字符上限, 后续内容已省略]\n" % OUTPUT_LIMIT
    _persist_run(run_id, status, exit_code, output, True)


def _start_run(task_key, trigger, params=None):
    """
    登记并启动一次运行。已有 running 记录时返回 None (调用方决定 409 或跳过)。
    params: daily 手动指定日期字符串, 其余为 None。
    """
    if task_key not in TASK_SCRIPTS:
        return None

    cmd = [sys.executable, TASK_SCRIPTS[task_key]]
    if task_key == "daily" and params:
        cmd += ["--date", params]
    if task_key == "flow_init":
        cmd += ["--init"]
    command_text = subprocess.list2cmdline(cmd)

    with _run_lock:
        conn = _get_db()
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT id, started_at FROM task_run WHERE task_key = %s AND status = 'running' "
                "ORDER BY id DESC LIMIT 1",
                (task_key,),
            )
            row = cur.fetchone()
            if row:
                # 超过子进程超时上限仍未结束, 视为残留记录并放行; 否则拒绝并发执行
                if (datetime.now() - row[1]).total_seconds() > RUN_SUBPROCESS_TIMEOUT + 300:
                    cur.execute("""
                        UPDATE task_run
                        SET status = 'failed', exit_code = -1, finished_at = NOW(),
                            output = COALESCE(output, '') || E'\\n[中断] 运行超时未结束, 已标记为失败'
                        WHERE id = %s
                    """, (row[0],))
                else:
                    conn.rollback()
                    return None
            cur.execute("""
                INSERT INTO task_run (task_key, "trigger", params, command, status, started_at)
                VALUES (%s, %s, %s, %s, 'running', NOW())
                RETURNING id
            """, (task_key, trigger, params, command_text))
            run_id = cur.fetchone()[0]
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            _release_db(conn)

    threading.Thread(
        target=_execute_run,
        args=(task_key, run_id, cmd),
        name="task-run-%s-%s" % (task_key, run_id),
        daemon=True,
    ).start()
    return run_id


# ─── 调度 ─────────────────────────────────────────────────────

def _holder_candidates(today):
    """候选报告期: 当年与前一年的 6/30, 12/31"""
    for year in (today.year, today.year - 1):
        yield date(year, 6, 30)
        yield date(year, 12, 31)


def _holder_due(now, task):
    """holder 是否处于执行窗口内且已到执行时间"""
    window_start = task["window_start"] if task["window_start"] is not None else 1
    window_end = task["window_end"] if task["window_end"] is not None else 60
    for report_date in _holder_candidates(now.date()):
        days_since = (now.date() - report_date).days
        if window_start <= days_since <= window_end:
            return True
    return False


def _tick():
    """定时检查两个任务是否到点"""
    try:
        _ensure_schema_once()
        now = datetime.now()
        for task in _load_tasks():
            if not task["enabled"]:
                continue
            if now.time() < task["run_time"]:
                continue
            if task["task_key"] in ("daily", "valuation", "nt_list", "flow_daily"):
                due = True
            elif task["task_key"] == "holder":
                due = _holder_due(now, task)
            else:
                due = False
            if not due:
                continue
            if _has_scheduled_today(task["task_key"]):
                continue
            run_id = _start_run(task["task_key"], "scheduled", None)
            if run_id:
                logger.info("[admin_tasks] 自动触发 %s, run_id=%s", task["task_key"], run_id)
    except Exception:
        # tick 线程必须存活, 数据库等异常只记录日志
        logger.exception("[admin_tasks] 调度 tick 异常")


def _start_scheduler():
    global _scheduler
    if _scheduler is not None:
        return
    if BackgroundScheduler is None:
        logger.warning("[admin_tasks] 未安装 apscheduler, 自动调度不可用")
        return
    try:
        _scheduler = BackgroundScheduler(daemon=True)
        _scheduler.add_job(
            _tick,
            "interval",
            seconds=30,
            id="admin-task-tick",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            next_run_time=datetime.now() + timedelta(seconds=3),
        )
        _scheduler.start()
        atexit.register(_shutdown_scheduler)
        logger.info("[admin_tasks] 调度器已启动 (30s tick)")
    except Exception:
        logger.exception("[admin_tasks] 调度器启动失败")
        _scheduler = None


def _shutdown_scheduler():
    """进程退出时停止调度器, 避免线程阻塞退出"""
    global _scheduler
    if _scheduler is not None:
        try:
            _scheduler.shutdown(wait=False)
        except Exception:
            pass
        _scheduler = None


# ─── HTTP 工具 ────────────────────────────────────────────────

def _json(payload, status=200):
    resp = jsonify(payload)
    resp.status_code = status
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _serialize_task(task):
    return {
        "task_key": task["task_key"],
        "task_name": task["task_name"],
        "enabled": task["enabled"],
        "run_time": task["run_time"].strftime("%H:%M"),
        "window_start": task["window_start"],
        "window_end": task["window_end"],
    }


def _iso(dt):
    return dt.isoformat() if dt else None


# ─── 路由 ─────────────────────────────────────────────────────

@bp.route("/admin")
def admin_page():
    return send_from_directory(STATIC_DIR, "admin.html")


@bp.route("/api/admin/overview")
def api_overview():
    conn = _get_db()
    try:
        cur = conn.cursor()
        cur.execute("""
            SELECT
                (SELECT MAX(trade_date) FROM etf_daily_price),
                (SELECT MAX(trade_date) FROM etf_daily_share),
                (SELECT MAX(report_date) FROM etf_holder),
                (SELECT MAX(latest_report_date) FROM nt_etf_list)
        """)
        price_date, share_date, holder_report, nt_report = cur.fetchone()
    finally:
        _release_db(conn)

    reports = [d for d in (holder_report, nt_report) if d is not None]
    report_date = max(reports) if reports else None

    return _json({
        "tasks": [_serialize_task(t) for t in _load_tasks()],
        "db_status": {
            "price_date": _iso(price_date),
            "share_date": _iso(share_date),
            "report_date": _iso(report_date),
        },
        "running": _running_ids(),
    })


@bp.route("/api/admin/tasks/<task_key>", methods=["PUT"])
def api_update_task(task_key):
    if task_key not in TASK_SCRIPTS:
        return _json({"error": "未知任务: %s" % task_key}, 404)

    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return _json({"error": "请求体必须是 JSON 对象"}, 400)

    updates = {}

    if "enabled" in body:
        if not isinstance(body["enabled"], bool):
            return _json({"error": "enabled 必须是布尔值"}, 400)
        updates["enabled"] = body["enabled"]

    if "run_time" in body:
        value = body["run_time"]
        if not isinstance(value, str) or not TIME_RE.match(value):
            return _json({"error": "run_time 格式应为 HH:MM"}, 400)
        updates["run_time"] = value

    for field in ("window_start", "window_end"):
        if field in body:
            value = body[field]
            if value is None:
                updates[field] = None
            elif isinstance(value, bool) or not isinstance(value, int):
                return _json({"error": "%s 必须是整数" % field}, 400)
            elif value < 0 or value > 366:
                return _json({"error": "%s 取值范围 0~366" % field}, 400)
            else:
                updates[field] = value

    # 合并现有配置校验窗口区间
    current = {t["task_key"]: t for t in _load_tasks()}.get(task_key)
    if current is None:
        return _json({"error": "任务配置不存在"}, 404)
    ws = updates.get("window_start", current["window_start"])
    we = updates.get("window_end", current["window_end"])
    if ws is not None and we is not None and ws > we:
        return _json({"error": "window_start 不能大于 window_end"}, 400)

    if updates:
        set_clause = ", ".join("%s = %%s" % key for key in updates)
        params = list(updates.values()) + [task_key]
        conn = _get_db()
        try:
            cur = conn.cursor()
            cur.execute(
                "UPDATE task_config SET %s, updated_at = NOW() WHERE task_key = %%s" % set_clause,
                params,
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            _release_db(conn)

    updated = {t["task_key"]: t for t in _load_tasks()}.get(task_key)
    return _json(_serialize_task(updated))


@bp.route("/api/admin/tasks/<task_key>/run", methods=["POST"])
def api_run_task(task_key):
    if task_key not in TASK_SCRIPTS:
        return _json({"error": "未知任务: %s" % task_key}, 404)

    body = request.get_json(silent=True)
    if body is None:
        body = {}
    if not isinstance(body, dict):
        return _json({"error": "请求体必须是 JSON 对象"}, 400)

    date_str = None
    if task_key == "daily":
        raw = body.get("date")
        if raw is not None and raw != "":
            if not isinstance(raw, str) or not DATE_RE.match(raw):
                return _json({"error": "date 需为 8 位数字 (YYYYMMDD)"}, 400)
            try:
                datetime.strptime(raw, "%Y%m%d")
            except ValueError:
                return _json({"error": "date 不是合法日期"}, 400)
            date_str = raw

    run_id = _start_run(task_key, "manual", date_str)
    if run_id is None:
        return _json({"error": "该任务正在运行中, 请稍后再试"}, 409)
    return _json({"run_id": run_id}, 202)


@bp.route("/api/admin/runs")
def api_runs():
    raw_limit = request.args.get("limit", "20")
    try:
        limit = int(raw_limit)
    except (TypeError, ValueError):
        return _json({"error": "limit 必须是整数"}, 400)
    if limit < 1 or limit > 100:
        return _json({"error": "limit 取值范围 1~100"}, 400)

    conn = _get_db()
    try:
        cur = conn.cursor()
        cur.execute("""
            SELECT id, task_key, "trigger", params, command, status, exit_code,
                   output, started_at, finished_at
            FROM task_run ORDER BY id DESC LIMIT %s
        """, (limit,))
        rows = cur.fetchall()
    finally:
        _release_db(conn)

    runs = []
    for r in rows:
        started_at, finished_at = r[8], r[9]
        duration = None
        if started_at and finished_at:
            duration = int((finished_at - started_at).total_seconds())
        runs.append({
            "id": r[0],
            "task_key": r[1],
            "trigger": r[2],
            "params": r[3],
            "command": r[4],
            "status": r[5],
            "exit_code": r[6],
            "output": (r[7] or "")[:RUN_OUTPUT_LIMIT],
            "started_at": _iso(started_at),
            "finished_at": _iso(finished_at),
            "duration": duration,
        })
    return _json({"runs": runs})


@bp.route("/api/admin/runs/<int:run_id>")
def api_run_detail(run_id):
    conn = _get_db()
    try:
        cur = conn.cursor()
        cur.execute("""
            SELECT id, task_key, "trigger", params, command, status, exit_code,
                   output, started_at, finished_at
            FROM task_run WHERE id = %s
        """, (run_id,))
        r = cur.fetchone()
    finally:
        _release_db(conn)

    if not r:
        return _json({"error": "运行记录不存在"}, 404)

    started_at, finished_at = r[8], r[9]
    duration = int((finished_at - started_at).total_seconds()) if started_at and finished_at else None
    output = r[7] or ""
    return _json({
        "id": r[0],
        "task_key": r[1],
        "trigger": r[2],
        "params": r[3],
        "command": r[4],
        "status": r[5],
        "exit_code": r[6],
        "output": output,
        "output_lines": len(output.splitlines()),
        "output_chars": len(output),
        "truncated": len(output) >= OUTPUT_LIMIT,
        "started_at": _iso(started_at),
        "finished_at": _iso(finished_at),
        "duration": duration,
    })


@bp.after_request
def _no_store(resp):
    resp.headers["Cache-Control"] = "no-store"
    return resp


# ─── 注册 ─────────────────────────────────────────────────────

def register_admin(app, get_db, release_db):
    """由 app.py 调用, 注册管理页路由并启动调度器"""
    global _get_db, _release_db, _registered
    _get_db = get_db
    _release_db = release_db

    if not _registered:
        app.register_blueprint(bp)
        _registered = True

    _ensure_schema_once()
    _recover_interrupted_runs()
    _start_scheduler()
