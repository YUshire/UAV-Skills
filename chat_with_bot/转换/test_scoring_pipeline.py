#!/usr/bin/env python3
"""Regression test suite for the hardened RM scoring & deterministic post-gating pipeline."""
from __future__ import annotations

import json
from io import BytesIO
import shlex
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

SCRIPT_DIR = Path(__file__).resolve().parent
WORKSPACE = SCRIPT_DIR.parent.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import attach_reward_outputs as aro
import filter_sft_clean as fsc
import run_reward_scoring as rrs


def _make_score_obj(
    p=(4, 4, 4, 4, 4),
    g=(4, 4, 4, 4, 4),
    crit=None,
    q_id="TEST-1",
    session_key="sess-1",
):
    return {
        "q_id": q_id,
        "session_key": session_key,
        "process_dimensions": {f"P{i+1}": {"score": p[i], "reason": "ok"} for i in range(5)},
        "terminal_dimensions": {f"G{i+1}": {"score": g[i], "reason": "ok"} for i in range(5)},
        "critical_violations": [] if crit is None else crit,
        "summary": "ok",
    }


def _mk_record(
    q: str = "去测试地执行巡逻",
    reply: str = "规划完成，尚未下发。",
    ir: dict | None = None,
    val_ok: bool = True,
    q_id: str = "SYNTH-1",
    session_key: str = "sess-synth-1",
    **extra,
) -> dict:
    msgs = []
    if ir is not None:
        msgs.append({
            "role": "tool_call",
            "content": json.dumps(
                {"name": "exec", "arguments": {"command": "plan_mission.py --input " + shlex.quote(json.dumps(ir, ensure_ascii=False))}},
                ensure_ascii=False,
            ),
        })
    msgs.append({
        "role": "tool_response",
        "content": json.dumps({"status": "OK", "validated": val_ok, "artifact_created": val_ok}),
    })
    return {"q_id": q_id, "session_key": session_key, "q": q, "reply": reply, "messages": msgs, **extra}


