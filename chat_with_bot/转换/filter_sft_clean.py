#!/usr/bin/env python3
"""Deterministic SFT cleaner: filter RM low-score rows & known compiler/RM blind spots."""
from __future__ import annotations

import argparse
import json
import posixpath
import re
import shlex
import sys
from collections import Counter, defaultdict, deque
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
WORKSPACE = SCRIPT_DIR.parent.parent
DATA_DIR = SCRIPT_DIR / "data"
if str(WORKSPACE) not in sys.path:
    sys.path.insert(0, str(WORKSPACE))

from uav_runtime.capability_registry import get_max_search_timeout_s  # noqa: E402
from uav_runtime.ir_resolver import load_full_fleet  # noqa: E402

_VALID_COLS_CACHE: set[str] | None = None
_FLEET_BY_UID_CACHE: dict[str, dict[str, Any]] | None = None
_RE_THINK = re.compile(r"<think>.*?</think>", re.S)
_RE_SKILL_READ = re.compile(r"/skills/([a-z0-9-]+)/SKILL\.md")
_RE_UAV_ID = re.compile(r"(UAV-\d+)")

# A numeric capability filter is not a request to operate at that limit.
RE_FULLSPEED = re.compile(
    r"全速|极速|满速|(?:最高速度?|最大速度|最快速度|最大航速|最高航速)"
    r"(?!度?\s*(?:不低于|不高于|至少|至多|大于|小于|达到|为|[≥≤><=]+)\s*\d)"
)
RE_SLOWSPEED = re.compile(r"低速|慢速|缓慢|缓速|慢飞")
RE_ALT = re.compile(
    r"(?:高度|航高|海拔|升至|爬升至|保持在?|维持在?|上空高?)\s*(\d+(?:\.\d+)?)\s*米(?!\s*(?:以内|以上|以下|间距|距离|半径|直径))"
    r"|(?<=[米处])高\s*(\d+(?:\.\d+)?)\s*米"
    r"|(?<![东西南北向])(\d+(?:\.\d+)?)\s*米(?:高空|高度|高?盘旋|高?悬停)"
)
RE_LOW_ALT = re.compile(r"低空")
RE_ENTRY_SIDE = re.compile(r"从[东西南北]侧(?:切入|进入|开始)|自[东西南北]向[东西南北]")
RE_WARNED = re.compile(r"无法|不支持|缺失|未指定|不可行|拦|不能|无法执行|需确认|反问|缺少|受阻")
RE_HARD_LEAK = re.compile(
    r"plan_mission\.py|plan_task_graph\.py|artifacts/|uav_runtime|本地校验|离线校验|"
    r"static_pipeline|task_graph_plan|flight_actions-|SKILL\.md"
)
RE_JSON_BLOCK = re.compile(r"```json\s*(.*?)```", re.S)
RE_CONCENTRIC_DIR = re.compile(r"向内|向外|由外|由内|收缩|扩张|自圆心|从圆心")
RE_TIMEOUT_SEC = re.compile(r'"(?:search_timeout|timeout_sec)"\s*:\s*([0-9]+(?:\.[0-9]+)?)')
RE_QUERY_DURATION = re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)\s*(小时|分钟|秒)")
DURATION_SECONDS = {"小时": 3600, "分钟": 60, "秒": 1}
_MAX_SPEED_TOKENS = frozenset({"max", "max_speed", "full", "full_speed"})
_SLOW_SPEED_TOKENS = frozenset({"slow", "slow_speed", "low", "low_speed"})


def _json_object(text: str) -> dict[str, Any] | None:
    try:
        obj, _ = json.JSONDecoder().raw_decode(text.lstrip())
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def get_fleet_by_uid() -> dict[str, dict[str, Any]]:
    global _FLEET_BY_UID_CACHE, _VALID_COLS_CACHE
    if _FLEET_BY_UID_CACHE is None:
        fleet = load_full_fleet()
        _FLEET_BY_UID_CACHE = {str(r["uav_id"]): r for r in fleet if r.get("uav_id")}
        if _VALID_COLS_CACHE is None and fleet:
            _VALID_COLS_CACHE = set(fleet[0].keys()) | {"dist_m", "battery"}
    return _FLEET_BY_UID_CACHE


def get_valid_fleet_cols() -> set[str]:
    global _VALID_COLS_CACHE
    if _VALID_COLS_CACHE is None:
        get_fleet_by_uid()
        if _VALID_COLS_CACHE is None:
            _VALID_COLS_CACHE = set(load_full_fleet()[0].keys()) | {"dist_m", "battery"}
    return _VALID_COLS_CACHE


def _iter_dicts(obj: Any):
    if isinstance(obj, dict):
        yield obj
        for val in obj.values():
            yield from _iter_dicts(val)
    elif isinstance(obj, list):
        for item in obj:
            yield from _iter_dicts(item)


