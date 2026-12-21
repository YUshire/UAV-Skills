"""Additive planning-only orchestration over the existing numeric mission pipeline.

Conditional graphs are not flattened into a queue_batch. Unknown target locations
remain references; route evidence only certifies the static prefix actually built.
"""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime
import importlib.util
import json
import math
from pathlib import Path
import re
import sys
import threading

from .area_route import normalize_entry_side
from .atomic.common import AtomicError, finite, require
from .budget_math import (
    DEFAULT_REF_ALT_M,
    MAX_SPEED_TOKENS as _MAX_SPEED_TOKENS,
    cruise_speed_for_uav,
    is_cruise_speed_token,
    is_max_speed_token as _is_max_speed_token,
    is_slow_speed_token,
    slow_speed_for_uav,
)
from .delivery_draft import render_batch_graph_draft, render_graph_draft
from .atomic.query import compute as query
from .atomic.allocation import compute as allocate
from .direct_path import direct_route
from .geodesic import vincenty_direct
from .mission import constraints_for
from .mission_models import digest
from .planning_geometry import (candidate_fov_deg, job_path_mode,
                                job_search_work_m, lon_lat, region_route,
                                search_box, search_lane_m)
from .seven_inputs import prepare_candidates, resolve_jobs
from .seven_geometry import costs, build
from .task_graph import (validate, scenarios, bind, references, GEOMETRY_ACTIONS,
                         FLIGHT_ACTIONS, LABELS, EVENT_LABELS)

_SCRIPT_LOAD_LOCK = threading.Lock()
_SCRIPT_CACHE = {}


def _load_fc_script(filename):
    with _SCRIPT_LOAD_LOCK:
        if filename in _SCRIPT_CACHE:
            return _SCRIPT_CACHE[filename]
        scripts = Path(__file__).resolve().parents[1] / "skills/flight-control/scripts"
        spec = importlib.util.spec_from_file_location(f"_graph_{Path(filename).stem}", scripts / filename)
        module = importlib.util.module_from_spec(spec)
        scripts_str = str(scripts)
        added = scripts_str not in sys.path
        if added:
            sys.path.insert(0, scripts_str)
        try:
            spec.loader.exec_module(module)
        finally:
            if added and scripts_str in sys.path:
                sys.path.remove(scripts_str)
        _SCRIPT_CACHE[filename] = module
        return module


def _effective_payload(request, graph):
    """Derive required payloads from explicit request.payload plus photo/scan/set_mode steps."""
    items = list(request.get("payload") or [])
    for node in graph["nodes"]:
        act = node["action"]
        text = json.dumps(node.get("params") or {}, ensure_ascii=False)
        if act == "photo":
            items.append("高清")
        elif act == "scan" and "激光" in text:
            items.append("激光雷达")
        elif act == "set_mode":
            if "高清" in text:
                items.append("高清")
            if "红外" in text:
                items.append("红外")
    deduped = []
    for x in items:
        if x not in deduped:
            deduped.append(x)
    return deduped


def _issue(code, message, node_id=None):
    result = {"code": code, "message": message}
    if node_id:
        result["node_id"] = node_id
    return result


def _haversine_m(lon1, lat1, lon2, lat2):
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def _show_actions_flag():
    try:
        module = _load_fc_script("assemble_plan.py")
        return bool(getattr(module, "SHOW_ACTIONS", False))
    except Exception:
        return False


def _compact_issue(issue):
    out = {k: issue[k] for k in ("code", "message", "node_id") if k in issue}
    if "max_distance_m" in issue:
        out["max_distance_m"] = issue["max_distance_m"]
    if "coordinate_filter" in issue and isinstance(issue["coordinate_filter"], dict):
        out["coordinate_filter"] = issue["coordinate_filter"]
    if "available_count" in issue:
        out["available_count"] = issue["available_count"]
    if "max_recorded_altitude" in issue:
        out["max_recorded_altitude"] = issue["max_recorded_altitude"]
    screening = issue.get("candidate_screening")
    if isinstance(screening, dict):
        cs = {}
        for k in ("input_count", "total_candidates", "retained_count", "retained_uav_ids",
                  "reachable_count", "cost_excluded_count",
                  "diagnosis", "reasons", "range_ok_but_time_fail"):
            if k in screening:
                cs[k] = screening[k]
        if isinstance(screening.get("alternatives"), dict):
            alt = screening["alternatives"]
            cs["alternatives"] = {
                "feasible_count": alt.get("feasible_count", 0),
                "items": (alt.get("items") or [])[:5],
            }
        if isinstance(screening.get("altitude_alternatives"), dict):
            aalt = screening["altitude_alternatives"]
            cs["altitude_alternatives"] = {
                "default_altitude_m": aalt.get("default_altitude_m"),
                "items": (aalt.get("items") or [])[:5],
            }
        if cs:
            out["candidate_screening"] = cs
    return out


def _round_wp(pt):
    """Round compact summary waypoint coordinates without mutating full artifacts."""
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


def _round_summary_floats(row, keys):
    for k in keys:
        if isinstance(row.get(k), float):
            row[k] = round(row[k], 2)
    return row


def _compact_waypoints(waypoints):
    return {
        "count": len(waypoints),
        "first": _round_wp(waypoints[0]) if waypoints else None,
        "last": _round_wp(waypoints[-1]) if waypoints else None,
    }


def _resolve_transit_dest(node, places):
    """Extract (lon, lat) for a transit node from explicit params, text, or geo_library."""
    params = node.get("params") or {}
    lon_v = params.get("longitude") if params.get("longitude") is not None else params.get("lon")
    lat_v = params.get("latitude") if params.get("latitude") is not None else params.get("lat")
    if isinstance(lon_v, (int, float)) and isinstance(lat_v, (int, float)):
        lon, lat = float(lon_v), float(lat_v)
        if -180.0 <= lon <= 180.0 and -90.0 <= lat <= 90.0:
            return (lon, lat)
    texts = [str(params.get(k) or "") for k in ("description", "target")]
    for text in texts:
        # Handle N/S + E/W tagged coordinates regardless of order (e.g. "N24.95, E121.35" or "25.17°N, 121.64°E")
        m_lat = re.search(r"(?:([NS])\s*(\d{1,2}\.\d+)|(\d{1,2}\.\d+)\s*°?\s*([NS]))", text, re.IGNORECASE)
        m_lon = re.search(r"(?:([EW])\s*(\d{1,3}\.\d+)|(\d{1,3}\.\d+)\s*°?\s*([EW]))", text, re.IGNORECASE)
        if m_lat and m_lon:
            lat_hemi = (m_lat.group(1) or m_lat.group(4)).upper()
            lat_num = float(m_lat.group(2) or m_lat.group(3))
            lon_hemi = (m_lon.group(1) or m_lon.group(4)).upper()
            lon_num = float(m_lon.group(2) or m_lon.group(3))
            lat = -lat_num if lat_hemi == "S" else lat_num
            lon = -lon_num if lon_hemi == "W" else lon_num
            if -180.0 <= lon <= 180.0 and -90.0 <= lat <= 90.0:
                return (lon, lat)
        m = re.search(r"(-?\d{1,3}\.\d+)\s*[,，]\s*(-?\d{1,3}\.\d+)", text)
        if m:
            a, b = float(m.group(1)), float(m.group(2))
            if abs(a) <= 90.0 and 90.0 < abs(b) <= 180.0:
                lon, lat = b, a
            else:
                lon, lat = a, b
            if -180.0 <= lon <= 180.0 and -90.0 <= lat <= 90.0:
                return (lon, lat)
    target = str(params.get("target") or "").strip()
    if target and places:
        def _place_coords(p):
            lon = p.get("region_center_longitude") if p.get("region_center_longitude") is not None else p.get("longitude")
            lat = p.get("region_center_latitude") if p.get("region_center_latitude") is not None else p.get("latitude")
            return (float(lon), float(lat)) if lon is not None and lat is not None else None

        for p in places:
            name = str(p.get("region_name") or "").strip()
            aliases = [a.strip() for a in str(p.get("alias") or "").split(";") if a.strip()]
            if target == name or target in aliases:
                coords = _place_coords(p)
                if coords is not None:
                    return coords
        # Longest substring match when target carries prefix/suffix (e.g. city prefix or "上空/处")
        candidates = []
        for p in places:
            name = str(p.get("region_name") or "").strip()
            aliases = [a.strip() for a in str(p.get("alias") or "").split(";") if a.strip()]
            for label in [name, *aliases]:
                if len(label) >= 4 and label in target:
                    coords = _place_coords(p)
                    if coords is not None:
                        candidates.append((len(label), coords))
        if candidates:
            candidates.sort(key=lambda x: x[0], reverse=True)
            return candidates[0][1]
    return None


def _max_requested_alt(request, graph):
    alts = [float(graph["flight_alt"])] if "flight_alt" in request else []
    for n in graph["nodes"]:
        if n.get("flight_alt") is not None:
            alts.append(float(n["flight_alt"]))
    return max(alts) if alts else None


_ENTRY_SIDE_BEARINGS = {
    "north": 0.0, "northeast": 45.0, "east": 90.0, "southeast": 135.0,
    "south": 180.0, "southwest": 225.0, "west": 270.0, "northwest": 315.0,
}


def _transit_route(start, dest, altitude, entry_side=None, points=None):
    """Build direct transit leg, or a 2-leg approach entering dest from the requested 8-way compass side."""
    if not entry_side:
        return direct_route(start, dest, altitude) if points is None else direct_route(start, dest, altitude, points=points)
    es = normalize_entry_side(entry_side)
    direct = direct_route(start, dest, altitude, points=0)
    d0 = direct["one_way_distance"]
    if d0 <= 5.0:
        return direct_route(start, dest, altitude) if points is None else direct
    approach_m = min(50.0, max(10.0, d0 * 0.2))
    pre_entry = vincenty_direct(dest[0], dest[1], _ENTRY_SIDE_BEARINGS[es], approach_m)
    leg1 = direct_route(start, pre_entry, altitude) if points is None else direct_route(start, pre_entry, altitude, points=points)
    leg2 = direct_route(pre_entry, dest, altitude) if points is None else direct_route(pre_entry, dest, altitude, points=points)
    out = {
        "one_way_distance": leg1["one_way_distance"] + leg2["one_way_distance"],
        "pre_entry": pre_entry,
    }
    if points is None:
        out["go_waypoints"] = leg1["go_waypoints"] + leg2["go_waypoints"][1:]
    return out


