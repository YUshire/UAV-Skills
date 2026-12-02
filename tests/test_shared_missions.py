"""Unit & end-to-end tests for N-UAV shared missions (2..5 UAVs, boundary segments,
true-circle strips/sectors, task-graph discoverer/stop_condition, candidate filtering/sorting).
"""
from copy import deepcopy
import importlib.util
import json
import math
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from uav_runtime.area_route import LocalFrame, query_area, query_partitioned_area
from uav_runtime.atomic import allocation
from uav_runtime.atomic.common import AtomicError
from uav_runtime.atomic.query import compute as query
from uav_runtime.graph_planner import compute as plan_graph
from uav_runtime.pipeline import compute as run_pipeline
from uav_runtime.seven_geometry import build, costs
from uav_runtime.seven_inputs import prepare_candidates, resolve_jobs

ROOT = Path(__file__).resolve().parents[1]
FC_SCRIPTS = ROOT / "skills/flight-control/scripts"


def _load_fc_module(name):
    spec = importlib.util.spec_from_file_location("_test_shared_" + name, FC_SCRIPTS / (name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


batch_validator = _load_fc_module("submit_queue_batch")
with patch.dict(sys.modules, {"submit_queue_batch": batch_validator}):
    assemble_mod = _load_fc_module("assemble_plan")


def _make_n_uav_allocation_input(n, collaboration_mode="parallel", stagger_s=0.0):
    uids = [f"U{i}" for i in range(1, n + 1)]
    candidates = [
        {"uav_id": uid, "range_budget": 10000.0, "time_budget": 100.0}
        for uid in uids
    ]
    transfer_range = {
        uid: [[None, 100.0], [100.0, None]] for uid in uids
    }
    transfer_time = {}
    for idx, uid in enumerate(uids):
        t = 10.0 + idx * stagger_s
        transfer_time[uid] = [[None, t], [t, None]]
    return {
        "candidates": candidates,
        "jobs": [{"job_id": "J1"}],
        "costs": {
            "reachable": {uid: ["J1"] for uid in uids},
            "transfer_range": transfer_range,
            "transfer_time": transfer_time,
            "work_range": [1000.0],
            "work_time": [100.0],
        },
        "constraints": {
            "required_drones": n,
            "collaboration_mode": collaboration_mode,
            "max_uavs_per_job": n,
        },
    }


class MultiOwnerSolverTests(unittest.TestCase):
    def test_milp_exact_1_over_k_for_2_3_4_5_uavs(self):
        for n in (2, 3, 4, 5):
            with self.subTest(n=n):
                res = allocation.compute(_make_n_uav_allocation_input(n))
                owners = res["owners"]["J1"]
                self.assertEqual(len(owners), n)
                expected_range = 200.0 + 1000.0 / n
                for row in res["assignments"]:
                    self.assertAlmostEqual(row["estimated_range_m"], expected_range, places=2)
                reg = res["solver_result"]["regions"][0]
                self.assertEqual(len(reg["uavs"]), n)
                for pt in reg["patrol_times"]:
                    self.assertAlmostEqual(pt, 100.0 / n, places=2)
                self.assertTrue(reg["overlapping"])
                self.assertIsNotNone(reg["overlap_interval"])

    def test_relay_mode_relaxes_parallel_overlap_waiting_bound(self):
        # 3 UAVs: work = 100/3 = 33.333s.
        # U1 arrives at 10s (time_budget=60s), U2 at 20s (100s), U3 at 55s (160s).
        # Relay mode: U1 uses 10+33.333+10=53.333s <= 60s -> feasible.
        # Parallel mode: U1 must wait until 55+0.001-33.333=21.668s (wait=11.668s), total=65.001s > 60s -> infeasible.
        def make_staggered_req(collab_mode):
            req = _make_n_uav_allocation_input(3, collaboration_mode=collab_mode)
            req["candidates"] = [
                {"uav_id": "U1", "range_budget": 10000.0, "time_budget": 60.0},
                {"uav_id": "U2", "range_budget": 10000.0, "time_budget": 100.0},
                {"uav_id": "U3", "range_budget": 10000.0, "time_budget": 160.0},
            ]
            req["costs"]["transfer_time"] = {
                "U1": [[None, 10.0], [10.0, None]],
                "U2": [[None, 20.0], [20.0, None]],
                "U3": [[None, 55.0], [55.0, None]],
            }
            return req

        with self.assertRaises(AtomicError) as err:
            allocation.compute(make_staggered_req("parallel"))
        self.assertEqual(err.exception.code, "NO_FEASIBLE_ALLOCATION")
        self.assertEqual(err.exception.details["diagnosis"]["binding_constraint"], "SHARED_JOB_TIME_BUDGET")

        relay_res = allocation.compute(make_staggered_req("relay"))
        self.assertEqual(len(relay_res["owners"]["J1"]), 3)
        reg = relay_res["solver_result"]["regions"][0]
        self.assertFalse(reg["overlapping"])
        self.assertIsNone(reg["overlap_interval"])


class SharedGeometryAndFlightControlTests(unittest.TestCase):
    def test_circle_and_rectangle_boundary_segments_and_fc_validation(self):
        center_lon, center_lat = 121.5, 25.0
        frame = LocalFrame(center_lon, center_lat)

        # Circular boundary across 2, 3, 4, 5 UAVs and 1/2/3 laps, cw/ccw
        for count, laps, direction in ((2, 1, "ccw"), (3, 2, "cw"), (4, 3, "ccw"), (5, 1, "cw")):
            with self.subTest(shape="circle", count=count, laps=laps, direction=direction):
                radius = 100.0
                full_args = SimpleNamespace(
                    center_lon=center_lon, center_lat=center_lat, center_alt=0.0,
                    flight_alt=50.0, shape="circle", radius=radius, length=None, width=None,
                    lane=2.0, mode="boundary", entry_side="south", direction=direction,
                )
                full_len = query_area(full_args)["path_length"]
                seg_lengths = []
                for idx in range(count):
                    part = query_partitioned_area(full_args, idx, count, "boundary_segment", laps=laps)
                    wps = part["waypoints"]
                    self.assertGreaterEqual(len(wps), 2)
                    for wp in wps:
                        x, y = frame.to_xy(wp["longitude"], wp["latitude"])
                        self.assertAlmostEqual(math.hypot(x, y), radius, delta=1e-2)
                    seg_lengths.append(part["path_length"])
                self.assertAlmostEqual(sum(seg_lengths), full_len * laps, delta=max(2.0, 0.02 * full_len * laps))

        # Rectangular boundary across 2, 3, 4, 5 UAVs: strictly on outer perimeter, never crossing interior
        length, width = 120.0, 80.0
        hx, hy = length / 2.0, width / 2.0
        for count, laps in ((2, 1), (3, 2), (5, 1)):
            with self.subTest(shape="rectangle", count=count, laps=laps):
                rect_args = SimpleNamespace(
                    center_lon=center_lon, center_lat=center_lat, center_alt=0.0,
                    flight_alt=50.0, shape="rectangle", length=length, width=width, radius=None,
                    lane=2.0, mode="boundary", entry_side="west", direction="ccw",
                )
                seg_lengths = []
                for idx in range(count):
                    part = query_partitioned_area(rect_args, idx, count, "boundary_segment", laps=laps)
                    for wp in part["waypoints"]:
                        x, y = frame.to_xy(wp["longitude"], wp["latitude"])
                        on_edge = min(abs(abs(x) - hx), abs(abs(y) - hy))
                        self.assertLess(on_edge, 1e-2, f"Waypoint {(x, y)} enters interior")
                        self.assertLessEqual(abs(x), hx + 1e-2)
                        self.assertLessEqual(abs(y), hy + 1e-2)
                    seg_lengths.append(part["path_length"])
                self.assertAlmostEqual(sum(seg_lengths), 2 * (length + width) * laps, delta=1.5)

    def test_circle_strip_and_sector_coverage_and_fc_validation(self):
        center_lon, center_lat = 121.5, 25.0
        frame = LocalFrame(center_lon, center_lat)
        radius = 150.0

        # True-circle strip partition (5 UAVs, entry from east)
        strip_args = SimpleNamespace(
            center_lon=center_lon, center_lat=center_lat, center_alt=0.0,
            flight_alt=50.0, shape="circle", radius=radius, length=None, width=None,
            lane=30.0, mode="coverage", entry_side="east", direction="ccw",
        )
        for idx in range(5):
            part = query_partitioned_area(strip_args, idx, 5, "circle_strip")
            self.assertGreaterEqual(len(part["waypoints"]), 2)
            for wp in part["waypoints"]:
                x, y = frame.to_xy(wp["longitude"], wp["latitude"])
                self.assertLessEqual(math.hypot(x, y), radius + 1e-2)

        # 3-UAV 120-degree sector partition
        sector_args = SimpleNamespace(
            center_lon=center_lon, center_lat=center_lat, center_alt=0.0,
            flight_alt=50.0, shape="circle", radius=radius, length=None, width=None,
            lane=30.0, mode="coverage", entry_side=None, direction="ccw",
        )
        alpha = math.tau / 3.0
        for idx in range(3):
            part = query_partitioned_area(sector_args, idx, 3, "circle_sector")
            self.assertGreaterEqual(len(part["waypoints"]), 2)
            mid_ang = (idx + 0.5) * alpha
            for wp in part["waypoints"]:
                x, y = frame.to_xy(wp["longitude"], wp["latitude"])
                r_xy = math.hypot(x, y)
                self.assertLessEqual(r_xy, radius + 1e-2)
                if r_xy > 1e-2:
                    ang = math.atan2(y, x) % math.tau
                    delta = abs((ang - mid_ang + math.pi) % math.tau - math.pi)
                    self.assertLessEqual(delta, alpha / 2.0 + 1e-3)

    def test_circle_sector_search_and_circle_boundary_patrol_assemble_valid(self):
        # Verify full costs -> allocate -> build -> assemble_plan (including dry-run submit_queue_batch)
        candidates = prepare_candidates({"uav_ids": ["UAV-377", "UAV-378", "UAV-162"]})["candidates"]
        places = query({"entity": "places"})["places"]
        jobs = resolve_jobs({
            "places": places,
            "jobs": [
                {"job_id": "J1", "place": "基隆七堵野战防御阵地", "shape": "circle",
                 "radius": 150, "task_type": "search", "path_mode": "coverage", "partition_mode": "sector"},
            ],
        })["jobs"]
        est = costs({"candidates": candidates, "jobs": jobs, "ordered": False})
        alloc = allocation.compute({
            "candidates": est["candidates"], "jobs": est["jobs"], "costs": est["costs"],
            "constraints": est["constraints"],
            "extra_constraints": {"required_drones": 3},
        })
        plan = build({"cost_estimate": est, "allocation": alloc, "step_metrics": True})
        actions = assemble_mod.compute({"plan": plan})
        self.assertTrue(actions["validated"])
        self.assertEqual(len(actions["participants"]), 3)
        for p in actions["participants"]:
            cmds = [a["cmd"] for a in p["raw_batch"]]
            self.assertIn("patrol_move", cmds)
            self.assertNotIn("fuel_explore", cmds)


class TaskGraphSharedTests(unittest.TestCase):
    def test_3_uav_shared_search_with_discoverer_and_stop_condition(self):
        res = plan_graph({
            "uav_ids": ["UAV-388", "UAV-129", "UAV-270"],
            "constraints": {"required_drones": 3},
            "nodes": [
                {"id": "S1", "action": "search",
                 "job": {"center_lon": 118.2345, "center_lat": 24.4321,
                         "shape": "rectangle", "length": 57, "width": 62, "search_timeout": 120},
                 "params": {"targets": ["军绿色装甲车"]}},
                {"id": "T1", "action": "track", "actor_mode": "discoverer",
                 "params": {"target": "军绿色装甲车", "stop_condition": "target_out_of_region"}},
            ],
            "edges": [{"from": "S1", "to": "T1", "on": "found"}],
        })
        self.assertEqual(res["planning_status"], "CONDITIONAL", res["reply"])
        found_branch = next(s for s in res["scenarios"] if s["events"]["S1"] == "found")
        codes = {p["code"] for p in found_branch["pending"]}
        self.assertIn("RUNTIME_DISCOVERER", codes)
        self.assertIn("RUNTIME_STOP_CONDITION", codes)
        self.assertNotIn("NEEDS_EXECUTOR", codes)
        self.assertNotIn("NEEDS_DURATION", codes)
        self.assertTrue(found_branch["geometry_actions"]["validated"])
        self.assertEqual(len(found_branch["synthesized_actions"]), 3)
        self.assertIn("由发现目标的执行机", res["reply"])
        self.assertIn("target_out_of_region", res["reply"])

    def test_5_uav_circle_boundary_search_with_report_reuses_segments(self):
        res = plan_graph({
            "uav_ids": ["UAV-371", "UAV-056", "UAV-070", "UAV-258", "UAV-326"],
            "constraints": {"required_drones": 5},
            "nodes": [
                {"id": "S1", "action": "search",
                 "job": {"place": "新北中和导弹保养分厂", "shape": "circle",
                         "radius": 100, "path_mode": "boundary", "laps": 1, "search_timeout": 180},
                 "params": {"targets": ["正在燃烧的装甲车"]}},
                {"id": "R1", "action": "report", "actor_mode": "discoverer",
                 "params": {"description": "发现后立即报告位置"}},
            ],
            "edges": [{"from": "S1", "to": "R1", "on": "found"}],
        })
        self.assertIn(res["planning_status"], ("PLANNED", "CONDITIONAL"), res["reply"])
        found_branch = next(s for s in res["scenarios"] if s["events"]["S1"] == "found")
        self.assertTrue(found_branch["geometry_actions"]["validated"])
        self.assertEqual(len(found_branch["geometry_plan"]["assignments"]), 5)
        for row in found_branch["geometry_plan"]["assignments"]:
            patrol_steps = [st for st in row["steps"] if st["type"] == "search"]
            self.assertEqual(len(patrol_steps), 1)
            # Each of the 5 UAVs covers ~1/5 of 2*pi*100 = ~125.7m
            self.assertLess(patrol_steps[0]["estimated_range_m"], 150.0)


class CandidateFilterAndSortTests(unittest.TestCase):
    def test_filter_and_sort_by_metrics_and_top_k(self):
        #澎湖拱北山防空雷达站 approx center (query from geo_library)
        place = query({"entity": "places", "name": "澎湖拱北山防空雷达站"})["places"][0]
        lon, lat = place["longitude"], place["latitude"]

        vtol = prepare_candidates({
            "center_lon": lon, "center_lat": lat,
            "takeoff_mode": "vtol", "sort_by": "battery_level", "top_k": 4,
        })
        self.assertEqual(len(vtol["candidates"]), 4)
        bats = [c["battery_level"] for c in vtol["candidates"]]
        self.assertEqual(bats, sorted(bats, reverse=True))

        # Check uav_model="VTOL" strictly keeps VTOL models
        vtol_only = prepare_candidates({
            "center_lon": lon, "center_lat": lat,
            "uav_model": "VTOL", "sort_by": "max_altitude", "top_k": 3,
        })
        self.assertTrue(all(c["uav_model"] == "VTOL" for c in vtol_only["candidates"]))
        alts = [c["max_altitude"] for c in vtol_only["candidates"]]
        self.assertEqual(alts, sorted(alts, reverse=True))

        # Check uav_series="轻型" filtering strictly returns 轻型 UAVs, and missing series raises NO_CANDIDATE
        light = prepare_candidates({"center_lon": lon, "center_lat": lat, "uav_series": "轻型"})
        self.assertGreater(len(light["candidates"]), 0)
        self.assertTrue(all(c["uav_series"] == "轻型" for c in light["candidates"]))

        with self.assertRaises(AtomicError) as err:
            prepare_candidates({"center_lon": lon, "center_lat": lat, "uav_series": "不存在系列"})
        self.assertEqual(err.exception.code, "NO_CANDIDATE")


class RealCaseEndToEndSmokeTests(unittest.TestCase):
    def test_real_shared_task_2_3_4_5_uav_pipelines(self):
        # Case 31 (2-UAV circle coverage), Case 81 (3-UAV circle sector coverage),
        # Case 51 (3-UAV rect boundary 2-lap relay), Case 128 (4-UAV VTOL circle boundary 3-lap relay 60m),
        # Case 151 (5-UAV rect boundary)
        all_places = {p["region_name"]: p for p in query({"entity": "places"})["places"]}
        p128 = all_places["新北林口下福弹药库"]
        cases = [
            (2, {"uav_ids": ["UAV-053", "UAV-123"]},
             {"job_id": "J1", "place": "屏东恒春空军靶场阵地", "shape": "circle", "radius": 400, "task_type": "patrol", "path_mode": "coverage"},
             {"required_drones": 2}, {}),
            (3, {"uav_ids": ["UAV-377", "UAV-378", "UAV-162"]},
             {"job_id": "J1", "place": "基隆七堵野战防御阵地", "shape": "circle", "radius": 150, "task_type": "patrol", "path_mode": "coverage", "partition_mode": "sector"},
             {"required_drones": 3}, {}),
            (3, {"uav_ids": ["UAV-125", "UAV-355", "UAV-357"]},
             {"job_id": "J1", "place": "高雄桥头野战防御阵地", "shape": "rectangle", "length": 400, "width": 300, "task_type": "patrol", "path_mode": "boundary", "laps": 2},
             {"required_drones": 3, "collaboration_mode": "relay"}, {}),
            (4, {"center_lon": p128["longitude"], "center_lat": p128["latitude"], "uav_model": "VTOL", "sort_by": "battery_level", "top_k": 4, "flight_alt": 60},
             {"job_id": "J1", "place": "新北林口下福弹药库", "shape": "circle", "radius": 150, "task_type": "patrol", "path_mode": "boundary", "laps": 3},
             {"required_drones": 4, "collaboration_mode": "relay"}, {"flight_alt": 60}),
            (5, {"uav_ids": ["UAV-270", "UAV-077", "UAV-129", "UAV-362", "UAV-335"]},
             {"job_id": "J1", "place": "金门金湖料罗海军码头", "shape": "rectangle", "length": 91, "width": 79, "task_type": "patrol", "path_mode": "boundary", "laps": 1},
             {"required_drones": 5}, {}),
        ]
        for expected_n, fleet_in, job_spec, extra_c, extra_costs in cases:
            with self.subTest(uavs=expected_n, place=job_spec["place"]):
                res = run_pipeline({
                    "steps": [
                        {"id": "fleet", "script": "skills/data-query/scripts/prepare_candidates.py",
                         "input": fleet_in},
                        {"id": "regions", "script": "skills/spatial-compute/scripts/resolve_jobs.py",
                         "input": {"jobs": [job_spec], "places": [all_places[job_spec["place"]]]}},
                        {"id": "costs", "script": "skills/trajectory-generation/scripts/planning_routes.py",
                         "input": {"operation": "costs",
                                   "candidates": {"ref_step": "fleet", "select": "/data/candidates"},
                                   "jobs": {"ref_step": "regions", "select": "/data/jobs"},
                                   "ordered": False, **extra_costs}},
                        {"id": "allocation", "script": "skills/mission-orchestration/scripts/allocate.py",
                         "input": {"candidates": {"ref_step": "costs", "select": "/data/candidates"},
                                   "jobs": {"ref_step": "costs", "select": "/data/jobs"},
                                   "costs": {"ref_step": "costs", "select": "/data/costs"},
                                   "constraints": {"ref_step": "costs", "select": "/data/constraints"},
                                   "extra_constraints": extra_c}},
                        {"id": "routes", "script": "skills/trajectory-generation/scripts/planning_routes.py",
                         "input": {"operation": "build",
                                   "cost_estimate": {"ref_step": "costs"},
                                   "allocation": {"ref_step": "allocation"}}},
                        {"id": "actions", "script": "skills/flight-control/scripts/assemble_plan.py",
                         "input": {"plan": {"ref_step": "routes"}}},
                    ]
                })
                self.assertEqual(res["status"], "OK", res)
                self.assertTrue(res["summary"]["validated"], res)
                self.assertEqual(len(res["summary"]["participants"]), expected_n)

    def test_audit_regressions_timing_range_sectors_and_user_shape_null_dims(self):
        all_places = {p["region_name"]: p for p in query({"entity": "places"})["places"]}

        # 1. #4 (case_id=64): 3-UAV boundary search must not charge 1200s or peer wait to UAV-391.
        r64 = plan_graph({
            "uav_ids": ["UAV-326", "UAV-391", "UAV-378"],
            "constraints": {"required_drones": 3, "collaboration_mode": "relay"},
            "nodes": [
                {"id": "S1", "action": "search",
                 "job": {"place": "台北内政部警政署民防指挥所", "shape": "rectangle",
                         "length": 300, "width": 200, "path_mode": "boundary", "laps": 1},
                 "params": {"targets": ["带天线的装甲车"]}},
                {"id": "R1", "action": "report", "actor_mode": "discoverer",
                 "params": {"description": "记录目标位置"}},
            ],
            "edges": [{"from": "S1", "to": "R1", "on": "found"}],
        })
        self.assertEqual(len(r64["scenarios"]), 2)  # found + not_found (timeout collapsed)
        for sc in r64["scenarios"]:
            self.assertFalse(any(p["code"] == "TIME_RESERVATION" for p in sc["pending"]), sc["pending"])

        # 2. #5 (case_id=68): 3-UAV shared fuel_explore must not charge UAV-231's finish clock to UAV-292.
        r68 = plan_graph({
            "uav_ids": ["UAV-394", "UAV-292", "UAV-231"],
            "constraints": {"required_drones": 3, "collaboration_mode": "relay"},
            "nodes": [
                {"id": "S1", "action": "search",
                 "job": {"place": "澎湖白沙战备补给码头", "shape": "rectangle",
                         "length": 500, "width": 100, "entry_side": "east"},
                 "params": {"targets": ["装甲车"]}},
                {"id": "T1", "action": "track", "actor_mode": "discoverer",
                 "params": {"target": "装甲车", "stop_condition": "target_out_of_region"}},
            ],
            "edges": [{"from": "S1", "to": "T1", "on": "found"}],
        })
        self.assertEqual(len(r68["scenarios"]), 2)
        for sc in r68["scenarios"]:
            b292 = next(b for b in sc["aircraft_budgets"] if b["uav_id"] == "UAV-292")
            self.assertLess(b292["reserved_airborne_time_s"], b292["time_budget_s"] + 1e-6)

        # 3. #15 (case_id=210) & case_id=259: mid-mission return range budgets must not false-fail.
        r210 = plan_graph({
            "return_to_home": True,
            "nodes": [
                {"id": "M1", "action": "transit", "uav_id": "UAV-371",
                 "params": {"lon": 121.39475, "lat": 25.148312}},
                {"id": "R1", "action": "return", "uav_id": "UAV-371"},
                {"id": "S1", "action": "search", "uav_id": "UAV-371",
                 "job": {"name": "台北北投军事保密通信站", "center_lon": 121.5035, "center_lat": 25.124188,
                         "shape": "rectangle", "length": 150, "width": 100, "path_mode": "coverage"}},
            ],
            "edges": [{"from": "M1", "to": "R1", "on": "completed"}, {"from": "R1", "to": "S1", "on": "completed"}],
        })
        self.assertEqual(r210["planning_status"], "PLANNED", r210["reply"])
        self.assertAlmostEqual(r210["scenarios"][0]["synthesized_actions"]["UAV-371"]["estimated_range_m"], 26092.138, delta=0.5)

        r259 = plan_graph({
            "return_to_home": True,
            "nodes": [
                {"id": "T1", "action": "transit", "uav_id": "UAV-303",
                 "params": {"lon": 120.544288, "lat": 24.070687}},
                {"id": "R1", "action": "return", "uav_id": "UAV-303"},
                {"id": "P1", "action": "patrol", "uav_id": "UAV-303",
                 "job": {"name": "台中乌日成功岭野战步兵营", "center_lon": 120.6125, "center_lat": 24.112875,
                         "shape": "circle", "radius": 175, "path_mode": "boundary", "laps": 1}},
            ],
            "edges": [{"from": "T1", "to": "R1", "on": "completed"}, {"from": "R1", "to": "P1", "on": "completed"}],
        })
        self.assertEqual(r259["planning_status"], "PLANNED", r259["reply"])

        # 4. #10 (case_id=133): 4-UAV small circle (R=38m) auto-switches from degenerate 1-line strip to sectors.
        p133 = all_places["新北土城弹药库分库"]
        r133 = run_pipeline({
            "steps": [
                {"id": "fleet", "script": "skills/data-query/scripts/prepare_candidates.py",
                 "input": {"uav_ids": ["UAV-056", "UAV-073", "UAV-258", "UAV-326"]}},
                {"id": "regions", "script": "skills/spatial-compute/scripts/resolve_jobs.py",
                 "input": {"jobs": [{"job_id": "J1", "center_lon": p133["longitude"], "center_lat": p133["latitude"],
                                     "shape": "circle", "radius": 38, "task_type": "patrol", "path_mode": "coverage"}]}},
                {"id": "costs", "script": "skills/trajectory-generation/scripts/planning_routes.py",
                 "input": {"operation": "costs", "candidates": {"ref_step": "fleet", "select": "/data/candidates"},
                           "jobs": {"ref_step": "regions", "select": "/data/jobs"}, "ordered": False}},
                {"id": "allocation", "script": "skills/mission-orchestration/scripts/allocate.py",
                 "input": {"candidates": {"ref_step": "costs", "select": "/data/candidates"},
                           "jobs": {"ref_step": "costs", "select": "/data/jobs"},
                           "costs": {"ref_step": "costs", "select": "/data/costs"},
                           "constraints": {"ref_step": "costs", "select": "/data/constraints"},
                           "extra_constraints": {"required_drones": 4, "collaboration_mode": "relay"}}},
                {"id": "routes", "script": "skills/trajectory-generation/scripts/planning_routes.py",
                 "input": {"operation": "build", "cost_estimate": {"ref_step": "costs"}, "allocation": {"ref_step": "allocation"}}},
                {"id": "actions", "script": "skills/flight-control/scripts/assemble_plan.py",
                 "input": {"plan": {"ref_step": "routes"}}},
            ]
        })
        self.assertEqual(r133["status"], "OK", r133)
        for p in r133["summary"]["participants"]:
            pm = next(a for a in p["actions"] if a["cmd"] == "patrol_move")
            self.assertGreaterEqual(pm["params"]["waypoints"]["count"], 4)

        # 5. Requirement [2]: explicit user shape overrides registry when sized, and raises MISSING_PARAMETER when unsized.
        reg_place = all_places["彰化员林地下兵备掩体"]  # registered rectangle 250x350
        ov = resolve_jobs({"places": [reg_place], "jobs": [
            {"job_id": "J1", "place": "彰化员林地下兵备掩体", "shape": "circle", "radius": 80}
        ]})["jobs"][0]
        self.assertEqual((ov["shape"], ov["radius"], ov["area_source"]), ("circle", 80.0, "user"))
        reg_default = resolve_jobs({"places": [reg_place], "jobs": [
            {"job_id": "J1", "place": "彰化员林地下兵备掩体"}
        ]})["jobs"][0]
        self.assertEqual((reg_default["shape"], reg_default["length"], reg_default["width"], reg_default["area_source"]),
                         ("rectangle", 250.0, 350.0, "registry"))
        for bad_job in (
            {"job_id": "J1", "place": "彰化员林地下兵备掩体", "shape": "rectangle"},
            {"job_id": "J1", "place": "彰化员林地下兵备掩体", "shape": "rectangle", "length": None, "width": None},
            {"job_id": "J1", "place": "彰化员林地下兵备掩体", "shape": "circle"},
            {"job_id": "J1", "place": "彰化员林地下兵备掩体", "shape": "circle", "radius": None},
        ):
            with self.assertRaises(AtomicError) as err:
                resolve_jobs({"places": [reg_place], "jobs": [bad_job]})
            self.assertEqual(err.exception.code, "MISSING_PARAMETER")


if __name__ == "__main__":
    unittest.main()
