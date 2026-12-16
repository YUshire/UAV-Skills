#!/usr/bin/env python3
"""阶段 2（跑批 → 转 SFT）：增量更新轨迹 JSONL。

严格保留原始记录的全部顶层字段（q_id、q、slots、task_type、scenario 等），仅做两项增量更新：
1. 将 record["messages"] 原地转换为纯净 SFT 格式：
   - 保留原始 role="system" 与纯净 role="user"（不把 place_name/expected 等非 SFT 元数据混入 messages）；
   - 将 assistant 的 reasoning_content / thinking_blocks 合并为 <think>...</think>；
   - 将 assistant.tool_calls 拆为独立的 role="tool_call" 消息；
   - 将 role="tool" 转为 role="tool_response"，每条消息仅保留 {"role", "content"}。
2. 新增 record["tools"]（JSON 字符串形式的真实工具定义列表），默认优先从 chat_api_calls.jsonl 提取当前 UAV 运行时真实工具，也可通过 --template 指定外部 SFT 样本文件。

用法示例：
  python3 convert_traces_to_sft.py chat_output_traces.jsonl
  python3 convert_traces_to_sft.py chat_output_traces.jsonl chat_output_traces_sft.jsonl
  python3 convert_traces_to_sft.py chat_output_traces.jsonl --template /data02/shengyang6/task_brain/SFT_1017_easy_249.jsonl
"""

from __future__ import annotations

import argparse
import json
import re
import tempfile
from pathlib import Path
from typing import Any


SCRIPT_DIR = Path(__file__).resolve().parent
CHAT_DIR = SCRIPT_DIR.parent
DEFAULT_INPUT = CHAT_DIR / "chat_output_traces.jsonl"
DEFAULT_API_LOG = CHAT_DIR / "chat_api_calls.jsonl"
DEFAULT_OUTPUT_DIR = SCRIPT_DIR / "data"
FALLBACK_TEMPLATE = Path("/data02/shengyang6/task_brain/SFT_1017_easy_249.jsonl")

THINK_TAG_RE = re.compile(r"<think>(.*?)</think>", re.DOTALL)


