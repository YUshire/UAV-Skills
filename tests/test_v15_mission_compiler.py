"""Unit tests for v2 declarative mission compiler, capability registry, and lean progressive skills."""

from pathlib import Path
import json
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from uav_runtime.mission_compiler import compile_and_plan  # noqa: E402

FORBIDDEN_TERMS = (
    "dry-run",
    "离线校验",
    "本地校验",
    "submitted=false",
    "中央下发通道",
    "任务入口",
    "规划工具",
    "task_graph_plan",
    ".py",
    "/data01/",
)


class TestV2MissionCompiler(unittest.TestCase):
    def setUp(self):
        self._created_files: list[Path] = []

    def tearDown(self):
        for p in self._created_files:
            if p.exists():
                p.unlink()

    def _track(self, res):
        for key in ("artifact_file", "delivery_file"):
            val = res.get(key)
            if val:
                self._created_files.append(Path(val))
        af = (res.get("summary") or {}).get("actions_file")
        if af:
            self._created_files.append(Path(af))
        return res

    def _assert_clean_draft(self, draft: str):
        for term in FORBIDDEN_TERMS:
            self.assertNotIn(term, draft, f"Forbidden internal term leaked: {term}")

    def test_single_uav_filter_offset_and_delivery(self):
        req = {
            "groups": [{
                "group_id": "G1",
                "uav_filter": {
                    "uav_series": "小型",
                    "where": {"max_endurance": {"min": 91}},
                    "prefer": ["max_endurance", "dist_m"],
                },
                "tasks": [{
                    "action": "patrol",
                    "place": "新北板桥后备指挥部营区",
                    "offset": {"direction": "正北", "distance_m": 91},
                    "shape": "rectangle",
                    "length": 87,
                    "width": 60,
                    "path_mode": "boundary",
                    "laps": 1,
                }],
            }]
        }
        res = self._track(compile_and_plan(req))
        self.assertEqual(res["status"], "OK")
        self.assertEqual(res["engine"], "static_pipeline")
        self.assertTrue(res["validated"])
        self.assertFalse(res["submitted"])
        self.assertTrue(Path(res["delivery_file"]).is_file())
        draft = res["summary"]["delivery_draft"]
        self._assert_clean_draft(draft)
        self.assertIn("```json", draft)

    def test_uav_filter_conflicts_and_env_gating(self):
        # 1) Micro UAV max_altitude 500m vs 2000m request
        r1 = compile_and_plan({
            "flight_alt": 2000,
            "uav_filter": {"uav_series": "微型", "where": {"max_altitude": {"eq": 500}}},
            "tasks": [{"action": "patrol", "place": "台中和平野战突击阵地", "path_mode": "coverage"}],
        })
        self.assertEqual(r1["status"], "NO_MATCHING_UAV")
        self.assertIn("500", r1["summary"]["message"])

        # 2) Lidar + HD camera dual payload conflict
        r2 = compile_and_plan({
            "uav_filter": {"payload_all": ["激光雷达", "高清"]},
            "tasks": [{"action": "search", "place": "台北大安军事通信总台", "targets": ["冒烟的军用卡车"]}],
        })
        self.assertEqual(r2["status"], "NO_MATCHING_UAV")
        self.assertIn("激光雷达", r2["summary"]["message"])

        # 3) Wind 13 m/s vs max_wind_speed == 5
        r3 = compile_and_plan({
            "env": {"wind_speed_mps": 13},
            "uav_filter": {"where": {"max_wind_speed": {"eq": 5}}},
            "tasks": [{"action": "patrol", "place": "阳明山空防警戒雷达站", "path_mode": "coverage"}],
        })
        self.assertEqual(r3["status"], "NO_MATCHING_UAV")
        self.assertIn("13", r3["summary"]["message"])

    def test_multi_group_disjoint_heterogeneous_hybrid(self):
        req = {
            "groups": [
                {
                    "group_id": "G1",
                    "speed": 10.6,
                    "uav_filter": {"uav_series": "小型", "where": {"cruise_speed": {"eq": 10.6}}},
                    "tasks": [
                        {"action": "patrol", "place": "桃园大园空军战备机场", "offset": {"direction": "东北", "distance_m": 65}, "shape": "circle", "radius": 26, "path_mode": "boundary", "laps": 3},
                        {"action": "transit", "place": "桃园观音对空警戒雷达站", "offset": {"direction": "正西", "distance_m": 56}},
                        {"action": "report", "target": "到达坐标"},
                    ],
                },
                {
                    "group_id": "G2",
                    "speed": 9.86,
                    "uav_filter": {"uav_series": "小型", "where": {"cruise_speed": {"eq": 9.86}}},
                    "tasks": [
                        {"action": "transit", "place": "金门料罗湾海军补给港口", "offset": {"direction": "正西", "distance_m": 63}},
                        {"action": "hover", "description": "到位后待命"},
                    ],
                },
            ]
        }
        res = self._track(compile_and_plan(req))
        self.assertEqual(res["status"], "OK")
        self.assertEqual(res["engine"], "task_graph")
        asgs = res["summary"]["scenarios"][0]["assignments"]
        uids = [a["uav_id"] for a in asgs]
        self.assertEqual(len(uids), 2)
        self.assertEqual(len(set(uids)), 2)
        self._assert_clean_draft(res["summary"]["delivery_draft"])

    def test_conditional_task_graph_with_center_from_and_targets(self):
        req = {
            "uav_filter": {"uav_ids": ["172"]},
            "nodes": [
                {"id": "S1", "action": "search", "job": {"place": "宜兰礁溪野战防空阵地", "shape": "circle", "diameter": 40}, "params": {"targets": ["穿黄色上衣的人"]}},
                {"id": "S2", "action": "search", "job": {"center_from": {"from_step": "S1", "field": "target_position"}, "shape": "circle", "radius": 10}},
            ],
            "edges": [{"from": "S1", "to": "S2", "on": "found"}],
        }
        res = self._track(compile_and_plan(req))
        self.assertEqual(res["status"], "OK")
        self.assertEqual(res["engine"], "task_graph")
        self.assertEqual(res["summary"]["targets_check"][0]["uav_id"], "UAV-172")
        self.assertEqual(res["summary"]["targets_check"][0]["targets"][0]["category"], "person")
        self.assertTrue(res["summary"]["action_validation"])

    def test_capability_gating_and_missing_dimensions(self):
        for cap in ("spiral_path", "concentric_rings", "entity_count_stop", "streaming_progress", "nofly_reroute", "dynamic_obstacle_avoidance"):
            r = compile_and_plan({
                "requested_capabilities": [cap],
                "tasks": [{"action": "patrol", "place": "台北大直国防部联合作战指挥中心"}],
            })
            self.assertEqual(r["status"], "UNSUPPORTED_CAPABILITY", cap)
            self.assertFalse(r["artifact_created"])
            self._assert_clean_draft(r["summary"]["delivery_draft"])

        # Explicit shape without dimensions must ask for clarification, never borrow from geo_library
        r_dim = compile_and_plan({
            "tasks": [{"action": "patrol", "place": "桃园龙潭陆军航空基地", "shape": "circle"}],
        })
        self.assertEqual(r_dim["status"], "NEEDS_CLARIFICATION")
        self.assertFalse(r_dim["artifact_created"])

        # Relative offset without shape or dimensions (Taipei Wenshan null case) must also ask, never shift-borrow registry size
        r_off = compile_and_plan({
            "groups": [{
                "group_id": "G1",
                "required_drones": 4,
                "tasks": [{
                    "action": "patrol",
                    "place": "台北文山野战防空阵地",
                    "offset": {"direction": "正北", "distance_m": 80},
                    "path_mode": "boundary",
                    "laps": 2,
                }],
            }]
        })
        self.assertEqual(r_off["status"], "NEEDS_CLARIFICATION")
        self.assertFalse(r_off["artifact_created"])

    def test_meishan_4uav_max_altitude_and_hover_return_to_home(self):
        # Regression 1 (Diff #11): Meishan 4-UAV max_altitude grid search with redundant transit & parallel fallback
        res_m = self._track(compile_and_plan({
            "mode": "feasibility_only",
            "groups": [{
                "group_id": "G1",
                "required_drones": 4,
                "collaboration_mode": "parallel",
                "uav_filter": {"prefer": ["max_altitude"]},
                "tasks": [
                    {"action": "transit", "place": "嘉义梅山野战阵地"},
                    {"action": "search", "place": "嘉义梅山野战阵地", "shape": "rectangle", "length": 400, "width": 300, "path_mode": "coverage", "partition_mode": "grid", "targets": ["导弹发射车"]},
                    {"action": "hover", "description": "发现导弹发射车后原地盘旋监视"},
                ],
            }],
        }))
        self.assertEqual(res_m["status"], "OK")
        self.assertIn(res_m["summary"]["planning_status"], ("PLANNED", "CONDITIONAL"))
        sc0 = res_m["summary"]["scenarios"][0]
        self.assertEqual(len(sc0["assignments"]), 4)
        self.assertFalse(sc0["violations"])
        self.assertTrue(any(p.get("code") == "COLLABORATION_MODE_FALLBACK" for p in sc0.get("pending") or []))

        # Regression 2 (#2 Bug B): C-group ends with hover + default return_to_home=True must include return leg (~31km > 30.7km budget -> INFEASIBLE)
        res_c = self._track(compile_and_plan({
            "mode": "feasibility_only",
            "groups": [{
                "group_id": "G_C",
                "speed": 12.78,
                "uav_filter": {"uav_series": "小型", "where": {"cruise_speed": {"eq": 12.78}}},
                "tasks": [
                    {"action": "patrol", "place": "宜兰壮围海岸防卫阵地", "offset": {"direction": "正南", "distance_m": 71}, "shape": "rectangle", "length": 95, "width": 57, "path_mode": "boundary", "laps": 3},
                    {"action": "transit", "place": "宜兰礁溪野战防空阵地"},
                    {"action": "hover", "description": "到位后待命"},
                ],
            }],
        }))
        self.assertEqual(res_c["status"], "OK")
        self.assertEqual(res_c["summary"]["planning_status"], "INFEASIBLE")
        viols = res_c["summary"]["scenarios"][0].get("violations") or []
        self.assertTrue(any(v.get("code") == "RANGE_BUDGET" for v in viols), viols)

    def test_v15_preserves_all_seven_skills_and_lean_entry(self):
        ws_skills = sorted(p.parent.name for p in (ROOT / "skills").glob("*/SKILL.md"))
        self.assertEqual(
            ws_skills,
            [
                "data-query",
                "flight-control",
                "mission-orchestration",
                "mission-planning",
                "spatial-compute",
                "target-detection",
                "trajectory-generation",
            ],
        )
        entry_bytes = (ROOT / "AGENTS.md").stat().st_size + (ROOT / "skills/mission-planning/SKILL.md").stat().st_size
        self.assertLess(entry_bytes, 16000)

    def test_cli_entrypoint_plan_mission(self):
        import subprocess
        req = {
            "groups": [{
                "uav_filter": {"uav_ids": ["125"]},
                "tasks": [{"action": "patrol", "center_lon": 120.300813, "center_lat": 22.6975, "shape": "circle", "radius": 20, "laps": 1}],
            }]
        }
        proc = subprocess.run(
            [sys.executable, "-B", str(ROOT / "uav_runtime/run.py"), "skills/mission-planning/scripts/plan_mission.py", "--input", json.dumps(req, ensure_ascii=False)],
            cwd=ROOT, capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        res = self._track(json.loads(proc.stdout))
        self.assertEqual(res["status"], "OK")
        self.assertEqual(res["summary"]["participants"][0]["uav_id"], "UAV-125")

    def test_multi_group_infeasible_group_hard_blocked(self):
        # Regression (batch-015): infeasible group C must NOT leak into assignments/action_validation
        req = {
            "groups": [
                {
                    "group_id": "G-A",
                    "speed": 8.23,
                    "uav_filter": {"uav_series": "小型", "where": {"cruise_speed": {"eq": 8.23}}},
                    "tasks": [
                        {"action": "patrol", "place": "台中成功岭野战阵地", "offset": {"direction": "正北", "distance_m": 91}, "shape": "rectangle", "length": 52, "width": 69, "path_mode": "boundary", "laps": 3},
                    ],
                },
                {
                    "group_id": "G-C",
                    "speed": 12.78,
                    "uav_filter": {"uav_series": "小型", "where": {"cruise_speed": {"eq": 12.78}}},
                    "tasks": [
                        {"action": "patrol", "place": "宜兰壮围海岸防卫阵地", "offset": {"direction": "正南", "distance_m": 71}, "shape": "rectangle", "length": 95, "width": 57, "path_mode": "boundary", "laps": 3},
                        {"action": "transit", "place": "宜兰礁溪野战防空阵地"},
                        {"action": "hover", "description": "到位后待命"},
                    ],
                },
            ]
        }
        res = self._track(compile_and_plan(req))
        self.assertEqual(res["status"], "OK")
        s = res["summary"]
        asg_uavs = [a["uav_id"] for a in s["scenarios"][0]["assignments"]]
        self.assertEqual(asg_uavs, ["UAV-303"])
        self.assertNotIn("UAV-026", asg_uavs)
        self.assertNotIn("UAV-026", (s.get("action_validation") or {}).get("B1", {}))
        self.assertTrue(any(b.get("scope") == "G-C" for b in s.get("blocked_subtasks") or []))
        self._assert_clean_draft(s["delivery_draft"])

    def test_4uav_static_pipeline_inline_actions_no_dangling_file_hint(self):
        # Regression (batch-008): 4-UAV compact actions (~4.8KB) must inline directly with zero dangling read_file hint
        req = {
            "groups": [{
                "group_id": "G1",
                "required_drones": 4,
                "tasks": [{
                    "action": "patrol",
                    "place": "新北土城弹药库分库",
                    "offset": {"direction": "正南", "distance_m": 69},
                    "shape": "circle",
                    "diameter": 76,
                    "path_mode": "coverage",
                }],
            }]
        }
        res = self._track(compile_and_plan(req))
        self.assertEqual(res["status"], "OK")
        self.assertEqual(res["engine"], "static_pipeline")
        s = res["summary"]
        draft = s["delivery_draft"]
        self._assert_clean_draft(draft)
        encoded = json.dumps(res, ensure_ascii=False, separators=(",", ":"))
        self.assertLessEqual(len(encoded), 9600)
        self.assertNotIn("actions_file", s)
        self.assertEqual(draft.count("```json"), 4)
        self.assertNotIn("请读取", draft)

    def test_null_data_gating_location_target_tools_and_commonsense(self):
        # 1) Missing location must ask for clarification, never default to takeoff point
        r_loc = compile_and_plan({
            "groups": [{
                "group_id": "G1",
                "uav_filter": {"uav_ids": ["UAV-129"]},
                "tasks": [{"action": "patrol", "shape": "rectangle", "length": 92, "width": 58, "path_mode": "boundary", "laps": 1}],
            }]
        })
        self.assertEqual(r_loc["status"], "NEEDS_CLARIFICATION")
        self.assertEqual(r_loc["issues"][0]["code"], "MISSING_LOCATION")
        self._assert_clean_draft(r_loc["summary"]["delivery_draft"])

        # 2) Search missing target must ask for clarification, never allow targetless search
        r_tgt = compile_and_plan({
            "groups": [{
                "group_id": "G1",
                "uav_filter": {"uav_ids": ["UAV-125"]},
                "tasks": [{
                    "action": "search",
                    "place": "高雄左营海军基地导弹阵地",
                    "offset": {"direction": "正南", "distance_m": 71},
                    "shape": "circle",
                    "radius": 30.5,
                    "path_mode": "boundary",
                    "laps": 1,
                }],
            }]
        })
        self.assertEqual(r_tgt["status"], "NEEDS_CLARIFICATION")
        self.assertEqual(r_tgt["issues"][0]["code"], "MISSING_SEARCH_TARGET")
        self._assert_clean_draft(r_tgt["summary"]["delivery_draft"])

        # 3) Unsupported hardware/tool (e.g. 布设通信线缆 / 机载喊话器) blocked with group isolation
        r_tool = self._track(compile_and_plan({
            "groups": [
                {
                    "group_id": "G-A",
                    "requested_capabilities": ["机载喊话器喊话劝停"],
                    "uav_filter": {"uav_ids": ["UAV-129"]},
                    "tasks": [{"action": "search", "place": "金门金城太武山核心指挥阵地", "targets": ["行进中的装甲车"]}],
                },
                {
                    "group_id": "G-B",
                    "return_to_home": False,
                    "uav_filter": {"uav_ids": ["UAV-391"]},
                    "tasks": [
                        {"action": "transit", "center_lon": 121.576, "center_lat": 24.986187},
                        {"action": "hover", "description": "保持盘旋等待指示"},
                    ],
                },
            ]
        }))
        self.assertEqual(r_tool["status"], "OK")
        self.assertTrue(any(b.get("scope") == "G-A" for b in r_tool["summary"]["blocked_subtasks"]))
        self.assertEqual([a["uav_id"] for a in r_tool["summary"]["scenarios"][0]["assignments"]], ["UAV-391"])
        self._assert_clean_draft(r_tool["summary"]["delivery_draft"])

        # 4) Commonsense violation (submarine on land missile base) cleanly blocked
        r_cs = compile_and_plan({
            "groups": [{
                "group_id": "G1",
                "commonsense_issues": ["在陆地防空导弹地下阵地上空搜索正在海底航行的潜艇，违背物理与地理常识"],
                "uav_filter": {"uav_ids": ["UAV-164", "UAV-382"]},
                "tasks": [{"action": "search", "place": "花莲新城防空导弹地下阵地", "targets": ["海底航行的潜艇"]}],
            }]
        })
        self.assertEqual(r_cs["status"], "COMMONSENSE_VIOLATION")
        self.assertFalse(r_cs["artifact_created"])
        self.assertIn("不符合常理", r_cs["summary"]["delivery_draft"])
        self._assert_clean_draft(r_cs["summary"]["delivery_draft"])

    def test_prefer_sign_direct_graph_and_nearest_failure_preserved(self):
        # 1) "-battery_level" means descending (same as "battery_level"), picking 100%-battery UAV-162 when UAV-258 excluded
        r_bat = self._track(compile_and_plan({
            "mode": "feasibility_only",
            "groups": [{
                "group_id": "G_B",
                "uav_filter": {"exclude_uavs": ["UAV-258"], "prefer": ["-battery_level"]},
                "tasks": [{"action": "patrol", "place": "台北文山景美军事看守所营区", "shape": "circle", "diameter": 300, "path_mode": "coverage"}],
            }],
        }))
        self.assertEqual(r_bat["status"], "OK")
        self.assertEqual(r_bat["summary"]["participants"][0]["uav_id"], "UAV-162")

        # 2) Direct nodes/edges path honors prefer: ["battery_level"] (picks 100% UAV-162 over closer 95% UAV-351)
        r_dir = self._track(compile_and_plan({
            "mode": "feasibility_only",
            "uav_filter": {"exclude_uavs": ["UAV-258"], "prefer": ["battery_level"]},
            "constraints": {"required_drones": 1},
            "nodes": [
                {"id": "S1", "action": "search", "job": {"place": "台北文山景美军事看守所营区", "shape": "circle", "diameter": 200}, "params": {"targets": ["装甲车"]}},
                {"id": "R1", "action": "report", "actor_mode": "discoverer", "params": {"target": "目标坐标"}},
            ],
            "edges": [{"from": "S1", "to": "R1", "on": "found"}],
        }))
        self.assertEqual(r_dir["status"], "OK")
        self.assertEqual([a["uav_id"] for a in r_dir["summary"]["scenarios"][0]["assignments"]], ["UAV-162"])

        # 2b) Direct nodes/edges falls back cleanly when top-req_n prefer set violates parallel sync budget (UAV-291 + UAV-367)
        r_alt = self._track(compile_and_plan({
            "mode": "feasibility_only",
            "uav_filter": {"prefer": ["max_altitude"]},
            "constraints": {"required_drones": 4},
            "nodes": [
                {"id": "S1", "action": "search", "job": {"place": "嘉义梅山野战阵地", "shape": "rectangle", "length": 400, "width": 300, "partition_mode": "grid"}, "params": {"targets": ["导弹发射车"]}},
                {"id": "H1", "action": "hover", "actor_mode": "discoverer", "params": {"description": "原地盘旋监视"}},
            ],
            "edges": [{"from": "S1", "to": "H1", "on": "found"}],
        }))
        self.assertEqual(r_alt["status"], "OK")
        self.assertIn(r_alt["summary"]["planning_status"], ("PLANNED", "CONDITIONAL"))
        self.assertEqual(len(r_alt["summary"]["scenarios"][0]["assignments"]), 4)

        # 3) Multi-group trial failure preserves nearest candidate (UAV-371), not farthest (UAV-373)
        r_fail = self._track(compile_and_plan({
            "mode": "feasibility_only",
            "groups": [
                {
                    "group_id": "G_A",
                    "speed": 10.6,
                    "uav_filter": {"uav_series": "小型", "where": {"cruise_speed": {"eq": 10.6}}},
                    "tasks": [{"action": "transit", "place": "桃园大园空军战备机场"}],
                },
                {
                    "group_id": "G_C",
                    "speed": 8.04,
                    "uav_filter": {"uav_series": "小型", "where": {"cruise_speed": {"eq": 8.04}}},
                    "tasks": [
                        {"action": "patrol", "place": "林口台地地面防卫野战阵地", "shape": "circle", "radius": 175, "path_mode": "boundary", "laps": 3},
                        {"action": "search", "place": "台北大直国防部联合作战指挥中心", "shape": "rectangle", "length": 350, "width": 250, "path_mode": "boundary", "laps": 2, "targets": ["燃烧的装甲车"]},
                    ],
                },
            ],
        }))
        self.assertEqual(r_fail["status"], "OK")
        blocked = [b for b in r_fail["summary"]["blocked_subtasks"] if b.get("scope") == "G_C"]
        self.assertTrue(blocked)
        self.assertIn("UAV-371", blocked[0]["reason"])
        self.assertIn("已核查全部 3 架", blocked[0]["reason"])

    def test_homophone_traditional_places_and_direct_node_normalization(self):
        # 1) Homophone + Traditional Chinese + ASR typos auto-resolve transparently
        r_ok = self._track(compile_and_plan({
            "mode": "feasibility_only",
            "groups": [
                {
                    "group_id": "G1",
                    "uav_filter": {"uav_ids": ["UAV-129"]},
                    "tasks": [
                        {"action": "patrol", "place": "金门金砂野战防空阵位", "offset": {"direction": "正西", "distance_m": 81}, "shape": "circle", "radius": 46.5, "path_mode": "boundary", "laps": 2},
                        {"action": "transit", "place": "金门蓝湖地下弹药储藏库"},
                    ],
                },
                {
                    "group_id": "G2",
                    "uav_filter": {"uav_ids": ["UAV-161"]},
                    "tasks": [{"action": "transit", "place": "嘉義市野戰防空據點"}],
                },
                {
                    "group_id": "G3",
                    "tasks": [
                        {"action": "patrol", "place": "马祖北干桥仔守备据点", "offset": {"direction": "东北", "distance_m": 98}, "shape": "circle", "radius": 26.5, "path_mode": "boundary", "laps": 3},
                        {"action": "transit", "place": "马阻北干堂奇后倍机厂"},
                    ],
                },
            ],
        }))
        self.assertEqual(r_ok["status"], "OK")
        corr = {c["input"]: c["matched"] for c in r_ok["summary"].get("place_corrections") or []}
        self.assertEqual(corr.get("金门金砂野战防空阵位"), "金门金沙野战防空阵地")
        self.assertEqual(corr.get("金门蓝湖地下弹药储藏库"), "金门兰湖地下弹药储存库")
        self.assertEqual(corr.get("嘉義市野戰防空據點"), "嘉义嘉义市野战防空据点")
        self.assertEqual(corr.get("马阻北干堂奇后倍机厂"), "马祖北竿塘岐后备机场")
        self._assert_clean_draft(r_ok["summary"]["delivery_draft"])

        # 2) Ambiguous / nonexistent places must still be rejected with suggestions, collecting all errors in 1 pass
        r_bad = compile_and_plan({
            "mode": "feasibility_only",
            "groups": [
                {"group_id": "G1", "tasks": [{"action": "transit", "place": "花莲玉里野战阵地"}]},
                {"group_id": "G2", "tasks": [{"action": "transit", "place": "嘉义"}]},
                {"group_id": "G3", "tasks": [{"action": "transit", "place": "北京天安门"}]},
            ],
        })
        self.assertEqual(r_bad["status"], "NEEDS_CLARIFICATION")
        self.assertEqual(len(r_bad["issues"]), 3)
        by_pl = {i["place"]: i for i in r_bad["issues"]}
        self.assertTrue(any("花莲玉里" in s for s in by_pl["花莲玉里野战阵地"]["suggestions"]))
        self.assertTrue(any("嘉义" in s for s in by_pl["嘉义"]["suggestions"]))

        # 3) Direct nodes/edges accepts misplaced place/job on transit and top-level offset on search without INVALID_ARGUMENT
        r_norm = self._track(compile_and_plan({
            "mode": "feasibility_only",
            "uav_filter": {"uav_ids": ["UAV-166", "UAV-349", "UAV-362"]},
            "constraints": {"required_drones": 3},
            "nodes": [
                {"id": "TR1", "action": "transit", "place": "金门金城太武山核心指挥阵位"},
                {"id": "S1", "action": "search", "place": "金门金城太武山核心指挥中心", "offset": {"direction": "正北", "distance_m": 93}, "shape": "circle", "diameter": 59, "targets": ["移动的雷达车"]},
                {"id": "R1", "action": "report", "actor_mode": "discoverer", "place": "目标位置"},
            ],
            "edges": [{"from": "TR1", "to": "S1", "on": "completed"}, {"from": "S1", "to": "R1", "on": "found"}],
        }))
        self.assertEqual(r_norm["status"], "OK")
        self.assertEqual(r_norm["engine"], "task_graph")

    def test_search_timeout_upper_bound_gating(self):
        # 1) Task-level search_timeout > 1200 must be blocked cleanly
        r_over = compile_and_plan({
            "groups": [{
                "group_id": "G1",
                "uav_filter": {"uav_ids": ["UAV-125"]},
                "tasks": [{
                    "action": "search",
                    "place": "台北大直国防部联合作战指挥中心",
                    "shape": "circle",
                    "diameter": 200,
                    "search_timeout": 1500,
                    "targets": ["装甲车"],
                }],
            }]
        })
        self.assertEqual(r_over["status"], "UNSUPPORTED_CAPABILITY")
        self.assertFalse(r_over["artifact_created"])
        self.assertEqual(r_over["issues"][0]["code"], "search_timeout_exceeded")
        self._assert_clean_draft(r_over["summary"]["delivery_draft"])

        # 2) Multi-group isolation: G1 (1800s) blocked, G2 valid transit/patrol succeeds
        r_iso = self._track(compile_and_plan({
            "groups": [
                {
                    "group_id": "G1",
                    "uav_filter": {"uav_ids": ["UAV-125"]},
                    "tasks": [{
                        "action": "search",
                        "place": "台北大直国防部联合作战指挥中心",
                        "shape": "circle",
                        "diameter": 200,
                        "search_timeout": 1800,
                        "targets": ["装甲车"],
                    }],
                },
                {
                    "group_id": "G2",
                    "uav_filter": {"uav_ids": ["UAV-391"]},
                    "tasks": [
                        {"action": "patrol", "center_lon": 121.576, "center_lat": 24.986187, "shape": "circle", "radius": 20, "laps": 1},
                    ],
                },
            ]
        }))
        self.assertEqual(r_iso["status"], "OK")
        blocked = [b for b in r_iso["summary"].get("blocked_subtasks") or [] if b.get("scope") and "G1" in b["scope"]]
        self.assertTrue(blocked, r_iso["summary"].get("blocked_subtasks"))
        self.assertIn("1800", blocked[0]["reason"])
        self.assertEqual([p["uav_id"] for p in r_iso["summary"]["participants"]], ["UAV-391"])
        self._assert_clean_draft(r_iso["summary"]["delivery_draft"])

        # 3) Valid search_timeout (600) and exact boundary (1200) must compile cleanly
        for limit in (600, 1200):
            r_ok = self._track(compile_and_plan({
                "mode": "feasibility_only",
                "groups": [{
                    "group_id": "G1",
                    "uav_filter": {"uav_ids": ["UAV-125"]},
                    "tasks": [{
                        "action": "search",
                        "center_lon": 120.300813,
                        "center_lat": 22.6975,
                        "shape": "circle",
                        "radius": 20,
                        "search_timeout": limit,
                        "targets": ["装甲车"],
                    }],
                }],
            }))
            self.assertEqual(r_ok["status"], "OK", limit)
            self.assertTrue(r_ok["validated"], limit)

        # 4) Dynamic limit override via UAV_MAX_SEARCH_TIMEOUT_S allows 1500s and blocks 2000s
        import os
        from unittest.mock import patch
        with patch.dict(os.environ, {"UAV_MAX_SEARCH_TIMEOUT_S": "1800"}):
            r_dyn_ok = self._track(compile_and_plan({
                "mode": "feasibility_only",
                "groups": [{
                    "group_id": "G1",
                    "uav_filter": {"uav_ids": ["UAV-125"]},
                    "tasks": [{
                        "action": "search",
                        "center_lon": 120.300813,
                        "center_lat": 22.6975,
                        "shape": "circle",
                        "radius": 20,
                        "search_timeout": 1500,
                        "targets": ["装甲车"],
                    }],
                }],
            }))
            self.assertEqual(r_dyn_ok["status"], "OK")
            self.assertTrue(r_dyn_ok["validated"])

            r_dyn_over = compile_and_plan({
                "groups": [{
                    "group_id": "G1",
                    "uav_filter": {"uav_ids": ["UAV-125"]},
                    "tasks": [{
                        "action": "search",
                        "place": "台北大直国防部联合作战指挥中心",
                        "shape": "circle",
                        "diameter": 200,
                        "search_timeout": 2000,
                        "targets": ["装甲车"],
                    }],
                }]
            })
            self.assertEqual(r_dyn_over["status"], "UNSUPPORTED_CAPABILITY")
            self.assertEqual(r_dyn_over["issues"][0]["code"], "search_timeout_exceeded")
            self.assertIn("1800", r_dyn_over["issues"][0]["reason"])

    def test_fullspeed_max_token_and_task_level_params(self):
        from uav_runtime.ir_resolver import load_full_fleet
        fleet = {r["uav_id"]: r for r in load_full_fleet()}

        # 1. Unselected VTOL + speed="max" + task-level hover flight_alt=60
        r1 = self._track(compile_and_plan({
            "groups": [{
                "group_id": "G1",
                "speed": "max",
                "uav_filter": {"uav_model": "VTOL"},
                "tasks": [
                    {"action": "transit", "place": "台南安平海军雷达站"},
                    {"action": "hover", "flight_alt": 60, "duration_s": 120},
                ],
            }]
        }))
        self.assertEqual(r1["status"], "OK")
        self.assertTrue(r1["validated"])
        asg1 = r1["summary"]["scenarios"][0]["assignments"][0]
        self.assertAlmostEqual(asg1["speed"], float(fleet[asg1["uav_id"]]["max_speed"]), places=2)
        self.assertAlmostEqual(asg1["flight_alt"], 60.0, places=2)

        # 2. Mixed per-task speeds: patrol at 12 m/s, then fullspeed transit
        r2 = self._track(compile_and_plan({
            "groups": [{
                "group_id": "G1",
                "uav_filter": {"uav_series": "小型", "where": {"cruise_speed": {"min": 11}, "max_wind_speed": {"min": 15}}},
                "tasks": [
                    {"action": "patrol", "place": "桃园海湖地下弹药总库", "offset": {"direction": "东南", "distance_m": 86}, "shape": "rectangle", "length": 77, "width": 86, "path_mode": "coverage", "speed": 12},
                    {"action": "transit", "place": "桃园观音野战防御阵地", "offset": {"direction": "正西", "distance_m": 94}, "speed": "max"},
                    {"action": "hover", "duration_s": 60},
                ],
            }]
        }))
        self.assertEqual(r2["status"], "OK")
        self.assertTrue(r2["validated"])
        art = json.loads(Path(r2["artifact_file"]).read_text(encoding="utf-8"))
        synth = art["data"]["scenarios"][0]["synthesized_actions"]
        uid2 = next(iter(synth))
        spds2 = [a["params"].get("speed") for a in synth[uid2]["actions"] if a["params"].get("speed") is not None]
        self.assertIn(12.0, spds2)
        self.assertTrue(any(abs(s - float(fleet[uid2]["max_speed"])) < 0.02 for s in spds2), spds2)

        # 3. Pure static pipeline with speed="max"
        r3 = self._track(compile_and_plan({
            "groups": [{
                "group_id": "G1",
                "speed": "max",
                "uav_filter": {"uav_ids": ["UAV-129"]},
                "tasks": [{"action": "patrol", "place": "金门金宁野战防御阵地", "shape": "circle", "radius": 30, "path_mode": "boundary", "laps": 1}],
            }]
        }))
        self.assertEqual(r3["status"], "OK")
        self.assertAlmostEqual(r3["summary"]["participants"][0]["speed"], float(fleet["UAV-129"]["max_speed"]), places=2)

    def test_test74_capabilities_diagonal_entry_segmented_speed_and_track_alt(self):
        from uav_runtime.area_route import LocalFrame, boundary, normalize_entry_side, sweep
        from uav_runtime.ir_resolver import load_full_fleet
        fleet = {r["uav_id"]: r for r in load_full_fleet()}

        # 1. 8-direction entry_side geometry (rectangle corner, circle 45-deg, coverage corner, Chinese alias)
        self.assertEqual(normalize_entry_side("东北角"), "northeast")
        self.assertEqual(normalize_entry_side("西南方向"), "southwest")
        rect_ne = boundary(50.0, 25.0, False, 10.0, direction="cw", entry_side="northeast")
        self.assertAlmostEqual(rect_ne[0][0], 50.0, places=3)
        self.assertAlmostEqual(rect_ne[0][1], 25.0, places=3)
        circ_sw = boundary(40.0, 40.0, True, 5.0, direction="ccw", entry_side="southwest")
        self.assertLess(circ_sw[0][0], -20.0)
        self.assertLess(circ_sw[0][1], -20.0)
        cov_se = sweep(50.0, 25.0, False, 10.0, entry_side="southeast")
        self.assertGreater(cov_se[0][0], 0.0)
        self.assertLess(cov_se[0][1], 0.0)

        # 2. Direct task_graph: redundant approach transit(speed="max") + search(work_speed=4, entry_side="东北")
        r_tg = self._track(compile_and_plan({
            "uav_filter": {"uav_ids": ["UAV-016"]},
            "nodes": [
                {"id": "M1", "action": "transit", "speed": "max", "params": {"target": "淡水河口反登陆野战阵地"}},
                {
                    "id": "S1", "action": "search", "work_speed": 4,
                    "job": {"place": "淡水河口反登陆野战阵地", "shape": "circle", "radius": 175, "path_mode": "boundary", "entry_side": "东北", "direction": "cw", "laps": 3},
                    "params": {"targets": ["带天线的装甲车"]},
                },
                {"id": "R1", "action": "return"},
            ],
            "edges": [{"from": "M1", "to": "S1", "on": "completed"}, {"from": "S1", "to": "R1", "on": "not_found"}],
        }))
        self.assertEqual(r_tg["status"], "OK")
        self.assertTrue(r_tg["validated"])
        art_tg = json.loads(Path(r_tg["artifact_file"]).read_text(encoding="utf-8"))
        acts_tg = art_tg["data"]["scenarios"][0]["synthesized_actions"]["UAV-016"]["actions"]
        fp_speeds = [a["params"].get("speed") for a in acts_tg if a["cmd"] == "follow_path"]
        pm_speeds = [a["params"].get("speed") for a in acts_tg if a["cmd"] == "patrol_move"]
        self.assertAlmostEqual(fp_speeds[0], float(fleet["UAV-016"]["max_speed"]), places=2)
        self.assertTrue(pm_speeds and all(abs(s - 4.0) < 1e-3 for s in pm_speeds), pm_speeds)
        self.assertIn("从东北侧切入", r_tg["summary"]["reply"])

        # 3. Groups path: transit(speed="max") + patrol (default cruise_speed) keeps approach max & work cruise distinct
        r_grp = self._track(compile_and_plan({
            "groups": [{
                "group_id": "G1",
                "uav_filter": {"uav_ids": ["UAV-016"]},
                "tasks": [
                    {"action": "transit", "place": "淡水河口反登陆野战阵地", "speed": "max"},
                    {"action": "patrol", "place": "淡水河口反登陆野战阵地", "shape": "rectangle", "length": 100, "width": 60, "path_mode": "boundary", "entry_side": "southeast", "laps": 1},
                ],
            }]
        }))
        self.assertEqual(r_grp["status"], "OK")
        self.assertTrue(r_grp["validated"])
        art_grp = json.loads(Path(r_grp["artifact_file"]).read_text(encoding="utf-8"))
        acts_grp = art_grp["data"]["scenarios"][0]["synthesized_actions"]["UAV-016"]["actions"]
        fp_g = [a["params"].get("speed") for a in acts_grp if a["cmd"] == "follow_path"]
        pm_g = [a["params"].get("speed") for a in acts_grp if a["cmd"] == "patrol_move"]
        self.assertAlmostEqual(fp_g[0], float(fleet["UAV-016"]["max_speed"]), places=2)
        self.assertAlmostEqual(pm_g[0], float(fleet["UAV-016"]["cruise_speed"]), places=2)

        # 4. Track node with per-node flight_alt + slow speed + duration_s + max_distance_m
        r_trk = self._track(compile_and_plan({
            "uav_filter": {"uav_ids": ["UAV-162"]},
            "nodes": [
                {
                    "id": "S1", "action": "search",
                    "job": {"place": "新北深坑军事通信中继站", "offset": {"direction": "正东", "distance_m": 59}, "shape": "circle", "radius": 25, "path_mode": "boundary", "entry_side": "northwest", "direction": "ccw", "laps": 2},
                    "params": {"targets": ["油罐车"]},
                },
                {
                    "id": "K1", "action": "track", "flight_alt": 45, "speed": 4,
                    "params": {"target": "油罐车", "duration_s": 180, "max_distance_m": 2000},
                },
            ],
            "edges": [{"from": "S1", "to": "K1", "on": "found"}],
        }))
        self.assertEqual(r_trk["status"], "OK")
        self.assertTrue(r_trk["validated"])
        art_trk = json.loads(Path(r_trk["artifact_file"]).read_text(encoding="utf-8"))
        found_sc = next(sc for sc in art_trk["data"]["scenarios"] if sc.get("events", {}).get("S1") == "found")
        synth_162 = found_sc["synthesized_actions"]["UAV-162"]
        self.assertTrue(synth_162["fc_actions_validated"])
        trk_act = next(a for a in synth_162["actions"] if a["cmd"] == "track")
        self.assertAlmostEqual(trk_act["params"]["altitude"], 45.0, places=2)
        self.assertAlmostEqual(trk_act["params"]["speed"], 4.0, places=2)
        self.assertEqual(trk_act["params"]["duration_s"], 180)
        self.assertEqual(trk_act["params"]["max_distance_m"], 2000)

    def test_slow_speed_token_and_node_param_lifting(self):
        from uav_runtime.atomic.common import AtomicError
        from uav_runtime.budget_math import slow_speed_for_uav
        from uav_runtime.ir_resolver import load_full_fleet
        from uav_runtime.task_graph import validate as validate_graph

        fleet = {r["uav_id"]: r for r in load_full_fleet()}
        expected_slow_129 = slow_speed_for_uav(fleet["UAV-129"])
        expected_slow_016 = slow_speed_for_uav(fleet["UAV-016"])
        expected_slow_162 = slow_speed_for_uav(fleet["UAV-162"])
        self.assertLess(expected_slow_129, float(fleet["UAV-129"]["cruise_speed"]))
        self.assertLess(expected_slow_016, float(fleet["UAV-016"]["cruise_speed"]))

        # 1. Static pipeline with speed="slow"
        r_static_slow = self._track(compile_and_plan({
            "groups": [{
                "group_id": "G1",
                "speed": "slow",
                "uav_filter": {"uav_ids": ["UAV-129"]},
                "tasks": [{"action": "patrol", "place": "金门金宁野战防御阵地", "shape": "circle", "radius": 30, "path_mode": "boundary", "laps": 1}],
            }]
        }))
        self.assertEqual(r_static_slow["status"], "OK")
        self.assertAlmostEqual(r_static_slow["summary"]["participants"][0]["speed"], expected_slow_129, places=2)

        # 2. Static pipeline with speed="max", work_speed="slow"
        r_static_mix = self._track(compile_and_plan({
            "groups": [{
                "group_id": "G1",
                "speed": "max",
                "work_speed": "slow",
                "uav_filter": {"uav_ids": ["UAV-129"]},
                "tasks": [{"action": "patrol", "place": "金门金宁野战防御阵地", "shape": "circle", "radius": 30, "path_mode": "boundary", "laps": 1}],
            }]
        }))
        self.assertEqual(r_static_mix["status"], "OK")
        acts_mix = r_static_mix["summary"]["participants"][0]["actions"]
        fp_mix = [a["params"]["speed"] for a in acts_mix if a["cmd"] == "follow_path"]
        pm_mix = [a["params"]["speed"] for a in acts_mix if a["cmd"] == "patrol_move"]
        self.assertAlmostEqual(fp_mix[0], float(fleet["UAV-129"]["max_speed"]), places=2)
        self.assertAlmostEqual(pm_mix[0], expected_slow_129, places=2)

        # 3. Direct task_graph with transit(speed="max") + search(work_speed="slow") + track(speed="slow")
        r_tg_slow = self._track(compile_and_plan({
            "uav_filter": {"uav_ids": ["UAV-016"]},
            "nodes": [
                {"id": "M1", "action": "transit", "speed": "max", "params": {"target": "淡水河口反登陆野战阵地"}},
                {
                    "id": "S1", "action": "search", "work_speed": "slow",
                    "job": {"place": "淡水河口反登陆野战阵地", "shape": "circle", "radius": 175, "path_mode": "boundary", "entry_side": "northeast", "direction": "cw", "laps": 1},
                    "params": {"targets": ["油罐车"]},
                },
                {
                    "id": "K1", "action": "track", "speed": "slow",
                    "params": {"target": "油罐车", "duration_s": 120},
                },
            ],
            "edges": [{"from": "M1", "to": "S1", "on": "completed"}, {"from": "S1", "to": "K1", "on": "found"}],
        }))
        self.assertEqual(r_tg_slow["status"], "OK")
        self.assertTrue(r_tg_slow["validated"])
        self.assertIn("慢速", r_tg_slow["summary"]["reply"])
        art_tg = json.loads(Path(r_tg_slow["artifact_file"]).read_text(encoding="utf-8"))
        found_sc = next(sc for sc in art_tg["data"]["scenarios"] if sc.get("events", {}).get("S1") == "found")
        acts_tg = found_sc["synthesized_actions"]["UAV-016"]["actions"]
        self.assertAlmostEqual(next(a["params"]["speed"] for a in acts_tg if a["cmd"] == "follow_path"), float(fleet["UAV-016"]["max_speed"]), places=2)
        self.assertAlmostEqual(next(a["params"]["speed"] for a in acts_tg if a["cmd"] == "patrol_move"), expected_slow_016, places=2)
        self.assertAlmostEqual(next(a["params"]["speed"] for a in acts_tg if a["cmd"] == "track"), expected_slow_016, places=2)

        # 4. Misplaced node params.{work_speed,flight_alt} and top-level description are lifted cleanly via compile_and_plan
        r_lift = self._track(compile_and_plan({
            "uav_filter": {"uav_ids": ["UAV-162"]},
            "nodes": [
                {
                    "id": "S1", "action": "search", "description": "慢速边界搜索",
                    "job": {"place": "新北深坑军事通信中继站", "offset": {"direction": "正东", "distance_m": 59}, "shape": "circle", "radius": 25, "path_mode": "boundary", "laps": 1},
                    "params": {"targets": ["油罐车"], "work_speed": "slow", "flight_alt": 60},
                },
            ],
        }))
        self.assertEqual(r_lift["status"], "OK")
        self.assertTrue(r_lift["validated"])
        art_lift = json.loads(Path(r_lift["artifact_file"]).read_text(encoding="utf-8"))
        synth_lift = art_lift["data"]["scenarios"][0]["synthesized_actions"]["UAV-162"]
        pm_lift = next(a for a in synth_lift["actions"] if a["cmd"] == "patrol_move")
        self.assertAlmostEqual(pm_lift["params"]["speed"], expected_slow_162, places=2)
        self.assertAlmostEqual(pm_lift["params"]["waypoints"]["first"]["altitude"], 60.0, places=2)
        self.assertAlmostEqual(pm_lift["params"]["waypoints"]["last"]["altitude"], 60.0, places=2)
        self.assertIn("航高60米", r_lift["summary"]["reply"])

        # 5. Direct task_graph.validate gives explicit misplaced-field hint and still rejects unknown params
        with self.assertRaises(AtomicError) as ctx_misplaced:
            validate_graph({"nodes": [{"id": "K1", "action": "track", "params": {"work_speed": "slow"}}]})
        self.assertEqual(ctx_misplaced.exception.code, "INVALID_ARGUMENT")
        self.assertIn("节点顶层", str(ctx_misplaced.exception))
        with self.assertRaises(AtomicError) as ctx_unknown:
            validate_graph({"nodes": [{"id": "K1", "action": "track", "params": {"custom_speed": 100}}]})
        self.assertEqual(ctx_unknown.exception.code, "INVALID_ARGUMENT")

    def test_upstream_transit_approach_mixed_uav_filter_mutex_join_and_unbound_speed(self):
        from uav_runtime.budget_math import slow_speed_for_uav
        from uav_runtime.ir_resolver import load_full_fleet

        fleet = {r["uav_id"]: r for r in load_full_fleet()}

        # 1. Upstream transit(speed="max", entry_side="northeast") -> hover -> search -> track(speed="slow") under uav_filter
        r_up = self._track(compile_and_plan({
            "uav_filter": {"where": {"max_wind_speed": {"min": 15}}},
            "nodes": [
                {"id": "F1", "action": "transit", "place": "新北深坑军事通信中继站",
                 "offset": {"direction": "东南", "distance_m": 87}, "entry_side": "northeast", "speed": "max"},
                {"id": "H1", "action": "hover", "params": {"description": "就位后原地悬停"}},
                {"id": "S1", "action": "search",
                 "job": {"place": "新北深坑军事通信中继站", "offset": {"direction": "正东", "distance_m": 63},
                         "shape": "rectangle", "length": 93, "width": 50, "path_mode": "coverage", "entry_side": "west"},
                 "params": {"targets": ["燃烧的装甲车"]}},
                {"id": "K1", "action": "track", "flight_alt": 50, "speed": "slow",
                 "params": {"target": "燃烧的装甲车", "duration_s": 240, "max_distance_m": 2000}},
            ],
            "edges": [
                {"from": "F1", "to": "H1", "on": "completed"},
                {"from": "H1", "to": "S1", "on": "completed"},
                {"from": "S1", "to": "K1", "on": "found"},
            ],
        }))
        self.assertEqual(r_up["status"], "OK")
        self.assertTrue(r_up["validated"])
        self.assertIn("从东北侧切入", r_up["summary"]["reply"])
        art_up = json.loads(Path(r_up["artifact_file"]).read_text(encoding="utf-8"))
        found_up = next(sc for sc in art_up["data"]["scenarios"] if sc.get("events", {}).get("S1") == "found")
        uid_up = next(iter(found_up["synthesized_actions"]))
        acts_up = found_up["synthesized_actions"][uid_up]["actions"]
        cmds_up = [a["cmd"] for a in acts_up]
        self.assertIn("hover", cmds_up)
        fps_up = [a for a in acts_up if a["cmd"] == "follow_path"]
        self.assertGreaterEqual(len(fps_up), 2)
        self.assertAlmostEqual(fps_up[0]["params"]["speed"], float(fleet[uid_up]["max_speed"]), places=2)
        self.assertGreaterEqual(fps_up[0]["params"]["waypoints"]["count"], 3)

        # 2. Mixed explicit UAV-016 + uav_filter for unnamed relay transit(slow, southwest) -> observe + mutex join
        r_mix = self._track(compile_and_plan({
            "uav_filter": {"exclude_uavs": ["UAV-016"], "where": {"max_wind_speed": {"min": 13}}},
            "return_to_home": False,
            "nodes": [
                {"id": "M1", "uav_id": "UAV-016", "action": "transit", "place": "淡水河口反登陆野战阵地", "speed": "max"},
                {"id": "S1", "uav_id": "UAV-016", "action": "search",
                 "job": {"place": "淡水河口反登陆野战阵地", "shape": "rectangle", "length": 500, "width": 350,
                         "path_mode": "coverage", "entry_side": "west"},
                 "params": {"targets": ["燃烧的装甲车"]}},
                {"id": "R1", "uav_id": "UAV-016", "action": "report", "params": {"target": "燃烧的装甲车坐标"}},
                {"id": "RT", "uav_id": "UAV-016", "action": "return"},
                {"id": "M2", "action": "transit", "place": "淡水河口反登陆野战阵地", "speed": "slow", "entry_side": "southwest"},
                {"id": "H2", "action": "observe", "params": {"target": "燃烧的装甲车", "stop_condition": "target_out_of_region"}},
            ],
            "edges": [
                {"from": "M1", "to": "S1", "on": "completed"},
                {"from": "S1", "to": "R1", "on": "found"},
                {"from": "R1", "to": "RT", "on": "completed"},
                {"from": "S1", "to": "RT", "on": "not_found"},
                {"from": "R1", "to": "M2", "on": "completed"},
                {"from": "M2", "to": "H2", "on": "completed"},
            ],
        }))
        self.assertEqual(r_mix["status"], "OK")
        self.assertTrue(r_mix["validated"])
        self.assertIn("从西南侧切入", r_mix["summary"]["reply"])
        art_mix = json.loads(Path(r_mix["artifact_file"]).read_text(encoding="utf-8"))
        found_mix = next(sc for sc in art_mix["data"]["scenarios"] if sc.get("events", {}).get("S1") == "found")
        synth_mix = found_mix["synthesized_actions"]
        self.assertEqual(len(synth_mix), 2)
        self.assertIn("UAV-016", synth_mix)
        relay_uid = next(u for u in synth_mix if u != "UAV-016")
        self.assertGreaterEqual(float(fleet[relay_uid]["max_wind_speed"]), 13.0)
        relay_fp = next(a for a in synth_mix[relay_uid]["actions"] if a["cmd"] == "follow_path")
        self.assertAlmostEqual(relay_fp["params"]["speed"], slow_speed_for_uav(fleet[relay_uid]), places=2)

        # 3. "cruise" token overrides top-level "max", and unbound center_from search node keeps its speed="max"
        r_unb = self._track(compile_and_plan({
            "speed": "max",
            "return_to_home": False,
            "nodes": [
                {"id": "S1", "uav_id": "UAV-326", "action": "search", "speed": "cruise",
                 "job": {"place": "台北内湖国防部福利总处总库", "shape": "rectangle", "length": 500, "width": 400,
                         "path_mode": "coverage", "entry_side": "east"},
                 "params": {"targets": ["停放的导弹发射车"]}},
                {"id": "T1", "uav_id": "UAV-056", "action": "search", "speed": "max",
                 "center_from": {"from_step": "S1", "field": "target_position"},
                 "job": {"shape": "circle", "radius": 200, "path_mode": "coverage", "entry_side": "north"},
                 "params": {"targets": ["停放的导弹发射车"]}},
            ],
            "edges": [{"from": "S1", "to": "T1", "on": "found"}],
        }))
        self.assertEqual(r_unb["status"], "OK")
        self.assertTrue(r_unb["validated"])
        art_unb = json.loads(Path(r_unb["artifact_file"]).read_text(encoding="utf-8"))
        found_unb = next(sc for sc in art_unb["data"]["scenarios"] if sc.get("events", {}).get("S1") == "found")
        fe_056 = next(a for a in found_unb["synthesized_actions"]["UAV-056"]["actions"] if a["cmd"] == "fuel_explore")
        self.assertAlmostEqual(fe_056["params"]["max_vel"], float(fleet["UAV-056"]["max_speed"]), places=2)


if __name__ == "__main__":
    unittest.main()
