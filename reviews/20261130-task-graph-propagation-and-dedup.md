# 2026-11-30 任务图执行机自动归属、多分支去重压缩与连续返航修复同步说明

基于远程 `origin/main`（`be2e9bf`，已合入 PR #10），本次同步 2026-11-28 至 2026-11-30 针对 300 条全量批测与 24 条定向复测暴露出的任务图执行机归属、多分支体积膨胀、连续任务中段返航及路由边界修复。

## 改动清单（三段式）

1、
改动：在 `uav_runtime/task_graph.py` 与 `uav_runtime/graph_planner.py` 中完善单机任务图的执行机自动归属与航程核算：放开节点 `params` 的 `lon`/`lat`/`longitude`/`latitude` 坐标传入，增强 `_resolve_transit_dest()` 对显式坐标、带半球标识坐标及地点库最长名/别名匹配的解析；当顶层 `uav_ids` 为单机或 `required_drones == 1` 时自动将该机绑定到所有未显式标 `uav_id` 的非几何节点（含 `transit`/`hover`/`report`/`set_mode`/`track`），纯飞行未点名任务自动从可达候选中择优 1 架；允许 `constraints.fixed_assignments` 中的非几何节点透明提升到节点 `uav_id` 而不再报错打回；对已知全航段合成动作强制复核 `RANGE_BUDGET` 与 `FLIGHT_RADIUS`。
原因：批测发现模型只在顶层填 `uav_ids` 或 `required_drones: 1`、或把非几何节点写进 `fixed_assignments` 时，规划器因非几何节点缺 `uav_id` 而跳过算账与动作组装，甚至诱发“先画 10 米假圆走 `--pipeline`”导致 `report` 动作丢失。
影响：单机纯飞行、坐标回传与混合任务图均能一次正确核算电量并产出含 `follow_path`/`hover`/`report` 的完整动作序列。

2、
改动：在 `uav_runtime/graph_planner.py` 中修复中段返航复位、冗余转场合并与多分支等价去重：仅当某机最后一步飞行动作才是 `return`/`land` 时才抑制尾端自动返航，中段 `return` 后继接新作业时自动复位并保留末尾返航与 `land`；新增 `_is_redundant_approach_transit()` 识别并合并紧邻同中心区域作业前的冗余 `transit`（同步在 `_timing()` 中置零避免重复计程）；将 `_compact_scenarios()` 的等价分支动作去重门槛放宽至 `>= 2` 分支并在比对时忽略每分支不同的 `task_id`，同时在超预算分支不附带无效动作 JSON。
原因：批测暴露前段要求返航的多任务在第二段结束后跳过返航原地降落、区域作业前冗余 `transit` 造成“先飞中心再折返角点”虚增数百米航程，以及 3/9 分支摘要重复膨胀踩中 10,000 字符截断引发多轮拆文件爆上下文。
影响：多分支任务图摘要体积大幅压缩（典型 3 分支降至 10KB 以内），中段返航与同中心转场均可精准核算。

3、
改动：在 `uav_runtime/atomic/allocation.py` 中扩展 `_infeasibility_diagnosis()`，当单机连续多作业求解不可行时直接给出逐段转场/作业里程与 `RANGE_BUDGET`/`TIME_BUDGET` 对比明细。
原因：此前单机串联超预算仅返回 `UNDETERMINED`，诱发模型在思考链中用三角函数长篇手算球面距离并反复试错。
影响：串联不可行时一次给出确切瓶颈数据与分段明细，显著压低思考轮次与 token 消耗。

4、
改动：精简更新 `AGENTS.md`、`skills/trajectory-generation/SKILL.md`、`skills/mission-planning/SKILL.md`、`skills/mission-planning/references/task-graphs.md`、`artifact-pipeline.md`、`plan-delivery.md` 与 `skills/data-query/SKILL.md`：明确指派/选定无人机任务（含直给经纬度）一律走 `mission-planning` 禁止落入 `offline-preview`；纯点对点飞抵/回传坐标走任务图禁止虚构小圆；明确连续多搜索“完成前项”用 `on: "completed"`；多机独立任务仅拦截超界子任务不连坐；查性能极值先筛周边可达机、按坐标反查用小范围精确过滤、同机多条件先查交集；固定 1 行边界脚注并禁用内部术语。
原因：解决误路由航迹预览、全表拉取截断、伪冲突反问、多机连坐及内部字段外露等问题。
影响：整体路由收敛性与合规性显著提升。

5、
改动：在 `tests/test_task_graph.py` 新增 7 项回归测试，覆盖已知坐标纯飞行、3 圈边界搜索速度分层、圆形覆盖巡逻、单机 `uav_ids`/地名 `transit` 自动绑定、未点名 `transit + report` 自动选机、9 分支等价去重、中段 `return` 复位、同中心冗余 `transit` 合并与非几何节点 `fixed_assignments` 提升。
原因：将本轮第一性原理修复固化为离线自动化检查。
影响：全量单元测试增至 67 项并全部通过。

## 涉及文件

- `AGENTS.md`
- `skills/data-query/SKILL.md`
- `skills/mission-planning/SKILL.md`
- `skills/mission-planning/references/artifact-pipeline.md`
- `skills/mission-planning/references/plan-delivery.md`
- `skills/mission-planning/references/task-graphs.md`
- `skills/trajectory-generation/SKILL.md`
- `uav_runtime/atomic/allocation.py`
- `uav_runtime/graph_planner.py`
- `uav_runtime/task_graph.py`
- `tests/test_task_graph.py`

## 验证记录

- 运行时单元测试：`uav_runtime/.venv/bin/python -m unittest discover -s tests -q` → `Ran 67 tests in 25.542s — OK`。
- 数据与入口自检：`uav_runtime/.venv/bin/python uav_runtime/self_check.py --data` → `status: OK`（`geo_library: 530`, `uav_status: 414`, `uav_resource: 414`）。