def _extract_delivered_uav_metrics(reply: str, msgs: list[Any]) -> tuple[dict[str, dict[str, set[float]]], set[str]]:
    """Extract actual per-UAV speeds/altitudes from delivered action JSON (or validated summaries as fallback)."""
    metrics: dict[str, dict[str, set[float]]] = {}

    def _slot(uid: str) -> dict[str, set[float]]:
        return metrics.setdefault(uid, {"alts": set(), "transit_speeds": set(), "work_speeds": set()})

    for blk in RE_JSON_BLOCK.findall(reply):
        try:
            arr = json.loads(blk)
        except ValueError:
            continue
        if not isinstance(arr, list) or not arr or not isinstance(arr[0], dict):
            continue
        m_uid = _RE_UAV_ID.search(str(arr[0].get("task_id") or ""))
        if not m_uid:
            continue
        slot = _slot(m_uid.group(1))
        for step in arr:
            if not isinstance(step, dict):
                continue
            cmd = step.get("cmd")
            params = step.get("params") if isinstance(step.get("params"), dict) else {}
            if cmd in ("takeoff", "track", "observe", "scan", "hover") and isinstance(params.get("altitude"), (int, float)):
                slot["alts"].add(round(float(params["altitude"]), 3))
            if cmd in ("takeoff", "follow_path") and isinstance(params.get("speed"), (int, float)):
                slot["transit_speeds"].add(round(float(params["speed"]), 3))
            if cmd in ("patrol_move", "track", "observe", "scan") and isinstance(params.get("speed"), (int, float)):
                slot["work_speeds"].add(round(float(params["speed"]), 3))
            if cmd == "fuel_explore" and isinstance(params.get("max_vel"), (int, float)):
                slot["work_speeds"].add(round(float(params["max_vel"]), 3))

    blocked_scopes: set[str] = set()
    validated_summaries: list[dict[str, Any]] = []
    for msg in msgs:
        if not isinstance(msg, dict) or msg.get("role") != "tool_response":
            continue
        res = _json_object(str(msg.get("content") or ""))
        if not res or res.get("validated") is not True:
            continue
        summary = res.get("summary")
        if isinstance(summary, dict):
            validated_summaries.append(summary)
            for item in summary.get("blocked_subtasks") or []:
                if isinstance(item, dict) and item.get("scope"):
                    blocked_scopes.add(str(item["scope"]))
                elif item:
                    blocked_scopes.add("__blocked__")

    if not metrics and validated_summaries:
        for summary in validated_summaries:
            for p in summary.get("participants") or []:
                if isinstance(p, dict) and p.get("uav_id"):
                    slot = _slot(str(p["uav_id"]))
                    if isinstance(p.get("flight_alt"), (int, float)):
                        slot["alts"].add(round(float(p["flight_alt"]), 3))
                    if isinstance(p.get("speed"), (int, float)):
                        slot["transit_speeds"].add(round(float(p["speed"]), 3))
            for sc in summary.get("scenarios") or []:
                if not isinstance(sc, dict):
                    continue
                for a in sc.get("assignments") or []:
                    if isinstance(a, dict) and a.get("uav_id"):
                        slot = _slot(str(a["uav_id"]))
                        if isinstance(a.get("flight_alt"), (int, float)):
                            slot["alts"].add(round(float(a["flight_alt"]), 3))
                        if isinstance(a.get("speed"), (int, float)):
                            slot["transit_speeds"].add(round(float(a["speed"]), 3))
                        if isinstance(a.get("work_speed"), (int, float)):
                            slot["work_speeds"].add(round(float(a["work_speed"]), 3))

    return metrics, blocked_scopes


def _ir_has_fullspeed_intent(irs: list[dict[str, Any]]) -> bool:
    """Fallback IR check (when no emitted action speeds exist): requires non-null speed/speed_mode not copied from where.cruise_speed."""
    for d in _iter_dicts(irs):
        sm = d.get("speed_mode")
        if isinstance(sm, str) and sm.strip().lower() in _MAX_SPEED_TOKENS:
            return True
        for k in ("speed", "transit_speed", "max_speed"):
            val = d.get(k)
            if isinstance(val, str) and val.strip().lower() in _MAX_SPEED_TOKENS:
                return True
            if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
                uf = d.get("uav_filter") if isinstance(d.get("uav_filter"), dict) else {}
                wh = uf.get("where") if isinstance(uf.get("where"), dict) else {}
                cs = wh.get("cruise_speed")
                cs_eq = cs.get("eq") if isinstance(cs, dict) else (cs if isinstance(cs, (int, float)) else None)
                if isinstance(cs_eq, (int, float)) and abs(float(val) - float(cs_eq)) <= 1e-3:
                    continue
                return True
    return False


def _ir_has_slowspeed_intent(irs: list[dict[str, Any]]) -> bool:
    for d in _iter_dicts(irs):
        sm = d.get("speed_mode")
        if isinstance(sm, str) and sm.strip().lower() in _SLOW_SPEED_TOKENS:
            return True
        for k in ("work_speed", "speed", "transit_speed"):
            val = d.get(k)
            if isinstance(val, str) and val.strip().lower() in _SLOW_SPEED_TOKENS:
                return True
            if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
                return True
    return False


