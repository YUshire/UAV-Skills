# 2026-12-21 慢速/巡航语义令牌、直接任务图容错与进近路由修复同步说明

基于 `origin/main`（`ffa38c0`，已合并 PR #21 `review/20261218-test74-capabilities-and-delivery-review`），针对 `test_74` 49 题定向评估中暴露的慢速/巡航令牌缺失、直接任务图字段误放与混合选机冲突、上游转场进近与归属丢失、重复试跑缺乏收尾提示以及 vLLM `--thinking true` 丢失采样温度等问题，完成两轮第一性原理代码修复与全链路同步。

## 改动清单（三段式）

1、
改动：在 `uav_runtime/budget_math.py` 新增 `MAX_SPEED_TOKENS`、`SLOW_SPEED_TOKENS`、`CRUISE_SPEED_TOKENS` 常量与判定函数，并新增 `slow_speed_for_uav()`（按机型 `cruise_speed × 0.5` 自动解析慢速）与 `cruise_speed_for_uav()`；全链路贯通 `uav_runtime/ir_resolver.py`、`uav_runtime/task_graph.py`、`uav_runtime/seven_geometry.py`、`uav_runtime/planning_geometry.py`、`uav_runtime/graph_planner.py` 与 `uav_runtime/mission_compiler.py`，支持顶层与节点级 `speed`/`work_speed` 使用 `"slow"` 与 `"cruise"` 语义令牌；同步在 `chat_with_bot/转换/filter_sft_clean.py` 新增 `_SLOW_SPEED_TOKENS` 识别。
原因：此前模型遇到“慢速/低速搜索”时只能盲猜数值（易触发超速/掉速）或省略参数退回默认巡航速，遇到“巡航速”显式写 `"cruise"` 时也会触发 `INVALID_ARGUMENT`，同时客观审计将 `"slow"` 令牌误判为 `slowspeed_drop`。
影响：模型无需查库猜测数值即可用 `"slow"`/`"cruise"`/`"max"` 准确声明各段速度，静态流水线与任务图均按逐机性能自动解析；不改变显式数值速度与未指定速度时的既有行为。

2、
改动：在 `uav_runtime/mission_compiler.py` 的 `_normalize_direct_nodes()` 中新增三类无歧义直接任务图容错提升与推断：① 自动将误写在 `node.params` 内的 `speed`/`work_speed`/`flight_alt` 提升至节点顶层，将误写在节点顶层的 `description` 归位至 `params.description`、`center_from` 归位至 `job.center_from`、`transit.entry_side` 归位至 `params.entry_side`（同步在 `uav_runtime/task_graph.py` 补充清晰的字段位置报错提示）；② 当互斥搜索事件（如 `found`/`not_found`）汇合于下游节点且未显式声明 `join` 时自动推断 `join="any"`（显式填写错误的 `join="all"` 仍保持硬拦截）；③ 修复直接任务图混合使用“节点显式 `uav_id` + 顶层 `uav_filter`”时的候选机池逻辑，从筛选池中排除已被显式指定的机型并合并两类机号入 `uav_ids`。
原因：批测中模型在复杂任务图里高频出现参数层级写偏、互斥分支漏写 `join:"any"` 及“点名机 + 筛选机”同图触发 `步骤指定机不在任务候选名单中` 等格式/编排报错，浪费多轮试错并引发中途中断。
影响：显著降低直接任务图无谓的 `INVALID_ARGUMENT` 重试，保持原有严格语义校验（显式错误 `join="all"` 与真实不可行约束仍原样拦截），不破坏已有 `groups`/静态流水线行为。

