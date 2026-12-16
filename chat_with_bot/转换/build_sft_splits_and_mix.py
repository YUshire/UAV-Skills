#!/usr/bin/env python3
"""Split 150 test questions from DS4.1 and Qwen SFT datasets, apply unified strict 4B SFT
quality filtering to both, and build a non-overlapping selective DS+Qwen mix.

Deliverables (5 JSONL files under 转换/data/):
  1. test_ds_150.jsonl          - 150 test trajectories for DS4.1 (aligned with test_150.xlsx)
  2. test_qwen_150.jsonl        - 150 test trajectories for Qwen (aligned with test_150.xlsx)
  3. train_ds_pure_sft.jsonl    - Pure DS4.1 strict 4B SFT train set (0 test leakage)
  4. train_qwen_pure_sft.jsonl  - Pure Qwen3.8-27B strict 4B SFT train set (0 test leakage)
  5. train_mix_ds_qwen_sft.jsonl- Non-overlapping selective DS+Qwen 4B SFT train set (~50:50)
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import openpyxl

SCRIPT_DIR = Path(__file__).resolve().parent
DATA_DIR = SCRIPT_DIR / "data"
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from export_sft_rl_release import (
    DIRTY_SOURCE_QIDS,
    TIMEOUT_OUTLIER_QIDS,
    classify_for_sft,
    trajectory_chars,
)
from filter_sft_clean import get_valid_fleet_cols, run_objective_audit

ALLOWED_FULL_PLAN_SKILLS = frozenset({
    ("mission-planning",),
    ("data-query", "mission-planning"),
    (),
})


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.open(encoding="utf-8") if line.strip()]


def atomic_write_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=path.parent, prefix=".tmp-", suffix=".jsonl", delete=False
        ) as f:
            tmp = Path(f.name)
            for rec in records:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        os.replace(tmp, path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def load_test_150(xlsx_path: Path) -> list[dict[str, Any]]:
    wb = openpyxl.load_workbook(xlsx_path, data_only=True)
    ws = wb.active
    rows = list(ws.iter_rows(values_only=True))
    hdr = rows[0]
    idx = {h: i for i, h in enumerate(hdr)}
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for r in rows[1:]:
        qo = r[idx["q_origin"]]
        if qo is None or not str(qo).strip():
            continue
        q = str(qo).strip()
        if q in seen:
            raise ValueError(f"Duplicate q_origin in {xlsx_path}: {q[:60]}")
        seen.add(q)
        out.append({
            "q_origin": q,
            "q_id": r[idx["q_id"]],
            "score_class": r[idx["score_class"]],
            "qwen_score_class": r[idx["qwen_score_class"]],
            "reply_ds": str(r[idx["reply_ds"]] or "").strip(),
            "reply_qwen": str(r[idx["reply_qwen"]] or "").strip(),
        })
    return out


def strict_4b_sft_check(
    rec: dict[str, Any],
    *,
    valid_cols: set[str],
    gt_null_type: str | None = None,
    dirty_qs: set[str] | None = None,
    min_score: float = 90.0,
    max_chars: int = 85000,
) -> tuple[bool, list[str]]:
    """Unified strict 4B SFT filter applied equally to both DS4.1 and Qwen."""
    q = str(rec.get("q") or "").strip()
    if not q:
        return False, ["empty_q"]
    if dirty_qs and q in dirty_qs:
        return False, ["dirty_or_timeout_source_q"]
    qid = str(rec.get("q_id") or "")
    if qid in DIRTY_SOURCE_QIDS or qid in TIMEOUT_OUTLIER_QIDS:
        return False, ["dirty_or_timeout_qid"]

    # Enrich null-type from ground-truth master so objective_audit is blind-spot free.
    audit_rec = dict(rec)
    existing_nt = (
        rec.get("null-type")
        or rec.get("null_type")
        or ((rec.get("source") or {}).get("null_reason") if isinstance(rec.get("source"), dict) else None)
    )
    eff_nt = existing_nt or gt_null_type
    if gt_null_type and not existing_nt:
        audit_rec["null-type"] = gt_null_type

    aud = run_objective_audit(audit_rec, valid_cols=valid_cols)
    audit_flags = [
        f"{f['severity']}:{f['code']}"
        for f in (aud.get("findings") or [])
        if f.get("severity") in ("reject", "caution")
    ]
    merged_flags = list(dict.fromkeys(list(rec.get("rule_flags") or []) + audit_flags))
    check_rec = dict(rec)
    check_rec["rule_flags"] = merged_flags

    ok_base, reasons = classify_for_sft(check_rec, min_score=min_score, max_chars=max_chars)
    reasons = list(reasons)

    # Dimension floor aligned to Qwen Clean bar (and tightened on P4/G5 for both).
    sc = rec.get("scores") or {}
    if sc.get("G1") != 4:
        reasons.append(f"G1_ne_4:{sc.get('G1')}")
    for dim in ("P1", "P3", "P4", "G2", "G3", "G4", "G5"):
        v = sc.get(dim)
        if isinstance(v, int) and v <= 2:
            reasons.append(f"{dim}_le_2")

    # Full-planning dataset should not teach stray non-mission-planning atomic detours.
    sk = tuple(rec.get("skill_used_in_this_tra") or [])
    if sk not in ALLOWED_FULL_PLAN_SKILLS:
        reasons.append("stray_non_mp_skill")

    # Guard against framework max-token/step-limit recovery nudges injected as extra user turns.
    msgs = rec.get("messages") or []
    user_turns = sum(1 for m in msgs if isinstance(m, dict) and m.get("role") == "user")
    if user_turns != 1:
        reasons.append(f"multi_user_nudge:{user_turns}")

    # Guard against single-group negative samples leaking action JSON in reply.
    reply = str(rec.get("reply") or "")
    if not reply.strip() or reply.lstrip().startswith("Error:"):
        reasons.append("empty_or_error_reply")
    if eff_nt and eff_nt != "限时搜索":
        st = str(rec.get("structure_type") or "")
        sh = str(rec.get("sheet") or "")
        if ('"cmd"' in reply and '"step_id"' in reply) and ("单机" in st or "单任务" in sh):
            reasons.append("single_group_null_emitted_actions")

    return (not reasons), reasons


def dedup_by_q(records: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """Keep strictly one best record per unique q (highest final_score, then shortest chars)."""
    best: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    dropped = 0
    for r in records:
        q = str(r.get("q") or "").strip()
        if q not in best:
            best[q] = r
            order.append(q)
        else:
            dropped += 1
            prev = best[q]
            cur_key = (float(r.get("final_score") or 0), -trajectory_chars(r))
            prev_key = (float(prev.get("final_score") or 0), -trajectory_chars(prev))
            if cur_key > prev_key:
                best[q] = r
    return [best[q] for q in order], dropped


def dedup_qids(records: list[dict[str, Any]]) -> int:
    seen: Counter[str] = Counter()
    renamed = 0
    for rec in records:
        qid = str(rec.get("orig_q_id") or rec.get("q_id") or "")
        seen[qid] += 1
        if seen[qid] > 1:
            rec["orig_q_id"] = qid
            rec["q_id"] = f"{qid}__dup{seen[qid]}"
            renamed += 1
        else:
            rec["q_id"] = qid
            rec.pop("orig_q_id", None)
    return renamed


def build_selective_mix(
    ds_train: list[dict[str, Any]],
    qw_train: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Build non-overlapping DS+Qwen union maximizing quality and balancing ~50:50 on ties."""
    ds_map = {str(r["q"]).strip(): r for r in ds_train}
    qw_map = {str(r["q"]).strip(): r for r in qw_train}
    ds_only_qs = [q for q in ds_map if q not in qw_map]
    qw_only_qs = [q for q in qw_map if q not in ds_map]
    both_qs = [q for q in qw_map if q in ds_map]

    chosen: list[dict[str, Any]] = []
    stats = Counter()

    # 1. Complementary unique questions (100% kept)
    for q in ds_only_qs:
        chosen.append(dict(ds_map[q]))
        stats["ds_only"] += 1
    for q in qw_only_qs:
        chosen.append(dict(qw_map[q]))
        stats["qw_only"] += 1

    # 2. Overlapping questions: strict higher final_score wins first
    ties: list[str] = []
    for q in both_qs:
        rds, rqw = ds_map[q], qw_map[q]
        sds, sqw = float(rds["final_score"]), float(rqw["final_score"])
        if sds > sqw:
            chosen.append(dict(rds))
            stats["both_ds_higher_score"] += 1
        elif sqw > sds:
            chosen.append(dict(rqw))
            stats["both_qw_higher_score"] += 1
        else:
            ties.append(q)

    # 3. On tied scores (almost all 100.0 vs 100.0): balance total DS vs Qwen toward 50:50
    #    while giving each model the questions where it is relatively more compact.
    ds_so_far = stats["ds_only"] + stats["both_ds_higher_score"]
    total_target = len(ds_only_qs) + len(qw_only_qs) + len(both_qs)
    ds_target_total = total_target // 2
    ds_need_from_ties = max(0, min(len(ties), ds_target_total - ds_so_far))

    # Sort ties by (ds_chars - qw_chars) ascending: smallest delta => DS is relatively shortest
    ties_sorted = sorted(
        ties,
        key=lambda q: (trajectory_chars(ds_map[q]) - trajectory_chars(qw_map[q]), q),
    )
    for i, q in enumerate(ties_sorted):
        if i < ds_need_from_ties:
            chosen.append(dict(ds_map[q]))
            stats["both_tie_pick_ds"] += 1
        else:
            chosen.append(dict(qw_map[q]))
            stats["both_tie_pick_qw"] += 1

    dedup_qids(chosen)
    return chosen, dict(stats)


