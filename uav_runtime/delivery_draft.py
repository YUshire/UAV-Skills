"""Unified, concise delivery-draft rendering for v1 pipeline and task-graph summaries."""

from __future__ import annotations

from typing import Any

INLINE_ACTIONS_HINT = "（按各机 summary 中的 actions 原数组逐机输出合法 JSON 数组 `[...]`，保留外层方括号与全部 cmd/task_id/step_id/params 字段，严禁省略或篡改。）"
FILE_ACTIONS_HINT = "（动作序列已写入 summary.actions_file，请 read_file 读取 1 次并按机号逐个取出对应的 JSON 数组 `[...]` 原样输出代码块，保留外层方括号与全部 task_id/step_id 字段，严禁贴外层字典或拆读原始大产物。）"


SCOPE_NOTE = "仅供规划参考，尚未下发。表中航高和速度为摘要值，未逐段核对原始要求。"


def graph_notes(summary: dict[str, Any]) -> list[str]:
    """Describe the limits of validation even when action arrays are offloaded."""
    notes = [SCOPE_NOTE]
    scenarios = summary.get("scenarios") or []
    if summary.get("planning_status") == "CONDITIONAL" or any(sc.get("pending") for sc in scenarios):
        notes.append("方案包含条件或待定项，实际触发情况尚未验证。")
    if any(sc.get("interface_action_cmds") for sc in scenarios):
        notes.append("部分步骤仅在方案中列出，其参数和停止条件尚未做执行验证。")
    if any(sc.get("actions_validated") is False for sc in scenarios):
        notes.append("部分分支的动作检查未通过。")
    return notes


def scenario_condition(sc: dict[str, Any]) -> str:
    if sc.get("condition"):
        return str(sc["condition"])
    events = sc.get("events") or {}
    if not events:
        return "主路径"
    labels = {"found": "发现目标", "not_found": "未发现目标", "timeout": "搜索超时"}
    return "、".join(f"{k}（{labels.get(v, v)}）" for k, v in events.items())


def _fmt_num(val: Any, suffix: str) -> str:
    return f"{val}{suffix}" if val is not None else "待定"


def _end_policy_from_participants(participants: list[dict[str, Any]]) -> str:
    endings = set()
    for p in participants:
        acts = p.get("actions") or [] if isinstance(p, dict) else []
        if not acts or not isinstance(acts[-1], dict) or acts[-1].get("cmd") not in ("land", "hover"):
            return "结束方式待核对"
        endings.add(acts[-1]["cmd"])
    if endings == {"hover"}:
        return "末步为悬停，后续安排待核对"
    if not endings:
        return "结束方式待核对"
    if endings == {"land"}:
        return "末步为降落，降落地点待核对"
    return "各机末步分别为降落或悬停"


def _boundary_footnote(has_search: bool) -> str:
    if has_search:
        return "路线尚未核对现场障碍；目标配置已检查，实际识别能力尚未验证"
    return "路线尚未核对现场障碍"


def render_pipeline_draft(summary: dict[str, Any]) -> str:
    participants = summary.get("participants") or []
    jobs = summary.get("jobs") or []
    has_search = any(isinstance(j, dict) and j.get("task_type") == "search" for j in jobs)
    uavs = "、".join(p["uav_id"] for p in participants if isinstance(p, dict) and p.get("uav_id"))
    end_policy = _end_policy_from_participants(participants)

    lines = [
        "### 规划结论",
        f"已生成 {uavs} 的方案草稿。", SCOPE_NOTE,
        "",
        "### 任务参数与区域",
        f"- **结束策略**：{end_policy}",
        "",
        "| 无人机 | 作业 | 航高 | 速度 | 预计航程 | 预计剩余电量 |",
        "|---|---|---|---|---|---|",
    ]
    for p in participants:
        if not isinstance(p, dict):
            continue
        job_str = "、".join(str(j) for j in (p.get("jobs") or []))
        lines.append(
            f"| {p.get('uav_id')} | {job_str} | {_fmt_num(p.get('flight_alt'), ' m')} | "
            f"{_fmt_num(p.get('speed'), ' m/s')} | {_fmt_num(p.get('estimated_range_m'), ' m')} | "
            f"{_fmt_num(p.get('estimated_battery_after'), '%')} |"
        )

    lines.extend(["", "### 说明与边界"])
    if summary.get("budget_scope"):
        lines.append(f"- {summary['budget_scope']}")
    lines.append(f"- {_boundary_footnote(has_search)}")

    if summary.get("show_actions", True):
        hint = FILE_ACTIONS_HINT if summary.get("actions_file") else INLINE_ACTIONS_HINT
        lines.extend(["", "### 动作序列", hint])
    return "\n".join(lines)


