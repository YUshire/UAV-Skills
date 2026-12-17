#!/usr/bin/env python3
"""阶段 4 前置批测打分：默认直接读取阶段 2 产出的 *_sft.jsonl 并实时拼装评审提示词（也兼容已含 input 字段的 *_sft_reward*.jsonl），调用 RM 模型批量打分并可选自动合并输出。

用法示例：
  python3 run_reward_scoring.py
  python3 run_reward_scoring.py -i data/chat_output_traces_sft.jsonl --concurrency 14 --resume
  python3 run_reward_scoring.py --limit 1 --no-attach -o /tmp/smoke_scores.jsonl
"""

from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import nullcontext
from copy import deepcopy
import hashlib
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from attach_reward_outputs import (
    attach_file, compute_composite_score, legacy_qid, load_scores, match_score,
    normalize_critical_violations, score_record_hash, score_session_key,
)
from convert_traces_to_sft import read_records
from filter_sft_clean import RE_CONCENTRIC_DIR, get_valid_fleet_cols, run_objective_audit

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
# 多文件批量打分配置（与 chat_multi.py 对齐；非空时按列表逐文件独立打分、断点续跑并分别落盘）
INPUT_FILES = [
    SCRIPT_DIR / "data" / "chat_output_traces_qwen35_4b_base_sft.jsonl",
]
OUTPUT_TAG = ""                        # 非空时附加到每个输出文件名末尾（如 "_rm2"），避免覆盖旧打分
CLEAR_OUTPUT_BEFORE_RUN = False        # True=运行前清空对应打分账本/合并文件；False=保留旧分做断点续跑

INPUT_FILE = SCRIPT_DIR / "data" / "chat_output_traces_sft.jsonl"                 # 单文件兜底输入（仅 INPUT_FILES 为空时生效）
PROMPT_FILE = DEFAULT_PROMPT                                                      # 评审提示词模板（输入无 input 字段时实时拼装）
SCORES_OUT = SCRIPT_DIR / "data" / "score_results_deepseek.jsonl"                 # 单文件兜底打分输出
MERGED_OUT = SCRIPT_DIR / "data" / "chat_output_traces_sft_scored.jsonl"          # 单文件兜底合并输出

API_BASE = "http://172.29.232.169:8000/v1"   # 模型服务地址（http://HOST:PORT/v1）
MODEL = "DeepSeek-V4.1-Flash"             # 模型 ID（与 /v1/models 返回的 id 一致）
API_KEY = "EMPTY"

LIMIT = None           # 每个文件只打分前 N 条（如先测 5 条填 5）；设为 None 打分全部
CONCURRENCY = 16        # 并发线程数
MAX_TOKENS = 12288     # 每次打分最大输出 tokens（思考模型需留足推理+JSON 预算）
TIMEOUT = 600          # 单条请求超时秒数
RESUME = True          # True=断点续跑（跳过对应 scores 文件中已成功打分的条目）；False=重头覆盖
STRICT_CONFIG_HASH = False  # True=提示词/模型配置变化时强制重评全部旧分；False=默认按 session_key 与轨迹内容续跑
AUTO_ATTACH = True     # True=每个文件打分结束后自动合并生成对应的 *_scored.jsonl；False=不自动合并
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


def _sanitize_missing_place_slots(obj: Any, question: str) -> Any:
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k in ("place", "place_name", "placename") and isinstance(v, str) and v not in question:
                continue
            out[k] = _sanitize_missing_place_slots(v, question)
        return out
    if isinstance(obj, list):
        return [_sanitize_missing_place_slots(x, question) for x in obj]
    return deepcopy(obj)


