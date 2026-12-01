# !/usr/bin/env python3
# -*- coding: utf-8 -*-

import sqlite3

DB_PATH = "cnipa_2026.db"

with sqlite3.connect(DB_PATH) as conn:
    # 1. 先打印一下将被复活的任务
    rows = conn.execute(
        "SELECT query_date, patent_type, app_no FROM crawl_tasks WHERE status = 'dead'"
    ).fetchall()
    print(f"找到 {len(rows)} 条 dead 任务：", rows)

    if rows:
        # 2. 将对应公告日重置为 partial
        conn.execute("""
            UPDATE crawl_dates
            SET status = 'partial'
            WHERE query_date IN (
                SELECT DISTINCT query_date FROM crawl_tasks WHERE status = 'dead'
            )
        """)
        # 3. 将 dead 任务重置为 pending 并清零重试次数
        conn.execute("""
            UPDATE crawl_tasks
            SET status = 'pending', retry_count = 0, last_error = ''
            WHERE status = 'dead'
        """)
        print("重置完成，现在可以重新运行 crawl_cnipa_v2.py 补采了。")
