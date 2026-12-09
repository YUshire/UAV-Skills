"""Single source of truth for UAV system capabilities, 7 atomic operators, and pre-flight gating."""

from __future__ import annotations

import importlib.util
import math
import os
from typing import Any

from .paths import ROOT

# The 7 low-level flight-control operators validated by submit_queue_batch.py.
ATOMIC_OPERATORS = (
    "arm",
    "takeoff",
    "follow_path",
    "patrol_move",
    "fuel_explore",
    "hover",
    "land",
)

SUPPORTED_GEOMETRY_MODES = ("coverage", "boundary")
SUPPORTED_PARTITIONS = ("auto", "grid", "perimeter", "strip", "sector")
SUPPORTED_SHAPES = ("circle", "rectangle")
_FALLBACK_SEARCH_TIMEOUT_S = 1200.0


def get_max_search_timeout_s() -> float:
    """Dynamically resolve max search_timeout: env UAV_MAX_SEARCH_TIMEOUT_S > submit_queue_batch.DEFAULT_SEARCH_TIMEOUT_S."""
    env_raw = os.environ.get("UAV_MAX_SEARCH_TIMEOUT_S")
    if env_raw is not None and env_raw.strip():
        try:
            val = float(env_raw.strip())
            if math.isfinite(val) and val > 0:
                return val
        except ValueError:
            pass
    script_path = ROOT / "skills/flight-control/scripts/submit_queue_batch.py"
    if script_path.is_file():
        spec = importlib.util.spec_from_file_location("_cap_submit_queue_batch", script_path)
        if spec and spec.loader:
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            raw = getattr(mod, "DEFAULT_SEARCH_TIMEOUT_S", None)
            if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(raw) and raw > 0:
                return float(raw)
    return _FALLBACK_SEARCH_TIMEOUT_S

SUPPORTED_INTERFACE_ACTIONS = (
    "record_start",
    "record_stop",
    "photo",
    "set_mode",
    "scan",
    "track",
    "observe",
    "hover",
    "wait",
    "report",
    "transit",
    "return",
    "land",
)

# Canonical unsupported capability registry (replaces fragile prompt keyword lists).
UNSUPPORTED_CAPABILITIES: dict[str, dict[str, str]] = {
    "spiral_path": {
        "label": "螺旋式由外向内/由内向外路径",
        "reason": "当前区域覆盖仅支持平行往复（弓字形）、扇区覆盖或闭合边界绕飞，不支持螺旋式由外向内收拢或由内向外展开航线。",
        "alternative": "可将扫描方式调整为弓字形区域覆盖，或沿圆形边界绕飞巡逻。",
    },
    "concentric_rings": {
        "label": "由外向内或自圆心向外逐圈收缩/扩张（同心圆/类螺旋）",
        "reason": "当前区域覆盖支持平行往复（弓字形）、扇区划分及外边界绕飞（含多机交替分段绕飞），不支持由外向内或自圆心向外逐圈收缩/扩张的同心圆/类螺旋扫描。",
        "alternative": "可改为弓字形区域覆盖、扇区覆盖，或沿外边界绕飞指定圈数。",
    },
    "entity_count_stop": {
        "label": "目标实体去重计数达标后停止",
        "reason": "当前搜索能力支持在区域内发现目标后报告/跟踪，不支持跨航段对多个目标实体去重计数并按数量阈值自动停止。",
        "alternative": "可改为常规区域目标搜索（发现目标即报告），由人工汇总确认数量。",
    },
    "streaming_progress": {
        "label": "边巡边持续流式回报进度",
        "reason": "当前支持在节点完成后或发现目标时触发报告，不支持飞行过程中持续实时流式推送巡逻进度。",
        "alternative": "可改为完成闭环巡逻后再汇总回报情况。",
    },
    "nofly_reroute": {
        "label": "禁限飞区运行期动态绕行",
        "reason": "当前规划与飞控动作层尚未接入实时禁限飞区自动绕飞规划，无法自动生成沿批准航线的动态绕行路线。",
        "alternative": "请先提供避开禁限飞区后的安全作业区域或明确航点再行规划。",
    },
    "dynamic_obstacle_avoidance": {
        "label": "遇障自动升高规避并恢复贴边",
        "reason": "当前离线航线未接入现场障碍实时感知与遇障升高后自动回贴边界的闭环控制。",
        "alternative": "可改为设定足够安全的固定航高执行常规边界巡逻。",
    },
    "periodic_schedule": {
        "label": "跨趟定时/周期循环巡逻调度",
        "reason": "当前仅支持单趟或多圈有界任务规划，不支持跨趟次定时唤醒或无限周期循环调度。",
        "alternative": "可先规划单趟指定圈数的有界巡逻任务。",
    },
    "wall_clock_total_timeout": {
        "label": "含起降转场在内的整趟严格墙钟限时硬终止",
        "reason": "当前超时字段仅控制区域自主搜索阶段时长（上限以系统当前搜索时限配置为准），无法保证含起降与往返转场在内的整任务严格按总墙钟限时硬终止。",
        "alternative": "可改为设置搜索阶段时限，并参考整趟预计耗时评估是否满足时间要求。",
    },
    "search_timeout_exceeded": {
        "label": "搜索阶段超时上限超出系统当前配置范围",
        "reason": "请求的区域自主搜索阶段时长超出了系统当前配置的搜索时限上限。",
        "alternative": "可将搜索阶段时限调整至系统当前允许的上限以内后重新规划。",
    },
}

