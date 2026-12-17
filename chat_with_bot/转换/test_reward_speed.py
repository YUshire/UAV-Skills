"""RM 的请求、诊断、并发与小样本实验。全程离线。"""
import argparse
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

import benchmark_reward_scoring as ab
import run_reward_scoring as rm
from test_scoring_pipeline import _make_score_obj, _mk_record


def setUpModule():
    """1216 未切换时显式测候选文件，切换后测正式入口。"""
    global rm
    staged = rm.SCRIPT_DIR / "data/rm_ab_1216/stage/run_reward_scoring.py"
    if staged.exists() and staged != Path(rm.__file__):
        spec = importlib.util.spec_from_file_location("staged_scorer", staged)
        candidate = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(candidate)
        candidate.SCRIPT_DIR = rm.SCRIPT_DIR
        candidate.PROMPT_FILE = candidate.DEFAULT_PROMPT = rm.DEFAULT_PROMPT
        unittest.addModuleCleanup(setattr, sys.modules[__name__], "rm", rm)
        unittest.addModuleCleanup(setattr, ab, "rm", ab.rm)
        rm = ab.rm = candidate


class TestRequests(unittest.TestCase):
    def trial(self, arm, responses):
        args = argparse.Namespace(api_base="http://test", api_key="EMPTY", model="test",
                                  max_tokens=12288, temperature=0., timeout=60,
                                  disable_thinking=False, input_field="input", use_cached_input=True)
        attempts = []
        with patch.object(rm, "call_vllm", side_effect=responses) as send, patch("sys.stderr", new_callable=io.StringIO) as log:
            result = rm.score_one(1, 1, _mk_record(input="same"), args, attempts=attempts, **ab.ARMS[arm])
        self.assertIsNone(result[4])
        self.assertTrue(all(c.args[4] == "same" for c in send.call_args_list))
        return [(c.args[5], c.args[6], c.args[8], c.kwargs) for c in send.call_args_list], attempts, log.getvalue()

    def test_requests(self):
        ok = (json.dumps(_make_score_obj()), {}, "stop")
        cut = ("", {"completion_tokens_details": {"reasoning_tokens": 12198}}, "length")
        original = (12288, 0., False, {})
        fallback = (4096, 0., True, {})
        calls, trace, log = self.trial("control", [cut, cut, ok])
        self.assertEqual(calls, [original, (20480, 0., False, {}), fallback])
        self.assertIn("finish_reason=length", log)
        self.assertIn("reasoning_tokens=12198", log)
        self.assertEqual(len(trace), 3)
        self.assertEqual(self.trial("A", [ok])[0], [original])
        self.assertEqual(self.trial("A", [cut, cut, ok])[0], [original, (16384, 0.4, False, {}), fallback])
        self.assertEqual(self.trial("A", [("", {}, "stop"), ok])[0][1], (12288, 0.15, False, {}))
        self.assertEqual(self.trial("B", [cut, cut, ok])[0], [
            (12288, 0.6, False, {"top_p": 0.95}), (20480, 0.6, False, {"top_p": 0.95}), fallback])

    def test_context_is_not_a_length_retry(self):
        bad = HTTPError("http://test", 400, "bad", {}, io.BytesIO(
            b"maximum context length is 90000 tokens, 82000 input tokens"))
        calls, attempts, log = self.trial("A", [bad, (json.dumps(_make_score_obj()), {}, "stop")])
        self.assertEqual(calls[1], (7872, 0., False, {}))
        self.assertEqual(attempts[0]["error"], "context_length")
        self.assertIn("context_limit=90000", log)

    def test_payload_and_repetition(self):
        opener = MagicMock()
        response = {"choices": [{"message": {"reasoning_content": "private" * 600}, "finish_reason": "length"}]}
        opener.open.return_value.__enter__.return_value.read.return_value = json.dumps(response).encode()
        _, usage, _ = rm.call_vllm(opener, "http://test", "EMPTY", "test", "abc", 12288, 0., 60, False)
        self.assertEqual(json.loads(opener.open.call_args.args[0].data), {
            "model": "test", "messages": [{"role": "user", "content": "abc"}],
            "temperature": 0., "max_tokens": 12288})
        self.assertGreater(usage["reasoning_tail_repeat"], 0.95)
        self.assertNotIn("private", str(usage))
        self.assertIsNone(rm.repeated_tail_fraction(""))