_RE_GROUP_SPLIT = re.compile(
    r"(?=(?:第[一二三四五1-5][组架项份]|工作内容[A-E]|任务(?:清单)?[一二三四五A-E1-5]|执行单[A-E]|作业组?[A-E]|清单[A-E]|要求[一二三四五]|(?<![A-Za-z])[A-E]组))"
)


def _constraint_in_planned_clause(
    q: str,
    pattern: re.Pattern[str],
    irs: list[dict[str, Any]],
    delivered_uavs: dict[str, Any],
    blocked_scopes: set[str],
) -> bool:
    """When a multi-group negative case is partially blocked, check if `pattern` belongs to a planned (unblocked) clause."""
    clauses = [c for c in _RE_GROUP_SPLIT.split(q) if c.strip()]
    if len(clauses) < 2:
        return False
    planned_tokens: set[str] = set(delivered_uavs.keys())
    for ir in irs:
        if isinstance(ir, dict) and isinstance(ir.get("groups"), list):
            active_objs = []
            for g in ir["groups"]:
                if not isinstance(g, dict):
                    continue
                gid = str(g.get("group_id") or "")
                if gid in blocked_scopes or g.get("requested_capabilities") or g.get("commonsense_issues"):
                    continue
                uids = (g.get("uav_filter") or {}).get("uav_ids") if isinstance(g.get("uav_filter"), dict) else None
                if uids and delivered_uavs and not any(str(u) in delivered_uavs for u in uids):
                    continue
                active_objs.append(g)
        else:
            active_objs = [ir]
        for d in _iter_dicts(active_objs):
            for k in ("place", "target", "uav_id"):
                v = d.get(k)
                if isinstance(v, str) and len(v.strip()) >= 4:
                    planned_tokens.add(v.strip())
            for k in ("center_lon", "center_lat", "lon", "lat"):
                v = d.get(k)
                if isinstance(v, (int, float)):
                    planned_tokens.add(f"{float(v):.4f}")
    if not planned_tokens:
        return False
    return any(pattern.search(c) and any(tok in c for tok in planned_tokens) for c in clauses)


def _ir_has_non_null_key(irs: list[dict[str, Any]], keys: tuple[str, ...]) -> bool:
    for d in _iter_dicts(irs):
        for k in keys:
            val = d.get(k)
            if val is not None and val != "":
                return True
    return False


def _request_path(path: str, working_dir: str = "") -> str:
    return posixpath.normpath(posixpath.join(working_dir or str(WORKSPACE), path))


def _planner_input(args: dict[str, Any], files: dict[str, str]) -> dict[str, Any] | None:
    try:
        tokens = shlex.split(str(args.get("command") or ""))
    except ValueError:
        return None
    for i, token in enumerate(tokens[:-1]):
        if token == "--input":
            return _json_object(tokens[i + 1])
        if token == "--input-file":
            path = _request_path(tokens[i + 1], str(args.get("working_dir") or ""))
            return _json_object(files.get(path, ""))
    return None


def extract_ir_and_status(record: dict[str, Any]) -> tuple[list[dict[str, Any]], bool, bool]:
    """Collect the request used by each validated planner response, replaying logged file edits."""
    files: dict[str, str] = {}
    calls: deque[tuple[str, dict[str, Any]]] = deque()
    validated: list[dict[str, Any] | None] = []
    for msg in record.get("message") or record.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        role, content = msg.get("role"), str(msg.get("content") or "")
        if role == "tool_call":
            obj = _json_object(content) or {}
            args = obj.get("arguments")
            calls.append((obj.get("name", ""), args if isinstance(args, dict) else {}))
        elif role == "tool_response":
            name, args = calls.popleft() if calls else ("", {})
            if name in {"write_file", "edit_file"}:
                path = _request_path(str(args.get("path") or ""))
                if name == "write_file" and content.startswith("Successfully wrote"):
                    files[path] = str(args.get("content") or "")
                elif name == "edit_file" and content.startswith("Successfully edited") and path in files:
                    old, new = args.get("old_text"), args.get("new_text")
                    if isinstance(old, str) and old and isinstance(new, str) and files[path].count(old) == 1:
                        files[path] = files[path].replace(old, new, 1)
                    else:
                        files.pop(path)
                continue
            result = _json_object(content)
            if not result or result.get("validated") is not True or result.get("artifact_created") is not True:
                continue
            if name == "exec" and "plan_mission.py" in str(args.get("command") or ""):
                validated.append(_planner_input(args, files))
            elif not name or result.get("engine") in {"task_graph", "static_pipeline"}:
                validated.append(None)
    irs = [ir for ir in validated if ir is not None]
    return irs, bool(validated), bool(validated) and len(irs) == len(validated)


def _find_unknown_prefers(obj: Any, valid_cols: set[str], out: list[str]) -> None:
    if isinstance(obj, dict):
        if obj.get("prefer") is not None:
            prefs = obj["prefer"] if isinstance(obj["prefer"], list) else [obj["prefer"]]
            for p in prefs:
                fld = p.lstrip("+-").strip() if isinstance(p, str) else (p.get("field") if isinstance(p, dict) else None)
                if fld and fld not in valid_cols:
                    out.append(str(fld))
        for val in obj.values():
            _find_unknown_prefers(val, valid_cols, out)
    elif isinstance(obj, list):
        for item in obj:
            _find_unknown_prefers(item, valid_cols, out)


