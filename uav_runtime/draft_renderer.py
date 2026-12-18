"""Unified delivery-draft rendering and compact stdout payload finalization for v2."""

from __future__ import annotations

from copy import deepcopy
import json
from typing import Any, Callable

from .atomic.common import compact_stdout_payload
from .delivery_draft import SCOPE_NOTE, graph_notes, scenario_condition

_ACTIONS_FILE_HINT = (
    "（逐机精简动作序列已写入本次返回的 summary.actions_file，请读取 summary.actions_file 1 次并按机号逐个取出对应的 JSON 数组 [...] 原样输出代码块，严禁去掉方括号、删改 task_id/step_id 或读取原始大产物。）"
)


def _format_static_actions_blocks(
    participants: list[dict[str, Any]],
    actions_file: str | None = None,
    include_inline_actions: bool = True,
) -> list[str]:
    if actions_file:
        return ["### 动作序列", _ACTIONS_FILE_HINT]
    if not include_inline_actions:
        return []
    lines = ["### 动作序列"]
    for p in participants:
        if not p.get("actions"):
            continue
        uid = p["uav_id"]
        lines.append(f"**{uid} 动作序列**：")
        lines.append("```json")
        lines.append(json.dumps(p["actions"], ensure_ascii=False))
        lines.append("```")
    return lines if len(lines) > 1 else []


def render_blocked_draft(issues: list[dict[str, str]], status: str) -> str:
    is_clarify = status == "NEEDS_CLARIFICATION"
    is_commonsense = status == "COMMONSENSE_VIOLATION" or any(i.get("kind") == "COMMONSENSE_VIOLATION" for i in issues)
    heading = (
        "### 任务无法下发（任务设定不符合常理）" if is_commonsense
        else "### 任务无法下发（需要补充或确认信息）" if is_clarify
        else "### 任务无法下发（超出当前能力边界）"
    )
    lines = [heading]
    for iss in issues:
        lines.append(f"- **拦截原因**：{iss.get('reason') or iss.get('label')}")
    alts = "；".join(dict.fromkeys(iss["alternative"] for iss in issues if iss.get("alternative")))
    if not is_clarify and not is_commonsense:
        lines.append("- **当前能力边界**：系统仅配备高清相机、红外相机与激光雷达（纯空中感知平台），基于 7 类飞控底层动作（解锁、起飞、航点飞行、区域巡逻、自主盒子探索、悬停、降落）与已接入接口动作执行任务。")
    lines.append("- 本次未生成可执行动作序列，尚未下发。其余要求尚未逐项核实。")
    lines.append("")
    lines.append("### 请您确认或调整")
    lines.append(alts or "请补充或调整任务要求后，我再为您重新规划。")
    return "\n".join(lines)


def render_static_draft(
    participants: list[dict[str, Any]],
    budget_scope: str,
    has_targets: bool,
    show_actions: bool,
    blocked_notes: list[dict[str, str]],
    feasibility_only: bool,
    actions_file: str | None = None,
    include_inline_actions: bool = True,
) -> str:
    rth_flags = {p.get("return_to_home", True) for p in participants}
    if rth_flags == {False}:
        end_policy = "单程计算，任务结束后原地悬停（不返航）"
    elif rth_flags == {True}:
        end_policy = "往返计算，任务结束后返航降落（默认）"
    else:
        end_policy = "按各架机任务要求分别采用往返返航降落或单程原地悬停"

    uav_list = "、".join(p["uav_id"] for p in participants)
    prefix = "可行性评估已完成（只评估不下发）" if feasibility_only else "已生成方案草稿"
    lines = ["### 规划结论", f"{prefix}，涉及 {uav_list}。", SCOPE_NOTE]
    for b in blocked_notes:
        lines.append(f"- **部分子任务受阻未规划（{b.get('scope', '子任务')}）**：{b.get('reason')}（建议：{b.get('alternative', '调整该项要求')}）")

    lines.extend(["", "### 任务参数与区域", f"- **结束策略**：{end_policy}", "", "| 无人机 | 作业项目 | 航高 | 速度 | 预计航程 | 预计剩余电量 |", "|---|---|---|---|---|---|"])
    for p in participants:
        jobs_s = "、".join(p.get("jobs") or [])
        lines.append(
            f"| {p['uav_id']} | {jobs_s} | {p.get('flight_alt')} m | {p.get('speed')} m/s | "
            f"{p.get('estimated_range_m')} m | {p.get('estimated_battery_after')}% |"
        )

    lines.extend(["", "### 说明与边界", f"- {budget_scope}"])
    foot = "路线尚未核对现场障碍；目标配置已检查，实际识别能力尚未验证" if has_targets else "路线尚未核对现场障碍"
    lines.append(f"- {foot}")
    if show_actions and not feasibility_only:
        act_blocks = _format_static_actions_blocks(participants, actions_file=actions_file, include_inline_actions=include_inline_actions)
        if act_blocks:
            lines.append("")
            lines.extend(act_blocks)
    return "\n".join(lines)


