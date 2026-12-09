# 2026-12-09 搜索时限 1200s 硬上限门控、裸“逐圈”口径对齐与任务图覆盖巡逻摘要修复同步说明

基于远程 `origin/main`（`d16d10e`，已合入 PR #16 原子技能自由组合路由），本次同步 2026-12-09 的智能体框架核心修复：单段自主搜索时限 1200 秒硬上限前置拦截、裸写“逐圈”与同心圆收缩/扩张的边界澄清、任务图覆盖巡逻摘要文案修正及对应回归测试。

## 改动清单（三段式）

1、
改动：在 `uav_runtime/capability_registry.py` 中新增常量 `MAX_SEARCH_TIMEOUT_S = 1200.0`、`UNSUPPORTED_CAPABILITIES["search_timeout_exceeded"]`（含别名 `search_timeout_limit` / `timeout_exceeded`）与 `_check_search_timeout` 检查函数，并在 `check_mission_capabilities` 中覆盖顶层、`groups`、`tasks` 及 `nodes`（含嵌套 `job` / `params`）的 `search_timeout` / `timeout_sec` 参数；同步更新 `wall_clock_total_timeout` 说明，且保留底层 `assemble_plan.py` / `submit_queue_batch.py` 默认 `1200.0` 秒与既有任务图接口不变。
原因：批测中出现要求 30 分钟（1800 秒）限时搜索的任务，此前规划器仅在 `fuel_explore` 默认使用 1200 秒，未对显式超过 1200 秒的请求做确定性拦截，导致超限请求直接通过校验或被模型私自截断。
影响：凡单段搜索时限严格大于 1200 秒的请求均由编译器确定性前置拦截（单组直接返回 `UNSUPPORTED_CAPABILITY`，多组独立任务按组隔离放行合法组）；`<= 1200` 秒的搜索阶段时限继续正常规划。

2、
改动：更新 `skills/mission-planning/SKILL.md` 的能力边界与字段速查：明确**未指明“由外向内收 / 自圆心向外推”的普通“逐圈搜索 / 环形逐圈 / 圆面逐圈覆盖 / 多机交替逐圈”**均受支持、严禁误拦，仅明确要求“螺旋”或“由外向内收 / 自圆心向外推”时才拦截；同时区分整趟墙钟硬限时（`wall_clock_total_timeout`）与单段搜索限时（`search_timeout` 上限 1200 秒，超限须如实传入数值交工具拦截、严禁私自截断）。
原因：全量批测发现模型对裸写“逐圈”存在明显迷茫，误拦了数十条正常圆面逐圈任务，同时对超 1200 秒搜索时限偶发私自截断为 1200 秒蒙混过关。
影响：57 条受影响样本重跑中，6/6 裸写“逐圈”全部正常规划通过、4/4 超限 30 分钟搜索全部精准拦截，且 `AGENTS.md + skills/mission-planning/SKILL.md` 保持在 13,853 B（`< 16,000 B` 预算内）。

3、
改动：修复 `uav_runtime/graph_planner.py` 渲染任务图摘要时的动作标签逻辑——对 `action == "patrol"` 节点按 `job_path_mode(job, kind)` 区分输出“边界巡逻”（`boundary`）与“覆盖巡逻”（`coverage`），不再一律沿用 `LABELS["patrol"] = "边界巡逻"`；同步在 `tests/test_v15_mission_compiler.py` 新增 `test_search_timeout_upper_bound_gating`、在 `tests/test_task_graph.py` 新增 `test_patrol_summary_follows_path_mode`。
原因：此前覆盖巡逻进入任务图引擎时，底层虽按 `coverage` 生成航点，但 `summary.reply` 仍固定打印“边界巡逻”，导致下游人工复核与 RM 评分误将合法的覆盖巡逻轨迹判为静默替换为边界巡逻。
影响：任务图摘要与实际规划模式严格一致，彻底消除“覆盖巡逻被写成边界巡逻”的摘要漂移，并固化为自动化回归测试。

## 涉及文件

- `README.md`
- `reviews/20261209-timeout-gating-and-coverage-summary.md`
- `skills/mission-planning/SKILL.md`
- `uav_runtime/capability_registry.py`
- `uav_runtime/graph_planner.py`
- `tests/test_v15_mission_compiler.py`
- `tests/test_task_graph.py`

## 验证记录

- 工作区全量单测：`uav_runtime/.venv/bin/python -m unittest discover -s tests -q` → 101 项全部通过（`OK`），入口字节数 `AGENTS.md + skills/mission-planning/SKILL.md = 13,853 B < 16,000 B`。
- 发布仓库关键回归单测：`/data01/whyu11/uav_workspace/uav_runtime/.venv/bin/python -m unittest tests/test_v15_mission_compiler.py tests/test_task_graph.py -q` → 52 项全部通过（`OK`）。
- 数据与入口自检：`uav_runtime/.venv/bin/python uav_runtime/self_check.py --data` → `status: OK`。
- *说明：发布仓库中 `chat_with_bot/` 与 `nanobot-source/` 继续保持脱敏便携版本，未覆盖本地调试路径及批测数据；SFT/RM 评分管线仍在独立分支 `review/20261208-sft-reward-pipeline` 维护。*