def _is_redundant_approach_transit(nids, idx, nodes, bindings, places):
    """True when a transit node merely flies to the center of the immediately following geometry job."""
    if idx + 1 >= len(nids):
        return False
    cur = nodes[nids[idx]]
    nxt = nodes[nids[idx + 1]]
    if cur["action"] != "transit" or nxt["action"] not in GEOMETRY_ACTIONS:
        return False
    cur_es = (cur.get("params") or {}).get("entry_side")
    nxt_es = (nxt.get("job") or {}).get("entry_side")
    if cur_es and cur_es != nxt_es:
        return False
    dest = _resolve_transit_dest(cur, places)
    if dest is None:
        return False
    job = deepcopy(nxt.get("job") or {})
    if list(references(bind(job, bindings))):
        return False
    try:
        if "center_from" in job:
            pos = bind(job.pop("center_from"), bindings)
            if isinstance(pos, dict) and "longitude" in pos and "latitude" in pos:
                job.update(center_lon=pos["longitude"], center_lat=pos["latitude"])
        job.update(job_id=nids[idx + 1], task_type=nxt["action"])
        zone = resolve_jobs({"jobs": [job], "places": places})["jobs"][0]
        center = zone.get("center")
        if isinstance(center, (list, tuple)) and len(center) >= 2:
            return _haversine_m(dest[0], dest[1], float(center[0]), float(center[1])) < 5.0
    except Exception:
        return False
    return False


def _resolve_speed_for_uav(val, rec):
    if val is None:
        return None
    if _is_max_speed_token(val):
        ms = rec.get("max_speed")
        return round(float(ms), 3) if isinstance(ms, (int, float)) and ms > 0 else None
    if is_slow_speed_token(val):
        return slow_speed_for_uav(rec)
    if is_cruise_speed_token(val):
        return cruise_speed_for_uav(rec)
    return round(float(val), 3)


def _uav_origin(record):
    if not isinstance(record, dict):
        return None
    origin = record.get("origin")
    if isinstance(origin, dict) and origin.get("longitude") is not None and origin.get("latitude") is not None:
        return (float(origin["longitude"]), float(origin["latitude"]))
    if record.get("longitude") is not None and record.get("latitude") is not None:
        return (float(record["longitude"]), float(record["latitude"]))
    return None


def _synthesize_scenario_actions(request, graph, variant, plan, geometry_actions, actors, fleet, places, altitude_order):
    """Assemble standardized compact action JSON per UAV for every planned scenario."""
    if variant.get("planning_status") in ("INFEASIBLE", "BLOCKED"):
        return {}
    geom_reports = {
        p["uav_id"]: p["actions"]
        for p in (((geometry_actions or {}).get("_summary") or {}).get("participants") or [])
        if isinstance(p, dict) and "uav_id" in p and "actions" in p
    } if isinstance(geometry_actions, dict) else {}
    active = variant.get("active") or []
    nodes = graph["indexed"]
    bindings = request.get("runtime_bindings", {})
    plan_task_key = (plan or {}).get("task_key")
    if not plan_task_key:
        sig = digest({"nodes": [nodes[n] for n in active], "scenario": variant.get("scenario_id")})[:4]
        plan_task_key = f"TG{datetime.now().strftime('%m%d%H%M%S')}{sig}"

    uav_nodes = {}
    for nid in active:
        for uid in actors.get(nid) or []:
            uav_nodes.setdefault(uid, []).append(nid)

    plan_geom_steps = {}
    for row in (plan or {}).get("assignments", []):
        row_uid = row.get("uav_id")
        if not row_uid:
            continue
        for step in row.get("steps") or []:
            jid = step.get("job_id")
            if jid:
                plan_geom_steps[(row_uid, jid)] = step

    synthesized = {}
    base_alt = float(graph.get("flight_alt", DEFAULT_REF_ALT_M))
    order = list(altitude_order or [])
    for uid, nids in uav_nodes.items():
        if uid not in order:
            order.append(uid)
        flight_alt = round(base_alt + 0.3 * order.index(uid), 3)
        rec = fleet.get(uid) or {}
        speed = _resolve_speed_for_uav(request.get("speed"), rec)
        if speed is None:
            raw_spd = rec.get("planning_speed") or rec.get("cruise_speed")
            speed = round(float(raw_spd), 3) if raw_spd is not None else None

        # Reuse exact geometry_actions if this UAV only has geometry nodes without per-node speed/altitude overrides.
        has_node_override = any(
            nodes[nid].get("speed") is not None
            or nodes[nid].get("work_speed") is not None
            or nodes[nid].get("flight_alt") is not None
            for nid in nids
        )
        if uid in geom_reports and not has_node_override and all(nodes[nid]["action"] in GEOMETRY_ACTIONS for nid in nids):
            synthesized[uid] = {
                "uav_id": uid,
                "flight_alt": flight_alt,
                "speed": speed,
                "nodes": nids,
                "actions": deepcopy(geom_reports[uid]),
                "fc_actions_validated": bool(isinstance(geometry_actions, dict) and geometry_actions.get("validated")),
                "fc_validation_error": None,
                "interface_action_cmds": [],
            }
            continue

        task_id = f"{plan_task_key}-{uid}"
        raw = []
        raw_fc = []
        interface_cmds = []
        fc_validator = _load_fc_script("submit_queue_batch.py")
        supported_fc = set(fc_validator.SUPPORTED_CMDS)
        work_speed = _resolve_speed_for_uav(request.get("work_speed"), rec)

        def add(cmd, params, cmd_speed=None, fc_params=None):
            use_speed = cmd_speed if cmd_speed is not None else speed
            p = deepcopy(params)
            if use_speed is not None and cmd in ("takeoff", "follow_path", "patrol_move", "fuel_explore"):
                p.setdefault("max_vel" if cmd == "fuel_explore" else "speed", use_speed)
            raw.append({"cmd": cmd, "task_id": task_id, "step_id": len(raw) + 1, "params": p})
            if cmd in supported_fc:
                fp = deepcopy(params if fc_params is None else fc_params)
                if use_speed is not None and cmd in ("takeoff", "follow_path", "patrol_move", "fuel_explore"):
                    fp.setdefault("max_vel" if cmd == "fuel_explore" else "speed", use_speed)
                raw_fc.append({"cmd": cmd, "task_id": task_id, "step_id": len(raw_fc) + 1, "params": fp})
            elif cmd not in interface_cmds:
                interface_cmds.append(cmd)

        origin = _uav_origin(rec)
        current_pos = origin
        did_return = False
        did_land = False
        total_range_m = 0.0
        total_time_s = 0.0
        max_point_dist_m = 0.0
        all_legs_resolved = True

        add("arm", {})
        add("takeoff", {"altitude": flight_alt})
        stagger_m = 0.3 * order.index(uid)
        pending_approach_speed = None
        pending_approach_alt = None

        for idx, nid in enumerate(nids):
            node = nodes[nid]
            kind = node["action"]
            params = bind(node.get("params") or {}, bindings)
            node_speed = _resolve_speed_for_uav(node.get("speed"), rec)
            node_work_speed = _resolve_speed_for_uav(node.get("work_speed"), rec)
            node_alt = round(float(node["flight_alt"]) + stagger_m, 3) if node.get("flight_alt") is not None else flight_alt
            leg_speed = node_speed if node_speed is not None else speed
            if kind == "transit":
                if _is_redundant_approach_transit(nids, idx, nodes, bindings, places):
                    if node_speed is not None:
                        pending_approach_speed = node_speed
                    if node.get("flight_alt") is not None:
                        pending_approach_alt = node_alt
                    continue
                pending_approach_speed = None
                pending_approach_alt = None
                did_return = False
                dest = _resolve_transit_dest(node, places)
                if dest is not None and current_pos is not None:
                    leg = _transit_route(current_pos, dest, node_alt, entry_side=params.get("entry_side"))
                    total_range_m += leg["one_way_distance"]
                    if leg_speed:
                        total_time_s += leg["one_way_distance"] / leg_speed
                    if origin is not None:
                        max_point_dist_m = max(max_point_dist_m, direct_route(origin, dest, node_alt, points=0)["one_way_distance"])
                        if leg.get("pre_entry") is not None:
                            max_point_dist_m = max(max_point_dist_m, direct_route(origin, leg["pre_entry"], node_alt, points=0)["one_way_distance"])
                    add("follow_path", {"waypoints": _compact_waypoints(leg["go_waypoints"]), "skip_unreachable": False},
                        cmd_speed=leg_speed,
                        fc_params={"waypoints": leg["go_waypoints"], "skip_unreachable": False})
                    current_pos = dest
                else:
                    all_legs_resolved = False
                    add("follow_path", {"target": params.get("target") or params.get("description") or nid, "skip_unreachable": False}, cmd_speed=leg_speed)
            elif kind in GEOMETRY_ACTIONS:
                did_return = False
                approach_speed = pending_approach_speed if pending_approach_speed is not None else leg_speed
                approach_alt = pending_approach_alt if pending_approach_alt is not None else node_alt
                pending_approach_speed = None
                pending_approach_alt = None
                precomputed = plan_geom_steps.get((uid, nid))
                if precomputed is not None and (precomputed.get("waypoints") or ("box_min" in precomputed and "box_max" in precomputed)):
                    wps = precomputed.get("waypoints") or []
                    if node.get("flight_alt") is not None and wps:
                        wps = [{**wp, "altitude": node_alt} for wp in wps]
                    if wps and current_pos is not None:
                        leg = direct_route(current_pos, lon_lat(wps[0]), approach_alt)
                        total_range_m += leg["one_way_distance"]
                        if approach_speed:
                            total_time_s += leg["one_way_distance"] / approach_speed
                        add("follow_path", {"waypoints": _compact_waypoints(leg["go_waypoints"]), "skip_unreachable": False},
                            cmd_speed=approach_speed,
                            fc_params={"waypoints": leg["go_waypoints"], "skip_unreachable": False})
                    if origin is not None and wps:
                        for pt in (wps[0], wps[-1]):
                            max_point_dist_m = max(
                                max_point_dist_m,
                                direct_route(origin, lon_lat(pt), node_alt, points=0)["one_way_distance"],
                            )
                    w_speed = node_work_speed or node_speed or precomputed.get("work_speed") or work_speed or speed
                    work_len = precomputed.get("estimated_range_m") or 0.0
                    work_dur = precomputed.get("estimated_time_s")
                    if work_dur is None and w_speed:
                        work_dur = work_len / w_speed
                    total_range_m += work_len
                    total_time_s += work_dur or 0.0
                    mode = precomputed.get("path_mode") or job_path_mode(node.get("job") or {}, kind)
                    if kind == "search" and mode == "coverage" and not precomputed.get("use_waypoints") and "box_min" in precomputed and "box_max" in precomputed:
                        timeout_sec = float(precomputed.get("timeout_sec") or (node.get("job") or {}).get("search_timeout") or request.get("search_timeout") or 1200)
                        bmin = list(precomputed["box_min"])
                        bmax = list(precomputed["box_max"])
                        if node.get("flight_alt") is not None and len(bmax) >= 3:
                            bmax[2] = node_alt
                        add("fuel_explore", {"box_min": _round_box(bmin), "box_max": _round_box(bmax), "timeout_sec": timeout_sec}, cmd_speed=w_speed,
                            fc_params={"box_min": bmin, "box_max": bmax, "timeout_sec": timeout_sec})
                        if wps and not precomputed.get("entry_side") and not precomputed.get("partition_kind"):
                            current_pos = lon_lat(wps[0])
                        elif wps:
                            current_pos = lon_lat(wps[-1])
                    else:
                        laps = int(precomputed.get("laps") or 1)
                        wview = _compact_waypoints(wps)
                        for _ in range(laps):
                            add("patrol_move", {"waypoints": wview, "skip_unreachable": False}, cmd_speed=w_speed,
                                fc_params={"waypoints": wps, "skip_unreachable": False})
                        if wps:
                            current_pos = lon_lat(wps[-1])
                    continue
                job = deepcopy(node.get("job") or {})
                has_unbound = bool(list(references(bind(job, bindings))))
                if not has_unbound:
                    if "center_from" in job:
                        pos = bind(job.pop("center_from"), bindings)
                        if isinstance(pos, dict) and "longitude" in pos and "latitude" in pos:
                            job.update(center_lon=pos["longitude"], center_lat=pos["latitude"])
                    job.update(job_id=nid, task_type=kind)
                    try:
                        zone = resolve_jobs({"jobs": [job], "places": places})["jobs"][0]
                        mode = job_path_mode(zone, kind)
                        cand_fov = candidate_fov_deg(rec)
                        lane = search_lane_m(node_alt, cand_fov) if mode == "coverage" else None
                        route = region_route(zone, node_alt, kind, lane)
                        entry = lon_lat(route["waypoints"][0])
                        if current_pos is not None:
                            leg = direct_route(current_pos, entry, approach_alt)
                            total_range_m += leg["one_way_distance"]
                            if approach_speed:
                                total_time_s += leg["one_way_distance"] / approach_speed
                            add("follow_path", {"waypoints": _compact_waypoints(leg["go_waypoints"]), "skip_unreachable": False},
                                cmd_speed=approach_speed,
                                fc_params={"waypoints": leg["go_waypoints"], "skip_unreachable": False})
                        w_speed = node_work_speed or node_speed or work_speed or speed
                        laps = int(zone.get("laps") or 1)
                        if mode == "coverage":
                            work_len = job_search_work_m({**zone, "laps": laps}, lane or 2.0)
                        else:
                            work_len = route["path_length"] * laps
                        total_range_m += work_len
                        if w_speed:
                            total_time_s += work_len / w_speed
                        if kind == "search" and mode == "coverage":
                            bmin, bmax = search_box(zone, node_alt)
                            timeout_sec = float(job.get("search_timeout") or request.get("search_timeout") or 1200)
                            add("fuel_explore", {"box_min": _round_box(bmin), "box_max": _round_box(bmax), "timeout_sec": timeout_sec}, cmd_speed=w_speed,
                                fc_params={"box_min": bmin, "box_max": bmax, "timeout_sec": timeout_sec})
                            current_pos = tuple(zone["center"]) if not zone.get("entry_side") else lon_lat(route["waypoints"][-1])
                        else:
                            wview = _compact_waypoints(route["waypoints"])
                            for _ in range(laps):
                                add("patrol_move", {"waypoints": wview, "skip_unreachable": False}, cmd_speed=w_speed,
                                    fc_params={"waypoints": route["waypoints"], "skip_unreachable": False})
                            current_pos = lon_lat(route["waypoints"][-1])
                    except Exception:
                        all_legs_resolved = False
                        w_speed = node_work_speed or node_speed or work_speed or speed
                        add("fuel_explore" if kind == "search" else "patrol_move", {"job_id": nid, "job": job}, cmd_speed=w_speed)
                else:
                    all_legs_resolved = False
                    w_speed = node_work_speed or node_speed or work_speed or speed
                    add("fuel_explore" if kind == "search" else "patrol_move", {"job_id": nid, "job": job}, cmd_speed=w_speed)
            elif kind in ("hover", "wait"):
                pending_approach_speed = None
                pending_approach_alt = None
                # 与 submit_queue_batch 校验契约保持一致：hover.params 在 fc 校验中必须为空对象
                if node.get("flight_alt") is not None:
                    add("hover", {"altitude": node_alt}, fc_params={})
                else:
                    add("hover", {})
            elif kind == "return":
                pending_approach_speed = None
                pending_approach_alt = None
                if current_pos is not None and origin is not None and current_pos != origin:
                    leg = direct_route(current_pos, origin, node_alt)
                    total_range_m += leg["one_way_distance"]
                    if leg_speed:
                        total_time_s += leg["one_way_distance"] / leg_speed
                    add("follow_path", {"waypoints": _compact_waypoints(leg["go_waypoints"]), "skip_unreachable": False},
                        cmd_speed=leg_speed,
                        fc_params={"waypoints": leg["go_waypoints"], "skip_unreachable": False})
                    current_pos = origin
                did_return = True
            elif kind == "land":
                pending_approach_speed = None
                pending_approach_alt = None
                add("land", {})
                did_land = True
            else:
                pending_approach_speed = None
                pending_approach_alt = None
                out_params = deepcopy(params)
                if kind in ("track", "observe", "scan"):
                    eff_speed = node_work_speed if node_work_speed is not None else node_speed
                    if eff_speed is not None:
                        out_params.setdefault("speed", eff_speed)
                    if node.get("flight_alt") is not None:
                        out_params.setdefault("altitude", node_alt)
                add(kind, out_params)

        # 未指定时默认返航；显式 return_to_home:false，或未显式指定 return_to_home 且末节点本身为 hover/wait 时，原地悬停不返航
        last_action = nodes[nids[-1]]["action"] if nids else None
        if "return_to_home" in request:
            return_to_home = request["return_to_home"]
        else:
            return_to_home = last_action not in ("hover", "wait")
        if did_return and not did_land:
            add("land", {})
        elif not did_land and not did_return:
            if return_to_home:
                if current_pos is not None and origin is not None and current_pos != origin:
                    leg = direct_route(current_pos, origin, flight_alt)
                    total_range_m += leg["one_way_distance"]
                    if speed:
                        total_time_s += leg["one_way_distance"] / speed
                    add("follow_path", {"waypoints": _compact_waypoints(leg["go_waypoints"]), "skip_unreachable": False},
                        fc_params={"waypoints": leg["go_waypoints"], "skip_unreachable": False})
                add("land", {})
            else:
                # 显式要求盘旋/悬停/待命：不返航、只算单程，任务结束后原地悬停
                if not raw or raw[-1]["cmd"] != "hover":
                    add("hover", {})

        fc_actions_validated = None
        fc_validation_error = None
        if all_legs_resolved and origin is not None and raw_fc:
            try:
                fc_validator.validate_batch(
                    raw_fc,
                    origin_lat=origin[1],
                    origin_lon=origin[0],
                    max_distance_m=fc_validator.DEFAULT_MAX_DISTANCE_M,
                )
                fc_actions_validated = True
            except fc_validator.ValidationError as exc:
                fc_actions_validated = False
                fc_validation_error = str(exc)

        battery_level = rec.get("battery_level")
        flight_remain = rec.get("flight_remain")
        range_budget = rec.get("range_budget")
        time_budget = rec.get("time_budget")
        est_battery_after = None
        if (all_legs_resolved and total_range_m > 0
                and isinstance(battery_level, (int, float))
                and isinstance(flight_remain, (int, float)) and flight_remain > 0):
            est_battery_after = round(battery_level * (1.0 - total_range_m / flight_remain), 6)

        synthesized[uid] = {
            "uav_id": uid,
            "flight_alt": flight_alt,
            "speed": speed,
            "work_speed": work_speed,
            "nodes": nids,
            "battery_level": battery_level,
            "range_budget_m": range_budget,
            "time_budget_s": time_budget,
            "estimated_range_m": round(total_range_m, 3) if total_range_m > 0 else None,
            "estimated_time_s": round(total_time_s, 3) if total_time_s > 0 else None,
            "estimated_battery_after": est_battery_after,
            "max_point_dist_m": round(max_point_dist_m, 3) if max_point_dist_m > 0 else None,
            "all_legs_resolved": all_legs_resolved,
            "return_to_home": bool(did_return or return_to_home),
            "fc_actions_validated": fc_actions_validated,
            "fc_validation_error": fc_validation_error,
            "interface_action_cmds": interface_cmds,
            "actions": raw,
        }
    return synthesized