def render_graph_draft(
    tg_summary: dict[str, Any],
    has_targets: bool,
    blocked_notes: list[dict[str, str]],
    feasibility_only: bool,
    actions_file: str | None = None,
    include_inline_actions: bool = True,
) -> str:
    pstatus = tg_summary.get("planning_status")
    scenarios = tg_summary.get("scenarios") or []
    show_actions = bool(tg_summary.get("show_actions", True))
    if pstatus in ("INFEASIBLE", "BLOCKED", "NEEDS_DATA"):
        lines = ["### 规划结论", f"当前参数下任务不可行（{pstatus}），未生成可执行动作序列，尚未下发。"]
        for sc in scenarios:
            for v in sc.get("violations") or []:
                lines.append(f"- {v.get('message')}")
        lines.extend(["", "### 请您确认或调整", "请根据上述限制调整航高、速度、机型或任务参数后重新规划。"])
        return "\n".join(lines)

    prefix = "可行性评估已完成（只评估不下发）" if feasibility_only else "已生成方案草稿"
    lines = ["### 规划结论", f"{prefix}。", *graph_notes(tg_summary)]
    for b in blocked_notes:
        lines.append(f"- **部分子任务受阻未规划（{b.get('scope', '子任务')}）**：{b.get('reason')}（建议：{b.get('alternative', '调整该项要求')}）")

    lines.extend(["", "### 任务参数与区域", "| 条件分支 | 无人机 | 作业内容 | 航高 | 速度 | 预计航程 | 预计剩余电量 |", "|---|---|---|---|---|---|---|"])
    all_alerts = []
    action_blocks = ["### 动作序列"]
    has_any_actions = False
    for sc in scenarios:
        bid = sc.get("scenario_id") or "B1"
        cond = scenario_condition(sc)
        if sc.get("same_assignments_as"):
            all_alerts.append(f"[{bid}] {cond}时沿用 {sc['same_assignments_as']} 的分配，待定项另行核对。")
        for a in sc.get("assignments") or []:
            uid = a["uav_id"]
            jobs_s = "、".join(a.get("jobs") or []) or "接口/飞行步骤"
            rng = f"{a.get('estimated_range_m')} m" if a.get("estimated_range_m") is not None else "待运行期确定"
            bat = f"{a.get('estimated_battery_after')}%" if a.get("estimated_battery_after") is not None else "待定"
            lines.append(f"| {bid}（{cond}） | {uid} | {jobs_s} | {a.get('flight_alt')} m | {a.get('speed')} m/s | {rng} | {bat} |")
            if show_actions and not feasibility_only and a.get("actions"):
                has_any_actions = True
                if include_inline_actions and not actions_file:
                    action_blocks.append(f"**{bid} - {uid} 动作序列**：")
                    action_blocks.append("```json")
                    action_blocks.append(json.dumps(a["actions"], ensure_ascii=False))
                    action_blocks.append("```")
        for v in sc.get("violations") or []:
            all_alerts.append(f"[{bid}] {v.get('message')}")
        for p in sc.get("pending") or []:
            all_alerts.append(f"[{bid}] 待定项：{p.get('message')}")

    lines.extend(["", "### 说明与边界", f"- {tg_summary.get('budget_scope', '')}"])
    foot = "路线尚未核对现场障碍；目标配置已检查，实际识别能力尚未验证" if has_targets else "路线尚未核对现场障碍"
    lines.append(f"- {foot}")
    for al in dict.fromkeys(all_alerts):
        lines.append(f"- {al}")
    if show_actions and not feasibility_only and (actions_file or has_any_actions):
        lines.append("")
        if actions_file:
            lines.extend(["### 动作序列", _ACTIONS_FILE_HINT])
        elif len(action_blocks) > 1:
            lines.extend(action_blocks)
    return "\n".join(lines)


def _compact_actions_len(summary: dict[str, Any]) -> int:
    total = 0
    for p in summary.get("participants") or []:
        if isinstance(p, dict) and p.get("actions"):
            total += len(json.dumps(p["actions"], ensure_ascii=False, separators=(",", ":")))
    for sc in summary.get("scenarios") or []:
        if not isinstance(sc, dict):
            continue
        for a in sc.get("assignments") or []:
            if isinstance(a, dict) and a.get("actions"):
                total += len(json.dumps(a["actions"], ensure_ascii=False, separators=(",", ":")))
    return total


def _strip_duplicate_summary_actions(summary: dict[str, Any]) -> None:
    for p in summary.get("participants") or []:
        if isinstance(p, dict):
            p.pop("actions", None)
    for sc in summary.get("scenarios") or []:
        if not isinstance(sc, dict):
            continue
        for a in sc.get("assignments") or []:
            if isinstance(a, dict):
                a.pop("actions", None)


def finalize_delivery_payload(
    payload: dict[str, Any],
    render_draft: Callable[[str | None, bool], str],
    max_stdout_chars: int = 9600,
    inline_actions_limit: int = 6000,
) -> dict[str, Any]:
    """Keep delivery_draft and summary.actions_file strictly consistent without duplicating or leaking raw artifacts."""
    summary = payload.get("summary") or {}
    act_len = _compact_actions_len(summary)

    if act_len == 0:
        summary["delivery_draft"] = render_draft(None, False)
        return compact_stdout_payload(payload, max_chars=max_stdout_chars)

    if act_len <= inline_actions_limit:
        inline_draft = render_draft(None, True)
        candidate = deepcopy(payload)
        candidate["summary"]["delivery_draft"] = inline_draft
        encoded = json.dumps(candidate, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        if len(encoded) <= max_stdout_chars:
            return candidate
        # Avoid duplicating identical action JSON in both delivery_draft and summary entries
        _strip_duplicate_summary_actions(candidate["summary"])
        encoded_dedup = json.dumps(candidate, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        if len(encoded_dedup) <= max_stdout_chars:
            return candidate

    # Offload compact actions to summary.actions_file (actions_view-*.json) and point draft exclusively to it
    compacted = compact_stdout_payload(payload, max_chars=0)
    af = (compacted.get("summary") or {}).get("actions_file")
    compacted["summary"]["delivery_draft"] = render_draft(af, af is None)
    return compacted
