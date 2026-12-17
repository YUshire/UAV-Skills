#!/usr/bin/env python3
"""只读核验 1216 账本和已合并结果。可选 --qid 查单题，--xlsx 导出独立明细。"""
import argparse
from collections import Counter
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from resume_1216 import FILES, rm

NOTES = {
    "bumped_max_tokens_to_20480": "扩容后出分",
    "fallback_disable_thinking": "关思考兜底",
    "fallback_disable_thinking_on_400": "上下文错误后关思考",
    "fallback_disable_thinking_on_timeout": "超时后关思考",
    "retry_after_parse_error": "解析错误后重试",
}
FIELDS = ("模型", "批次", "输入序号", "题号", "打分状态", "总分", "过程分", "终局分",
          "最后一次重试标记", "原始评级", "合并评级", "合并检查", "账本行号", "账本文件", "会话标识", "备注")


def index(path):
    lookup = {}
    if path.exists():
        for i, obj in rm.read_records(path):
            key = rm.score_session_key(obj)
            if not key or key in lookup:
                raise ValueError(f"{path.name} 第 {i} 行会话标识缺失或重复")
            lookup[key] = i, obj
    return lookup


def inspect(source):
    ledger, merged = rm.resolve_batch_outputs(source)
    # 合并文件只在整份打分结束后原子写出。先读合并文件可避免与末尾写入交错。
    attached = index(merged)
    scores = index(ledger)
    batch = source.name.split("traces_", 1)[1].split("_", 1)[0]
    seen = set()
    for i, record in rm.read_records(source):
        key = rm.score_session_key(record)
        if not key or key in seen:
            raise ValueError(f"{source.name} 第 {i} 行会话标识缺失或重复")
        seen.add(key)
        line, score = scores.pop(key, (None, {}))
        _, result = attached.pop(key, (None, {}))
        note = score.get("_rm_note")
        status, reason = "待出分", ""
        if score:
            if score.get("_rm_error"):
                status, reason = "失败", "账本记录 _rm_error"
            elif (score.get("_row_index") != i or score.get("q_id") != record["q_id"]
                  or score.get("_rm_record_hash") != rm.score_record_hash(record)):
                status, reason = "需核查", "轨迹与账本不匹配"
            elif not rm.normalize_and_validate_score(score):
                status, reason = "需核查", "十维评分不完整"
            else:
                comp = rm.compute_composite_score(score, interruptions=record.get("interruptions"))
                if comp["final_score"] is None or any(score.get(k) != comp[k] for k in
                        ("P_score", "G_score", "final_score", "decision", "critical_violations")):
                    status, reason = "需核查", "分数或评级复算不一致"
                else:
                    status = "成功"
        check = "尚未合并"
        if result:
            if (status == "成功" and not result.get("_rm_error")
                    and result.get("q_id") == record["q_id"] and result.get("rm_decision") == score["decision"]
                    and all(result.get(k) == comp[k] for k in
                            ("scores", "final_score", "P_score", "G_score", "critical_violations"))):
                check = "一致"
            else:
                check = "需核查"
        elif merged.exists() and score:
            check = "需核查"
        tag = NOTES.get(note, note) if note else ("无标记" if score else "")
        yield (record["model"], batch, i, record["q_id"], status,
               *(score.get(k) if status == "成功" else None for k in ("final_score", "P_score", "G_score")),
               tag, score.get("decision"), result.get("decision"), check, line, ledger.name, key, reason)
    if scores or attached:
        raise ValueError(f"{source.name} 结果包含无对应输入的会话")


def export(path, rows, marked, timestamp):
    import xlsxwriter
    if path.suffix.lower() != ".xlsx" or path.exists():
        raise ValueError("请指定新的 .xlsx 文件，避免覆盖旧明细")
    with xlsxwriter.Workbook(path, {"strings_to_urls": False, "strings_to_formulas": False}) as book:
        title = book.add_format(dict(bg_color="#12344A", font_color="white", bold=True, font_size=13, valign="vcenter"))
        note = book.add_format(dict(bg_color="#E5F1F5", font_color="#254F65", valign="vcenter"))
        head = book.add_format(dict(bg_color="#1F6473", font_color="white", bold=True, valign="vcenter"))
        number = book.add_format(dict(num_format="0.0"))
        good = book.add_format(dict(bg_color="#DDF4E7", font_color="#116044"))
        warn = book.add_format(dict(bg_color="#FFF2DB", font_color="#8B4706"))
        for name, data in [("重试与兜底", marked), ("全部轨迹", rows)]:
            sheet = book.add_worksheet(name)
            sheet.hide_gridlines(2)
            sheet.freeze_panes(3, 4)
            sheet.set_row(0, 29)
            sheet.set_row(1, 24)
            sheet.set_row(2, 23)
            counts = Counter(row[4] for row in data)
            sheet.merge_range(0, 0, 0, 11, f"1216  |  {name}    {timestamp}    " +
                              "    ".join(f"{key} {counts[key]}" for key in ("成功", "失败", "待出分", "需核查")), title)
            sheet.merge_range(1, 0, 1, 11, "打分状态与评级分开看。REJECT 也可以成功出分。账本只保留最后一次重试标记，运行中行号可能变化。", note)
            sheet.write_row(2, 0, FIELDS, head)
            for col, width in enumerate((26, 12, 13, 34, 14, 10, 11, 11, 24, 26, 26, 15, 13, 60, 46, 32)):
                sheet.set_column(col, col, width, number if 5 <= col <= 7 else None)
            for idx, row in enumerate(data, 3):
                sheet.write_row(idx, 0, row)
                sheet.write(idx, 4, row[4], good if row[4] == "成功" else warn)
            sheet.autofilter(2, 0, len(data) + 2, len(FIELDS) - 1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--qid")
    parser.add_argument("--xlsx", type=Path)
    args = parser.parse_args()
    timestamp = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S")
    rows = [row for source in FILES for row in inspect(source)]
    marked = [row for row in rows if row[8] and row[8] != "无标记"]
    print(timestamp, "总计", len(rows), dict(Counter(row[4] for row in rows)), dict(Counter(row[11] for row in rows)))
    print("有标记", len(marked), dict(Counter((row[8], row[4]) for row in marked)))
    print("有标记且评级为 REJECT", sum(row[9] == "REJECT" for row in marked))
    for row in rows:
        if row[3] == args.qid or row[4] in ("失败", "需核查") or row[11] == "需核查":
            print(dict(zip(FIELDS, row)))
    if args.xlsx:
        export(args.xlsx, rows, marked, timestamp)


if __name__ == "__main__":
    main()