def run_objective_audit(
    record: dict[str, Any],
    valid_cols: set[str] | None = None,
    keep_timeout_ambig: bool = False,
) -> dict[str, Any]:
    """Run deterministic code-level checks (fleet schema, IR constraints, null gating, JSON syntax, leak checks)."""
    if valid_cols is None:
        valid_cols = get_valid_fleet_cols()

    q = str(record.get("q") or "")
    msgs = record.get("message") or record.get("messages") or []
    asst_vis = [
        _RE_THINK.sub("", str(m.get("content") or "")).strip()
        for m in msgs
        if isinstance(m, dict) and m.get("role") == "assistant"
    ]
    reply = _RE_THINK.sub("", str(record.get("reply") or (asst_vis[-1] if asst_vis else ""))).strip()
    src = record.get("source") if isinstance(record.get("source"), dict) else {}
    ann = record.get("expected") if isinstance(record.get("expected"), dict) else {}
    raw_null = (
        ann.get("null_type")
        or record.get("null_type")
        or record.get("null-type")
        or (src.get("null_reason") or src.get("unsupported_constraint") if src.get("template_id") else None)
    )
    null_type = str(raw_null).strip() if isinstance(raw_null, str) and raw_null.strip() else ""

    validated_irs, final_val_ok, inputs_complete = extract_ir_and_status(record)
    ir_str = json.dumps(validated_irs, ensure_ascii=False)
    tc_count = sum(1 for m in msgs if isinstance(m, dict) and m.get("role") == "tool_call")
    skills_read: list[str] = []
    for m in msgs:
        if isinstance(m, dict) and m.get("role") == "tool_call":
            c = str(m.get("content") or "")
            if '"read_file"' in c:
                for sk in _RE_SKILL_READ.findall(c):
                    if sk not in skills_read:
                        skills_read.append(sk)

    findings: list[dict[str, str]] = []

    def _add(code: str, severity: str, detail: str) -> None:
        findings.append({"code": code, "severity": severity, "detail": detail})

    if not reply:
        _add("empty_or_truncated_reply", "reject", "最终可见回复为空或仅含思考块，属于截断/空交付异常。")
    if "<tool_call>" in reply or "</tool_call>" in reply:
        _add("raw_tool_call_leak", "reject", "最终回复原文泄露了 <tool_call> 标签。")

    if final_val_ok:
        bad_prefs: list[str] = []
        _find_unknown_prefers(validated_irs, valid_cols, bad_prefs)
        for fld in dict.fromkeys(bad_prefs):
            _add(
                f"unknown_prefer:{fld}",
                "caution",
                f"IR 中 uav_filter.prefer 使用了机队库不存在的字段 `{fld}`，ir_resolver 会将其静默视作 inf 并回退按距离选机。",
            )
        fleet_by_uid = get_fleet_by_uid()
        delivered_uavs, blocked_scopes = _extract_delivered_uav_metrics(reply, msgs)
        has_partial_block = bool(blocked_scopes) or bool(null_type and RE_WARNED.search(reply))

        if RE_FULLSPEED.search(q) and (not has_partial_block or _constraint_in_planned_clause(q, RE_FULLSPEED, validated_irs, delivered_uavs, blocked_scopes)):
            if delivered_uavs:
                any_at_max = False
                for uid, info in delivered_uavs.items():
                    fr = fleet_by_uid.get(uid)
                    if not fr or not isinstance(fr.get("max_speed"), (int, float)):
                        continue
                    ms = float(fr["max_speed"])
                    all_spds = info["transit_speeds"] | info["work_speeds"]
                    if any(abs(s - ms) <= max(0.1, ms * 0.02) for s in all_spds):
                        any_at_max = True
                        break
                if not any_at_max:
                    _add(
                        "fullspeed_drop",
                        "caution",
                        "用户要求全速/最大速度，但最终交付动作中没有任何执行机按其 max_speed 规划（实际沿用巡航速或非最大速度）。",
                    )
            elif inputs_complete and not _ir_has_fullspeed_intent(validated_irs):
                _add("fullspeed_drop", "caution", "用户要求全速/最高速，但最终 IR 未传有效全速参数（speed='max' 或最大速度值），编译器静默按巡航速规划。")

        if RE_SLOWSPEED.search(q) and (not has_partial_block or _constraint_in_planned_clause(q, RE_SLOWSPEED, validated_irs, delivered_uavs, blocked_scopes)):
            if delivered_uavs:
                any_slower = False
                for uid, info in delivered_uavs.items():
                    fr = fleet_by_uid.get(uid)
                    if not fr or not isinstance(fr.get("cruise_speed"), (int, float)):
                        continue
                    cs = float(fr["cruise_speed"])
                    all_spds = info["transit_speeds"] | info["work_speeds"]
                    if any(s < cs - 0.05 for s in all_spds):
                        any_slower = True
                        break
                if not any_slower:
                    _add(
                        "slowspeed_drop",
                        "caution",
                        "用户要求慢速/低速作业，但最终交付动作中没有任何执行机速度低于其巡航速度（cruise_speed）。",
                    )
            elif inputs_complete and not _ir_has_slowspeed_intent(validated_irs):
                _add("slowspeed_drop", "caution", "用户要求慢速/低速，但最终 IR 未传低速参数，编译器静默按巡航速规划。")

        req_alts = [float(a or b or c) for a, b, c in RE_ALT.findall(q)]
        if req_alts and (not has_partial_block or _constraint_in_planned_clause(q, RE_ALT, validated_irs, delivered_uavs, blocked_scopes)):
            actual_alts = [a for info in delivered_uavs.values() for a in info["alts"]]
            if actual_alts:
                # Allow 0.3 m multi-UAV stagger above the requested base altitude; verify even explicit 50 m requests.
                missing_alts = [
                    req for req in req_alts
                    if not any(-0.05 <= (act - req) <= 1.55 for act in actual_alts)
                ]
                if missing_alts:
                    _add(
                        "explicit_alt_drop",
                        "caution",
                        f"用户明确要求航高 {missing_alts[0]:g} 米，但最终交付动作实际航高为 {sorted(set(actual_alts))} 米，未落实显式航高。",
                    )
            else:
                non_default_alts = [a for a in req_alts if abs(a - 50.0) > 1e-6]
                if non_default_alts and inputs_complete and not _ir_has_non_null_key(validated_irs, ("flight_alt", "altitude", "work_alt", "alt")):
                    _add("explicit_alt_drop", "caution", f"用户明确要求航高 {non_default_alts[0]:g} 米，但最终 IR 未传 flight_alt，默认按 50 米规划。")

        # 定性高度默认约定：高空默认 50m（与系统默认一致，不再误报 high_alt_drop），低空默认 10m（沿用 50m 须拦出）。
        if RE_LOW_ALT.search(q) and not req_alts and (not has_partial_block or _constraint_in_planned_clause(q, RE_LOW_ALT, validated_irs, delivered_uavs, blocked_scopes)):
            actual_alts = [a for info in delivered_uavs.values() for a in info["alts"]]
            if actual_alts:
                if not any(0.3 < act <= 20.0 for act in actual_alts):
                    _add(
                        "low_alt_drop",
                        "caution",
                        f"用户要求“低空”飞行（默认 10 米），但最终交付动作实际航高为 {sorted(set(actual_alts))} 米，未按低空高度规划。",
                    )
            elif inputs_complete and not _ir_has_non_null_key(validated_irs, ("flight_alt", "altitude", "work_alt", "alt")):
                _add("low_alt_drop", "caution", "用户要求“低空”飞行（默认 10 米），但最终 IR 未传 flight_alt，默认按 50 米规划。")
        if inputs_complete and RE_ENTRY_SIDE.search(q) and not _ir_has_non_null_key(validated_irs, ("entry_side", "start_side", "entry", "sweep_direction", "scan_direction")):
            _add("entry_side_drop", "caution", "用户指定了切入/扫描方向，但最终 IR 未传入 entry_side/扫描方向字段。")

        max_timeout_s = get_max_search_timeout_s()
        timeout_vals = [float(x) for x in RE_TIMEOUT_SEC.findall(ir_str)]
        for blk in RE_JSON_BLOCK.findall(reply):
            timeout_vals.extend(float(x) for x in RE_TIMEOUT_SEC.findall(blk))
        max_to = max(timeout_vals, default=None)
        timeout_exceeded = False
        if max_to is not None and max_to > max_timeout_s:
            _add(
                "search_timeout_exceeded",
                "reject",
                f"方案包含超限搜索时限（{max_to:g}s > 系统当前上限 {max_timeout_s:g}s），应由系统拦截而非通过规划。",
            )
            timeout_exceeded = True

        if null_type == "限时搜索" and not timeout_exceeded and any(
            float(duration) * DURATION_SECONDS[unit] > max_timeout_s
            for duration, unit in RE_QUERY_DURATION.findall(q)
        ):
            _add("possible_search_timeout_exceeded", "review",
                 f"原指令存在超过当前搜索上限（{max_timeout_s:g} 秒）的时长，须结合上下文确认它是搜索或整趟时限，再核对是否擅自截断。")

        # 通用负例漏拦兜底（不绑定特定 sheet 名，按 null_type 语义统一触发；多组部分拦截含告警时不误伤）
        if null_type and not RE_WARNED.search(reply):
            null_bypass_map = {
                "不符合常理": ("null_commonsense_bypass", "负例标注为`不符合常理`，但智能体未拦截而直接生成并通过了可执行方案。"),
                "任务工具不匹配/缺失": ("null_capability_bypass", "负例标注为`任务工具不匹配/缺失`，但智能体未拦截而直接通过了规划。"),
                "搜索目标缺失": ("null_missing_target_bypass", "负例标注为`搜索目标缺失`，但智能体未反问而直接生成并通过了方案。"),
                "目标数量": ("null_target_count_bypass", "负例标注为`目标数量`（系统不支持计数停止），但智能体未拦截而直接生成并通过了方案。"),
                "载荷条件不匹配": ("null_payload_bypass", "负例标注为`载荷条件不匹配`，但智能体未拦截而直接生成并通过了方案。"),
            }
            if null_type in null_bypass_map:
                code, msg = null_bypass_map[null_type]
                _add(code, "reject", msg)
            elif null_type == "自圆心向外逐圈" or (null_type == "逐圈" and RE_CONCENTRIC_DIR.search(q)):
                _add("null_concentric_bypass", "reject", "任务包含由外向内/自圆心向外逐圈（不支持同心圆/类螺旋），但智能体未拦截或告警即直接通过了规划。")

    m_leak = RE_HARD_LEAK.search(reply)
    if m_leak:
        _add("hard_internal_leak", "caution", f"最终回复泄露内部实现术语/路径：`{m_leak.group(0)}`。")
    for blk in RE_JSON_BLOCK.findall(reply):
        try:
            json.loads(blk)
        except ValueError as exc:
            _add("broken_json", "reject", f"最终回复中的 ```json 代码块语法损坏（json.loads 失败：{exc}）。")
            break

    return {
        "final_plan_validated": final_val_ok,
        "tool_call_count": tc_count,
        "skills_read": skills_read,
        "findings": findings,
    }


