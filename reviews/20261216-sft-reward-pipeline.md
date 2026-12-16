# 2026-12-16 SFT/RM 打分、客观审计与数据筛选管线同步说明

基于 `origin/review/20261215-speed-altitude-and-prefer-rules`（`7d977fd`，已与本地 `AGENTS.md`、`skills/`、`uav_runtime/`、`tests/`、`data/` 核心三库及 `nanobot-source/` 零差异对齐），本次全量比对本地仓库与远端仓库的其余差异，同步自 2026-12-08 独立分支 `origin/review/20261208-sft-reward-pipeline`（`b0414a7`）以来在打分提示词与 SFT/RM 评测清洗管线侧的全部升级。

## 改动清单（三段式）

1、
改动：同步最新版评审提示词模板 `docs/score_prompt.md`。
原因：2026-12-14/15 针对全速与航高历史轨迹审计发现，RM 存在将其他参数误当全速证据、将 G5 如实披露偏差混同为 G1/G2 满分、对定性「高空」判罚尺度不一以及误扣多机 `0.3 m` 自动错高等问题。
影响：新增/加固规则 9（`0.3 m` 错高不扣分；定性航高默认「高空」`50 m`、「低空」`10 m`，有明确数字按数字核验）、规则 10（按最终动作实测速度对照机型 `max_speed`/`cruise_speed` 核验全速与慢速）及规则 11（如实披露约束违背不豁免 G1/G2 扣分）。

2、
改动：同步 `chat_with_bot/转换/` 下全部核心脚本与文档（`run_reward_scoring.py`、`attach_reward_outputs.py`、`convert_traces_to_sft.py`、`filter_sft_clean.py`、`export_sft_rl_release.py`、`build_sft_splits_and_mix.py`、`export_eval_summary_xlsx.py`、`test_scoring_pipeline.py`、`README.md`），并在 `.gitignore` 放行 `docs/score_prompt.md`、忽略 `chat_with_bot/转换/data/` 与 `*.xlsx`。
原因：远端 `review/20261208-sft-reward-pipeline` 仍停留在 12 月 8 日早期三脚本版本，缺少后续新增的客观审计引擎、多文件独立打分落盘、长上下文/思考截断自动兜底、SFT 发布前二次客观校验及汇总导出工具。
影响：
- `run_reward_scoring.py` 支持 `-i` 多文件单终端批量打分并自动隔离输出（`score_results_*.jsonl` 与 `*_scored.jsonl`），支持 `session_key` 断点续跑、超长思考自动扩容/回退关闭思考及上下文超长压缩。
- `filter_sft_clean.py` 与 `export_sft_rl_release.py` 对全速（`fullspeed_drop`）、慢速（`slowspeed_drop`）、明确航高（`explicit_alt_drop`）、低空（`low_alt_drop`）做基于真实动作与机队数据库的确定性核验，阻断 RM 漏判坏样本进入 SFT 候选集。

## 与远端仓库全量差异核对结论

| 目录 / 模块 | 对比基线 | 核对结果 | 说明 |
| :--- | :--- | :--- | :--- |
| `AGENTS.md`、`skills/`、`uav_runtime/`、`tests/` | `origin/review/20261215-speed-altitude-and-prefer-rules` (`7d977fd`) | **0 差异** | 昨日已推送（尚未合入 `origin/main` `eed1145`），本分支直接基于 `7d977fd`。 |
| `nanobot-source/` vs 本地 `/data01/whyu11/nanobot` | `origin/main` (`eed1145`) | **0 实质差异** | PR #18 已同步，仅剩已登记的 11 个纯空白差异文件。 |
| `data/` 核心三库 | `origin/main` (`eed1145`) | **0 差异** | `geo_library.db`、`uav_resource.db`、`uav_status.db` 完全一致；本地备份/Excel/构造脚本不入库。 |
| `docs/score_prompt.md` 与 `chat_with_bot/转换/` | `origin/review/20261208-sft-reward-pipeline` (`b0414a7`) | **本次同步** | 同步 12-08 至 12-15 全部打分提示词、客观审计与 SFT 筛选脚本；排除 `data/` 与 `.xlsx` 产出。 |
| `chat_with_bot/{chat_multi,chat_single}.py` | `origin/main` (`eed1145`) | **保持便携脱敏版** | 本地含硬编码工作区路径与内网 `chat_test.py` 依赖，本次不覆盖远端便携版。 |

## 验证记录

- 客观审计自检：`python3 chat_with_bot/转换/filter_sft_clean.py --self-check` → **`self_check: ALL PASSED`**。
- 语法编译检查：对 `chat_with_bot/转换/` 下全部 8 个 `.py` 脚本执行 `python3 -m py_compile` 全部通过。
- 敏感信息扫描：确认入库脚本与 `docs/score_prompt.md` 不含 API 密钥，不含本地 `/data01` 数据产出文件。