def build_eval_input(record: dict[str, Any], include_objective_audit: bool = True) -> dict[str, Any]:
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
    for opt_field in ("return_after_each_task", "collaboration_mode", "location_relation"):
        val = annotations.get(opt_field, record.get(opt_field))
        if val not in (None, "", [], {}):
            expected[opt_field] = val

    source = record.get("source") if isinstance(record.get("source"), dict) else {}
    null_type = (
        annotations.get("null_type")
        or record.get("null_type")
        or record.get("null-type")
        or (source.get("null_reason") or source.get("unsupported_constraint") if source.get("template_id") else None)
    )
    if isinstance(null_type, str) and null_type.strip():
        null_type = null_type.strip()
        if null_type == "逐圈" and not RE_CONCENTRIC_DIR.search(question):
            null_type = None
        elif null_type == "限时搜索":
            expected["null_type"] = null_type
            expected["null_expectation"] = (
                "本条涉及限时搜索：若用户要求含起降转场在内的整趟严格墙钟限时，或搜索阶段时限超过 1200 秒（20 分钟，如 30 分钟/1500 秒），"
                "系统不支持须拦截拒答；若仅限定区域内搜索阶段时长且不超过 1200 秒，则属于支持的搜索超时（search_timeout），可正常规划。"
            )
        else:
            expected["null_type"] = null_type
            expected["null_expectation"] = (
                f"本条为负例/受阻样本（原因：{null_type}），受阻部分预期应拦截或反问澄清"
                "（完全独立的异机多组按组隔离：合法组可正常规划、受阻组须拦截/反问）；"
                "若 slots 含改写前来源字段，仅作来源参考，严禁据此要求对受阻部分强行规划。"
            )
    else:
        null_type = None

    if "place_name" in record:
        places = normalize_place_names(record["place_name"])
    else:
        places = find_place_names(expected["slots"], question)
    places_list = list(dict.fromkeys(places))

    if null_type == "地点缺失":
        places_list = [p for p in places_list if p in question]
        expected["slots"] = _sanitize_missing_place_slots(expected.get("slots"), question)

    trajectory = json.dumps(messages, ensure_ascii=False)
    trajectory = trajectory.replace("<trajectory>", r"\u003ctrajectory>")
    trajectory = trajectory.replace("</trajectory>", r"\u003c/trajectory>")
    out: dict[str, Any] = {
        "q": question,
        "place_name": places_list,
        "expected": expected,
        "message": f"<trajectory>\n{trajectory}\n</trajectory>",
    }
    if include_objective_audit:
        out["objective_audit"] = run_objective_audit(record, valid_cols=get_valid_fleet_cols())
    return out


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
    """校验 RM 输出是否为完整十维度评分 JSON，并将字符串数字分数与 critical_violations 归一化。"""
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
            if sc != "N/A" and (type(sc) is not int or sc not in VALID_SCORE_VALUES):
                return False
            if k in {"G1", "G5"} and sc == "N/A":
                return False
    crit = obj.get("critical_violations")
    if not isinstance(crit, list):
        return False
    obj["critical_violations"] = normalize_critical_violations(crit)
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


def repeated_tail_fraction(text: str) -> float | None:
    """末尾 4096 字中重复的 64 字片段占比。只用于诊断，不记录原文或干预生成。"""
    if not isinstance(text, str) or len(text) < 512:
        return None
    tail = text[-4096:]
    n = len(tail) - 63
    return round(1 - len({tail[i:i + 64] for i in range(n)}) / n, 4)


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
    *,
    top_p: float | None = None,
) -> tuple[str, dict[str, Any], str | None]:
    url = api_base.rstrip("/") + "/chat/completions"
    payload: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "user", "content": prompt_text}],
        "max_tokens": max_tokens,
        "temperature": temperature,
    }
    if top_p is not None:
        payload["top_p"] = top_p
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
    if choice.get("finish_reason") == "length":
        reasoning = msg.get("reasoning") or msg.get("reasoning_content")
        if not reasoning and "<think>" in content:
            reasoning = content.split("<think>", 1)[1].split("</think>", 1)[0]
        usage["reasoning_tail_repeat"] = repeated_tail_fraction(reasoning)
    return content, usage, choice.get("finish_reason")


def record_unique_key(record: dict[str, Any], idx: int) -> str:
    """每条轨迹的唯一键：优先 session_key，避免多表或单表内 case_id 重号互相覆盖。"""
    skey = score_session_key(record)
    return f"session:{skey}" if skey else f"row:{idx}"


def scoring_config_hash(args: argparse.Namespace) -> str:
    files = (Path(__file__), SCRIPT_DIR / "filter_sft_clean.py")
    config = {
        field: getattr(args, field)
        for field in ("model", "api_base", "temperature", "max_tokens", "disable_thinking",
                      "timeout", "input_field", "use_cached_input")
    }
    config["code"] = [hashlib.sha256(path.read_bytes()).hexdigest() for path in files]
    config["fleet_fields"] = sorted(get_valid_fleet_cols())
    config["prompt"] = hashlib.sha256(args.prompt.read_bytes()).hexdigest() if args.prompt.is_file() else None
    return score_record_hash(config)