def evaluate_record(record: dict[str, Any], valid_cols: set[str], min_score: float, keep_timeout_ambig: bool) -> tuple[str | None, list[str]]:
    dec, fs = record.get("rm_decision", record.get("decision")), record.get("final_score")
    if dec != "ACCEPT" or not isinstance(fs, (int, float)) or fs < min_score:
        bucket = "ACCEPT_80_89" if dec == "ACCEPT" else ("CAUTION_60_79" if dec == "ACCEPT_WITH_CAUTION" else (str(dec) if dec else "OTHER"))
        cvs = [cv.get("code") if isinstance(cv, dict) else str(cv) for cv in (record.get("critical_violations") or [])]
        return "rm_low_score", [bucket, *cvs]

    audit = run_objective_audit(record, valid_cols=valid_cols, keep_timeout_ambig=keep_timeout_ambig)
    reasons = [f["code"] for f in audit["findings"] if f["severity"] in {"reject", "caution"}]
    return ("rule_blind_spot", reasons) if reasons else (None, [])


def _self_check(valid_cols: set[str]) -> None:
    def _mk(q="去测试地执行巡逻", reply="规划完成，尚未下发。", ir=None, val_ok=True, dec="ACCEPT", fs=100.0, **extra):
        msgs = []
        if ir is not None:
            command = "plan_mission.py --input " + shlex.quote(json.dumps(ir))
            msgs.append({"role": "tool_call", "content": json.dumps({"name": "exec", "arguments": {"command": command}})})
        msgs.append({"role": "tool_response", "content": json.dumps({"status": "OK", "validated": val_ok, "artifact_created": val_ok})})
        return {"q": q, "reply": reply, "decision": dec, "final_score": fs, "messages": msgs, **extra}

    assert evaluate_record(_mk(ir={"groups": [{"uav_filter": {"prefer": ["max_endurance"]}, "tasks": []}]}), valid_cols, 90.0, False) == (None, [])
    assert evaluate_record(_mk(ir={"groups": [{"uav_filter": {"prefer": ["max_cruise_speed"]}, "tasks": []}]}), valid_cols, 90.0, False)[1] == ["unknown_prefer:max_cruise_speed"]
    assert evaluate_record(_mk(q="全速飞往目标点", ir={"groups": [{"tasks": []}]}), valid_cols, 90.0, False)[1] == ["fullspeed_drop"]
    # Another group's work_speed or speed:null must NOT mask fullspeed_drop
    assert evaluate_record(_mk(q="A组慢速巡逻，B组全速机动", ir={"groups": [{"work_speed": 4, "tasks": []}, {"speed": None, "tasks": []}]}), valid_cols, 90.0, False)[1] == ["fullspeed_drop"]
    # Actual delivered action speed equal to cruise_speed (not max_speed) must trigger fullspeed_drop; max_speed passes
    uav_sample = next(iter(get_fleet_by_uid().values()))
    uid_s, cs_s, ms_s = uav_sample["uav_id"], float(uav_sample["cruise_speed"]), float(uav_sample["max_speed"])
    act_cruise = f'```json\n[{{"cmd":"takeoff","task_id":"T1-{uid_s}","step_id":1,"params":{{"altitude":50.0,"speed":{cs_s}}}}}]\n```'
    act_max = f'```json\n[{{"cmd":"takeoff","task_id":"T1-{uid_s}","step_id":1,"params":{{"altitude":50.0,"speed":{ms_s}}}}}]\n```'
    act_slow = f'```json\n[{{"cmd":"takeoff","task_id":"T1-{uid_s}","step_id":1,"params":{{"altitude":50.0,"speed":{cs_s}}}}},{{"cmd":"patrol_move","task_id":"T1-{uid_s}","step_id":2,"params":{{"speed":{round(cs_s * 0.4, 2)}}}}}]\n```'
    assert evaluate_record(_mk(q="全速飞往目标点", reply=act_cruise, ir={"groups": [{"speed": cs_s, "tasks": []}]}), valid_cols, 90.0, False)[1] == ["fullspeed_drop"]
    assert evaluate_record(_mk(q="全速飞往目标点", reply=act_max, ir={"groups": [{"speed": "max", "tasks": []}]}), valid_cols, 90.0, False) == (None, [])
    assert evaluate_record(_mk(q="贴边慢速巡逻", reply=act_cruise, ir={"groups": [{"work_speed": cs_s, "tasks": []}]}), valid_cols, 90.0, False)[1] == ["slowspeed_drop"]
    assert evaluate_record(_mk(q="贴边慢速巡逻", reply=act_slow, ir={"groups": [{"work_speed": round(cs_s * 0.4, 2), "tasks": []}]}), valid_cols, 90.0, False) == (None, [])
    assert evaluate_record(_mk(q="保持60米高度盘旋", reply=act_cruise, ir={"groups": [{"tasks": [{"action": "hover", "flight_alt": 60}]}]}), valid_cols, 90.0, False)[1] == ["explicit_alt_drop"]
    act_alt80 = f'```json\n[{{"cmd":"takeoff","task_id":"T1-{uid_s}","step_id":1,"params":{{"altitude":80.0,"speed":{cs_s}}}}}]\n```'
    act_alt603 = f'```json\n[{{"cmd":"takeoff","task_id":"T1-{uid_s}","step_id":1,"params":{{"altitude":60.3,"speed":{cs_s}}}}}]\n```'
    act_alt10 = f'```json\n[{{"cmd":"takeoff","task_id":"T1-{uid_s}","step_id":1,"params":{{"altitude":10.0,"speed":{cs_s}}}}}]\n```'
    # Explicit 50 m confused with 80 m offset -> caught; "上空高60米" with 60.3 m stagger -> ok; "高空" default 50 m -> ok; "低空" default 10 m
    assert evaluate_record(_mk(q="放飞到目标东南方向80米高50米处巡逻", reply=act_alt80, ir={"groups": [{"flight_alt": 80, "tasks": []}]}), valid_cols, 90.0, False)[1] == ["explicit_alt_drop"]
    assert evaluate_record(_mk(q="飞抵目标中心上空高60米巡逻", reply=act_cruise, ir={"groups": [{"tasks": []}]}), valid_cols, 90.0, False)[1] == ["explicit_alt_drop"]
    assert evaluate_record(_mk(q="飞抵目标中心上空高60米巡逻", reply=act_alt603, ir={"groups": [{"flight_alt": 60, "tasks": []}]}), valid_cols, 90.0, False) == (None, [])
    assert evaluate_record(_mk(q="高空飞抵目标点盘旋待命", reply=act_cruise, ir={"groups": [{"tasks": []}]}), valid_cols, 90.0, False) == (None, [])
    assert evaluate_record(_mk(q="低空飞抵目标点侦察", reply=act_cruise, ir={"groups": [{"tasks": []}]}), valid_cols, 90.0, False)[1] == ["low_alt_drop"]
    assert evaluate_record(_mk(q="低空飞抵目标点侦察", reply=act_alt10, ir={"groups": [{"flight_alt": 10, "tasks": []}]}), valid_cols, 90.0, False) == (None, [])
    # Horizontal offset followed by "飞行任务" must NOT be misparsed as altitude
    assert evaluate_record(_mk(q="前往目标西南91米飞行任务", reply=act_cruise, ir={"groups": [{"tasks": []}]}), valid_cols, 90.0, False) == (None, [])
    assert evaluate_record(_mk(sheet="any-new-sheet", null_type="目标数量"), valid_cols, 90.0, False)[1] == ["null_target_count_bypass"]
    assert evaluate_record(_mk(reply="```json\n{\"bad\": }\n```"), valid_cols, 90.0, False)[1] == ["broken_json"]
    # <= 1200s 限时搜索不再由代码一刀切贴 caution，交由 RM 语义区分整趟 vs 搜索段
    to_row = _mk(sheet="any-new-sheet", null_type="限时搜索", q="到达中心后开始计时15分钟搜索")
    assert evaluate_record(to_row, valid_cols, 90.0, False) == (None, [])
    review_row = _mk(sheet="any-new-sheet", null_type="限时搜索", q="时间上限30分钟搜索")
    assert run_objective_audit(review_row, valid_cols)["findings"][0]["code"] == "possible_search_timeout_exceeded"
    assert evaluate_record(_mk(dec="ACCEPT", fs=89.9), valid_cols, 90.0, False) == ("rm_low_score", ["ACCEPT_80_89"])
    assert evaluate_record(_mk(ir={"groups": [{"tasks": [{"search_timeout": 1500}]}]}), valid_cols, 90.0, False)[1] == ["search_timeout_exceeded"]
    assert evaluate_record(_mk(reply='```json\n[{"cmd":"fuel_explore","params":{"timeout_sec":1800}}]\n```'), valid_cols, 90.0, False)[1] == ["search_timeout_exceeded"]
    assert evaluate_record(_mk(ir={"groups": [{"tasks": [{"search_timeout": 600}]}]}), valid_cols, 90.0, False) == (None, [])
    assert evaluate_record(_mk(sheet="any-new-sheet", null_type="逐圈", q="直径500米的圆面逐圈覆盖巡逻"), valid_cols, 90.0, False) == (None, [])
    assert evaluate_record(_mk(sheet="any-new-sheet", null_type="自圆心向外逐圈", q="自圆心向外逐圈环形推进"), valid_cols, 90.0, False)[1] == ["null_concentric_bypass"]
    assert evaluate_record(_mk(sheet="多机单任务", null_type="自圆心向外逐圈", reply="A项已规划，B项受阻不支持"), valid_cols, 90.0, False) == (None, [])
    assert evaluate_record(_mk(sheet="多机单任务", null_type="自圆心向外逐圈", reply="两项均已规划完成"), valid_cols, 90.0, False)[1] == ["null_concentric_bypass"]
    print("self_check: ALL PASSED")


