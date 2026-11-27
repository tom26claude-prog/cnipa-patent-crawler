import os
import re
import time
import random
import sqlite3
from datetime import date, timedelta
from DrissionPage import ChromiumPage, ChromiumOptions

# ================= 基础配置 =================
SEARCH_URL = "http://epub.cnipa.gov.cn/"
DB_PATH = "cnipa_2026.db"
KEYWORD = "天津"
TRANSACTION_TYPE = "专利申请权、专利权的转移"
PATENT_TABS = ["发明专利", "实用新型", "外观设计"]

# 首次测试建议只跑单日；确认入库正常后改为 None，启用下方按季度周二/周五生成
TEST_DATES = None
YEAR = 2026
QUARTER = 2  # 可选 1, 2, 3, 4（分别对应 Q1: 01-01~03-31, Q2: 04-01~06-30, Q3: 07-01~09-30, Q4: 10-01~12-31）
ONLY_TUE_FRI = True  # True=仅扫周二/周五常规公告日；False=扫该季度全量自然日
RESTART_BROWSER_EVERY = 10  # 每跑完 10 个公告日重启一次浏览器，防长时间运行内存涨太高


# ================= 数据库初始化 =================
def init_db():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS crawl_dates (
            query_date TEXT PRIMARY KEY,
            status TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS raw_details (
            app_no TEXT PRIMARY KEY,
            patent_type TEXT,
            first_query_date TEXT,
            raw_text TEXT,
            crawled_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.commit()
    return conn


def get_quarter_range(year, quarter):
    quarter_map = {
        1: (date(year, 1, 1), date(year, 3, 31)),
        2: (date(year, 4, 1), date(year, 6, 30)),
        3: (date(year, 7, 1), date(year, 9, 30)),
        4: (date(year, 10, 1), date(year, 12, 31)),
    }
    start_d, end_d = quarter_map.get(quarter, (date(year, 1, 1), date(year, 12, 31)))
    today = date.today()
    if end_d > today:
        end_d = today
    return start_d, end_d


def get_target_dates(conn):
    if TEST_DATES:
        return TEST_DATES
    done_dates = {
        row[0] for row in conn.execute("SELECT query_date FROM crawl_dates WHERE status='done'")
    }
    start_d, end_d = get_quarter_range(YEAR, QUARTER)
    dates = []
    curr = start_d
    while curr <= end_d:
        if (not ONLY_TUE_FRI) or (curr.weekday() in (1, 4)):  # 1=周二, 4=周五
            d_str = curr.strftime("%Y.%m.%d")
            if d_str not in done_dates:
                dates.append(d_str)
        curr += timedelta(days=1)
    return dates


def get_crawled_apps(conn):
    return {row[0] for row in conn.execute("SELECT app_no FROM raw_details")}


def save_detail(conn, app_no, patent_type, query_date, raw_text):
    conn.execute(
        """
        INSERT OR IGNORE INTO raw_details (app_no, patent_type, first_query_date, raw_text)
        VALUES (?, ?, ?, ?)
        """,
        (app_no, patent_type, query_date, raw_text),
    )
    conn.commit()


def mark_date_done(conn, query_date):
    conn.execute(
        "INSERT OR REPLACE INTO crawl_dates (query_date, status) VALUES (?, 'done')",
        (query_date,),
    )
    conn.commit()


# ================= 浏览器辅助工具 =================
def create_browser():
    co = ChromiumOptions()
    co.auto_port()
    co.set_argument("--window-size=1200,800")
    # 如果本机开了代理/梯子导致网页白屏，可取消下面这行注释强制直连：
    co.set_argument("--no-proxy-server")
    return ChromiumPage(co)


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
    with open(path, "w", encoding="utf-8") as f:
        f.write(page.html)
    print(f"  [调试] 已离线导出源码至: {path}（直接用 VS Code 查看，避免开 F12 触发 debugger）")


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

    cur_title = page.ele("#curtitle").text.strip()
    if cur_title != target_type:
        # 兜底：若静默触发未生效，再悬停点击并强制隐藏浮层
        menu_trigger = page.ele("#curtitle", timeout=5)
        if menu_trigger:
            menu_trigger.hover()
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
        cur_title = page.ele("#curtitle").text.strip()

    sw_hidden_val = page.ele("#swInfo_SwType").attr("value") or ""
    print(f"  [表单校验] 页面显示事务类型: '{cur_title}' | 隐藏域 swInfo.SwType: '{sw_hidden_val}'")
    return cur_title == target_type


def submit_search(page, query_date):
    # 如果当前还没在事务查询页，就先开首页再点“事务查询”
    if not page.ele("#swpubdate", timeout=2):
        page.get(SEARCH_URL)
        human_sleep(1.5, 2.5)
        sw_nav = page.ele('xpath://a[contains(text(),"事务查询")]', timeout=10)
        if sw_nav:
            safe_click(sw_nav)
            human_sleep(2.0, 3.5)

    # 1. 显式等待日期输入框渲染；若白屏则自动刷新重试一次
    date_input = page.ele("#swpubdate", timeout=20)
    if not date_input:
        print("  [提示] 事务查询页疑似白屏，自动刷新重试一次...")
        page.refresh()
        human_sleep(3.5, 5.0)
        date_input = page.ele("#swpubdate", timeout=15)

    if not date_input:
        dump_debug_html(page, "search_page_timeout")
        input("页面仍为空白（可能触发 IP 限流或验证），请在浏览器处理/切手机热点后按回车继续...")
        date_input = page.ele("#swpubdate", timeout=10)

    human_sleep(1.0, 1.8)

    # 2. 确保发明/实用新型/外观设计三项全部勾选
    for ckb_id in ("#isFmsq", "#isXx", "#isWg"):
        ckb = page.ele(ckb_id, timeout=2)
        if ckb and not ckb.states.is_checked:
            safe_click(ckb)

    # 3. 先用 JS 填入日期和关键字，不触发日历弹窗或下拉菜单遮挡
    set_input_value_js(date_input, query_date)
    human_sleep(0.3, 0.6)

    info_input = page.ele("#swinfo", timeout=5)
    set_input_value_js(info_input, KEYWORD)
    human_sleep(0.4, 0.7)

    # 4. 最后选中目标事务类型并再次隐藏浮层
    if not select_transaction_type(page, TRANSACTION_TYPE):
        input(f"[校验未通过] 未能自动选中 '{TRANSACTION_TYPE}'，请在浏览器手动选好后按回车继续...")

    # 5. 提交前最终强核验，防止被浮层误改
    final_title = page.ele("#curtitle").text.strip()
    if final_title != TRANSACTION_TYPE:
        input(f"[提交前拦截] 当前事务类型异常变成了 '{final_title}'，请手动改回后按回车继续...")

    query_btn = page.ele('css:button.btn-sea[type="submit"]', timeout=5)
    safe_click(query_btn)
    human_sleep(3.0, 5.0)

    # 6. 等待结果列表或无数据提示
    if not page.wait.ele_displayed("text:事务数据查询结果列表", timeout=15):
        if not any(flag in page.html for flag in ("暂无", "没有", "无数据", "共 0 页")):
            dump_debug_html(page, f"after_query_{query_date}")
            input(f"[{query_date}] 未检测到结果列表（可能遇验证码/风控），手动处理后按回车继续...")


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
    """等待详情页渲染完成并提取事务数据正文；遇空白/未加载完自动刷新重试"""
    for attempt in range(2):
        try:
            detail_tab.wait.ele_displayed("tag:body", timeout=12)
        except Exception:
            if attempt == 0:
                detail_tab.refresh()
                human_sleep(2.5, 4.0)
                continue
            raise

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

        # 可能是空白页或风控页，刷新重试一次
        if attempt == 0:
            detail_tab.refresh()
            human_sleep(3.0, 5.0)

    return ""


def crawl_current_tab(page, conn, crawled_apps, patent_type, query_date):
    maximize_page_size(page)
    page_num = 1
    count_since_rest = 0
    abnormal_streak = 0

    while True:
        print(f"  [{query_date}] {patent_type} - 正在处理第 {page_num} 页...")
        rows = page.eles("xpath://table//tbody/tr")
        if not rows:
            rows = page.eles("xpath://table//tr[td]")

        if not rows:
            print(f"  [{query_date}] {patent_type} 无数据，跳过。")
            break

        for row in rows:
            tds = row.eles("tag:td")
            if len(tds) < 2:
                continue
            app_cell = tds[1]
            app_no = re.sub(r"\s+", "", app_cell.text)
            if not re.match(r"^\d{8,}", app_no):
                continue

            if app_no in crawled_apps:
                print(f"    [跳过已抓] {app_no}")
                continue

            click_target = (
                app_cell.ele("tag:a", timeout=0.5)
                or app_cell.ele("tag:span", timeout=0.5)
                or app_cell
            )

            tabs_before = set(page.tab_ids)
            url_before = page.url
            if not safe_click(click_target):
                print(f"    [警告] 点击 {app_no} 失败，跳过")
                continue
            human_sleep(3.5, 5.5)

            tabs_after = set(page.tab_ids)
            new_tab_ids = list(tabs_after - tabs_before)

            try:
                if new_tab_ids:
                    detail_tab = page.get_tab(new_tab_ids[0])
                    raw_text = extract_detail_from_page(detail_tab)
                    detail_tab.close()
                elif page.url != url_before:
                    raw_text = extract_detail_from_page(page)
                    page.back()
                    human_sleep(1.8, 3.0)
                else:
                    print(f"    [警告] 点击 {app_no} 未触发跳转，导出列表页源码排查")
                    dump_debug_html(page, f"list_click_fail_{app_no}")
                    continue

                if raw_text and "事务数据类型" in raw_text:
                    save_detail(conn, app_no, patent_type, query_date, raw_text)
                    crawled_apps.add(app_no)
                    count_since_rest += 1
                    abnormal_streak = 0
                    print(f"    [入库成功] {app_no} (累计已抓 {len(crawled_apps)} 条)")
                else:
                    abnormal_streak += 1
                    print(f"    [内容异常] {app_no} 未提取到事务数据")

            except Exception as e:
                abnormal_streak += 1
                print(f"    [异常] 处理 {app_no} 出错: {e}")
                for tid in list(set(page.tab_ids) - tabs_before):
                    try:
                        page.get_tab(tid).close()
                    except Exception:
                        pass

            # 连续异常时多停一会儿，可能是触发临时限流
            if abnormal_streak >= 3:
                cool_down = random.uniform(25, 45)
                print(f"  [风控缓冲] 连续 {abnormal_streak} 条异常，暂停 {cool_down:.1f} 秒...")
                time.sleep(cool_down)
                abnormal_streak = 0

            # 每抓满 15 条休眠一次，降低空白页概率
            if count_since_rest >= 15:
                rest = random.uniform(20, 30)
                print(f"  [节流休眠] 暂停 {rest:.1f} 秒...")
                time.sleep(rest)
                count_since_rest = 0

        next_btn = page.ele(
            'xpath://*[contains(text(),"下页") and not(contains(@class,"disabled"))]',
            timeout=2,
        )
        if not next_btn:
            break

        first_app_before = (
            rows[0].eles("tag:td")[1].text.strip()
            if len(rows[0].eles("tag:td")) > 1
            else ""
        )
        if not safe_click(next_btn):
            break
        human_sleep(3.0, 4.8)

        new_rows = page.eles("xpath://table//tr[td]")
        first_app_after = (
            new_rows[0].eles("tag:td")[1].text.strip()
            if (new_rows and len(new_rows[0].eles("tag:td")) > 1)
            else ""
        )
        if not first_app_after or first_app_after == first_app_before:
            break
        page_num += 1


def main():
    conn = init_db()
    target_dates = get_target_dates(conn)
    crawled_apps = get_crawled_apps(conn)
    print(f"待处理公告日数: {len(target_dates)}，库内已有去重申请号: {len(crawled_apps)}")

    page = create_browser()
    try:
        for idx, q_date in enumerate(target_dates, start=1):
            print(f"\n========== [{idx}/{len(target_dates)}] 开始采集公告日: {q_date} ==========")
            submit_search(page, q_date)

            if "事务数据查询结果列表" in page.html:
                for tab_name in PATENT_TABS:
                    tab_btn = page.ele(
                        f'xpath://*[normalize-space(text())="{tab_name}"]',
                        timeout=3,
                    )
                    if tab_btn:
                        safe_click(tab_btn)
                        human_sleep(2.5, 4.0)
                        crawl_current_tab(page, conn, crawled_apps, tab_name, q_date)

            mark_date_done(conn, q_date)
            print(f"========== 公告日 {q_date} 已完成并记录断点 ==========")

            if idx % RESTART_BROWSER_EVERY == 0:
                print("[维护] 重启浏览器释放内存...")
                page.quit()
                human_sleep(3, 5)
                page = create_browser()
    finally:
        page.quit()
        conn.close()


if __name__ == "__main__":
    main()