def _self_check() -> None:
    # Minimal unit check for dedup_by_q and build_selective_mix invariants
    mk = lambda q, qid, m, sc, ch: {
        "q": q, "q_id": qid, "model": m, "final_score": sc,
        "messages": [{"role": "user", "content": "x" * ch}],
    }
    ds = [mk("q1", "1", "DS", 100.0, 100), mk("q2", "2", "DS", 98.0, 100), mk("q3", "3", "DS", 100.0, 100), mk("q4", "4", "DS", 100.0, 300)]
    qw = [mk("q2", "2", "QW", 100.0, 120), mk("q3", "3", "QW", 100.0, 200), mk("q4", "4", "QW", 100.0, 150), mk("q5", "5", "QW", 100.0, 100)]
    mix, st = build_selective_mix(ds, qw)
    assert len(mix) == 5 and len({r["q"] for r in mix}) == 5
    by_q = {r["q"]: r["model"] for r in mix}
    assert by_q["q1"] == "DS" and by_q["q5"] == "QW" and by_q["q2"] == "QW"
    assert by_q["q3"] == "DS" and by_q["q4"] == "QW"  # tie picks relatively shorter per model
    print("self_check: ALL PASSED", st)


def main() -> None:
    ap = argparse.ArgumentParser(description="Extract 150 test splits and build 3 strict 4B SFT train sets.")
    ap.add_argument("--data-dir", type=Path, default=DATA_DIR)
    ap.add_argument("--self-check", action="store_true")
    args = ap.parse_args()
    if args.self_check:
        _self_check()
        return

    dd = args.data_dir
    test_150 = load_test_150(dd / "test_150.xlsx")
    assert len(test_150) == 150, f"Expected 150 test questions, got {len(test_150)}"
    test_q_order = [x["q_origin"] for x in test_150]
    test_set = set(test_q_order)

    # Load raw sources
    ds_41 = read_jsonl(dd / "ds.41_traces_sft.jsonl")
    ds_full_backup = read_jsonl(dd / "backups_20261209" / "chat_output_traces_sft_scored.jsonl")
    qw_raw = read_jsonl(dd / "qwen_traces_sft.jsonl")
    qw_scored = read_jsonl(dd / "chat_output_traces_sft_scored.jsonl")

    # Map scored fields onto qwen_traces_sft by session_key (verify 1-to-1)
    qw_scored_by_sk = {r["session_key"]: r for r in qw_scored}
    assert len(qw_raw) == len(qw_scored) and set(r["session_key"] for r in qw_raw) == set(qw_scored_by_sk), \
        "qwen_traces_sft.jsonl and chat_output_traces_sft_scored.jsonl session_key mismatch!"

    # Ground-truth null-type and dirty-source lookup by q from full scored master
    gt_null_by_q: dict[str, str] = {}
    dirty_qs: set[str] = set()
    for r in qw_scored:
        q = str(r.get("q") or "").strip()
        nt = r.get("null-type") or r.get("null_type") or (
            (r.get("source") or {}).get("null_reason") if isinstance(r.get("source"), dict) else None
        )
        if isinstance(nt, str) and nt.strip():
            gt_null_by_q[q] = nt.strip()
        if str(r.get("q_id") or "") in DIRTY_SOURCE_QIDS or str(r.get("q_id") or "") in TIMEOUT_OUTLIER_QIDS:
            dirty_qs.add(q)

    # =========================================================================
    # STEP 1: Extract the two 150-question test sets (aligned to test_150.xlsx)
    # =========================================================================
    ds_41_by_q = {str(r["q"]).strip(): r for r in ds_41}
    ds_bk_by_q = {str(r["q"]).strip(): r for r in ds_full_backup}
    qw_full_by_q: dict[str, dict[str, Any]] = {}
    for r in qw_raw:
        q = str(r["q"]).strip()
        # Attach score fields from exact same session_key so schema matches DS test set
        merged = dict(qw_scored_by_sk[r["session_key"]])
        qw_full_by_q[q] = merged

    test_ds_records: list[dict[str, Any]] = []
    test_ds_from_ds41 = 0
    test_ds_from_backup = 0
    for item in test_150:
        q = item["q_origin"]
        if q in ds_41_by_q:
            rec = dict(ds_41_by_q[q])
            test_ds_from_ds41 += 1
        elif q in ds_bk_by_q:
            rec = dict(ds_bk_by_q[q])
            test_ds_from_backup += 1
        else:
            raise RuntimeError(f"Missing test q in DS sources: {q[:60]}")
        # Verify exact reply_ds prefix alignment with test_150.xlsx
        if item["reply_ds"]:
            assert str(rec.get("reply") or "").strip()[:80] == item["reply_ds"][:80], \
                f"DS reply mismatch on {item['q_id']}"
        test_ds_records.append(rec)

    test_qw_records: list[dict[str, Any]] = []
    for item in test_150:
        q = item["q_origin"]
        if q not in qw_full_by_q:
            raise RuntimeError(f"Missing test q in Qwen source: {q[:60]}")
        rec = dict(qw_full_by_q[q])
        if item["reply_qwen"]:
            assert str(rec.get("reply") or "").strip()[:80] == item["reply_qwen"][:80], \
                f"Qwen reply mismatch on {item['q_id']}"
        test_qw_records.append(rec)

    # =========================================================================
    # STEP 2: Strict unified 4B SFT filtering on Train pools (excluding test_150)
    # =========================================================================
    valid_cols = get_valid_fleet_cols()

    # 2A. Pure DS4.1 train set
    ds_train_raw = [r for r in ds_41 if str(r["q"]).strip() not in test_set]
    ds_train_clean: list[dict[str, Any]] = []
    ds_drop_reasons: Counter[str] = Counter()
    for r in ds_train_raw:
        q = str(r["q"]).strip()
        ok, reasons = strict_4b_sft_check(
            r, valid_cols=valid_cols, gt_null_type=gt_null_by_q.get(q), dirty_qs=dirty_qs
        )
        if ok:
            ds_train_clean.append(dict(r))
        else:
            for rr in reasons:
                ds_drop_reasons[rr] += 1
    ds_train_clean, ds_q_dups = dedup_by_q(ds_train_clean)
    ds_qid_dups = dedup_qids(ds_train_clean)

    # 2B. Pure Qwen train set (strictly model == "Qwen3.8-27B")
    qw_train_raw = [qw_scored_by_sk[r["session_key"]] for r in qw_raw if str(r["q"]).strip() not in test_set]
    qw_train_clean: list[dict[str, Any]] = []
    qw_drop_reasons: Counter[str] = Counter()
    for r in qw_train_raw:
        if r.get("model") != "Qwen3.8-27B":
            qw_drop_reasons[f"non_qwen_model:{r.get('model')}"] += 1
            continue
        q = str(r["q"]).strip()
        ok, reasons = strict_4b_sft_check(
            r, valid_cols=valid_cols, gt_null_type=gt_null_by_q.get(q), dirty_qs=dirty_qs
        )
        if ok:
            qw_train_clean.append(dict(r))
        else:
            for rr in reasons:
                qw_drop_reasons[rr] += 1
    qw_train_clean, qw_q_dups = dedup_by_q(qw_train_clean)
    qw_qid_dups = dedup_qids(qw_train_clean)

    # 2C. Selective non-overlapping Mix train set
    mix_train_clean, mix_stats = build_selective_mix(ds_train_clean, qw_train_clean)

    # =========================================================================
    # STEP 3: Write the 5 deliverable JSONL files atomically
    #         (3 SFT train sets keep strictly {"tools", "messages"} to match SFT trainer schema)
    # =========================================================================
    outputs = {
        "test_ds_150": dd / "test_ds_150.jsonl",
        "test_qwen_150": dd / "test_qwen_150.jsonl",
        "train_ds_pure_sft": dd / "train_ds_pure_sft.jsonl",
        "train_qwen_pure_sft": dd / "train_qwen_pure_sft.jsonl",
        "train_mix_ds_qwen_sft": dd / "train_mix_ds_qwen_sft.jsonl",
    }
    to_sft_only = lambda rows: [{"tools": r["tools"], "messages": r["messages"]} for r in rows]

    atomic_write_jsonl(outputs["test_ds_150"], test_ds_records)
    atomic_write_jsonl(outputs["test_qwen_150"], test_qw_records)
    atomic_write_jsonl(outputs["train_ds_pure_sft"], to_sft_only(ds_train_clean))
    atomic_write_jsonl(outputs["train_qwen_pure_sft"], to_sft_only(qw_train_clean))
    atomic_write_jsonl(outputs["train_mix_ds_qwen_sft"], to_sft_only(mix_train_clean))

    # =========================================================================
    # STEP 4: Full post-write acceptance assertions on all 5 files
    # =========================================================================
    re_test_ds = read_jsonl(outputs["test_ds_150"])
    re_test_qw = read_jsonl(outputs["test_qwen_150"])
    re_tr_ds = read_jsonl(outputs["train_ds_pure_sft"])
    re_tr_qw = read_jsonl(outputs["train_qwen_pure_sft"])
    re_tr_mix = read_jsonl(outputs["train_mix_ds_qwen_sft"])

    # Test set checks
    assert len(re_test_ds) == 150 and len(re_test_qw) == 150
    assert [str(r["q"]).strip() for r in re_test_ds] == test_q_order
    assert [str(r["q"]).strip() for r in re_test_qw] == test_q_order

    # Pre-projection quality & uniqueness checks on full records
    for name, rows in [
        ("train_ds_pure_sft", ds_train_clean),
        ("train_qwen_pure_sft", qw_train_clean),
        ("train_mix_ds_qwen_sft", mix_train_clean),
    ]:
        qs = [str(r["q"]).strip() for r in rows]
        qids = [str(r["q_id"]) for r in rows]
        assert len(qs) == len(set(qs)), f"{name}: duplicate q detected!"
        assert len(qids) == len(set(qids)), f"{name}: duplicate q_id detected!"
        assert not (set(qs) & test_set), f"{name}: TEST LEAKAGE detected!"
        assert all(r.get("decision") == "ACCEPT" and float(r["final_score"]) >= 90.0 for r in rows), f"{name}: score/decision violation!"
        assert all((r.get("scores") or {}).get("G1") == 4 for r in rows), f"{name}: G1 != 4!"
        assert all(trajectory_chars(r) <= 85000 for r in rows), f"{name}: len > 85k!"
        assert all(sum(1 for m in (r.get("messages") or []) if m.get("role") == "user") == 1 for r in rows), f"{name}: multi-user nudge!"

    # Post-write disk checks on slimmed {"tools", "messages"} SFT files
    for name, disk_rows, src_rows in [
        ("train_ds_pure_sft", re_tr_ds, ds_train_clean),
        ("train_qwen_pure_sft", re_tr_qw, qw_train_clean),
        ("train_mix_ds_qwen_sft", re_tr_mix, mix_train_clean),
    ]:
        assert len(disk_rows) == len(src_rows), f"{name}: row count mismatch!"
        disk_qs = []
        for r in disk_rows:
            assert list(r.keys()) == ["tools", "messages"], f"{name}: unexpected keys {list(r.keys())}"
            assert isinstance(r["tools"], str) and r["tools"].strip(), f"{name}: bad tools"
            assert isinstance(r["messages"], list) and len(r["messages"]) >= 2, f"{name}: bad messages"
            u_msgs = [m["content"].strip() for m in r["messages"] if m.get("role") == "user"]
            assert len(u_msgs) == 1, f"{name}: expected 1 user turn"
            disk_qs.append(u_msgs[0])
        assert len(disk_qs) == len(set(disk_qs)), f"{name}: duplicate user q on disk!"
        assert not (set(disk_qs) & test_set), f"{name}: test leakage on disk!"

    assert set(r["model"] for r in ds_train_clean) == {"DeepSeek-V4-Flash-0731"}
    assert set(r["model"] for r in qw_train_clean) == {"Qwen3.8-27B"}
    assert set(r["model"] for r in mix_train_clean) == {"DeepSeek-V4-Flash-0731", "Qwen3.8-27B"}
    assert set(str(r["q"]).strip() for r in mix_train_clean) == (
        set(str(r["q"]).strip() for r in ds_train_clean) | set(str(r["q"]).strip() for r in qw_train_clean)
    )

    def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
        scores = [float(r["final_score"]) for r in rows if r.get("final_score") is not None]
        chars = [trajectory_chars(r) for r in rows]
        tcs = [sum(1 for m in (r.get("messages") or []) if m.get("role") == "tool_call") for r in rows]
        return {
            "count": len(rows),
            "unique_q": len({str(r["q"]).strip() for r in rows}),
            "models": dict(Counter(r.get("model") for r in rows)),
            "avg_score": round(sum(scores) / len(scores), 2) if scores else None,
            "full_100_pct": round(sum(1 for s in scores if s == 100.0) / len(scores) * 100, 2) if scores else None,
            "avg_chars": round(sum(chars) / len(chars)),
            "max_chars": max(chars),
            "avg_tool_calls": round(sum(tcs) / len(tcs), 2),
            "skills": {str(list(k)): v for k, v in Counter(tuple(r.get("skill_used_in_this_tra") or []) for r in rows).most_common()},
        }

    report = {
        "step1_test_split": {
            "test_150_unique_q": len(test_set),
            "test_ds_150": {
                "path": str(outputs["test_ds_150"]),
                "count": len(re_test_ds),
                "from_ds41_sft": test_ds_from_ds41,
                "from_ds_full_backup": test_ds_from_backup,
                "decisions": dict(Counter(r.get("decision") for r in re_test_ds)),
                "models": dict(Counter(r.get("model") for r in re_test_ds)),
            },
            "test_qwen_150": {
                "path": str(outputs["test_qwen_150"]),
                "count": len(re_test_qw),
                "decisions": dict(Counter(r.get("decision") for r in re_test_qw)),
                "models": dict(Counter(r.get("model") for r in re_test_qw)),
            },
        },
        "step2_filtering": {
            "ds_train_before_filter": len(ds_train_raw),
            "ds_train_dropped": len(ds_train_raw) - len(ds_train_clean),
            "ds_drop_reasons": dict(ds_drop_reasons.most_common()),
            "ds_q_dups_dropped": ds_q_dups,
            "ds_qid_dups_renamed": ds_qid_dups,
            "qw_train_before_filter": len(qw_train_raw),
            "qw_train_dropped": len(qw_train_raw) - len(qw_train_clean),
            "qw_drop_reasons": dict(qw_drop_reasons.most_common()),
            "qw_q_dups_dropped": qw_q_dups,
            "qw_qid_dups_renamed": qw_qid_dups,
        },
        "step3_mix_composition": mix_stats,
        "deliverables_summary": {
            "train_ds_pure_sft": {"path": str(outputs["train_ds_pure_sft"]), "schema": ["tools", "messages"], **summarize(ds_train_clean)},
            "train_qwen_pure_sft": {"path": str(outputs["train_qwen_pure_sft"]), "schema": ["tools", "messages"], **summarize(qw_train_clean)},
            "train_mix_ds_qwen_sft": {"path": str(outputs["train_mix_ds_qwen_sft"]), "schema": ["tools", "messages"], **summarize(mix_train_clean)},
        },
        "acceptance_checks": "ALL_PASSED (0 test leakage, 100% unique q & q_id, 150/150 test alignment, strict 4B SFT bar enforced on all 3 train sets)",
    }
    summary_path = dd / "sft_splits_and_mix_summary.json"
    summary_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
