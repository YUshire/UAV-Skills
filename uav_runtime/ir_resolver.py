"""Place/geometry resolution, fleet filtering, preference sorting, and distinct-UAV assignment for v2."""

from __future__ import annotations

from copy import deepcopy
import importlib.util
import re
from typing import Any

from .atomic.common import AtomicError, finite
from .atomic.query import compute as query_compute, rows as query_rows
from .atomic.selection import _payload_matches, compute as select_compute
from .budget_math import is_cruise_speed_token, is_max_speed_token, is_slow_speed_token, slow_speed_for_uav
from .direct_path import direct_route
from .geodesic import vincenty_direct
from .paths import ROOT
from .place_phonetics import fuzzy_resolve_place

_DIRECTION_MAP = {
    "北": 0.0, "正北": 0.0, "n": 0.0, "north": 0.0,
    "东北": 45.0, "ne": 45.0, "northeast": 45.0,
    "东": 90.0, "正东": 90.0, "e": 90.0, "east": 90.0,
    "东南": 135.0, "se": 135.0, "southeast": 135.0,
    "南": 180.0, "正南": 180.0, "s": 180.0, "south": 180.0,
    "西南": 225.0, "sw": 225.0, "southwest": 225.0,
    "西": 270.0, "正西": 270.0, "w": 270.0, "west": 270.0,
    "西北": 315.0, "nw": 315.0, "northwest": 315.0,
}

_SERIES_SYNONYMS = {
    "微型": "微型", "微型机": "微型", "微型无人机": "微型", "micro": "微型",
    "小型": "小型", "小型机": "小型", "小型无人机": "小型", "small": "小型",
    "轻型": "轻型", "轻型机": "轻型", "轻型无人机": "轻型", "light": "轻型",
}

_PAYLOAD_SYNONYMS = {
    "高清": "高清", "高清相机": "高清", "高清拍照": "高清", "拍照": "高清", "相机": "高清", "可见光": "高清",
    "红外": "红外", "红外相机": "红外", "热成像": "红外", "红外探测": "红外",
    "激光": "激光雷达", "激光雷达": "激光雷达", "激光扫描": "激光雷达", "lidar": "激光雷达",
}

_KNOWN_TARGET_CATEGORIES = {
    "person", "car", "truck", "bus", "motorcycle", "bicycle", "boat", "drone",
    "tent", "building", "box", "bag", "backpack", "suitcase", "helmet", "fire",
    "radar", "artillery", "armored_vehicle", "tank", "vehicle", "target",
}

_CATEGORY_KEYWORDS = [
    (("人", "行人", "人员", "穿"), "person"),
    (("装甲", "坦克", "战车"), "armored_vehicle"),
    (("火炮", "大炮", "炮"), "artillery"),
    (("雷达",), "radar"),
    (("卡车", "军车", "货车"), "truck"),
    (("汽车", "轿车", "越野车", "车"), "car"),
    (("自行车", "单车"), "bicycle"),
    (("摩托",), "motorcycle"),
    (("船", "艇", "舰"), "boat"),
    (("行李箱",), "suitcase"),
    (("背包", "双肩包"), "backpack"),
    (("箱", "纸箱", "物资箱"), "box"),
    (("头盔",), "helmet"),
    (("火", "烟", "着火", "燃烧"), "fire"),
    (("帐篷",), "tent"),
]

_FIELD_ALIASES = {
    "battery": "battery_level",
    "altitude": "max_altitude",
    "endurance": "max_endurance",
    "wind_speed": "max_wind_speed",
    "flight_radius": "max_flight_radius",
    "speed": "cruise_speed",
    "series": "uav_series",
    "model": "uav_model",
}