def _scenario_summary(variant):
    plan = variant.get("geometry_plan") or {}
    actions = variant.get("geometry_actions")
    synthesized = variant.get("synthesized_actions") or {}
    budgets = {b["uav_id"]: b for b in variant.get("aircraft_budgets") or [] if isinstance(b, dict) and "uav_id" in b}
    action_reports = {
        p["uav_id"]: p["actions"]
        for p in ((actions.get("_summary") or {}).get("participants") or [])
        if isinstance(p, dict) and "uav_id" in p and "actions" in p
    } if isinstance(actions, dict) else {}
    for uid, info in synthesized.items():
        action_reports[uid] = info["actions"]
    job_centers = {j["job_id"]: j.get("center") for j in plan.get("jobs") or [] if isinstance(j, dict) and "job_id" in j}
    assignments = []
    seen_uavs = set()
    for row in plan.get("assignments") or []:
        uid = row["uav_id"]
        seen_uavs.add(uid)
        b = budgets.get(uid, {})
        origin = row.get("origin") or {}
        dists = {}
        if "longitude" in origin and "latitude" in origin:
            for jid in row.get("jobs") or []:
                c = job_centers.get(jid)
                if isinstance(c, (list, tuple)) and len(c) >= 2:
                    dists[jid] = round(_haversine_m(origin["longitude"], origin["latitude"], c[0], c[1]), 1)
        item = {
            "uav_id": uid,
            "flight_alt": row.get("flight_alt"),
            "speed": row.get("speed"),
            "jobs": row.get("jobs"),
            "battery_level": row.get("battery_level"),
            "range_budget_m": row.get("range_budget"),
            "time_budget_s": row.get("time_budget"),
            "estimated_range_m": row.get("estimated_range_m"),
            "estimated_battery_after": row.get("estimated_battery_after"),
            "reserved_airborne_time_s": b.get("reserved_airborne_time_s"),
            "within_time_budget": b.get("within_time_budget"),
        }
        if dists:
            item["takeoff_to_jobs_m"] = dists
        if uid in synthesized and synthesized[uid].get("estimated_range_m") is not None and synthesized[uid].get("all_legs_resolved"):
            # When a branch adds explicit return/report/hover on top of geometry_plan, keep range/battery synced with this branch's actual actions.
            item["estimated_range_m"] = synthesized[uid]["estimated_range_m"]
            if synthesized[uid].get("estimated_battery_after") is not None:
                item["estimated_battery_after"] = synthesized[uid]["estimated_battery_after"]
        if uid in action_reports and variant.get("planning_status") not in ("INFEASIBLE", "BLOCKED"):
            item["actions"] = action_reports[uid]
        _round_summary_floats(item, ("time_budget_s", "estimated_battery_after", "reserved_airborne_time_s", "estimated_time_s"))
        assignments.append(item)
    for uid, info in synthesized.items():
        if uid in seen_uavs:
            continue
        b = budgets.get(uid, {})
        item = {
            "uav_id": uid,
            "flight_alt": info.get("flight_alt"),
            "speed": info.get("speed"),
            "jobs": info.get("nodes"),
            "battery_level": info.get("battery_level"),
            "range_budget_m": info.get("range_budget_m"),
            "time_budget_s": b.get("time_budget_s") if b.get("time_budget_s") is not None else info.get("time_budget_s"),
            "return_to_home": info.get("return_to_home"),
            "actions": info["actions"],
        }
        if info.get("estimated_range_m") is not None:
            item["estimated_range_m"] = info["estimated_range_m"]
        if info.get("estimated_time_s") is not None:
            item["estimated_time_s"] = info["estimated_time_s"]
        if info.get("estimated_battery_after") is not None:
            item["estimated_battery_after"] = info["estimated_battery_after"]
        _round_summary_floats(item, ("time_budget_s", "estimated_battery_after", "reserved_airborne_time_s", "estimated_time_s"))
        assignments.append(item)
    fc_vals = [
        info.get("fc_actions_validated")
        for info in synthesized.values()
        if info.get("fc_actions_validated") is not None
    ]
    if isinstance(actions, dict):
        actions_val = bool(actions.get("validated")) and all(fc_vals) if fc_vals else actions.get("validated")
    else:
        actions_val = all(fc_vals) if fc_vals else None
    iface_cmds = sorted({c for info in synthesized.values() for c in (info.get("interface_action_cmds") or [])})
    summary_row = {
        "scenario_id": variant.get("scenario_id"),
        "events": variant.get("events"),
        "planning_status": variant.get("planning_status"),
        "task_key": plan.get("task_key"),
        "reserved_makespan_s": variant.get("reserved_makespan_s"),
        "within_deadline": variant.get("within_deadline"),
        "actions_validated": actions_val,
        "assignments": assignments,
        "violations": [_compact_issue(v) for v in variant.get("violations") or []],
        "pending": [_compact_issue(p) for p in variant.get("pending") or []],
    }
    if iface_cmds:
        summary_row["interface_action_cmds"] = iface_cmds
    return summary_row


