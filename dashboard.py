import os
import sys
import sqlite3
import subprocess
import pandas as pd
import streamlit as st

# ================= 配置区 =================
DB_PATH = "cnipa_2026.db"
LOG_PATH = "crawl_cnipa.log"
CRAWLER_SCRIPT = "crawl_cnipa_v2.py"

st.set_page_config(page_title="专利转移爬虫控制台", page_icon="🕷️", layout="wide")


# ================= 工具函数 =================
def is_crawler_running():
    proc = st.session_state.get("crawler_proc")
    return proc is not None and proc.poll() is None


def query_db(sql):
    if not os.path.exists(DB_PATH):
        return pd.DataFrame()
    with sqlite3.connect(DB_PATH, timeout=5) as conn:
        return pd.read_sql_query(sql, conn)


def reset_dead_tasks():
    with sqlite3.connect(DB_PATH, timeout=5) as conn:
        conn.execute("""
            UPDATE crawl_dates
            SET status = 'partial'
            WHERE query_date IN (
                SELECT DISTINCT query_date FROM crawl_tasks WHERE status = 'dead'
            )
        """)
        cur = conn.execute("""
            UPDATE crawl_tasks
            SET status = 'pending', retry_count = 0, last_error = ''
            WHERE status = 'dead'
        """)
        conn.commit()
        return cur.rowcount


def read_tail_log(lines=60):
    if not os.path.exists(LOG_PATH):
        return "暂无日志文件（运行爬虫后自动生成）"
    with open(LOG_PATH, "r", encoding="utf-8", errors="ignore") as f:
        return "".join(f.readlines()[-lines:])


# ================= 页面顶部：标题与控制栏 =================
st.title("🕷️ 国知局专利转移数据采集控制台 (V2.2)")

running = is_crawler_running()
status_text = "🟢 运行中" if running else "⚪ 已停止"
st.caption(f"当前引擎状态：{status_text} ｜ 数据库：`{DB_PATH}` ｜ 脚本：`{CRAWLER_SCRIPT}`")

col1, col2, col3, col4 = st.columns([1, 1, 1.2, 1])

with col1:
    if st.button("▶️ 启动爬虫", type="primary", disabled=running, use_container_width=True):
        # 用当前 Python 解释器启动独立子进程，避免卡死界面
        st.session_state["crawler_proc"] = subprocess.Popen([sys.executable, CRAWLER_SCRIPT])
        st.rerun()

with col2:
    if st.button("⏹️ 停止爬虫", disabled=not running, use_container_width=True):
        proc = st.session_state.get("crawler_proc")
        if proc:
            proc.terminate()
            st.session_state["crawler_proc"] = None
        st.rerun()

with col3:
    if st.button("♻️ 重置 Dead 任务", disabled=running, use_container_width=True):
        count = reset_dead_tasks()
        st.toast(f"已复活 {count} 条 dead 任务，请点击启动爬虫补采！")
        st.rerun()

with col4:
    if st.button("🔄 刷新看板与日志", use_container_width=True):
        st.rerun()

st.divider()

# ================= 中间区域：核心指标卡 =================
if not os.path.exists(DB_PATH):
    st.warning(f"未找到数据库文件 `{DB_PATH}`，请先点击【启动爬虫】初始化。")
else:
    raw_df = query_db("SELECT COUNT(*) AS cnt FROM raw_details WHERE TRIM(IFNULL(raw_text, '')) != ''")
    dates_df = query_db("SELECT query_date, status, updated_at FROM crawl_dates ORDER BY query_date DESC")
    tasks_df = query_db("SELECT status, COUNT(*) AS cnt FROM crawl_tasks GROUP BY status")

    total_raw = int(raw_df["cnt"].iloc[0]) if not raw_df.empty else 0
    done_days = int((dates_df["status"] == "done").sum()) if not dates_df.empty else 0
    partial_days = int((dates_df["status"] == "partial").sum()) if not dates_df.empty else 0
    task_map = dict(zip(tasks_df["status"], tasks_df["cnt"])) if not tasks_df.empty else {}

    m1, m2, m3, m4 = st.columns(4)
    m1.metric("已入库有效正文", f"{total_raw} 条")
    m2.metric("已完成公告日", f"{done_days} 天")
    m3.metric("进行中/待补采日期", f"{partial_days} 天")
    m4.metric("Dead 死任务", f"{task_map.get('dead', 0)} 条")

    # ================= 标签页：日志 / 日期进度 / 异常任务 =================
    tab1, tab2, tab3 = st.tabs(["📜 实时运行日志", "📅 公告日进度表", "⚠️ 未完成/异常任务"])

    with tab1:
        st.code(read_tail_log(60), language="log")

    with tab2:
        st.dataframe(dates_df, use_container_width=True, hide_index=True)

    with tab3:
        abnormal_df = query_db("""
            SELECT query_date, patent_type, app_no, status, retry_count, last_error, updated_at
            FROM crawl_tasks
            WHERE status != 'done'
            ORDER BY updated_at DESC
        """)
        if abnormal_df.empty:
            st.success("当前没有任何未完成或异常任务！")
        else:
            st.dataframe(abnormal_df, use_container_width=True, hide_index=True)
