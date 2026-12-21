"""Declarative Mission IR compiler & unified planning entrypoint for UAV v2."""

from __future__ import annotations

import argparse
from copy import deepcopy
from datetime import datetime, timezone
import importlib.util
import json
from pathlib import Path
import sys
import uuid
from typing import Any

from .atomic.allocation import compute as allocate_compute
from .atomic.common import (
    AtomicError,
    checked_input_path,
    digest,
    finite,
    load_json,
    publish_artifact,
)
from .budget_math import DEFAULT_REF_ALT_M, is_cruise_speed_token, is_max_speed_token, is_slow_speed_token
from .capability_registry import ATOMIC_OPERATORS, check_mission_capabilities
from .draft_renderer import (
    finalize_delivery_payload,
    render_blocked_draft as _render_blocked_draft,
    render_graph_draft as _render_graph_draft,
    render_static_draft as _render_static_draft,
)
from .graph_planner import compute as graph_compute
from .ir_resolver import (
    apply_geometry_resolution as _apply_geometry_resolution,
    assign_distinct_uavs as _assign_distinct_uavs,
    build_places_index as _build_places_index,
    filter_candidates_for_group as _filter_candidates_for_group,
    load_full_fleet as _load_full_fleet,
    normalize_target_item as _normalize_target_item,
    normalize_uav_id,
    place_center_coords as _place_center_coords,
    resolve_place_row as _resolve_place_row,
    sort_candidates_by_prefer as _sort_candidates_by_prefer,
)
from .paths import ARTIFACTS, ROOT
from .search_targets import validate_targets
from .seven_geometry import compute as geometry_compute
from .seven_inputs import prepare_candidates, resolve_jobs

_STATIC_ACTIONS = {"search", "patrol"}
_MOTION_ACTIONS = {"search", "patrol", "transit", "return"}
def _normalize_speed_spec(val: Any, field_name: str) -> float | str | None:
    if val is None:
        return None
    if is_max_speed_token(val):
        return "max"
    if is_slow_speed_token(val):
        return "slow"
    if is_cruise_speed_token(val):
        return "cruise"
    return finite(val, field_name, True)


def _extract_speed_with_mode(obj: dict[str, Any]) -> Any:
    if obj.get("speed") is not None:
        return obj["speed"]
    sm = obj.get("speed_mode")
    if is_max_speed_token(sm):
        return "max"
    if is_slow_speed_token(sm):
        return "slow"
    if is_cruise_speed_token(sm):
        return "cruise"
    return None


def _load_assemble_module():
    path = ROOT / "skills/flight-control/scripts/assemble_plan.py"
    spec = importlib.util.spec_from_file_location("_v2_assemble_plan", path)
    mod = importlib.util.module_from_spec(spec)
    scripts_dir = str(path.parent)
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    spec.loader.exec_module(mod)
    return mod


def _normalize_ir_to_groups(ir: dict[str, Any]) -> tuple[str, list[dict[str, Any]] | None]:
    """Return ('graph', None) for explicit node/edge graphs, or ('groups', normalized_groups)."""
    if isinstance(ir.get("nodes"), list):
        return "graph", None

    if isinstance(ir.get("groups"), list) and ir["groups"]:
        raw_groups = ir["groups"]
    elif isinstance(ir.get("tasks"), list) and ir["tasks"]:
        raw_groups = [{
            "group_id": "G1",
            "uav_filter": ir.get("uav_filter"),
            "uav_ids": ir.get("uav_ids"),
            "uav_id": ir.get("uav_id"),
            "required_drones": ir.get("required_drones"),
            "collaboration_mode": ir.get("collaboration_mode"),
            "ordered": ir.get("ordered"),
            "return_to_home": ir.get("return_to_home"),
            "flight_alt": ir.get("flight_alt"),
            "speed": _extract_speed_with_mode(ir),
            "work_speed": ir.get("work_speed"),
            "search_timeout": ir.get("search_timeout"),
            "tasks": ir["tasks"],
        }]
    else:
        raise AtomicError("INVALID_ARGUMENT", "输入须包含 groups、tasks 或 nodes")

    groups = []
    for idx, g in enumerate(raw_groups, 1):
        if not isinstance(g, dict):
            raise AtomicError("INVALID_ARGUMENT", "groups[] 须为对象")
        gid = str(g.get("group_id") or f"G{idx}")
        tasks = g.get("tasks")
        if not isinstance(tasks, list) or not tasks:
            raise AtomicError("INVALID_ARGUMENT", f"{gid} 缺少非空 tasks 数组")
        uf = deepcopy(g.get("uav_filter") or {})
        g_uids = g.get("uav_ids") or ([g["uav_id"]] if g.get("uav_id") else None)
        if g_uids and not uf.get("uav_ids"):
            uf["uav_ids"] = g_uids
        if not uf.get("uav_ids") and not g.get("uav_filter") and ir.get("uav_ids") and len(raw_groups) == 1:
            uf["uav_ids"] = ir["uav_ids"]
        if not uf and ir.get("uav_filter") and len(raw_groups) == 1:
            uf = deepcopy(ir["uav_filter"])
        if uf.get("uav_ids"):
            uf["uav_ids"] = [normalize_uav_id(x) for x in uf["uav_ids"]]
        tasks_copy = deepcopy(tasks)
        g_alt = g.get("flight_alt") if g.get("flight_alt") is not None else ir.get("flight_alt")
        g_spd = _extract_speed_with_mode(g)
        if g_spd is None:
            g_spd = _extract_speed_with_mode(ir)
        g_wspd = g.get("work_speed") if g.get("work_speed") is not None else ir.get("work_speed")

        # Lift unambiguous task-level speed_mode/flight_alt/work_speed/speed so models putting them on tasks are not silently ignored.
        for t in tasks_copy:
            if isinstance(t, dict) and t.get("speed") is None:
                sm = _extract_speed_with_mode(t)
                if sm in ("max", "slow", "cruise"):
                    t["speed"] = sm
        if g_alt is None:
            task_alts = [t["flight_alt"] for t in tasks_copy if isinstance(t, dict) and t.get("flight_alt") is not None]
            if task_alts and len({float(a) for a in task_alts if isinstance(a, (int, float))}) == 1 and len(task_alts) == sum(1 for a in task_alts if isinstance(a, (int, float))):
                g_alt = task_alts[0]
        if g_wspd is None:
            task_wspds = [t["work_speed"] for t in tasks_copy if isinstance(t, dict) and t.get("work_speed") is not None]
            if task_wspds and len(set(task_wspds)) == 1:
                g_wspd = task_wspds[0]
        if g_spd is None:
            motion_tasks = [t for t in tasks_copy if isinstance(t, dict) and (t.get("action") or t.get("task_type") or "search") in _MOTION_ACTIONS]
            task_spds = [t["speed"] for t in motion_tasks if t.get("speed") is not None]
            if task_spds and len(task_spds) == len(motion_tasks) and len(set(task_spds)) == 1:
                g_spd = task_spds[0]

        groups.append({
            "group_id": gid,
            "uav_filter": uf,
            "required_drones": g.get("required_drones") or (len(uf["uav_ids"]) if uf.get("uav_ids") else 1),
            "collaboration_mode": g.get("collaboration_mode"),
            "ordered": g.get("ordered"),
            "return_to_home": g["return_to_home"] if "return_to_home" in g else ir.get("return_to_home"),
            "flight_alt": g_alt,
            "speed": g_spd,
            "work_speed": g_wspd,
            "search_timeout": g.get("search_timeout") if g.get("search_timeout") is not None else ir.get("search_timeout"),
            "tasks": tasks_copy,
        })
    return "groups", groups


