定期上传测试过的skills文档和runtime中部分计算改动，相关信息会在提交时候维护

## 2026-12-21 慢速/巡航语义令牌、直接任务图容错与进近路由修复更新

在 `origin/main`（`ffa38c0`，PR #21）基础上，针对 `test_74` 49 题定向评估暴露的慢速/巡航语义令牌缺失、直接任务图字段误放与混合选机冲突、上游转场进近与归属丢失及重复试跑缺乏收尾引导等问题完成全链路同步：`uav_runtime` 新增 `"slow"`（巡航速 50%）与 `"cruise"` 速度令牌并在规划/几何/编译器贯通、在 `mission_compiler.py` 新增直接任务图误放字段自动提升、互斥搜索汇合自动 `join="any"` 及显式 `uav_id` 与 `uav_filter` 混用候选池修复、在 `graph_planner.py` 补齐上游节点反向归属传播、`transit` 两段式 8 方向 `entry_side` 进近及动态 `center_from` 作业速度透传；同步更新 `mission-planning` 技能/参考文档、`chat_with_bot/retry_review.py` 熔断前工具侧收尾提示、`chat_with_bot/转换/filter_sft_clean.py` 慢速令牌审计、`nanobot-source` vLLM `--thinking true` 保留采样温度修复及 109 项全量回归测试。

编号“改动／原因／影响”、全仓差异核对表、单测验证与 49 题 R1/R2 评测快照见 [本次同步说明](reviews/20261221-slow-cruise-transit-and-uav-filter-fixes.md)。

## 2026-12-18 定向组合约束能力补齐、交付复核与重复试跑保护更新

在 `origin/main`（`0aa92b1`，PR #20）基础上，针对 `test_74` 定向评估暴露出的能力缺口与交付复核问题完成全链路同步：`uav_runtime` 新增 8 方向切入（含斜向 `northeast`/`northwest`/`southeast`/`southwest` 与中文别称归一化）、修复 `task_graph` 与 `groups` 同中心接近转场折叠时静默丢弃分段速度/航高的问题、新增节点级 `flight_alt` 与 `track`/`observe`/`scan` 的 `speed`/`altitude`/`max_distance_m` 支持并补齐端到端回归测试；同步更新 `AGENTS.md`、`mission-planning` 技能/参考文档、`delivery_draft.py`/`draft_renderer.py` 交付诚实度模板、客观审计 `chat_with_bot/转换/filter_sft_clean.py`（排除选机门槛误报全速并覆盖新动作参数），并在 `chat_with_bot/` 新增 `delivery_review.py`（基于实际动作与摘要证据核验）、`retry_review.py`、`review_traces.py` 及便携版 `chat_single.py` 复核/防重试集成。

编号“改动／原因／影响”、全仓差异核对表与 107 项全量单测验证记录见 [本次同步说明](reviews/20261218-test74-capabilities-and-delivery-review.md)。

## 2026-12-17 vLLM 非标准 `reasoning_effort` 路由、RM 跨文件并发池与速度规则口径对齐

在 `origin/main`（`7dabfa4`，PR #19）基础上同步三项更新：`nanobot-source` 中 `openai_compat_provider.py` 支持将 `vllm`/`custom` 协议下非标准 `reasoning_effort`（如 `xhigh`、`max`）路由至 `extra_body.chat_template_kwargs.reasoning_effort`，同步扩展 `api_logger.py` 线缆参数记录、`test_generation_budget_logging.py` 回归测试与 `SOURCE_MANIFEST.json`；`chat_with_bot/转换/run_reward_scoring.py` 新增 `--pipeline-files` 跨文件共享并发池、截断思考末尾重复率诊断与离线 A/B 实验钩子，并补齐 `benchmark_reward_scoring.py`、`test_reward_speed.py`、`resume_1216.py`、`check_1216_scores.py` 与文档；同步清理 `skills/mission-planning/SKILL.md` 中与 `"speed": "max"` 冲突的旧版速度说明。

编号“改动／原因／影响”、全仓差异核对表与单测验证记录见 [本次同步说明](reviews/20261217-vllm-reasoning-effort-and-rm-pipeline.md)。

## 2026-12-16 SFT/RM 打分提示词、客观审计与数据筛选管线同步