def _sig_value(field, val):
    if field != "assignments":
        return val
    cleaned = []
    for row in val:
        r = dict(row)
        if isinstance(r.get("actions"), list):
            r["actions"] = [{k: v for k, v in a.items() if k != "task_id"} for a in r["actions"]]
        cleaned.append(r)
    return cleaned


def _compact_scenarios(variants):
    """Compact multi-branch summaries to stay under tool-result size limits."""
    items = [_scenario_summary(v) for v in variants]
    if len(items) <= 1:
        return items
    # Always deduplicate large assignments/actions across >=2 branches (e.g. not_found == timeout);
    # keep small-graph pending/violations direct for <=3 branches to preserve concise branch clarity.
    fields = ("assignments",) if len(items) <= 3 else ("assignments", "violations", "pending")
    seen = {field: {} for field in fields}
    for item in items:
        for field in fields:
            val = item.get(field)
            if not val:
                continue
            sig = json.dumps(_sig_value(field, val), ensure_ascii=False, sort_keys=True)
            if sig in seen[field]:
                item[f"same_{field}_as"] = seen[field][sig]
                item.pop(field, None)
            else:
                seen[field][sig] = item["scenario_id"]
    return items


def _assemble(plan):
    # Reuse the existing dry-run validator, without teaching flight control any
    # new commands or publishing interface/conditional nodes as a flat queue.
    module = _load_fc_script("assemble_plan.py")
    return module.compute({"plan": plan})


def _routes(request, graph, active, locked_owners=None, altitude_order=None, places_cache=None):
    """Plan all known, connected jobs jointly; preserve uncertain continuations."""
    jobs, pending, blocked, terminal_actors, moved_actors = [], [], set(), set(), set()
    nodes = graph["indexed"]
    bindings = request.get("runtime_bindings", {})
    for nid in active:
        node = nodes[nid]
        bound = bind(node, bindings)
        uncertain_parent = any(e["from"] in blocked for e in graph["incoming"][nid])
        unbound = bool(list(references(bound)))
        # A moving target or intervening landing can change the next leg's origin.
        # Returning to home brings the aircraft back to its known registered origin.
        changes_origin = node["action"] in {"track", "transit"}
        if node["action"] == "land":
            terminal_actors.add(node.get("uav_id"))
        affected = terminal_actors | moved_actors
        if node["action"] in GEOMETRY_ACTIONS and (None in affected or node.get("uav_id") in affected
                                                   or (node.get("uav_id") is None and affected)):
            uncertain_parent = True
        if unbound or uncertain_parent:
            if node["action"] in FLIGHT_ACTIONS or uncertain_parent:
                blocked.add(nid)
                moved_actors.add(node.get("uav_id"))
            pending.append(_issue("RUNTIME_GEOMETRY", "需要触发结果或前序实际位置后继续计算", nid))
            continue
        if node["action"] in GEOMETRY_ACTIONS:
            job = deepcopy(node["job"])
            if "center_from" in job:
                position = bind(job.pop("center_from"), bindings)
                if set(position) != {"longitude", "latitude"}:
                    raise AtomicError("INVALID_ARGUMENT", "center_from须引用目标经纬度", node_id=nid)
                if "center_lon" in job or "center_lat" in job or "place" in job:
                    raise AtomicError("INVALID_ARGUMENT", "center_from不能与其他位置同时指定", node_id=nid)
                job.update(center_lon=position["longitude"], center_lat=position["latitude"])
            job.update(job_id=nid, task_type=node["action"])
            if node.get("uav_id"):
                job["uav_id"] = node["uav_id"]
            jobs.append(job)
        if changes_origin:
            known_transit = (node["action"] == "transit"
                             and _resolve_transit_dest(node, places_cache or []) is not None)
            if not known_transit:
                blocked.add(nid)
                pending.append(_issue("RUNTIME_TRAJECTORY", "保留该飞行步骤，实际路径确定后补算航程", nid))
                moved_actors.add(node.get("uav_id"))
    if not jobs:
        req_drones = request.get("constraints", {}).get("required_drones")
        if req_drones is not None:
            resolved_uavs = {nodes[nid].get("uav_id") for nid in active if nodes[nid].get("uav_id")}
            if not resolved_uavs or len(resolved_uavs) != req_drones or blocked:
                pending.append(_issue("DEFERRED_FLEET_COUNT", "完整出动数量约束已保留，尚无可联合分配的已知区域作业"))
        return None, None, None, pending
    candidate_args = {k: request[k] for k in ("flight_alt", "uav_ids", "exclude_uavs", "payload") if k in request}
    max_alt = _max_requested_alt(request, graph)
    if max_alt is not None:
        candidate_args["flight_alt"] = max_alt
    eff_payload = _effective_payload(request, graph)
    if eff_payload:
        candidate_args["payload"] = eff_payload
    prepared = prepare_candidates(candidate_args)
    places = places_cache if places_cache is not None else (query({"entity": "places"})["places"] if any("place" in j for j in jobs) else [])
    resolved = resolve_jobs({"jobs": jobs, "places": places})
    parameters = {k: request[k] for k in ("flight_alt", "speed", "work_speed", "return_to_home") if k in request}
    estimate = costs(dict(parameters, ordered=True, candidates=prepared["candidates"], jobs=resolved["jobs"]))
    supplied = deepcopy(request.get("constraints", {}))
    require(supplied, "constraints", dict)
    known = {j["job_id"] for j in jobs}
    if "required_drones" in supplied and any(graph["indexed"][nid]["action"] in GEOMETRY_ACTIONS
                                            and nid not in known for nid in active):
        supplied.pop("required_drones")
        pending.append(_issue("DEFERRED_FLEET_COUNT", "完整出动数量约束已保留，待动态作业补齐后联合核验"))
    for key in ("fixed_assignments", "allowed_assignments"):
        if key in supplied:
            require(supplied[key], key, dict)
            supplied[key] = {j: value for j, value in supplied[key].items() if j in known}
    if "single_owner_jobs" in supplied:
        require(supplied["single_owner_jobs"], "single_owner_jobs", list)
        supplied["single_owner_jobs"] = [j for j in supplied["single_owner_jobs"] if j in known]
    constraints = constraints_for(estimate["constraints"], supplied)
    locks = {nid: owners for nid, owners in (locked_owners or {}).items() if nid in known}
    for nid, owners in locks.items():
        if len(owners) == 1:
            fixed = constraints.setdefault("fixed_assignments", {})
            if nid in fixed and fixed[nid] != owners[0]:
                raise AtomicError("INVALID_ARGUMENT", "公共步骤机号与明确归属冲突", node_id=nid)
            fixed[nid] = owners[0]
        else:
            allowed = constraints.setdefault("allowed_assignments", {})
            allowed[nid] = sorted(set(allowed.get(nid, owners)) & set(owners))
    args = {k: estimate[k] for k in ("candidates", "jobs", "costs")}
    args["constraints"] = constraints
    if "solver_options" in request:
        args["solver_options"] = request["solver_options"]
    try:
        allocation = allocate(args)
    except AtomicError as exc:
        if locks and exc.code == "NO_FEASIBLE_ALLOCATION":
            raise AtomicError("PREFIX_ALLOCATION_UNCONFIRMED", "固定公共步骤的机号后，本分支尚未找到联合方案；不能据此判定所有分配均无解",
                              cause=_failure(exc)) from exc
        raise
    for nid, owners in allocation["owners"].items():
        if nid in locks and set(owners) != set(locks[nid]):
            pending.append(_issue("SHARED_PREFIX_ALLOCATION", "分支间公共步骤的共担机组不同，尚需联合分配；不能按不同机组执行同一公共步骤", nid))
    order = altitude_order if altitude_order is not None else []
    for uid in sorted(row["uav_id"] for row in allocation["assignments"]):
        if uid not in order:
            order.append(uid)
    plan = build({"cost_estimate": estimate, "allocation": allocation,
                  "search_timeout": request.get("search_timeout", 1200), "step_metrics": True,
                  "altitude_order": order})
    if locked_owners is not None:
        for nid, owners in allocation["owners"].items():
            locked_owners.setdefault(nid, list(owners))
    try:
        actions = _assemble(plan)
    except AtomicError as exc:
        # Keep successful route/allocation evidence when the old action
        # validator rejects the preview (for example its 10 km limit).
        actions = {"status": exc.code, "validated": False, "submitted": False,
                   "message": str(exc), "details": exc.details}
    return plan, actions, estimate, pending