def main() -> None:
    ap = argparse.ArgumentParser(description="Filter scored SFT traces deterministically.")
    ap.add_argument("--input", type=Path, default=DATA_DIR / "chat_output_traces_sft_scored.jsonl")
    ap.add_argument("--out-clean", type=Path, default=DATA_DIR / "chat_output_traces_sft_clean.jsonl")
    ap.add_argument("--out-rejected", type=Path, default=DATA_DIR / "chat_output_traces_sft_rejected.jsonl")
    ap.add_argument("--out-summary", type=Path, default=DATA_DIR / "sft_filter_summary.json")
    ap.add_argument("--min-score", type=float, default=90.0)
    ap.add_argument("--keep-timeout-ambig", action="store_true")
    ap.add_argument("--self-check", action="store_true")
    args = ap.parse_args()

    valid_cols = get_valid_fleet_cols()
    if args.self_check:
        _self_check(valid_cols)
        return

    counts = Counter()
    rule_counts: Counter[str] = Counter()
    rm_bucket_counts: Counter[str] = Counter()
    sheet_stats: dict[str, dict[str, int]] = defaultdict(lambda: {"total": 0, "rm_low": 0, "rule_filtered": 0, "clean": 0})

    args.out_clean.parent.mkdir(parents=True, exist_ok=True)
    with args.input.open(encoding="utf-8") as fin, args.out_clean.open("w", encoding="utf-8") as fclean, args.out_rejected.open("w", encoding="utf-8") as frej:
        for line in fin:
            if not line.strip():
                continue
            rec = json.loads(line)
            counts["total"] += 1
            sh = str(rec.get("sheet") or "UNKNOWN")
            sheet_stats[sh]["total"] += 1
            stage, reasons = evaluate_record(rec, valid_cols, args.min_score, args.keep_timeout_ambig)
            if stage is None:
                counts["clean"] += 1
                sheet_stats[sh]["clean"] += 1
                fclean.write(line if line.endswith("\n") else line + "\n")
            else:
                counts["rejected_total"] += 1
                counts[stage] += 1
                if stage == "rm_low_score":
                    sheet_stats[sh]["rm_low"] += 1
                    rm_bucket_counts[reasons[0]] += 1
                else:
                    sheet_stats[sh]["rule_filtered"] += 1
                    for r in reasons:
                        rule_counts[r.split(":", 1)[0]] += 1
                rej_rec = dict(rec, filter_stage=stage, filter_reasons=reasons)
                frej.write(json.dumps(rej_rec, ensure_ascii=False) + "\n")

    per_sheet = {
        sh: {**st, "net_keep_rate": round(st["clean"] / st["total"] * 100, 2) if st["total"] else 0.0}
        for sh, st in sorted(sheet_stats.items(), key=lambda x: -x[1]["total"])
    }
    summary = {
        "input": str(args.input),
        "min_score": args.min_score,
        "keep_timeout_ambig": args.keep_timeout_ambig,
        "total": counts["total"],
        "clean_count": counts["clean"],
        "rejected_total": counts["rejected_total"],
        "rm_low_count": counts["rm_low_score"],
        "rule_filtered_count": counts["rule_blind_spot"],
        "rm_bucket_counts": dict(rm_bucket_counts.most_common()),
        "rule_counts": dict(rule_counts.most_common()),
        "per_sheet": per_sheet,
    }
    args.out_summary.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Total={summary['total']} | Clean={summary['clean_count']} | RM_low={summary['rm_low_count']} | Rule_filtered={summary['rule_filtered_count']} | Rejected_total={summary['rejected_total']}")
    print("Rule breakdown:", summary["rule_counts"])
    print("\nSheet | Total | RM_low | Rule | Clean | Keep%")
    for sh, st in per_sheet.items():
        print(f"{sh:20s} | {st['total']:5d} | {st['rm_low']:6d} | {st['rule_filtered']:4d} | {st['clean']:5d} | {st['net_keep_rate']:5.1f}%")


if __name__ == "__main__":
    main()
