"""Behavioral checks for complex planning; uses only offline records and geometry."""
import unittest

from uav_runtime.atomic.common import AtomicError
from uav_runtime.graph_planner import _reply, compute
from uav_runtime.task_graph import validate, scenarios


def area(nid="S1", uid="UAV-016", action="patrol", **job):
    return {"id": nid, "action": action, "uav_id": uid,
            "job": dict(center_lon=121.442057, center_lat=25.239462,
                        shape="rectangle", length=12, width=8, **job)}


def graph(*nodes, edges=(), **kwargs):
    return dict(nodes=list(nodes), edges=list(edges), **kwargs)


class GraphContractTests(unittest.TestCase):
    def test_patrol_summary_follows_path_mode(self):
        request = graph(area("A", path_mode="coverage"), area("B", path_mode="boundary", laps=2))
        reply = _reply(validate(request), [], "PLANNED", request)
        lines = reply.splitlines()
        self.assertIn("覆盖巡逻", lines[1])
        self.assertIn("边界巡逻", lines[2])
        self.assertIn("2圈", lines[2])

    def test_cycle_rejected(self):
        with self.assertRaises(AtomicError):
            validate(graph(area("A"), area("B"), edges=[{"from":"A","to":"B"}, {"from":"B","to":"A"}]))

    def test_mutually_exclusive_results(self):
        g = validate(graph(area("A", action="search"), area("B"), area("C"),
                           edges=[{"from":"A","to":"B","on":"found"},
                                  {"from":"A","to":"C","on":"not_found"}]))
        variants = scenarios(g)
        self.assertEqual(len(variants), 3)
        self.assertFalse(any({"B", "C"} <= set(v["active"]) for v in variants))
        self.assertEqual(next(v for v in variants if v["events"]["A"] == "timeout")["active"], ["A"])

    def test_target_reference_requires_found_gate(self):
        b = {"id":"B","action":"search","uav_id":"UAV-254",
             "job":{"center_from":{"from_step":"A","field":"target_position"},"shape":"circle","radius":5}}
        with self.assertRaises(AtomicError):
            scenarios(validate(graph(area("A", action="search"), b, edges=[{"from":"A","to":"B"}])))

    def test_impossible_join_rejected(self):
        with self.assertRaises(AtomicError):
            scenarios(validate(graph(area("A", action="search"), area("B"),
                               edges=[{"from":"A","to":"B","on":"found"},
                                      {"from":"A","to":"B","on":"not_found"}])))

    def test_observed_branch_prunes_counterfactuals(self):
        g = validate(graph(area("A", action="search"), area("B", action="search"),
                           edges=[{"from":"A","to":"B","on":"found"}]))
        variants = scenarios(g, {"B":"found"})
        self.assertEqual(len(variants), 1)
        self.assertEqual(variants[0]["events"], {"A":"found", "B":"found"})

    def test_unbounded_repeat_rejected(self):
        with self.assertRaises(AtomicError):
            validate(graph(area(), repeat="until_found"))

    def test_invalid_dynamic_region_not_silently_deferred(self):
        b = {"id":"B","action":"search","job":{"center_from":{"from_step":"A","field":"target_position"},"shape":"circle"}}
        with self.assertRaises(AtomicError):
            validate(graph(area("A", action="search"), b, edges=[{"from":"A","to":"B","on":"found"}]))

    def test_unknown_parameter_not_silently_dropped(self):
        b = {"id":"B","action":"track","params":{"custom_speed":100}}
        with self.assertRaises(AtomicError):
            validate(graph(b))


