"""Read-only offline delivery review. No command from a transcript is executed."""
import argparse
import json
from pathlib import Path
import re
from statistics import mean

import xlsxwriter
if __package__:
    from .delivery_review import DIAGONAL, review
else:
    from delivery_review import DIAGONAL, review


def analyze(path):
    seen = set()
    with path.open(encoding="utf-8") as stream:
        for line, raw in enumerate(stream, 1):
            if not raw.strip():
                continue
            x = json.loads(raw)
            key = x.get("session_key") or x["q_id"]
            if key in seen:
                raise ValueError(f"{path.name} 第 {line} 行会话重复")
            seen.add(key)
            q = x["q"]
            r = review(q, x.get("reply"), x["messages"])
            c = r["counts"]
            score = x.get("final_score")
            reasons = list(r["hold"])
            if (x.get("delivery_review") or {}).get("interrupted"):
                reasons.extend(x["delivery_review"]["hold"])
            # Lexical coverage only. Do not infer actual compliance from a keyword.
            kinds = set(re.findall(r"全速|慢速|巡航(?!速度不低于)", q))
            notes = []
            if ("fullspeed_drop" in (x.get("rule_flags") or [])
                    and re.search(r"最大速度不低于\d", q) and not re.search(r"全速|极速|最快速度", q)):
                notes.append("原全速标记疑似误读选机门槛")
            if r.get("pending"):
                notes.append("有待定项")
            if r["execution_promise"]:
                notes.append("有执行承诺")
            if r.get("speed_unverified"):
                notes.append("速度未独立核实")
            yield [x["q_id"], line, score, x.get("decision"), "、".join(x.get("critical_violations") or []),
                   "、".join(x.get("rule_flags") or []), int(len(kinds) >= 2), int(bool(DIAGONAL.search(q))),
                   int(bool(re.search(r"降至|降到|压低", q))), c.get("plan_calls", 0), c.get("invalid", 0),
                   c.get("blocked", 0), c.get("write_file", 0), c.get("edit_file", 0),
                   "暂缓" if reasons else "未拦截", "。".join(reasons), "、".join(notes)]


def write_report(output, paths):
    if output.exists() or output.suffix != ".xlsx":
        raise ValueError("请指定新的 .xlsx 文件，现有文件不会被覆盖")
    batches = []
    for path in paths:
        name = path.stem.removeprefix("chat_output_traces_").split("_")[0]
        rows = sorted(analyze(path), key=lambda row: re.sub(r"\d+", lambda m: m[0].zfill(10), row[0]))
        if not rows:
            raise ValueError(f"{path.name} 没有记录")
        batches.append((name, path.name, rows))
    with xlsxwriter.Workbook(output, {"strings_to_urls": False, "strings_to_formulas": False}) as book:
        heading = book.add_format({"bg_color": "#164058", "font_color": "#FFFFFF", "bold": True, "valign": "vcenter"})
        note = book.add_format({"bg_color": "#E2F1F2", "font_color": "#0C4F59", "valign": "vcenter"})
        wrap = book.add_format({"text_wrap": True, "valign": "vcenter"})
        alert = book.add_format({"bg_color": "#FDE9D4", "font_color": "#883C06"})

        def table(title, detail, labels, widths, rows, height):
            sheet = book.add_worksheet(title)
            sheet.hide_gridlines(2)
            sheet.freeze_panes(2, 2)
            sheet.merge_range(0, 0, 0, len(labels)-1, detail, note)
            sheet.set_row(0, 26)
            sheet.write_row(1, 0, labels, heading)
            sheet.set_row(1, 23)
            for i, width in enumerate(widths):
                sheet.set_column(i, i, width)
            for i, row in enumerate(rows, 2):
                sheet.set_row(i, height)
                sheet.write_row(i, 0, row, wrap)
            sheet.autofilter(1, 0, len(rows)+1, len(labels)-1)
            return sheet

        comparison = []
        for name, _, rows in batches:
            scores = [r[2] for r in rows if isinstance(r[2], (int, float))]
            comparison.append([name, len(rows), round(mean(scores), 2) if scores else None, scores.count(25),
                               *(sum(r[k] for r in rows) for k in (6, 7, 8)),
                               sum(r[10] > 0 for r in rows), sum(r[9] >= 4 for r in rows),
                               sum(r[14] == "暂缓" for r in rows)])
        table("批次对照", "历史评分保持原值。后六列按题计数，可重叠。暂缓代表证据待核，不代表判错或修复成功。",
              ["批次", "条数", "历史均分", "25 分", "多种速度用语", "斜向切入", "降高用语", "参数报错", "规划调用≥4", "回放暂缓"],
              [16, 10, 14, 12, 18, 14, 14, 14, 16, 16], comparison, 24)
        for n, (name, source, rows) in enumerate(batches, 1):
            sheet = table(f"{n} {name}"[:31], source + "    |    1 表示命中文本。未拦截不等于通过核验。原规则和自动复核分列。",
                          ["题号", "源行号", "原分", "原评级", "原红线", "原规则", "多速", "斜向", "降高", "规划调用", "无效参数", "受阻或不可行",
                           "写入", "编辑", "出口回放", "复核原因", "附注"],
                          [26, 10, 9, 18, 26, 21, 8, 8, 8, 11, 11, 16, 8, 8, 12, 65, 22], rows, 86 if len(rows) < 100 else 62)
            sheet.conditional_format(2, 2, len(rows)+1, 2, {"type": "cell", "criteria": "==", "value": 25, "format": alert})


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("files", nargs="+", type=Path)
    cli.add_argument("-o", required=True, type=Path)
    args = cli.parse_args()
    write_report(args.o, args.files)