def _actors(graph, active, plan, request=None):
    actors = {nid: ([graph["indexed"][nid]["uav_id"]] if graph["indexed"][nid].get("uav_id") else [])
              for nid in active}
    for row in (plan or {}).get("assignments", []):
        for nid in row["jobs"]:
            if row["uav_id"] not in actors[nid]:
                actors[nid].append(row["uav_id"])
    # Infer interface executor only when unique. An unresolved cross-UAV
    # executor must never silently inherit an arbitrary aircraft.
    allowed_map = (request or {}).get("constraints", {}).get("allowed_assignments") or {}
    for nid in active:
        if actors[nid]:
            continue
        parents = {uid for e in graph["incoming"][nid] for uid in actors.get(e["from"], [])}
        if len(parents) == 1:
            uid = next(iter(parents))
            if nid not in allowed_map or uid in allowed_map[nid]:
                actors[nid] = [uid]
    # Backward propagation for upstream unassigned interface nodes (e.g. transit -> hover/report -> search
    # under uav_filter where the solver only assigns the geometry node).
    outgoing = {nid: [] for nid in active}
    for e in graph["edges"]:
        if e["from"] in outgoing and e["to"] in outgoing:
            outgoing[e["from"]].append(e["to"])
    for nid in reversed(active):
        if actors[nid]:
            continue
        children = {uid for child in outgoing[nid] for uid in actors.get(child, [])}
        if len(children) == 1:
            uid = next(iter(children))
            if nid not in allowed_map or uid in allowed_map[nid]:
                actors[nid] = [uid]
    # Single-aircraft mission propagation (e.g. transit -> report -> patrol with required_drones=1):
    # if the entire active scenario has exactly one resolved aircraft and no competing executors,
    # bind upstream/unassigned interface steps to that same aircraft.
    req = request or {}
    single_uav_pool = sorted({uid for uids in actors.values() for uid in uids})
    req_drones = (req.get("constraints") or {}).get("required_drones")
    if len(single_uav_pool) == 1 and (req_drones == 1 or len(req.get("uav_ids") or []) == 1):
        only_uav = single_uav_pool[0]
        for nid in active:
            if not actors[nid]:
                actors[nid] = [only_uav]
    return actors


def _is_discoverer_node(graph, nid, actors):
    node = graph["indexed"][nid]
    if node.get("actor_mode") == "discoverer":
        return True
    if node.get("uav_id") or actors.get(nid):
        return False
    if node["action"] not in {"report", "track", "hover", "observe"}:
        return False
    return any(
        e["on"] == "found" and len(actors.get(e["from"], [])) >= 2
        for e in graph["incoming"][nid]
    )


def _timing(request, graph, variant, plan, fleet, pending, places_cache=None):
    active, nodes = variant["active"], graph["indexed"]
    actors = _actors(graph, active, plan, request)
    metrics, rows, tail, climb, descent = {}, {}, {}, {}, {}
    transit_pos, transit_range_acc, transit_time_acc, transit_all_known, transit_max_dist = {}, {}, {}, {}, {}
    for row in (plan or {}).get("assignments", []):
        uid = row["uav_id"]
        rows[uid] = row
        transit = 0.0
        for step in row["steps"]:
            if step["type"] == "transit":
                transit = step["estimated_time_s"]
                if step["to"] == "home":
                    tail[uid] = transit
            elif "estimated_time_s" in step and "job_id" in step:
                duration = step["estimated_time_s"]
                # Reserve the full search timeout only for open-ended autonomous fuel_explore;
                # deterministic waypoint searches (boundary / circle_strip / circle_sector) finish on schedule.
                if step["type"] == "search" and not (step.get("path_mode") == "boundary" or step.get("use_waypoints")):
                    duration = max(duration, step["timeout_sec"])
                metrics[(step["job_id"], uid)] = transit + duration
        for target, field in ((climb, "max_up_speed"), (descent, "max_down_speed")):
            speed = fleet[uid].get(field)
            if type(speed) in (int, float) and speed > 0:
                target[uid] = row["flight_alt"] / speed
            else:
                target[uid] = None
                pending.append(_issue("MISSING_VERTICAL_SPEED", f"{uid}缺少有效{field}，不能算完整起降时间"))
    clock, resource, first_flight, last_flight, uav_node_end, timeline = {}, {}, {}, {}, {}, []
    has_takeoff, resource_edges, violations = set(), [], []
    base_alt = float(graph.get("flight_alt", DEFAULT_REF_ALT_M))
    for nid in active:
        node, kind = nodes[nid], nodes[nid]["action"]
        edges = [e for e in graph["incoming"][nid] if e["from"] in active and
                 (e["on"] == "completed" or variant["events"].get(e["from"]) == e["on"])]
        times = [clock[e["from"]] for e in edges]
        if not times:
            ready = 0.0
        elif node["join"] == "any":
            # Unknown event time can precede a known one; avoid presenting a
            # known clock as the chosen winner of an unresolved race.
            ready = None if None in times else min(times)
        else:
            ready = None if None in times else max(times)
        durations, starts, finishes = [], [], []
        who = actors[nid]
        is_discoverer = _is_discoverer_node(graph, nid, actors)
        if not who and is_discoverer:
            pending.append(_issue("RUNTIME_DISCOVERER", "该步骤由最先发现目标的执行机在运行期触发", nid))
        elif not who and kind != "report":
            pending.append(_issue("NEEDS_EXECUTOR", "该步骤的执行机尚未唯一确定", nid))
        for uid in who or [None]:
            duration = node["params"].get("duration_s")
            if kind in GEOMETRY_ACTIONS:
                duration = metrics.get((nid, uid))
            elif kind == "transit" and uid:
                uid_nids = [n for n in active if uid in actors[n]]
                if nid in uid_nids and _is_redundant_approach_transit(uid_nids, uid_nids.index(nid), nodes, request.get("runtime_bindings", {}), places_cache or []):
                    duration = 0.0
                else:
                    dest = _resolve_transit_dest(node, places_cache or [])
                    rec = fleet.get(uid) or {}
                    origin = _uav_origin(rec)
                    prev_pos = transit_pos.get(uid, origin)
                    u_speed = _resolve_speed_for_uav(node.get("speed"), rec) or _resolve_speed_for_uav(request.get("speed"), rec) or rec.get("planning_speed") or rec.get("cruise_speed")
                    if dest is not None and prev_pos is not None and u_speed:
                        t_leg = _transit_route(prev_pos, dest, base_alt, entry_side=node["params"].get("entry_side"), points=0)
                        leg_m = t_leg["one_way_distance"]
                        duration = leg_m / float(u_speed)
                        transit_pos[uid] = dest
                        if uid not in rows:
                            transit_range_acc[uid] = transit_range_acc.get(uid, 0.0) + leg_m
                            transit_time_acc[uid] = transit_time_acc.get(uid, 0.0) + duration
                            if origin is not None:
                                d0 = direct_route(origin, dest, base_alt, points=0)["one_way_distance"]
                                transit_max_dist[uid] = max(transit_max_dist.get(uid, 0.0), d0)
                                if t_leg.get("pre_entry") is not None:
                                    d1 = direct_route(origin, t_leg["pre_entry"], base_alt, points=0)["one_way_distance"]
                                    transit_max_dist[uid] = max(transit_max_dist.get(uid, 0.0), d1)
                            transit_all_known.setdefault(uid, True)
                    else:
                        if uid not in rows:
                            transit_all_known[uid] = False
                        pending.append(_issue("NEEDS_DURATION", "该步骤需要持续时间或实际路径耗时", nid))
            elif kind == "return":
                if uid in tail:
                    duration = tail.get(uid)
                elif uid and uid not in rows and transit_all_known.get(uid):
                    rec = fleet.get(uid) or {}
                    origin = _uav_origin(rec)
                    prev_pos = transit_pos.get(uid)
                    u_speed = _resolve_speed_for_uav(node.get("speed"), rec) or _resolve_speed_for_uav(request.get("speed"), rec) or rec.get("planning_speed") or rec.get("cruise_speed")
                    if origin is not None and prev_pos is not None and u_speed:
                        leg_m = direct_route(prev_pos, origin, base_alt, points=0)["one_way_distance"]
                        duration = leg_m / float(u_speed)
                        transit_pos[uid] = origin
                        transit_range_acc[uid] = transit_range_acc.get(uid, 0.0) + leg_m
                        transit_time_acc[uid] = transit_time_acc.get(uid, 0.0) + duration
            elif kind == "land":
                duration = descent.get(uid)
                if duration is None and uid and uid not in rows:
                    ds = (fleet.get(uid) or {}).get("max_down_speed")
                    if isinstance(ds, (int, float)) and ds > 0:
                        duration = base_alt / float(ds)
            elif kind in ("hover", "wait") and duration is None:
                # Terminal standby hover after transit does not block computing arrival range/battery.
                has_downstream = any(e["from"] == nid and e["to"] in active for e in graph["edges"])
                if has_downstream:
                    pending.append(_issue("NEEDS_DURATION", "该步骤需要持续时间或实际路径耗时", nid))
                else:
                    duration = 0.0
            elif duration is None and node["params"].get("stop_condition"):
                stop_cond = node["params"]["stop_condition"]
                pending.append(_issue("RUNTIME_STOP_CONDITION", f"该步骤按条件终止（{stop_cond}），实际持续时长取决于目标动态", nid))
            elif duration is None and kind in {"track", "observe", "scan", "transit"}:
                if uid and uid not in rows:
                    transit_all_known[uid] = False
                pending.append(_issue("NEEDS_DURATION", "该步骤需要持续时间或实际路径耗时", nid))
            elif duration is None:
                duration = 0.0  # Control-interface latency is not calibrated.
            if duration is None and not node["params"].get("stop_condition"):
                pending.append(_issue("RUNTIME_TIMING", "该步骤的完整耗时尚待计算", nid))
            start = ready
            if uid and kind in FLIGHT_ACTIONS:
                if uid in resource:
                    last, available = resource[uid]
                    resource_edges.append({"from": last, "to": nid, "uav_id": uid})
                    start = None if start is None or available is None else max(start, available)
                if kind in GEOMETRY_ACTIONS and uid not in has_takeoff:
                    first_flight[uid] = start
                    duration = None if duration is None or climb.get(uid) is None else duration + climb[uid]
                    has_takeoff.add(uid)
                end = None if start is None or duration is None else start + duration
                resource[uid] = (nid, end)
                last_flight[uid] = end
            else:
                end = None if start is None or duration is None else start + duration
            if uid:
                uav_node_end[(uid, nid)] = end
            starts.append(start)
            finishes.append(end)
            durations.append(duration)
        clock[nid] = None if None in finishes else max(finishes)
        timeline.append({"node_id": nid, "action": kind, "uav_ids": who,
                         "start_s": None if None in starts else min(starts), "finish_s": clock[nid],
                         "duration_s": None if None in durations else max(durations),
                         "depends_on": edges, "params": bind(node["params"], request.get("runtime_bindings", {}))})
    budgets, finish_times = [], list(clock.values())
    for uid, row in rows.items():
        actor_nodes = [nid for nid in active if uid in actors[nid]]
        ends = [uav_node_end.get((uid, nid), clock[nid]) for nid in actor_nodes]
        final = None if None in ends else max(ends)
        flight_actor_nodes = [nid for nid in actor_nodes if nodes[nid]["action"] in FLIGHT_ACTIONS]
        explicit_return = bool(flight_actor_nodes and nodes[flight_actor_nodes[-1]]["action"] == "return")
        explicit_land = bool(flight_actor_nodes and nodes[flight_actor_nodes[-1]]["action"] == "land")
        ends_hover = (
            request.get("return_to_home") is False
            or ("return_to_home" not in request and bool(flight_actor_nodes and nodes[flight_actor_nodes[-1]]["action"] in ("hover", "wait")))
        )
        extras = 0 if (explicit_return or ends_hover) else tail.get(uid, 0)
        down = 0 if (explicit_land or ends_hover) else descent.get(uid)
        final = None if final is None or down is None else final + extras + down
        start = first_flight.get(uid)
        duration = None if final is None or start is None else final - start
        within = None if duration is None else duration <= row["time_budget"] + 1e-6
        mandatory_duration = sum(nodes[nid]["params"].get("duration_s", 0) for nid in actor_nodes
                                 if nodes[nid]["action"] in FLIGHT_ACTIONS - GEOMETRY_ACTIONS)
        if within is False:
            if mandatory_duration > row["time_budget"] + 1e-6:
                violations.append(_issue("TIME_BUDGET", f"{uid}仅明确要求的持续时间已超过预留后预算"))
            else:
                # Exceeding a reserved search upper bound does not prove the
                # aircraft cannot finish sooner. Preserve that distinction.
                pending.append(_issue("TIME_RESERVATION", f"{uid}按搜索时限、起降及等待预留的时间超预算，尚不能确认整任务时长；可另算缩短搜索时限的备选"))
        budgets.append({"uav_id": uid, "flight_alt": row["flight_alt"],
                        "horizontal_range_m": row["estimated_range_m"], "range_budget_m": row["range_budget"],
                        "reserved_airborne_time_s": duration, "time_budget_s": row["time_budget"],
                        "within_time_budget": within, "whole_mission_energy_complete": False})
        finish_times.append(final)
    # Interface-only actors still consume endurance. For known-coordinate transit-only
    # missions, compute full horizontal range, battery and budget verification directly.
    other_airborne = {uid for nid in active if nodes[nid]["action"] in FLIGHT_ACTIONS
                      for uid in actors[nid]} - set(rows)
    for uid in sorted(other_airborne):
        actor_nodes = [nid for nid in active if uid in actors[nid] and nodes[nid]["action"] in FLIGHT_ACTIONS]
        rec = fleet.get(uid) or {}
        budget = rec.get("time_budget")
        range_budget = rec.get("range_budget")
        max_radius = rec.get("max_flight_radius")
        if transit_all_known.get(uid) and all(nodes[nid]["action"] in {"transit", "hover", "wait", "return", "land"} for nid in actor_nodes):
            last_action = nodes[actor_nodes[-1]]["action"]
            rth = request["return_to_home"] if "return_to_home" in request else (last_action not in ("hover", "wait"))
            did_ret = any(nodes[nid]["action"] == "return" for nid in actor_nodes)
            total_m = transit_range_acc.get(uid, 0.0)
            total_s = transit_time_acc.get(uid, 0.0) + sum(nodes[nid]["params"].get("duration_s", 0) for nid in actor_nodes)
            origin = _uav_origin(rec)
            cur_pos = transit_pos.get(uid)
            u_speed = _resolve_speed_for_uav(request.get("speed"), rec) or rec.get("planning_speed") or rec.get("cruise_speed")
            if rth and not did_ret and origin is not None and cur_pos is not None and cur_pos != origin and u_speed:
                back_m = direct_route(cur_pos, origin, base_alt, points=0)["one_way_distance"]
                total_m += back_m
                total_s += back_m / float(u_speed)
            if isinstance(range_budget, (int, float)) and total_m > range_budget + 1e-6:
                violations.append(_issue("RANGE_BUDGET", f"{uid}预计水平航程{total_m:.1f}米超过可用航程预算{range_budget:.1f}米"))
            if isinstance(budget, (int, float)) and total_s > budget + 1e-6:
                violations.append(_issue("TIME_BUDGET", f"{uid}预计飞行时间{total_s:.1f}秒超过可用时间预算{budget:.1f}秒"))
            if isinstance(max_radius, (int, float)) and transit_max_dist.get(uid, 0.0) > max_radius + 1e-6:
                violations.append(_issue("FLIGHT_RADIUS", f"{uid}目标点距起飞点{transit_max_dist[uid]:.1f}米超过最大飞行半径{max_radius:g}米"))
            within = None if budget is None else total_s <= budget + 1e-6
            budgets.append({"uav_id": uid, "flight_alt": base_alt,
                            "horizontal_range_m": round(total_m, 3), "range_budget_m": range_budget,
                            "reserved_airborne_time_s": round(total_s, 3), "time_budget_s": budget,
                            "within_time_budget": within, "whole_mission_energy_complete": False})
        else:
            duration_lower_bound = sum(nodes[nid]["params"].get("duration_s", 0) for nid in actor_nodes)
            within = False if budget is not None and duration_lower_bound > budget + 1e-6 else None
            if within is False:
                violations.append(_issue("TIME_BUDGET", f"{uid}仅明确要求的持续时间已超过预留后预算"))
            pending.append(_issue("RUNTIME_GEOMETRY", f"{uid}的完整往返路径和起降时间尚待计算"))
            budgets.append({"uav_id": uid, "known_duration_lower_bound_s": duration_lower_bound,
                            "time_budget_s": budget, "within_time_budget": within,
                            "horizontal_range_m": None, "whole_mission_energy_complete": False})
    mission_time = None if None in finish_times else max(finish_times, default=0)
    deadline = request.get("max_duration_s")
    deadline_ok = None if deadline is None or mission_time is None else mission_time <= deadline + 1e-6
    if deadline_ok is False:
        mandatory_lower = max([0] + [(climb.get(uid) or 0) + (descent.get(uid) or 0) for uid in rows] +
                              [sum(nodes[nid]["params"].get("duration_s", 0) for nid in active
                                   if uid in actors[nid] and nodes[nid]["action"] in FLIGHT_ACTIONS - GEOMETRY_ACTIONS)
                               for uid in {u for values in actors.values() for u in values}])
        if mandatory_lower > deadline + 1e-6:
            violations.append(_issue("MISSION_DEADLINE", "仅必要起降或明确持续时间已超过用户总时限"))
        else:
            pending.append(_issue("DEADLINE_RESERVATION", "组合任务的时间预留超过总时限，当前方案不能保证按时完成；不能据此断言所有方案都不可行"))
    return {"timeline": timeline, "resource_edges": resource_edges, "aircraft_budgets": budgets,
            "reserved_makespan_s": mission_time, "within_deadline": deadline_ok,
            "violations": violations, "actors": actors}