在 `review/20261215-speed-altitude-and-prefer-rules`（`7d977fd`，与本地 `AGENTS.md`/`skills/`/`uav_runtime/`/`tests/` 零差异）基础上，同步最新评审提示词 [docs/score_prompt.md](docs/score_prompt.md) 与 `chat_with_bot/转换/` 下全部 SFT 转换、多文件 RM 批量打分、客观审计（`filter_sft_clean.py`）及发布筛选脚本（`export_sft_rl_release.py`、`build_sft_splits_and_mix.py`、`export_eval_summary_xlsx.py` 等），并在 `.gitignore` 忽略 `chat_with_bot/转换/data/` 与 `*.xlsx`。

编号“改动／原因／影响”、全仓差异核对表与自检记录见 [本次同步说明](reviews/20261216-sft-reward-pipeline.md)。

## 2026-12-15 速度令牌 `"max"`、任务级参数提升、定性航高约定与 `prefer` 校验更新

在 `uav_runtime` 编译器、任务图与几何核算链路中新增全速语义令牌 `"speed": "max"`（自动按所选机型 `max_speed` 解析，支持静态流水线、任务图与单段任务覆写），支持无歧义任务级 `flight_alt`/`speed`/`work_speed` 自动提升与非法数值/环境参数前置拦截，并在 `ir_resolver.py` 补齐 `prefer` 字段校验与 `emi_resistance_level` 等级映射；同步更新 `mission-planning`、`data-query`、`trajectory-generation` 共 6 份技能与参考文档（明确速度铁律、「高空」默认 `50 m` / 「低空」默认 `10 m`、起降时间预留、显式 `env` 校验及 `max(20%, return_reserve)` 电量预留口径），补齐 `test_planning_numbers.py` 与 `test_v15_mission_compiler.py` 回归测试。

编号“改动／原因／影响”、全仓差异核对表与 106 项单测验证见 [本次同步说明](reviews/20261215-speed-altitude-and-prefer-rules.md)。

## 2026-12-10 原子技能组合链路规范、载荷查询防错与会话重定向路径指引

针对 `nanobot` 会话路径隔离上线及非规划原子技能自由组合场景，补充 3 处轻量规则加固：`AGENTS.md` 明确 `write_file` 返回 `_sessions/...` 重定向路径时由 `--input-file` 直接复用、严禁 `ls`/`find` 探查；`skills/data-query/SKILL.md` 明确 `uav_resource` 无 `payload` 列、查载荷统一使用 `uav_status.payload_status LIKE '%...%'` 以兼顾组合载荷；`skills/mission-orchestration/SKILL.md` 固定真实机队分步分配测算链路 `prepare_candidates + query_location → resolve_jobs → planning_routes(costs) → allocate`，禁止跳过 `resolve_jobs` 手拼成本矩阵。

编号“改动／原因／影响”、全仓差异核对表与 101 项单测验证见 [本次同步说明](reviews/20261210-atomic-skill-and-session-path-rules.md)。

## 2026-12-10 nanobot 并发会话 `artifacts/requests/` 路径隔离治理

治理高并发批测与在线 RL Rollout 中多会话写入同名规划请求文件（`artifacts/requests/*.json`）导致的隐性覆写竞态：在 `nanobot-source/nanobot/providers/api_logger.py` 与 `nanobot-source/nanobot/agent/loop.py` 中围绕 `process_direct()` 自动维护 `ContextVar` 级 `session_key` 绑定与安全恢复，并在 `nanobot-source/nanobot/agent/tools/tmp_remap.py` 对文件读写（`remap_path`）与 Shell 执行（`remap_command`）统一透明隔离至 `artifacts/requests/_sessions/<sha256(session_key)[:12]>/`，保证幂等且不误伤无关目录与无会话调用。

同步新增 `nanobot-source/tests/tools/test_session_request_isolation.py`（含 16 并发协程同文件名读写编辑执行端到端压力测试）并更新 `nanobot-source/SOURCE_MANIFEST.json` 校验指纹。编号“改动／原因／影响”、改动清单与验证记录见 [本次同步说明](reviews/20261210-nanobot-session-request-isolation.md)。

## 2026-12-09 动态搜索时限上限门控、裸“逐圈”口径对齐与任务图覆盖巡逻摘要修复

