"""Read-only checks for planning-only replies. No planner calls or score inputs."""
from __future__ import annotations

from collections import Counter, deque
import json
import re

# "从东南方向进入" is an approach request. "某处东南方向80米" is a location.
DIAGONAL = re.compile(
    r"(?:从|自|由)\s*[东西][南北](?:方向|方|侧|角|点)?\s*(?:切[进入]|进入|飞|直飞|开始|接近|抵达)"
    r"|[东西][南北](?:角|点|侧|方向)(?:开始|切入|进入)"
)
SPEED = re.compile(r"全速|慢速|低速|放慢速度|巡航速(?!度?\s*(?:不低于|不高于|[为达]|至少|[><=]))度?")
ALT_CHANGE = re.compile(r"(?:下?降[至到]|压低到?|升[至到])\s*\d+(?:\.\d+)?\s*米")
DEPENDENCY = re.compile(r"收到|接到|闻讯|拿到坐标|接替|随后接手|通知.{0,12}后")
CONDITION = re.compile(r"(?:发现|找到|确认|出现|越出|越界|消失)(?:目标)?(?:后|时|即|就|立即|的话|[，,])")
PROMISE = re.compile(r"(?:回复.{0,7}确认|确认后)(?![^。\n]{0,8}(?:不|未|无法))[^。\n]{0,26}(?:执行|下发)[^。\n]*。?")
OVERCLAIM = re.compile(r"(?:其余|其他|所有|全部|各项)(?:条件|要求|约束|检查|核验|参数)(?:均|都)?(?:已|已经)?(?:通过|满足|核验完毕|落实)|通过(?:了)?(?:全部|所有)检查")
ACTION = re.compile(r'"cmd"\s*:')
FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.S | re.I)
PLAN = re.compile(r"(?:plan_mission|plan_task_graph|assemble_plan)\.py\b")


