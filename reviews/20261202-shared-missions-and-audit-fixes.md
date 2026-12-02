# 2026-12-02 2–5机分工协作扩展、295题全量轨迹诊断修复与规则对齐同步说明

基于远程 `origin/main`（`5c26c09`，已合入 PR #11），本次同步 2026-12-01 至 2026-12-02 的 2–5 机共担协作架构升级，以及针对 295 题全量批测轨迹逐条诊断暴露出的计时、航程、分支与技能路由修复。

## 改动清单（三段式）

1、
改动：将多机共担求解与几何分片由固定双机扩展至 **1..5 机（支持上限 64）**：在 `uav_runtime/solver/solve_scenario.py`、`uav_runtime/planning/scheduler.py`、`uav_runtime/planning/allocation_contract.py`、`uav_runtime/atomic/allocation.py` 中引入整数共担份额与精确线性化 `1/c`、`collaboration_mode`（`parallel`/`relay`）与 `max_uavs_per_job`；在 `uav_runtime/area_route.py`、`seven_geometry.py`、`planning_geometry.py`、`seven_inputs.py` 中实现多圈边界等弧长切片 `boundary_segments`、真圆条带切片 `circle_strip_segments` 及扇区分片 `circle_sector_segments`（小圆 `ceil(2R/lane) < 机数` 时自动切扇区防退化）；在 `uav_runtime/atomic/selection.py`、`mission.py`、`pipeline.py`、`skills/data-query/SKILL.md` 中新增机型/起降模式过滤、极值排序、`top_k` 与多机分担诊断。
原因：原求解器与几何拆分硬编码双机 `0.5*q` 与矩形对半切，无法支撑 3–5 机分段贴边、扇区覆盖及交替接力任务；同时小圆多机条带会退化成单条直径线被切成多段 2 点直线。
影响：2–5 机矩形/圆形边界分段、圆内条带/扇区覆盖与 `relay` 接力全链路编译进 `patrol_move`/`follow_path` 并通过飞控校验。

2、
改动：修复 `uav_runtime/graph_planner.py` 中 `_timing()` 的双重时间预留 Bug：定航点搜索（`boundary`/`circle_strip`/`circle_sector`）按真实航段耗时计，仅开放式 `fuel_explore` 预留 `timeout_sec`；同步按每机独立的 `uav_node_end[(uid, nid)]` 核算滞空时长，不再把共享节点最慢机的 `clock[nid]` 强加给已完工近机。
原因：295 题全量批测中有 63 题触发 `TIME_RESERVATION` 误报，实测短段巡逻（如 37.5 秒）或近机被强制按 1200 秒或最远机返回时刻加和导致虚高超预算。
影响：近机与确定性路径不再被同伴耗时或开放搜索超时误杀，时间预算精准贴合各机真实滞空区间。

3、
改动：修复 `uav_runtime/planning_geometry.py` 与 `graph_planner.py` 的航程终点偏移问题：自主框搜 `fuel_explore` 返回锚点改回对称中心，未指定 `entry_side` 的闭合边界巡逻自动旋转到距进场点最近的顶点切入；在 `uav_runtime/task_graph.py` 中，当搜索节点未显式区分 `not_found`/`timeout` 出边时将两者合并为单一 `not_found` 分支。
原因：固定东向扫线退出点与正东起飞点使 `case_id=210`（差 3.4m）、`case_id=259`（差 21.1m）在真实总程可达的情况下被多算 60–69m 误判 `RANGE_BUDGET`；而机械枚举 `found/not_found/timeout` 三支诱发大模型冗余思考。
影响：边界可达用例精确通过，多分支图体积与无意义分支思考显著压降。

4、
改动：在 `uav_runtime/seven_inputs.py` 中明确用户形状/尺寸覆盖与缺参拦截契约：显式指定 `shape` 且附尺寸时完全覆盖库中登记区；显式指定 `shape`（无论与库是否同形）但缺对应尺寸或为 `null` 时，禁止借用库中登记尺寸，直接报 `MISSING_PARAMETER` 进入反问；仅未另定形状时沿用登记区。
原因：对齐用户显式形状指令与库表默认区域的边界约定，杜绝“指定了圆形/矩形却未给半径/长宽时静默借库”的隐患。
影响：有尺寸以用户为准、缺尺寸必反问，无静默借库风险。

5、
改动：更新 `AGENTS.md`、`skills/mission-planning/SKILL.md`、`artifact-pipeline.md`、`task-graphs.md`、`plan-delivery.md`、`diagnostics.md`、`mission-orchestration/SKILL.md`、`spatial-compute/SKILL.md` 及 `data-query/SKILL.md`：放开“逐圈/环形逐圈”与“保持链路”按正常任务规划不拦截；分段/分头/包干/接力默认使用 `collaboration_mode: "relay"`（并在 `SHARED_JOB_TIME_BUDGET` 诊断中优先切 `relay` 恢复）；严禁把同一区域 2–5 机共担手拆成多张单机图；强化含回报/记录/跟踪/中途返航必走 `task-graphs.md` 且禁止英文开场白；并在 `tests/test_shared_missions.py` 与 `tests/test_task_graph.py` 新增回归测试。
原因：解决批测中模型手拆多机整圆、错走 `--pipeline` 吞掉 `report`、非同步任务误用 `parallel` 死锁及英文过渡句外露等问题。
影响：全量单元测试增至 82 项并全部通过。

## 涉及文件

- `AGENTS.md`
- `skills/data-query/SKILL.md`
- `skills/flight-control/scripts/assemble_plan.py`
- `skills/mission-orchestration/SKILL.md`
- `skills/mission-planning/SKILL.md`
- `skills/mission-planning/references/artifact-pipeline.md`
- `skills/mission-planning/references/diagnostics.md`
- `skills/mission-planning/references/plan-delivery.md`
- `skills/mission-planning/references/task-graphs.md`
- `skills/spatial-compute/SKILL.md`
- `uav_runtime/area_route.py`
- `uav_runtime/atomic/allocation.py`
- `uav_runtime/atomic/common.py`
- `uav_runtime/atomic/selection.py`
- `uav_runtime/graph_planner.py`
- `uav_runtime/mission.py`
- `uav_runtime/pipeline.py`
- `uav_runtime/planning/allocation_contract.py`
- `uav_runtime/planning/scheduler.py`
- `uav_runtime/planning_geometry.py`
- `uav_runtime/seven_geometry.py`
- `uav_runtime/seven_inputs.py`
- `uav_runtime/solver/solve_scenario.py`
- `uav_runtime/task_graph.py`
- `tests/test_shared_missions.py`
- `tests/test_summary_contracts.py`
- `tests/test_task_graph.py`

## 验证记录

- 运行时单元测试：`uav_runtime/.venv/bin/python -m unittest discover -s tests -q` → `Ran 82 tests in 35.252s — OK`。
- 数据与入口自检：`uav_runtime/.venv/bin/python uav_runtime/self_check.py --data` → `status: OK`。
