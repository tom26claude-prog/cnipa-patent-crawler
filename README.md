# CNIPA 专利事务数据自动化采集系统 (V2.0)

基于 **DrissionPage + SQLite (WAL 模式) + Streamlit** 构建的国家知识产权局（CNIPA）专利公布公告网事务数据采集与监控工具，支持断点续传、异常自愈与可视化进度看板。

## ✨ 核心特性

- **SQLite 状态机与断点续传**：内置 4 张核心表（`crawl_dates` / `crawl_tab_progress` / `crawl_tasks` / `raw_details`），按公告日与专利申请号双重去重，随时中断均可无缝续采。
- **双异常隔离机制**：
  - `IpBlockedError`：触发白页、502 或连续异常时，自动关闭浏览器并进入定时冷却重试。
  - `CrawlDataError`：遇到页面结构变动时立即退出，并离线导出 `debug_html/` 源码便于排查。
- **死任务隔离（Dead Task）**：单条专利连续失败达上限后自动转入 `dead` 状态，不阻塞后续公告日调度，支持事后统一核查。
- **零侵入可视化控制台**：开启 SQLite WAL 模式，支持在爬虫运行期间通过 Streamlit 实时监控采集进度与异常日志。

## 📁 项目结构

```text
├── crawl_cnipa_v2.py      # 核心爬虫脚本（状态机 + 自动冷却调度）
├── dashboard.py           # Streamlit 可视化监控看板（如有）
├── parse_to_excel.py      # 离线正则解析与 Excel 导出脚本（如有）
├── requirements.txt       # Python 依赖清单
└── README.md              # 项目说明文档