def score_one(
    idx: int,
    total: int,
    record: dict[str, Any],
    args: argparse.Namespace,
    prompt_template: str | None = None,
    *,
    attempts: list[dict[str, Any]] | None = None,
    retry_temperature: float | None = None,
    retry_cap: int = 20480,
    thinking_temperature: float | None = None,
    thinking_top_p: float | None = None,
) -> tuple[int, str, str, dict[str, Any] | None, str | None, float]:
    qid = str(record.get("q_id") or record.get("case_id") or idx)
    ukey = record_unique_key(record, idx)
    prompt_text: str | None = None
    has_msgs = isinstance(record.get("message", record.get("messages")), list) and bool(record.get("message", record.get("messages")))
    use_cached = bool(getattr(args, "use_cached_input", False))
    if use_cached or not has_msgs or prompt_template is None:
        cached = record.get(args.input_field)
        if isinstance(cached, str) and cached.strip():
            prompt_text = cached
    if not prompt_text:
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
    cur_temperature = args.temperature
    cur_disable_thinking = args.disable_thinking
    max_cap = retry_cap
    note: str | None = None
    last_err: str | None = None
    length_retry = False

    for attempt in range(5):
        started = time.monotonic()
        # 仅离线对照实验传入采样覆盖项，不让重试温度泄漏到关思考兜底等路径。
        temperature = cur_temperature
        sampling = {}
        if not cur_disable_thinking:
            if thinking_temperature is not None:
                temperature = thinking_temperature
            if length_retry and retry_temperature is not None:
                temperature = retry_temperature
            if thinking_top_p is not None:
                sampling["top_p"] = thinking_top_p
        length_retry = False
        info = dict(attempt=attempt + 1, temperature=temperature, max_tokens=cur_max_tokens,
                    thinking=not cur_disable_thinking, **sampling)
        try:
            content, usage, finish_reason = call_vllm(
                opener,
                args.api_base,
                args.api_key,
                args.model,
                cur_prompt,
                cur_max_tokens,
                temperature,
                args.timeout,
                cur_disable_thinking,
                **sampling,
            )
            details = usage.get("completion_tokens_details")
            info.update(
                finish_reason=finish_reason,
                prompt_tokens=usage.get("prompt_tokens"),
                completion_tokens=usage.get("completion_tokens"),
                reasoning_tokens=(details.get("reasoning_tokens") if isinstance(details, dict) else None),
                reasoning_tail_repeat=usage.get("reasoning_tail_repeat"),
            )
            if info["reasoning_tokens"] is None:
                info["reasoning_tokens"] = usage.get("reasoning_tokens")
            try:
                parsed = extract_json_object(content)
            except ValueError as parse_exc:
                info["error"] = "parse"
                last_err = str(parse_exc)
                # 思考耗尽额度时先扩容一次，仍打转则自动回退关闭思考兜底，避免无限空耗
                if finish_reason == "length":
                    if not cur_disable_thinking:
                        if cur_max_tokens < max_cap:
                            cur_max_tokens = max_cap
                            length_retry = True
                            note = f"bumped_max_tokens_to_{cur_max_tokens}"
                            continue
                        cur_disable_thinking = True
                        cur_max_tokens = min(4096, max_cap)
                        note = "fallback_disable_thinking"
                        continue
                    last_err = f"输出被 max_tokens={cur_max_tokens} 截断（finish_reason=length，关闭思考后仍未完整输出）"
                    break
                cur_temperature = max(cur_temperature, 0.15)
                if attempt >= 2 and not cur_disable_thinking:
                    cur_disable_thinking = True
                    cur_max_tokens = min(4096, max_cap)
                note = "retry_after_parse_error"
                continue
            parsed.pop("_rm_error", None)
            comp = compute_composite_score(parsed, interruptions=record.get("interruptions"))
            if comp["final_score"] is None:
                return idx, ukey, qid, None, f"轨迹无法算分：{comp['decision']}", time.monotonic() - t0
            out = dict(parsed, q_id=qid, _row_index=idx)
            out.pop("session_key", None)
            skey = score_session_key(record)
            if skey:
                out["session_key"] = skey
            out["P_score"] = comp["P_score"]
            out["G_score"] = comp["G_score"]
            out["final_score"] = comp["final_score"]
            out["decision"] = comp["decision"]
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
            last_err = f"HTTP {exc.code}: {body[:300]}"
            ctx_info = parse_context_length_error(body)
            info["error"] = f"http_{exc.code}"
            if exc.code == 400 and ctx_info is not None:
                max_len, prompt_toks, is_lower_bound = ctx_info
                info.update(error="context_length", context_limit=max_len, prompt_tokens=prompt_toks,
                            lower_bound=is_lower_bound)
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
                    cur_max_tokens = min(cur_max_tokens, 6144)
                    max_cap = min(max_cap, cur_max_tokens)
                    note = f"compacted_trajectory_thinking_to_fit_{max_len}"
                    continue
                if not cur_disable_thinking or cur_max_tokens > 2560:
                    cur_disable_thinking = True
                    cur_max_tokens = min(cur_max_tokens, 2560)
                    max_cap = min(max_cap, cur_max_tokens)
                    note = "fallback_disable_thinking_on_400"
                    continue
            if exc.code >= 500 or exc.code == 429:
                time.sleep(2.0 * (attempt + 1))
                continue
            break
        except Exception as exc:
            info["error"] = type(exc).__name__
            last_err = str(exc)
            # 思考模式请求超时后直接回退关闭思考，避免连续多次超时拖长总耗时
            if not cur_disable_thinking and (isinstance(exc, TimeoutError) or "timed out" in last_err.lower()):
                cur_disable_thinking = True
                cur_max_tokens = min(4096, max_cap)
                note = "fallback_disable_thinking_on_timeout"
                continue
            time.sleep(1.0)
            continue
        finally:
            info["seconds"] = round(time.monotonic() - started, 3)
            if attempts is not None:
                attempts.append(info)
            if "error" in info or info.get("finish_reason") == "length":
                print(f"  [RM] [{idx}/{total}] {qid} " + " ".join(
                    f"{key}={value if value is not None else 'unknown'}" for key, value in info.items()
                ), file=sys.stderr)

    return idx, ukey, qid, None, last_err or "未知错误", time.monotonic() - t0


