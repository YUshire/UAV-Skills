# 2026-12-17 vLLM 非标准 reasoning_effort 路由、RM 跨文件并发池与技能速度口径对齐同步说明

基于 `origin/main`（`7dabfa4`，已合并 PR #19 `review/20261216-sft-reward-pipeline`），本次全量比对本地工作区（`uav_workspace/`、`/data01/whyu11/nanobot/`）与远端仓库差异，同步 2026-12-16 至 2026-12-17 的三项实质性更新。

## 改动清单（三段式）

1、
改动：在 `nanobot-source/nanobot/providers/openai_compat_provider.py` 中，针对 `vllm` / `custom` 协议收到非标准 `reasoning_effort`（如 `xhigh`、`max`，不在 `none/low/medium/high` 集合内）时自动路由至 `extra_body.chat_template_kwargs.reasoning_effort`；同步在 `nanobot-source/nanobot/providers/api_logger.py` 的 `_WIRE_KEYS` 增补 `chat_template_kwargs`，在 `nanobot-source/tests/providers/test_generation_budget_logging.py` 增补回归测试，并更新 `nanobot-source/SOURCE_MANIFEST.json` 校验指纹。
原因：vLLM 的 OpenAI 兼容 Schema 会拒绝顶层传入 `xhigh`/`max` 等非标准 `reasoning_effort` 值；同时 API 日志需记录 `chat_template_kwargs` 以核对实际线上请求参数。
影响：`vllm`/`custom` 下 `none/off` 仍映射为 `enable_thinking=False`，标准 `low/medium/high` 与非 vLLM 协议（如 `deepseek`）行为不变；`xhigh`/`max` 等值可透传到模板层并在 `api_calls` 日志中完整落盘。

2、
改动：同步 `chat_with_bot/转换/run_reward_scoring.py`、`README.md`，并新增 `benchmark_reward_scoring.py`、`test_reward_speed.py`、`resume_1216.py`、`check_1216_scores.py`。
原因：大批量多文件 RM 打分在前一文件长尾收尾阶段存在并发池闲置，且缺乏对 `length` 截断思考复读率与逐次重试耗时的结构化观测及离线采样 A/B 验证手段。
影响：
- `run_reward_scoring.py` 新增 `--pipeline-files` 参数使相邻文件共享同一 `ThreadPoolExecutor` 并发池（总并发上限与各文件输出顺序不变，禁止路径重叠），并在 `length` 截断时计算末尾 4096 字 64-gram 重复率诊断字段 `reasoning_tail_repeat`、输出逐次尝试的耗时/报错明细，同时提供默认关闭的离线实验采样钩子（不影响正式打分默认参数）。
- 新增离线分层抽样与 A/B 耗时对照脚本 `benchmark_reward_scoring.py`、6 项全离线单测 `test_reward_speed.py`，以及 1216 批次续跑与只读账本核验入口 `resume_1216.py` / `check_1216_scores.py`。

3、
改动：清理 `skills/mission-planning/SKILL.md` 第 41 行旧版速度规则残留表述，统一收口为「数字速度须为有限正数且不超过 `max_speed`；全速统一填 `"max"`（自动按所选机型 `max_speed` 解析）；各组独立继承顶层默认值」。
原因：2026-12-15 引入 `"speed": "max"` 铁律后，其下方旧句仍残留“指定全速应核对相应机型上限并填数值，慢速无约定数值时先澄清”，与上文存在语义冲突。
影响：消除同文档前后口径矛盾，避免模型在全速任务上反复回退到查库手填数值或对慢速无谓反问。

## 与远端仓库全量差异核对结论

| 目录 / 模块 | 对比基线 | 核对结果 | 说明 |
| :--- | :--- | :--- | :--- |
| `AGENTS.md`、`uav_runtime/`、`tests/`、`docs/score_prompt.md` | `origin/main` (`7dabfa4`) | **0 差异** | 与本地运行环境完全一致。 |
| `data/` 核心三库 | `origin/main` (`7dabfa4`) | **0 差异** | `geo_library.db`、`uav_resource.db`、`uav_status.db` 完全一致；本地备份、Excel 与构造脚本不入库。 |
| `skills/mission-planning/SKILL.md` | `origin/main` (`7dabfa4`) | **本次同步** | 消除速度说明旧句与 `"speed": "max"` 的残留矛盾；其余技能文档 0 差异。 |
| `nanobot-source/` vs 本地 `/data01/whyu11/nanobot` | `origin/main` (`7dabfa4`) | **本次同步（3 源码/测试 + 清单）** | 同步 `openai_compat_provider.py`、`api_logger.py`、`test_generation_budget_logging.py` 与 `SOURCE_MANIFEST.json`；其余 10 个已登记纯空白差异文件及本地临时备份不入库。 |
| `chat_with_bot/转换/` | `origin/main` (`7dabfa4`) | **本次同步** | 更新 `run_reward_scoring.py` 与 `README.md`，新增 `benchmark_reward_scoring.py`、`test_reward_speed.py`、`resume_1216.py`、`check_1216_scores.py`；阶段性本地报告 `data_curation_and_construction_pitfalls.md` 与 `data/`、`*.xlsx` 不入库。 |
| `chat_with_bot/{chat_multi,chat_single,check_generation_budget}.py` | `origin/main` (`7dabfa4`) | **保持便携脱敏版** | 本地版本含硬编码工作区路径及内网 `chat_test.py` 依赖，延续 12-16 策略不覆盖远端便携版。 |

## 验证记录

- `nanobot-source` 推理参数与日志单测：`PYTHONPATH=nanobot-source python3 nanobot-source/tests/providers/test_generation_budget_logging.py -v` → **7/7 OK**（含新增 `test_vllm_nonstandard_reasoning_effort_routes_to_chat_template_kwargs`）。
- `nanobot-source` 并发隔离单测：`PYTHONPATH=nanobot-source python3 -m unittest discover -s nanobot-source/tests/tools -p "test_session_request_isolation.py" -v` → **2/2 OK**。
- RM 跨文件并发池与离线实验单测：`cd chat_with_bot/转换 && python3 -m unittest test_reward_speed.py -v` → **6/6 OK**。
- 客观审计自检：`python3 chat_with_bot/转换/filter_sft_clean.py --self-check` → **`self_check: ALL PASSED`**。
- 语法编译检查：`python3 -m py_compile chat_with_bot/转换/*.py` → **12 个脚本全部通过**。
- 敏感信息扫描：确认 `git diff` 与新增脚本不含 API 密钥、密码或敏感凭证，不含 `data/` 或 `*.xlsx` 产物。
