#!/usr/bin/env python3
"""Generate a clean multi-sheet Excel evaluation summary adapted from V2_ai_assistant_打分结果统计.xlsx.

Unavailable scores contribute 0.0 to the test averages.
"""
from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

SCRIPT_DIR = Path(__file__).resolve().parent
DATA_DIR = SCRIPT_DIR / "data"

MODELS = [
    ("Qwen3.5-4B-uav-v4 (ckpt-220)", DATA_DIR / "chat_output_traces_qwen35_4b_uav_v4_sft_scored.jsonl"),
    ("Qwen3.5-4B-uav-v3 (ckpt-290)", DATA_DIR / "chat_output_traces_qwen35_4b_uav_v3_sft_scored.jsonl"),
    ("Qwen3.5-4B-uav-v2 (ckpt-280)", DATA_DIR / "chat_output_traces_qwen35_4b_uav_v2_sft_scored.jsonl"),
    ("Qwen3.5-4B-uav-v1 (ckpt-200)", DATA_DIR / "chat_output_traces_qwen35_4b_uav_v1_sft_scored.jsonl"),
]
BASE_MODEL = ("Qwen3.5-4B (Base)", DATA_DIR / "chat_output_traces_qwen35_4b_base_sft_scored.jsonl")
QWEN27B_NAME = "Qwen3.8-27B (历史评分)"
DS_NAME = "DeepSeek-V4-Flash-0731 (历史评分)"
QWEN27B_SOURCES = [
    DATA_DIR / "test_qwen_150.jsonl",
    DATA_DIR / "Qwen27b_scored（全量）.jsonl",
    DATA_DIR / "chat_output_traces_sft_scored.jsonl",
]
OUT_XLSX = DATA_DIR / "UAV_Qwen35_4B_v1_v4_打分结果统计.xlsx"
OUT_WITH_27B = DATA_DIR / "UAV_Qwen35_4B_v1_v4_与27B_打分结果统计.xlsx"
DS_SOURCE = DATA_DIR / "chat_output_traces_sft_scored_ds41"
OUT_WITH_DS = DATA_DIR / "UAV_Qwen35_4B_v1_v4_与27B及DeepSeek_打分结果统计.xlsx"

# Styling
THIN = Side(style="thin", color="D0D7DE")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
HDR_FILL = PatternFill("solid", fgColor="1F4E78")
SUB_FILL = PatternFill("solid", fgColor="D9E1F2")
ALT_FILL = PatternFill("solid", fgColor="F7F9FC")
LOW_FILL = PatternFill("solid", fgColor="FCE4D6")
HDR_FONT = Font(name="Microsoft YaHei", size=10, bold=True, color="FFFFFF")
SUB_FONT = Font(name="Microsoft YaHei", size=10, bold=True, color="1F4E78")
BODY_FONT = Font(name="Microsoft YaHei", size=10, color="111111")
BOLD_FONT = Font(name="Microsoft YaHei", size=10, bold=True, color="111111")
CENTER = Alignment(horizontal="center", vertical="center", wrap_text=True)
LEFT = Alignment(horizontal="left", vertical="center", wrap_text=False)


def read_jsonl(p: Path) -> list[dict[str, Any]]:
    with p.open(encoding="utf-8") as source:
        return [json.loads(line) for line in source if line.strip()]


def question_key(record: dict[str, Any]) -> tuple[str, str]:
    return str(record.get("q_id") or ""), str(record.get("q") or "").strip()