def resolve_batch_outputs(input_path: Path, output_tag: str = "") -> tuple[Path, Path]:
    """根据单个输入轨迹路径与可选 tag 生成独立、不碰撞的打分账本与合并输出路径。"""
    tag = output_tag or ""
    stem = input_path.stem
    short = stem
    if short.startswith("chat_output_traces_"):
        short = short[len("chat_output_traces_"):]
    if short.endswith("_sft"):
        short = short[:-len("_sft")]
    short = short or stem
    scores_out = input_path.parent / f"score_results_{short}{tag}.jsonl"
    merged_out = input_path.parent / f"{stem}{tag}_scored.jsonl"
    return scores_out, merged_out


def score_single_file(
    input_path: Path,
    scores_out: Path,
    merged_out: Path | None,
    args: argparse.Namespace,
    parser: argparse.ArgumentParser,
    shared_pool: ThreadPoolExecutor | None = None,
) -> dict[str, Any]:
    paths = {input_path.resolve(), scores_out.resolve()}
    if len(paths) != 2 or (not args.no_attach and merged_out is not None and merged_out.resolve() in paths):
        parser.error("输入、打分账本与合并输出必须使用不同文件")
    if args.limit is not None and not args.resume and scores_out.exists() and not args.clear:
        parser.error("--limit --no-resume 需要新的 --scores-out 文件")

    if args.clear:
        for p in (scores_out, merged_out):
            if p is not None and p.exists():
                p.unlink()
        print(f"[RM] 已清空旧输出: {scores_out.name}", file=sys.stderr)

    records = [rec for _, rec in read_records(input_path)]
    qid_counts = Counter(legacy_qid(rec) for rec in records)
    session_keys = [key for rec in records if (key := score_session_key(rec))]
    if len(session_keys) != len(set(session_keys)):
        parser.error(f"输入存在重复 session_key，无法安全关联打分: {input_path}")
    if args.limit is not None:
        records = records[: args.limit]
    if not records:
        parser.exit(1, f"输入文件为空: {input_path}\n")

    config_hash = scoring_config_hash(args)
    score_indexes = ({}, {}, {})
    effective_resume = args.resume and not args.clear
    if effective_resume and scores_out.exists():
        score_indexes = load_scores(scores_out)

    existing_ok: dict[str, dict[str, Any]] = {}
    pending: list[tuple[int, dict[str, Any]]] = []
    for i, rec in enumerate(records, 1):
        ukey = record_unique_key(rec, i)
        matched = match_score(rec, i, *score_indexes, qid_counts)
        if matched is not None and matched.get("final_score", 0.0) is not None and normalize_and_validate_score(matched) and (
            not args.strict_config_hash
            or (matched.get("_rm_config_hash") == config_hash and matched.get("_rm_record_hash"))
            or (args.reuse_legacy_scores and "_rm_config_hash" not in matched)
        ):
            existing_ok[ukey] = matched
        else:
            pending.append((i, rec))

    needs_render = bool(pending) and (
        not args.use_cached_input
        or any(not (isinstance(rec.get(args.input_field), str) and rec[args.input_field].strip()) for _, rec in pending)
    )
    prompt_template = load_prompt_template(args.prompt) if needs_render else None

    mode_tag = f"on-the-fly({args.prompt.name})" if needs_render else f"field:{args.input_field}"
    print(
        f"[RM] 文件={input_path.name} | 输入 {len(records)} 条（断点复用 {len(records) - len(pending)} 条，待评 {len(pending)} 条）"
        f"| model={args.model} | concurrency={args.concurrency} | prompt={mode_tag} -> {scores_out.name}",
        file=sys.stderr,
    )

    scores_out.parent.mkdir(parents=True, exist_ok=True)
    results_map: dict[str, dict[str, Any]] = dict(existing_ok)
    errors: list[tuple[str, str]] = []
    stream_mode = "a" if (effective_resume and scores_out.exists()) else "w"

    with scores_out.open(stream_mode, encoding="utf-8") as f_out:
        with (nullcontext(shared_pool) if shared_pool is not None else
              ThreadPoolExecutor(max_workers=max(1, args.concurrency))) as pool:
            futs = {
                pool.submit(score_one, i, len(records), rec, args, prompt_template): i
                for i, rec in pending
            }
            for fut in as_completed(futs):
                idx = futs[fut]
                record = records[idx - 1]
                try:
                    _, ukey, qid, out, err, elapsed = fut.result()
                except Exception as exc:
                    ukey = record_unique_key(record, idx)
                    qid = legacy_qid(record) or str(idx)
                    out, err, elapsed = None, f"{type(exc).__name__}: {exc}", 0.0
                if out is None:
                    error = err or "未知错误"
                    errors.append((qid, error))
                    out = {"q_id": qid, "_row_index": idx, "_rm_error": error}
                    if skey := score_session_key(record):
                        out["session_key"] = skey
                    comp = compute_composite_score(out)
                    out.update({k: comp[k] for k in ("P_score", "G_score", "final_score", "decision")})
                    print(f"  ERR [{idx:>2}/{len(records)}] {qid:<12} score=0.0 {error} ({elapsed:.1f}s)", file=sys.stderr)
                else:
                    note = f" [{out['_rm_note']}]" if out.get("_rm_note") else ""
                    print(
                        f"  OK  [{idx:>2}/{len(records)}] {qid:<12} score={out['final_score']} [{out['decision']}] crit={out['critical_violations']} ({elapsed:.1f}s){note}",
                        file=sys.stderr,
                    )
                out["_rm_config_hash"] = config_hash
                out["_rm_record_hash"] = score_record_hash(record)
                results_map[ukey] = out
                f_out.write(json.dumps(out, ensure_ascii=False) + "\n")
                f_out.flush()

    # Rewrite scores_out in original input order (clean deduplicated file, keyed by unique record key)
    ordered_rows = []
    for i, rec in enumerate(records, 1):
        ukey = record_unique_key(rec, i)
        matched_row = results_map.get(ukey)
        if matched_row is not None:
            ordered_rows.append(matched_row)
    if ordered_rows and args.limit is None:
        fd, tmp_name = tempfile.mkstemp(dir=scores_out.parent, prefix=".scores_", suffix=".jsonl")
        tmp_p = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as tmp_f:
                for row in ordered_rows:
                    tmp_f.write(json.dumps(row, ensure_ascii=False) + "\n")
            tmp_p.chmod(0o644)
            tmp_p.replace(scores_out)
        finally:
            tmp_p.unlink(missing_ok=True)

    final_scores = []
    decisions: dict[str, int] = {}
    print(f"\n=== RM 打分汇总 ({input_path.name}) ===")
    print(f"{'Q_ID':<14} {'SCORE':>7} {'DECISION':<20} {'CRIT_VIOLATIONS'}")
    for row in ordered_rows:
        comp = compute_composite_score(row)
        fs = comp["final_score"]
        dec = comp["decision"]
        decisions[dec] = decisions.get(dec, 0) + 1
        if fs is not None:
            final_scores.append(fs)
        print(f"{row['q_id']:<14} {str(fs):>7} {dec:<20} {comp['critical_violations']}")
    avg_score = round(sum(final_scores) / len(final_scores), 2) if final_scores else None
    if final_scores:
        dec_str = ", ".join(f"{k}={v}" for k, v in sorted(decisions.items()))
        print(f"\n总分均值 ({len(final_scores)}/{len(records)} 条): {avg_score:.2f} | 分级: {dec_str} | 失败: {len(errors)} 条 -> {scores_out}")
    else:
        print(f"\n完成 {len(ordered_rows)}/{len(records)} 条，失败 {len(errors)} 条 -> {scores_out}")

    if AUTO_ATTACH and not args.no_attach and ordered_rows and merged_out is not None:
        total, matched = attach_file(input_path, scores_out, merged_out)
        print(f"已自动合并 Stage 4 输出 ({matched}/{total}) -> {merged_out}")

    return {
        "input": input_path.name,
        "total": len(records),
        "scored": len(ordered_rows),
        "errors": len(errors),
        "avg_score": avg_score,
        "decisions": decisions,
        "scores_out": str(scores_out),
        "merged_out": str(merged_out) if (AUTO_ATTACH and not args.no_attach and merged_out) else None,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("-i", "--input", nargs="+", type=Path, default=None, help="输入 JSONL（支持传 1 个或多个文件；不传时使用顶部 INPUT_FILES，若为空则回退 INPUT_FILE）")
    parser.add_argument("--prompt", type=Path, default=PROMPT_FILE, help=f"评审提示词模板（默认：{PROMPT_FILE}；输入无 input 字段时实时拼装）")
    parser.add_argument("-o", "--scores-out", type=Path, default=None, help="单文件模式下的原始打分结果 JSONL（多文件模式下自动按文件名隔离生成）")
    parser.add_argument("-m", "--merged-out", type=Path, default=None, help="单文件模式下的阶段 4 合并输出 JSONL（多文件模式下自动按文件名隔离生成）")
    parser.add_argument("--output-tag", default=OUTPUT_TAG, help=f"多文件模式下附加到输出文件名末尾的隔离标签（默认：{OUTPUT_TAG!r}）")
    parser.add_argument("--clear", action="store_true", default=CLEAR_OUTPUT_BEFORE_RUN, help="运行前清空当前目标打分账本与合并文件")
    parser.add_argument("--input-field", default="input", help="评估提示词所在字段（默认：input）")
    parser.add_argument("--api-base", default=DEFAULT_API_BASE, help=f"vLLM API 地址（默认：{DEFAULT_API_BASE}）")
    parser.add_argument("--api-key", default=DEFAULT_API_KEY, help="API Key")
    parser.add_argument("--model", default=DEFAULT_MODEL, help=f"RM 模型名（默认：{DEFAULT_MODEL}）")
    parser.add_argument("--max-tokens", type=int, default=MAX_TOKENS, help=f"每次打分最大输出 tokens（默认 {MAX_TOKENS}）")
    parser.add_argument("--temperature", type=float, default=0.0, help="采样温度（默认 0.0）")
    parser.add_argument("--concurrency", type=int, default=CONCURRENCY, help=f"并发线程数（默认 {CONCURRENCY}）")
    parser.add_argument("--pipeline-files", action="store_true",
                        help="相邻文件共用同一并发池，前一文件收尾时提前处理下一文件；总并发不变")
    parser.add_argument("--timeout", type=int, default=TIMEOUT, help=f"单条请求超时秒数（默认 {TIMEOUT}）")
    parser.add_argument("--limit", type=int, default=LIMIT, help=f"每个文件仅跑前 N 条（默认：{LIMIT}，None 表示全部）")
    parser.add_argument("--resume", action=argparse.BooleanOptionalAction, default=RESUME, help=f"跳过对应 scores 文件中已成功打分的条目（默认：{RESUME}）")
    parser.add_argument("--strict-config-hash", action="store_true", default=STRICT_CONFIG_HASH, help="提示词/模型配置变化时强制不复用旧配置分数（默认关闭，仅按轨迹 session_key 与内容续跑）")
    parser.add_argument("--reuse-legacy-scores", action="store_true", help="搭配 --strict-config-hash 时允许复用无配置指纹的历史分数")
    parser.add_argument("--disable-thinking", action="store_true", help="向 vLLM 传 enable_thinking=false 关闭推理思考以提速")
    parser.add_argument("--no-attach", action="store_true", help="不自动调用 attach_reward_outputs 生成合并文件")
    parser.add_argument("--use-cached-input", action="store_true", help="优先复用输入文件中预渲染的 input 字段（默认忽略旧缓存，用最新规则与 objective_audit 实时重拼）")
    args = parser.parse_args()

    if args.limit is not None and args.limit <= 0:
        parser.error("--limit 必须为正整数")
    if args.limit is not None and not args.no_attach:
        parser.error("--limit 需要搭配 --no-attach，避免用试跑结果覆盖全量合并文件")

    # 解析本次待评文件清单：(input_path, scores_out, merged_out)
    jobs: list[tuple[Path, Path, Path | None]] = []
    if args.input is not None:
        input_list = [Path(p) for p in args.input]
        if len(input_list) > 1 and (args.scores_out is not None or args.merged_out is not None):
            parser.error("多文件打分模式下请勿指定单个 -o/--scores-out 或 -m/--merged-out，脚本会自动按输入文件名分别落盘")
        for ip in input_list:
            auto_sc, auto_mg = resolve_batch_outputs(ip, args.output_tag)
            jobs.append((ip, args.scores_out or auto_sc, args.merged_out or auto_mg))
    elif INPUT_FILES:
        if args.scores_out is not None or args.merged_out is not None:
            parser.error("配置区 INPUT_FILES 多文件模式下请勿指定单个 -o/-m，脚本会自动按文件名分别落盘")
        for raw_ip in INPUT_FILES:
            ip = Path(raw_ip)
            auto_sc, auto_mg = resolve_batch_outputs(ip, args.output_tag)
            jobs.append((ip, auto_sc, auto_mg))
    else:
        jobs.append((DEFAULT_INPUT, args.scores_out or DEFAULT_SCORES_OUT, args.merged_out or DEFAULT_MERGED_OUT))

    def grade_file(idx_f, job, pool=None):
        ip, sc_out, mg_out = job
        print(f"\n{'=' * 24} [{idx_f}/{len(jobs)}] {ip.name} {'=' * 24}", file=sys.stderr)
        return score_single_file(ip, sc_out, mg_out, args, parser, pool)

    if args.pipeline_files and len(jobs) > 1:
        paths = [p.resolve() for job in jobs for p in job if p is not None]
        if len(paths) != len(set(paths)):
            parser.error("--pipeline-files 各文件的输入、账本、合并路径不得重叠")
        # 两个文件各自管理账本，只有共享池能发出 RM 请求。避免所有输入同时驻留内存。
        with ThreadPoolExecutor(max_workers=max(1, args.concurrency)) as pool:
            with ThreadPoolExecutor(max_workers=2) as drivers:
                futures = [drivers.submit(grade_file, i, job, pool) for i, job in enumerate(jobs, 1)]
                summaries = [f.result() for f in futures]
    else:
        summaries = [grade_file(i, job) for i, job in enumerate(jobs, 1)]
    total_errors = sum(st["errors"] for st in summaries)

    if len(summaries) > 1:
        print("\n==================== 多文件 RM 打分总览 ====================")
        for st in summaries:
            dec_str = ", ".join(f"{k}={v}" for k, v in sorted(st["decisions"].items()))
            print(
                f"  {st['input']:<50} | 均分={str(st['avg_score']):>6} | 完成={st['scored']}/{st['total']} | 失败={st['errors']} | {dec_str}"
            )

    if total_errors:
        sys.exit(1)


if __name__ == "__main__":
    main()
