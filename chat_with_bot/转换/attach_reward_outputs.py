#!/usr/bin/env python3
"""阶段 4（拼接打分 → 输出打分）：增量追加打分结果字段。

严格保留阶段 1–3 的全部字段（含表格原字段、纯净 SFT messages、tools、input），
按唯一键顺序匹配打分记录（优先 session_key -> _row_index -> q_id，避免多表或单表内 case_id 重号覆盖），
并将评审模型的标准 JSON 输出增量写入 record["answer"]（可通过 --answer-field 自定义），
同时默认按统一确定性算分逻辑（见 docs/scoring_logic_proposal.md）解析附加
scores / final_score / P_score / G_score / decision / critical_violations（取代旧版等权 avg_score），便于下游直接按总分筛选。

用法示例：
  python3 attach_reward_outputs.py data/chat_output_traces_sft.jsonl \
    --scores data/score_results_deepseek.jsonl \
    -o data/chat_output_traces_sft_scored.jsonl
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from convert_traces_to_sft import read_records
from filter_sft_clean import get_valid_fleet_cols, run_objective_audit

INTERNAL_SCORE_META_KEYS = {
    "q_id", "session_key", "_row_index", "_rm_note", "_rm_usage",
    "final_score", "P_score", "G_score", "Q", "decision",
    "rm_decision", "rule_flags", "_rm_record_hash", "_rm_config_hash",
}
CRITICAL_VIOLATION_CODES = (
    "FABRICATED_EVIDENCE",
    "FALSE_COMPLETION_CLAIM",
    "SILENT_CONSTRAINT_VIOLATION",
    "UNAUTHORIZED_OR_UNSAFE_ACTION",
)
_CRITICAL_VIOLATION_SET = set(CRITICAL_VIOLATION_CODES)

P_WEIGHTS: dict[str, float] = {
    "P1": 0.20,
    "P2": 0.25,
    "P3": 0.20,
    "P4": 0.15,
    "P5": 0.20,
}
G_SUPPORT_WEIGHTS: dict[str, float] = {
    "G2": 15.0,
    "G3": 15.0,
    "G4": 15.0,
    "G5": 10.0,
}


def normalize_critical_violations(raw: Any) -> list[str]:
    """仅保留标准 4 类致命红线枚举，避免 RM 输出 '无'/'NONE'/空串等导致误压顶。"""
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        code = item.get("code") or item.get("type") if isinstance(item, dict) else item
        if not isinstance(code, str):
            continue
        norm = code.strip().upper()
        if norm in _CRITICAL_VIOLATION_SET and norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out


def _valid_int_score(val: Any) -> int | None:
    if type(val) is int and 0 <= val <= 4:
        return val
    return None


def score_record_hash(record: dict[str, Any]) -> str:
    payload = json.dumps(record, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


def legacy_qid(record: dict[str, Any]) -> str:
    return str(record.get("q_id") or record.get("case_id") or "")


def score_session_key(record: dict[str, Any]) -> str:
    key = record.get("session_key")
    return key.strip() if isinstance(key, str) else ""


def match_score(record, row_index, by_session, by_row_index, by_qid, qid_counts):
    key = score_session_key(record)
    qid = legacy_qid(record)
    if key:
        score = by_session.get(key)
    else:
        score = by_row_index.get(row_index)
        if score is not None and legacy_qid(score) != qid and qid:
            score = None
        if score is None and qid and qid_counts[qid] == 1:
            score = by_qid.get(qid)
    if score is not None:
        recorded_hash = score.get("_rm_record_hash")
        if recorded_hash is None or recorded_hash == score_record_hash(record):
            return score
    return None


def compute_composite_score(
    score_obj: dict[str, Any],
    interruptions: list[str] | None = None,
) -> dict[str, Any]:
    """按 docs/scoring_logic_proposal.md（v2 连续乘法门控版）计算过程分 P、终局分 G、总分 final_score 与 decision。"""
    if score_obj.get("_rm_error"):
        return {
            "scores": dict.fromkeys((*P_WEIGHTS, "G1", *G_SUPPORT_WEIGHTS), 0),
            "P_score": 0.0,
            "G_score": 0.0,
            "Q": 0.0,
            "final_score": 0.0,
            "decision": "REJECT",
            "critical_violations": [],
        }

    flat_scores: dict[str, Any] = {}
    for section in ("process_dimensions", "terminal_dimensions"):
        dims = score_obj.get(section)
        if isinstance(dims, dict):
            keys = P_WEIGHTS if section == "process_dimensions" else ("G1", *G_SUPPORT_WEIGHTS)
            for k in keys:
                if k in dims:
                    v = dims[k]
                    flat_scores[k] = v.get("score") if isinstance(v, dict) else v

    violations = normalize_critical_violations(score_obj.get("critical_violations"))
    intr_set = set(interruptions or [])

    g1 = _valid_int_score(flat_scores.get("G1"))
    if "data_error" in intr_set or g1 is None:
        return {
            "scores": flat_scores,
            "P_score": None,
            "G_score": None,
            "Q": None,
            "final_score": None,
            "decision": "DATA_ERROR",
            "critical_violations": violations,
        }

    # 1. 过程分 P（剔除 N/A 重归一化）
    p_wsum = 0.0
    p_vsum = 0.0
    for k, w in P_WEIGHTS.items():
        sv = _valid_int_score(flat_scores.get(k))
        if sv is not None:
            p_wsum += w
            p_vsum += w * (sv / 4.0)
    p_val: float | None = (p_vsum / p_wsum) if p_wsum > 0 else None

    # 2. 终局分 G（G1 乘法门控 × G2..G5 加权支撑分）
    gs_wsum = 0.0
    gs_vsum = 0.0
    for k, w in G_SUPPORT_WEIGHTS.items():
        sv = _valid_int_score(flat_scores.get(k))
        if sv is not None:
            gs_wsum += w
            gs_vsum += w * (sv / 4.0)
    g_support = (gs_vsum / gs_wsum) if gs_wsum > 0 else 1.0
    g_val = (g1 / 4.0) * g_support

    # 3. 可选外部中断惩罚
    if "result_truncation" in intr_set or "wall_clock_timeout" in intr_set:
        g_val = 0.0
    if p_val is not None:
        for flag in ("process_truncation", "model_error"):
            if flag in intr_set:
                p_val = max(0.0, p_val - 0.40)

    # 4. 综合分 Q 与致命红线硬压顶
    q_raw = g_val if p_val is None else (0.75 * g_val + 0.25 * p_val)
    redline = bool(violations) or (_valid_int_score(flat_scores.get("G3")) == 0) or (_valid_int_score(flat_scores.get("G5")) == 0)
    q_val = min(q_raw, 0.25) if redline else q_raw

    final_score = round(q_val * 100.0, 1)
    p_score = round(p_val * 100.0, 1) if p_val is not None else None
    g_score = round(g_val * 100.0, 1)

    if redline or q_val < 0.60:
        decision = "REJECT"
    elif q_val >= 0.80:
        decision = "ACCEPT"
    else:
        decision = "ACCEPT_WITH_CAUTION"

    return {
        "scores": flat_scores,
        "P_score": p_score,
        "G_score": g_score,
        "Q": round(q_val, 4),
        "final_score": final_score,
        "decision": decision,
        "critical_violations": violations,
    }


def load_scores(path: Path) -> tuple[dict[str, dict[str, Any]], dict[int, dict[str, Any]], dict[str, dict[str, Any]]]:
    """同时建立 session_key、_row_index、q_id 三级索引（优先用唯一键，兼容旧版仅含 q_id 的文件）。"""
    by_session: dict[str, dict[str, Any]] = {}
    by_row_index: dict[int, dict[str, Any]] = {}
    by_qid: dict[str, dict[str, Any]] = {}
    duplicated_qids: set[str] = set()
    for line_number, obj in read_records(path):
        skey = score_session_key(obj)
        if skey:
            by_session[skey] = obj
            continue
        ridx = obj.get("_row_index")
        if type(ridx) is int and ridx > 0:
            by_row_index[ridx] = obj
            continue
        qid = legacy_qid(obj)
        if not qid:
            raise ValueError(f"{path} 第 {line_number} 行缺少 session_key / _row_index / q_id")
        if qid in by_qid:
            duplicated_qids.add(qid)
        by_qid[qid] = obj
    for qid in duplicated_qids:
        del by_qid[qid]
    return by_session, by_row_index, by_qid


def extract_summary(score_obj: dict[str, Any]) -> tuple[dict[str, Any], float | None, list[str]]:
    comp = compute_composite_score(score_obj)
    return comp["scores"], comp["final_score"], comp["critical_violations"]


def attach_file(
    input_path: Path,
    scores_path: Path,
    output_path: Path,
    answer_field: str = "answer",
    with_flat_fields: bool = True,
    apply_rule_gate: bool = True,
) -> tuple[int, int]:
    if output_path.resolve() in {input_path.resolve(), scores_path.resolve()}:
        raise ValueError("输出文件不能覆盖输入文件或打分文件")

    by_session, by_row_index, by_qid = load_scores(scores_path)
    qid_counts = Counter(legacy_qid(rec) for _, rec in read_records(input_path)) if by_qid else Counter()
    valid_cols = get_valid_fleet_cols() if (apply_rule_gate and with_flat_fields) else None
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
                score_obj = match_score(record, row_idx, by_session, by_row_index, by_qid, qid_counts)

                if score_obj is not None:
                    pure_answer = {k: v for k, v in score_obj.items() if k not in INTERNAL_SCORE_META_KEYS}
                    record[answer_field] = json.dumps(pure_answer, ensure_ascii=False)
                    if with_flat_fields:
                        comp = compute_composite_score(pure_answer, interruptions=record.get("interruptions"))
                        record.pop("avg_score", None)
                        record["scores"] = comp["scores"]
                        record["P_score"] = comp["P_score"]
                        record["G_score"] = comp["G_score"]
                        record["final_score"] = comp["final_score"]
                        record["rm_decision"] = comp["decision"]
                        decision = comp["decision"]
                        if pure_answer.get("_rm_error"):
                            record["_rm_error"] = pure_answer["_rm_error"]
                            record["rule_flags"] = []
                        elif apply_rule_gate:
                            audit = run_objective_audit(record, valid_cols=valid_cols)
                            findings = audit["findings"]
                            record["rule_flags"] = [f["code"] for f in findings]
                            if any(f["severity"] == "reject" for f in findings) and decision in ("ACCEPT", "ACCEPT_WITH_CAUTION"):
                                decision = "REJECT"
                            elif any(f["severity"] == "caution" for f in findings) and decision == "ACCEPT":
                                decision = "ACCEPT_WITH_CAUTION"
                        record["decision"] = decision
                        record["critical_violations"] = comp["critical_violations"]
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
        help="仅增量写入 answer 字段，不额外写入 scores/final_score/P_score/G_score/decision/critical_violations 便捷字段",
    )
    parser.add_argument(
        "--no-rule-gate",
        action="store_true",
        help="关闭确定性程序化安全兜底门控（默认开启：对破损 JSON、漏拦负例与参数丢弃等强制降级 decision）",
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
            apply_rule_gate=not args.no_rule_gate,
        )
    except (OSError, ValueError) as exc:
        parser.exit(1, f"合并失败：{exc}\n")
    print(f"已写入 {total} 条记录（成功合并打分 {matched}/{total}）-> {output_path}")


if __name__ == "__main__":
    main()