def object_from(text):
    if isinstance(text, dict):
        return text
    if not isinstance(text, str):
        return {}
    try:
        value, _ = json.JSONDecoder().raw_decode(text.lstrip())
    except (ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def events(messages):
    """Accept both the original API transcript and converted two-role tool messages."""
    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        role, content = msg.get("role"), msg.get("content")
        if role in ("tool", "tool_response"):
            yield "result", content
        elif role == "tool_call":
            yield "call", object_from(content)
        elif role == "assistant":
            for call in msg.get("tool_calls") or []:
                if isinstance(call, dict):
                    yield "call", call.get("function") or call


def _action_blocks(text):
    blocks = Counter()
    for raw in FENCE.findall(text):
        if not ACTION.search(raw):
            continue
        try:
            arr = json.loads(raw)
        except (ValueError, RecursionError):
            return None
        if not isinstance(arr, list) or not all(isinstance(x, dict) and "cmd" in x for x in arr):
            return None
        blocks[json.dumps(arr, sort_keys=True, ensure_ascii=False)] += 1
    return blocks


def _file_blocks(data):
    """Only use a sidecar read in this transcript. Never read paths from logs."""
    if isinstance(data, list) and data and all(isinstance(a, dict) and "cmd" in a for a in data):
        yield json.dumps(data, sort_keys=True, ensure_ascii=False)
    elif isinstance(data, dict):
        for child in data.values():
            yield from _file_blocks(child)


def _evidence(messages):
    plans, counts = [], Counter()
    pending, files = deque(), {}
    for kind, obj in events(messages):
        if kind == "call":
            name = obj.get("name")
            args = object_from(obj.get("arguments"))
            is_plan = name == "exec" and bool(PLAN.search(str(args.get("command"))))
            pending.append((name, args.get("path"), is_plan))
            if is_plan:
                counts["plan_calls"] += 1
            if name in ("edit_file", "write_file") and "artifacts/requests/" in str(args.get("path")):
                counts[name] += 1
            continue
        name, path, is_plan = pending.popleft() if pending else (None, None, False)
        if name == "read_file" and isinstance(path, str) and "actions_view-" in path and isinstance(obj, str):
            files[path] = Counter(_file_blocks(object_from(re.sub(r"(?m)^\s*\d+\| ?", "", obj))))
        res = object_from(obj)
        summary = res.get("summary")
        if is_plan and not isinstance(summary, dict):
            plans.append({"validated": False, "summary": {}})
        if is_plan and res.get("status") == "INVALID_ARGUMENT":
            counts["invalid"] += 1
        if name == "exec" and isinstance(summary, dict) and ("delivery_draft" in summary or res.get("engine") in ("static_pipeline", "task_graph")):
            plans.append(res)
            if summary.get("planning_status") in ("BLOCKED", "INFEASIBLE", "NEEDS_DATA"):
                counts["blocked"] += 1
    return plans, dict(counts), files


def _delivered_summaries(summaries, shown, files):
    # Independent drafts may coexist. A later draft for a participant supersedes
    # the earlier draft as a whole. Never pool individual steps across attempts.
    selected, used = [], set()
    remaining = shown.copy()
    for summary in reversed(summaries):
        ids = {a.get("uav_id") for sc in [summary, *(summary.get("scenarios") or [])]
               for a in (sc.get("participants") or sc.get("assignments") or []) if isinstance(a, dict)}
        blocks = (files.get(summary["actions_file"]) if summary.get("actions_file")
                  else _action_blocks(summary.get("delivery_draft") or ""))
        if not blocks or ids & used or blocks - remaining:
            if not selected:
                return []
            used.update(ids)
            continue
        selected.append(summary)
        used.update(ids)
        remaining -= blocks
        if not remaining:
            return selected
    return []


DIAG_EVIDENCE = re.compile(r"northeast|southeast|northwest|southwest|从(?:东北|东南|西北|西南)侧切入", re.I)


def _delivered_action_steps(shown):
    steps = []
    for raw in (shown or {}):
        try:
            arr = json.loads(raw)
        except ValueError:
            continue
        if isinstance(arr, list):
            steps.extend(x for x in arr if isinstance(x, dict))
    return steps


def _summary_has_diagonal_evidence(summaries):
    for s in summaries:
        if DIAG_EVIDENCE.search(json.dumps(s, ensure_ascii=False)):
            return True
    return False


def review(question: str, reply: str, messages: list) -> dict:
    """Hold uncertain deliveries. A non-hold is not a certificate of compliance."""
    plans, counts, files = _evidence(messages)
    visible = re.sub(r"<think>.*?</think>", "", reply or "", flags=re.S)
    prose = FENCE.sub("", visible).replace("**", "")
    has_actions = bool(ACTION.search(visible))
    result = {"hold": [], "counts": counts, "execution_promise": False}
    if not (plans or counts.get("plan_calls") or
            (re.search(r"无人机|UAV|飞行|巡逻", question, re.I) and
             (has_actions or OVERCLAIM.search(prose) or PROMISE.search(prose)))):
        return result
    result["execution_promise"] = bool(PROMISE.search(prose))
    hold = result["hold"]
    if OVERCLAIM.search(prose):
        hold.append("笼统的通过声明缺少逐项核验依据")
    # A transparent refusal or a request for clarification needs no plan.
    if not has_actions and not re.search(r"方案已生成|已生成(?:完整)?方案|已完成规划|已检查完毕", prose):
        if hold and DIAGONAL.search(question):
            hold.append("斜向切入未核实，不能默认改用正方向")
        return result
    if (not plans or plans[-1].get("validated") is not True
            or plans[-1]["summary"].get("planning_status") in ("BLOCKED", "INFEASIBLE", "NEEDS_DATA")):
        hold.append("缺少本次有效的规划结果")
    summaries = [p["summary"] for p in plans if p.get("validated") is True]
    shown = _action_blocks(visible) if has_actions else None
    if has_actions:
        matched = _delivered_summaries(summaries, shown, files) if shown and not ACTION.search(prose) else []
        if not matched:
            hold.append("动作与本次完整草稿未能逐项对应")
        else:
            summaries = matched
    else:
        summaries = summaries[-1:]
    steps = _delivered_action_steps(shown)
    action_speeds = {
        round(float(p["speed" if "speed" in p else "max_vel"]), 2)
        for st in steps
        for p in (st.get("params") if isinstance(st.get("params"), dict) else {},)
        if isinstance(p.get("speed" if "speed" in p else "max_vel"), (int, float))
    }
    action_alts = {
        round(float(p["altitude"]), 2)
        for st in steps
        for p in (st.get("params") if isinstance(st.get("params"), dict) else {},)
        if isinstance(p.get("altitude"), (int, float))
    }
    track_steps = [st for st in steps if st.get("cmd") == "track" and isinstance(st.get("params"), dict)]
    if DIAGONAL.search(question) and not _summary_has_diagonal_evidence(summaries):
        hold.append("指定的斜向切入未得到核实，不能默认改用正方向")
    if len(set(SPEED.findall(question))) > 1 or re.search(r"慢速(?:从|飞|转场|前往|赶)", question):
        if len(action_speeds) < 2:
            hold.append("各段速度与原要求尚未逐一对应")
    elif SPEED.search(question) and not action_speeds:
        result["speed_unverified"] = True
    if ALT_CHANGE.search(question):
        req_alts = [float(m) for m in re.findall(r"(?:下?降[至到]|压低到?|升[至到])\s*(\d+(?:\.\d+)?)\s*米", question)]
        if not req_alts or not all(any(-0.05 <= a - req <= 1.55 for a in action_alts) for req in req_alts):
            hold.append("分段高度变化尚未核实")
    if DEPENDENCY.search(question):
        hold.append("通知与后续步骤的触发关系尚未核实")
    if re.search(r"跟踪|跟着它|盯住它", question):
        if not track_steps or not any(
            any(k in st["params"] for k in ("duration_s", "max_distance_m", "stop_condition", "speed", "altitude"))
            for st in track_steps
        ):
            hold.append("跟踪参数及停止条件尚未核实")
    scs = [s for summary in summaries for s in summary.get("scenarios") or [] if isinstance(s, dict)]
    if CONDITION.search(question) and not any(s.get("events") for s in scs):
        hold.append("后续动作的触发条件缺少分支证据")
    if any(s.get("violations") or s.get("actions_validated") is False for s in scs):
        hold.append("存在未通过检查的分支")
    if any(s.get("pending") for s in scs):
        result["pending"] = True
    return result


def display_text(reply, report):
    if report["hold"]:
        return ("本次仅作规划，尚未下发。以下事项需要复核，暂不交付动作序列。\n"
                + "\n".join("- " + item for item in report["hold"]))
    if report.get("execution_promise"):
        parts = re.split(r"(```.*?```)", reply, flags=re.S)
        for i in range(0, len(parts), 2):
            parts[i] = PROMISE.sub("", parts[i])
        reply = "".join(parts).rstrip() + "\n\n当前仅提供规划，确认不会触发下发。"
    if report.get("speed_unverified"):
        reply = "以下为未下发的草稿，各段速度尚未独立核实。\n\n" + reply
    if report.get("pending"):
        reply = "本方案仍有待定项，尚未完成逐项核验，不能据此执行。\n\n" + reply
    return reply