def _failure(exc):
    """Lead with the requested aircraft's evidence; alternatives change intent."""
    result = {"code": exc.code, "message": str(exc), **exc.details}
    fixed = exc.details.get("fixed_assignments_infeasible", [])
    if fixed:
        messages = []
        for row in fixed:
            failed = []
            if not row.get("radius_ok", True):
                failed.append(f"最远作业点{row['farthest_m']:.1f}米超过飞行半径{row['max_flight_radius_m']:g}米")
            if not row.get("range_ok", True):
                failed.append(f"往返下界{row['round_trip_lower_bound_m']:.1f}米超过航程预算{row['range_budget']:.1f}米")
            if not row.get("time_ok", True):
                failed.append(f"时间下界{row['time_lower_bound_s']:.1f}秒超过时间预算{row['time_budget']:.1f}秒")
            if not row.get("speed_ok", True):
                failed.append("指定速度超过机型限制")
            messages.append(row["uav_id"] + "执行" + row["job_id"] + "时，" + "，".join(failed))
        result.update(tool_message=str(exc), message="；".join(messages) + "。其他机型只作为改变指定机要求的备选，尚未采用。")
    return result


def _reply(graph, variants, state, request):
    lines = [{"PLANNED": "任务编排方案已生成，尚未下发。", "CONDITIONAL": "条件任务方案已生成，尚未下发。",
              "NEEDS_DATA": "任务要求已保留，部分步骤还需补齐信息。",
              "BLOCKED": "任务要求已保留，规划或动作校验遇到阻塞，尚未下发。",
              "INFEASIBLE": "原要求下存在不能通过的任务分支，尚未下发。"}[state]]
    for node in graph["nodes"]:
        nid, kind = node["id"], node["action"]
        conditions = [e["from"] + EVENT_LABELS[e["on"]] for e in graph["incoming"][nid]]
        prefix = ("；".join(conditions) if node["join"] == "all" else "任一满足：" + "；".join(conditions)) if conditions else "开始时"
        actor = node.get("uav_id") or ("由发现目标的执行机" if node.get("actor_mode") == "discoverer" else "按分支分配执行机")
        details = []
        action_label = LABELS[kind]
        if node.get("job"):
            job = node["job"]
            details.append(job.get("name") or job.get("place") or ("目标发现位置周围" if "center_from" in job else "指定区域"))
            if job.get("shape") == "circle" and "radius" in job:
                details.append(f"半径{job['radius']:g}米")
            elif job.get("shape") == "rectangle" and all(k in job for k in ("length", "width")):
                details.append(f"东西{job['length']:g}米、南北{job['width']:g}米的矩形")
            path_mode = job_path_mode(job, kind)
            if path_mode == "boundary":
                details.append(str(job.get("laps", 1)) + "圈")
            elif kind == "patrol":
                action_label = "覆盖巡逻"
            if job.get("entry_side"):
                side_cn = {
                    "south": "南", "north": "北", "east": "东", "west": "西",
                    "northeast": "东北", "southeast": "东南", "northwest": "西北", "southwest": "西南",
                }.get(job["entry_side"], job["entry_side"])
                details.append(f"从{side_cn}侧切入")
            if job.get("direction"):
                details.append("顺时针" if job["direction"] == "cw" else "逆时针")
            if kind == "search":
                details.append(f"搜索时限{job.get('search_timeout', request.get('search_timeout', 1200)):g}秒")
        params = node["params"]
        if params.get("entry_side"):
            side_cn = {
                "south": "南", "north": "北", "east": "东", "west": "西",
                "northeast": "东北", "southeast": "东南", "northwest": "西北", "southwest": "西南",
            }.get(params["entry_side"], params["entry_side"])
            details.append(f"从{side_cn}侧切入")
        for key in ("mode", "description", "targets", "target"):
            if key in params:
                value = params[key]
                if key == "description":
                    details.append("备注（未验证）“" + str(value) + "”")
                elif list(references(value)):
                    details.append("使用前序发现的目标位置")
                elif isinstance(value, list):
                    details.append("、".join(str(v) for v in value))
                else:
                    details.append(str(value))
        if node.get("flight_alt") is not None:
            details.append(f"航高{float(node['flight_alt']):g}米")
        if node.get("speed") is not None:
            if _is_max_speed_token(node["speed"]):
                details.append("全速")
            elif is_slow_speed_token(node["speed"]):
                details.append("慢速（巡航速50%）")
            elif is_cruise_speed_token(node["speed"]):
                details.append("巡航速度")
            else:
                details.append(f"速度{float(node['speed']):g}米/秒")
        if node.get("work_speed") is not None:
            if _is_max_speed_token(node["work_speed"]):
                details.append("全速作业")
            elif is_slow_speed_token(node["work_speed"]):
                details.append("慢速作业（巡航速50%）")
            elif is_cruise_speed_token(node["work_speed"]):
                details.append("巡航速度作业")
            else:
                details.append(f"作业速度{float(node['work_speed']):g}米/秒")
        if "duration_s" in params:
            details.append(f"持续{params['duration_s']:g}秒")
        if "max_distance_m" in params:
            details.append(f"超距{params['max_distance_m']:g}米停止")
        if "stop_condition" in params:
            details.append(f"终止条件：{params['stop_condition']}")
        elif "duration_s" not in params and "max_distance_m" not in params and kind in {"track", "observe", "hover", "wait", "scan"}:
            details.append("持续时间未指定，待补")
        if "until_step" in params:
            details.append("持续到" + params["until_step"] + "完成")
        lines.append(f"{nid}：{prefix}，{actor}{action_label}" + ("，" + "，".join(details) if details else "") + "。")
    lines.append(f"任务基础航高{graph['flight_alt']:g}米；多机按任务固定顺序间隔0.3米错高，公共步骤跨分支保持一致。")
    if "speed" in request and request["speed"] is not None:
        if _is_max_speed_token(request["speed"]):
            lines.append("按逐机最大速度（全速）规划。")
        elif is_slow_speed_token(request["speed"]):
            lines.append("按逐机慢速（巡航速度50%）规划。")
        elif is_cruise_speed_token(request["speed"]):
            lines.append("按逐机巡航速度规划。")
        else:
            lines.append(f"指定速度{request['speed']:g}米/秒，按机型上限核验。")
    else:
        lines.append("未指定速度，沿用逐机巡航速度。")
    if "max_duration_s" in request:
        lines.append(f"全任务总时限{request['max_duration_s']:g}秒。")
    if not any(n["action"] in {"return", "land"} for n in graph["nodes"]):
        if request.get("return_to_home", True):
            lines.append("未明确要求悬停/待命时，任务结束后默认返航降落（按往返计算）；未指定结束点的录像持续到该分支任务结束。")
        else:
            lines.append("按要求任务结束后原地悬停（不返航、按单程计算）；未指定结束点的录像持续到该分支任务结束。")
    for variant in variants:
        assignments = (variant.get("geometry_plan") or {}).get("assignments", [])
        if assignments:
            lines.append(variant["scenario_id"] + "已知航段分配：" + "；".join(
                row["uav_id"] + "执行" + "→".join(row["jobs"]) + f"，航高{row['flight_alt']:g}米" for row in assignments) + "。")
    messages = sorted({issue["message"] for v in variants for issue in v.get("pending", []) + v.get("violations", [])})
    lines.extend(messages)
    if any(n["action"] not in GEOMETRY_ACTIONS for n in graph["nodes"]):
        lines.append("录像、模式切换等已作为能力步骤保留；当前交付编排方案，尚未实际调用这些动作。")
    lines.append("时间按搜索时限、起降和已知等待预留；电量仍为水平航迹估计，未认证完整能耗与现场障碍。")
    return "\n".join(lines)


