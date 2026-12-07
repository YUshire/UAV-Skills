#!/usr/bin/env python3
"""从本次 build 产物组装原始动作、离线校验，并保存完整序列及报告。"""
from copy import deepcopy
import math
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from uav_runtime.atomic.common import AtomicError, require, required, run
from uav_runtime.delivery_draft import render_pipeline_draft
import submit_queue_batch as batch_validator


REPORT_FIELDS = ("uav_id", "flight_alt", "jobs", "battery_level", "flight_remain",
                 "range_budget", "time_budget", "estimated_range_m", "estimated_battery_after")
SHOW_ACTIONS = True  # True 展示动作 JSON；False 不展示，仍组装、校验和保存完整动作。
SHOW_ACTIONS_MODE = os.environ.get("UAV_SHOW_ACTIONS", "compact").strip().lower()


def _haversine_m(lon1, lat1, lon2, lat2):
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def _round_point(pt):
    """Round compact display waypoint coordinates without altering raw trajectory precision."""
    if not isinstance(pt, dict):
        return pt
    out = dict(pt)
    for k in ("longitude", "latitude"):
        if isinstance(out.get(k), float):
            out[k] = round(out[k], 6)
    if isinstance(out.get("altitude"), float):
        out["altitude"] = round(out["altitude"], 2)
    return out


def _round_box(box):
    if isinstance(box, list) and len(box) == 3 and all(isinstance(v, (int, float)) for v in box):
        return [round(float(box[0]), 6), round(float(box[1]), 6), round(float(box[2]), 2)]
    return box


def _actions_view(raw):
    """Show the assembled sequence without repeating long waypoint arrays."""
    view = []
    for action in raw:
        params = deepcopy(action.get("params", {}))
        waypoints = params.get("waypoints")
        if isinstance(waypoints, list):
            params["waypoints"] = {"count": len(waypoints),
                                   "first": _round_point(waypoints[0]) if waypoints else None,
                                   "last": _round_point(waypoints[-1]) if waypoints else None}
        for bk in ("box_min", "box_max"):
            if bk in params:
                params[bk] = _round_box(params[bk])
        view.append({"cmd": action["cmd"], "task_id": action["task_id"],
                     "step_id": action["step_id"], "params": params})
    return view