def render_graph_draft(summary: dict[str, Any], has_search: bool = False) -> str:
    status = summary.get("planning_status")
    scenarios = summary.get("scenarios") or []
    if status in ("INFEASIBLE", "BLOCKED", "NEEDS_DATA"):
        lines = [
            "### 规划结论",
            f"当前参数下任务不可行（{status}），未生成可执行动作序列，尚未下发。",
        ]
        seen_msgs: list[str] = []
        for sc in scenarios:
            for v in sc.get("violations") or []:
                msg = v.get("message")
                if msg and msg not in seen_msgs:
                    seen_msgs.append(msg)
        if not seen_msgs and summary.get("reply"):
            seen_msgs.append(str(summary["reply"]))
        for msg in seen_msgs:
            lines.append(f"- {msg}")
        lines.extend(["", "### 请您确认或调整", "请根据上述限制调整航高、速度、机型或任务参数后重新规划。"])
        return "\n".join(lines)

    lines = [
        "### 规划结论",
        "已生成方案草稿。", *graph_notes(summary),
        "",
        "### 任务参数与区域",
        "| 条件分支 | 无人机 | 作业内容 | 航高 | 速度 | 预计航程 | 预计剩余电量 |",
        "|---|---|---|---|---|---|---|",
    ]
    alerts: list[str] = []
    has_actions = False
    for sc in scenarios:
        bid = sc.get("scenario_id") or "B1"
        cond = scenario_condition(sc)
        if sc.get("same_assignments_as"):
            alerts.append(f"[{bid}] {cond}时沿用 {sc['same_assignments_as']} 的分配，待定项另行核对。")
        for a in sc.get("assignments") or []:
            if not isinstance(a, dict):
                continue
            jobs_s = "、".join(str(j) for j in (a.get("jobs") or [])) or "接口/飞行步骤"
            lines.append(
                f"| {bid}（{cond}） | {a.get('uav_id')} | {jobs_s} | {_fmt_num(a.get('flight_alt'), ' m')} | "
                f"{_fmt_num(a.get('speed'), ' m/s')} | {_fmt_num(a.get('estimated_range_m'), ' m')} | "
                f"{_fmt_num(a.get('estimated_battery_after'), '%')} |"
            )
            if a.get("actions"):
                has_actions = True
        for v in sc.get("violations") or []:
            msg = v.get("message")
            if msg:
                alerts.append(f"[{bid}] {msg}")
        for p in sc.get("pending") or []:
            msg = p.get("message")
            if msg:
                alerts.append(f"[{bid}] 待定项：{msg}")

    lines.extend(["", "### 说明与边界"])
    if summary.get("budget_scope"):
        lines.append(f"- {summary['budget_scope']}")
    lines.append(f"- {_boundary_footnote(has_search)}")
    for al in dict.fromkeys(alerts):
        lines.append(f"- {al}")

    if summary.get("show_actions", True) and (has_actions or summary.get("actions_file")):
        hint = FILE_ACTIONS_HINT if summary.get("actions_file") else INLINE_ACTIONS_HINT
        lines.extend(["", "### 动作序列", hint])
    return "\n".join(lines)


def render_batch_graph_draft(summary: dict[str, Any]) -> str:
    groups = summary.get("groups") or []
    planned = summary.get("planned_count", 0)
    failed = summary.get("failed_count", 0)
    lines = [
        "### 规划结论",
        f"已生成 {planned} 组草稿，受阻 {failed} 组，尚未下发。各组原始要求尚未逐项核对。",
    ]
    for g in groups:
        gid = g.get("group_id") or "?"
        st = g.get("planning_status")
        if st in ("PLANNED", "CONDITIONAL"):
            uavs = "、".join(g.get("uav_ids") or []) or "已选机"
            lines.append(f"- **{gid}（已规划）**：{uavs}")
        else:
            err = (g.get("error") or {}).get("message") or g.get("reply") or "不可行"
            lines.append(f"- **{gid}（受阻未规划，{st}）**：{err}")

    if summary.get("duplicate_uavs"):
        lines.append(f"- **注意**：存在跨组重复机号 {summary['duplicate_uavs']}，需调整避免冲突。")

    lines.extend(["", "### 说明与边界"])
    if summary.get("budget_scope"):
        lines.append(f"- {summary['budget_scope']}")
    lines.append("- 路线尚未核对现场障碍（含搜索目标的组：目标配置已检查，实际识别能力尚未验证）")
    if planned > 0 and summary.get("show_actions", True):
        hint = FILE_ACTIONS_HINT if summary.get("actions_file") else INLINE_ACTIONS_HINT
        lines.extend(["", "### 动作序列", hint])
    return "\n".join(lines)
