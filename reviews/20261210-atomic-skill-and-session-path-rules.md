# 2026-12-10 原子技能组合链路规范、载荷查询防错与会话重定向路径指引同步说明

基于远程 `origin/main`（`eed1145`，已合入 PR #18 `nanobot` 并发会话 `artifacts/requests/` 路径隔离治理），本次全面核对本地智能体框架（`AGENTS.md`、`skills/`、`uav_runtime/`、`tests/`、`data/`、`nanobot-source/`）与远端仓库的差异，同步 2026-12-10 新增的 3 处框架提示词/技能契约加固改动。

## 改动清单（三段式）

1、
改动：在 `AGENTS.md` 的“工作目录与运行模式”条款补充约定——当 `write_file` 返回经 `nanobot` 会话隔离重定向后的 `_sessions/...` 路径时，后续 `--input-file` 直接复用该返回路径，禁止用 `ls`/`find` 核查目录。
原因：PR #18 上线会话级路径隔离后，`write_file` 会返回实际落盘的 `artifacts/requests/_sessions/<sid>/...` 路径；若未在入口提示中明示，模型在看到路径与原传参不同时容易犹豫并触发违规 `ls`/`find` 探查目录，拉长轨迹并触碰只读目录约束。
影响：与 `nanobot` 底层 `tmp_remap` 幂等重定向机制形成端到端闭环（无论传原路径还是复用返回的 `_sessions/...` 路径均可命中同一隔离文件），消除多余的 Shell 探查动作；入口字节数 `AGENTS.md + skills/mission-planning/SKILL.md = 13,992 B`（仍远低于 `16,000 B` 预算上限）。

2、
改动：在 `skills/data-query/SKILL.md` 的 SQL 规则条款补充明确字段边界——`uav_resource` **没有 `payload` 列**，查询红外、高清、激光雷达等载荷统一使用 `uav_status.payload_status LIKE '%红外%'`（兼顾 `高清+红外` 组合载荷）。
原因：在非完整规划的原子查库/组合测算场景中，模型偶发臆测 `uav_resource.payload` 或用 `payload_status = '红外'` 精确匹配，导致 SQL 报错重查或漏筛 `高清+红外` 复合载荷机。
影响：减少原子查库阶段的无效 SQL 报错与重跑，并确保复合载荷机不再被等值过滤误漏。

3、
改动：在 `skills/mission-orchestration/SKILL.md` 的“命令”小节补充 1 行分步编排链路约定——从地名与真实机队做分步分配测算（非完整规划）时，固定串联 `prepare_candidates` + `query_location` → `resolve_jobs` → `planning_routes(costs)` → `allocate`，禁止跳过 `resolve_jobs` 手拼区域或成本矩阵。
原因：放开非规划类原子技能自由组合后，部分多机分配测算题中模型尝试跳过 `resolve_jobs` 手工估算区域面积/成本矩阵再喂给 `allocate.py`，容易引入坐标/成本口径偏差或字段缺失。
影响：在不限制原子技能自由组合的前提下，锁定了真实机队分步测算的标准数据流，提升原子组合轨迹的确定性与一次通过率。

## 与远端仓库全量差异核对结论

除上述 3 份框架文档外，本地与远端 `origin/main`（`eed1145`）的其余目录核对结果如下：

| 目录 / 模块 | 核对结果 | 处理说明 |
| :--- | :--- | :--- |
| `uav_runtime/`、`tests/`、`skills/` 其余文件 | **0 差异** | 与 `origin/main` 完全一致。 |
| `nanobot-source/` vs 本地 `/data01/whyu11/nanobot` | **0 实质差异** | PR #18 已同步全部 4 个功能/测试文件；剩余 11 个纯空白差异已在 `SOURCE_MANIFEST.json` 登记为 `formatting_only_files`，不引入噪音。 |
| `data/` | 核心数据库一致 | 本地多出的历史备份（`geo_library.db.bak-*`）、原始题库 Excel 及辅助脚本不入库。 |
| `chat_with_bot/` | 远端保持便携脱敏版 | 本地含硬编码工作区路径、批测输出及 `转换/` 管线（SFT/RM 管线另在独立分支 `review/20261208-sft-reward-pipeline` 维护），本次不覆盖远端便携版。 |

## 涉及文件

- `AGENTS.md`
- `skills/data-query/SKILL.md`
- `skills/mission-orchestration/SKILL.md`
- `README.md`
- `reviews/20261210-atomic-skill-and-session-path-rules.md`

## 验证记录

- 工作区全量单测：`uav_runtime/.venv/bin/python -m unittest discover -s tests -q` → **101 项全部通过（`OK`）**。
- 数据与入口自检：`uav_runtime/.venv/bin/python uav_runtime/self_check.py --data` → **`status: OK`**（`geo_library: 530`, `uav_status: 414`, `uav_resource: 414`）。
- 入口文档字节预算：`AGENTS.md`（`3,869 B`）+ `skills/mission-planning/SKILL.md`（`10,123 B`）= **`13,992 B < 16,000 B`**。
- 发布仓库同步核验：确认 `AGENTS.md`、`skills/`、`uav_runtime/`、`tests/` 与本地工作区零差异，发布仓库 `test_v15_mission_compiler.py` 等核心回归单测通过。
