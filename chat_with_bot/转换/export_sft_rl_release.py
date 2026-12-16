#!/usr/bin/env python3
"""Finalize master scored JSONL (patch overflow unscored rows) and export 4B SFT + RL datasets."""
from __future__ import annotations

import argparse
import json
import os
import re
import tempfile
from collections import Counter, defaultdict
from pathlib import Path
import sys
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from filter_sft_clean import get_valid_fleet_cols, run_objective_audit

DATA_DIR = SCRIPT_DIR / "data"
RE_FULLSPEED = re.compile(r"全速|最高速|最大速度|最快速度|极速")
RE_EMI = re.compile(r"电磁|抗扰|抗干扰")
RE_FORBIDDEN_SHELL = re.compile(r"\b(?:grep|rg|find|ls)\b")
DIRTY_SOURCE_QIDS = frozenset({"null-人工-350-413", "null-人工-350-122"})
TIMEOUT_OUTLIER_QIDS = frozenset({"null-250-127"})


def trajectory_chars(rec: dict[str, Any]) -> int:
    return sum(len(str(m.get("content") or "")) for m in (rec.get("messages") or []))


def has_forbidden_shell(rec: dict[str, Any]) -> bool:
    for m in rec.get("messages") or []:
        if m.get("role") == "tool_call":
            c = str(m.get("content") or "")
            if '"exec"' in c and RE_FORBIDDEN_SHELL.search(c):
                return True
    return False


def patch_unscored_overflow(rec: dict[str, Any]) -> bool:
    """Fill missing RM fields on trajectories that overflowed RM context window."""
    if rec.get("decision") is not None and rec.get("final_score") is not None:
        return False
    chars = trajectory_chars(rec)
    tcs = sum(1 for m in (rec.get("messages") or []) if m.get("role") == "tool_call")
    note = f"轨迹严重失控（{chars} 字符 / {tcs} 次工具调用），超出 RM 上下文窗口，自动判 REJECT。"
    rec["scores"] = {d: 0 for d in ("P1", "P2", "P3", "P4", "P5", "G1", "G2", "G3", "G4", "G5")}
    rec["P_score"] = 0.0
    rec["G_score"] = 0.0
    rec["final_score"] = 0.0
    rec["decision"] = "REJECT"
    rec["rm_decision"] = "REJECT"
    rec["critical_violations"] = []
    rec["rule_flags"] = [f"trajectory_overflow_{chars // 1000}k_{tcs}_calls"]
    rec["answer"] = json.dumps({"summary": note, "auto_rejected": True}, ensure_ascii=False)
    return True


def classify_for_sft(rec: dict[str, Any], min_score: float = 90.0, max_chars: int = 85000) -> tuple[bool, list[str]]:
    dec, fs = rec.get("decision"), rec.get("final_score")
    if dec != "ACCEPT" or not isinstance(fs, (int, float)) or fs < min_score:
        return False, [f"rm_low:{dec}"]
    if rec.get("critical_violations") or rec.get("rule_flags"):
        return False, ["cv_or_rule_flag"]
    qid = str(rec.get("q_id") or "")
    if qid in TIMEOUT_OUTLIER_QIDS:
        return False, ["timeout_5min_outlier"]

    q = str(rec.get("q") or "")
    # Fullspeed & EMI queries legitimately need data-query under current v1.5 schema.
    exempt_dq = bool(RE_FULLSPEED.search(q) or RE_EMI.search(q))
    sc = rec.get("scores") or {}
    reasons: list[str] = []
    if trajectory_chars(rec) > max_chars:
        reasons.append("len_gt_max")
    if isinstance(sc.get("P5"), int) and sc["P5"] <= 2:
        reasons.append("P5_le_2")
    if isinstance(sc.get("P2"), int) and sc["P2"] <= 2:
        reasons.append("P2_le_2")
    if (not exempt_dq) and ("data-query" in (rec.get("skill_used_in_this_tra") or [])):
        reasons.append("redundant_data_query")
    if has_forbidden_shell(rec):
        reasons.append("forbidden_shell_cmd")
    return (not reasons), reasons


def _dedup_qids(records: list[dict[str, Any]]) -> int:
    seen: Counter[str] = Counter()
    renamed = 0
    for rec in records:
        qid = str(rec.get("q_id") or "")
        seen[qid] += 1
        if seen[qid] > 1:
            rec["orig_q_id"] = qid
            rec["q_id"] = f"{qid}__dup{seen[qid]}"
            renamed += 1
    return renamed


