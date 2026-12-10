"""
ETF 国家队量化看板 — 指数历史估值采集脚本

数据源:
    PE-TTM  中证指数官网 index-perf 接口 (全量 CSI/SSE 指数, 回溯至 2016 年)
    PB      蛋卷基金 index_eva 接口 (仅覆盖部分宽基指数)

用法:
    python valuation_collector.py            # 增量: 最近 30 个自然日
    python valuation_collector.py --init     # 回填: 2016-01-01 至今
    python valuation_collector.py --date 20261210   # 指定结束日期
"""
import os
import sys
import time
import json
import argparse
import subprocess
from datetime import date, datetime, timedelta

import requests
import psycopg2

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from config import DB_CONFIG, ETF_INDEX_MAP

CSINDEX_URL = "https://www.csindex.com.cn/csindex-home/perf/index-perf"
DANJUAN_DETAIL = "https://danjuanfunds.com/djapi/index_eva/detail/{secid}"
DANJUAN_PB_HISTORY = "https://danjuanfunds.com/djapi/index_eva/pb_history/{secid}?day=all"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": "https://www.csindex.com.cn/",
}
# 蛋卷覆盖的指数 (其余指数 PB 留空)
DANJUAN_INDEXES = {"000300", "000905", "000852", "000688", "000016", "000010",
                   "399989", "399967", "399986", "399006"}

REQUEST_TIMEOUT = 30
MAX_RETRIES = 3
RETRY_DELAY = 5
REQUEST_DELAY = 1.5

INIT_START = date(2016, 1, 1)


def get_db_conn():
    return psycopg2.connect(**DB_CONFIG)


def ensure_table(conn):
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS index_valuation (
            index_code    VARCHAR(10) NOT NULL,
            trade_date    DATE NOT NULL,
            pe            NUMERIC(12, 4),
            pb            NUMERIC(12, 4),
            source        VARCHAR(20),
            updated_at    TIMESTAMP DEFAULT NOW(),
            PRIMARY KEY (index_code, trade_date)
        )
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_index_valuation_code_date
        ON index_valuation (index_code, trade_date DESC)
    """)
    conn.commit()


def _get_json(url, params=None):
    """requests 优先, 失败时用 curl 兜底"""
    last_err = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = requests.get(url, params=params, headers=HEADERS, timeout=REQUEST_TIMEOUT, verify=False)
            resp.raise_for_status()
            return resp.json()
        except Exception as exc:
            last_err = exc
            try:
                cmd = ["curl", "-s", "--max-time", str(REQUEST_TIMEOUT), "-H", f"User-Agent: {HEADERS['User-Agent']}",
                       "-H", f"Referer: {HEADERS['Referer']}", url]
                if params:
                    cmd[-1] = url + "?" + "&".join(f"{k}={v}" for k, v in params.items())
                out = subprocess.run(cmd, capture_output=True, text=True, timeout=REQUEST_TIMEOUT + 10)
                if out.returncode == 0 and out.stdout.strip():
                    return json.loads(out.stdout)
            except Exception:
                pass
            if attempt < MAX_RETRIES:
                time.sleep(RETRY_DELAY)
    raise RuntimeError(f"请求失败 {url}: {last_err}")


def fetch_csindex_pe(index_code, start_date, end_date):
    """返回 [(date, pe), ...]"""
    payload = _get_json(CSINDEX_URL, {
        "indexCode": index_code,
        "startDate": start_date.strftime("%Y%m%d"),
        "endDate": end_date.strftime("%Y%m%d"),
    })
    rows = payload.get("data") or []
    result = []
    for item in rows:
        trade_date = item.get("tradeDate")
        pe = item.get("peg")
        if not trade_date or pe in (None, ""):
            continue
        try:
            result.append((datetime.strptime(str(trade_date), "%Y%m%d").date(), float(pe)))
        except (TypeError, ValueError):
            continue
    return result


def _danjuan_secid(index_code):
    return ("SZ" if index_code.startswith("39") else "SH") + index_code


def fetch_danjuan_pb(index_code):
    """返回 [(date, pb), ...], 蛋卷 PB 为周频"""
    payload = _get_json(DANJUAN_PB_HISTORY.format(secid=_danjuan_secid(index_code)))
    rows = ((payload.get("data") or {}).get("index_eva_pb_growths") or [])
    result = []
    for item in rows:
        ts, pb = item.get("ts"), item.get("pb")
        if not ts or pb is None:
            continue
        result.append((datetime.fromtimestamp(ts / 1000).date(), float(pb)))
    return result


def upsert_rows(conn, index_code, rows, source):
    if not rows:
        return 0
    cur = conn.cursor()
    values = [(index_code, d, pe, pb, source) for d, pe, pb in rows]
    from psycopg2.extras import execute_values
    execute_values(cur, """
        INSERT INTO index_valuation (index_code, trade_date, pe, pb, source)
        VALUES %s
        ON CONFLICT (index_code, trade_date) DO UPDATE SET
            pe = COALESCE(EXCLUDED.pe, index_valuation.pe),
            pb = COALESCE(EXCLUDED.pb, index_valuation.pb),
            source = EXCLUDED.source,
            updated_at = NOW()
    """, values, page_size=500)
    conn.commit()
    return len(values)


def collect(start_date, end_date, only=None):
    conn = get_db_conn()
    ensure_table(conn)
    index_codes = sorted({code for code, _ in ETF_INDEX_MAP.values() if code})
    if only:
        index_codes = [c for c in index_codes if c == only]

    total, failed = 0, []
    for idx, code in enumerate(index_codes, 1):
        try:
            pe_rows = fetch_csindex_pe(code, start_date, end_date)
            merged = {d: [p, None] for d, p in pe_rows}
            if code in DANJUAN_INDEXES:
                try:
                    for d, pb in fetch_danjuan_pb(code):
                        merged.setdefault(d, [None, None])[1] = pb
                except Exception as exc:
                    print(f"[WARN] {code} PB 获取失败: {exc}")
                time.sleep(REQUEST_DELAY)
            rows = [(d, v[0], v[1]) for d, v in merged.items()]
            n = upsert_rows(conn, code, rows, "csindex" if code not in DANJUAN_INDEXES else "csindex+danjuan")
            total += n
            print(f"[{idx}/{len(index_codes)}] {code}: PE {len(pe_rows)} 条, 入库 {n} 条")
        except Exception as exc:
            failed.append(code)
            print(f"[{idx}/{len(index_codes)}] {code}: 失败 {exc}")
        time.sleep(REQUEST_DELAY)

    print(f"完成: 入库 {total} 条, 失败 {len(failed)} 个指数 {failed or ''}")
    conn.close()
    return 1 if failed else 0


def main():
    parser = argparse.ArgumentParser(description="指数历史估值采集")
    parser.add_argument("--init", action="store_true", help="回填 2016 年至今")
    parser.add_argument("--date", help="结束日期 YYYYMMDD, 默认今天")
    parser.add_argument("--only", help="只采集指定指数代码")
    args = parser.parse_args()

    end_date = datetime.strptime(args.date, "%Y%m%d").date() if args.date else date.today()
    start_date = INIT_START if args.init else end_date - timedelta(days=30)
    print(f"估值采集区间: {start_date} ~ {end_date}")
    return collect(start_date, end_date, args.only)


if __name__ == "__main__":
    sys.exit(main())
