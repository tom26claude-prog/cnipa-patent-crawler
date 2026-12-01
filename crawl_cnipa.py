import os
import re
import time
import random
import sqlite3
import logging
from logging.handlers import RotatingFileHandler
from datetime import date, datetime, timedelta
from DrissionPage import ChromiumPage, ChromiumOptions

# ================= 基础配置 =================
SEARCH_URL = "http://epub.cnipa.gov.cn/"
DB_PATH = "cnipa_2026.db"
LOG_PATH = "crawl_cnipa.log"
KEYWORD = "天津"
TRANSACTION_TYPE = "专利申请权、专利权的转移"
PATENT_TABS = ["发明专利", "实用新型", "外观设计"]


# 首次测试建议只跑单日（例如 ["2026.04.03"]）；确认正常后改为 None 按季度自动生成
TEST_DATES = None
YEAR = 2026
QUARTER = 3  # 必须为 1, 2, 3, 4（Q1: 01~03, Q2: 04~06, Q3: 07~09, Q4: 10~12）
ONLY_TUE_FRI = True  # True=仅扫周二/周五常规公告日；False=扫该季度全量自然日
RESTART_BROWSER_EVERY = 10  # 每跑完 10 个公告日重启一次浏览器，防长时间运行内存上涨

# 自动冷却与重试配置
COOLDOWN_MINUTES = 30       # 触发白页/502 封锁后的休眠分钟数
MAX_COOLDOWN_RETRIES = 12   # 最大冷却重启次数（12 * 30 分钟 = 6 小时）
ABNORMAL_THRESHOLD = 3      # 连续多少条详情页异常/白页时判定为 IP 受限
MAX_TASK_RETRIES = 5        # 单条任务失败上限；达到后转 dead，不阻塞日期完成，供事后人工核查


class IpBlockedError(Exception):
    """风控/网络异常（白页、502 等）：触发外层关闭浏览器并冷却重试。"""
    pass


class CrawlDataError(Exception):
    """页面结构/表单校验异常：冷却无意义，立即退出等待人工排查 debug_html。"""
    pass


