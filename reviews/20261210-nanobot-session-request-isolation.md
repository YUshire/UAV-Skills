# 2026-12-10 nanobot 并发会话 `artifacts/requests/` 路径隔离治理同步说明

基于远程 `origin/main`（`1f80a01`，已合入 PR #17 动态搜索时限门控与覆盖巡逻摘要修复），本次同步 `nanobot-source/` 底层基础设施的并发安全治理修复，彻底根治高并发批测与后续 4B 在线 RL Rollout 场景下不同会话覆写同名请求 JSON 的隐性竞态问题。

## 问题背景

在对全量 5,045 条 v1.5 批测轨迹（`CONCURRENCY = 16`）进行质量审计时，发现不同并发会话会按相同命名习惯将临时规划请求落盘到共享路径（例如 `artifacts/requests/ir_two_group_patrol_search.json`）：会话 A 调用 `write_file` 落盘后、在 `exec` 读取前的事件循环空窗期内，并发会话 B 可能覆写同一文件，导致会话 A 读到他人任务参数或触发 JSON/校验报错（全量检出 19 条高分自愈样本及低分串台案例）。该问题属于框架工具层共享目录隔离缺失，不仅影响批测稳定性，也会直接污染后续 4B 在线 RL 高并发 Rollout 奖励信号。

## 改动清单（三段式）

1、
改动：在 `nanobot-source/nanobot/providers/api_logger.py` 让 `set_session_key()` 返回 `ContextVar` 的 `Token`，并新增 `reset_session_key(token)`；在 `nanobot-source/nanobot/agent/loop.py` 的 `process_direct()` 中围绕 `_process_message()` 自动绑定并在 `finally` 块安全恢复 `session_key` 上下文。
原因：此前仅靠外部批测脚本手动设置 `session_key`，若直接调用 `AgentLoop.process_direct()` 或多协程复用同一事件循环，工具层无法稳定获取当前会话标识，且退出后可能残留上下文。
影响：任意并发入口（批测脚本、在线服务、RL Rollout worker）进入 `process_direct()` 后均自动具备协程级隔离的 `session_key`，且零侵入外部调用方与 Prompt。

2、
改动：在 `nanobot-source/nanobot/agent/tools/tmp_remap.py` 新增 `_SESSION_REQ_RE`、`_session_requests_prefix()` 与 `_remap_session_requests()`，并在 `remap_path()`（覆盖 `write_file` / `edit_file` / `read_file`）与 `remap_command()`（覆盖 `exec`）中对激活 `session_key` 的协程自动将 `artifacts/requests` 路径段透明重写为 `artifacts/requests/_sessions/<sha256(session_key)[:12]>`；同步修正 `TMP_REDIRECT` 为空时直接跳过重映射的问题。
原因：模型层与 Skill 规范保持统一易懂的 `artifacts/requests/*.json` 契约，在工具层统一做透明会话级路径隔离是改动最小、覆盖面最全且完全向后兼容的根治方案。
影响：并发会话写入与执行的同名请求文件严格落入各自 12 位哈希子目录，彻底消除跨会话覆盖；正则严格保证幂等性（已含 `_sessions` 不重复嵌套）且不误伤兄弟目录（如 `artifacts/requests_backup` / `my_artifacts/requests`）；无活跃 `session_key` 时原样透传。

3、
改动：新增 `nanobot-source/tests/tools/test_session_request_isolation.py` 自动化回归测试，覆盖无会话兼容、相对/`./`/绝对路径/裸目录/Shell 引号与等号参数、幂等性、无关目录保护及 **16 并发协程读写编辑执行同一文件名** 压力测试；同步更新 `nanobot-source/SOURCE_MANIFEST.json` 中 4 份改动文件的 SHA-256 指纹。
原因：将高并发竞态修复固化为可重复执行的自动化回归门禁，防止后续同步覆盖或引入路径正则回归。
影响：新增 2 项核心单元测试（含 16 并发端到端工具隔离验证）全部通过，且发布仓库中其余 `formatting_only_files` 维持零无关改动。

## 涉及文件

- `README.md`
- `reviews/20261210-nanobot-session-request-isolation.md`
- `nanobot-source/SOURCE_MANIFEST.json`
- `nanobot-source/nanobot/agent/loop.py`
- `nanobot-source/nanobot/agent/tools/tmp_remap.py`
- `nanobot-source/nanobot/providers/api_logger.py`
- `nanobot-source/tests/tools/test_session_request_isolation.py`

## 验证记录

- 发布仓库并发隔离回归测试（直接以 `PYTHONPATH=nanobot-source` 加载，确认命中发布仓库源码）：
  - `PYTHONPATH="$(pwd)/nanobot-source" python3 nanobot-source/tests/tools/test_session_request_isolation.py -v` → 2/2 通过（含 16 并发协程同文件名 `write_file` → `edit_file` → `read_file` → `exec` 零串台，生成 16 个独立 `_sessions/<sid>` 目录）。
- `nanobot-source/SOURCE_MANIFEST.json` 校验：4 份改动文件的 SHA-256 指纹 4/4 校验通过，与本地运行环境 `/data01/whyu11/nanobot` 的功能改动逐行一致。
- *说明：对比本地 `/data01/whyu11/nanobot` 与远端 `nanobot-source/`，其余 11 个仅尾随空格/空行差异的文件已在 `SOURCE_MANIFEST.json` 登记为 `formatting_only_files`，本次刻意不引入空白噪音；`chat_with_bot/` 继续保持脱敏便携版本。*
