# 条件任务图与高级图结构写法（仅触发条件/动态引用时读取）

当用户任务包含**条件分支（发现/未发现/超时）**、**发现后动态位置**、**多机接力观察**或**录像起止绑定**时，向 `skills/mission-planning/scripts/plan_mission.py` 直接传入顶层 `nodes` 与 `edges`（仍支持每节点内联 `place`、`offset`、`diameter` 及顶层 `uav_filter`、`env`、`requested_capabilities`、`commonsense_issues`）：

## 核心字段
- 顶层：`nodes`（1..64）、`edges`（`{"from":"S1","to":"T1","on":"completed|found|not_found|timeout"}`）、`flight_alt`、`speed`（数值、`"max"` 表示按逐机 `max_speed` 全速，或 `"slow"` 表示按巡航速 50% 慢速；未指定时省略沿用巡航速）、`work_speed`（仅作业段速度，可填数值、`"max"` 或 `"slow"`，无需先查库猜测慢速值）、`search_timeout`、`return_to_home`、`uav_ids` / `uav_filter`、`constraints`（`fixed_assignments` / `allowed_assignments` / `required_drones` 正整数 / `collaboration_mode:"relay"|"parallel"`）。
- 节点：`id`、`action`、`uav_id`（单机固定填；多机共担或自动选机时省略）、`actor_mode: "discoverer"`（由最先发现目标的机执行）、`join: "all"|"any"`（汇合互斥分支用 `"any"`）、可选 `speed`（数值、`"max"`、`"slow"` 或 `"cruise"`）/`work_speed`（单段速度覆写，支持数值、`"max"`、`"slow"` 或 `"cruise"`；`transit` 紧接同地 `search`/`patrol` 时其 `speed` 仅作用于进场 `follow_path`，不覆盖作业段速度）/`flight_alt`（单段航高覆写，如跟踪段降高）、`job`（仅 `search`/`patrol`，支持八向 `entry_side` 与 `"center_from": {"from_step": "S1", "field": "target_position"}` + 明确 `shape` 与尺寸）、`params`（`targets`、`target`、`entry_side`（`transit` 也支持八向进近切入）、`duration_s`、`max_distance_m`、`stop_condition:"target_out_of_region"`、`mode`、`description`、`until_step`）。

## 示例（找到后跟踪 + 越界停止，找不到转搜另一区）
```json
{
  "uav_filter": {"uav_ids": ["UAV-172"]},
  "nodes": [
    {"id": "S1", "action": "search", "job": {"place": "宜兰礁溪野战防空阵地", "shape": "circle", "radius": 20}, "params": {"targets": ["穿黄色上衣的人"]}},
    {"id": "T1", "action": "track", "params": {"target": "穿黄色上衣的人", "stop_condition": "target_out_of_region"}},
    {"id": "S2", "action": "search", "job": {"place": "宜兰礁溪野战防御阵地", "shape": "circle", "radius": 20}, "params": {"targets": ["穿黄色上衣的人"]}}
  ],
  "edges": [
    {"from": "S1", "to": "T1", "on": "found"},
    {"from": "S1", "to": "S2", "on": "not_found"}
  ]
}
```