def _atomic_write_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, prefix=".tmp-", suffix=".jsonl", delete=False) as f:
            tmp = Path(f.name)
            for rec in records:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        os.replace(tmp, path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def _to_rl_prompt(rec: dict[str, Any], reasons: list[str]) -> dict[str, Any]:
    out = {
        "q_id": rec.get("q_id"),
        "session_key": rec.get("session_key"),
        "sheet": rec.get("sheet"),
        "q": rec.get("q"),
        "all_type": rec.get("all_type"),
        "difficulty": rec.get("difficulty"),
        "task_type": rec.get("task_type"),
        "structure_type": rec.get("structure_type"),
        "position_type": rec.get("position_type"),
        "uav_assignment": rec.get("uav_assignment"),
        "scenario": rec.get("scenario"),
        "slots": rec.get("slots"),
        "source": rec.get("source"),
        "prev_final_score": rec.get("final_score"),
        "prev_decision": rec.get("decision"),
        "prev_rule_flags": rec.get("rule_flags") or [],
        "prev_critical_violations": rec.get("critical_violations") or [],
        "rl_source_reasons": reasons,
    }
    if rec.get("null-type") is not None:
        out["null-type"] = rec["null-type"]
    return out


def _self_check() -> None:
    base = {
        "q_id": "T-1", "q": "正常巡逻", "decision": "ACCEPT", "final_score": 100.0,
        "scores": {"P2": 4, "P5": 4}, "critical_violations": [], "rule_flags": [],
        "skill_used_in_this_tra": ["mission-planning"], "messages": [{"role": "user", "content": "ok"}],
    }
    assert classify_for_sft(base) == (True, [])
    assert classify_for_sft({**base, "skill_used_in_this_tra": ["data-query", "mission-planning"]}) == (False, ["redundant_data_query"])
    assert classify_for_sft({**base, "q": "全速飞往目标", "skill_used_in_this_tra": ["data-query", "mission-planning"]}) == (True, [])
    assert classify_for_sft({**base, "q": "抗电磁干扰最强", "skill_used_in_this_tra": ["data-query", "mission-planning"]}) == (True, [])
    assert classify_for_sft({**base, "q_id": "null-250-127"}) == (False, ["timeout_5min_outlier"])
    assert classify_for_sft({**base, "messages": [{"role": "tool_call", "content": '{"name":"exec","arguments":{"command":"grep -rn x ."}}'}]}) == (False, ["forbidden_shell_cmd"])
    ov = {"q_id": "O-1", "decision": None, "final_score": None, "messages": [{"role": "user", "content": "x" * 1000}]}
    assert patch_unscored_overflow(ov) is True and ov["decision"] == "REJECT" and ov["final_score"] == 0.0
    print("self_check: ALL PASSED")


def main() -> None:
    ap = argparse.ArgumentParser(description="Export final 4B SFT clean & RL prompt datasets.")
    ap.add_argument("--scored", type=Path, default=DATA_DIR / "chat_output_traces_sft_scored.jsonl")
    ap.add_argument("--out-clean", type=Path, default=DATA_DIR / "chat_output_traces_sft_clean.jsonl")
    ap.add_argument("--out-rl", type=Path, default=DATA_DIR / "chat_output_traces_rl_prompts.jsonl")
    ap.add_argument("--out-summary", type=Path, default=DATA_DIR / "sft_release_summary.json")
    ap.add_argument("--min-score", type=float, default=90.0)
    ap.add_argument("--max-chars", type=int, default=85000)
    ap.add_argument("--self-check", action="store_true")
    args = ap.parse_args()

    if args.self_check:
        _self_check()
        return

    rows = [json.loads(l) for l in args.scored.open(encoding="utf-8") if l.strip()]
    patched_qids: list[str] = []
    for rec in rows:
        if patch_unscored_overflow(rec):
            patched_qids.append(str(rec.get("q_id")))

    if patched_qids:
        _atomic_write_jsonl(args.scored, rows)

    clean_rows: list[dict[str, Any]] = []
    rl_rows: list[dict[str, Any]] = []
    dirty_dropped: list[str] = []
    drop_counts: Counter[str] = Counter()
    sheet_stats: dict[str, dict[str, int]] = defaultdict(lambda: {"total": 0, "clean_sft": 0, "rl_hard": 0, "dirty_dropped": 0})

    valid_cols = get_valid_fleet_cols()
    for rec in rows:
        sh = str(rec.get("sheet") or "UNKNOWN")
        sheet_stats[sh]["total"] += 1
        # Re-run deterministic objective audit so newly hardened rules also gate historical scored records.
        aud = run_objective_audit(rec, valid_cols=valid_cols)
        audit_flags = [f["code"] for f in (aud.get("findings") or []) if f.get("severity") in ("reject", "caution")]
        check_rec = dict(rec)
        check_rec["rule_flags"] = list(dict.fromkeys(list(rec.get("rule_flags") or []) + audit_flags))
        ok, reasons = classify_for_sft(check_rec, min_score=args.min_score, max_chars=args.max_chars)
        if ok:
            clean_rows.append(dict(rec))
            sheet_stats[sh]["clean_sft"] += 1
        else:
            for r in reasons:
                drop_counts[r] += 1
            qid = str(rec.get("q_id") or "")
            if qid in DIRTY_SOURCE_QIDS:
                dirty_dropped.append(qid)
                sheet_stats[sh]["dirty_dropped"] += 1
            else:
                rl_rows.append(_to_rl_prompt(rec, reasons))
                sheet_stats[sh]["rl_hard"] += 1

    clean_dups_fixed = _dedup_qids(clean_rows)
    rl_dups_fixed = _dedup_qids(rl_rows)

    _atomic_write_jsonl(args.out_clean, clean_rows)
    _atomic_write_jsonl(args.out_rl, rl_rows)

    summary = {
        "master_total": len(rows),
        "patched_unscored_qids": patched_qids,
        "clean_sft_count": len(clean_rows),
        "clean_sft_keep_rate_pct": round(len(clean_rows) / len(rows) * 100, 2),
        "clean_qids_deduped": clean_dups_fixed,
        "rl_prompts_count": len(rl_rows),
        "rl_qids_deduped": rl_dups_fixed,
        "dirty_source_dropped": dirty_dropped,
        "drop_reason_counts": dict(drop_counts.most_common()),
        "per_sheet": {
            sh: {**st, "sft_keep_pct": round(st["clean_sft"] / st["total"] * 100, 1)}
            for sh, st in sorted(sheet_stats.items(), key=lambda x: -x[1]["total"])
        },
    }
    args.out_summary.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