def _compute_batch(request):
    """Concurrently plan multiple independent task-graph groups with per-group failure isolation."""
    require(request, "input", dict)
    if set(request) - {"groups", "distinct_uavs", "flight_alt", "search_timeout"}:
        raise AtomicError("INVALID_ARGUMENT", "批量任务图输入含不支持的字段")
    groups = require(request.get("groups"), "groups", list)
    if not 1 <= len(groups) <= 16:
        raise AtomicError("INVALID_ARGUMENT", "groups 须为 1..16 个分组")
    distinct_uavs = request.get("distinct_uavs", True)
    if type(distinct_uavs) is not bool:
        raise AtomicError("INVALID_ARGUMENT", "distinct_uavs 须为布尔值")
    places_cache = query({"entity": "places"})["places"]
    defaults = {k: request[k] for k in ("flight_alt", "search_timeout") if k in request}
    prepared_reqs = []
    seen_ids = set()
    for idx, g in enumerate(groups, 1):
        require(g, f"groups[{idx}]", dict)
        gid = g.get("group_id") or f"G{idx}"
        if not isinstance(gid, str) or not gid.strip() or gid in seen_ids:
            raise AtomicError("INVALID_ARGUMENT", f"group_id 须为唯一非空字符串: {gid}")
        seen_ids.add(gid)
        sub_req = {**defaults, **{k: v for k, v in g.items() if k != "group_id"}}
        prepared_reqs.append((gid, sub_req))

    def run_group(item):
        gid, sub_req = item
        try:
            res = compute(sub_req, _places_cache=places_cache)
            return gid, res
        except AtomicError as exc:
            status = ("INFEASIBLE" if exc.code in {
                "NO_FEASIBLE_ALLOCATION", "BUDGET_EXCEEDED", "ALTITUDE_INFEASIBLE", "NO_CANDIDATE", "CANDIDATE_EXCLUDED"
            } else "NEEDS_DATA" if exc.code in {"MISSING_PARAMETER", "NOT_FOUND", "AMBIGUOUS"} else "INVALID_ARGUMENT")
            return gid, {
                "status": "OK",
                "kind": "task_graph_plan",
                "planning_status": status,
                "error": _failure(exc),
                "_summary": {
                    "planning_status": status,
                    "reply": str(exc),
                    "error": _failure(exc),
                    "scenarios": [],
                },
            }

    workers = min(8, len(prepared_reqs))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(run_group, prepared_reqs))

    group_entries = []
    summary_groups = []
    uav_to_groups = {}
    planned_count = failed_count = 0
    for gid, res in results:
        st = res.get("planning_status")
        if st in ("PLANNED", "CONDITIONAL"):
            planned_count += 1
        else:
            failed_count += 1
        sum_row = dict(res.get("_summary") or {})
        sum_row["group_id"] = gid
        group_uavs = sorted({
            a["uav_id"]
            for sc in (sum_row.get("scenarios") or [])
            for a in (sc.get("assignments") or [])
            if isinstance(a, dict) and a.get("uav_id")
        })
        for uid in group_uavs:
            uav_to_groups.setdefault(uid, []).append(gid)
        sum_row["uav_ids"] = group_uavs
        summary_groups.append(sum_row)
        group_entries.append({"group_id": gid, **{k: v for k, v in res.items() if k != "_summary"}})

    duplicate_uavs = {uid: gids for uid, gids in sorted(uav_to_groups.items()) if len(gids) > 1} if distinct_uavs else {}
    overall = ("INFEASIBLE" if planned_count == 0 and failed_count > 0
               else "PARTIAL" if failed_count > 0
               else "CONDITIONAL" if any(g.get("planning_status") == "CONDITIONAL" for g in summary_groups)
               else "PLANNED")
    batch_summary = {
        "planning_status": overall,
        "submitted": False,
        "validated_for_execution": False,
        "group_count": len(group_entries),
        "planned_count": planned_count,
        "failed_count": failed_count,
        "duplicate_uavs": duplicate_uavs,
        "budget_scope": "水平转场和覆盖/巡逻长度估计；时间按搜索时限、起降、已知等待及返航预留，未认证完整能耗与现场障碍",
        "groups": summary_groups,
    }
    batch_summary["delivery_draft"] = render_batch_graph_draft(batch_summary)
    return {
        "status": "OK",
        "kind": "task_graph_batch_plan",
        "planning_status": overall,
        "submitted": False,
        "validated_for_execution": False,
        "group_count": len(group_entries),
        "planned_count": planned_count,
        "failed_count": failed_count,
        "duplicate_uavs": duplicate_uavs,
        "groups": group_entries,
        "_summary": batch_summary,
    }


