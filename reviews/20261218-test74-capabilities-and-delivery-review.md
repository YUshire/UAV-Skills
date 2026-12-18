# 2026-12-18 定向组合约束能力补齐、交付复核与重复试跑保护同步说明

基于 `origin/main`（`0aa92b1`，已合并 PR #20 `review/20261217-vllm-reasoning-effort-and-rm-pipeline`），针对 `test_74` 定向评估暴露出的四类组合约束缺口（斜向切入、多段分速、逐节点航高及 `track`/`observe`/`scan` 参数落实）以及交付声明可信度与重复试跑问题，同步本轮代码、技能文档、客观审计、出口复核与单测更新。

## 改动清单（三段式）

1、
改动：扩展 `uav_runtime/area_route.py` 与 `uav_runtime/seven_inputs.py` 支持 8 个切入方向（新增 `northeast`、`northwest`、`southeast`、`southwest`），新增 `normalize_entry_side()` 统一归一化英文及中英文斜向/正方向别称；在 `_side_anchor()` 中为矩形区域映射至对应四角点、为圆形区域映射至 45° 方位边界点，同步更新 `boundary()`、`sweep()`、`query_area()`、`circle_sector_segments()` 及 `graph_planner.py` 摘要中文渲染。
原因：原运行时仅接受东/南/西/北四个正方向，导致用户指定东南/西南/东北/西北切入时频繁触发 `INFEASIBLE` 参数报错，或被静默改写/丢弃为正方向。
影响：所有流水线与任务图均原生支持 8 方向切入及常见中文别称，不改变既有四正方向行为与几何计算结果。

2、
改动：修复 `uav_runtime/graph_planner.py` 中合并冗余接近转场（`_is_redundant_approach_transit()`）时丢弃 `transit.speed` 与 `transit.flight_alt` 的缺陷，改为以 `pending_approach_speed` / `pending_approach_alt` 仅透传至下一几何节点的接近 `follow_path` 段（绝不污染 `patrol_move` / `fuel_explore` 的作业速度），并令 `return` 节点遵循段级 `leg_speed`；同步调整 `uav_runtime/mission_compiler.py` 的 `_compile_groups_to_graph()`，当区域作业前的 `transit` 显式携带 `speed` 或 `flight_alt` 时保留该转场节点，由图规划器精准挂接到接近段。
原因：当用户要求“全速飞至某区、慢速搜索、巡航返航”等多段分速组合时，同中心 `transit` 被折叠导致转场速度静默退回默认巡航速度，形成严重静默约束违背。
影响：多段分速（如转场 `"max"`、作业慢速、返航巡航）可在 `groups` 与 `task_graph` 两条入口均完整落实到可执行动作参数；未指定分段速度的既有任务行为保持不变。

3、
改动：在 `uav_runtime/task_graph.py` 允许节点级 `flight_alt`（`> 0.3`）以及 `track`/`observe`/`scan` 参数 `max_distance_m`（`> 0`）；在 `uav_runtime/graph_planner.py` 新增 `_max_requested_alt()` 将节点级航高纳入候选机 `max_altitude` 约束，并在 `_synthesize_actions()` 中把节点级 `flight_alt`（含多机 `0.3 m` 错高）同步落到 `transit`/几何/`track`/`observe`/`scan`/`hover`（保持 `hover` 的 `fc_params={}` 以兼容 `submit_queue_batch.py` 校验）及将 `speed`/`altitude`/`max_distance_m` 透传到 `track`/`observe`/`scan` 动作与交付摘要；同步在 `uav_runtime/mission_compiler.py` 透传任务级 `flight_alt` 与 `max_distance_m` 并纳入候选机过滤与路由判定。
原因：此前任务图节点无法独立升降高，跟踪/观测/扫描节点也缺少速度、航高与停止距离参数，导致变高任务与跟踪停止条件被静默省略或只能写入不可执行的 `description`。
影响：单机/多机多阶段升降高及 `track`/`observe`/`scan` 的速度、高度、最大距离参数均可结构化校验并落盘至可执行动作 JSON；新增 `tests/test_v15_mission_compiler.py::test_test74_capabilities_diagonal_entry_segmented_speed_and_track_alt` 回归覆盖全部四类能力。