_CAPABILITY_ALIASES = {
    "spiral": "spiral_path",
    "spiral_inward": "spiral_path",
    "spiral_outward": "spiral_path",
    "spiral_coverage": "spiral_path",
    "concentric": "concentric_rings",
    "concentric_circle": "concentric_rings",
    "ring_by_ring": "concentric_rings",
    "target_count": "entity_count_stop",
    "count_stop": "entity_count_stop",
    "dedup_count": "entity_count_stop",
    "live_progress": "streaming_progress",
    "progress_stream": "streaming_progress",
    "continuous_report": "streaming_progress",
    "nofly": "nofly_reroute",
    "no_fly_zone": "nofly_reroute",
    "restricted_zone_reroute": "nofly_reroute",
    "obstacle_avoidance": "dynamic_obstacle_avoidance",
    "terrain_following": "dynamic_obstacle_avoidance",
    "periodic": "periodic_schedule",
    "cron": "periodic_schedule",
    "infinite_loop": "periodic_schedule",
    "total_timeout": "wall_clock_total_timeout",
    "strict_total_timeout": "wall_clock_total_timeout",
    "search_timeout_limit": "search_timeout_exceeded",
    "timeout_exceeded": "search_timeout_exceeded",
}


def normalize_capability_key(key: str) -> str:
    cleaned = str(key or "").strip().lower().replace("-", "_").replace(" ", "_")
    return _CAPABILITY_ALIASES.get(cleaned, cleaned)