def compute(request, _places_cache=None):
    """规划任务图与可达分支，复用原计算链；不注册、不下发、不启动感知。"""
    if isinstance(request, dict) and "groups" in request:
        return _compute_batch(request)
    graph = validate(request)
    supplied = require(request.get("constraints", {}), "constraints", dict)
    if set(supplied) - {"fixed_assignments", "allowed_assignments", "single_owner_jobs", "required_drones", "collaboration_mode", "max_uavs_per_job"}:
        raise AtomicError("INVALID_ARGUMENT", "任务图分配约束含不支持的字段")
    if "required_drones" in supplied and (type(supplied["required_drones"]) is not int
                                          or not 1 <= supplied["required_drones"] <= 64):
        raise AtomicError("INVALID_ARGUMENT", "required_drones须为1..64的整数")
    if "collaboration_mode" in supplied and supplied["collaboration_mode"] not in ("parallel", "relay"):
        raise AtomicError("INVALID_ARGUMENT", "collaboration_mode须为parallel或relay")
    if "max_uavs_per_job" in supplied and (type(supplied["max_uavs_per_job"]) is not int
                                             or not 1 <= supplied["max_uavs_per_job"] <= 64):
        raise AtomicError("INVALID_ARGUMENT", "max_uavs_per_job须为1..64的整数")
    for key in ("fixed_assignments", "allowed_assignments", "single_owner_jobs"):
        if key in supplied:
            if not isinstance(supplied[key], dict if key != "single_owner_jobs" else list):
                raise AtomicError("INVALID_ARGUMENT", key + "格式无效")
            if key == "fixed_assignments":
                # Transparently lift non-geometry node bindings (e.g. transit/hover/report)
                # from fixed_assignments onto node.uav_id instead of rejecting them.
                for j, uid in list(supplied["fixed_assignments"].items()):
                    if j not in graph["indexed"]:
                        raise AtomicError("INVALID_ARGUMENT", "分配约束引用未知节点", node_id=j)
                    if graph["indexed"][j]["action"] not in GEOMETRY_ACTIONS:
                        existing_uid = graph["indexed"][j].get("uav_id")
                        if existing_uid and existing_uid != uid:
                            raise AtomicError("INVALID_ARGUMENT", "固定归属与节点机号冲突", node_id=j)
                        graph["indexed"][j]["uav_id"] = uid
                        supplied["fixed_assignments"].pop(j, None)
                continue
            if key == "allowed_assignments":
                for j, uids in list(supplied["allowed_assignments"].items()):
                    if j not in graph["indexed"]:
                        raise AtomicError("INVALID_ARGUMENT", "分配约束引用未知节点", node_id=j)
                    if graph["indexed"][j]["action"] not in GEOMETRY_ACTIONS:
                        if not isinstance(uids, list) or not uids or not all(isinstance(u, str) and u for u in uids):
                            raise AtomicError("INVALID_ARGUMENT", "allowed_assignments列表无效", node_id=j)
                        if len(uids) == 1:
                            existing_uid = graph["indexed"][j].get("uav_id")
                            if existing_uid and existing_uid != uids[0]:
                                raise AtomicError("INVALID_ARGUMENT", "固定归属与节点机号冲突", node_id=j)
                            graph["indexed"][j]["uav_id"] = uids[0]
                        supplied["allowed_assignments"].pop(j, None)
                continue
            if key == "single_owner_jobs":
                for j in supplied["single_owner_jobs"]:
                    if j not in graph["indexed"]:
                        raise AtomicError("INVALID_ARGUMENT", "分配约束引用未知节点", node_id=j)
                supplied["single_owner_jobs"] = [
                    j for j in supplied["single_owner_jobs"]
                    if graph["indexed"][j]["action"] in GEOMETRY_ACTIONS
                ]
                continue
    request = {**request, "constraints": supplied} if "constraints" in request else request
    variants = scenarios(graph, request.get("observed_events"))
    places_cache = _places_cache if _places_cache is not None else query({"entity": "places"})["places"]
    eff_payload = _effective_payload(request, graph)
    # Validate all explicit executors, even if they appear only in an interface
    # node or an as-yet inactive branch.
    explicit = sorted({n["uav_id"] for n in graph["nodes"] if n.get("uav_id")})
    selected = request.get("uav_ids")
    if selected is not None:
        require(selected, "uav_ids", list)
        if not set(explicit) <= set(selected):
            raise AtomicError("INVALID_ARGUMENT", "步骤指定机不在任务候选名单中")
        if len(selected) == 1:
            only_uid = selected[0]
            for node in graph["nodes"]:
                node.setdefault("uav_id", only_uid)
            explicit = [only_uid]
    selected_records = []
    if explicit:
        args = {k: request[k] for k in ("flight_alt", "exclude_uavs", "payload") if k in request}
        max_alt = _max_requested_alt(request, graph)
        if max_alt is not None:
            args["flight_alt"] = max_alt
        if eff_payload:
            args["payload"] = eff_payload
        selected_records = prepare_candidates(dict(args, uav_ids=explicit))["candidates"]
    elif (selected is None
          and not any(n["action"] in GEOMETRY_ACTIONS for n in graph["nodes"])
          and supplied.get("required_drones", 1) == 1):
        # Pure transit/action-only mission without named UAV: auto-select 1 reachable candidate.
        transit_dests = [_resolve_transit_dest(n, places_cache) for n in graph["nodes"] if n["action"] == "transit"]
        transit_dests = [d for d in transit_dests if d is not None]
        if transit_dests:
            cand_args = {k: request[k] for k in ("flight_alt", "exclude_uavs", "payload") if k in request}
            max_alt = _max_requested_alt(request, graph)
            if max_alt is not None:
                cand_args["flight_alt"] = max_alt
            if eff_payload:
                cand_args["payload"] = eff_payload
            cand_args.update(center_lon=transit_dests[0][0], center_lat=transit_dests[0][1])
            cands = prepare_candidates(cand_args)["candidates"]
            req_speed = request.get("speed")
            base_alt = float(graph.get("flight_alt", DEFAULT_REF_ALT_M))
            last_act = graph["nodes"][-1]["action"] if graph["nodes"] else None
            rth_flag = request["return_to_home"] if "return_to_home" in request else (last_act not in ("hover", "wait"))
            scored = []
            for c in cands:
                if isinstance(req_speed, (int, float)) and isinstance(c.get("max_speed"), (int, float)) and req_speed > c["max_speed"] + 1e-6:
                    continue
                orig = _uav_origin(c)
                if orig is None:
                    continue
                cur = orig
                est_m, max_d = 0.0, 0.0
                for dest in transit_dests:
                    est_m += direct_route(cur, dest, base_alt, points=0)["one_way_distance"]
                    max_d = max(max_d, direct_route(orig, dest, base_alt, points=0)["one_way_distance"])
                    cur = dest
                if rth_flag and cur != orig:
                    est_m += direct_route(cur, orig, base_alt, points=0)["one_way_distance"]
                rb = c.get("range_budget")
                mr = c.get("max_flight_radius")
                if isinstance(mr, (int, float)) and max_d > mr + 1e-6:
                    continue
                if isinstance(rb, (int, float)) and est_m > rb + 1e-6:
                    continue
                scored.append((est_m, c))
            if scored:
                scored.sort(key=lambda x: x[0])
                best = scored[0][1]
                selected_records = [best]
                for node in graph["nodes"]:
                    node.setdefault("uav_id", best["uav_id"])
                explicit = [best["uav_id"]]
    fleet = {r["uav_id"]: r for r in query({"entity": "fleet"})["fleet"]}
    fleet.update({r["uav_id"]: r for r in selected_records})
    output, locked_owners, altitude_order = [], {}, list(explicit)
    for index, variant in enumerate(variants, 1):
        result = dict(variant, scenario_id=f"B{index}")
        try:
            plan, actions, estimate, pending = _routes(request, graph, variant["active"], locked_owners, altitude_order, places_cache)
            if isinstance(estimate, dict):
                for c in estimate.get("candidates") or []:
                    if isinstance(c, dict) and c.get("uav_id"):
                        fleet[c["uav_id"]] = c
            result.update(_timing(request, graph, variant, plan, fleet, pending, places_cache))
            result.update(pending=pending, geometry_plan=plan, geometry_actions=actions,
                          cost_estimate=estimate, geometry_scope="known_connected_prefix",
                          validated_for_execution=False)
            result["interface_actions"] = [
                {"node_id": nid, "action": graph["indexed"][nid]["action"],
                 "uav_ids": result["actors"][nid], "params": bind(graph["indexed"][nid]["params"], request.get("runtime_bindings", {})),
                 "trigger": graph["incoming"][nid], "assumed_available": True,
                 "record_until": graph["indexed"][nid]["params"].get("until_step", "mission_end")
                                  if graph["indexed"][nid]["action"] == "record_start" else None}
                for nid in variant["active"] if graph["indexed"][nid]["action"] not in GEOMETRY_ACTIONS]
            physical_failure = bool(result["violations"])
            action_failure = actions is not None and not actions.get("validated")
            if action_failure:
                result["violations"].append(_issue("ACTION_VALIDATION", actions["message"]))
            result["planning_status"] = ("INFEASIBLE" if physical_failure else "BLOCKED" if action_failure
                                         else "CONDITIONAL" if pending else "PLANNED")
            if _show_actions_flag():
                synth = _synthesize_scenario_actions(
                    request, graph, result, plan, actions, result["actors"], fleet, places_cache, altitude_order
                )
                # Enforce range & flight-radius budgets on fully resolved synthesized routes (e.g. transit + geometry or multi-leg branches).
                existing_viol_keys = {(v.get("code"), v.get("message", "")[:12]) for v in result["violations"]}
                for uid, info in synth.items():
                    if info.get("fc_actions_validated") is False:
                        result["violations"].append(_issue("ACTION_VALIDATION", info.get("fc_validation_error") or f"{uid}合成飞控动作未通过校验"))
                    if not info.get("all_legs_resolved"):
                        continue
                    est_r = info.get("estimated_range_m")
                    rb = info.get("range_budget_m")
                    if isinstance(est_r, (int, float)) and isinstance(rb, (int, float)) and est_r > rb + 1e-6:
                        if not any(v.get("code") == "RANGE_BUDGET" and uid in v.get("message", "") for v in result["violations"]):
                            result["violations"].append(_issue("RANGE_BUDGET", f"{uid}预计水平航程{est_r:.1f}米超过可用航程预算{rb:.1f}米"))
                    max_d = info.get("max_point_dist_m")
                    max_r = (fleet.get(uid) or {}).get("max_flight_radius")
                    if isinstance(max_d, (int, float)) and isinstance(max_r, (int, float)) and max_d > max_r + 1e-6:
                        if not any(v.get("code") == "FLIGHT_RADIUS" and uid in v.get("message", "") for v in result["violations"]):
                            result["violations"].append(_issue("FLIGHT_RADIUS", f"{uid}目标点距起飞点{max_d:.1f}米超过最大飞行半径{max_r:g}米"))
                if result["violations"]:
                    if any(v.get("code") == "ACTION_VALIDATION" for v in result["violations"]) and result["planning_status"] != "INFEASIBLE":
                        result["planning_status"] = "BLOCKED"
                    elif result["planning_status"] not in ("INFEASIBLE", "BLOCKED"):
                        result["planning_status"] = "INFEASIBLE"
                    synth = {}
                result["synthesized_actions"] = synth
        except AtomicError as exc:
            result.update(planning_status="CONDITIONAL" if exc.code == "PREFIX_ALLOCATION_UNCONFIRMED" else "INFEASIBLE" if exc.code in {
                "NO_FEASIBLE_ALLOCATION", "BUDGET_EXCEEDED", "ALTITUDE_INFEASIBLE", "NO_CANDIDATE", "CANDIDATE_EXCLUDED"
            } else "NEEDS_DATA" if exc.code in {"MISSING_PARAMETER", "NOT_FOUND", "AMBIGUOUS"} else "BLOCKED",
                          pending=[_failure(exc)] if exc.code == "PREFIX_ALLOCATION_UNCONFIRMED" else [],
                          violations=[] if exc.code == "PREFIX_ALLOCATION_UNCONFIRMED" else [_failure(exc)])
        output.append(result)
    statuses = {v["planning_status"] for v in output}
    state = ("INFEASIBLE" if "INFEASIBLE" in statuses else "BLOCKED" if "BLOCKED" in statuses else "NEEDS_DATA" if "NEEDS_DATA" in statuses
             else "CONDITIONAL" if len(output) > 1 or "CONDITIONAL" in statuses else "PLANNED")
    result = {"status": "OK", "kind": "task_graph_plan", "planning_status": state,
              "submitted": False, "validated_for_execution": False,
              "whole_mission_budget_complete": False,
              "graph": {k: graph[k] for k in ("nodes", "edges", "order", "flight_alt")},
              "scenarios": output,
              "planning_bindings": {"owners": locked_owners, "altitude_order": altitude_order},
              "execution_contract": {"conditional_graph_backend_required": True,
                                     "reserved_interfaces_assumed_available": True,
                                     "flatten_to_legacy_queue": False,
                                     "unbounded_loops_allowed": False},
              "reply": _reply(graph, output, state, request)}
    scenarios_summary = _compact_scenarios(output)
    task_keys = sorted({s["task_key"] for s in scenarios_summary if s.get("task_key")})
    result["_summary"] = {k: result[k] for k in ("planning_status", "submitted", "validated_for_execution",
                                                "whole_mission_budget_complete", "reply")}
    result["_summary"].update(
        node_count=len(graph["nodes"]),
        scenario_count=len(output),
        show_actions=_show_actions_flag(),
        task_keys=task_keys,
        budget_scope="水平转场和覆盖/巡逻长度估计；时间按搜索时限、起降、已知等待及返航预留，未认证完整能耗与现场障碍",
        scenarios=scenarios_summary,
    )
    has_search = any(n.get("action") == "search" for n in graph["nodes"])
    result["_summary"]["delivery_draft"] = render_graph_draft(result["_summary"], has_search=has_search)
    if scenarios_summary and len(json.dumps(result["_summary"], ensure_ascii=False, separators=(",", ":"))) > 8800:
        result["_summary"]["reply"] = "详见 scenarios 字段（完整文本已省略以避免工具输出超 10,000 字符截断）"
    return result