3、
改动：在 `uav_runtime/graph_planner.py` 中修复三处规划与路由缺陷：① `_actors()` 新增反向归属传播，未指定机号的上游接口节点（如 `transit -> hover/report -> search`）在 `uav_filter` 场景下自动继承下游作业节点的执行机，不再静默丢失；② 新增 `_transit_route()` 基于 `vincenty_direct` 与 `direct_route` 实现 `transit` 节点的两段式 8 方向 `entry_side` 进近切入，并在 `_reply()` 摘要中准确渲染 `从{方位}侧切入`；③ 在 `_synthesize_scenario_actions()` 的动态中心（`center_from`）几何回退路径中补传 `cmd_speed=w_speed`。
原因：此前上游未绑定 `transit` 在按过滤选机时易因无归属机被跳过，单独 `transit` 节点无法落实八向切入方向，且 `center_from` 动态派生搜索区会静默丢失作业速度参数。
影响：上游进近转场、八向切入与动态中心作业段均能真实落盘到可执行动作与交付摘要；普通无 `entry_side` 转场与已有几何作业路径保持不变。

4、
改动：同步技能文档、防重试引导、vLLM 思考参数路由与全量回归测试：
- 更新 `skills/mission-planning/SKILL.md` 与 `skills/mission-planning/references/advanced-graph.md`，补充 `"slow"`/`"cruise"` 速度令牌与 `transit` 的 `params.entry_side` 说明，并精简重复表述，保持 `AGENTS.md + SKILL.md` 体积 `< 16,000` 字节。
- 更新 `chat_with_bot/retry_review.py`：新增 `_append_tool_notice()`，在连续 3 次参数失败、同一组生成 3 份草稿或连续 4 次写文件而未执行规划时，向最后一条 `role == "tool"` 消息追加一次性 `[系统提示]`（不伪造 user/assistant 轮次），在触达硬熔断前引导模型收尾交付。
- 更新 `nanobot-source/nanobot/providers/openai_compat_provider.py` 与 `nanobot-source/SOURCE_MANIFEST.json`：对 `vllm` 传入 `reasoning_effort="true"`（开启模板思考）时新增 `template_on` 分支，写入 `extra_body.chat_template_kwargs.enable_thinking = True` 并保留采样 `temperature`。
- 更新 `tests/test_planning_numbers.py` 与 `tests/test_v15_mission_compiler.py`（新增 `test_slow_speed_token_and_node_param_lifting` 与 `test_upstream_transit_approach_mixed_uav_filter_mutex_join_and_unbound_speed`）。
原因：旧文档未声明 `"slow"`/`"cruise"` 与 `transit` 切入方向；原 `RetryReview` 无前置提示直接静默硬中断导致部分弱模型空回复；vLLM 传 `reasoning_effort="true"` 时会误触发温度剥离。
影响：文档体积与技能路由契约不变；`RetryReview` 保持原有硬熔断阈值但提前一轮给出温和收尾提示；vLLM 思考开关与低温度采样解耦。

## 与远端仓库全量差异核对结论

| 目录 / 模块 | 对比基线 | 核对结果 | 说明 |
| :--- | :--- | :--- | :--- |
| `uav_runtime/` | `origin/main` (`ffa38c0`) | **本次同步（7 文件）** | 更新 `budget_math.py`、`task_graph.py`、`ir_resolver.py`、`seven_geometry.py`、`planning_geometry.py`、`mission_compiler.py`、`graph_planner.py`。 |
| `skills/mission-planning/` | `origin/main` (`ffa38c0`) | **本次同步（2 文件）** | 更新 `SKILL.md`、`references/advanced-graph.md`；`AGENTS.md` 与其余 6 个技能目录 0 差异。 |
| `tests/` | `origin/main` (`ffa38c0`) | **本次同步（2 文件）** | 更新 `test_planning_numbers.py`、`test_v15_mission_compiler.py`。 |
| `chat_with_bot/` | `origin/main` (`ffa38c0`) | **本次同步（1 文件）** | 更新 `retry_review.py`；保留远端便携脱敏版 `chat_single.py`、`chat_multi.py` 与 `check_generation_budget.py`，本机内网 `chat_test.py` 等不入库。 |
| `chat_with_bot/转换/` | `origin/main` (`ffa38c0`) | **本次同步（1 文件）** | 更新 `filter_sft_clean.py`；保留远端 `run_reward_scoring.py` 与 `README.md`，本机快速打分实验脚本、`1221测试/`、`data/` 及 `*.xlsx` 不入库。 |
| `nanobot-source/` | `origin/main` (`ffa38c0`) | **本次同步（2 文件）** | 更新 `nanobot/providers/openai_compat_provider.py` 与 `SOURCE_MANIFEST.json` 校验指纹；其余 10 个 `formatting_only_files` 仅行尾空白差异保持不变。 |
| `data/`、`docs/score_prompt.md`、`runtime-config/` | `origin/main` (`ffa38c0`) | **0 差异** | 本轮未改动。 |