def _check_geometry_spec(item: dict[str, Any], label: str) -> list[dict[str, str]]:
    """Verify explicit shape declarations have non-null dimensions and valid modes."""
    issues: list[dict[str, str]] = []
    action = item.get("action") or item.get("task_type") or "search"
    # Unpack nested job if node-style
    geom = item.get("job") if isinstance(item.get("job"), dict) else item

    pm = geom.get("path_mode")
    if pm is not None and pm not in SUPPORTED_GEOMETRY_MODES:
        pm_norm = normalize_capability_key(pm)
        if pm_norm in UNSUPPORTED_CAPABILITIES:
            issues.append({
                "kind": "UNSUPPORTED_CAPABILITY",
                "code": pm_norm,
                "scope": label,
                **UNSUPPORTED_CAPABILITIES[pm_norm],
            })
        elif pm_norm in ("spiral", "spiral_path"):
            issues.append({
                "kind": "UNSUPPORTED_CAPABILITY",
                "code": "spiral_path",
                "scope": label,
                **UNSUPPORTED_CAPABILITIES["spiral_path"],
            })
        else:
            issues.append({
                "kind": "INVALID_PARAMETER",
                "code": "INVALID_PATH_MODE",
                "scope": label,
                "label": f"不支持的路径模式 {pm!r}",
                "reason": f"路径模式仅支持 coverage（区域覆盖）或 boundary（边界绕飞），不支持 {pm!r}。",
                "alternative": "请改为 coverage 或 boundary。",
            })

    shape = geom.get("shape")
    has_offset = geom.get("offset") is not None
    has_any_size = any(geom.get(k) is not None for k in ("radius", "diameter", "length", "width"))
    if action in ("search", "patrol") and has_offset and shape is None and not has_any_size:
        issues.append({
            "kind": "NEEDS_CLARIFICATION",
            "code": "MISSING_DIMENSIONS",
            "scope": label,
            "label": "相对偏移新区域缺少形状与尺寸",
            "reason": f"{label} 通过相对偏移定义了新的作业中心，但未提供该区域的形状及具体尺寸（半径/直径或长/宽）。偏移距离不能充当区域尺寸，也不能擅自平移套用原登记地点尺寸。",
            "alternative": "请补充该偏移区域的形状及具体尺寸（例如圆形半径/直径，或矩形东西长与南北宽）。",
        })
    if shape is not None:
        if shape not in SUPPORTED_SHAPES:
            issues.append({
                "kind": "INVALID_PARAMETER",
                "code": "INVALID_SHAPE",
                "scope": label,
                "label": f"不支持的区域形状 {shape!r}",
                "reason": f"当前仅支持 circle（圆形）或 rectangle（矩形），不支持 {shape!r}。",
                "alternative": "请提供圆形（半径/直径）或矩形（长/宽）参数。",
            })
        elif shape == "circle":
            has_r = geom.get("radius") is not None
            has_d = geom.get("diameter") is not None
            if not has_r and not has_d:
                issues.append({
                    "kind": "NEEDS_CLARIFICATION",
                    "code": "MISSING_DIMENSIONS",
                    "scope": label,
                    "label": "缺少圆形尺寸（半径或直径）",
                    "reason": f"{label} 指定了圆形区域，但未提供半径（radius）或直径（diameter）。为避免擅自套用其他地点尺寸，需先补充具体数值。",
                    "alternative": "请补充该圆形区域的半径或直径（米）。",
                })
        elif shape == "rectangle":
            missing = [f for f in ("length", "width") if geom.get(f) is None]
            if missing:
                issues.append({
                    "kind": "NEEDS_CLARIFICATION",
                    "code": "MISSING_DIMENSIONS",
                    "scope": label,
                    "label": f"缺少矩形尺寸（{', '.join(missing)}）",
                    "reason": f"{label} 指定了矩形区域，但缺少 {'、'.join(missing)} 参数。为避免擅自套用其他地点尺寸，需先补充具体数值。",
                    "alternative": "请补充该矩形区域的东西长与南北宽（米）。",
                })

    params = item.get("params") if isinstance(item.get("params"), dict) else {}
    has_loc = bool(
        geom.get("place")
        or (geom.get("center_lon") is not None and geom.get("center_lat") is not None)
        or (geom.get("lon") is not None and geom.get("lat") is not None)
        or (geom.get("longitude") is not None and geom.get("latitude") is not None)
        or (params.get("lon") is not None and params.get("lat") is not None)
        or (params.get("longitude") is not None and params.get("latitude") is not None)
        or "center_from" in geom
        or "center" in geom
        or (action == "transit" and (item.get("target") or params.get("target")))
    )
    if action in ("search", "patrol", "transit") and not has_loc:
        issues.append({
            "kind": "NEEDS_CLARIFICATION",
            "code": "MISSING_LOCATION",
            "scope": label,
            "label": "缺少作业地点或坐标",
            "reason": f"{label} 未明确作业地点、经纬度坐标或相对偏移基准点。系统不会默认使用无人机登记起飞点，也不会擅自从地点库代选地点。",
            "alternative": "请补充明确的地点名称、经纬度坐标，或给出基准点及相对方位距离。",
        })

    if action == "search" and "center_from" not in geom:
        raw_targets = item.get("targets") if "targets" in item else params.get("targets")
        raw_target = item.get("target") if "target" in item else params.get("target")
        valid_list = isinstance(raw_targets, list) and len(raw_targets) > 0 and all(
            (isinstance(t, str) and t.strip()) or isinstance(t, dict) for t in raw_targets
        )
        valid_single = isinstance(raw_target, str) and bool(raw_target.strip())
        if not valid_list and not valid_single:
            issues.append({
                "kind": "NEEDS_CLARIFICATION",
                "code": "MISSING_SEARCH_TARGET",
                "scope": label,
                "label": "缺少具体搜索目标",
                "reason": f"{label} 属于搜索任务，但未指明具体要搜索的目标对象。",
                "alternative": "请补充具体的搜索目标（如装甲车、雷达车、油罐车等）；若只需不针对特定目标的常规巡逻，请确认改为巡逻任务。",
            })
    return issues


def _collect_requested_caps(obj: dict[str, Any], scope: str) -> list[dict[str, str]]:
    issues: list[dict[str, str]] = []
    raw_cs = obj.get("commonsense_issues")
    if raw_cs:
        cs_items = raw_cs if isinstance(raw_cs, list) else [raw_cs]
        for msg in cs_items:
            text = str(msg).strip()
            if text:
                issues.append({
                    "kind": "COMMONSENSE_VIOLATION",
                    "code": "COMMONSENSE_VIOLATION",
                    "scope": scope,
                    "label": text,
                    "reason": f"任务设定不符合客观物理或地理常识：{text}。",
                    "alternative": "请核实并修改不符合常识的目标、状态或位置描述后再重新规划。",
                })
    for field in ("requested_capabilities", "unsupported_requests"):
        raw = obj.get(field)
        if not raw:
            continue
        items = raw if isinstance(raw, list) else [raw]
        for cap in items:
            norm = normalize_capability_key(str(cap))
            if norm in UNSUPPORTED_CAPABILITIES:
                issues.append({
                    "kind": "UNSUPPORTED_CAPABILITY",
                    "code": norm,
                    "scope": scope,
                    **UNSUPPORTED_CAPABILITIES[norm],
                })
            elif norm not in SUPPORTED_GEOMETRY_MODES and norm not in SUPPORTED_PARTITIONS and norm not in SUPPORTED_INTERFACE_ACTIONS and norm not in ATOMIC_OPERATORS:
                issues.append({
                    "kind": "UNSUPPORTED_CAPABILITY",
                    "code": norm or "unknown_capability",
                    "scope": scope,
                    "label": str(cap),
                    "reason": f"系统当前不支持所请求的能力：{cap}。",
                    "alternative": "请调整为当前支持的基础飞行、边界巡逻或区域搜索任务。",
                })
    return issues