def _load_fc_validator():
    path = ROOT / "skills/flight-control/scripts/submit_queue_batch.py"
    spec = importlib.util.spec_from_file_location("_v2_submit_queue_batch", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def normalize_uav_id(raw: Any) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    m = re.fullmatch(r"(?:uav[-_]?)?(\d+)(?:号机|号)?", s, re.IGNORECASE)
    if m:
        return f"UAV-{int(m.group(1)):03d}" if len(m.group(1)) < 3 else f"UAV-{m.group(1)}"
    return s.upper() if s.lower().startswith("uav-") else s


def _normalize_series(val: Any) -> Any:
    if isinstance(val, list):
        return [_normalize_series(x) for x in val]
    s = str(val or "").strip()
    return _SERIES_SYNONYMS.get(s.lower(), _SERIES_SYNONYMS.get(s, s))


def _normalize_payload_token(val: Any) -> str:
    s = str(val or "").strip()
    return _PAYLOAD_SYNONYMS.get(s.lower(), _PAYLOAD_SYNONYMS.get(s, s))


def _normalize_bearing(offset: dict[str, Any]) -> float:
    if offset.get("bearing_deg") is not None:
        return float(finite(offset["bearing_deg"], "offset.bearing_deg")) % 360.0
    if offset.get("bearing") is not None:
        raw = offset["bearing"]
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            return float(raw) % 360.0
        key = str(raw).strip().lower()
        if key in _DIRECTION_MAP:
            return _DIRECTION_MAP[key]
    raw_dir = offset.get("direction")
    if raw_dir is not None:
        if isinstance(raw_dir, (int, float)) and not isinstance(raw_dir, bool):
            return float(raw_dir) % 360.0
        key = str(raw_dir).strip().lower()
        if key in _DIRECTION_MAP:
            return _DIRECTION_MAP[key]
    raise AtomicError("INVALID_ARGUMENT", f"无法识别相对方向: {offset}")


def build_places_index() -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    rows = query_rows("geo_library")
    index: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        labels = [row.get("region_name") or ""]
        alias = row.get("alias") or ""
        labels.extend(part.strip() for part in alias.split(";") if part.strip())
        for label in {lb.strip().casefold() for lb in labels if lb and lb.strip()}:
            index.setdefault(label, []).append(row)
    return rows, index


def resolve_place_row(
    name: str,
    rows: list[dict[str, Any]],
    index: dict[str, list[dict[str, Any]]],
    corrections: list[dict[str, str]] | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    raw = str(name or "").strip()
    key = raw.casefold()
    matches = index.get(key, [])
    if len(matches) == 1:
        return matches[0], None
    if len(matches) > 1:
        return None, {
            "kind": "AMBIGUOUS",
            "place": name,
            "candidates": [r["region_name"] for r in matches[:10]],
            "reason": f"地点名称“{name}”匹配到 {len(matches)} 条记录（{', '.join(r['region_name'] for r in matches[:5])}），请明确具体地点。",
        }
    matched, match_kind, suggestions = fuzzy_resolve_place(raw, rows)
    if matched is not None:
        if corrections is not None and raw != matched["region_name"]:
            item = {"input": raw, "matched": matched["region_name"], "kind": match_kind or "FUZZY"}
            if item not in corrections:
                corrections.append(item)
        return matched, None
    if match_kind == "AMBIGUOUS":
        return None, {
            "kind": "AMBIGUOUS",
            "place": name,
            "candidates": suggestions[:10],
            "reason": f"地点名称“{name}”匹配到多条相近记录（{', '.join(suggestions[:5])}），请明确具体地点。",
        }
    return None, {
        "kind": "NOT_FOUND",
        "place": name,
        "suggestions": suggestions[:8],
        "reason": f"地点库中未找到“{name}”" + (f"（相近地点：{', '.join(suggestions[:5])}）" if suggestions else "。"),
    }


def place_center_coords(row: dict[str, Any]) -> tuple[float, float]:
    lon = row.get("region_center_longitude")
    lat = row.get("region_center_latitude")
    if lon is None or lat is None:
        lon, lat = row.get("longitude"), row.get("latitude")
    return float(lon), float(lat)


def apply_geometry_resolution(
    geom: dict[str, Any],
    places_rows: list[dict[str, Any]],
    places_idx: dict[str, list[dict[str, Any]]],
    used_places: dict[str, dict[str, Any]],
    corrections: list[dict[str, str]] | None = None,
) -> dict[str, Any] | None:
    """Resolve place, diameter->radius, and offset in place. Returns error dict on ambiguity/not-found."""
    if geom.get("diameter") is not None and geom.get("radius") is None:
        d = finite(geom.pop("diameter"), "diameter", positive=True)
        geom["radius"] = d / 2.0
    elif "diameter" in geom:
        geom.pop("diameter", None)

    offset = geom.pop("offset", None)
    place_name = geom.get("place")
    place_row = None
    if place_name:
        place_row, err = resolve_place_row(place_name, places_rows, places_idx, corrections=corrections)
        if err:
            return err
        used_places[place_row["region_name"]] = place_row

    if offset is not None:
        if not isinstance(offset, dict):
            raise AtomicError("INVALID_ARGUMENT", "offset 须为对象，含 direction/distance_m")
        dist_m = finite(
            offset.get("distance_m") if offset.get("distance_m") is not None else offset.get("distance"),
            "offset.distance_m",
            positive=True,
        )
        bearing = _normalize_bearing(offset)
        if geom.get("center_lon") is not None and geom.get("center_lat") is not None:
            base_lon = finite(geom["center_lon"], "center_lon")
            base_lat = finite(geom["center_lat"], "center_lat")
        elif place_row is not None:
            base_lon, base_lat = place_center_coords(place_row)
        else:
            raise AtomicError("MISSING_PARAMETER", "相对偏移需要提供基准 place 或 center_lon/center_lat")
        new_lon, new_lat = vincenty_direct(base_lon, base_lat, bearing, dist_m)
        geom["center_lon"] = new_lon
        geom["center_lat"] = new_lat
        if place_row is not None:
            dir_text = offset.get("direction") or f"{bearing:g}°"
            geom.setdefault("name", f"{place_row['region_name']}{dir_text}{dist_m:g}米")
            geom.pop("place", None)
    elif place_row is not None:
        geom["place"] = place_row["region_name"]
    return None


def normalize_target_item(raw: Any, idx: int) -> dict[str, str]:
    if isinstance(raw, dict):
        tid = str(raw.get("target_id") or f"T{idx}")
        desc = str(raw.get("description") or raw.get("name") or raw.get("target") or raw.get("category") or "").strip()
        cat = str(raw.get("category") or "").strip().lower()
        if not cat or cat not in _KNOWN_TARGET_CATEGORIES:
            for kws, mapped in _CATEGORY_KEYWORDS:
                if any(k in desc for k in kws) or any(k in cat for k in kws):
                    cat = mapped
                    break
            if not cat:
                cat = "target"
        return {"target_id": tid, "category": cat, "description": desc or cat}
    desc = str(raw).strip()
    cat = "target"
    for kws, mapped in _CATEGORY_KEYWORDS:
        if any(k in desc for k in kws):
            cat = mapped
            break
    return {"target_id": f"T{idx}", "category": cat, "description": desc}


def load_full_fleet() -> list[dict[str, Any]]:
    raw = query_compute({"entity": "fleet"})["fleet"]
    return [deepcopy(row) for row in raw if row.get("has_status") and row.get("has_resource")]


def _matches_where(row: dict[str, Any], cond: dict[str, Any]) -> tuple[bool, str | None]:
    raw_field = cond.get("field")
    field = _FIELD_ALIASES.get(str(raw_field), raw_field)
    op = str(cond.get("op") or "eq").lower()
    val = cond.get("value")
    if not field or field not in row:
        return False, f"字段 {raw_field} 不存在"
    actual = row.get(field)
    if actual is None:
        return False, f"{field} 为空"
    if op in ("eq", "=="):
        if isinstance(val, (int, float)) and not isinstance(val, bool) and isinstance(actual, (int, float)):
            ok = abs(float(actual) - float(val)) <= max(1e-3, abs(float(val)) * 1e-4)
        else:
            ok = str(actual).strip().casefold() == str(val).strip().casefold()
        return ok, None if ok else f"{field}={actual} != {val}"
    if op in ("ne", "!="):
        ok = str(actual).strip().casefold() != str(val).strip().casefold()
        return ok, None if ok else f"{field} == {val}"
    if op in ("min", "gte", ">="):
        ok = float(actual) >= float(val) - 1e-6
        return ok, None if ok else f"{field}={actual} < {val}"
    if op in ("max", "lte", "<="):
        ok = float(actual) <= float(val) + 1e-6
        return ok, None if ok else f"{field}={actual} > {val}"
    if op in ("gt", ">"):
        ok = float(actual) > float(val)
        return ok, None if ok else f"{field}={actual} <= {val}"
    if op in ("lt", "<"):
        ok = float(actual) < float(val)
        return ok, None if ok else f"{field}={actual} >= {val}"
    if op == "in":
        items = val if isinstance(val, list) else [val]
        ok = actual in items or str(actual).strip().casefold() in {str(x).strip().casefold() for x in items}
        return ok, None if ok else f"{field}={actual} 不在 {items}"
    if op == "contains":
        ok = str(val).casefold() in str(actual).casefold()
        return ok, None if ok else f"{field}={actual} 不含 {val}"
    raise AtomicError("INVALID_ARGUMENT", f"不支持的 where 操作符: {op}")


def _normalize_where_clauses(raw_where: Any) -> list[dict[str, Any]]:
    if not raw_where:
        return []
    if isinstance(raw_where, list):
        return [dict(c) for c in raw_where if isinstance(c, dict)]
    if isinstance(raw_where, dict):
        clauses = []
        for field, spec in raw_where.items():
            if isinstance(spec, dict):
                for op, val in spec.items():
                    clauses.append({"field": field, "op": op, "value": val})
            else:
                clauses.append({"field": field, "op": "eq", "value": spec})
        return clauses
    raise AtomicError("INVALID_ARGUMENT", "uav_filter.where 须为数组或字典")


def filter_candidates_for_group(
    fleet: list[dict[str, Any]],
    uav_filter: dict[str, Any],
    env: dict[str, Any] | None,
    flight_alt: float | None,
    speed: float | None,
    work_speed: float | None,
    centers: list[tuple[float, float]] | tuple[float, float] | None,
    exclude_uavs: set[str],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Apply hard eligibility, filter specs, env bounds, and multi-task reachability lower bounds."""
    if isinstance(centers, tuple) and len(centers) == 2 and isinstance(centers[0], (int, float)):
        center_list = [centers]
    elif isinstance(centers, list):
        center_list = [c for c in centers if c is not None]
    else:
        center_list = []
    f = uav_filter or {}
    uav_ids = [normalize_uav_id(x) for x in (f.get("uav_ids") or []) if normalize_uav_id(x)]
    excl = set(exclude_uavs) | {normalize_uav_id(x) for x in (f.get("exclude_uavs") or []) if normalize_uav_id(x)}
    series = _normalize_series(f.get("uav_series")) if f.get("uav_series") is not None else None
    model_f = f.get("uav_model")
    takeoff_f = f.get("takeoff_mode")
    payload_all = [_normalize_payload_token(p) for p in (f.get("payload_all") or f.get("payload") or [])]
    payload_any = [_normalize_payload_token(p) for p in (f.get("payload_any") or [])]
    where_clauses = _normalize_where_clauses(f.get("where"))

    sel_req: dict[str, Any] = {"fleet": fleet}
    if uav_ids:
        sel_req["uav_ids"] = uav_ids
    if excl:
        sel_req["exclude_uavs"] = sorted(excl)
    if payload_all:
        sel_req["payload"] = payload_all
    if series is not None:
        sel_req["uav_series"] = series
    if model_f is not None:
        sel_req["uav_model"] = model_f
    if takeoff_f is not None:
        sel_req["takeoff_mode"] = takeoff_f
    if flight_alt is not None:
        sel_req["flight_alt"] = flight_alt

    diag_notes: list[str] = []
    try:
        sel_res = select_compute(sel_req)
        pool = sel_res["candidates"]
        excluded_log = list(sel_res["excluded"])
    except AtomicError as exc:
        pool = []
        excluded_log = exc.details.get("excluded") or []
        diag_notes.append(str(exc))

    fc_validator = _load_fc_validator()
    max_enu_m = fc_validator.DEFAULT_MAX_DISTANCE_M
    wind_mps = (env or {}).get("wind_speed_mps")
    temp_c = (env or {}).get("temperature_c")

    passed: list[dict[str, Any]] = []
    filter_reasons: dict[str, list[str]] = {}
    for row in pool:
        uid = row["uav_id"]
        reasons: list[str] = []
        installed = str(row.get("payload_status") or "")
        if payload_any and not any(_payload_matches(p, installed) for p in payload_any):
            reasons.append(f"载荷({installed})未包含{'/'.join(payload_any)}之一")
        for clause in where_clauses:
            ok, msg = _matches_where(row, clause)
            if not ok and msg:
                reasons.append(msg)
        max_spd = row.get("max_speed")
        for _req_s_name, req_s in (("speed", speed), ("work_speed", work_speed)):
            if is_max_speed_token(req_s):
                if not isinstance(max_spd, (int, float)) or float(max_spd) <= 0:
                    reasons.append("缺少有效的最大速度(max_speed)记录")
            elif is_slow_speed_token(req_s):
                if isinstance(max_spd, (int, float)) and slow_speed_for_uav(row) > float(max_spd) + 1e-6:
                    reasons.append(f"慢速值{slow_speed_for_uav(row)}m/s超过最大速度{max_spd}m/s")
            elif is_cruise_speed_token(req_s):
                pass
            elif req_s is not None and isinstance(max_spd, (int, float)) and float(req_s) > float(max_spd) + 1e-6:
                reasons.append(f"请求速度{req_s}m/s超过最大速度{max_spd}m/s")
        if wind_mps is not None:
            mw = row.get("max_wind_speed")
            if mw is None or float(wind_mps) > float(mw) + 1e-6:
                reasons.append(f"环境风速{wind_mps}m/s超过抗风上限{mw}m/s")
        if temp_c is not None:
            tmin, tmax = row.get("min_operating_temp"), row.get("max_operating_temp")
            if (tmin is not None and float(temp_c) < float(tmin) - 1e-6) or (tmax is not None and float(temp_c) > float(tmax) + 1e-6):
                reasons.append(f"环境温度{temp_c}℃超出工作范围[{tmin},{tmax}]℃")

        if reasons:
            filter_reasons[uid] = reasons
            continue

        item = deepcopy(row)
        item["battery"] = item["battery_level"]
        if center_list:
            orig = item.get("origin") or {}
            home = (orig["longitude"], orig["latitude"])
            dists = [direct_route(home, c, 1.0, points=0)["one_way_distance"] for c in center_list]
            max_dist = max(dists)
            tour_lb = dists[0]
            for a, b in zip(center_list, center_list[1:]):
                tour_lb += direct_route(a, b, 1.0, points=0)["one_way_distance"]
            tour_lb += direct_route(center_list[-1], home, 1.0, points=0)["one_way_distance"]
            item["_dist_m"] = dists[0]
            item["_tour_lb_m"] = tour_lb
            item["_enu_ok"] = max_dist <= max_enu_m + 1e-6
            mfr = item.get("max_flight_radius")
            item["_radius_ok"] = (mfr is None) or (max_dist <= float(mfr) + 1e-6)
            item["_range_ok"] = tour_lb <= float(item["range_budget"]) + 1e-6
            item["_reachable_lb"] = item["_enu_ok"] and item["_radius_ok"] and item["_range_ok"]
        else:
            item["_dist_m"] = 0.0
            item["_tour_lb_m"] = 0.0
            item["_enu_ok"] = True
            item["_radius_ok"] = True
            item["_range_ok"] = True
            item["_reachable_lb"] = True
        passed.append(item)

    if not passed:
        if payload_all:
            any_fleet_combo = [
                r["uav_id"] for r in fleet
                if all(_payload_matches(p, str(r.get("payload_status") or "")) for p in payload_all)
            ]
            if not any_fleet_combo:
                diag_notes.append(f"机队中没有任何机型同时搭载 {', '.join(payload_all)}。")
        if series is not None and flight_alt is not None:
            s_set = {series.casefold()} if isinstance(series, str) else {x.casefold() for x in series}
            s_alts = [float(r["max_altitude"]) for r in fleet if str(r.get("uav_series") or "").casefold() in s_set and r.get("max_altitude") is not None]
            if s_alts and max(s_alts) < flight_alt:
                diag_notes.append(f"{series}无人机记录中的最高升限为 {max(s_alts):g} m，低于请求的 {flight_alt:g} m。")
        if filter_reasons:
            sample = "; ".join(f"{uid}: {'、'.join(rs)}" for uid, rs in list(filter_reasons.items())[:4])
            diag_notes.append(f"筛选淘汰原因：{sample}")

    return passed, {
        "notes": diag_notes,
        "excluded_count": len(excluded_log) + len(filter_reasons),
        "excluded_sample": (excluded_log[:5] if excluded_log else []) + [{"uav_id": u, "reasons": r} for u, r in list(filter_reasons.items())[:5]],
    }


def sort_candidates_by_prefer(candidates: list[dict[str, Any]], prefer: Any, has_center: bool) -> list[dict[str, Any]]:
    """Sort candidates by reachability lower bound first, then user preference, then nearest distance."""
    specs: list[tuple[str, bool]] = []
    if isinstance(prefer, str):
        prefer = [prefer]
    if prefer is not None and not isinstance(prefer, list):
        raise AtomicError("INVALID_ARGUMENT", "prefer 须为排序字段或字段数组")
    if isinstance(prefer, list):
        for p in prefer:
            if isinstance(p, str):
                p = p.strip()
                field = p.lstrip("+-")
                # dist_m always prefers nearest; other fields default descending (and accept Django-style "-field")
                if field == "dist_m" or p.startswith("+"):
                    desc = False
                else:
                    desc = True
                specs.append((field, desc))
            elif isinstance(p, dict) and p.get("field"):
                field = str(p["field"])
                order = str(p.get("order") or ("asc" if field == "dist_m" else "desc")).lower()
                if order not in ("asc", "desc"):
                    raise AtomicError("INVALID_ARGUMENT", "prefer.order 须为 asc 或 desc")
                specs.append((field, order != "asc"))
            else:
                raise AtomicError("INVALID_ARGUMENT", "prefer 缺少有效字段")

    def value(row, field):
        val = row.get("_dist_m") if field == "dist_m" else row.get(field)
        if field == "emi_resistance_level" and isinstance(val, str):
            return {"low": 1, "medium": 2, "high": 3}.get(val.strip().lower())
        return val

    if specs and candidates:
        valid = {"dist_m"} if has_center else set()
        for row in candidates:
            valid.update(k for k, v in row.items() if not k.startswith("_")
                         and type(value(row, k)) in (int, float))
        for field, _ in specs:
            if field not in valid:
                raise AtomicError("INVALID_ARGUMENT", f"prefer 无法按 {field} 排序，可选字段为 {', '.join(sorted(valid))}")

    def key_fn(row: dict[str, Any]):
        primary = (not row.get("_reachable_lb", True)) if has_center else False
        pref_vals = []
        for field, desc in specs:
            val = value(row, field)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                pref_vals.append(-float(val) if desc else float(val))
            else:
                pref_vals.append(float("inf"))
        return (primary, *pref_vals, row.get("_dist_m", 0.0), -(row.get("range_budget") or 0.0), row["uav_id"])

    return sorted(candidates, key=key_fn)


def assign_distinct_uavs(group_pools: list[tuple[str, list[dict[str, Any]], int]]) -> dict[str, list[str]] | None:
    """Backtracking assignment ensuring distinct UAVs across independent groups when possible."""
    indexed = sorted(enumerate(group_pools), key=lambda x: len(x[1][1]))
    chosen: dict[int, list[str]] = {}
    used: set[str] = set()

    def backtrack(pos: int) -> bool:
        if pos == len(indexed):
            return True
        orig_idx, (_gid, pool, count) = indexed[pos]
        avail = [r["uav_id"] for r in pool if r["uav_id"] not in used]
        if len(avail) < count:
            return False
        if count == 1:
            for uid in avail[:25]:
                used.add(uid)
                chosen[orig_idx] = [uid]
                if backtrack(pos + 1):
                    return True
                used.remove(uid)
            return False
        picked = avail[:count]
        used.update(picked)
        chosen[orig_idx] = picked
        if backtrack(pos + 1):
            return True
        used.difference_update(picked)
        return False

    if not backtrack(0):
        return None
    return {group_pools[i][0]: chosen[i] for i in range(len(group_pools))}
