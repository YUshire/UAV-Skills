#!/usr/bin/env python3
"""阶段 4（拼接打分 → 输出打分）：增量追加打分结果字段。

严格保留阶段 1–3 的全部字段（含表格原字段、纯净 SFT messages、tools、input），
按唯一键顺序匹配打分记录（优先 session_key -> _row_index -> q_id，避免多表或单表内 case_id 重号覆盖），
并将评审模型的标准 JSON 输出增量写入 record["answer"]（可通过 --answer-field 自定义），
同时默认解析附加 scores / avg_score / critical_violations 便于下游直接按分过滤。

用法示例：
  python3 attach_reward_outputs.py data/chat_output_traces_sft.jsonl \
    --scores data/score_results_deepseek.jsonl \
    -o data/chat_output_traces_sft_scored.jsonl
"""

from __future__ import annotations

import argparse
import json
import tempfile
from pathlib import Path
from typing import Any

from convert_traces_to_sft import read_records

INTERNAL_SCORE_META_KEYS = {"q_id", "session_key", "_row_index", "_rm_note", "_rm_usage"}


def load_scores(path: Path) -> tuple[dict[str, dict[str, Any]], dict[int, dict[str, Any]], dict[str, dict[str, Any]]]:
    """同时建立 session_key、_row_index、q_id 三级索引（优先用唯一键，兼容旧版仅含 q_id 的文件）。"""
    by_session: dict[str, dict[str, Any]] = {}
    by_row_index: dict[int, dict[str, Any]] = {}
    by_qid: dict[str, dict[str, Any]] = {}
    for line_number, obj in read_records(path):
        skey = obj.get("session_key")
        if isinstance(skey, str) and skey.strip():
            by_session[skey.strip()] = obj
        ridx = obj.get("_row_index")
        if isinstance(ridx, int):
            by_row_index[ridx] = obj
        qid = obj.get("q_id")
        if qid is not None and str(qid).strip():
            by_qid[str(qid)] = obj
        if not (skey or isinstance(ridx, int) or qid is not None):
            raise ValueError(f"{path} 第 {line_number} 行缺少 session_key / _row_index / q_id")
    return by_session, by_row_index, by_qid


def extract_summary(score_obj: dict[str, Any]) -> tuple[dict[str, Any], float | None, list[str]]:
    flat_scores: dict[str, Any] = {}
    nums: list[int] = []
    for section in ("process_dimensions", "terminal_dimensions"):
        dims = score_obj.get(section)
        if isinstance(dims, dict):
            for k, v in dims.items():
                sc = v.get("score") if isinstance(v, dict) else v
                flat_scores[k] = sc
                if type(sc) is int:
                    nums.append(sc)
    avg = round(sum(nums) / len(nums), 4) if nums else None
    crit = score_obj.get("critical_violations")
    violations = list(crit) if isinstance(crit, list) else []
    return flat_scores, avg, violations


def attach_file(
    input_path: Path,
    scores_path: Path,
    output_path: Path,
    answer_field: str = "answer",
    with_flat_fields: bool = True,
) -> tuple[int, int]:
    if output_path.resolve() in {input_path.resolve(), scores_path.resolve()}:
        raise ValueError("输出文件不能覆盖输入文件或打分文件")

    by_session, by_row_index, by_qid = load_scores(scores_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    total = 0
    matched = 0
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=output_path.parent, delete=False
        ) as target:
            temp_path = Path(target.name)
            for row_idx, (_, record) in enumerate(read_records(input_path), 1):
                score_obj = None
                skey = record.get("session_key")
                if isinstance(skey, str) and skey.strip() and skey.strip() in by_session:
                    score_obj = by_session[skey.strip()]
                elif row_idx in by_row_index:
                    score_obj = by_row_index[row_idx]
                else:
                    qid = str(record.get("q_id", ""))
                    if qid:
                        score_obj = by_qid.get(qid)

                if score_obj is not None:
                    pure_answer = {k: v for k, v in score_obj.items() if k not in INTERNAL_SCORE_META_KEYS}
                    record[answer_field] = json.dumps(pure_answer, ensure_ascii=False)
                    if with_flat_fields:
                        flat_scores, avg_score, violations = extract_summary(pure_answer)
                        record["scores"] = flat_scores
                        record["avg_score"] = avg_score
                        record["critical_violations"] = violations
                    matched += 1
                target.write(json.dumps(record, ensure_ascii=False) + "\n")
                total += 1
        temp_path.chmod(0o644)
        temp_path.replace(output_path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
    return total, matched


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="阶段 2 SFT JSONL（*_sft.jsonl，也兼容含 input 字段的 *_sft_reward*.jsonl）")
    parser.add_argument("--scores", type=Path, required=True, help="打分结果 JSONL（优先按 session_key / _row_index 对齐）")
    parser.add_argument("-o", "--output", type=Path, default=None, help="输出文件（默认：<文件名>_scored.jsonl）")
    parser.add_argument("--answer-field", default="answer", help="增量写入的打分输出字段名（默认：answer）")
    parser.add_argument(
        "--answer-only",
        action="store_true",
        help="仅增量写入 answer 字段，不额外写入 scores/avg_score/critical_violations 便捷字段",
    )
    args = parser.parse_args()
    output_path = args.output or args.input.with_name(f"{args.input.stem}_scored.jsonl")
    try:
        total, matched = attach_file(
            args.input,
            args.scores,
            output_path,
            answer_field=args.answer_field,
            with_flat_fields=not args.answer_only,
        )
    except (OSError, ValueError) as exc:
        parser.exit(1, f"合并失败：{exc}\n")
    print(f"已写入 {total} 条记录（成功合并打分 {matched}/{total}）-> {output_path}")


if __name__ == "__main__":
    main()
