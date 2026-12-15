# 2026-12-15 速度令牌 `"max"`、任务级参数提升、定性航高默认约定与 `prefer` 校验同步说明

基于 `origin/review/20261210-atomic-skill-and-session-path-rules`（`89cbcf6`，其父提交为 `origin/main` `eed1145`），本次全量比对本地工作区（`AGENTS.md`、`skills/`、`uav_runtime/`、`tests/`、`data/`、`nanobot-source/`）与远端仓库的差异，同步 2026-12-10 之后的框架运行时、技能文档与回归测试改动。

## 改动清单（三段式）

1、
改动：在 `uav_runtime`（`mission_compiler.py`、`seven_geometry.py`、`ir_resolver.py`、`task_graph.py`、`graph_planner.py`）中新增全速语义令牌 `"speed": "max"`（兼容 `"max_speed"`/`"full"`/`"full_speed"` 及 `speed_mode`），支持按所选机型自动解析逐机 `max_speed`；支持在 `tasks[]` / `nodes[]` 上分别设置单段 `speed`、`work_speed`（含不同任务段混用速度自动转入任务图引擎），并自动提升无歧义的任务级 `flight_alt`/`speed`/`work_speed`。
原因：历史轨迹审计显示，未点名机型或指定全速/分段速度任务中，模型容易遗漏 `speed`、直接抄写选机条件 `where.cruise_speed`，或把 `flight_alt`/`speed` 写在 `tasks[]` 层被编译器静默忽略，导致实际按巡航速或默认航高规划。
影响：全速规划不再依赖先查库再硬编码数值，静态流水线与任务图均统一按所选机 `max_speed` 校验与核算，同时支持单机同趟多段混速与任务级参数自动生效；新增参数校验覆盖非法速度/航高/环境数值。

2、
改动：在 `uav_runtime/ir_resolver.py` 中加固 `prefer` 排序字段与方向校验，新增 `emi_resistance_level` 等级映射（`high > medium > low`）并拦截非法排序字段名或非 `asc`/`desc` 顺序；同步新增 `tests/test_planning_numbers.py` 并在 `tests/test_v15_mission_compiler.py` 新增 `test_fullspeed_max_token_and_task_level_params` 回归用例。
原因：排序偏好传错字段名（如 `emi_resistance`）或字符串等级字段未映射数值时，原先可能静默失效或行为不一致；非法数值输入（`0`、负数、`bool`、`inf`、未知字符串）也需要前置明确报 `INVALID_ARGUMENT`。
影响：选机排序和数值校验行为完全确定且可回归验证，多组 `work_speed` 隔离及预算公式均有自动化单测保护。

3、
改动：更新 6 份技能及参考文档：
- `skills/mission-planning/SKILL.md` 及 `references/{advanced-graph,artifact-pipeline,task-graphs}.md`：明确速度铁律（全速直接填 `"speed": "max"`、慢速填低于巡航速的 `work_speed`、支持单段速度覆写、严禁抄写 `where.cruise_speed`），明确「高空」默认 `50 m`、「低空」默认 `10 m` 及明确数字航高与水平偏移距离的区分，补充 `prefer` 真实字段名与 `entry_side`/`direction` 必填提示，并修正多组示例（移除 G1 误抄 `"speed": 10.6`，在 G2 示范 `"speed": "max"`）。
- `skills/data-query/references/table-schema.md`：对齐 `max_up_speed`/`max_down_speed`（任务图区域起降时间预留）、`max_wind_speed`/`emi_resistance_level`/`max_operating_temp`/`min_operating_temp`（完整任务显式 `env` 校验与 `prefer` 排序）说明。
- `skills/trajectory-generation/references/planning-routes.md`：将剩余电量下限表述对齐代码实际逻辑 `max(20%, return_reserve)`。
原因：使技能提示词与最新运行时行为保持一致，消除历史文档对风速/温度/起降速度/剩余电量预留/定性航高与全速填法的滞后或歧义。
影响：入口总字节数 `AGENTS.md`（`3,869 B`）+ `skills/mission-planning/SKILL.md`（`11,993 B`）= `15,862 B`（仍低于 `16,000 B` 预算上限）。

## 与远端仓库全量差异核对结论

以远端 `origin/main`（`eed1145`）为基线：
- 前置提交 `89cbcf6`（`origin/review/20261210-atomic-skill-and-session-path-rules`，尚未合入 `main`）包含 2026-12-10 的 3 份规则文档更新（`AGENTS.md`、`skills/data-query/SKILL.md`、`skills/mission-orchestration/SKILL.md`）。
- 本提交在此之上补齐 2026-12-10 至今的全部 `skills/`、`uav_runtime/`、`tests/` 改动。

| 目录 / 模块 | 核对结果 | 处理说明 |
| :--- | :--- | :--- |
| `AGENTS.md`、`skills/`、`uav_runtime/`、`tests/` | **已全量同步（0 差异）** | 仅排除工作区误留的 1 个运行时产物 `skills/mission-planning/artifacts/requests/ir_songshan_two_groups.json`。 |
| `nanobot-source/` vs 本地 `/data01/whyu11/nanobot` | **0 实质差异** | PR #18 已同步全部并发隔离改动，仅剩 `SOURCE_MANIFEST.json` 已登记的 11 个纯空白差异文件。 |
| `data/` | 核心三库 **0 差异** | `geo_library.db`、`uav_resource.db`、`uav_status.db` 与远端完全一致；本地辅助脚本、备份及 Excel 不入库。 |
| `chat_with_bot/` 与 `docs/score_prompt.md` | 不覆盖远端便携版 | 本地批测与 SFT/RM 评测管线（`chat_with_bot/转换/`、`docs/score_prompt.md`）不在主干便携版范围，保持隔离。 |

## 涉及文件

- `skills/data-query/references/table-schema.md`
- `skills/mission-planning/SKILL.md`
- `skills/mission-planning/references/advanced-graph.md`
- `skills/mission-planning/references/artifact-pipeline.md`
- `skills/mission-planning/references/task-graphs.md`
- `skills/trajectory-generation/references/planning-routes.md`
- `uav_runtime/graph_planner.py`
- `uav_runtime/ir_resolver.py`
- `uav_runtime/mission_compiler.py`
- `uav_runtime/seven_geometry.py`
- `uav_runtime/task_graph.py`
- `tests/test_planning_numbers.py`
- `tests/test_v15_mission_compiler.py`
- `README.md`
- `reviews/20261215-speed-altitude-and-prefer-rules.md`

## 验证记录

- 全量单测：发布仓库运行 105/106 项通过（唯一报错项 `test_boundary_cost_alignment_payload_intersection_fc_validation_batch_and_offset` 因发布仓库不含本地 `uav_runtime/.venv` 目录，在零差异的本地工作区单独复跑通过，合计 **106/106 全部通过**）。
- 数据与入口自检：`PYTHONPATH=. uav_runtime/.venv/bin/python uav_runtime/self_check.py --data` → **`status: OK`**（`geo_library: 530`, `uav_status: 414`, `uav_resource: 414`）。
- 入口文档字节预算：`AGENTS.md`（`3,869 B`）+ `skills/mission-planning/SKILL.md`（`11,993 B`）= **`15,862 B < 16,000 B`**。
- 工作区对齐核验：`AGENTS.md`、`skills/`、`uav_runtime/`、`tests/` 与本地工作区零差异。