4、
改动：同步交付诚实度与复核/防重试保护改动，包括：
- 更新 `AGENTS.md`、`skills/mission-planning/SKILL.md`、`skills/mission-planning/references/advanced-graph.md`、`skills/mission-planning/references/plan-delivery.md`、`uav_runtime/delivery_draft.py`、`uav_runtime/draft_renderer.py` 与 `uav_runtime/graph_planner.py`（区分草稿/分支/待定/备注与实际执行验证、撤除“回复确认即执行”承诺、标注 `description` 备注为非可执行约束、同步 8 方向与节点级 `flight_alt`/`max_distance_m` 文档，并保持 `AGENTS.md + SKILL.md` 体积 `< 16,000` 字节）。
- 新增 `chat_with_bot/delivery_review.py`（升级为按实际交付动作与摘要证据核验斜向切入、多段速度、变高与跟踪/悬停参数，避免一刀切误拦）、`chat_with_bot/retry_review.py`（连续参数报错、重复规划或连续无反馈改写请求时的保守试跑中止保护）、`chat_with_bot/review_traces.py`（离线生成复核明细表），并在便携版 `chat_with_bot/chat_single.py` 中集成复核与重试保护（保留原始 `reply` 与 `messages`，另写 `delivery_review`）。
- 更新 `chat_with_bot/转换/filter_sft_clean.py`：排除带数值比较门槛的选机条件误判全速（`RE_FULLSPEED`），并扩展 `_extract_delivered_uav_metrics()` 提取 `track`/`observe`/`scan`/`hover` 的交付航高与速度。
原因：原模板与出口缺少证据一致性核查和重复试跑熔断，导致未落实约束被误声明为“均已满足”、模型陷入十余次参数试错循环，且旧版客观审计存在选机门槛误报全速与漏检跟踪段速度/航高的问题。
影响：交付文案与动作证据严格对齐；聊天入口具备出口复核与重复试跑熔断且不污染原始轨迹评估字段；客观审计消除选机门槛全速误报并覆盖新动作类型参数。

## 与远端仓库全量差异核对结论

| 目录 / 模块 | 对比基线 | 核对结果 | 说明 |
| :--- | :--- | :--- | :--- |
| `AGENTS.md`、`skills/mission-planning/` | `origin/main` (`0aa92b1`) | **本次同步** | 更新 `AGENTS.md`、`SKILL.md`、`references/advanced-graph.md`、`references/plan-delivery.md`；其余 6 个技能目录 0 差异。 |
| `uav_runtime/` | `origin/main` (`0aa92b1`) | **本次同步（7 文件）** | 更新 `area_route.py`、`seven_inputs.py`、`task_graph.py`、`graph_planner.py`、`mission_compiler.py`、`delivery_draft.py`、`draft_renderer.py`。 |
| `tests/` | `origin/main` (`0aa92b1`) | **本次同步（1 文件）** | `test_v15_mission_compiler.py` 新增 `test_74` 组合能力端到端回归测试。 |
| `chat_with_bot/` | `origin/main` (`0aa92b1`) | **本次同步（新增 3 + 更新 1）** | 新增 `delivery_review.py`、`retry_review.py`、`review_traces.py`；在远端便携版 `chat_single.py` 上无硬编码集成复核与重试保护；`chat_multi.py` 复用 `chat_single.main` 保持便携脱敏版，本地内网 `chat_test.py` 等不入库。 |
| `chat_with_bot/转换/` | `origin/main` (`0aa92b1`) | **本次同步（1 文件）** | 更新 `filter_sft_clean.py`；保留远端 12-17 版 `run_reward_scoring.py` 与 `README.md`；本机实验脚本、`data/` 及 `*.xlsx` 不入库。 |
| `nanobot-source/`、`data/`、`docs/score_prompt.md` | `origin/main` (`0aa92b1`) | **0 差异** | 本轮未改动。 |

## 验证记录

- 运行时与技能全量单测：`uav_runtime/.venv/bin/python -m unittest discover -s tests` → **107/107 OK**（含新增 `test_test74_capabilities_diagonal_entry_segmented_speed_and_track_alt` 及 `AGENTS.md + SKILL.md < 16,000` 字节检查）。
- 聊天入口与回复校验单测：`cd chat_with_bot && python3 -m unittest test_chat_output.py test_reply_json.py -v` → **6/6 OK**。
- 客观审计自检：`python3 chat_with_bot/转换/filter_sft_clean.py --self-check` → **`self_check: ALL PASSED`**。
- RM 管线离线单测：`cd chat_with_bot/转换 && python3 -m unittest test_reward_speed.py -v` → **6/6 OK**。
- 语法编译检查：`python3 -m py_compile` 覆盖全部 13 个新增/修改 Python 文件 → **全部通过**。
- 敏感信息扫描：确认全部 `git diff` 与新增文件不含 GitHub PAT、API Key、内网 IP 或个人路径，不含 `data/`、`*.xlsx`、`*.zip` 产物。