class TestPipeline(unittest.TestCase):
    def test_shared_limit_order_and_resume(self):
        active = peak = 0
        lock = threading.Lock()

        def grade(*args):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(active, peak)
            time.sleep(0.01)
            with lock:
                active -= 1
            return json.dumps(_make_score_obj()), {}, "stop"

        with tempfile.TemporaryDirectory() as tmp:
            sources = [Path(tmp) / f"batch_{i}.jsonl" for i in range(3)]
            for source in sources:
                source.write_text("".join(json.dumps(_mk_record(input="txt", session_key=str(j))) + "\n"
                                          for j in range(4)), encoding="utf-8")
            argv = ["rm", "--concurrency", "2", "--pipeline-files", "--use-cached-input", "-i", *map(str, sources)]
            with patch.object(sys, "argv", argv), patch.object(rm, "call_vllm", side_effect=grade) as send, \
                    patch("sys.stderr"), patch("sys.stdout"):
                rm.main()
                rm.main()
                self.assertEqual(send.call_count, 12)
                self.assertEqual(peak, 2)
            for source in sources:
                scores, merged = rm.resolve_batch_outputs(source)
                for path in (scores, merged):
                    self.assertEqual([r["session_key"] for _, r in rm.read_records(path)], ["0", "1", "2", "3"])
            with patch.object(sys, "argv", argv + [str(sources[0])]), patch("sys.stderr"):
                with self.assertRaises(SystemExit):
                    rm.main()


class TestExperiment(unittest.TestCase):
    def test_idle_fail_closed(self):
        idle = 'vllm:num_requests_running{engine="0"} 0.0\nvllm:num_requests_waiting{engine="0"} 0.0'
        self.assertTrue(ab.idle(idle))
        for bad in ("", idle.splitlines()[0], idle + '\nvllm:num_requests_running{engine="1"} 1.0'):
            self.assertFalse(ab.idle(bad))

    def test_offline_full_experiment(self):
        cases = []
        for i in range(80):
            meta = dict(kind=["first", "bumped", "fallback", "first"][i % 4],
                        row=i + 1, prompt_tokens=35000 if i % 2 else 16000, record_hash=str(i))
            score = _make_score_obj()
            score.update(final_score=100., decision="ACCEPT" if i < 60 else "REJECT")
            cases.append((meta, _mk_record(), score))
        subset = ab.sample(cases, 40, 1216)
        self.assertEqual(subset, ab.sample(cases, 40, 1216))
        self.assertEqual(len(subset), 40)
        with tempfile.TemporaryDirectory() as tmp, patch.object(ab, "wait_idle") as idle, \
                patch.object(rm, "load_prompt_template", return_value=rm.INPUT_MARKER), \
                patch.object(rm, "call_vllm", return_value=(json.dumps(_make_score_obj()), {}, "stop")) as send, \
                patch("sys.stdout"):
            ab.run(subset, Path(tmp), 3)
            self.assertEqual(idle.call_count, 3)
            self.assertEqual(send.call_count, 120)
            report = json.loads((Path(tmp) / "report.json").read_text())
            self.assertEqual(report["A"]["vs_control"]["mae"], 0)
            self.assertFalse(report["A"]["eligible_for_review"])
            self.assertLess(report["B"]["vs_history"]["decision_agreement"], 1)
            self.assertFalse(ab.compare([cases[0][2]], [{"score": None, "failed": True}])["identical"])


if __name__ == "__main__":
    unittest.main()