# ================= 日志初始化 =================
def setup_logger():
    log = logging.getLogger("cnipa_crawler")
    log.setLevel(logging.INFO)
    if not log.handlers:
        fmt = logging.Formatter(
            "%(asctime)s [%(levelname)s] %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
        console_handler = logging.StreamHandler()
        console_handler.setFormatter(fmt)

        file_handler = RotatingFileHandler(
            LOG_PATH, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"
        )
        file_handler.setFormatter(fmt)

        log.addHandler(console_handler)
        log.addHandler(file_handler)
    return log


logger = setup_logger()


# ================= 数据库初始化与无损升级 =================
def init_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA journal_mode=WAL;")
    cur = conn.cursor()

    # 1. 原表保留：日期进度表（状态：partial / done / done_with_dead）
    cur.execute("""
        CREATE TABLE IF NOT EXISTS crawl_dates (
            query_date TEXT PRIMARY KEY,
            status TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # 2. 原表保留：原始详情表（完全兼容 V1.0，不做删改）
    cur.execute("""
        CREATE TABLE IF NOT EXISTS raw_details (
            app_no TEXT PRIMARY KEY,
            patent_type TEXT,
            first_query_date TEXT,
            raw_text TEXT,
            crawled_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # 3. 专利级任务明细表（状态：pending / done / failed / dead）
    cur.execute("""
        CREATE TABLE IF NOT EXISTS crawl_tasks (
            query_date TEXT NOT NULL,
            patent_type TEXT NOT NULL,
            app_no TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            retry_count INTEGER NOT NULL DEFAULT 0,
            last_error TEXT DEFAULT '',
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (query_date, patent_type, app_no)
        )
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_tasks_date_status
        ON crawl_tasks (query_date, status)
    """)

    # 4. 公告日各标签页列表扫描进度表
    cur.execute("""
        CREATE TABLE IF NOT EXISTS crawl_tab_progress (
            query_date TEXT NOT NULL,
            patent_type TEXT NOT NULL,
            scan_done INTEGER NOT NULL DEFAULT 0,
            note TEXT DEFAULT '',
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (query_date, patent_type)
        )
    """)

    # 5. 无损迁移：将原 raw_details 中已有的有效记录同步补录到 crawl_tasks
    cur.execute("""
        INSERT OR IGNORE INTO crawl_tasks (query_date, patent_type, app_no, status, retry_count, last_error)
        SELECT COALESCE(first_query_date, ''), COALESCE(patent_type, ''), app_no, 'done', 0, ''
        FROM raw_details
        WHERE raw_text IS NOT NULL AND TRIM(raw_text) != ''
    """)

    # 6. 升级迁移：将历史遗留的超限 failed 任务转为 dead，避免旧库阻塞
    cur.execute(
        """
        UPDATE crawl_tasks
        SET status = 'dead', updated_at = CURRENT_TIMESTAMP
        WHERE status = 'failed' AND retry_count >= ?
        """,
        (MAX_TASK_RETRIES,),
    )

    conn.commit()
    return conn


def get_quarter_range(year, quarter):
    quarter_map = {
        1: (date(year, 1, 1), date(year, 3, 31)),
        2: (date(year, 4, 1), date(year, 6, 30)),
        3: (date(year, 7, 1), date(year, 9, 30)),
        4: (date(year, 10, 1), date(year, 12, 31)),
    }
    if quarter not in quarter_map:
        raise ValueError(f"QUARTER 必须为 1~4，当前配置为: {quarter}")
    start_d, end_d = quarter_map[quarter]
    today = date.today()
    if end_d > today:
        end_d = today
    return start_d, end_d


def get_target_dates(conn):
    if TEST_DATES:
        return TEST_DATES
    finished_dates = {
        row[0]
        for row in conn.execute(
            "SELECT query_date FROM crawl_dates WHERE status IN ('done', 'done_with_dead')"
        )
    }
    start_d, end_d = get_quarter_range(YEAR, QUARTER)
    dates = []
    curr = start_d
    while curr <= end_d:
        if (not ONLY_TUE_FRI) or (curr.weekday() in (1, 4)):  # 1=周二, 4=周五
            d_str = curr.strftime("%Y.%m.%d")
            if d_str not in finished_dates:
                dates.append(d_str)
        curr += timedelta(days=1)
    return dates


def get_crawled_apps(conn):
    """读取原数据库中已成功抓取（正文非空）的申请号"""
    return {
        row[0]
        for row in conn.execute(
            "SELECT app_no FROM raw_details WHERE raw_text IS NOT NULL AND TRIM(raw_text) != ''"
        )
    }


def ensure_task_pending(conn, query_date, patent_type, app_no):
    conn.execute(
        """
        INSERT OR IGNORE INTO crawl_tasks (query_date, patent_type, app_no, status, retry_count, last_error)
        VALUES (?, ?, ?, 'pending', 0, '')
        """,
        (query_date, patent_type, app_no),
    )
    conn.commit()


def mark_task_done_from_history(conn, query_date, patent_type, app_no):
    """历史库已存在该申请号，直接将当前任务标为 done，不访问详情页"""
    conn.execute(
        """
        INSERT INTO crawl_tasks (query_date, patent_type, app_no, status, retry_count, last_error, updated_at)
        VALUES (?, ?, ?, 'done', 0, '', CURRENT_TIMESTAMP)
        ON CONFLICT(query_date, patent_type, app_no) DO UPDATE SET
            status = 'done',
            last_error = '',
            updated_at = CURRENT_TIMESTAMP
        """,
        (query_date, patent_type, app_no),
    )
    conn.commit()


def save_detail_and_complete_task(conn, query_date, patent_type, app_no, raw_text):
    """原子事务：原始正文入库 raw_details，并立即更新 crawl_tasks 状态为 done"""
    with conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO raw_details (app_no, patent_type, first_query_date, raw_text)
            VALUES (?, ?, ?, ?)
            """,
            (app_no, patent_type, query_date, raw_text),
        )
        conn.execute(
            """
            INSERT INTO crawl_tasks (query_date, patent_type, app_no, status, retry_count, last_error, updated_at)
            VALUES (?, ?, ?, 'done', 0, '', CURRENT_TIMESTAMP)
            ON CONFLICT(query_date, patent_type, app_no) DO UPDATE SET
                status = 'done',
                last_error = '',
                updated_at = CURRENT_TIMESTAMP
            """,
            (query_date, patent_type, app_no),
        )


def mark_task_failed(conn, query_date, patent_type, app_no, error_msg):
    """
    记录失败任务并累加 retry_count；达到 MAX_TASK_RETRIES 自动转为 dead。
    返回更新后的任务状态（'failed' / 'dead' / 'done'）。
    """
    err_short = str(error_msg)[:300]
    with conn:
        conn.execute(
            """
            INSERT INTO crawl_tasks (query_date, patent_type, app_no, status, retry_count, last_error, updated_at)
            VALUES (?, ?, ?, 'failed', 1, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(query_date, patent_type, app_no) DO UPDATE SET
                status = CASE WHEN status = 'done' THEN 'done' ELSE 'failed' END,
                retry_count = CASE WHEN status = 'done' THEN retry_count ELSE retry_count + 1 END,
                last_error = CASE WHEN status = 'done' THEN last_error ELSE excluded.last_error END,
                updated_at = CURRENT_TIMESTAMP
            """,
            (query_date, patent_type, app_no, err_short),
        )
        conn.execute(
            """
            UPDATE crawl_tasks
            SET status = 'dead', updated_at = CURRENT_TIMESTAMP
            WHERE query_date = ? AND patent_type = ? AND app_no = ?
              AND status = 'failed' AND retry_count >= ?
            """,
            (query_date, patent_type, app_no, MAX_TASK_RETRIES),
        )
    row = conn.execute(
        "SELECT status FROM crawl_tasks WHERE query_date=? AND patent_type=? AND app_no=?",
        (query_date, patent_type, app_no),
    ).fetchone()
    return row[0] if row else "failed"


def get_task_status_and_retries(conn, query_date, patent_type, app_no):
    row = conn.execute(
        "SELECT status, retry_count FROM crawl_tasks WHERE query_date=? AND patent_type=? AND app_no=?",
        (query_date, patent_type, app_no),
    ).fetchone()
    return (row[0], row[1]) if row else ("pending", 0)


def is_tab_scan_done(conn, query_date, patent_type):
    row = conn.execute(
        "SELECT scan_done FROM crawl_tab_progress WHERE query_date=? AND patent_type=?",
        (query_date, patent_type),
    ).fetchone()
    return bool(row and row[0] == 1)


def mark_tab_scan_done(conn, query_date, patent_type, note="ok"):
    conn.execute(
        """
        INSERT INTO crawl_tab_progress (query_date, patent_type, scan_done, note, updated_at)
        VALUES (?, ?, 1, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(query_date, patent_type) DO UPDATE SET
            scan_done = 1,
            note = excluded.note,
            updated_at = CURRENT_TIMESTAMP
        """,
        (query_date, patent_type, note),
    )
    conn.commit()


def get_unfinished_apps_in_tab(conn, query_date, patent_type, only_retryable=True):
    """获取当前标签页下尚未收敛（非 done 且非 dead）的申请号集合"""
    if only_retryable:
        rows = conn.execute(
            """
            SELECT app_no FROM crawl_tasks
            WHERE query_date=? AND patent_type=?
              AND status NOT IN ('done', 'dead')
              AND retry_count < ?
            """,
            (query_date, patent_type, MAX_TASK_RETRIES),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT app_no FROM crawl_tasks
            WHERE query_date=? AND patent_type=?
              AND status NOT IN ('done', 'dead')
            """,
            (query_date, patent_type),
        ).fetchall()
    return {r[0] for r in rows}


def mark_date_partial(conn, query_date):
    """标记公告日为 partial；若原状态为已完成但重进核验未通过，打印警告并强制回退为 partial"""
    row = conn.execute(
        "SELECT status FROM crawl_dates WHERE query_date=?",
        (query_date,),
    ).fetchone()
    if row and row[0] in ("done", "done_with_dead"):
        logger.warning(f"公告日 {query_date} 原状态为 {row[0]}，但核验未通过，强制重置为 partial")
    conn.execute(
        """
        INSERT INTO crawl_dates (query_date, status, updated_at)
        VALUES (?, 'partial', CURRENT_TIMESTAMP)
        ON CONFLICT(query_date) DO UPDATE SET
            status = 'partial',
            updated_at = CURRENT_TIMESTAMP
        """,
        (query_date,),
    )
    conn.commit()


def verify_and_mark_date_done(conn, query_date, quiet_if_not_ready=False):
    """
    三重核验：
    1. 三个专利类型标签页全部完成扫描（scan_done=1）
    2. crawl_tasks 中该日期不存在任何 pending / failed 任务（status NOT IN ('done', 'dead') 为 0）
    3. crawl_tasks 中该日期所有 done 任务均在 raw_details 中存在非空正文
    全部通过后：
    - 若 dead 任务为 0 -> 标记 crawl_dates 为 done
    - 若存在 dead 任务 -> 标记 crawl_dates 为 done_with_dead（不阻塞后续日程，方便事后排查）
    """
    done_tabs = {
        row[0]
        for row in conn.execute(
            "SELECT patent_type FROM crawl_tab_progress WHERE query_date=? AND scan_done=1",
            (query_date,),
        )
    }
    missing_tabs = [t for t in PATENT_TABS if t not in done_tabs]

    unfinished_cnt = conn.execute(
        "SELECT COUNT(*) FROM crawl_tasks WHERE query_date=? AND status NOT IN ('done', 'dead')",
        (query_date,),
    ).fetchone()[0]

    dead_cnt = conn.execute(
        "SELECT COUNT(*) FROM crawl_tasks WHERE query_date=? AND status='dead'",
        (query_date,),
    ).fetchone()[0]

    orphan_done_cnt = conn.execute(
        """
        SELECT COUNT(*)
        FROM crawl_tasks t
        LEFT JOIN raw_details r ON t.app_no = r.app_no
        WHERE t.query_date = ?
          AND t.status = 'done'
          AND (r.app_no IS NULL OR r.raw_text IS NULL OR TRIM(r.raw_text) = '')
        """,
        (query_date,),
    ).fetchone()[0]

    total_tasks = conn.execute(
        "SELECT COUNT(*) FROM crawl_tasks WHERE query_date=?",
        (query_date,),
    ).fetchone()[0]

    if not missing_tabs and unfinished_cnt == 0 and orphan_done_cnt == 0:
        final_status = "done" if dead_cnt == 0 else "done_with_dead"
        conn.execute(
            """
            INSERT INTO crawl_dates (query_date, status, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(query_date) DO UPDATE SET
                status = excluded.status,
                updated_at = CURRENT_TIMESTAMP
            """,
            (query_date, final_status),
        )
        conn.commit()
        if dead_cnt == 0:
            logger.info(
                f"========== [核验通过] 公告日 {query_date} 全部完成（共 {total_tasks} 条，0 条缺失），标记 done =========="
            )
        else:
            logger.warning(
                f"========== [核验收敛] 公告日 {query_date} 存在 {dead_cnt} 条超限 dead 任务（共 {total_tasks} 条），"
                f"标记 done_with_dead（请事后核查 crawl_tasks） =========="
            )
        return True

    if not quiet_if_not_ready:
        mark_date_partial(conn, query_date)
        logger.warning(
            f"========== [核验未通过] 公告日 {query_date} 暂标为 partial："
            f"未扫完标签={missing_tabs} | 未完成任务={unfinished_cnt} | dead={dead_cnt} | 缺正文异常={orphan_done_cnt} =========="
        )
    return False


def print_db_summary(conn):
    raw_cnt = conn.execute(
        "SELECT COUNT(*) FROM raw_details WHERE raw_text IS NOT NULL AND TRIM(raw_text) != ''"
    ).fetchone()[0]
    done_dates = conn.execute(
        "SELECT COUNT(*) FROM crawl_dates WHERE status='done'"
    ).fetchone()[0]
    dead_dates = conn.execute(
        "SELECT COUNT(*) FROM crawl_dates WHERE status='done_with_dead'"
    ).fetchone()[0]
    partial_dates = conn.execute(
        "SELECT COUNT(*) FROM crawl_dates WHERE status='partial'"
    ).fetchone()[0]
    failed_tasks = conn.execute(
        "SELECT COUNT(*) FROM crawl_tasks WHERE status='failed'"
    ).fetchone()[0]
    dead_tasks = conn.execute(
        "SELECT COUNT(*) FROM crawl_tasks WHERE status='dead'"
    ).fetchone()[0]
    pending_tasks = conn.execute(
        "SELECT COUNT(*) FROM crawl_tasks WHERE status='pending'"
    ).fetchone()[0]
    logger.info(
        f"[数据库状态] 历史有效正文: {raw_cnt} 条 | 日期(done={done_dates}, done_with_dead={dead_dates}, partial={partial_dates}) "
        f"| 任务(pending={pending_tasks}, failed={failed_tasks}, dead={dead_tasks})"
    )


# ================= 浏览器辅助工具 =================
def create_browser():
    co = ChromiumOptions() 
    co.auto_port() # 自动分配一个空闲端口
    # co.set_load_mode("eager")  # DOM 就绪即继续，不等慢资源把页面卡在转圈状态
    co.set_argument("--window-size=120,800") # 
    co.set_argument("--window-position=-2000,-2000")
    # 1. 如果传入了代理，就启用代理；没传才禁用本机代理
    # co.set_proxy("http://127.0.0.1:8888")
    co.set_argument("--no-proxy-server")
    co.set_argument("--unsafely-treat-insecure-origin-as-secure=http://epub.cnipa.gov.cn")
    co.set_argument("--disable-features=HttpsFirstBalancedModeAutoEnable,HttpsUpgrades")
    return ChromiumPage(co)


def is_blocked_page(tab, min_text_len: int = 20) -> bool:
    """判断当前页面是否为白页、502 网关错误或异常空页面"""
    try:
        title = (tab.title or "").strip()
        try:
            text = (tab.run_js("return document.body ? document.body.innerText : '';") or "").strip()
        except Exception:
            body = tab.ele("tag:body", timeout=2)
            text = body.text.strip() if body else ""

        # 1. 正向白名单：已出现正常业务内容，绝对不是白页或 502
        if any(
            ok_flag in text
            for ok_flag in ("事务数据类型", "事务数据查询结果列表", "专利申请权、专利权的转移", "事务查询")
        ):
            return False

        # 2. 502 / 网关错误检测：只检查标题或短正文，避免误伤地址（如 502室）或源码数字
        title_lower = title.lower()
        if "502" in title_lower or "bad gateway" in title_lower:
            logger.warning(f"    [风控检测命中] 标题异常: title={title!r}")
            return True

        text_lower = text.lower()
        if len(text) < 500 and any(
            flag in text_lower
            for flag in (
                "502 bad gateway",
                "bad gateway",
                "502 proxy error",
                "502 error",
                "504 gateway",
                "上游服务响应无效",
                "网关错误",
            )
        ):
            logger.warning(f"    [风控检测命中] 短正文包含网关错误: {text[:120]!r}")
            return True

        # 3. 白页检测：可见正文长度小于阈值
        if len(text) < min_text_len:
            logger.warning(f"    [风控检测命中] 正文过短(len={len(text)}): title={title!r} | text={text!r}")
            return True

        return False
    except Exception as e:
        logger.warning(f"    [风控检测异常] 读取页面状态失败: {e}")
        return True


def safe_click(ele):
    """优先用 JS 点击减少窗口焦点抢占，失败再回退常规点击"""
    if not ele:
        return False
    try:
        ele.click(by_js=True)
        return True
    except Exception:
        try:
            ele.click()
            return True
        except Exception:
            return False


def dump_debug_html(page, name):
    os.makedirs("debug_html", exist_ok=True)
    path = os.path.join("debug_html", f"{name}.html")
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(page.html or "")
        logger.info(f"  [调试] 已离线导出源码至: {path}")
    except Exception:
        pass


def human_sleep(low=1.5, high=3.5):
    time.sleep(random.uniform(low, high))


def set_input_value_js(ele, value):
    """直接赋值输入框，绕过 WdatePicker 弹窗与物理点击遮挡误触"""
    ele.run_js(
        """
        this.removeAttribute('readonly');
        this.value = arguments[0];
        this.dispatchEvent(new Event('input', {bubbles: true}));
        this.dispatchEvent(new Event('change', {bubbles: true}));
        """,
        value,
    )


# ================= 查询表单操作 =================
def select_transaction_type(page, target_type):
    """优先 jQuery 静默选中并隐藏下拉浮层，防止遮挡下方输入框误触"""
    page.run_js(
        """
        var targetText = arguments[0];
        var $opt = $('#topnav .sub a').filter(function() {
            return $(this).text().trim() === targetText;
        });
        if ($opt.length > 0) {
            $opt.first().trigger('click');
        }
        $('#topnav .sub').stop(true, true).hide();
        """,
        target_type,
    )
    human_sleep(0.4, 0.8)

    cur_title_ele = page.ele("#curtitle", timeout=5)
    cur_title = cur_title_ele.text.strip() if cur_title_ele else ""
    if cur_title != target_type:
        if cur_title_ele:
            cur_title_ele.hover()
            human_sleep(0.8, 1.2)
            target_opt = page.ele(
                f'xpath://ul[@id="topnav"]//div[contains(@class,"sub")]//a[normalize-space()="{target_type}"]',
                timeout=3,
            )
            if target_opt:
                target_opt.click(by_js=True)
                human_sleep(0.4, 0.8)
            logo = page.ele("#logo", timeout=2)
            if logo:
                logo.hover()
            page.run_js("$('#topnav .sub').stop(true, true).hide();")
            human_sleep(0.5, 0.8)
        cur_title_ele = page.ele("#curtitle", timeout=3)
        cur_title = cur_title_ele.text.strip() if cur_title_ele else ""

    sw_hidden = page.ele("#swInfo_SwType", timeout=2)
    sw_hidden_val = (sw_hidden.attr("value") or "") if sw_hidden else ""
    logger.info(f"  [表单校验] 页面显示事务类型: '{cur_title}' | 隐藏域 swInfo.SwType: '{sw_hidden_val}'")
    return cur_title == target_type


def submit_search(page, query_date):
    """提交单日查询；返回 True 表示存在结果列表，False 表示确认无数据"""
    if not page.ele("#swpubdate", timeout=2):
        page.get(SEARCH_URL)
        human_sleep(1.5, 2.5)
        proceed_btn = page.ele("#proceed-button", timeout=1) or page.ele("text:继续前往", timeout=1)
        if proceed_btn:
            safe_click(proceed_btn)
            human_sleep(1.5, 2.5)

        if is_blocked_page(page):
            dump_debug_html(page, f"home_blocked_{query_date}")
            raise IpBlockedError("打开首页即出现白页/502，疑似 IP 受限")

        sw_nav = page.ele('xpath://a[contains(text(),"事务查询")]', timeout=10)
        if sw_nav:
            safe_click(sw_nav)
            human_sleep(2.0, 3.5)

    date_input = page.ele("#swpubdate", timeout=20)
    if not date_input:
        logger.warning("  [提示] 事务查询页疑似白屏，自动刷新重试一次...")
        page.refresh()
        human_sleep(3.5, 5.0)
        date_input = page.ele("#swpubdate", timeout=15)

    if not date_input:
        dump_debug_html(page, f"search_page_timeout_{query_date}")
        raise IpBlockedError(f"[{query_date}] 事务查询页持续白屏/502，触发冷却重试")

    human_sleep(1.0, 1.8)

    for ckb_id in ("#isFmsq", "#isXx", "#isWg"):
        ckb = page.ele(ckb_id, timeout=2)
        if ckb and not ckb.states.is_checked:
            safe_click(ckb)

    set_input_value_js(date_input, query_date)
    human_sleep(0.3, 0.6)

    info_input = page.ele("#swinfo", timeout=5)
    if not info_input:
        dump_debug_html(page, f"info_input_missing_{query_date}")
        if is_blocked_page(page):
            raise IpBlockedError(f"[{query_date}] 页面半加载或白页，未找到 #swinfo")
        raise CrawlDataError(f"[{query_date}] 页面已加载但未找到 #swinfo，站点可能改版")
    set_input_value_js(info_input, KEYWORD)
    human_sleep(0.4, 0.7)

    if not select_transaction_type(page, TRANSACTION_TYPE):
        dump_debug_html(page, f"transaction_select_fail_{query_date}")
        if is_blocked_page(page):
            raise IpBlockedError(f"[{query_date}] 选事务类型时页面白屏/502")
        raise CrawlDataError(f"[{query_date}] 未能选中事务类型 '{TRANSACTION_TYPE}'，请核查页面结构")

    final_title_ele = page.ele("#curtitle", timeout=3)
    final_title = final_title_ele.text.strip() if final_title_ele else ""
    if final_title != TRANSACTION_TYPE:
        dump_debug_html(page, f"title_mismatch_{query_date}")
        if is_blocked_page(page):
            raise IpBlockedError(f"[{query_date}] 提交前页面状态异常（白页/502）")
        raise CrawlDataError(f"[{query_date}] 提交前事务类型异常变为 '{final_title}'")

    query_btn = page.ele('css:button.btn-sea[type="submit"]', timeout=5)
    if not query_btn:
        dump_debug_html(page, f"query_btn_missing_{query_date}")
        raise CrawlDataError(f"[{query_date}] 未找到查询按钮 button.btn-sea[type='submit']")
    safe_click(query_btn)
    human_sleep(3.0, 5.0)

    if page.wait.ele_displayed("text:事务数据查询结果列表", timeout=15):
        return True

    html = page.html or ""
    if (not is_blocked_page(page)) and any(flag in html for flag in ("暂无", "没有", "无数据", "共 0 页")):
        logger.info(f"  [{query_date}] 确认无匹配数据。")
        return False

    dump_debug_html(page, f"after_query_{query_date}")
    raise IpBlockedError(f"[{query_date}] 查询后未出现结果列表（疑似白页/502/风控）")


# ================= 列表遍历与详情抓取 =================
def maximize_page_size(page):
    """尽量将每页展示条数切到最大，减少翻页次数"""
    select_ele = page.ele('xpath://select[contains(.,"每页")]', timeout=2)
    if select_ele:
        options = select_ele.eles("tag:option")
        if options:
            max_opt = options[-1].text.strip()
            selected = select_ele.select.selected_option
            if (not selected) or (selected.text.strip() != max_opt):
                select_ele.select.by_text(max_opt)
                human_sleep(2.0, 3.5)


def extract_detail_from_page(detail_tab):
    """等待详情页渲染完成并提取事务数据正文；遇空白/未加载完自动刷新重试一次"""
    for attempt in range(2):
        try:
            detail_tab.wait.ele_displayed("tag:body", timeout=12)
        except Exception:
            if attempt == 0:
                detail_tab.refresh()
                human_sleep(2.5, 4.0)
                continue
            raise

        # 详情页使用更宽松的 min_text_len=8，防止短正文合法详情页被误判白页
        if is_blocked_page(detail_tab, min_text_len=8):
            if attempt == 0:
                logger.warning("    [提示] 详情页疑似白页/502，刷新重试一次...")
                detail_tab.refresh()
                human_sleep(3.0, 5.0)
                continue
            return ""

        if not detail_tab.wait.ele_displayed("text:事务数据类型", timeout=6):
            sw_menu = detail_tab.ele('xpath://*[normalize-space(text())="事务数据"]', timeout=2)
            if sw_menu:
                safe_click(sw_menu)
                detail_tab.wait.ele_displayed("text:事务数据类型", timeout=6)

        body_ele = detail_tab.ele("tag:body", timeout=5)
        main_box = (
            detail_tab.ele('xpath://div[contains(.,"事务数据类型") and contains(.,"【")]', timeout=2)
            or body_ele
        )
        text = (main_box.text or "").strip() if main_box else ""
        if "事务数据类型" in text:
            return text

        if attempt == 0:
            detail_tab.refresh()
            human_sleep(3.0, 5.0)

    return ""


def crawl_current_tab(page, conn, crawled_apps, patent_type, query_date, backfill_mode=False):
    """
    采集或补采单个专利类型标签页：
    - 历史已成功数据（crawled_apps）直接标记任务 done，绝不点击详情页
    - 缺失/失败数据单独记录；达到 MAX_TASK_RETRIES 自动转 dead
    - 仅当完整翻到最后一页且无中断时，才标记该标签页 scan_done=1
    """
    already_scanned = is_tab_scan_done(conn, query_date, patent_type)
    pending_targets = get_unfinished_apps_in_tab(conn, query_date, patent_type, only_retryable=True)

    if already_scanned and not pending_targets:
        logger.info(f"  [{query_date}] {patent_type} 已扫描完毕且无待补采任务，跳过。")
        return

    maximize_page_size(page)
    page_num = 1
    count_since_rest = 0
    abnormal_streak = 0
    mode_label = "定向补采" if (backfill_mode or already_scanned) else "常规采集"

    while True:
        logger.info(f"  [{query_date}] {patent_type} ({mode_label}) - 正在处理第 {page_num} 页...")
        if is_blocked_page(page):
            dump_debug_html(page, f"list_blocked_{query_date}_p{page_num}")
            raise IpBlockedError(f"[{query_date}] {patent_type} 第 {page_num} 页列表出现白页/502")

        rows = page.eles("xpath://table//tbody/tr")
        if not rows:
            rows = page.eles("xpath://table//tr[td]")

        if not rows:
            logger.info(f"  [{query_date}] {patent_type} 无数据行。")
            mark_tab_scan_done(conn, query_date, patent_type, note="empty_rows")
            break

        for row in rows:
            tds = row.eles("tag:td")
            if len(tds) < 2:
                continue
            app_cell = tds[1]
            app_no = re.sub(r"\s+", "", app_cell.text)
            if not re.match(r"^\d{8,}", app_no):
                continue

            # 历史已有有效正文：同步任务状态为 done，绝不重新访问详情页
            if app_no in crawled_apps:
                mark_task_done_from_history(conn, query_date, patent_type, app_no)
                pending_targets.discard(app_no)
                continue

            ensure_task_pending(conn, query_date, patent_type, app_no)

            task_status, retry_cnt = get_task_status_and_retries(conn, query_date, patent_type, app_no)
            if task_status == "dead" or retry_cnt >= MAX_TASK_RETRIES:
                logger.warning(f"    [跳过死任务] {app_no} 状态={task_status}（已失败 {retry_cnt} 次）")
                pending_targets.discard(app_no)
                continue

            click_target = (
                app_cell.ele("tag:a", timeout=0.5)
                or app_cell.ele("tag:span", timeout=0.5)
                or app_cell
            )

            tabs_before = set(page.tab_ids)
            url_before = page.url

            if not safe_click(click_target):
                abnormal_streak += 1
                new_status = mark_task_failed(conn, query_date, patent_type, app_no, "点击申请号元素失败")
                if new_status == "dead":
                    pending_targets.discard(app_no)
                logger.warning(
                    f"    [失败记录] 点击 {app_no} 失败 -> {new_status}（连续异常 {abnormal_streak}/{ABNORMAL_THRESHOLD}）"
                )
            else:
                human_sleep(3.5, 5.5)
                tabs_after = set(page.tab_ids)
                new_tab_ids = list(tabs_after - tabs_before)

                try:
                    navigated = True
                    raw_text = ""

                    if new_tab_ids:
                        detail_tab = page.get_tab(new_tab_ids[0])
                        try:
                            raw_text = extract_detail_from_page(detail_tab)
                        finally:
                            try:
                                detail_tab.close()
                            except Exception:
                                pass
                    elif page.url != url_before:
                        raw_text = extract_detail_from_page(page)
                        page.back()
                        human_sleep(1.8, 3.0)
                    else:
                        navigated = False
                        abnormal_streak += 1
                        dump_debug_html(page, f"list_click_fail_{app_no}")
                        new_status = mark_task_failed(
                            conn, query_date, patent_type, app_no, "点击后未触发新标签页或页面跳转"
                        )
                        if new_status == "dead":
                            pending_targets.discard(app_no)
                        logger.warning(
                            f"    [失败记录] 点击 {app_no} 未触发跳转 -> {new_status}（连续异常 {abnormal_streak}/{ABNORMAL_THRESHOLD}）"
                        )

                    if navigated:
                        if raw_text and "事务数据类型" in raw_text:
                            save_detail_and_complete_task(conn, query_date, patent_type, app_no, raw_text)
                            crawled_apps.add(app_no)
                            pending_targets.discard(app_no)
                            count_since_rest += 1
                            abnormal_streak = 0
                            logger.info(f"    [入库成功] {app_no} (累计有效正文 {len(crawled_apps)} 条)")
                        else:
                            abnormal_streak += 1
                            new_status = mark_task_failed(
                                conn, query_date, patent_type, app_no, "详情页为空或未包含事务数据类型"
                            )
                            if new_status == "dead":
                                pending_targets.discard(app_no)
                            logger.warning(
                                f"    [失败记录] {app_no} 未提取到事务数据 -> {new_status}（连续异常 {abnormal_streak}/{ABNORMAL_THRESHOLD}）"
                            )

                except Exception as e:
                    abnormal_streak += 1
                    new_status = mark_task_failed(conn, query_date, patent_type, app_no, f"抓取异常: {e}")
                    if new_status == "dead":
                        pending_targets.discard(app_no)
                    logger.warning(
                        f"    [失败记录] 处理 {app_no} 出错: {e} -> {new_status}（连续异常 {abnormal_streak}/{ABNORMAL_THRESHOLD}）"
                    )
                    for tid in list(set(page.tab_ids) - tabs_before):
                        try:
                            page.get_tab(tid).close()
                        except Exception:
                            pass

            # 统一在循环末尾检查连续异常阈值
            if abnormal_streak >= ABNORMAL_THRESHOLD:
                raise IpBlockedError(
                    f"[{query_date}] {patent_type} 连续 {abnormal_streak} 条抓取异常/白页，判定为 IP 受限"
                )

            if count_since_rest >= 15:
                rest = random.uniform(20, 30)
                logger.info(f"  [节流休眠] 暂停 {rest:.1f} 秒...")
                time.sleep(rest)
                count_since_rest = 0

        # 已扫描标签页（scan_done=1）在定向补采模式下，所有待补采目标均已收敛即可提前结束翻页，无需重标 scan_done
        if already_scanned and not pending_targets:
            logger.info(f"  [{query_date}] {patent_type} 定向补采目标已全部收敛，提前结束翻页。")
            break

        next_btn = page.ele(
            'xpath://*[contains(text(),"下页") and not(contains(@class,"disabled"))]',
            timeout=2,
        )
        if not next_btn:
            mark_tab_scan_done(conn, query_date, patent_type, note=f"scanned_{page_num}_pages")
            break

        first_app_before = (
            rows[0].eles("tag:td")[1].text.strip()
            if len(rows[0].eles("tag:td")) > 1
            else ""
        )
        if not safe_click(next_btn):
            raise IpBlockedError(f"[{query_date}] {patent_type} 点击下一页失败，中断本次标签页扫描")
        human_sleep(3.0, 4.8)

        if is_blocked_page(page):
            dump_debug_html(page, f"next_page_blocked_{query_date}_p{page_num + 1}")
            raise IpBlockedError(f"[{query_date}] {patent_type} 翻至第 {page_num + 1} 页时出现白页/502")

        new_rows = page.eles("xpath://table//tr[td]")
        first_app_after = (
            new_rows[0].eles("tag:td")[1].text.strip()
            if (new_rows and len(new_rows[0].eles("tag:td")) > 1)
            else ""
        )
        if not first_app_after or first_app_after == first_app_before:
            mark_tab_scan_done(conn, query_date, patent_type, note=f"scanned_{page_num}_pages")
            break
        page_num += 1


def process_single_date(page, conn, crawled_apps, q_date):
    """处理单个公告日：增量补采 -> 失败项定向重试 -> 三重核验"""
    if verify_and_mark_date_done(conn, q_date, quiet_if_not_ready=True):
        return

    mark_date_partial(conn, q_date)
    has_result_list = submit_search(page, q_date)

    if not has_result_list:
        for tab_name in PATENT_TABS:
            mark_tab_scan_done(conn, q_date, tab_name, note="no_data")
        verify_and_mark_date_done(conn, q_date)
        return

    # 第一轮：按需扫描未完成标签页或含未收敛任务的标签页
    for tab_name in PATENT_TABS:
        if is_tab_scan_done(conn, q_date, tab_name) and not get_unfinished_apps_in_tab(
            conn, q_date, tab_name, only_retryable=True
        ):
            logger.info(f"  [{q_date}] {tab_name} 已完成且无待补采任务，跳过该标签页。")
            continue

        tab_btn = page.ele(f'xpath://*[normalize-space(text())="{tab_name}"]', timeout=3)
        if not tab_btn:
            if is_blocked_page(page):
                raise IpBlockedError(f"[{q_date}] 切换 {tab_name} 时页面白屏/502")
            logger.info(f"  [{q_date}] 页面未展示 {tab_name} 标签，标记完成。")
            mark_tab_scan_done(conn, q_date, tab_name, note="tab_not_found")
            continue

        safe_click(tab_btn)
        human_sleep(2.5, 4.0)
        crawl_current_tab(page, conn, crawled_apps, tab_name, q_date, backfill_mode=False)

    # 第二轮：针对仍有可重试失败项的标签页做一次定向补采
    retry_tabs = [
        t for t in PATENT_TABS if get_unfinished_apps_in_tab(conn, q_date, t, only_retryable=True)
    ]
    if retry_tabs:
        wait_s = random.uniform(10, 18)
        logger.info(f"  [{q_date}] 检测到可重试失败项，等待 {wait_s:.1f} 秒后仅对 {retry_tabs} 定向补采...")
        time.sleep(wait_s)
        for tab_name in retry_tabs:
            tab_btn = page.ele(f'xpath://*[normalize-space(text())="{tab_name}"]', timeout=3)
            if tab_btn:
                safe_click(tab_btn)
                human_sleep(2.5, 4.0)
                crawl_current_tab(page, conn, crawled_apps, tab_name, q_date, backfill_mode=True)

    # 最终核验（done / done_with_dead / partial）
    verify_and_mark_date_done(conn, q_date)


def run_once():
    """执行一轮采集；finally 中确保安全关闭浏览器与数据库连接"""
    conn = init_db()
    print_db_summary(conn)
    target_dates = get_target_dates(conn)
    crawled_apps = get_crawled_apps(conn)
    logger.info(f"本轮待处理公告日数: {len(target_dates)}，将自动跳过 {len(crawled_apps)} 条历史有效申请号。")

    if not target_dates:
        logger.info("所有目标公告日均已核验收敛，无需采集。")
        conn.close()
        return

    page = create_browser()
    try:
        for idx, q_date in enumerate(target_dates, start=1):
            logger.info(f"\n========== [{idx}/{len(target_dates)}] 开始处理公告日: {q_date} ==========")
            process_single_date(page, conn, crawled_apps, q_date)

            if idx % RESTART_BROWSER_EVERY == 0:
                logger.info("[维护] 定期重启浏览器释放内存...")
                page.quit()
                human_sleep(3, 5)
                page = create_browser()
    finally:
        try:
            page.quit()
        except Exception:
            pass
        conn.close()


def run_with_auto_retry():
    """外层调度入口：区分风控冷却（IpBlockedError）与结构异常快速退出（CrawlDataError）"""
    for attempt in range(1, MAX_COOLDOWN_RETRIES + 1):
        try:
            run_once()
            logger.info("[结束] 本轮采集调度已顺利完成！")
            return
        except IpBlockedError as e:
            logger.warning(f"[触发风控冷却] {e}")
            if attempt >= MAX_COOLDOWN_RETRIES:
                logger.error(f"[停止] 已达到最大冷却重试次数 ({MAX_COOLDOWN_RETRIES})，程序退出。")
                return
            wake_time = datetime.now() + timedelta(minutes=COOLDOWN_MINUTES)
            logger.info(
                f"[休眠中] 第 {attempt}/{MAX_COOLDOWN_RETRIES} 次冷却，暂停 {COOLDOWN_MINUTES} 分钟，"
                f"预计恢复时间: {wake_time.strftime('%Y-%m-%d %H:%M:%S')}"
            )
            time.sleep(COOLDOWN_MINUTES * 60)
        except CrawlDataError as e:
            logger.error(f"[页面结构/数据校验异常，不冷却直接退出] {e}")
            logger.error("请检查 debug_html/ 下导出的页面源码，确认目标网站是否改版或选择器失效。")
            return
        except KeyboardInterrupt:
            logger.info("[中断] 用户手动停止运行，已成功入库的数据与任务进度均已安全保存。")
            return
        except Exception:
            logger.exception("[未预期异常] 程序异常退出：")
            raise


if __name__ == "__main__":
    run_with_auto_retry()