def compute(request):
    """输入 plan（可 ref/select 引用 build 的 /data）；只组装和 dry-run，不下发。"""
    require(request, "input", dict)
    if set(request) != {"plan"}:
        raise AtomicError("INVALID_ARGUMENT", "仅接收 plan 字段")
    plan = require(required(request, "plan"), "plan", dict)
    if plan.get("status") != "OK":
        raise AtomicError("INVALID_ARGUMENT", "plan 须为成功的 build 结果")
    task_key = required(plan, "task_key")
    if not isinstance(task_key, str) or not task_key.strip():
        raise AtomicError("INVALID_ARGUMENT", "task_key 须为非空字符串")
    assignments = require(required(plan, "assignments"), "assignments", list)
    if not assignments:
        raise AtomicError("INVALID_ARGUMENT", "assignments 不能为空")
    participants, seen = [], set()
    diagnostics, failures = [], []
    max_distance = batch_validator.DEFAULT_MAX_DISTANCE_M
    for assignment in assignments:
        require(assignment, "assignment", dict)
        uid = required(assignment, "uav_id")
        if not isinstance(uid, str) or not uid.strip() or uid in seen:
            raise AtomicError("INVALID_ARGUMENT", "uav_id 须为唯一非空字符串")
        seen.add(uid)
        task_id = f"{task_key}-{uid}"
        raw = []
        speed = assignment.get("speed") if assignment.get("speed") is not None else plan.get("speed")

        def add(cmd, params, cmd_speed=None):
            params = deepcopy(params)
            use_speed = cmd_speed if cmd_speed is not None else speed
            if use_speed is not None and cmd in ("takeoff", "follow_path", "patrol_move", "fuel_explore"):
                params["max_vel" if cmd == "fuel_explore" else "speed"] = use_speed
            raw.append({"cmd": cmd, "task_id": task_id, "step_id": len(raw) + 1, "params": params})

        add("arm", {})
        add("takeoff", {"altitude": required(assignment, "flight_alt")})
        steps = require(required(assignment, "steps"), "steps", list)
        ends_with_hover = False
        for step in steps:
            require(step, "step", dict)
            kind = required(step, "type")
            step_speed = step.get("work_speed")
            if kind == "transit":
                add("follow_path", {"waypoints": required(step, "waypoints"), "skip_unreachable": False})
                ends_with_hover = False
            elif kind == "search":
                if step.get("path_mode") == "boundary" or step.get("use_waypoints"):
                    laps = step.get("laps", 1)
                    if type(laps) is not int or laps < 1:
                        raise AtomicError("INVALID_ARGUMENT", "边界搜索 laps 须为正整数")
                    for _ in range(laps):
                        add("patrol_move", {"waypoints": required(step, "waypoints"), "skip_unreachable": False}, cmd_speed=step_speed)
                else:
                    add("fuel_explore", {key: required(step, key) for key in ("box_min", "box_max", "timeout_sec")}, cmd_speed=step_speed)
                ends_with_hover = False
            elif kind == "patrol":
                laps = required(step, "laps")
                if type(laps) is not int or laps < 1:
                    raise AtomicError("INVALID_ARGUMENT", "巡逻 laps 须为正整数")
                for _ in range(laps):
                    add("patrol_move", {"waypoints": required(step, "waypoints"), "skip_unreachable": False}, cmd_speed=step_speed)
                ends_with_hover = False
            elif kind == "hover":
                add("hover", {})
                ends_with_hover = True
            else:
                raise AtomicError("INVALID_ARGUMENT", "不支持的航段类型", step_type=kind)
        if not ends_with_hover:
            add("land", {})
        origin = require(required(assignment, "origin"), "origin", dict)
        try:
            batch = batch_validator.validate_batch(raw, origin_lat=required(origin, "latitude"),
                                                   origin_lon=required(origin, "longitude"),
                                                   max_distance_m=max_distance)
        except batch_validator.ValidationError as exc:
            failures.append({"uav_id": uid, "message": str(exc)})
            diagnostics.append({"uav_id": uid, "status": "INVALID_ARGUMENT",
                                "message": str(exc), "validated": False, "submitted": False})
            continue
        report = {key: deepcopy(required(assignment, key)) for key in REPORT_FIELDS}
        for fk in ("range_budget", "time_budget", "estimated_range_m", "estimated_battery_after", "flight_remain"):
            if isinstance(report.get(fk), float):
                report[fk] = round(report[fk], 2)
        report.update(
            speed=speed,
            origin={"longitude": round(origin["longitude"], 6) if isinstance(origin.get("longitude"), float) else origin["longitude"],
                    "latitude": round(origin["latitude"], 6) if isinstance(origin.get("latitude"), float) else origin["latitude"]},
            action_count=len(batch),
            validated=True,
            submitted=False,
        )
        if assignment.get("estimated_time_s") is not None:
            est_t = assignment["estimated_time_s"]
            report["estimated_time_s"] = round(est_t, 2) if isinstance(est_t, float) else est_t
        job_centers = {
            j["job_id"]: j.get("center")
            for j in plan.get("jobs", [])
            if isinstance(j, dict) and "job_id" in j
        }
        takeoff_dists = {}
        for jid in report["jobs"]:
            c = job_centers.get(jid)
            if isinstance(c, (list, tuple)) and len(c) >= 2:
                takeoff_dists[jid] = round(
                    _haversine_m(origin["longitude"], origin["latitude"], c[0], c[1]), 1
                )
        if takeoff_dists:
            report["takeoff_to_jobs_m"] = takeoff_dists
        if SHOW_ACTIONS:
            report["actions"] = deepcopy(raw) if SHOW_ACTIONS_MODE == "full" else _actions_view(raw)
            if SHOW_ACTIONS_MODE == "full":
                report["local_batch"] = deepcopy(batch)
        participants.append({"uav_id": uid, "task_id": task_id, "origin": deepcopy(origin),
                             "raw_batch": raw, "dry_run": {"status": "OK", "validated": True,
                             "submitted": False, "action_count": len(batch), "batch": batch}, "report": report})
        diagnostics.append({"uav_id": uid, "status": "OK", "validated": True,
                            "submitted": False, "action_count": len(batch)})
    if failures:
        raise AtomicError("INVALID_ARGUMENT", failures[0]["message"], uav_id=failures[0]["uav_id"],
                          max_distance_m=max_distance, validated=False, submitted=False,
                          validated_for_execution=False, participants=diagnostics)
    output = {"status": "OK", "task_key": task_key, "validated": True, "submitted": False,
              "stage": "VALIDATED", "execution_state": "NOT_STARTED", "validated_for_execution": False,
              "validation_scope": "action_format_and_coordinate_conversion", "participants": participants,
              "max_distance_m": max_distance}
    for key in ("mock", "map_used", "whole_mission_budget_complete", "budget_scope", "unused", "jobs"):
        output[key] = deepcopy(required(plan, key))
    output["_summary"] = {key: deepcopy(output[key]) for key in
                          ("task_key", "validated", "submitted", "validated_for_execution", "mock", "map_used",
                           "whole_mission_budget_complete", "budget_scope", "max_distance_m", "jobs")}
    output["_summary"]["participants"] = [p["report"] for p in participants]
    output["_summary"]["show_actions"] = SHOW_ACTIONS
    output["_summary"]["actions_format"] = "full" if SHOW_ACTIONS_MODE == "full" else "compact"
    output["_summary"]["delivery_draft"] = render_pipeline_draft(output["_summary"])
    return output


if __name__ == "__main__":
    raise SystemExit(run(compute, "flight_actions"))
