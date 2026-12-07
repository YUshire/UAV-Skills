# 2026-12-07 统一声明式任务编译器（v1.5）、四类确定性门控与统一交付草稿同步说明

基于远程 `origin/main`（`c89236d`，已合入 PR #14），本次同步 2026-12-04 至 2026-12-07 的 v1.5 统一声明式任务编译管线、四类前置确定性门控、地名繁简/同音模糊匹配、统一交付草稿与精简动作视图渲染，以及 7-Skill 文档瘦身与 99 项回归测试更新。

## 改动清单（三段式）

1、
改动：在保留 7 个既有 Skill 及其单项脚本入口的前提下，新增完整任务单一编译入口 `skills/mission-planning/scripts/plan_mission.py`，并将核心逻辑拆分为四段确定性管线：`uav_runtime/capability_registry.py`（7 原子算子封闭能力白名单与四类前置门控）、`uav_runtime/ir_resolver.py`（地点/偏移/直径解析、属性与环境筛选、极值排序及回溯互斥配机）、`uav_runtime/mission_compiler.py`（声明式 Mission IR 编译、静态 6 步流水线与任务图双引擎自动路由、多组独立隔离、并行转接力回退及单组超预算硬阻断）、`uav_runtime/draft_renderer.py`（`finalize_delivery_payload` 一致化交付草稿渲染与精简动作视图输出）；同步新增零依赖繁简转换与 GB2312 读音容错地名匹配模块 `uav_runtime/place_phonetics.py`。
原因：旧版完整任务由大模型手工串联查库、偏移、选机、航迹、目标校验与飞控组装等多步脚本，平均工具调用达 13+ 次、长轨迹易逼近 64k 上下文窗口，且多组独立任务在局部超预算或 4–5 机大动作文件回读时易出现残留分配泄露与分页读盘膨胀。
影响：完整飞行/巡逻/搜索/评估任务收敛为「翻译 IR → 1 步调用 `plan_mission.py` → 交付」；5,045 条全量批测平均工具调用降至 3.3 次、全量轨迹中位长度降至 ~12.3k tokens，且单组超预算严格硬阻断、1–5 机动作直接内联无误导读盘提示。

2、
改动：在 `uav_runtime/capability_registry.py`、`uav_runtime/seven_inputs.py` 与 `uav_runtime/task_graph.py` 中落位四类确定性前置门控：支持中文/标准键能力不匹配拦截（`requested_capabilities`）、物理/地理常识违背拦截（`commonsense_issues`）、用户指定形状或相对偏移新中心（`center_lon`/`center_lat`）缺尺寸时禁止借用库中登记尺寸并触发 `NEEDS_CLARIFICATION`/`MISSING_PARAMETER`，以及搜索任务（`action="search"`）缺具体 `targets` 时统一触发 `MISSING_SEARCH_TARGET`/`MISSING_PARAMETER` 拦截；同步在 `skills/mission-planning/SKILL.md` 明确禁止因缺目标将搜索偷换改写为 `patrol`。
原因：批测与轨迹审计发现，仅靠自然语言提示难以稳定堵住“偏移无尺寸借库”“无目标搜索偷换为巡逻”“违背物理常识塞入普通目标”等 null 边界漏拦问题。
影响：能力超界、缺地点/尺寸、搜索缺目标与违背常识全部下沉至代码层统一门控，单机耦合任务整条拦截、异机多组按组隔离不连坐。

3、
改动：新增 `uav_runtime/delivery_draft.py` 并接入 `skills/flight-control/scripts/assemble_plan.py`、`uav_runtime/graph_planner.py` 与 `uav_runtime/atomic/common.py`，使既有静态流水线、任务图及批量图均直接输出标准 `summary.delivery_draft`，并在 `compact_stdout_payload` 触发 `actions_file` 外置时自动把内联提示替换为 `FILE_ACTIONS_HINT`。
原因：避免模型反复手工拼装表格、边界声明与动作提示，消除“草稿提示读文件但未生成 `actions_file`”或“漏写未核对现场障碍/未验证识别能力”的交付漂移。
影响：无论走 `plan_mission.py` 还是既有单步/任务图脚本，均具备一致的交付草稿与动作文件引用契约。

4、
改动：精简重构 `AGENTS.md`（5.3 KB → 3.4 KB）、`skills/mission-planning/SKILL.md`（13.1 KB → 9.5 KB）、`plan-delivery.md`（9.6 KB → 4.3 KB）、`artifact-pipeline.md`、`diagnostics.md`、`task-graphs.md`、`skills/spatial-compute/SKILL.md` 与 `skills/target-detection/SKILL.md`，新增按需展开的 `skills/mission-planning/references/advanced-graph.md`；新增 `tests/test_v15_mission_compiler.py`（13 项编译器与门控回归测试）并扩充 `tests/test_summary_contracts.py`。
原因：削减常驻上下文与重复规则冲突，落实按需渐进式披露，并将多组超预算硬阻断、4 机内联无悬空读盘、四类 null 门控及繁简/同音地名匹配固化为自动化回归测试。
影响：全量单元测试增至 99 项并全部通过，`self_check.py --data` 通过；仓库内 `chat_with_bot/` 保持脱敏便携版本，未覆盖本地调试路径与大体积批测产出。

## 涉及文件

- `AGENTS.md`
- `README.md`
- `reviews/20261207-v15-mission-compiler-and-gating.md`
- `skills/flight-control/scripts/assemble_plan.py`
- `skills/mission-planning/SKILL.md`
- `skills/mission-planning/references/advanced-graph.md`
- `skills/mission-planning/references/artifact-pipeline.md`
- `skills/mission-planning/references/diagnostics.md`
- `skills/mission-planning/references/plan-delivery.md`
- `skills/mission-planning/references/task-graphs.md`
- `skills/mission-planning/scripts/plan_mission.py`
- `skills/spatial-compute/SKILL.md`
- `skills/target-detection/SKILL.md`
- `uav_runtime/atomic/common.py`
- `uav_runtime/capability_registry.py`
- `uav_runtime/delivery_draft.py`
- `uav_runtime/draft_renderer.py`
- `uav_runtime/graph_planner.py`
- `uav_runtime/ir_resolver.py`
- `uav_runtime/mission_compiler.py`
- `uav_runtime/place_phonetics.py`
- `uav_runtime/seven_inputs.py`
- `uav_runtime/task_graph.py`
- `tests/test_summary_contracts.py`
- `tests/test_v15_mission_compiler.py`

## 验证记录

- 发布仓库离线单测：`/data01/whyu11/uav_workspace/uav_runtime/.venv/bin/python -m unittest discover -s tests -q` → 98/99 通过（仅 `test_shared_missions.py` 中 1 项子进程用例依赖仓库内本地 `uav_runtime/.venv`，该目录在 `.gitignore` 中不入库）。
- 运行工作区全量补验：`uav_runtime/.venv/bin/python -m unittest tests/test_shared_missions.py -q` → `Ran 12 tests in 18.232s — OK`（合计 99/99 全通过）。
- 数据与入口自检：`uav_runtime/.venv/bin/python uav_runtime/self_check.py --data` → `status: OK`（`geo_library: 530`、`uav_status: 414`、`uav_resource: 414`）。
