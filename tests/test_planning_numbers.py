import unittest
from uav_runtime.atomic.common import AtomicError
from uav_runtime.mission_compiler import compile_and_plan
from uav_runtime.ir_resolver import sort_candidates_by_prefer
from uav_runtime.budget_math import available_range_m, available_time_s


class PlanningNumbers(unittest.TestCase):
    def test_budget(self):
        self.assertAlmostEqual(available_range_m(618.6,86,25),438.77441860465)
        self.assertAlmostEqual(available_time_s(6,86,25),219.6)

    def test_invalid_numbers(self):
        for key in ("speed", "work_speed", "flight_alt"):
            bad_vals = (0, -1, True, "slow", float("inf")) if key == "flight_alt" else (0, -1, True, "fast", float("inf"))
            for bad in bad_vals:
                for req in ({"groups": [{key: bad, "tasks": [{"action": "hover"}]}]},
                            {key: bad, "nodes": [{"id": "A", "action": "hover"}]}):
                    with self.subTest(key=key, bad=bad), self.assertRaises(AtomicError) as err:
                        compile_and_plan(req)
                    self.assertEqual(err.exception.code, "INVALID_ARGUMENT")

    def test_order(self):
        rows=[dict(uav_id=str(i),emi_resistance_level=v,_dist_m=i)
              for i,v in enumerate(("low","high","medium"))]
        sort=lambda spec:[x["uav_id"] for x in sort_candidates_by_prefer(rows,spec,True)]
        self.assertEqual(sort("emi_resistance_level"),["1","2","0"])
        self.assertEqual(sort("+emi_resistance_level"),["0","2","1"])
        self.assertEqual(sort("dist_m"),["0","1","2"])
        with self.assertRaisesRegex(AtomicError,"emi_resistance_level"):
            sort("emi_resistance")

    def test_group_speed_isolation(self):
        from uav_runtime.ir_resolver import load_full_fleet
        fleet = {x["uav_id"]: x for x in load_full_fleet()}
        groups = []
        for uid in ("UAV-002", "UAV-003"):
            x = fleet[uid]
            groups.append(dict(uav_id=uid, tasks=[
                dict(action="patrol", center_lon=x["longitude"] + .001,
                     center_lat=x["latitude"], shape="rectangle",
                     length=40, width=20, path_mode="boundary"),
                dict(action="hover", duration_s=10)]))
        groups[0]["work_speed"] = 2
        res = compile_and_plan(dict(groups=groups, mode="feasibility_only"))
        self.assertEqual(res["status"], "OK")

        def patrol_speeds(obj):
            if isinstance(obj, dict):
                if obj.get("cmd") == "patrol_move":
                    yield obj["params"]["speed"]
                for value in obj.values():
                    yield from patrol_speeds(value)
            if isinstance(obj, list):
                for value in obj:
                    yield from patrol_speeds(value)

        self.assertCountEqual(patrol_speeds(res["summary"]), [2, fleet["UAV-003"]["cruise_speed"]])