def _check_search_timeout(obj: dict[str, Any], scope: str, max_timeout_s: float | None = None) -> list[dict[str, str]]:
    """Block search_timeout / timeout_sec values strictly exceeding current dynamic search timeout limit."""
    limit = get_max_search_timeout_s() if max_timeout_s is None else max_timeout_s
    candidates: list[dict[str, Any]] = [obj]
    for sub_key in ("job", "params"):
        sub = obj.get(sub_key)
        if isinstance(sub, dict):
            candidates.append(sub)
    for src in candidates:
        for key in ("search_timeout", "timeout_sec"):
            raw = src.get(key)
            if raw is None or isinstance(raw, bool):
                continue
            try:
                val = float(raw)
            except (TypeError, ValueError):
                continue
            if math.isfinite(val) and val > limit:
                return [{
                    "kind": "UNSUPPORTED_CAPABILITY",
                    "code": "search_timeout_exceeded",
                    "scope": scope,
                    "label": f"搜索时限 {val:g} 秒超出系统当前上限（{limit:g} 秒）",
                    "reason": f"{scope} 请求的搜索阶段时限为 {val:g} 秒，超出系统当前配置的搜索时限上限 {limit:g} 秒。",
                    "alternative": f"可将搜索阶段时限调整至 {limit:g} 秒以内后重新规划，或调高系统搜索时限配置。",
                }]
    return []


def check_mission_capabilities(ir: dict[str, Any]) -> dict[str, Any]:
    """Inspect top-level, group-level, and task/node-level capabilities & explicit shapes."""
    max_timeout_s = get_max_search_timeout_s()
    top_issues = _collect_requested_caps(ir, "全局任务")
    top_issues.extend(_check_search_timeout(ir, "全局任务", max_timeout_s))
    group_issues: dict[str, list[dict[str, str]]] = {}

    if isinstance(ir.get("groups"), list):
        for idx, grp in enumerate(ir["groups"], 1):
            if not isinstance(grp, dict):
                continue
            gid = str(grp.get("group_id") or f"G{idx}")
            g_iss = _collect_requested_caps(grp, gid)
            g_iss.extend(_check_search_timeout(grp, gid, max_timeout_s))
            for t_idx, task in enumerate(grp.get("tasks") or [], 1):
                if isinstance(task, dict):
                    t_label = f"{gid}.{task.get('job_id') or task.get('id') or f'T{t_idx}'}"
                    g_iss.extend(_collect_requested_caps(task, t_label))
                    g_iss.extend(_check_search_timeout(task, t_label, max_timeout_s))
                    g_iss.extend(_check_geometry_spec(task, t_label))
            if g_iss:
                group_issues[gid] = g_iss
    elif isinstance(ir.get("tasks"), list):
        g_iss = []
        for t_idx, task in enumerate(ir["tasks"], 1):
            if isinstance(task, dict):
                t_label = str(task.get("job_id") or task.get("id") or f"T{t_idx}")
                g_iss.extend(_collect_requested_caps(task, t_label))
                g_iss.extend(_check_search_timeout(task, t_label, max_timeout_s))
                g_iss.extend(_check_geometry_spec(task, t_label))
        if g_iss:
            group_issues["G1"] = g_iss

    if isinstance(ir.get("nodes"), list):
        for n_idx, node in enumerate(ir["nodes"], 1):
            if isinstance(node, dict):
                n_label = str(node.get("id") or f"N{n_idx}")
                top_issues.extend(_collect_requested_caps(node, n_label))
                top_issues.extend(_check_search_timeout(node, n_label, max_timeout_s))
                top_issues.extend(_check_geometry_spec(node, n_label))

    return {
        "top_issues": top_issues,
        "group_issues": group_issues,
        "has_top_block": bool(top_issues),
        "blocked_group_ids": sorted(group_issues),
    }