class NumericPlanningTests(unittest.TestCase):
    def test_50_and_100_metre_patrols_assemble(self):
        for height in (50, 100):
            with self.subTest(height=height):
                result = compute(graph(area(), flight_alt=height))
                self.assertEqual(result["planning_status"], "PLANNED", result["reply"])
                scenario = result["scenarios"][0]
                self.assertTrue(scenario["geometry_actions"]["validated"])
                self.assertEqual(scenario["geometry_plan"]["assignments"][0]["flight_alt"], height)
                self.assertFalse(result["submitted"])
                self.assertFalse(result["whole_mission_budget_complete"])
                summary = result["_summary"]
                self.assertIsInstance(summary["show_actions"], bool)
                compact = summary["scenarios"][0]
                self.assertEqual(compact["planning_status"], scenario["planning_status"])
                self.assertTrue(compact["actions_validated"])
                row = compact["assignments"][0]
                planned = scenario["geometry_plan"]["assignments"][0]
                self.assertEqual(row["uav_id"], planned["uav_id"])
                self.assertEqual(row["estimated_range_m"], planned["estimated_range_m"])
                self.assertEqual(row["range_budget_m"], planned["range_budget"])
                self.assertIn("takeoff_to_jobs_m", row)

    def test_aircraft_altitude_limit_still_applies(self):
        with self.assertRaises(AtomicError) as error:
            compute(graph(area(), flight_alt=2501))
        self.assertEqual(error.exception.code, "CANDIDATE_EXCLUDED")

    def test_unspecified_ending_returns_home_by_default(self):
        def endings(**kwargs):
            result = compute(graph(area(), flight_alt=50, **kwargs))
            return [a["cmd"] for a in result["_summary"]["scenarios"][0]["assignments"][0]["actions"]]

        self.assertEqual(endings()[-1], "land")
        self.assertEqual(endings(return_to_home=False)[-1], "hover")

        # 末节点本身为 hover 且未显式传 return_to_home 时，自动不追加返航与 land
        hover_res = compute({
            "uav_ids": ["UAV-303"],
            "nodes": [
                {"id": "M1", "action": "transit", "uav_id": "UAV-303", "params": {"target": "测试点", "description": "飞往(120.677814,24.100945)"}},
                {"id": "H1", "action": "hover", "uav_id": "UAV-303", "params": {"description": "到达后原地盘旋待命"}},
            ],
            "edges": [{"from": "M1", "to": "H1", "on": "completed"}],
        })
        hover_cmds = [a["cmd"] for a in hover_res["_summary"]["scenarios"][0]["assignments"][0]["actions"]]
        self.assertEqual(hover_cmds, ["arm", "takeoff", "follow_path", "hover"])

    def test_cross_aircraft_dependency_is_scheduled(self):
        b = area("B", "UAV-254")
        # Both aircraft are registered near this site.
        result = compute(graph(area("A"), b, edges=[{"from":"A","to":"B"}]))
        scenario = result["scenarios"][0]
        self.assertEqual(result["planning_status"], "PLANNED", result["reply"])
        a, b = scenario["timeline"]
        self.assertGreaterEqual(b["start_s"], a["finish_s"])

    def test_independent_aircraft_can_start_in_parallel(self):
        result = compute(graph(area("A"), area("B", "UAV-254")))
        scenario = result["scenarios"][0]
        self.assertEqual(result["planning_status"], "PLANNED", result["reply"])
        self.assertEqual([n["start_s"] for n in scenario["timeline"]], [0, 0])

    def test_same_aircraft_resource_serialization(self):
        result = compute(graph(area("A"), area("B")))
        scenario = result["scenarios"][0]
        a, b = scenario["timeline"]
        self.assertGreaterEqual(b["start_s"], a["finish_s"])
        self.assertIn({"from":"A","to":"B","uav_id":"UAV-016"}, scenario["resource_edges"])

    def test_unknown_target_preserved_not_substituted_with_region_center(self):
        target = {"from_step":"A","field":"target_position"}
        b = {"id":"B","action":"search","uav_id":"UAV-254", "job":{"center_from":target,"shape":"circle","radius":5}}
        result = compute(graph(area("A", action="search", search_timeout=30), b,
                               edges=[{"from":"A","to":"B","on":"found"}]))
        found = next(v for v in result["scenarios"] if v["events"]["A"] == "found")
        self.assertEqual(result["planning_status"], "CONDITIONAL", result["reply"])
        self.assertEqual([j["job_id"] for j in found["geometry_plan"]["jobs"]], ["A"])
        self.assertTrue(any(p.get("node_id") == "B" for p in found["pending"]))
        self.assertEqual(result["graph"]["nodes"][1]["job"]["center_from"], target)

    def test_bound_target_can_be_planned(self):
        b = {"id":"B","action":"search","uav_id":"UAV-254",
             "job":{"center_from":{"from_step":"A","field":"target_position"},"shape":"circle","radius":5,"search_timeout":30}}
        result = compute(graph(area("A", action="search", search_timeout=30), b,
                               edges=[{"from":"A","to":"B","on":"found"}], observed_events={"A":"found"},
                               runtime_bindings={"A":{"target_position":{"longitude":121.4421,"latitude":25.2395}}}))
        self.assertEqual(len(result["scenarios"]), 1)
        self.assertEqual([j["job_id"] for j in result["scenarios"][0]["geometry_plan"]["jobs"]], ["A", "B"])

    def test_video_and_custom_tracking_preserved(self):
        video = {"id":"V","action":"record_start","uav_id":"UAV-016","params":{"until_step":"T"}}
        tracking = {"id":"T","action":"track","uav_id":"UAV-016","params":{"duration_s":360}}
        result = compute(graph(area("A", action="search", search_timeout=30), video, tracking,
                               edges=[{"from":"A","to":"V","on":"found"},{"from":"V","to":"T"}]))
        found = next(v for v in result["scenarios"] if v["events"]["A"] == "found")
        self.assertIn("开启录像", result["reply"])
        self.assertIn("持续360秒", result["reply"])
        self.assertEqual(found["timeline"][-1]["duration_s"], 360)
        self.assertFalse(result["execution_contract"]["flatten_to_legacy_queue"])

    def test_deadline_detects_climb_and_return_not_just_horizontal_cost(self):
        result = compute(graph(area(), flight_alt=100, max_duration_s=10))
        scenario = result["scenarios"][0]
        self.assertLess(scenario["geometry_plan"]["assignments"][0]["estimated_time_s"], 10)
        self.assertEqual(result["planning_status"], "INFEASIBLE")
        self.assertTrue(any(v["code"] == "MISSION_DEADLINE" for v in scenario["violations"]))

    def test_long_tracking_counts_against_time_budget(self):
        tracking = {"id":"T","action":"track","uav_id":"UAV-016","params":{"duration_s":10000}}
        result = compute(graph(area("A"), tracking, edges=[{"from":"A","to":"T"}]))
        self.assertEqual(result["planning_status"], "INFEASIBLE", result["reply"])
        self.assertTrue(any(v["code"] == "TIME_BUDGET" for v in result["scenarios"][0]["violations"]))

    def test_search_timeout_reservation_is_not_proof_of_impossibility(self):
        result = compute(graph(area(action="search", search_timeout=100000)))
        self.assertEqual(result["planning_status"], "CONDITIONAL", result["reply"])
        self.assertTrue(any(p["code"] == "TIME_RESERVATION" for p in result["scenarios"][0]["pending"]))
        self.assertTrue(any(p["code"] == "TIME_RESERVATION"
                            for p in result["_summary"]["scenarios"][0]["pending"]))

    def test_dynamic_job_count_is_not_applied_to_only_the_known_prefix(self):
        b = {"id":"B","action":"search","uav_id":"UAV-254",
             "job":{"center_from":{"from_step":"A","field":"target_position"},"shape":"circle","radius":5}}
        result = compute(graph(area("A", action="search", search_timeout=30), b,
                               edges=[{"from":"A","to":"B","on":"found"}], constraints={"required_drones":2},
                               observed_events={"A":"found"}))
        found = result["scenarios"][0]
        self.assertEqual(result["planning_status"], "CONDITIONAL", result["reply"])
        self.assertTrue(any(p["code"] == "DEFERRED_FLEET_COUNT" for p in found["pending"]))

    def test_route_does_not_skip_a_disconnected_tracking_step(self):
        tracking = {"id":"T","action":"track","uav_id":"UAV-016","params":{"duration_s":30}}
        result = compute(graph(tracking, area("P")))
        self.assertEqual(result["planning_status"], "CONDITIONAL", result["reply"])
        self.assertIsNone(result["scenarios"][0]["geometry_plan"])

    def test_common_prefix_altitude_does_not_change_between_results(self):
        b = {"id":"B","action":"search","uav_id":"UAV-016",
             "job":{"center_from":{"from_step":"A","field":"target_position"},"shape":"circle","radius":5}}
        result = compute(graph(area("A", uid="UAV-254", action="search", search_timeout=30), b,
                               edges=[{"from":"A","to":"B","on":"found"}], flight_alt=100))
        heights = [next(a["flight_alt"] for a in v["geometry_plan"]["assignments"] if a["uav_id"] == "UAV-254")
                   for v in result["scenarios"]]
        self.assertEqual(heights, [100.3, 100.3])

    def test_common_prefix_auto_executor_does_not_depend_on_unknown_result(self):
        a = area("A", action="search", search_timeout=30)
        a.pop("uav_id")
        result = compute(graph(a, area("B", "UAV-254"), uav_ids=["UAV-016", "UAV-254"],
                               edges=[{"from":"A","to":"B","on":"found"}]))
        owners = [tuple(v["actors"]["A"]) for v in result["scenarios"]]
        self.assertEqual(len(set(owners)), 1)

    def test_known_coordinate_transit_computes_range_and_battery(self):
        result = compute({
            "uav_ids": ["UAV-258"],
            "return_to_home": False,
            "nodes": [
                {"id": "T1", "action": "transit", "uav_id": "UAV-258",
                 "params": {"target": "台北文山景美军事看守所营区", "description": "飞往(121.548125,24.997625)"}},
                {"id": "H1", "action": "hover", "uav_id": "UAV-258"},
            ],
            "edges": [{"from": "T1", "to": "H1", "on": "completed"}],
        })
        self.assertEqual(result["planning_status"], "PLANNED", result["reply"])
        row = result["_summary"]["scenarios"][0]["assignments"][0]
        self.assertGreater(row["estimated_range_m"], 0)
        self.assertIsNotNone(row["estimated_battery_after"])
        self.assertEqual([a["cmd"] for a in row["actions"]], ["arm", "takeoff", "follow_path", "hover"])

    def test_boundary_search_laps_and_work_speed(self):
        node = {
            "id": "S1", "action": "search", "uav_id": "UAV-125",
            "job": {"center_lon": 120.264525, "center_lat": 22.756439, "shape": "circle",
                    "radius": 38.5, "path_mode": "boundary", "laps": 3, "direction": "cw"},
        }
        rep = {"id": "R1", "action": "report", "uav_id": "UAV-125"}
        result = compute(graph(node, rep, edges=[{"from": "S1", "to": "R1", "on": "found"}],
                               flight_alt=30.0, work_speed=3.0))
        self.assertEqual(result["planning_status"], "CONDITIONAL", result["reply"])
        found = next(s for s in result["_summary"]["scenarios"] if s["events"]["S1"] == "found")
        actions = found["assignments"][0]["actions"]
        patrols = [a for a in actions if a["cmd"] == "patrol_move"]
        transits = [a for a in actions if a["cmd"] == "follow_path"]
        self.assertEqual(len(patrols), 3)
        self.assertTrue(all(a["params"]["speed"] == 3.0 for a in patrols))
        self.assertTrue(all(a["params"]["speed"] > 3.0 for a in transits))

    def test_circle_coverage_patrol_and_default_50m_altitude(self):
        node = {
            "id": "P1", "action": "patrol", "uav_id": "UAV-258",
            "job": {"center_lon": 121.427998, "center_lat": 24.993699, "shape": "circle",
                    "radius": 33, "path_mode": "coverage", "entry_side": "south"},
        }
        result = compute(graph(node))
        self.assertEqual(result["planning_status"], "PLANNED", result["reply"])
        row = result["_summary"]["scenarios"][0]["assignments"][0]
        self.assertEqual(row["flight_alt"], 50.0)
        cmds = [a["cmd"] for a in row["actions"]]
        self.assertIn("patrol_move", cmds)
        self.assertNotIn("fuel_explore", cmds)

    def test_single_uav_ids_and_named_transit_auto_bind_and_plan(self):
        # C1/C2 pattern: top-level uav_ids=[uid] without per-node uav_id, and transit by place name
        result = compute({
            "uav_ids": ["UAV-275"],
            "return_to_home": True,
            "nodes": [
                {"id": "A1", "action": "transit", "params": {"target": "高雄左营海军陆战队登陆码头"}},
                {"id": "A2", "action": "transit", "params": {"target": "高雄冈山野战防空阵地"}},
                {"id": "A3", "action": "hover", "params": {"duration_s": 120}},
            ],
            "edges": [{"from": "A1", "to": "A2"}, {"from": "A2", "to": "A3"}],
        })
        self.assertEqual(result["planning_status"], "PLANNED", result["reply"])
        row = result["_summary"]["scenarios"][0]["assignments"][0]
        self.assertEqual(row["uav_id"], "UAV-275")
        self.assertGreater(row["estimated_range_m"], 30000)
        self.assertIsNotNone(row["estimated_battery_after"])
        cmds = [a["cmd"] for a in row["actions"]]
        self.assertEqual(cmds, ["arm", "takeoff", "follow_path", "follow_path", "hover", "follow_path", "land"])

    def test_unnamed_transit_report_auto_selects_uav_and_keeps_report(self):
        # C4 pattern: pure point flight + report coordinates with no uav_ids
        result = compute({
            "nodes": [
                {"id": "T1", "action": "transit", "params": {"lon": 121.648117, "lat": 25.178361, "target": "目标点"}},
                {"id": "R1", "action": "report", "params": {"description": "回传坐标"}},
            ],
            "edges": [{"from": "T1", "to": "R1"}],
        })
        self.assertEqual(result["planning_status"], "PLANNED", result["reply"])
        row = result["_summary"]["scenarios"][0]["assignments"][0]
        self.assertTrue(row["uav_id"].startswith("UAV-"))
        self.assertGreater(row["estimated_range_m"], 0)
        cmds = [a["cmd"] for a in row["actions"]]
        self.assertIn("report", cmds)
        self.assertNotIn("fuel_explore", cmds)

    def test_transit_report_before_patrol_propagates_single_aircraft(self):
        # C3 pattern: required_drones=1 with transit -> report -> set_mode -> patrol
        result = compute({
            "speed": 8.0,
            "constraints": {"required_drones": 1},
            "nodes": [
                {"id": "T1", "action": "transit", "params": {"lon": 121.562188, "lat": 25.148693}},
                {"id": "R1", "action": "report", "params": {"description": "发送坐标"}},
                {"id": "SM1", "action": "set_mode", "params": {"mode": "高清相机"}},
                {"id": "P1", "action": "patrol",
                 "job": {"center_lon": 121.528896, "center_lat": 25.175743, "shape": "circle",
                         "radius": 37, "path_mode": "boundary", "laps": 2}},
            ],
            "edges": [{"from": "T1", "to": "R1"}, {"from": "R1", "to": "SM1"}, {"from": "SM1", "to": "P1"}],
        })
        self.assertEqual(result["planning_status"], "PLANNED", result["reply"])
        row = result["_summary"]["scenarios"][0]["assignments"][0]
        cmds = [a["cmd"] for a in row["actions"]]
        self.assertIn("report", cmds)
        self.assertIn("set_mode", cmds)
        self.assertEqual(cmds.count("patrol_move"), 2)

    def test_two_search_reports_inherit_uav_and_compact_deduplicates_branches(self):
        # C9 pattern: 2 searches × 3 events = 9 scenarios; report inherits UAV and equivalent branches compact cleanly
        result = compute({
            "uav_ids": ["UAV-174"],
            "work_speed": 3.0,
            "flight_alt": 50.0,
            "nodes": [
                {"id": "S1", "action": "search",
                 "job": {"center_lon": 121.55375, "center_lat": 25.156875, "shape": "circle",
                         "radius": 12.5, "path_mode": "boundary", "laps": 2, "search_timeout": 600}},
                {"id": "A1", "action": "report", "params": {"description": "报告目标1"}},
                {"id": "S2", "action": "search",
                 "job": {"center_lon": 121.6486, "center_lat": 25.1788, "shape": "circle",
                         "radius": 50.0, "path_mode": "boundary", "laps": 3, "search_timeout": 600}},
                {"id": "A2", "action": "report", "params": {"description": "报告目标2"}},
            ],
            "edges": [
                {"from": "S1", "to": "A1", "on": "found"},
                {"from": "S1", "to": "S2", "on": "completed"},
                {"from": "S2", "to": "A2", "on": "found"},
            ],
        })
        scens = result["_summary"]["scenarios"]
        # S1/S2 only have on="found" edges -> timeout collapses into not_found (2 x 2 = 4 branches).
        self.assertEqual(len(scens), 4)
        by_id = {s["scenario_id"]: s for s in scens}
        def cmds_of(s):
            asgs = s.get("assignments") or by_id[s["same_assignments_as"]]["assignments"]
            return [a["cmd"] for a in asgs[0]["actions"]]
        both_found = next(s for s in scens if s["events"] == {"S1": "found", "S2": "found"})
        none_found = next(s for s in scens if s["events"] == {"S1": "not_found", "S2": "not_found"})
        self.assertEqual(cmds_of(both_found).count("report"), 2)
        self.assertEqual(cmds_of(none_found).count("report"), 0)
        distinct_full = sum(1 for s in scens if "assignments" in s)
        self.assertEqual(distinct_full, 4)

    def test_mid_mission_return_resets_and_returns_after_second_task(self):
        # lonlat-449 pattern: transit -> hover -> return -> search(boundary);
        # mid-mission return must NOT block Task 2 or make Task 2 skip final return-home before landing.
        result = compute({
            "uav_ids": ["UAV-326"],
            "speed": 30.34,
            "work_speed": 3.0,
            "nodes": [
                {"id": "M1", "action": "transit", "params": {"lon": 121.503798, "lat": 25.032368}},
                {"id": "H1", "action": "hover", "params": {"duration_s": 60}},
                {"id": "R1", "action": "return"},
                {"id": "S2", "action": "search",
                 "job": {"center_lon": 121.561522, "center_lat": 25.147581, "shape": "circle",
                         "radius": 28, "path_mode": "boundary", "laps": 1}},
            ],
            "edges": [{"from": "M1", "to": "H1"}, {"from": "H1", "to": "R1"}, {"from": "R1", "to": "S2"}],
        })
        self.assertNotEqual(result["planning_status"], "INFEASIBLE", result["reply"])
        s = next(sc for sc in result["_summary"]["scenarios"] if "assignments" in sc)
        actions = s["assignments"][0]["actions"]
        cmds = [a["cmd"] for a in actions]
        self.assertEqual(cmds[-2:], ["follow_path", "land"])
        # Last follow_path must end at UAV-326 registered origin (121.468266, 25.08428), not Target 2.
        last_wp = actions[-2]["params"]["waypoints"]["last"]
        self.assertAlmostEqual(last_wp["longitude"], 121.468266, places=4)
        self.assertAlmostEqual(last_wp["latitude"], 25.08428, places=4)

    def test_redundant_same_center_transit_before_geometry_is_merged(self):
        # lonlat-353 pattern: redundant transit to S2's exact center should not detour center->corner
        result = compute({
            "uav_ids": ["UAV-352"],
            "flight_alt": 80.0,
            "nodes": [
                {"id": "S1", "action": "search",
                 "job": {"center_lon": 120.446438, "center_lat": 23.475188, "shape": "circle",
                         "radius": 150, "path_mode": "coverage", "entry_side": "south"}},
                {"id": "M1", "action": "transit", "params": {"lon": 120.454125, "lat": 23.484813}},
                {"id": "S2", "action": "search",
                 "job": {"center_lon": 120.454125, "center_lat": 23.484813, "shape": "rectangle",
                         "length": 400, "width": 300, "path_mode": "boundary", "laps": 1}},
            ],
            "edges": [{"from": "S1", "to": "M1"}, {"from": "M1", "to": "S2"}],
        })
        self.assertNotEqual(result["planning_status"], "INFEASIBLE", result["reply"])
        row = result["_summary"]["scenarios"][0]["assignments"][0]
        cmds = [a["cmd"] for a in row["actions"]]
        self.assertEqual(cmds, ["arm", "takeoff", "follow_path", "fuel_explore", "follow_path", "patrol_move", "follow_path", "land"])
        self.assertLessEqual(row["estimated_range_m"], row["range_budget_m"])

    def test_fixed_assignments_on_non_geometry_node_binds_uav_id(self):
        result = compute({
            "uav_ids": ["UAV-275"],
            "constraints": {"fixed_assignments": {"T1": "UAV-275", "H1": "UAV-275"}},
            "nodes": [
                {"id": "T1", "action": "transit", "params": {"lon": 120.258902, "lat": 22.686}},
                {"id": "H1", "action": "hover", "params": {"duration_s": 60}},
            ],
            "edges": [{"from": "T1", "to": "H1"}],
        })
        self.assertEqual(result["planning_status"], "PLANNED", result["reply"])
        self.assertEqual(result["_summary"]["scenarios"][0]["assignments"][0]["uav_id"], "UAV-275")

    def test_heterogeneous_return_and_hover_in_single_graph(self):
        # Single graph omitting top-level return_to_home: UAV-056 executes patrol (returns+lands),
        # while UAV-162 transits and ends with hover (stays one-way, no return/land).
        result = compute({
            "uav_ids": ["UAV-056", "UAV-162"],
            "nodes": [
                {"id": "P1", "action": "patrol", "uav_id": "UAV-056",
                 "job": {"center_lon": 121.536875, "center_lat": 25.063375, "shape": "circle",
                         "radius": 50, "path_mode": "boundary", "laps": 1}},
                {"id": "M1", "action": "transit", "uav_id": "UAV-162",
                 "params": {"lon": 121.662, "lat": 24.992}},
                {"id": "H1", "action": "hover", "uav_id": "UAV-162", "params": {}},
            ],
            "edges": [{"from": "M1", "to": "H1"}],
        })
        self.assertEqual(result["planning_status"], "PLANNED", result["reply"])
        asgs = {row["uav_id"]: row for row in result["_summary"]["scenarios"][0]["assignments"]}
        cmds_056 = [a["cmd"] for a in asgs["UAV-056"]["actions"]]
        cmds_162 = [a["cmd"] for a in asgs["UAV-162"]["actions"]]
        self.assertEqual(cmds_056[-2:], ["follow_path", "land"])
        self.assertEqual(cmds_162[-1], "hover")
        self.assertNotIn("land", cmds_162)
        self.assertFalse(asgs["UAV-162"]["return_to_home"])

    def test_compact_waypoints_rounds_display_coordinates(self):
        from uav_runtime.graph_planner import _compact_waypoints
        compact = _compact_waypoints([
            {"longitude": 121.53687512345678, "latitude": 25.06337598765432, "altitude": 50.333333},
            {"longitude": 121.53786811111111, "latitude": 25.06337522222222, "altitude": 50.333333},
        ])
        self.assertEqual(compact["first"], {"longitude": 121.536875, "latitude": 25.063376, "altitude": 50.33})
        self.assertEqual(compact["last"], {"longitude": 121.537868, "latitude": 25.063375, "altitude": 50.33})

    def test_non_geometry_nodes_in_allowed_and_single_owner_constraints_succeed(self):
        result = compute({
            "uav_ids": ["UAV-275"],
            "constraints": {
                "allowed_assignments": {"T1": ["UAV-275"]},
                "single_owner_jobs": ["T1", "H1"],
            },
            "nodes": [
                {"id": "T1", "action": "transit", "params": {"lon": 120.258902, "lat": 22.686}},
                {"id": "H1", "action": "hover", "params": {"duration_s": 60}},
            ],
            "edges": [{"from": "T1", "to": "H1"}],
        })
        self.assertEqual(result["planning_status"], "PLANNED", result["reply"])
        self.assertEqual(result["_summary"]["scenarios"][0]["assignments"][0]["uav_id"], "UAV-275")


if __name__ == "__main__":
    unittest.main()