在 `skills/flight-control/scripts/submit_queue_batch.py` 中将 `DEFAULT_SEARCH_TIMEOUT_S = 1200.0` 提取为单一配置源（与 `DEFAULT_MAX_DISTANCE_M` 一致），并在 `uav_runtime/capability_registry.py` 通过 `get_max_search_timeout_s()` 动态读取（支持环境变量 `UAV_MAX_SEARCH_TIMEOUT_S` 覆盖，否则自动读取 `submit_queue_batch.py` 的当前配置，不再写死 1200 秒），支持顶层、组、任务及节点级自动拦截与多组隔离；同步在 `skills/mission-planning/SKILL.md` 澄清“整趟墙钟硬限时 (`wall_clock_total_timeout`)”与“搜索阶段超时动态上限（当前默认 1200 秒/20 分钟，超限须如实传入交工具校验拦截、严禁私自截断）”，并明确未指明“由外向内收 / 自圆心向外推”的普通“逐圈搜索 / 环形逐圈 / 圆面逐圈覆盖”均受支持、严禁误拦。

修复 `uav_runtime/graph_planner.py` 对 `patrol` 节点始终输出“边界巡逻”的摘要文案缺陷，按 `job_path_mode` 准确区分“覆盖巡逻”与“边界巡逻”，消除下游审阅与 RM 评测将覆盖巡逻误判为静默替换为边界巡逻的问题；同步补齐 `test_v15_mission_compiler.py` 与 `test_task_graph.py` 回归测试。

编号“改动／原因／影响”、改动清单与全量单测验证见 [本次同步说明](reviews/20261209-timeout-gating-and-coverage-summary.md)。

## 2026-12-07 统一声明式任务编译器（v1.5）、四类确定性门控与统一交付草稿更新

在保留 7 个 Skill 及单项脚本入口的基础上，新增统一声明式任务编译入口 `skills/mission-planning/scripts/plan_mission.py`，通过 `capability_registry.py` → `ir_resolver.py` → `mission_compiler.py` → `draft_renderer.py` 四段管线将完整规划任务收敛为 1 步编译求解，并引入零依赖繁简/同音地名匹配 `place_phonetics.py`；同步为既有流水线与任务图补齐 `delivery_draft.py` 统一交付草稿及外置 `actions_file` 自动同步。

在代码层统一落位能力超界、地点/偏移缺尺寸、搜索缺具体目标与违背物理常识四类前置拦截（含多组独立隔离与单组超预算硬阻断），精简 `AGENTS.md` 与 `mission-planning` 等技能文档并新增 `advanced-graph.md` 按需参考页。

编号“改动／原因／影响”、改动清单与 99 项单测验证见 [本次同步说明](reviews/20261207-v15-mission-compiler-and-gating.md)。

## 2026-12-02 2–5机分工协作扩展、295题全量轨迹诊断修复与规则对齐更新

将多机共担能力从双机扩展至 **1..5 机（可扩展至 64）**，新增 `collaboration_mode`（`parallel`/`relay`）、边界外框等弧长分段切片（`boundary_segments`）、真圆条带/扇区分片（`circle_strip_segments`/`circle_sector_segments`）及候选机属性过滤与极值排序；同步完成 295 题全量批测轨迹的深度审计修复。

修复 `graph_planner.py` 中 `TIME_RESERVATION` 跨机耗时串联耦合与定航点超时误预留、`planning_geometry.py` 中自主框搜退出点偏向与无切入边闭合边界切入角导致的航程误杀，以及小圆多机自动切扇区避免退化；精简默认 `not_found`/`timeout` 冗余分支，放开“逐圈”与“保持链路”正常规划并严格执行用户指定形状缺尺寸时的反问拦截（绝不借库补数）。

编号“改动／原因／影响”、改动清单与 82 项单测验证见 [本次同步说明](reviews/20261202-shared-missions-and-audit-fixes.md)。

## 2026-11-30 任务图执行机自动归属、多分支去重压缩与连续返航修复更新

完善任务图单机执行机自动归属与精确坐标解析，支持 `fixed_assignments` 透明绑定非几何节点及未点名纯飞行自动选机；修复中段 `return` 导致后续任务跳过返航直接降落的问题，合并区域作业前同中心冗余 `transit`，并将多分支等价动作去重放宽至 `>= 2` 分支以消除 10KB 截断引发的上下文膨胀。

补充单机串联不可行的逐段里程诊断明细；同步精简更新 `AGENTS.md` 与 6 份技能文档，阻断完整任务误路由至离线预览、多机独立子任务连坐、全表拉取及内部术语外露。