def _save_atomic_artifact(kind: str, raw_input: dict[str, Any], result: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    data = deepcopy(result)
    summary = data.pop("_summary", {})
    data.setdefault("status", "OK")
    artifact_id = f"{kind}-{uuid.uuid4().hex}"
    path = ARTIFACTS / "atomic" / f"{artifact_id}.json"
    envelope = {
        "schema_version": 1,
        "kind": kind,
        "artifact_id": artifact_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "input_digest": digest(raw_input),
        "input": raw_input,
        "dependencies": [],
        "data": data,
    }
    publish_artifact(path, json.dumps(envelope, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
    return str(path.resolve()), summary


def _run_static_pipeline_for_group(
    group: dict[str, Any],
    assigned_uavs: list[str],
    places_rows: list[dict[str, Any]],
    flight_alt_override: float | None = None,
) -> dict[str, Any]:
    """Run the 6-step static pipeline in-process (passing exact submit_queue_batch validation)."""
    cand_req: dict[str, Any] = {"uav_ids": assigned_uavs}
    eff_alt = flight_alt_override if flight_alt_override is not None else group.get("flight_alt")
    if eff_alt is not None:
        cand_req["flight_alt"] = eff_alt
    cand_res = prepare_candidates(cand_req)

    jobs_in = []
    for t_idx, task in enumerate(group["tasks"], 1):
        jid = str(task.get("job_id") or f"{group['group_id']}_J{t_idx}")
        action = task.get("action") or task.get("task_type") or "search"
        job: dict[str, Any] = {"job_id": jid, "task_type": action}
        for k in ("name", "place", "center_lon", "center_lat", "shape", "radius", "length", "width",
                  "path_mode", "partition_mode", "entry_side", "direction", "laps", "search_timeout"):
            if task.get(k) is not None:
                job[k] = task[k]
        if len(assigned_uavs) == 1 and len(group["tasks"]) > 1:
            job["uav_id"] = assigned_uavs[0]
        jobs_in.append(job)

    reg_res = resolve_jobs({"jobs": jobs_in, "places": places_rows})

    ordered = group.get("ordered")
    if ordered is None:
        ordered = len(jobs_in) > 1 and len(assigned_uavs) == 1

    cost_req: dict[str, Any] = {
        "operation": "costs",
        "candidates": cand_res["candidates"],
        "jobs": reg_res["jobs"],
        "ordered": bool(ordered),
    }
    if eff_alt is not None:
        cost_req["flight_alt"] = eff_alt
    if group.get("return_to_home") is not None:
        cost_req["return_to_home"] = bool(group["return_to_home"])
    if group.get("speed") is not None:
        cost_req["speed"] = group["speed"] if group["speed"] in ("max", "slow", "cruise") else float(group["speed"])
    if group.get("work_speed") is not None:
        cost_req["work_speed"] = group["work_speed"] if group["work_speed"] in ("max", "slow", "cruise") else float(group["work_speed"])
    costs_res = geometry_compute(cost_req)

    constraints = deepcopy(costs_res["constraints"])
    if len(assigned_uavs) > 1 and len(jobs_in) == 1:
        constraints["required_drones"] = len(assigned_uavs)
        constraints["collaboration_mode"] = group.get("collaboration_mode") or "relay"
        constraints["allowed_assignments"] = {jobs_in[0]["job_id"]: assigned_uavs}
    elif group.get("collaboration_mode"):
        constraints["collaboration_mode"] = group["collaboration_mode"]

    alloc_res = allocate_compute({
        "candidates": costs_res["candidates"],
        "jobs": costs_res["jobs"],
        "costs": costs_res["costs"],
        "constraints": constraints,
    })

    build_res = geometry_compute({
        "operation": "build",
        "cost_estimate": costs_res,
        "allocation": alloc_res,
    })

    assemble_mod = _load_assemble_module()
    actions_res = assemble_mod.compute({"plan": build_res})
    artifact_file, summary = _save_atomic_artifact("flight_actions", {"group_id": group["group_id"], "uav_ids": assigned_uavs}, actions_res)
    return {
        "artifact_file": artifact_file,
        "summary": summary,
        "validated": actions_res.get("validated", False),
        "raw": actions_res,
    }


def _same_task_location(a: dict[str, Any], b: dict[str, Any]) -> bool:
    if a.get("place") and b.get("place") and str(a["place"]).strip() == str(b["place"]).strip():
        return True
    if (
        a.get("center_lon") is not None and a.get("center_lat") is not None
        and b.get("center_lon") is not None and b.get("center_lat") is not None
    ):
        return (
            abs(float(a["center_lon"]) - float(b["center_lon"])) < 1e-6
            and abs(float(a["center_lat"]) - float(b["center_lat"])) < 1e-6
        )
    return False


def _compile_groups_to_graph(
    groups: list[dict[str, Any]],
    group_uavs: dict[str, list[str]],
    ir: dict[str, Any],
) -> dict[str, Any]:
    """Compile normalized multi-group tasks into a standard task_graph request."""
    nodes, edges = [], []
    all_uavs: list[str] = []
    allowed_map: dict[str, list[str]] = {}
    group_rths = [True if g.get("return_to_home") is None else bool(g["return_to_home"]) for g in groups]
    has_mixed_rth = len(set(group_rths)) > 1

    for g, g_rth in zip(groups, group_rths):
        gid = g["group_id"]
        uids = group_uavs[gid]
        for u in uids:
            if u not in all_uavs:
                all_uavs.append(u)
        # Elide redundant approach transit to the exact same location immediately preceding search/patrol.
        raw_tasks = g["tasks"]
        cleaned_tasks = []
        for idx_t, t in enumerate(raw_tasks):
            act = t.get("action") or t.get("task_type") or "search"
            if (
                act == "transit"
                and idx_t + 1 < len(raw_tasks)
                and (raw_tasks[idx_t + 1].get("action") or raw_tasks[idx_t + 1].get("task_type") or "search") in _STATIC_ACTIONS
                and _same_task_location(t, raw_tasks[idx_t + 1])
                and t.get("speed") is None
                and t.get("flight_alt") is None
            ):
                continue
            cleaned_tasks.append(t)

        prev_nid = None
        last_action = None
        for idx, task in enumerate(cleaned_tasks, 1):
            nid = str(task.get("id") or task.get("job_id") or f"{gid}_N{idx}")
            action = task.get("action") or task.get("task_type") or "search"
            last_action = action
            node: dict[str, Any] = {"id": nid, "action": action}
            if len(uids) == 1:
                node["uav_id"] = uids[0]
            else:
                allowed_map[nid] = uids
            if action in _STATIC_ACTIONS:
                job = {k: task[k] for k in (
                    "name", "place", "center_lon", "center_lat", "shape", "radius",
                    "length", "width", "path_mode", "partition_mode", "entry_side",
                    "direction", "laps", "search_timeout"
                ) if task.get(k) is not None}
                node["job"] = job
            else:
                params = dict(task.get("params") or {})
                for k in ("target", "targets", "description", "duration_s", "max_distance_m", "mode", "stop_condition",
                          "until_step", "lon", "lat", "longitude", "latitude", "entry_side"):
                    if task.get(k) is not None and k not in params:
                        params[k] = task[k]
                if action == "transit" and task.get("center_lon") is not None and task.get("center_lat") is not None:
                    params.setdefault("lon", task["center_lon"])
                    params.setdefault("lat", task["center_lat"])
                elif action == "transit" and task.get("place") and "target" not in params:
                    params["target"] = task["place"]
                if params:
                    node["params"] = params
            if action in _STATIC_ACTIONS and task.get("targets"):
                node["params"] = {"targets": task["targets"]}
            if task.get("speed") is not None:
                node["speed"] = task["speed"]
            if task.get("work_speed") is not None:
                node["work_speed"] = task["work_speed"]
            if task.get("flight_alt") is not None:
                node["flight_alt"] = task["flight_alt"]
            nodes.append(node)
            if prev_nid is not None:
                edges.append({"from": prev_nid, "to": nid, "on": task.get("on") or "completed"})
            prev_nid = nid

        if has_mixed_rth and not g_rth and last_action not in ("hover", "wait") and len(uids) == 1:
            h_nid = f"{gid}_HOLD"
            nodes.append({"id": h_nid, "action": "hover", "uav_id": uids[0]})
            edges.append({"from": prev_nid, "to": h_nid, "on": "completed"})
        elif has_mixed_rth and g_rth and last_action in ("hover", "wait") and len(uids) == 1:
            r_nid = f"{gid}_RET"
            nodes.append({"id": r_nid, "action": "return", "uav_id": uids[0]})
            edges.append({"from": prev_nid, "to": r_nid, "on": "completed"})

    req: dict[str, Any] = {"nodes": nodes, "edges": edges}
    if all_uavs:
        req["uav_ids"] = all_uavs
    constraints: dict[str, Any] = {}
    if allowed_map:
        constraints["allowed_assignments"] = allowed_map
        constraints["required_drones"] = len(all_uavs)
        # Default multi-UAV shared jobs to non-blocking relay unless caller explicitly asked for parallel sync.
        req_collab = groups[0].get("collaboration_mode") if len(groups) == 1 else None
        constraints["collaboration_mode"] = req_collab or "relay"
    elif len(groups) == 1 and groups[0].get("collaboration_mode"):
        constraints["collaboration_mode"] = groups[0]["collaboration_mode"]
    if constraints:
        req["constraints"] = constraints
    for k in ("flight_alt", "speed", "work_speed", "search_timeout"):
        vals = [g[k] for g in groups if g.get(k) is not None]
        if vals and len(set(vals)) == 1:
            req[k] = vals[0]
        elif ir.get(k) is not None:
            req[k] = ir[k]
    if not has_mixed_rth:
        # Always pass explicit return_to_home so an intermediate/final hover step with default return_to_home=True never silently drops the return leg.
        req["return_to_home"] = group_rths[0]
    return req


def _validate_all_search_targets(target_pairs: list[tuple[str, list[Any]]], search_id: str) -> list[dict[str, Any]]:
    results = []
    seen_uav = set()
    for uid, raw_targets in target_pairs:
        if not raw_targets or uid in seen_uav:
            continue
        seen_uav.add(uid)
        normed = [_normalize_target_item(t, idx) for idx, t in enumerate(raw_targets, 1)]
        validated = validate_targets(normed)
        results.append({
            "uav_id": uid,
            "search_id": search_id,
            "validated": True,
            "backend_verified": False,
            "perception_started": False,
            "targets": validated,
        })
    return results


_NODE_GEOM_KEYS = (
    "place", "offset", "center_lon", "center_lat", "shape", "radius", "diameter",
    "length", "width", "path_mode", "partition_mode", "entry_side", "direction",
    "laps", "search_timeout", "name",
)


def _normalize_direct_nodes(ir: dict[str, Any]) -> None:
    """Lift misplaced place/offset/job fields on direct nodes/edges IR into canonical task_graph shape."""
    raw_nodes = ir.get("nodes")
    if not isinstance(raw_nodes, list):
        return
    for node in raw_nodes:
        if not isinstance(node, dict):
            continue
        action = node.get("action")
        params = node.get("params")
        if not isinstance(params, dict):
            params = {}
            node["params"] = params
        for k in ("speed", "work_speed", "flight_alt"):
            if k in params:
                node.setdefault(k, params.pop(k))
        if "description" in node:
            params.setdefault("description", node.pop("description"))
        if action in _STATIC_ACTIONS:
            job = node.get("job")
            if not isinstance(job, dict):
                job = {}
                node["job"] = job
            for k in (*_NODE_GEOM_KEYS, "center_from"):
                if k in node:
                    job.setdefault(k, node.pop(k))
            if "targets" in node:
                params.setdefault("targets", node.pop("targets"))
            if "target" in node:
                params.setdefault("target", node.pop("target"))
        else:
            # Interface actions (transit/report/hover/etc.) do not accept job or top-level place/offset
            if action == "transit" and isinstance(node.get("job"), dict):
                job = node.pop("job")
                if job.get("place") and not params.get("target"):
                    params["target"] = job["place"]
                if job.get("offset") is not None and params.get("offset") is None:
                    params["offset"] = job["offset"]
                if job.get("center_lon") is not None and params.get("lon") is None:
                    params["lon"] = job["center_lon"]
                if job.get("center_lat") is not None and params.get("lat") is None:
                    params["lat"] = job["center_lat"]
                if job.get("entry_side") and not params.get("entry_side"):
                    params["entry_side"] = job["entry_side"]
            if action == "transit" and "entry_side" in node:
                es = node.pop("entry_side")
                if es is not None and not params.get("entry_side"):
                    params["entry_side"] = es
            if "place" in node:
                pl = node.pop("place")
                if pl and not params.get("target"):
                    params["target"] = pl
            if "offset" in node:
                off = node.pop("offset")
                if off is not None and params.get("offset") is None:
                    params["offset"] = off
            if "center_lon" in node:
                clon = node.pop("center_lon")
                if clon is not None and params.get("lon") is None:
                    params["lon"] = clon
            if "center_lat" in node:
                clat = node.pop("center_lat")
                if clat is not None and params.get("lat") is None:
                    params["lat"] = clat

    # Auto-infer join="any" only when join is omitted and mutually exclusive search events converge on the node.
    raw_edges = ir.get("edges")
    if isinstance(raw_edges, list) and raw_edges:
        incoming: dict[str, list[dict[str, Any]]] = {}
        for e in raw_edges:
            if isinstance(e, dict) and isinstance(e.get("from"), str) and isinstance(e.get("to"), str):
                incoming.setdefault(e["to"], []).append(e)

        def _ancestor_event_guards(nid: str, seen: set[str] | None = None) -> set[tuple[str, str]]:
            seen = set() if seen is None else seen
            if nid in seen:
                return set()
            seen.add(nid)
            guards: set[tuple[str, str]] = set()
            for edge in incoming.get(nid, []):
                src = edge["from"]
                ev = edge.get("on", "completed")
                if ev in ("found", "not_found", "timeout"):
                    guards.add((src, ev))
                guards.update(_ancestor_event_guards(src, seen))
            return guards

        for node in raw_nodes:
            if not isinstance(node, dict) or "join" in node:
                continue
            nid = node.get("id")
            inc = incoming.get(nid, []) if isinstance(nid, str) else []
            if len(inc) < 2:
                continue
            per_branch_guards: list[dict[str, set[str]]] = []
            for edge in inc:
                bg: dict[str, set[str]] = {}
                ev = edge.get("on", "completed")
                if ev in ("found", "not_found", "timeout"):
                    bg.setdefault(edge["from"], set()).add(ev)
                for src, gev in _ancestor_event_guards(edge["from"]):
                    bg.setdefault(src, set()).add(gev)
                per_branch_guards.append(bg)
            # If two incoming branches require different exclusive events from the same search node, join="all" is impossible.
            has_mutex = False
            for i in range(len(per_branch_guards)):
                for j in range(i + 1, len(per_branch_guards)):
                    common = set(per_branch_guards[i]) & set(per_branch_guards[j])
                    if any(per_branch_guards[i][s] != per_branch_guards[j][s] for s in common):
                        has_mutex = True
                        break
                if has_mutex:
                    break
            if has_mutex:
                node["join"] = "any"


def _prefix_place_corrections(draft: str, corrections: list[dict[str, str]]) -> str:
    if not corrections:
        return draft
    pairs = "、".join(f"「{c['input']}」→「{c['matched']}」" for c in corrections)
    return f"> 地点核对：已按地点库将 {pairs} 匹配为标准登记地点（如与您所指不一致请告知）。\n\n{draft}"


def compile_and_plan(request: dict[str, Any]) -> dict[str, Any]:
    """Compile Declarative Mission IR into validated flight actions and delivery summary."""
    if not isinstance(request, dict):
        raise AtomicError("INVALID_ARGUMENT", "输入必须为 JSON 对象")

    mode = str(request.get("mode") or "plan").strip().lower()
    if mode not in ("plan", "feasibility_only"):
        raise AtomicError("INVALID_ARGUMENT", "mode 须为 plan 或 feasibility_only")
    feasibility_only = mode == "feasibility_only"

    ir_work = deepcopy(request)
    _normalize_direct_nodes(ir_work)

    # Stage 1: Capability & missing-dimension pre-gating (zero DB/solver cost on block)
    cap_check = check_mission_capabilities(ir_work)
    if cap_check["has_top_block"]:
        issues = cap_check["top_issues"]
        status = (
            "COMMONSENSE_VIOLATION" if any(i["kind"] == "COMMONSENSE_VIOLATION" for i in issues)
            else "NEEDS_CLARIFICATION" if any(i["kind"] == "NEEDS_CLARIFICATION" for i in issues)
            else "UNSUPPORTED_CAPABILITY"
        )
        return {
            "status": status,
            "submitted": False,
            "validated": False,
            "artifact_created": False,
            "issues": issues,
            "atomic_operators": list(ATOMIC_OPERATORS),
            "summary": {
                "status": status,
                "issues": issues,
                "delivery_draft": _render_blocked_draft(issues, status),
            },
        }

    ir_kind, groups = _normalize_ir_to_groups(ir_work)
    # Validate effective group/task/node speed & numeric values before fleet comparisons and graph merging.
    if ir_kind == "graph":
        if ir_work.get("speed") is None:
            sm = _extract_speed_with_mode(ir_work)
            if sm in ("max", "slow", "cruise"):
                ir_work["speed"] = sm
        ir_work.pop("speed_mode", None)
        for node in ir_work.get("nodes") or []:
            if isinstance(node, dict):
                if node.get("speed") is None:
                    sm = _extract_speed_with_mode(node)
                    if sm in ("max", "slow", "cruise"):
                        node["speed"] = sm
                node.pop("speed_mode", None)
                for skey in ("speed", "work_speed"):
                    if node.get(skey) is not None:
                        node[skey] = _normalize_speed_spec(node[skey], f"node.{skey}")
                if node.get("flight_alt") is not None:
                    finite(node["flight_alt"], "node.flight_alt", True)
    for params in groups or [ir_work]:
        prefix = params.get("group_id", "mission")
        for key in ("speed", "work_speed"):
            if params.get(key) is not None:
                params[key] = _normalize_speed_spec(params[key], f"{prefix}.{key}")
        for key in ("flight_alt", "search_timeout"):
            if params.get(key) is not None:
                finite(params[key], f"{prefix}.{key}", True)
        for task in params.get("tasks") or []:
            if isinstance(task, dict):
                for key in ("speed", "work_speed"):
                    if task.get(key) is not None:
                        task[key] = _normalize_speed_spec(task[key], f"{prefix}.task.{key}")
                if task.get("flight_alt") is not None:
                    finite(task["flight_alt"], f"{prefix}.task.flight_alt", True)
    env = ir_work.get("env")
    if env is not None:
        if not isinstance(env, dict):
            raise AtomicError("INVALID_ARGUMENT", "env 须为对象")
        for key in ("wind_speed_mps", "temperature_c"):
            if env.get(key) is not None:
                finite(env[key], f"env.{key}")
        if (env.get("wind_speed_mps") or 0) < 0:
            raise AtomicError("INVALID_ARGUMENT", "wind_speed_mps 不能为负数")
    blocked_notes: list[dict[str, str]] = []
    if ir_kind == "groups" and groups is not None:
        kept_groups = []
        for g in groups:
            gid = g["group_id"]
            if gid in cap_check["group_issues"]:
                blocked_notes.extend(cap_check["group_issues"][gid])
            else:
                kept_groups.append(g)
        if not kept_groups:
            status = (
                "COMMONSENSE_VIOLATION" if any(i["kind"] == "COMMONSENSE_VIOLATION" for i in blocked_notes)
                else "NEEDS_CLARIFICATION" if any(i["kind"] == "NEEDS_CLARIFICATION" for i in blocked_notes)
                else "UNSUPPORTED_CAPABILITY"
            )
            return {
                "status": status,
                "submitted": False,
                "validated": False,
                "artifact_created": False,
                "issues": blocked_notes,
                "atomic_operators": list(ATOMIC_OPERATORS),
                "summary": {
                    "status": status,
                    "issues": blocked_notes,
                    "delivery_draft": _render_blocked_draft(blocked_notes, status),
                },
            }
        groups = kept_groups

    # Stage 2: Resolve all places & offsets once (collect all unresolved places in one pass)
    places_rows, places_idx = _build_places_index()
    used_places: dict[str, dict[str, Any]] = {}
    place_corrections: list[dict[str, str]] = []
    place_errs: list[dict[str, Any]] = []
    seen_err_keys: set[tuple[Any, Any]] = set()

    def _record_place_err(err: dict[str, Any]) -> None:
        ek = (err.get("kind"), err.get("place"))
        if ek not in seen_err_keys:
            seen_err_keys.add(ek)
            place_errs.append(err)

    if ir_kind == "groups" and groups is not None:
        for g in groups:
            for t in g["tasks"]:
                err = _apply_geometry_resolution(t, places_rows, places_idx, used_places, corrections=place_corrections)
                if err:
                    _record_place_err(err)
    else:
        for node in ir_work.get("nodes") or []:
            if isinstance(node.get("job"), dict):
                err = _apply_geometry_resolution(node["job"], places_rows, places_idx, used_places, corrections=place_corrections)
                if err:
                    _record_place_err(err)
            params = node.get("params") or {}
            if node.get("action") == "transit":
                has_coords = (
                    (params.get("lon") is not None and params.get("lat") is not None)
                    or (params.get("longitude") is not None and params.get("latitude") is not None)
                )
                if params.get("offset") is not None:
                    tmp = {"place": params.get("target"), "offset": params.get("offset")}
                    if has_coords:
                        tmp.update(
                            center_lon=params.get("lon") if params.get("lon") is not None else params.get("longitude"),
                            center_lat=params.get("lat") if params.get("lat") is not None else params.get("latitude"),
                        )
                    err = _apply_geometry_resolution(tmp, places_rows, places_idx, used_places, corrections=place_corrections)
                    if err:
                        _record_place_err(err)
                    else:
                        params["lon"], params["lat"] = tmp["center_lon"], tmp["center_lat"]
                        params.pop("offset", None)
                        if tmp.get("name"):
                            params["target"] = tmp["name"]
                elif not has_coords and isinstance(params.get("target"), str) and params["target"].strip():
                    row, err = _resolve_place_row(params["target"], places_rows, places_idx, corrections=place_corrections)
                    if err:
                        _record_place_err(err)
                    elif row is not None:
                        used_places[row["region_name"]] = row
                        params["target"] = row["region_name"]

    if place_errs:
        draft_items = [{"reason": e["reason"], "alternative": "请明确地点名称后重新规划。"} for e in place_errs]
        return {
            "status": "NEEDS_CLARIFICATION",
            "submitted": False,
            "validated": False,
            "artifact_created": False,
            "issues": place_errs,
            "summary": {
                "status": "NEEDS_CLARIFICATION",
                "issues": place_errs,
                "delivery_draft": _render_blocked_draft(draft_items, "NEEDS_CLARIFICATION"),
            },
        }

    places_subset = list(used_places.values()) or places_rows

    # Stage 3: Fleet selection & disjoint assignment across groups
    fleet = _load_full_fleet()
    env = request.get("env")
    top_excl = {normalize_uav_id(x) for x in (request.get("exclude_uavs") or [])}

    if ir_kind == "groups" and groups is not None:
        group_pools = []
        for g in groups:
            gid = g["group_id"]
            group_centers = []
            for tk in g["tasks"]:
                if tk.get("center_lon") is not None and tk.get("center_lat") is not None:
                    group_centers.append((float(tk["center_lon"]), float(tk["center_lat"])))
                elif tk.get("place") and tk["place"] in used_places:
                    group_centers.append(_place_center_coords(used_places[tk["place"]]))

            num_spds = [s for s in (g.get("speed"), *(t.get("speed") for t in g["tasks"])) if isinstance(s, (int, float))]
            num_wspds = [s for s in (g.get("work_speed"), *(t.get("work_speed") for t in g["tasks"])) if isinstance(s, (int, float))]
            num_alts = [float(a) for a in (g.get("flight_alt"), *(t.get("flight_alt") for t in g["tasks"])) if isinstance(a, (int, float))]
            cands, diag = _filter_candidates_for_group(
                fleet,
                g.get("uav_filter") or {},
                env,
                max(num_alts) if num_alts else g.get("flight_alt"),
                max(num_spds) if num_spds else g.get("speed"),
                max(num_wspds) if num_wspds else g.get("work_speed"),
                group_centers,
                top_excl,
            )
            if not cands:
                msg = f"{gid} 没有符合筛选与物理/环境约束的可用无人机。" + (" " + " ".join(diag["notes"]) if diag["notes"] else "")
                return {
                    "status": "NO_MATCHING_UAV",
                    "submitted": False,
                    "validated": False,
                    "artifact_created": False,
                    "group_id": gid,
                    "diagnostics": diag,
                    "summary": {
                        "status": "NO_MATCHING_UAV",
                        "message": msg,
                        "diagnostics": diag,
                        "delivery_draft": _render_blocked_draft([{"reason": msg, "alternative": "请调整机型筛选条件、环境参数或航高要求后重新规划。"}], "UNSUPPORTED_CAPABILITY"),
                    },
                }
            sorted_cands = _sort_candidates_by_prefer(cands, (g.get("uav_filter") or {}).get("prefer"), bool(group_centers))
            req_n = int(g.get("required_drones") or 1)
            if len(sorted_cands) < req_n:
                msg = f"{gid} 需要 {req_n} 架无人机，但当前仅有 {len(sorted_cands)} 架符合条件（{[c['uav_id'] for c in sorted_cands]}）。"
                return {
                    "status": "NO_MATCHING_UAV",
                    "submitted": False,
                    "validated": False,
                    "artifact_created": False,
                    "group_id": gid,
                    "summary": {
                        "status": "NO_MATCHING_UAV",
                        "message": msg,
                        "delivery_draft": _render_blocked_draft([{"reason": msg, "alternative": "请减少所需架数或放宽筛选条件。"}], "UNSUPPORTED_CAPABILITY"),
                    },
                }
            group_pools.append((gid, sorted_cands, req_n))

        # Check if explicit identical UAV IDs were intentionally shared across groups; otherwise enforce disjoint UAVs
        explicit_sets = [set((g.get("uav_filter") or {}).get("uav_ids") or []) for g in groups]
        any_explicit_overlap = len(groups) > 1 and any(explicit_sets[i] & explicit_sets[j] for i in range(len(groups)) for j in range(i + 1, len(groups)) if explicit_sets[i] and explicit_sets[j])
        if any_explicit_overlap:
            group_uavs = {gid: [c["uav_id"] for c in pool[:req_n]] for gid, pool, req_n in group_pools}
        else:
            group_uavs = _assign_distinct_uavs(group_pools)
            if group_uavs is None:
                msg = "多组互斥分配无法为各组找到足够的不重复可用无人机。"
                return {
                    "status": "NO_FEASIBLE_ALLOCATION",
                    "submitted": False,
                    "validated": False,
                    "artifact_created": False,
                    "summary": {"status": "NO_FEASIBLE_ALLOCATION", "message": msg},
                }

        # Stage 4: Route to Static Pipeline Engine vs Task Graph Engine
        has_task_override = any(
            (t.get("speed") is not None and t.get("speed") != g.get("speed"))
            or (t.get("work_speed") is not None and t.get("work_speed") != g.get("work_speed"))
            or (t.get("flight_alt") is not None and t.get("flight_alt") != g.get("flight_alt"))
            for g in groups for t in g["tasks"]
        )
        pure_static = (not has_task_override) and all(
            (t.get("action") or t.get("task_type") or "search") in _STATIC_ACTIONS and t.get("on") in (None, "completed")
            for g in groups for t in g["tasks"]
        )

        if pure_static:
            participants = []
            artifact_files = []
            alt_idx = 0
            try:
                for g in groups:
                    uids = group_uavs[g["group_id"]]
                    if len(groups) == 1 and g.get("flight_alt") is None:
                        eff_alt = None
                    else:
                        base_alt = float(g["flight_alt"]) if g.get("flight_alt") is not None else DEFAULT_REF_ALT_M
                        eff_alt = round(base_alt + 0.3 * alt_idx, 3)
                    alt_idx += len(uids)
                    res = _run_static_pipeline_for_group(g, uids, places_subset, flight_alt_override=eff_alt)
                    for p in res["summary"]["participants"]:
                        p["return_to_home"] = True if g.get("return_to_home") is None else bool(g["return_to_home"])
                        participants.append(p)
                    artifact_files.append(res["artifact_file"])
            except AtomicError as exc:
                # Enrich infeasible errors with nearby reachable alternatives from fleet in 1 shot.
                t0 = g["tasks"][0]
                c0 = None
                if t0.get("center_lon") is not None and t0.get("center_lat") is not None:
                    c0 = (float(t0["center_lon"]), float(t0["center_lat"]))
                elif t0.get("place") and t0["place"] in used_places:
                    c0 = _place_center_coords(used_places[t0["place"]])
                alt_cands, _ = _filter_candidates_for_group(
                    fleet, {}, env, g.get("flight_alt"), g.get("speed"), g.get("work_speed"), c0, top_excl
                )
                alt_sorted = _sort_candidates_by_prefer(alt_cands, ["max_endurance", "dist_m"], c0 is not None)
                alts = [
                    {
                        "uav_id": a["uav_id"],
                        "dist_m": round(a.get("_dist_m", 0.0), 1),
                        "range_budget_m": round(a["range_budget"], 1),
                        "max_flight_radius_m": a.get("max_flight_radius"),
                        "max_altitude_m": a.get("max_altitude"),
                        "reachable_lb": a.get("_reachable_lb"),
                    }
                    for a in alt_sorted[:5]
                ]
                msg = f"{g['group_id']} 规划不可行（{exc.code}）：{exc}"
                return {
                    "status": exc.code,
                    "submitted": False,
                    "validated": False,
                    "artifact_created": False,
                    "group_id": g["group_id"],
                    "message": msg,
                    "details": exc.details,
                    "nearby_alternatives": alts,
                    "summary": {
                        "status": exc.code,
                        "message": msg,
                        "details": exc.details,
                        "nearby_alternatives": alts,
                        "delivery_draft": _render_blocked_draft(
                            [{"reason": msg, "alternative": f"可考虑改派附近可达机型：{[a['uav_id'] for a in alts[:3]]}，或调整航高/航速/区域参数。"}],
                            "UNSUPPORTED_CAPABILITY",
                        ),
                    },
                }

            task_key = res["summary"]["task_key"] if len(groups) == 1 else (request.get("task_key") or f"mission-{uuid.uuid4().hex[:8]}")
            artifact_file = artifact_files[0]
            budget_scope = res["summary"]["budget_scope"]
            show_actions = res["summary"]["show_actions"]

            # Target validation (only search tasks with targets)
            target_pairs = []
            for g in groups:
                uids = group_uavs[g["group_id"]]
                for t in g["tasks"]:
                    if (t.get("action") or t.get("task_type") or "search") == "search" and t.get("targets"):
                        for u in uids:
                            target_pairs.append((u, t["targets"]))
            targets_check = _validate_all_search_targets(target_pairs, task_key)

            delivery_file = None
            if not feasibility_only:
                all_targets = [t for tc in targets_check for t in tc["targets"]]
                rth_all = all(p.get("return_to_home", True) for p in participants)
                policies = {"land_on_return": True} if rth_all else {"land_on_return": False, "on_search_complete": "HOLD"}
                dpath = ARTIFACTS / "requests" / f"delivery_{task_key}.json"
                dobj = {
                    "task_key": task_key,
                    "artifact_file": artifact_file,
                    "participants": [p["uav_id"] for p in participants],
                    "targets": all_targets,
                    "policies": policies,
                }
                if len(groups) > 1 and "artifact_files" in locals() and len(artifact_files) > 1:
                    dobj["artifact_files"] = artifact_files
                publish_artifact(dpath, json.dumps(dobj, ensure_ascii=False, indent=2) + "\n")
                delivery_file = str(dpath.resolve())

            payload = {
                "status": "OK",
                "engine": "static_pipeline",
                "submitted": False,
                "validated": True,
                "artifact_created": True,
                "artifact_file": artifact_file,
                "delivery_file": delivery_file,
                "summary": {
                    "status": "OK",
                    "engine": "static_pipeline",
                    "task_key": task_key,
                    "validated": True,
                    "submitted": False,
                    "validated_for_execution": False,
                    "show_actions": show_actions,
                    "budget_scope": budget_scope,
                    "participants": participants,
                    "targets_check": targets_check,
                    "delivery_file": delivery_file,
                    "blocked_subtasks": blocked_notes,
                    **({"place_corrections": place_corrections} if place_corrections else {}),
                },
            }
            return finalize_delivery_payload(
                payload,
                lambda af, inline: _prefix_place_corrections(
                    _render_static_draft(
                        participants,
                        budget_scope,
                        bool(targets_check),
                        show_actions,
                        blocked_notes,
                        feasibility_only,
                        actions_file=af,
                        include_inline_actions=inline,
                    ),
                    place_corrections,
                ),
            )

        # Stage 4B: Compile multi-group / interface / hybrid tasks into Task Graph
        # Omission inherits the group's default, never another group's override.
        settings = {tuple(g.get(k) for k in ("speed", "work_speed", "flight_alt", "search_timeout"))
                    for g in groups}
        if len(settings) > 1:
            if any_explicit_overlap:
                raise AtomicError("INVALID_ARGUMENT", "同机跨组参数不同，请明确各组独立机号或统一参数")
            pool_map = {gid: pool for gid, pool, _ in group_pools}
            used_final: set[str] = set()
            combined_assignments = []
            combined_violations = []
            combined_pending = []
            combined_synth = {}
            alt_idx = 0
            last_tg_sum = None
            for g in groups:
                gid = g["group_id"]
                req_n = int(g.get("required_drones") or 1)
                explicit_uids = (g.get("uav_filter") or {}).get("uav_ids")
                trial_sets = [group_uavs[gid]]
                if not explicit_uids and req_n == 1:
                    for c in pool_map[gid]:
                        uid = c["uav_id"]
                        if uid not in trial_sets[0] and uid not in used_final:
                            trial_sets.append([uid])
                chosen_sub = None
                chosen_raw = None
                chosen_uids = trial_sets[0]
                first_fail = None
                tried_fail_uids: list[str] = []
                for cand_uids in trial_sets[:8]:
                    if any(u in used_final for u in cand_uids):
                        continue
                    sub_req = _compile_groups_to_graph([g], {gid: cand_uids}, ir_work)
                    if g.get("flight_alt") is None:
                        sub_req["flight_alt"] = round(DEFAULT_REF_ALT_M + 0.3 * alt_idx, 3)
                    sub_raw = graph_compute(sub_req)
                    sub_sum = sub_raw.pop("_summary", {})
                    sc0 = (sub_sum.get("scenarios") or [{}])[0]
                    if not sc0.get("violations") and sub_sum.get("planning_status") != "INFEASIBLE":
                        chosen_sub, chosen_raw, chosen_uids = sub_sum, sub_raw, cand_uids
                        break
                    tried_fail_uids.extend(cand_uids)
                    if first_fail is None:
                        # Preserve the highest-priority (nearest) candidate's failure instead of overwriting with farther ones
                        first_fail = (sub_sum, sub_raw, cand_uids)
                if chosen_sub is None and first_fail is not None:
                    chosen_sub, chosen_raw, chosen_uids = first_fail
                sc0 = ((chosen_sub or {}).get("scenarios") or [{}])[0]
                sub_violations = sc0.get("violations") or []
                sub_failed = (chosen_sub or {}).get("planning_status") == "INFEASIBLE" or bool(sub_violations)
                if sub_failed:
                    if last_tg_sum is None:
                        last_tg_sum = chosen_sub
                    group_uavs[gid] = []
                    reasons = []
                    for v in sub_violations:
                        vv = dict(v)
                        vv["message"] = f"[{gid}] {vv.get('message', '')}"
                        combined_violations.append(vv)
                        reasons.append(vv["message"])
                    if len(tried_fail_uids) > 1:
                        reasons.append(f"已核查全部 {len(tried_fail_uids)} 架符合筛选条件的候选机（{', '.join(tried_fail_uids)}），均不满足航程/半径要求")
                    blocked_notes.append({
                        "scope": gid,
                        "reason": "；".join(reasons) or f"[{gid}] 不可行",
                        "alternative": "调整该组机型、速度、航高或任务路线后重新规划",
                    })
                    continue
                used_final.update(chosen_uids)
                group_uavs[gid] = chosen_uids
                alt_idx += len(chosen_uids)
                last_tg_sum = chosen_sub
                combined_assignments.extend(sc0.get("assignments") or [])
                combined_pending.extend(sc0.get("pending") or [])
                if chosen_raw:
                    raw_sc0 = (chosen_raw.get("scenarios") or [{}])[0]
                    combined_synth.update(raw_sc0.get("synthesized_actions") or {})
            pstatus = "INFEASIBLE" if (combined_violations and not combined_assignments) else ("CONDITIONAL" if (combined_pending or combined_violations) else "PLANNED")
            tg_sum = {
                "planning_status": pstatus,
                "submitted": False,
                "validated_for_execution": False,
                "show_actions": last_tg_sum.get("show_actions", True) if last_tg_sum else True,
                "task_keys": (last_tg_sum or {}).get("task_keys") or [f"tg-{uuid.uuid4().hex[:8]}"],
                "budget_scope": (last_tg_sum or {}).get("budget_scope", ""),
                "scenarios": [{
                    "scenario_id": "B1",
                    "condition": "多组独立协同（各组按组内航速与结束策略）",
                    "planning_status": pstatus,
                    "assignments": combined_assignments,
                    "violations": combined_violations,
                    "pending": combined_pending,
                }],
            }
            tg_raw = {"status": "OK", "planning_status": pstatus, "groups": [g["group_id"] for g in groups], "scenarios": [{"scenario_id": "B1", "synthesized_actions": combined_synth}]}
        else:
            tg_req = _compile_groups_to_graph(groups, group_uavs, ir_work)
            tg_raw = graph_compute(tg_req)
            tg_sum = tg_raw.pop("_summary", {})
            # If parallel sync waiting bound caused infeasibility on a multi-UAV shared group,
            # transparently test non-blocking relay collaboration so the caller gets an honest, working plan + notice.
            if (
                tg_sum.get("planning_status") == "INFEASIBLE"
                and (tg_req.get("constraints") or {}).get("collaboration_mode") == "parallel"
                and any(
                    v.get("code") == "NO_FEASIBLE_ALLOCATION"
                    for sc in (tg_sum.get("scenarios") or [])
                    for v in (sc.get("violations") or [])
                )
            ):
                relay_req = deepcopy(tg_req)
                relay_req["constraints"]["collaboration_mode"] = "relay"
                relay_raw = graph_compute(relay_req)
                relay_sum = relay_raw.pop("_summary", {})
                if relay_sum.get("planning_status") in ("PLANNED", "CONDITIONAL"):
                    for sc in relay_sum.get("scenarios") or []:
                        sc.setdefault("pending", []).append({
                            "code": "COLLABORATION_MODE_FALLBACK",
                            "message": "各机起飞点距目标区远近不同，严格同时刻抵达等待超续航预算；已按各机到位即作业的分片协同模式规划，如必须同时刻同步抵达请确认调整。",
                        })
                    tg_raw, tg_sum = relay_raw, relay_sum
    else:
        # Direct Task Graph IR path (with optional uav_filter)
        tg_req = {k: v for k, v in ir_work.items() if k in {
            "nodes", "edges", "flight_alt", "speed", "work_speed", "search_timeout", "uav_ids",
            "exclude_uavs", "payload", "constraints", "solver_options", "max_duration_s",
            "runtime_bindings", "observed_events", "return_to_home",
        }}
        g_nodes = tg_req.get("nodes") or []
        explicit_node_uavs: list[str] = []
        unnamed_node_objs: list[dict[str, Any]] = []
        for n in g_nodes:
            if not isinstance(n, dict):
                continue
            if n.get("uav_id"):
                uid = normalize_uav_id(n["uav_id"])
                n["uav_id"] = uid
                if uid not in explicit_node_uavs:
                    explicit_node_uavs.append(uid)
            elif n.get("id"):
                unnamed_node_objs.append(n)

        if request.get("uav_filter"):
            # Prefer target center from unnamed nodes when mixing explicit UAVs with a filtered UAV.
            center_sources = unnamed_node_objs if (explicit_node_uavs and unnamed_node_objs) else g_nodes
            first_center = None
            for n in (*center_sources, *g_nodes):
                if not isinstance(n, dict):
                    continue
                j = n.get("job") or {}
                if j.get("center_lon") is not None and j.get("center_lat") is not None:
                    first_center = (float(j["center_lon"]), float(j["center_lat"]))
                    break
                if j.get("place") and j["place"] in used_places:
                    first_center = _place_center_coords(used_places[j["place"]])
                    break
                p = n.get("params") or {}
                if p.get("lon") is not None and p.get("lat") is not None:
                    first_center = (float(p["lon"]), float(p["lat"]))
                    break
                if p.get("target") and p["target"] in used_places:
                    first_center = _place_center_coords(used_places[p["target"]])
                    break
            scope_nodes = unnamed_node_objs if (explicit_node_uavs and unnamed_node_objs) else g_nodes
            num_spds = [s for s in (tg_req.get("speed"), *(n.get("speed") for n in scope_nodes)) if isinstance(s, (int, float))]
            num_wspds = [s for s in (tg_req.get("work_speed"), *(n.get("work_speed") for n in scope_nodes)) if isinstance(s, (int, float))]
            num_alts = [float(a) for a in (tg_req.get("flight_alt"), *(n.get("flight_alt") for n in scope_nodes)) if isinstance(a, (int, float))]
            filter_excl = (top_excl | set(explicit_node_uavs)) if (explicit_node_uavs and unnamed_node_objs) else top_excl
            cands, diag = _filter_candidates_for_group(
                fleet, request["uav_filter"], env,
                max(num_alts) if num_alts else tg_req.get("flight_alt"),
                max(num_spds) if num_spds else tg_req.get("speed"),
                max(num_wspds) if num_wspds else tg_req.get("work_speed"),
                first_center, filter_excl,
            )
            if not cands:
                msg = "没有符合筛选与物理/环境约束的可用无人机。" + (" " + " ".join(diag["notes"]) if diag["notes"] else "")
                return {
                    "status": "NO_MATCHING_UAV",
                    "submitted": False,
                    "validated": False,
                    "artifact_created": False,
                    "summary": {"status": "NO_MATCHING_UAV", "message": msg, "delivery_draft": _render_blocked_draft([{"reason": msg, "alternative": "请调整筛选条件。"}], "UNSUPPORTED_CAPABILITY")},
                }
            prefer_spec = request["uav_filter"].get("prefer")
            sorted_cands = _sort_candidates_by_prefer(cands, prefer_spec, first_center is not None)
            req_n = int((tg_req.get("constraints") or {}).get("required_drones") or 1)
            if explicit_node_uavs and unnamed_node_objs:
                # Mixed graph: keep explicit node UAVs in uav_ids and restrict unnamed nodes to filtered candidates.
                unnamed_has_geom = any(n.get("action") in _STATIC_ACTIONS for n in unnamed_node_objs)
                filtered_uids = [c["uav_id"] for c in sorted_cands[:15]]
                if not unnamed_has_geom:
                    # Pure interface/transit unnamed nodes (e.g. relay standby/observe) need a concrete bound executor.
                    chosen_uid = filtered_uids[0]
                    for n in unnamed_node_objs:
                        n["uav_id"] = chosen_uid
                    tg_req["uav_ids"] = list(dict.fromkeys([*explicit_node_uavs, chosen_uid]))
                else:
                    tg_req["uav_ids"] = list(dict.fromkeys([*explicit_node_uavs, *filtered_uids]))
                    allowed_map = tg_req.setdefault("constraints", {}).setdefault("allowed_assignments", {})
                    for n in unnamed_node_objs:
                        if n.get("action") in _STATIC_ACTIONS:
                            allowed_map.setdefault(n["id"], filtered_uids)
                tg_raw = graph_compute(tg_req)
                tg_sum = tg_raw.pop("_summary", {})
            elif prefer_spec and len(sorted_cands) > req_n:
                tg_req["uav_ids"] = list(dict.fromkeys([*explicit_node_uavs, *(c["uav_id"] for c in sorted_cands[:req_n])]))
                tg_raw = graph_compute(tg_req)
                tg_sum = tg_raw.pop("_summary", {})
                if tg_sum.get("planning_status") == "INFEASIBLE":
                    tg_req["uav_ids"] = list(dict.fromkeys([*explicit_node_uavs, *(c["uav_id"] for c in sorted_cands[:15])]))
                    tg_raw = graph_compute(tg_req)
                    tg_sum = tg_raw.pop("_summary", {})
            else:
                tg_req["uav_ids"] = list(dict.fromkeys([*explicit_node_uavs, *(c["uav_id"] for c in sorted_cands[:15])]))
                tg_raw = graph_compute(tg_req)
                tg_sum = tg_raw.pop("_summary", {})
        else:
            if explicit_node_uavs and tg_req.get("uav_ids"):
                tg_req["uav_ids"] = list(dict.fromkeys([*(normalize_uav_id(u) for u in tg_req["uav_ids"]), *explicit_node_uavs]))
            tg_raw = graph_compute(tg_req)
            tg_sum = tg_raw.pop("_summary", {})

    artifact_file, _ = _save_atomic_artifact("task_graph_plan", request, tg_raw)
    task_key = (tg_sum.get("task_keys") or [f"tg-{uuid.uuid4().hex[:8]}"])[0]

    # Target validation for graph search nodes with targets
    target_pairs = []
    if ir_kind == "groups" and groups is not None:
        for g in groups:
            uids = group_uavs[g["group_id"]]
            for t in g["tasks"]:
                if (t.get("action") or t.get("task_type") or "search") == "search" and t.get("targets"):
                    for u in uids:
                        target_pairs.append((u, t["targets"]))
    else:
        sc0 = (tg_sum.get("scenarios") or [{}])[0]
        all_actors = [a["uav_id"] for a in sc0.get("assignments") or []]
        for n in ir_work.get("nodes") or []:
            if n.get("action") == "search" and (n.get("params") or {}).get("targets"):
                uids = [n["uav_id"]] if n.get("uav_id") else all_actors
                for u in uids:
                    target_pairs.append((u, n["params"]["targets"]))
    targets_check = _validate_all_search_targets(target_pairs, task_key)

    delivery_file = None
    pstatus = tg_sum.get("planning_status")
    if not feasibility_only and pstatus in ("PLANNED", "CONDITIONAL"):
        dpath = ARTIFACTS / "requests" / f"delivery_{task_key}.json"
        dobj = {
            "task_key": task_key,
            "artifact_file": artifact_file,
            "planning_status": pstatus,
            "targets": [t for tc in targets_check for t in tc["targets"]],
        }
        publish_artifact(dpath, json.dumps(dobj, ensure_ascii=False, indent=2) + "\n")
        delivery_file = str(dpath.resolve())

    action_validation = {}
    for sc in tg_raw.get("scenarios") or []:
        sid = sc.get("scenario_id") or "B1"
        synth = sc.get("synthesized_actions") or {}
        if synth:
            action_validation[sid] = {
                uid: {
                    "fc_actions_validated": info.get("fc_actions_validated"),
                    "fc_validation_error": info.get("fc_validation_error"),
                    "interface_action_cmds": info.get("interface_action_cmds") or [],
                }
                for uid, info in synth.items()
            }
    payload = {
        "status": "OK",
        "engine": "task_graph",
        "submitted": False,
        "validated": pstatus in ("PLANNED", "CONDITIONAL"),
        "artifact_created": True,
        "artifact_file": artifact_file,
        "delivery_file": delivery_file,
        "summary": {
            "status": "OK",
            "engine": "task_graph",
            "task_key": task_key,
            **tg_sum,
            "action_validation": action_validation,
            "targets_check": targets_check,
            "delivery_file": delivery_file,
            "blocked_subtasks": blocked_notes,
            **({"place_corrections": place_corrections} if place_corrections else {}),
        },
    }
    has_search_targets = bool(targets_check) or any(
        (t.get("action") or t.get("task_type")) == "search"
        for g in (groups or [])
        for t in (g.get("tasks") or [])
    ) or any(n.get("action") == "search" for n in (ir_work.get("nodes") or []))
    return finalize_delivery_payload(
        payload,
        lambda af, inline: _prefix_place_corrections(
            _render_graph_draft(
                tg_sum,
                has_search_targets,
                blocked_notes,
                feasibility_only,
                actions_file=af,
                include_inline_actions=inline,
            ),
            place_corrections,
        ),
    )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Compile and plan declarative UAV Mission IR")
    src = parser.add_mutually_exclusive_group(required=True)
    src.add_argument("--input", help="Mission IR JSON string")
    src.add_argument("--input-file", help="Path to Mission IR JSON file inside workspace")
    args = parser.parse_args(argv)
    try:
        raw_text = args.input if args.input is not None else checked_input_path(args.input_file).read_text(encoding="utf-8-sig")
        req = load_json(raw_text)
        res = compile_and_plan(req)
        code = 0 if res.get("status") == "OK" else 2
    except AtomicError as exc:
        res = {"status": exc.code, "message": str(exc), **exc.details, "artifact_created": False}
        code = 2
    except Exception as exc:
        res = {"status": "INTERNAL_ERROR", "message": str(exc), "error_type": type(exc).__name__, "artifact_created": False}
        code = 2
    print(json.dumps(res, ensure_ascii=False, separators=(",", ":"), allow_nan=False))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
