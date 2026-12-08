#!/usr/bin/env python3
"""阶段 4 前置批测打分：默认直接读取阶段 2 产出的 *_sft.jsonl 并实时拼装评审提示词（也兼容已含 input 字段的 *_sft_reward*.jsonl），调用 RM 模型批量打分并可选自动合并输出。

用法示例：
  python3 run_reward_scoring.py
  python3 run_reward_scoring.py -i data/chat_output_traces_sft.jsonl --concurrency 14 --resume
  python3 run_reward_scoring.py --limit 1 --no-attach -o /tmp/smoke_scores.jsonl
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
import re
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from attach_reward_outputs import attach_file, extract_summary
from convert_traces_to_sft import read_records

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_PROMPT = SCRIPT_DIR.parent.parent / "docs" / "score_prompt.md"
INPUT_MARKER = "{{EVAL_INPUT}}"
EXPECTED_FIELDS = (
    "all_type",
    "difficulty",
    "task_type",
    "scenario",
    "structure_type",
    "position_type",
    "uav_assignment",
    "slots",
)

# ===== 改这里（改完直接运行 python3 run_reward_scoring.py；命令行参数可临时覆盖）=====
INPUT_FILE = SCRIPT_DIR / "data" / "chat_output_traces_sft.jsonl"                 # 阶段 2 SFT 输入（也兼容含 input 字段的 *_sft_reward.jsonl）
PROMPT_FILE = DEFAULT_PROMPT                                                      # 评审提示词模板（输入无 input 字段时实时拼装）
SCORES_OUT = SCRIPT_DIR / "data" / "score_results_deepseek.jsonl"                 # 原始打分输出
MERGED_OUT = SCRIPT_DIR / "data" / "chat_output_traces_sft_scored.jsonl"          # 阶段 4 合并输出（不含冗余 input 列）

API_BASE = "http://172.29.232.169:8000/v1"   # 模型服务地址（http://HOST:PORT/v1）
MODEL = "DeepSeek-V4.1-Flash"             # 模型 ID（与 /v1/models 返回的 id 一致）
API_KEY = "EMPTY"

LIMIT = None           # 只打分前 N 条（如先测 5 条填 5）；设为 None 打分全部
CONCURRENCY = 16        # 并发线程数
MAX_TOKENS = 12288     # 每次打分最大输出 tokens（含推理思考+JSON，遇 length 截断会自动扩容）
TIMEOUT = 600          # 单条请求超时秒数
RESUME = True          # True=断点续跑（跳过已成功打分的条目）；False=重头覆盖
AUTO_ATTACH = True     # True=打分结束后自动合并生成 MERGED_OUT；False=不自动合并
# =================================================================================

DEFAULT_INPUT = Path(INPUT_FILE)
DEFAULT_SCORES_OUT = Path(SCORES_OUT)
DEFAULT_MERGED_OUT = Path(MERGED_OUT)
DEFAULT_API_BASE = API_BASE
DEFAULT_MODEL = MODEL
DEFAULT_API_KEY = API_KEY

THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL)
TRAJ_THINK_RE = re.compile(r"(<think>)(.*?)(</think>)", re.DOTALL)
JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*\})\s*```", re.DOTALL | re.IGNORECASE)
CTX_MAX_RE = re.compile(r"maximum context length is (\d+) tokens", re.IGNORECASE)
CTX_PROMPT_RES = (
    re.compile(r"(?:at least\s+)?(\d+)\s+input tokens", re.IGNORECASE),
    re.compile(r"\(\s*(\d+)\s+in the messages", re.IGNORECASE),
    re.compile(r"your request has (\d+)\s+tokens", re.IGNORECASE),
)


def normalize_place_names(value: Any):
    for name in value if isinstance(value, list) else [value]:
        if isinstance(name, str) and name.strip():
            yield name.strip()


def find_place_names(value: Any, question: str = ""):
    if isinstance(value, dict):
        # 直给经纬度场景：place 为坐标字典且 place_name 未出现在用户指令 q 中时，不将其误判为需查地点库的地名
        is_coord_place = isinstance(value.get("place"), dict) and (
            "longitude" in value["place"] or "latitude" in value["place"]
        )
        for key, child in value.items():
            if key in ("place_name", "placename"):
                for name in normalize_place_names(child):
                    if is_coord_place and question and name not in question:
                        continue
                    yield name
            else:
                yield from find_place_names(child, question)
    elif isinstance(value, list):
        for child in value:
            yield from find_place_names(child, question)


def infer_uav_assignment(record: dict[str, Any], slots: Any) -> str | None:
    if isinstance(slots, dict) and slots.get("uav"):
        return "指定无人机"
    source = record.get("source")
    if isinstance(source, dict):
        for entry in source.get("reachable_rows") or []:
            sheet = entry.get("sheet") if isinstance(entry, dict) else None
            if isinstance(sheet, str) and sheet.startswith("不指定无人机"):
                return "不指定无人机"
    return None


def build_eval_input(record: dict[str, Any]) -> dict[str, Any]:
    question = record.get("q")
    if not isinstance(question, str) or not question.strip():
        raise ValueError("q 应为非空字符串")
    messages = record.get("message", record.get("messages"))
    if not isinstance(messages, list) or not messages or not all(
        isinstance(message, dict) and isinstance(message.get("role"), str)
        for message in messages
    ):
        raise ValueError("message 或 messages 应为非空的角色消息数组")

    annotations = record.get("expected")
    if annotations is None:
        annotations = {}
    if not isinstance(annotations, dict):
        raise ValueError("expected 应为对象或 null")

    expected = {field: annotations.get(field, record.get(field)) for field in EXPECTED_FIELDS}
    if "uav_assignment" not in annotations and "uav_assignment" not in record:
        expected["uav_assignment"] = infer_uav_assignment(record, expected["slots"])

    if "place_name" in record:
        places = normalize_place_names(record["place_name"])
    else:
        places = find_place_names(expected["slots"], question)

    trajectory = json.dumps(messages, ensure_ascii=False)
    trajectory = trajectory.replace("<trajectory>", r"\u003ctrajectory>")
    trajectory = trajectory.replace("</trajectory>", r"\u003c/trajectory>")
    return {
        "q": question,
        "place_name": list(dict.fromkeys(places)),
        "expected": expected,
        "message": f"<trajectory>\n{trajectory}\n</trajectory>",
    }


def load_prompt_template(prompt_path: Path) -> str:
    prompt = prompt_path.read_text(encoding="utf-8")
    if prompt.count(INPUT_MARKER) != 1:
        raise ValueError(f"评分模板须包含且仅包含一个 {INPUT_MARKER} 占位符：{prompt_path}")
    return prompt


def render_eval_prompt(record: dict[str, Any], prompt_template: str) -> str:
    payload = json.dumps(build_eval_input(record), ensure_ascii=False, indent=2)
    return prompt_template.replace(INPUT_MARKER, payload)


def parse_context_length_error(body: str) -> tuple[int, int, bool] | None:
    """Parse vLLM 400 context-length error -> (max_len, prompt_toks, is_lower_bound)."""
    m_max = CTX_MAX_RE.search(body)
    if not m_max:
        return None
    max_len = int(m_max.group(1))
    is_lower_bound = "at least" in body.lower()
    for pat in CTX_PROMPT_RES:
        m_p = pat.search(body)
        if m_p:
            return max_len, int(m_p.group(1)), is_lower_bound
    return max_len, max_len, True


def strip_thinking(text: str) -> str:
    s = THINK_RE.sub("", text).strip()
    if "<think>" in s and "</think>" not in s:
        s = s.split("<think>", 1)[0].strip()
    return s


REQUIRED_P_DIMS = ("P1", "P2", "P3", "P4", "P5")
REQUIRED_G_DIMS = ("G1", "G2", "G3", "G4", "G5")
VALID_SCORE_VALUES = {0, 1, 2, 3, 4, "N/A"}


def normalize_and_validate_score(obj: Any) -> bool:
    """校验 RM 输出是否为完整十维度评分 JSON，并将字符串数字分数归一化为 int。"""
    if not isinstance(obj, dict):
        return False
    pd = obj.get("process_dimensions")
    gd = obj.get("terminal_dimensions")
    if not isinstance(pd, dict) or not isinstance(gd, dict):
        return False
    for grp, req_keys in ((pd, REQUIRED_P_DIMS), (gd, REQUIRED_G_DIMS)):
        for k in req_keys:
            item = grp.get(k)
            if not isinstance(item, dict):
                return False
            sc = item.get("score")
            if isinstance(sc, str) and sc.strip() in {"0", "1", "2", "3", "4"}:
                sc = int(sc.strip())
                item["score"] = sc
            if isinstance(sc, bool) or sc not in VALID_SCORE_VALUES:
                return False
    return True


def _iter_balanced_json_objects(text: str):
    """扫描文本中所有顶层配平的 `{...}` 候选片段，避免被前面引用的小 JSON（如 tool_call 片段）截胡。"""
    n = len(text)
    i = 0
    while i < n:
        start = text.find("{", i)
        if start < 0:
            break
        depth = 0
        in_str = False
        esc = False
        end = -1
        for j in range(start, n):
            ch = text[j]
            if esc:
                esc = False
                continue
            if ch == "\\" and in_str:
                esc = True
                continue
            if ch == '"':
                in_str = not in_str
                continue
            if not in_str:
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        end = j
                        break
        if end < 0:
            break
        yield text[start : end + 1]
        i = end + 1


def extract_json_object(text: str) -> dict[str, Any]:
    cleaned = strip_thinking(text)
    candidates: list[str] = [m.group(1).strip() for m in JSON_FENCE_RE.finditer(cleaned)]
    candidates.extend(_iter_balanced_json_objects(cleaned))
    valid_objs: list[dict[str, Any]] = []
    for cand in candidates:
        try:
            obj = json.loads(cand)
        except json.JSONDecodeError:
            continue
        if normalize_and_validate_score(obj):
            valid_objs.append(obj)
    if valid_objs:
        return valid_objs[-1]
    raise ValueError(f"无法从 RM 返回文本中解析完整十维度评分 JSON（前 300 字）：{cleaned[:300]}")


def compact_trajectory_thinking(prompt_text: str, ratio: float) -> str:
    """When input exceeds model context, shrink inner <think> blocks inside the actual <trajectory> payload while keeping the entire rubric, output schema, tool calls, responses, and visible replies intact."""
    marker = "<trajectory>"
    # Use rfind: the rubric itself mentions `<trajectory>` and `<think>` in instructions; only compact after the final `<trajectory>` tag.
    pos = prompt_text.rfind(marker)
    if pos < 0:
        return prompt_text
    head, traj = prompt_text[:pos], prompt_text[pos:]

    # Shrink verbose <think>...</think> segments proportionally; keep head+tail for reviewability.
    think_keep = max(160, int(1200 * ratio))

    def _shrink_match(m: re.Match[str]) -> str:
        inner = m.group(2)
        if len(inner) <= think_keep * 2 + 60:
            return m.group(0)
        return f"{m.group(1)}{inner[:think_keep]} ... [RM上下文压缩省略 {len(inner) - think_keep * 2} 字符思考过程] ... {inner[-think_keep:]}{m.group(3)}"

    return head + TRAJ_THINK_RE.sub(_shrink_match, traj)


def call_vllm(
    opener: urllib.request.OpenerDirector,
    api_base: str,
    api_key: str,
    model: str,
    prompt_text: str,
    max_tokens: int,
    temperature: float,
    timeout: int,
    disable_thinking: bool,
) -> tuple[str, dict[str, Any], str | None]:
    url = api_base.rstrip("/") + "/chat/completions"
    payload: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "user", "content": prompt_text}],
        "max_tokens": max_tokens,
        "temperature": temperature,
    }
    if disable_thinking:
        payload["chat_template_kwargs"] = {"enable_thinking": False}
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
    )
    with opener.open(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    choice = data["choices"][0]
    msg = choice["message"]
    content = msg.get("content") or ""
    usage = data.get("usage") or {}
    return content, usage, choice.get("finish_reason")


def record_unique_key(record: dict[str, Any], idx: int) -> str:
    """每条轨迹的唯一键：优先 session_key，避免多表或单表内 case_id 重号互相覆盖。"""
    skey = record.get("session_key")
    if isinstance(skey, str) and skey.strip():
        return skey.strip()
    return f"row:{idx}"


def score_one(
    idx: int,
    total: int,
    record: dict[str, Any],
    args: argparse.Namespace,
    prompt_template: str | None = None,
) -> tuple[int, str, str, dict[str, Any] | None, str | None, float]:
    qid = str(record.get("q_id") or record.get("case_id") or idx)
    ukey = record_unique_key(record, idx)
    prompt_text = record.get(args.input_field)
    if not isinstance(prompt_text, str) or not prompt_text.strip():
        if prompt_template is None:
            return idx, ukey, qid, None, f"缺少非空 {args.input_field} 字段且未提供评审模板", 0.0
        try:
            prompt_text = render_eval_prompt(record, prompt_template)
        except ValueError as exc:
            return idx, ukey, qid, None, f"动态拼装打分提示词失败：{exc}", 0.0

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    t0 = time.monotonic()
    cur_prompt = prompt_text
    cur_max_tokens = args.max_tokens
    cur_disable_thinking = args.disable_thinking
    max_cap = 20480
    note: str | None = None
    last_err: str | None = None

    for attempt in range(4):
        try:
            content, usage, finish_reason = call_vllm(
                opener,
                args.api_base,
                args.api_key,
                args.model,
                cur_prompt,
                cur_max_tokens,
                args.temperature,
                args.timeout,
                cur_disable_thinking,
            )
            try:
                parsed = extract_json_object(content)
            except ValueError as parse_exc:
                # 思考耗尽额度时先扩容一次，仍打转则自动回退关闭思考兜底，避免无限空耗
                if finish_reason == "length":
                    if not cur_disable_thinking:
                        if cur_max_tokens < max_cap:
                            cur_max_tokens = max_cap
                            note = f"bumped_max_tokens_to_{cur_max_tokens}"
                            continue
                        cur_disable_thinking = True
                        cur_max_tokens = min(4096, max_cap)
                        note = "fallback_disable_thinking"
                        continue
                    last_err = f"输出被 max_tokens={cur_max_tokens} 截断（finish_reason=length，关闭思考后仍未完整输出）"
                    break
                raise parse_exc
            out: dict[str, Any] = {"q_id": qid, "_row_index": idx}
            skey = record.get("session_key")
            if isinstance(skey, str) and skey.strip():
                out["session_key"] = skey.strip()
            out.update(parsed)
            if note:
                out["_rm_note"] = note
            if usage:
                out["_rm_usage"] = {
                    k: usage[k]
                    for k in ("prompt_tokens", "completion_tokens", "total_tokens")
                    if k in usage
                }
            return idx, ukey, qid, out, None, time.monotonic() - t0
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="ignore")
            ctx_info = parse_context_length_error(body)
            if exc.code == 400 and ctx_info is not None:
                max_len, prompt_toks, is_lower_bound = ctx_info
                headroom = max_len - prompt_toks - 128
                if not is_lower_bound and headroom >= 1200 and cur_max_tokens > headroom:
                    cur_max_tokens = headroom
                    max_cap = min(max_cap, headroom)
                    note = f"adjusted_max_tokens_to_{cur_max_tokens}"
                    continue
                # vLLM 0.26+ reports "at least N input tokens" when short-circuiting; estimate true tokens from char length too.
                est_prompt_toks = max(prompt_toks, int(len(cur_prompt) / 2.4)) if is_lower_bound else prompt_toks
                target_toks = max_len - 7000
                ratio = max(0.05, min(0.75, target_toks / max(est_prompt_toks, 1) * 0.72))
                compacted = compact_trajectory_thinking(cur_prompt, ratio)
                if len(compacted) < len(cur_prompt):
                    cur_prompt = compacted
                    cur_max_tokens = min(args.max_tokens, 6144)
                    note = f"compacted_trajectory_thinking_to_fit_{max_len}"
                    continue
            last_err = f"HTTP {exc.code}: {body[:300]}"
            if exc.code >= 500 or exc.code == 429:
                time.sleep(2.0 * (attempt + 1))
                continue
            break
        except Exception as exc:
            last_err = str(exc)
            # 思考模式请求超时后直接回退关闭思考，避免连续多次超时拖长总耗时
            if not cur_disable_thinking and (isinstance(exc, TimeoutError) or "timed out" in last_err.lower()):
                cur_disable_thinking = True
                cur_max_tokens = min(4096, max_cap)
                note = "fallback_disable_thinking_on_timeout"
                continue
            time.sleep(1.0)
            continue

    return idx, ukey, qid, None, last_err or "未知错误", time.monotonic() - t0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("-i", "--input", type=Path, default=DEFAULT_INPUT, help="输入 JSONL（默认阶段 2 *_sft.jsonl，也兼容含 input 字段的 *_sft_reward.jsonl）")
    parser.add_argument("--prompt", type=Path, default=PROMPT_FILE, help=f"评审提示词模板（默认：{PROMPT_FILE}；输入无 input 字段时实时拼装）")
    parser.add_argument("-o", "--scores-out", type=Path, default=DEFAULT_SCORES_OUT, help="原始打分结果 JSONL")
    parser.add_argument("-m", "--merged-out", type=Path, default=DEFAULT_MERGED_OUT, help="阶段 4 合并输出 JSONL")
    parser.add_argument("--input-field", default="input", help="评估提示词所在字段（默认：input）")
    parser.add_argument("--api-base", default=DEFAULT_API_BASE, help=f"vLLM API 地址（默认：{DEFAULT_API_BASE}）")
    parser.add_argument("--api-key", default=DEFAULT_API_KEY, help="API Key")
    parser.add_argument("--model", default=DEFAULT_MODEL, help=f"RM 模型名（默认：{DEFAULT_MODEL}）")
    parser.add_argument("--max-tokens", type=int, default=MAX_TOKENS, help=f"每次打分最大输出 tokens（默认 {MAX_TOKENS}）")
    parser.add_argument("--temperature", type=float, default=0.0, help="采样温度（默认 0.0）")
    parser.add_argument("--concurrency", type=int, default=CONCURRENCY, help=f"并发线程数（默认 {CONCURRENCY}）")
    parser.add_argument("--timeout", type=int, default=TIMEOUT, help=f"单条请求超时秒数（默认 {TIMEOUT}）")
    parser.add_argument("--limit", type=int, default=LIMIT, help=f"仅跑前 N 条（默认：{LIMIT}，None 表示全部）")
    parser.add_argument("--resume", action=argparse.BooleanOptionalAction, default=RESUME, help=f"跳过 scores-out 中已成功打分的条目（默认：{RESUME}）")
    parser.add_argument("--disable-thinking", action="store_true", help="向 vLLM 传 enable_thinking=false 关闭推理思考以提速")
    parser.add_argument("--no-attach", action="store_true", help="不自动调用 attach_reward_outputs 生成合并文件")
    args = parser.parse_args()

    records = [rec for _, rec in read_records(args.input)]
    if args.limit is not None:
        records = records[: args.limit]
    if not records:
        parser.exit(1, f"输入文件为空: {args.input}\n")

    existing_ok: dict[str, dict[str, Any]] = {}
    if args.resume and args.scores_out.exists():
        for line_no, obj in read_records(args.scores_out):
            if normalize_and_validate_score(obj):
                skey = obj.get("session_key")
                ridx = obj.get("_row_index")
                if isinstance(skey, str) and skey.strip():
                    existing_ok[skey.strip()] = obj
                elif isinstance(ridx, int):
                    existing_ok[f"row:{ridx}"] = obj
                elif obj.get("q_id") is not None:
                    existing_ok[f"qid:{obj['q_id']}"] = obj

    pending: list[tuple[int, dict[str, Any]]] = []
    for i, rec in enumerate(records, 1):
        ukey = record_unique_key(rec, i)
        qid = str(rec.get("q_id") or rec.get("case_id") or i)
        if ukey not in existing_ok and f"qid:{qid}" not in existing_ok:
            pending.append((i, rec))

    needs_render = any(
        not (isinstance(rec.get(args.input_field), str) and rec[args.input_field].strip())
        for _, rec in pending
    )
    prompt_template = load_prompt_template(args.prompt) if needs_render else None

    mode_tag = f"on-the-fly({args.prompt.name})" if needs_render else f"field:{args.input_field}"
    print(
        f"[RM] 输入 {len(records)} 条（复用已有 {len(records) - len(pending)} 条，待评 {len(pending)} 条）| model={args.model} | concurrency={args.concurrency} | prompt={mode_tag}",
        file=sys.stderr,
    )

    args.scores_out.parent.mkdir(parents=True, exist_ok=True)
    results_map: dict[str, dict[str, Any]] = dict(existing_ok)
    errors: list[tuple[str, str]] = []
    lock = threading.Lock()
    stream_mode = "a" if (args.resume and args.scores_out.exists()) else "w"

    with args.scores_out.open(stream_mode, encoding="utf-8") as f_out:
        with ThreadPoolExecutor(max_workers=max(1, args.concurrency)) as pool:
            futs = [pool.submit(score_one, i, len(records), rec, args, prompt_template) for i, rec in pending]
            for fut in as_completed(futs):
                idx, ukey, qid, out, err, elapsed = fut.result()
                with lock:
                    if out is not None:
                        results_map[ukey] = out
                        f_out.write(json.dumps(out, ensure_ascii=False) + "\n")
                        f_out.flush()
                        _, avg, crits = extract_summary(out)
                        note = f" [{out['_rm_note']}]" if out.get("_rm_note") else ""
                        print(
                            f"  OK  [{idx:>2}/{len(records)}] {qid:<12} avg={avg} crit={crits} ({elapsed:.1f}s){note}",
                            file=sys.stderr,
                        )
                    else:
                        errors.append((qid, err or "error"))
                        print(f"  ERR [{idx:>2}/{len(records)}] {qid:<12} {err} ({elapsed:.1f}s)", file=sys.stderr)

    # Rewrite scores_out in original input order (clean deduplicated file, keyed by unique record key)
    ordered_rows = []
    for i, rec in enumerate(records, 1):
        ukey = record_unique_key(rec, i)
        qid = str(rec.get("q_id") or rec.get("case_id") or i)
        matched_row = results_map.get(ukey) or results_map.get(f"qid:{qid}")
        if matched_row is not None:
            ordered_rows.append(matched_row)
    if ordered_rows:
        fd, tmp_name = tempfile.mkstemp(dir=args.scores_out.parent, prefix=".scores_", suffix=".jsonl")
        tmp_p = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as tmp_f:
                for row in ordered_rows:
                    tmp_f.write(json.dumps(row, ensure_ascii=False) + "\n")
            tmp_p.chmod(0o644)
            tmp_p.replace(args.scores_out)
        finally:
            tmp_p.unlink(missing_ok=True)

    avgs = []
    print("\n=== RM 打分汇总 ===")
    print(f"{'Q_ID':<14} {'AVG':>7} {'CRIT_VIOLATIONS'}")
    for row in ordered_rows:
        _, avg, crits = extract_summary(row)
        if avg is not None:
            avgs.append(avg)
        print(f"{row['q_id']:<14} {str(avg):>7} {crits}")
    if avgs:
        print(f"\n均值 ({len(avgs)}/{len(records)} 条): {sum(avgs)/len(avgs):.3f} | 失败: {len(errors)} 条 -> {args.scores_out}")
    else:
        print(f"\n完成 {len(ordered_rows)}/{len(records)} 条，失败 {len(errors)} 条 -> {args.scores_out}")

    if AUTO_ATTACH and not args.no_attach and ordered_rows and args.merged_out is not None:
        total, matched = attach_file(args.input, args.scores_out, args.merged_out)
        print(f"已自动合并 Stage 4 输出 ({matched}/{total}) -> {args.merged_out}")

    if errors:
        sys.exit(1)


if __name__ == "__main__":
    main()