def load_historical_scores(
    source: Path, model_id: str, questions: list[dict[str, Any]], fallback_model: str | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Use the original scored record for each question in the test set."""
    requested = {question_key(record) for record in questions}
    question_texts = {question for _, question in requested}
    question_ids = {qid for qid, _ in requested}
    by_key = defaultdict(list)
    by_text = defaultdict(list)
    by_id = defaultdict(list)
    with source.open(encoding="utf-8-sig") as stream:
        for line in stream:
            if not line.strip():
                continue
            record = json.loads(line)
            key = question_key(record)
            actual_model = record.get("model")
            if actual_model != model_id and not (fallback_model and actual_model == fallback_model):
                continue
            if key[0] in question_ids:
                by_id[key[0]].append(record)
            if key[1] in question_texts:
                by_key[key].append(record)
                by_text[key[1]].append(record)

    aligned = []
    fallback_count = 0
    for question in questions:
        key = question_key(question)
        same_source = [
            row for row in by_id[key[0]]
            if question["source"] and row.get("source") == question["source"]
            and row.get("slots") == question["slots"]
        ]
        matches = by_key.get(key) or by_text.get(key[1]) or same_source
        preferred = [row for row in matches if row.get("model") == model_id]
        matches = preferred or matches
        if len(matches) != 1 or matches[0].get("final_score") is None:
            raise ValueError(f"{source} 中 {key[0]} 没有唯一可用的历史分数")
        row = matches[0]
        fallback_count += row["model"] != model_id
        aligned.append(norm_record(dict(
            row, **{field: question.get(field) for field in ("q_id", "q", "sheet", "difficulty", "structure_type")}
        )))
    return aligned, fallback_count


def norm_record(r: dict[str, Any]) -> dict[str, Any]:
    """Normalize the scoring fields and count failed evaluations as zero."""
    fs = r.get("final_score")
    unscored = fs is None
    score = 0.0 if unscored else float(fs)
    dec = "REJECT" if unscored else str(r.get("decision") or "REJECT")
    excellent = (not unscored) and dec == "ACCEPT" and score >= 90.0
    full100 = (not unscored) and dec == "ACCEPT" and score == 100.0
    sh = str(r.get("sheet") or "UNKNOWN")
    is_null = sh in ("null-250", "null-人工-350")
    st = str(r.get("structure_type") or "")
    if is_null:
        macro = "负例拦截(null)"
    elif st == "单机单位置":
        macro = "单机单任务"
    elif st == "单机多任务":
        macro = "单机多任务"
    elif st == "多机单位置":
        macro = "两机单任务"
    elif st == "多机多任务":
        macro = "两机多任务"
    elif st.startswith(("3机", "4机", "5机")):
        macro = "3-5机编队/分工"
    else:
        macro = "其他"
    msgs = r.get("messages") or []
    chars = sum(len(str(m.get("content") or "")) for m in msgs)
    tcs = sum(1 for m in msgs if m.get("role") == "tool_call")
    return {
        "q_id": str(r.get("q_id") or ""),
        "q": str(r.get("q") or "").strip(),
        "source": r.get("source"),
        "slots": r.get("slots"),
        "sheet": sh,
        "difficulty": str(r.get("difficulty") or "未标注"),
        "is_null": is_null,
        "macro": macro,
        "unscored": unscored,
        "score": score,
        "P_score": 0.0 if unscored else float(r.get("P_score") or 0.0),
        "G_score": 0.0 if unscored else float(r.get("G_score") or 0.0),
        "scores": r.get("scores") or {},
        "decision": dec,
        "excellent": excellent,
        "full100": full100,
        "has_cv": bool(r.get("critical_violations")),
        "has_rf": bool(r["rule_flags"]) if "rule_flags" in r else None,
        "chars": chars,
        "tcs": tcs,
    }


def agg(rows: list[dict[str, Any]]) -> tuple[float, float]:
    if not rows:
        return 0.0, 0.0
    avg = sum(r["score"] for r in rows) / len(rows)
    exc = sum(1 for r in rows if r["excellent"]) / len(rows)
    return round(avg, 2), round(exc, 4)


def style_range(ws, r1, c1, r2, c2, font=None, fill=None, align=None, num_fmt=None):
    for r in range(r1, r2 + 1):
        for c in range(c1, c2 + 1):
            cell = ws.cell(r, c)
            cell.border = BORDER
            if font:
                cell.font = font
            if fill:
                cell.fill = fill
            if align:
                cell.alignment = align
            if num_fmt:
                cell.number_format = num_fmt


def autofit(ws, min_w=10, max_w=46):
    for col in ws.columns:
        col_letter = get_column_letter(col[0].column)
        best = min_w
        for cell in col:
            v = cell.value
            if v is None:
                continue
            s = str(v)
            # CJK characters ~2 width
            w = sum(2 if ord(ch) > 127 else 1 for ch in s) + 3
            if w > best:
                best = w
        ws.column_dimensions[col_letter].width = min(best, max_w)


def write_two_level_sheet(
    wb: openpyxl.Workbook,
    title: str,
    model_data: list[tuple[str, list[dict[str, Any]]]],
    groups: list[tuple[str, Any]],  # (label, predicate_fn)
) -> None:
    ws = wb.create_sheet(title)
    start_row, subheader = 1, 2
    ws.cell(start_row, 1, "模型名称")
    ws.merge_cells(start_row=start_row, start_column=1, end_row=subheader, end_column=1)
    style_range(ws, start_row, 1, subheader, 1, font=HDR_FONT, fill=HDR_FILL, align=CENTER)

    col = 2
    for label, pred in groups:
        cnt = sum(1 for r in model_data[0][1] if pred(r))
        ws.cell(start_row, col, f"{label} ({cnt})")
        ws.merge_cells(start_row=start_row, start_column=col, end_row=start_row, end_column=col + 1)
        ws.cell(subheader, col, "平均分")
        ws.cell(subheader, col + 1, "优秀率")
        style_range(ws, start_row, col, start_row, col + 1, font=HDR_FONT, fill=HDR_FILL, align=CENTER)
        style_range(ws, subheader, col, subheader, col + 1, font=SUB_FONT, fill=SUB_FILL, align=CENTER)
        col += 2

    for idx, (mname, rows) in enumerate(model_data, start=subheader + 1):
        ws.cell(idx, 1, mname)
        fill = ALT_FILL if idx % 2 == 0 else None
        style_range(ws, idx, 1, idx, 1, font=BOLD_FONT, fill=fill, align=LEFT)
        c = 2
        for _, pred in groups:
            sub = [r for r in rows if pred(r)]
            avg, exc = agg(sub) if sub else (None, None)
            ws.cell(idx, c, avg)
            ws.cell(idx, c + 1, exc)
            style_range(ws, idx, c, idx, c, font=BODY_FONT, fill=fill, align=CENTER, num_fmt="0.00")
            style_range(ws, idx, c + 1, idx, c + 1, font=BODY_FONT, fill=fill, align=CENTER, num_fmt="0.0%")
            c += 2

    ws.row_dimensions[start_row].height = 24
    ws.row_dimensions[subheader].height = 20
    ws.freeze_panes = "B3"
    autofit(ws)


def write_overview_tables(ws, start_row, model_data) -> None:
    headers1 = [
        "模型名称", "总数", "平均分", "优秀数(>=90)",
        "优秀率", "满分100数", "满分率", "ACCEPT数", "CAUTION数", "REJECT数",
        "致命红线数", "规则违例数", "平均字符", "平均调用",
    ]
    for c, h in enumerate(headers1, 1):
        ws.cell(start_row, c, h)
    style_range(ws, start_row, 1, start_row, len(headers1), font=HDR_FONT, fill=HDR_FILL, align=CENTER)

    for idx, (mname, rows) in enumerate(model_data, start=start_row + 1):
        n = len(rows)
        avg, exc = agg(rows)
        exc_n = sum(1 for r in rows if r["excellent"])
        f100_n = sum(1 for r in rows if r["full100"])
        acc_n = sum(1 for r in rows if r["decision"] == "ACCEPT")
        cau_n = sum(1 for r in rows if r["decision"] == "ACCEPT_WITH_CAUTION")
        rej_n = sum(1 for r in rows if r["decision"].startswith("REJECT"))
        cv_n = sum(1 for r in rows if r["has_cv"])
        rule_flags = [r["has_rf"] for r in rows if r["has_rf"] is not None]
        rf_n = sum(rule_flags) if rule_flags else None
        avg_ch = round(sum(r["chars"] for r in rows) / n)
        avg_tc = round(sum(r["tcs"] for r in rows) / n, 2)
        vals = [
            mname, n, avg, exc_n, exc, f100_n, round(f100_n / n, 4),
            acc_n, cau_n, rej_n, cv_n, rf_n, avg_ch, avg_tc,
        ]
        fill = ALT_FILL if idx % 2 == 1 else None
        for c, v in enumerate(vals, 1):
            ws.cell(idx, c, v)
            nf = "0.00" if c in (3, 14) else ("0.0%" if c in (5, 7) else ("#,##0" if c == 13 else None))
            style_range(ws, idx, c, idx, c, font=(BOLD_FONT if c in (1, 3, 5) else BODY_FONT), fill=fill, align=(LEFT if c == 1 else CENTER), num_fmt=nf)

    # 10-dimension breakdown
    r0 = start_row + len(model_data) + 3
    dims = ["P1", "P2", "P3", "P4", "P5", "G1", "G2", "G3", "G4", "G5"]
    headers2 = ["模型名称（10维度均值，溢出记0）", "P_score均分", "G_score均分"] + dims
    for c, h in enumerate(headers2, 1):
        ws.cell(r0, c, h)
    style_range(ws, r0, 1, r0, len(headers2), font=HDR_FONT, fill=HDR_FILL, align=CENTER)

    for offset, (mname, rows) in enumerate(model_data, start=1):
        rr = r0 + offset
        n = len(rows)
        p_avg = round(sum(r["P_score"] for r in rows) / n, 2)
        g_avg = round(sum(r["G_score"] for r in rows) / n, 2)
        d_avgs = []
        for d in dims:
            vals_d = [0 if r["unscored"] else r["scores"].get(d) for r in rows]
            vals_int = [v for v in vals_d if isinstance(v, int)]
            d_avgs.append(round(sum(vals_int) / len(vals_int), 2) if vals_int else 0.0)
        vals = [mname, p_avg, g_avg] + d_avgs
        fill = ALT_FILL if offset % 2 == 0 else None
        for c, v in enumerate(vals, 1):
            ws.cell(rr, c, v)
            style_range(ws, rr, c, rr, c, font=(BOLD_FONT if c == 1 else BODY_FONT), fill=fill, align=(LEFT if c == 1 else CENTER), num_fmt=("0.00" if c > 1 else None))

    ws.row_dimensions[start_row].height = 24
    ws.row_dimensions[r0].height = 24


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--qwen27b-scores", type=Path, help="历史 27B 带分 JSONL，可为全量账本合并产物")
    parser.add_argument("--ds-scores", type=Path, help="历史 DeepSeek-V4-Flash-0731 带分 JSONL")
    parser.add_argument("--output", type=Path, help="统计工作簿路径")
    args = parser.parse_args()

    test_path = SCRIPT_DIR.parent.parent / "queries" / "test_150.jsonl"
    questions = read_jsonl(test_path if test_path.is_file() else MODELS[0][1])
    base_rows = [norm_record(row) for row in questions]
    if len({question_key(row) for row in base_rows}) != len(base_rows):
        parser.error("基准测试集中有重复题目")

    local_models = list(MODELS)
    short_names = [name.split()[0].removeprefix("Qwen3.5-4B-uav-") for name, _ in MODELS]
    if BASE_MODEL[1].is_file():
        local_models.append(BASE_MODEL)
        short_names.append("Base")

    model_data = []
    for name, path in local_models:
        scored = {question_key(row): norm_record(row) for row in read_jsonl(path)}
        model_data.append((name, [scored.get(question_key(row), row) for row in base_rows]))

    qwen_source = args.qwen27b_scores or next((path for path in QWEN27B_SOURCES if path.is_file()), None)
    ds_source = args.ds_scores or (DS_SOURCE if DS_SOURCE.is_file() else None)
    default_output = OUT_WITH_27B if qwen_source else OUT_XLSX
    if ds_source:
        default_output = OUT_WITH_DS if qwen_source else OUT_WITH_DS.with_name(
            OUT_WITH_DS.name.replace("27B及", "")
        )
    output = args.output or default_output
    for name, model_id, source, fallback_model in (
        (QWEN27B_NAME, "Qwen3.8-27B", qwen_source, "DeepSeek-V4.1-Flash"),
        (DS_NAME, "DeepSeek-V4-Flash-0731", ds_source, None),
    ):
        if source is None:
            continue
        try:
            rows, fallback_count = load_historical_scores(source, model_id, questions, fallback_model)
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
        if fallback_count:
            name = f"{model_id}（含 {fallback_count} 条 DS 补跑）"
        short_names.append("27B" if fallback_model else "DS")
        model_data.append((name, rows))

    wb = openpyxl.Workbook()

    # =========================================================================
    # Sheet 1: 总览 (Global KPIs + 10-Dimension Breakdown)
    # =========================================================================
    ws = wb.active
    ws.title = "总览"
    write_overview_tables(ws, 1, model_data)
    ws.freeze_panes = "B2"
    autofit(ws)

    # =========================================================================
    # Sheet 2: 宏观任务维度
    # =========================================================================
    macro_order = ["单机单任务", "单机多任务", "两机单任务", "两机多任务", "3-5机编队/分工", "负例拦截(null)"]
    write_two_level_sheet(
        wb,
        "宏观任务维度",
        model_data,
        [("综合", lambda r: True)] + [(m, (lambda m=m: lambda r: r["macro"] == m)()) for m in macro_order],
    )

    # =========================================================================
    # Sheet 3: 难度维度
    # =========================================================================
    diff_order = ["简", "中", "难", "扩展"]
    write_two_level_sheet(
        wb,
        "难度维度",
        model_data,
        [("综合", lambda r: True)] + [(d, (lambda d=d: lambda r: r["difficulty"] == d)()) for d in diff_order],
    )

    # =========================================================================
    # Sheet 4: normal与null维度
    # =========================================================================
    write_two_level_sheet(
        wb,
        "normal与null维度",
        model_data,
        [
            ("综合", lambda r: True),
            ("normal正常规划", lambda r: not r["is_null"]),
            ("null负例总计", lambda r: r["is_null"]),
            ("null-250", lambda r: r["sheet"] == "null-250"),
            ("null-人工-350", lambda r: r["sheet"] == "null-人工-350"),
        ],
    )

    # =========================================================================
    # Sheet 5: 15业务表细分
    # =========================================================================
    sheet_counts = Counter(r["sheet"] for r in model_data[0][1])
    sheet_order = [sh for sh, _ in sheet_counts.most_common()]
    write_two_level_sheet(
        wb,
        "15业务表细分",
        model_data,
        [("综合", lambda r: True)] + [(sh, (lambda sh=sh: lambda r: r["sheet"] == sh)()) for sh in sheet_order],
    )

    # =========================================================================
    # Sheet 6: 逐题明细(150题)
    # =========================================================================
    ws_d = wb.create_sheet(f"逐题明细({len(base_rows)}题)")
    det_hdr = ["序号", "q_id", "业务表", "宏观结构", "难度", "类型"]
    score_columns = set()
    for short_name in short_names:
        score_columns.add(len(det_hdr) + 1)
        det_hdr += [f"{short_name}_分数", f"{short_name}_决裁"]
    mean_column = len(det_hdr) + 1
    det_hdr += [f"{len(model_data)}模型均分", "未达标版本数", "用户指令 q"]
    for c, h in enumerate(det_hdr, 1):
        ws_d.cell(1, c, h)
    style_range(ws_d, 1, 1, 1, len(det_hdr), font=HDR_FONT, fill=HDR_FILL, align=CENTER)

    for idx, question in enumerate(base_rows, start=2):
        vals = [idx - 1, question["q_id"], question["sheet"], question["macro"], question["difficulty"],
                "null" if question["is_null"] else "normal"]
        scores = []
        below_threshold = 0
        for _, rows in model_data:
            record = rows[idx - 2]
            vals += [record["score"], record["decision"]]
            scores.append(record["score"])
            below_threshold += not record["excellent"]
        vals += [round(sum(scores) / len(scores), 2), below_threshold, question["q"][:120]]
        row_fill = ALT_FILL if idx % 2 == 1 else None
        for c, v in enumerate(vals, 1):
            ws_d.cell(idx, c, v)
            is_low_score = c in score_columns and isinstance(v, (int, float)) and v < 60
            cell_fill = LOW_FILL if is_low_score else row_fill
            align = LEFT if c in (2, 3, len(det_hdr)) else CENTER
            nf = "0.00" if c in score_columns or c == mean_column else None
            style_range(ws_d, idx, c, idx, c, font=BODY_FONT, fill=cell_fill, align=align, num_fmt=nf)

    ws_d.freeze_panes = "G2"
    ws_d.row_dimensions[1].height = 24
    autofit(ws_d, max_w=50)

    output.parent.mkdir(parents=True, exist_ok=True)
    wb.save(output)
    print(f"OK: generated {output} with sheets={wb.sheetnames}")

    # Print quick console verification table
    for mname, rows in model_data:
        avg, exc = agg(rows)
        norm_avg, norm_exc = agg([r for r in rows if not r["is_null"]])
        null_avg, null_exc = agg([r for r in rows if r["is_null"]])
        print(f"  {mname:<30} | {len(rows)}题 | 综合={avg:5.2f} ({exc*100:4.1f}%) | normal={norm_avg:5.2f} ({norm_exc*100:4.1f}%) | null={null_avg:5.2f} ({null_exc*100:4.1f}%)")


if __name__ == "__main__":
    main()