def read_records(path: Path):
    with path.open(encoding="utf-8") as source:
        for line_number, line in enumerate(source, 1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except ValueError as exc:
                raise ValueError(f"{path} 第 {line_number} 行 JSON 无效：{exc}") from exc
            if not isinstance(record, dict):
                raise ValueError(f"{path} 第 {line_number} 行应为 JSON 对象")
            yield line_number, record


def load_tools_from_source(source_path: Path) -> str:
    """从 chat_api_calls.jsonl（列表或字符串）或 SFT 模板 JSONL 中提取 tools 字符串。"""
    for line_number, record in read_records(source_path):
        tools = record.get("tools")
        if tools is None and isinstance(record.get("request"), dict):
            tools = record["request"].get("tools")
        if tools is None and isinstance(record.get("payload"), dict):
            tools = record["payload"].get("tools")
        if isinstance(tools, str) and tools.strip():
            # 校验为合法 JSON 数组字符串
            parsed = json.loads(tools)
            if isinstance(parsed, list):
                return tools
        if isinstance(tools, list) and tools:
            return json.dumps(tools, ensure_ascii=False)
    raise ValueError(f"{source_path} 中未找到有效的 tools 定义")


def resolve_tools(template_path: Path | None) -> tuple[str, Path]:
    if template_path is not None:
        return load_tools_from_source(template_path), template_path
    for candidate in (DEFAULT_API_LOG, FALLBACK_TEMPLATE):
        if candidate.exists():
            try:
                return load_tools_from_source(candidate), candidate
            except ValueError:
                continue
    raise ValueError("未找到可用的 tools 来源，请通过 --template 指定含 tools 字段的 JSONL 文件")


def _strip_outer_think(text: str) -> str:
    s = text.strip()
    if s.startswith("<think>") and s.endswith("</think>"):
        inner = s[len("<think>") : -len("</think>")].strip()
        if "</think>" not in inner:
            return inner
    return s


def _normalize_content(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for blk in content:
            if isinstance(blk, str):
                parts.append(blk)
            elif isinstance(blk, dict):
                if blk.get("type") == "thinking":
                    continue
                t = blk.get("text") or blk.get("content")
                parts.append(t if isinstance(t, str) else json.dumps(blk, ensure_ascii=False))
            else:
                parts.append(str(blk))
        return "".join(parts)
    return json.dumps(content, ensure_ascii=False)


def assistant_content(message: dict[str, Any], content: str) -> str:
    reasoning = message.get("reasoning_content") or ""
    if not reasoning.strip():
        blocks = message.get("thinking_blocks") or []
        if not blocks and isinstance(message.get("content"), list):
            blocks = [b for b in message["content"] if isinstance(b, dict) and b.get("type") == "thinking"]
        reasoning = "\n".join(
            str(block.get("thinking") or block.get("text") or "")
            for block in blocks
            if isinstance(block, dict) and (block.get("thinking") or block.get("text"))
        )
    reasoning = _strip_outer_think(reasoning)
    if not reasoning or content.lstrip().startswith("<think>"):
        return content
    think = f"<think>{reasoning}</think>"
    return f"{think}\n\n{content}" if content else think


def convert_messages(messages: list[dict[str, Any]]) -> list[dict[str, str]]:
    if not isinstance(messages, list):
        raise ValueError("messages 应为数组")

    converted: list[dict[str, str]] = []
    for message in messages:
        if not isinstance(message, dict) or not isinstance(message.get("role"), str):
            raise ValueError("messages 中的每条消息都应包含字符串 role")
        role = message["role"]
        content = _normalize_content(message.get("content"))

        if role == "assistant":
            calls = message.get("tool_calls") or []
            content = assistant_content(message, content)
            if content or not calls:
                converted.append({"role": role, "content": content})
            for call in calls:
                function = call.get("function") if isinstance(call.get("function"), dict) else call
                name = function["name"]
                arguments = function["arguments"]
                if isinstance(arguments, str):
                    arguments = json.loads(arguments)
                if not isinstance(arguments, dict):
                    raise ValueError("工具调用的 arguments 应为 JSON 对象")
                payload = {"name": name, "arguments": arguments}
                converted.append(
                    {
                        "role": "tool_call",
                        "content": json.dumps(payload, ensure_ascii=False),
                    }
                )
        else:
            if role == "tool":
                role = "tool_response"
            converted.append({"role": role, "content": content})
    return converted


def convert_file(
    input_path: Path,
    output_path: Path,
    template_path: Path | None = None,
) -> tuple[int, Path]:
    if output_path.resolve() == input_path.resolve():
        raise ValueError("输出文件须与输入文件分开")
    if template_path is not None and output_path.resolve() == template_path.resolve():
        raise ValueError("输出文件须与模板文件分开")

    tools, tools_source = resolve_tools(template_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path: Path | None = None
    count = 0
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=output_path.parent, delete=False
        ) as target:
            temp_path = Path(target.name)
            for line_number, record in read_records(input_path):
                try:
                    record["messages"] = convert_messages(record["messages"])
                except (AttributeError, KeyError, TypeError, ValueError) as exc:
                    raise ValueError(f"{input_path} 第 {line_number} 行转换失败：{exc}") from exc
                record["tools"] = tools
                target.write(json.dumps(record, ensure_ascii=False) + "\n")
                count += 1
        temp_path.chmod(0o644)
        temp_path.replace(output_path)
    finally:
        if temp_path is not None and temp_path.exists():
            temp_path.unlink()
    return count, tools_source


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "input",
        nargs="?",
        type=Path,
        default=DEFAULT_INPUT,
        help="输入跑批轨迹 JSONL 文件（默认：chat_output_traces.jsonl）",
    )
    parser.add_argument(
        "output",
        nargs="?",
        type=Path,
        help="输出 SFT JSONL 文件（默认：<文件名>_sft.jsonl）",
    )
    parser.add_argument(
        "--template",
        type=Path,
        default=None,
        help="指定 tools 来源 JSONL（默认自动优先从同目录 chat_api_calls.jsonl 提取真实工具定义）",
    )
    args = parser.parse_args()
    output_path = args.output or (DEFAULT_OUTPUT_DIR / f"{args.input.stem}_sft.jsonl")
    try:
        count, tools_source = convert_file(args.input, output_path, args.template)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"转换失败：{exc}\n")
    print(f"已转换 {count} 条 SFT 记录 -> {output_path}（tools 来源：{tools_source}）")


if __name__ == "__main__":
    main()
