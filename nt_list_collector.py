"""
ETF 国家队量化看板 — 国家队 ETF 名单更新脚本

全市场扫描 ETF 的十大持有人, 按关键词重新识别国家队持仓, 并同步:
- etf_holder   最新两期持有人明细 (仅命中的 ETF)
- nt_etf_list  国家队 ETF 名单 (新增 / 更新 / 移除)
- etf_info     国家队持有标记 is_nt_held

用法:
    python nt_list_collector.py
"""
import os, sys, time, random
from concurrent.futures import ThreadPoolExecutor, as_completed

import psycopg2

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from config import DB_CONFIG
from holder_collector import (
    fetch_sina_report_dates,
    fetch_sina_holders_by_date,
    collect_holders,
)

SCAN_WORKERS = 8  # 并发扫描数, 过高易被新浪限流


def get_db_conn():
    return psycopg2.connect(**DB_CONFIG)


def scan_one(row):
    """扫描单只 ETF 最新报告期持有人; 返回 (code, holders, ok)"""
    code = row[0]
    try:
        report_dates = fetch_sina_report_dates(code)
        if not report_dates:
            return code, [], False
        time.sleep(random.uniform(0.1, 0.3))
        holders = fetch_sina_holders_by_date(code, report_dates[0])
        return code, holders, bool(holders)
    except Exception:
        return code, [], False


def main():
    print("[名单更新] 全市场扫描国家队 ETF 持有人")
    conn = get_db_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT ts_code, name FROM etf_info ORDER BY ts_code")
        universe = cur.fetchall()
        if not universe:
            print("[错误] etf_info 为空, 请先运行 init_data.py")
            return

        cur.execute("SELECT DISTINCT ts_code FROM nt_etf_list")
        old_codes = {r[0] for r in cur.fetchall()}
        print(f"  扫描范围 {len(universe)} 只 ETF, 现有名单 {len(old_codes)} 只")

        found = set()
        unknown = set()  # 接口无数据/失败, 不参与移除判断
        with ThreadPoolExecutor(max_workers=SCAN_WORKERS) as executor:
            futures = [executor.submit(scan_one, r) for r in universe]
            for i, fut in enumerate(as_completed(futures), 1):
                code, holders, ok = fut.result()
                if not ok:
                    unknown.add(code)
                elif any(h["is_nt"] for h in holders):
                    found.add(code)
                if i % 100 == 0:
                    print(f"  已扫描 {i}/{len(universe)}, 命中 {len(found)} 只")

        # 命中的 ETF 补齐最新两期持有人明细并更新 nt_etf_list
        if found:
            collect_holders(conn, sorted(found))

        # 移除扫描成功且已无国家队持有的 ETF
        removed = sorted(old_codes - found - unknown)
        cur = conn.cursor()
        if removed:
            cur.execute("DELETE FROM nt_etf_list WHERE ts_code = ANY(%s)", (removed,))

        if found:
            cur.execute(
                "UPDATE etf_info SET is_nt_held = TRUE, updated_at = NOW() WHERE ts_code = ANY(%s)",
                (sorted(found),),
            )
        if removed:
            cur.execute(
                "UPDATE etf_info SET is_nt_held = FALSE, updated_at = NOW() WHERE ts_code = ANY(%s)",
                (removed,),
            )
        conn.commit()

        added = sorted(found - old_codes)
        print(f"[名单更新] 完成: 命中 {len(found)} 只, 新增 {len(added)} 只, 移除 {len(removed)} 只, 接口无数据 {len(unknown)} 只")
        if added:
            print("  新增: " + ", ".join(added))
        if removed:
            print("  移除: " + ", ".join(removed))
    finally:
        conn.close()


if __name__ == "__main__":
    main()
