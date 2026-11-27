import re
import sqlite3
import pandas as pd

DB_PATH = "cnipa_2026.db"
OUTPUT_EXCEL = "天津2026专利权转移明细表.xlsx"
TARGET_YEAR = "2026"


def _assign_field(row, item, side, val):
    if not val or not item:
        return
    field_map = {
        ("专利权人", "before"): "变更前权利人",
        ("专利权人", "after"): "变更后权利人",
        ("申请人", "before"): "变更前权利人",
        ("申请人", "after"): "变更后权利人",
        ("国家或地区", "before"): "变更前国家地区",
        ("国家或地区", "after"): "变更后国家地区",
        ("地址", "before"): "变更前地址",
        ("地址", "after"): "变更后地址",
    }
    col = field_map.get((item, side))
    if col:
        row[col] = f"{row[col]}; {val}" if row[col] else val


def parse_detail_text(app_no_db, patent_type, raw_text):
    records = []
    if not raw_text:
        return records

    # 提取专利名称与申请号，例如：一种基于数字信号处理器快速频谱细化的方法【2012103261061】
    title_match = re.search(r"([^\n\r]+?)【([\dA-Za-z\.]+)】", raw_text)
    patent_name = title_match.group(1).strip() if title_match else ""
    app_no = title_match.group(2).strip() if title_match else app_no_db

    # 按“事务数据类型”切分该专利的各条历史记录
    blocks = re.split(r"(?=事务数据类型[:：])", raw_text)

    for block in blocks:
        if not block.startswith("事务数据类型"):
            continue

        type_m = re.search(r"事务数据类型[:：]\s*([^\n\r]+?)(?=\s+事务数据公告日|$)", block)
        date_m = re.search(r"事务数据公告日[:：]\s*(\d{4}\.\d{2}\.\d{2})", block)
        trans_type = type_m.group(1).strip() if type_m else ""
        notice_date = date_m.group(1).strip() if date_m else ""

        # 过滤出目标年份的转移类事务
        if "转移" not in trans_type:
            continue
        if TARGET_YEAR and not notice_date.startswith(f"{TARGET_YEAR}."):
            continue

        row = {
            "申请号": app_no,
            "专利名称": patent_name,
            "专利类型": patent_type,
            "事务数据类型": trans_type,
            "转移子类": "",
            "事务数据公告日": notice_date.replace(".", "-"),
            "登记生效日": "",
            "IPC主分类": "",
            "变更前权利人": "",
            "变更后权利人": "",
            "变更前国家地区": "",
            "变更后国家地区": "",
            "变更前地址": "",
            "变更后地址": "",
            "流向分类": "",
            "原始文本": block.strip(),
        }

        current_item = None
        current_side = None

        for line in [ln.strip() for ln in block.splitlines() if ln.strip()]:
            if line.startswith("事务数据类型") or line.startswith("事务数据公告日"):
                continue
            if line in ("专利权的转移", "专利申请权的转移"):
                row["转移子类"] = line
                continue

            ipc_m = re.match(r"^IPC\(主分类\)[:：]\s*(.+)$", line)
            if ipc_m:
                row["IPC主分类"] = ipc_m.group(1).strip()
                continue

            eff_m = re.match(r"^登记生效日[:：]\s*(\d{8})$", line)
            if eff_m:
                d = eff_m.group(1)
                row["登记生效日"] = f"{d[:4]}-{d[4:6]}-{d[6:]}"
                continue

            item_m = re.match(r"^变更事项[:：]\s*(.+)$", line)
            if item_m:
                current_item = item_m.group(1).strip()
                current_side = None
                continue

            before_m = re.match(r"^变更前[:：]\s*(.*)$", line)
            if before_m:
                current_side = "before"
                _assign_field(row, current_item, current_side, before_m.group(1).strip())
                continue

            after_m = re.match(r"^变更后[:：]\s*(.*)$", line)
            if after_m:
                current_side = "after"
                _assign_field(row, current_item, current_side, after_m.group(1).strip())
                continue

            # 兼容多行值（例如多个共同权利人换行展示）
            if current_item and current_side:
                _assign_field(row, current_item, current_side, line)

        # 自动判定天津相关流向
        before_tj = ("天津" in row["变更前权利人"]) or ("天津" in row["变更前地址"])
        after_tj = ("天津" in row["变更后权利人"]) or ("天津" in row["变更后地址"])
        if before_tj and after_tj:
            row["流向分类"] = "天津市内转移"
        elif before_tj and not after_tj:
            row["流向分类"] = "天津转出"
        elif not before_tj and after_tj:
            row["流向分类"] = "转入天津"
        else:
            row["流向分类"] = "其他(需复核)"

        records.append(row)

    return records


def main():
    conn = sqlite3.connect(DB_PATH)
    rows = conn.execute("SELECT app_no, patent_type, raw_text FROM raw_details").fetchall()
    conn.close()

    all_records = []
    for app_no, patent_type, raw_text in rows:
        all_records.extend(parse_detail_text(app_no, patent_type, raw_text))

    df = pd.DataFrame(all_records)
    if df.empty:
        print("未解析出符合条件的 2026 年转移记录，请检查数据库内容。")
        return

    df.drop_duplicates(
        subset=["申请号", "事务数据公告日", "登记生效日", "变更前权利人", "变更后权利人"],
        inplace=True,
    )
    df.sort_values(
        by=["事务数据公告日", "专利类型", "申请号"],
        ascending=[False, True, True],
        inplace=True,
    )

    df.to_excel(OUTPUT_EXCEL, index=False)
    print(f"解析完成！共生成 {len(df)} 条 2026 年转移记录，已导出至: {OUTPUT_EXCEL}")


if __name__ == "__main__":
    main()