## 验证记录与评估快照

- 运行时与技能全量单测：发布副本执行 `uav_runtime/.venv/bin/python -m unittest discover -s tests -p "test_*.py"` 通过 **108/109**（唯一 1 项为子进程调用相对路径 `uav_runtime/.venv/bin/python` 的端到端用例，发布副本未携带 `.venv`），在同源文件运行目录 `uav_workspace` 复测该用例及全量单测 → **109/109 OK**；`AGENTS.md`（3,883 字节）+ `skills/mission-planning/SKILL.md`（12,003 字节）= **15,886 字节 < 16,000 字节**。
- 聊天入口与回复校验单测：`cd chat_with_bot && python3 -m unittest test_chat_output.py test_reply_json.py -v` → **6/6 OK**。
- 客观审计自检：`python3 chat_with_bot/转换/filter_sft_clean.py --self-check` → **`self_check: ALL PASSED`**。
- RM 管线离线单测：`cd chat_with_bot/转换 && python3 -m unittest test_reward_speed.py -v` → **6/6 OK**。
- `nanobot-source` 回归单测：`cd nanobot-source && PYTHONPATH=. python3 -m unittest discover -s tests/providers -p "test_generation_budget_logging.py" -v` → **7/7 OK**。
- 语法编译检查：`python3 -m py_compile` 覆盖全部 12 个修改的 Python 文件 → **全部通过**。
- 敏感信息扫描：确认全部 `git diff`、`README.md` 与本次同步说明不含 GitHub PAT、API Key、内网 IP 或个人路径，不含 `data/`、`1221测试/`、`*.jsonl`、`*.xlsx` 产物。

### `test_74` 49 题定向评估快照（本地 `DeepSeek-V4.1-Flash` RM 评分，仅供参考）

以下为本地 12-21 两轮修复后在 `test_74` 同 49 题上的离线 RM 评测快照（与 12-18 同 49 题基线对比；尚未在其余 400 题复跑，不作为全量无回归的唯一证明）：

| 模型 / 轮次 | 样本数 | 均分 | 较 12-18 基线 | ≥90 分占比 | ACCEPT / CAUTION / REJECT | 红线 |
| :--- | ---: | ---: | ---: | ---: | :---: | ---: |
| `Qwen3.8-27B-xhigh`（12-18 基线49） | 49/49 | 72.46 | — | 36.7% | 19 / 16 / 14 | 0 |
| `Qwen3.8-27B-xhigh`（12-21 R1） | 49/49 | 83.78 | +11.32 | 67.3% | 33 / 6 / 10 | 0 |
| `Qwen3.8-27B-xhigh`（12-21 R2） | 49/49 | **92.48** | **+20.02** | **75.5%** | **38 / 9 / 2** | **0** |
| `Qwen3.5-4B-wf-v2-think`（12-18 基线49） | 49/49 | 59.16 | — | 42.9% | 22 / 3 / 24 | 11 |
| `Qwen3.5-4B-wf-v2-think`（12-21 R1） | 49/49 | 68.42 | +9.26 | 51.0% | 25 / 8 / 16 | 5 |
| `Qwen3.5-4B-wf-v2-think`（12-21 R2） | 49/49 | **81.81** | **+22.65** | **65.3%** | **32 / 7 / 10** | **4** |