编号“改动／原因／影响”、改动清单与 67 项单测验证见 [本次同步说明](reviews/20261130-task-graph-propagation-and-dedup.md)。

## 2026-11-27 默认航高对齐、路径模式解耦与任务图核算修复更新

默认作业航高统一对齐数据构造侧的 `min(50 m, max_altitude)` 并按单机自身 `fov` 核算作业航程，解决单机整区巡逻与单机多区连续覆盖误判超预算及拆趟问题；同步将 `submit_queue_batch.py` 默认单段距离上限调整为 `30000 m`。

解耦 `task_type`（`search`/`patrol`）与 `path_mode`（`coverage`/`boundary`），新增切入方位 `entry_side`、绕行方向 `direction` 与作业段速度 `work_speed`，原生支持南侧切入、圆内覆盖巡逻、多圈边界搜索衔接事件及转场巡航/作业慢速分层；补全已知坐标 `transit` 节点航程与电量核算，并规范多分支交付表格与动作代码块一一对应。

编号“改动／原因／影响”、改动清单与 60 项单测及 9 条模型回归复测记录见 [本次同步说明](reviews/20261127-altitude-alignment-and-path-mode.md)。

## 2026-11-26 默认返航与悬停规则、固定回复模板与能力超界拦截更新

统一规划动作 JSON 组装与默认展示（`SHOW_ACTIONS = True`，含任务图逐机动作组装）；明确未指定结束动作时默认返航降落（按往返计算），仅显式要求盘旋/悬停/待命/不返航或任务图末节点本身为 `hover`/`wait` 时按单程计算并在末尾原地 `hover`。

重写 `plan-delivery.md` 写死三套固定 Markdown 输出模板（正常/备选交付、能力超界拦截、在线状态），新增「第零步：能力边界前置拦截」严禁偷换意图兜底，并将拉网式、筛网式、梳状等近似表述统一归类为弓字形区域覆盖。

编号“改动／原因／影响”、改动清单与 57 项单测验证见 [本次同步说明](reviews/20261126-default-return-home-and-hover-guard.md)。

## 2026-11-24 技能与运行时摘要更新

精简 7 个 Skill 并明确互斥路由，补齐任务图输入示例；候选查询直接给出可达性摘要，流水线失败保留前一步结果，任务图返回任务编号及去重后的分支摘要。

当前 `AGENTS.md` 静态提示设为 `MODE = PLANNING_ONLY`，规划检查后交付，不调用环境自检或在线提交。该模式是智能体提示约定，不是 `run.py` 新增的执行参数。

智能体实际运行代码也已纳入：`nanobot-source/` 提供当前框架，`runtime-config/` 提供脱敏配置与启动说明，`chat_with_bot/` 提供单条、批量和轨迹分析入口。

安装及运行见 [运行说明](runtime-config/README.md)；编号“改动／原因／影响”、Gemini 工作记录与本次验证见 [本次同步说明](reviews/20261124-runtime-skills-sync.md)。

## 2026-11-24 更新

同步Antigravity的约束合并、规划摘要与技能边界改动，以及Codex取消规划前自检的调整；当前动作展示默认关闭。

逐文件来源、验证及编号“改动／原因／影响”见 [本次发布说明](reviews/20261124-collaborative-updates.md)。

## 2026-11-23 更新
同步任务入口与六技能的按需加载改动，修正规划速度和产物字段说明；脚本、参数及数据库保持不变。

编号“改动／原因／影响”见 [本次改动说明](reviews/20261123-progressive-disclosure.md)，包含两轮审查记录与验证边界。

## 2026-11-19 更新

1、
改动：统一复杂任务路由、动作展示与离线跟踪交付规则。
原因：批测暴露条件步骤、定高声明和跟踪策略证据不足。
影响：保留原任务约束，并明确未满足条件与待验证能力。

2、
改动：候选阶段复用动作转换器检查已知任务中心。
原因：避免10公里转换限制在最终组装时才暴露。
影响：更早说明工具限制，保持原上限并保留点名机约束。

3、
改动：加入任务图、产物流水线及坐标预筛共34项回归测试。
原因：将已验证行为固化为可重复检查。
影响：可在相同数据库与依赖环境下复测离线计算链路。

4、
改动：同步地点库快照，删除一条重复地点与四个历史别名。
原因：保持仓库数据与当前运行环境一致。
影响：地点记录由531条减至530条，相关旧别名不再匹配。