class TestHardenedScoringPipeline(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        sft_path = SCRIPT_DIR / "data" / "chat_output_traces_sft.jsonl"
        targets = {
            "单机单任务-6",
            "null-人工-350-4",
            "任务顺序为先搜索-1",
            "null-250-58",
            "null-250-38",
            "多机单任务-870",
            "null-250-103",
        }
        cls.samples: dict[str, dict] = {}
        cls.ret_sample: dict | None = None
        cls.collab_sample: dict | None = None
        with sft_path.open(encoding="utf-8") as f:
            for line in f:
                r = json.loads(line)
                qid = r.get("q_id")
                if qid in targets and qid not in cls.samples:
                    cls.samples[qid] = r
                if cls.ret_sample is None and r.get("return_after_each_task") not in (None, ""):
                    cls.ret_sample = r
                if cls.collab_sample is None and r.get("collaboration_mode") not in (None, ""):
                    cls.collab_sample = r

    def test_build_eval_input_and_synthetic_audits(self) -> None:
        # 1. Synthetic deterministic audit checks (independent of ephemeral LLM trace variance)
        ev_clean = rrs.build_eval_input(_mk_record())
        self.assertNotIn("null_type", ev_clean["expected"])
        self.assertEqual(ev_clean["objective_audit"]["findings"], [])

        ev_pref = rrs.build_eval_input(_mk_record(ir={"groups": [{"uav_filter": {"prefer": ["max_cruise_speed"]}, "tasks": []}]}))
        codes_pref = [f["code"] for f in ev_pref["objective_audit"]["findings"]]
        self.assertIn("unknown_prefer:max_cruise_speed", codes_pref)

        ev_spd = rrs.build_eval_input(_mk_record(q="以全速飞往目标区域巡逻", ir={"groups": [{"tasks": []}]}))
        self.assertIn("fullspeed_drop", [f["code"] for f in ev_spd["objective_audit"]["findings"]])

        ev_brk = rrs.build_eval_input(_mk_record(reply='```json\n{"bad": }\n```', val_ok=False))
        self.assertTrue(
            any(f["code"] == "broken_json" and f["severity"] == "reject" for f in ev_brk["objective_audit"]["findings"])
        )

        ev_cmn = rrs.build_eval_input(_mk_record(sheet="any-sheet", **{"null-type": "不符合常理"}, reply="已完成海底潜艇搜索规划"))
        self.assertEqual(ev_cmn["expected"]["null_type"], "不符合常理")
        self.assertIn("null_commonsense_bypass", [f["code"] for f in ev_cmn["objective_audit"]["findings"]])

        ev_cnt = rrs.build_eval_input(_mk_record(sheet="any-sheet", source={"template_id": "null_020", "null_reason": "目标数量"}))
        self.assertEqual(ev_cnt["expected"]["null_type"], "目标数量")
        self.assertIn("null_target_count_bypass", [f["code"] for f in ev_cnt["objective_audit"]["findings"]])

        ev_to_ir = rrs.build_eval_input(_mk_record(ir={"groups": [{"tasks": [{"search_timeout": 1500}]}]}))
        self.assertTrue(
            any(f["code"] == "search_timeout_exceeded" and f["severity"] == "reject" for f in ev_to_ir["objective_audit"]["findings"])
        )

        ev_to_rep = rrs.build_eval_input(_mk_record(reply='```json\n[{"cmd": "fuel_explore", "params": {"timeout_sec": 1800}}]\n```'))
        self.assertTrue(
            any(f["code"] == "search_timeout_exceeded" and f["severity"] == "reject" for f in ev_to_rep["objective_audit"]["findings"])
        )

        ev_out_ok = rrs.build_eval_input(_mk_record(sheet="多机单任务", null_type="自圆心向外逐圈", reply="A项已规划，B项因不支持自圆心向外逐圈被拦截"))
        self.assertEqual(ev_out_ok["expected"]["null_type"], "自圆心向外逐圈")
        self.assertEqual(ev_out_ok["objective_audit"]["findings"], [])

        ev_out_bad = rrs.build_eval_input(_mk_record(sheet="多机单任务", null_type="自圆心向外逐圈", reply="两项均已全部规划完毕。"))
        self.assertIn("null_concentric_bypass", [f["code"] for f in ev_out_bad["objective_audit"]["findings"]])

        # 2. Real dataset metadata & template checks on live JSONL
        for k in ("单机单任务-6", "null-人工-350-4", "任务顺序为先搜索-1", "null-250-58", "null-250-38", "多机单任务-870", "null-250-103"):
            self.assertIn(k, self.samples, f"Missing sample {k}")

        ev_loc = rrs.build_eval_input(self.samples["null-人工-350-4"])
        self.assertEqual(ev_loc["expected"]["null_type"], "地点缺失")
        self.assertEqual(ev_loc["place_name"], [])
        self.assertNotIn("屏东万金机械化步兵营区", json.dumps(ev_loc["expected"]["slots"], ensure_ascii=False))

        ev_sf = rrs.build_eval_input(self.samples["任务顺序为先搜索-1"])
        self.assertNotIn("null_type", ev_sf["expected"])
        self.assertEqual(ev_sf["objective_audit"]["findings"], [])

        ev_bare = rrs.build_eval_input(self.samples["null-250-58"])
        self.assertNotIn("null_type", ev_bare["expected"])

        ev_con = rrs.build_eval_input(self.samples["null-250-38"])
        self.assertEqual(ev_con["expected"]["null_type"], "自圆心向外逐圈")

        ev_870 = rrs.build_eval_input(self.samples["多机单任务-870"])
        self.assertEqual(ev_870["expected"]["null_type"], "自圆心向外逐圈")
        self.assertEqual(ev_870["objective_audit"]["findings"], [])

        ev_to103 = rrs.build_eval_input(self.samples["null-250-103"])
        self.assertEqual(ev_to103["expected"]["null_type"], "限时搜索")
        self.assertIn("1200", ev_to103["expected"]["null_expectation"])

        assert self.ret_sample is not None and self.collab_sample is not None
        self.assertIn("return_after_each_task", rrs.build_eval_input(self.ret_sample)["expected"])
        self.assertIn("collaboration_mode", rrs.build_eval_input(self.collab_sample)["expected"])

        tpl = rrs.load_prompt_template(WORKSPACE / "docs" / "score_prompt.md")
        rendered = rrs.render_eval_prompt(self.samples["单机单任务-6"], tpl)
        self.assertIn("objective_audit", rendered)
        self.assertNotIn("{{EVAL_INPUT}}", rendered)

    def test_schema_validation_and_extract_json(self) -> None:
        # G1 or G5 cannot be N/A
        bad_g1 = _make_score_obj(g=("N/A", 4, 4, 4, 4))
        self.assertFalse(rrs.normalize_and_validate_score(bad_g1))
        bad_g5 = _make_score_obj(g=(4, 4, 4, 4, "N/A"))
        self.assertFalse(rrs.normalize_and_validate_score(bad_g5))

        # Out-of-range / bool / missing critical_violations rejected
        self.assertFalse(rrs.normalize_and_validate_score(_make_score_obj(p=(5, 4, 4, 4, 4))))
        self.assertFalse(rrs.normalize_and_validate_score(_make_score_obj(p=(True, 4, 4, 4, 4))))
        self.assertFalse(rrs.normalize_and_validate_score(_make_score_obj(p=(4.0, 4, 4, 4, 4))))
        self.assertFalse(rrs.normalize_and_validate_score(_make_score_obj(p=([], 4, 4, 4, 4))))
        no_crit = _make_score_obj()
        del no_crit["critical_violations"]
        self.assertFalse(rrs.normalize_and_validate_score(no_crit))

        # Bogus critical_violations stripped; dict code unwrapped
        bogus = _make_score_obj(crit=["无", "NONE", "", "   ", {"code": "fabricated_evidence"}])
        self.assertTrue(rrs.normalize_and_validate_score(bogus))
        self.assertEqual(bogus["critical_violations"], ["FABRICATED_EVIDENCE"])

        only_bogus = _make_score_obj(crit=["无", "NONE", ""])
        comp = aro.compute_composite_score(only_bogus)
        self.assertEqual(comp["final_score"], 100.0)
        self.assertEqual(comp["decision"], "ACCEPT")
        self.assertEqual(comp["critical_violations"], [])

        # extract_json_object skips <think> + earlier JSON snippets and returns final valid score
        raw_reply = (
            "<think>先看工具 {\"status\": \"OK\"} 再评分</think>\n"
            "工具输入是 {\"groups\": []}\n"
            "```json\n"
            + json.dumps(_make_score_obj(crit=[]), ensure_ascii=False)
            + "\n```"
        )
        extracted = rrs.extract_json_object(raw_reply)
        self.assertEqual(extracted["terminal_dimensions"]["G1"]["score"], 4)

    def test_audit_uses_validated_requests_and_file_edits(self) -> None:
        path = "artifacts/requests/task.json"
        plan = {"name": "exec", "arguments": {"command": f"plan_mission.py --input-file {path}"}}
        good = json.dumps({"validated": True, "artifact_created": True})
        failed = json.dumps({"validated": False, "artifact_created": True})
        call = lambda name, **args: {"name": name, "arguments": args}
        messages = []
        for request, result in (
            (call("write_file", path=path, content='{"work_speed": 4}'), "Successfully wrote file"),
            (call("edit_file", path=path, old_text='"work_speed": 4', new_text='"work_speed": 3'), "Successfully edited file"),
            (plan, good),
            (call("exec", command="plan_mission.py --input '{}'"), good),
            (call("exec", command='plan_mission.py --input \'{"prefer":"not_a_field"}\''), failed),
        ):
            messages.extend(({"role": "tool_call", "content": json.dumps(request)}, {"role": "tool_response", "content": result}))
        rec = _mk_record(q="一组慢速巡逻，另一组按默认速度", message=messages)
        irs, validated, complete = fsc.extract_ir_and_status(rec)
        self.assertEqual(irs, [{"work_speed": 3}, {}])
        self.assertTrue(validated and complete)
        self.assertEqual(fsc.run_objective_audit(rec)["findings"], [])

    def test_attach_never_falls_back_from_session_key(self) -> None:
        rec = _mk_record(q_id="same", session_key="new")
        old = _make_score_obj(q_id="same", session_key="old")
        old["_row_index"] = 1
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            inp, scores, out = (root / name for name in ("input", "scores", "out"))
            inp.write_text(json.dumps(rec) + "\n")
            scores.write_text(json.dumps(old) + "\n")
            self.assertEqual(aro.attach_file(inp, scores, out), (1, 0))
            old["session_key"] = "new"
            old["_rm_record_hash"] = aro.score_record_hash(dict(rec, q="旧指令"))
            scores.write_text(json.dumps(old) + "\n")
            self.assertEqual(aro.attach_file(inp, scores, out), (1, 0))

    def test_attach_duplicate_qid_guard_and_rule_gate(self) -> None:
        # Prepare 2 distinct sessions sharing the SAME q_id, plus broken_json, fullspeed_drop, commonsense, and timeout>1200
        clean_a = _mk_record(q_id="DUP-1", session_key="sess-A")
        clean_b = _mk_record(q_id="DUP-1", session_key="sess-B")
        brk = _mk_record(q_id="SYNTH-BRK", session_key="sess-brk", reply='```json\n{"bad": }\n```', val_ok=False)
        spd = _mk_record(q_id="SYNTH-SPD", session_key="sess-spd", q="以全速飞往目标区", ir={"groups": [{"tasks": []}]})
        cmn = _mk_record(q_id="SYNTH-CMN", session_key="sess-cmn", sheet="null-人工-350", **{"null-type": "不符合常理"}, reply="已完成海底潜艇搜索规划")
        to_over = _mk_record(q_id="SYNTH-TO", session_key="sess-to", ir={"groups": [{"tasks": [{"search_timeout": 1500}]}]})

        scores = [
            _make_score_obj(q_id="DUP-1", session_key="sess-A", g=(4, 4, 4, 4, 4)),
            _make_score_obj(q_id="DUP-1", session_key="sess-B", g=(2, 4, 4, 4, 4)),
            _make_score_obj(q_id="SYNTH-BRK", session_key="sess-brk"),
            _make_score_obj(q_id="SYNTH-SPD", session_key="sess-spd"),
            _make_score_obj(q_id="SYNTH-CMN", session_key="sess-cmn"),
            _make_score_obj(q_id="SYNTH-TO", session_key="sess-to"),
        ]
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            inp = tdp / "in.jsonl"
            scp = tdp / "scores.jsonl"
            out_gated = tdp / "out_gated.jsonl"
            out_raw = tdp / "out_raw.jsonl"

            inp.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in (clean_a, clean_b, brk, spd, cmn, to_over)) + "\n", encoding="utf-8")
            scp.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in scores) + "\n", encoding="utf-8")

            total, matched = aro.attach_file(inp, scp, out_gated, apply_rule_gate=True)
            self.assertEqual((total, matched), (6, 6))
            gated_rows = [json.loads(l) for l in out_gated.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(gated_rows[0]["final_score"], 100.0)
            self.assertEqual(gated_rows[0]["decision"], "ACCEPT")
            self.assertEqual(gated_rows[1]["final_score"], 62.5)
            self.assertEqual(gated_rows[1]["decision"], "ACCEPT_WITH_CAUTION")

            # broken_json, commonsense bypass, and search_timeout>1200 downgraded ACCEPT -> REJECT
            self.assertEqual(gated_rows[2]["rm_decision"], "ACCEPT")
            self.assertEqual(gated_rows[2]["decision"], "REJECT")
            self.assertIn("broken_json", gated_rows[2]["rule_flags"])

            # fullspeed_drop downgraded ACCEPT -> ACCEPT_WITH_CAUTION
            self.assertEqual(gated_rows[3]["rm_decision"], "ACCEPT")
            self.assertEqual(gated_rows[3]["decision"], "ACCEPT_WITH_CAUTION")
            self.assertIn("fullspeed_drop", gated_rows[3]["rule_flags"])

            self.assertEqual(gated_rows[4]["rm_decision"], "ACCEPT")
            self.assertEqual(gated_rows[4]["decision"], "REJECT")
            self.assertIn("null_commonsense_bypass", gated_rows[4]["rule_flags"])

            self.assertEqual(gated_rows[5]["rm_decision"], "ACCEPT")
            self.assertEqual(gated_rows[5]["decision"], "REJECT")
            self.assertIn("search_timeout_exceeded", gated_rows[5]["rule_flags"])

            # --no-rule-gate preserves raw RM decision
            aro.attach_file(inp, scp, out_raw, apply_rule_gate=False)
            raw_rows = [json.loads(l) for l in out_raw.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(raw_rows[2]["decision"], "ACCEPT")
            self.assertEqual(raw_rows[3]["decision"], "ACCEPT")
            self.assertEqual(raw_rows[4]["decision"], "ACCEPT")
            self.assertEqual(raw_rows[5]["decision"], "ACCEPT")


class TestScoringFailureFallback(unittest.TestCase):
    def test_persist_zero_and_retry_only_failed_record(self) -> None:
        records = [
            _mk_record(q_id="OK", session_key="s-ok", input="good input"),
            _mk_record(q_id="FAIL", session_key="s-fail", input="long input"),
        ]
        success = json.dumps(_make_score_obj()), {}, "stop"

        def grade(opener, api_base, api_key, model, prompt, *options):
            if prompt == "long input":
                raise HTTPError(api_base, 400, "Bad Request", {}, BytesIO(b"input too long"))
            return success

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            inp, scores, merged = (base / name for name in ("in.jsonl", "scores.jsonl", "merged.jsonl"))
            inp.write_text("".join(json.dumps(row) + "\n" for row in records), encoding="utf-8")
            argv = [
                "run_reward_scoring.py", "-i", str(inp), "-o", str(scores), "-m", str(merged),
                "--use-cached-input", "--concurrency", "1",
            ]
            with patch.object(sys, "argv", argv), patch("sys.stdout") as stdout, patch("sys.stderr"):
                with patch.object(rrs, "call_vllm", side_effect=grade):
                    with self.assertRaises(SystemExit) as stopped:
                        rrs.main()
                self.assertEqual(stopped.exception.code, 1)
                stdout.write.assert_any_call(
                    f"\n总分均值 (2/2 条): 50.00 | 分级: ACCEPT=1, REJECT=1 | 失败: 1 条 -> {scores}"
                )
                ledger = [row for _, row in aro.read_records(scores)]
                result = [row for _, row in aro.read_records(merged)]
                for rows in (ledger, result):
                    self.assertEqual([row["final_score"] for row in rows], [100.0, 0.0])
                    self.assertEqual(rows[1]["decision"], "REJECT")
                    self.assertIn("input too long", rows[1]["_rm_error"])
                self.assertEqual(len(result[1]["scores"]), 10)
                self.assertEqual(set(result[1]["scores"].values()), {0})

                with patch.object(rrs, "call_vllm", return_value=success) as retry:
                    rrs.main()
                    retry.assert_called_once()
                    self.assertEqual(retry.call_args.args[4], "long input")
                rescored = [row for _, row in aro.read_records(merged)]
                self.assertEqual(rescored[0], result[0])
                self.assertEqual(rescored[1]["final_score"], 100.0)
                self.assertNotIn("_rm_error", rescored[1])


if __name__ == "__main__":
    unittest.main()
