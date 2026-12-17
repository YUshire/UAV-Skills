# UAV 轨迹 SFT 转换与打分管道

本目录汇总「跑批 → 转 SFT → 批测打分 → 算分合并」精简三脚本流程（直接从纯净 SFT 内存拼装评审提示词，不再落盘冗余的 `*_sft_reward.jsonl`）。

## 目录结构

```text
转换/
├── convert_traces_to_sft.py        # 阶段 2：跑批 -> 纯净 SFT（增量写入 tools + 原地转换 messages）
├── run_reward_scoring.py           # 阶段 3：读 SFT + score_prompt.md 实时拼装打分，写 scores 账本并自动合并
├── attach_reward_outputs.py        # 阶段 4：将打分结果聚合算分并合入 SFT（*_sft_scored.jsonl）
├── README.md
└── data/
```

## 标准运行命令

```bash
cd /data01/whyu11/uav_workspace/chat_with_bot/转换

# 1. 跑批 -> 转纯净 SFT（默认读 ../chat_output_traces.jsonl，输出至 data/chat_output_traces_sft.jsonl）
python3 convert_traces_to_sft.py

# 2. 直接读 SFT 实时拼装提示词打分并自动合并（默认写入 score_results_deepseek.jsonl 与 chat_output_traces_sft_scored.jsonl）
python3 run_reward_scoring.py --concurrency 14 --resume

# 3. 单独重跑算分与合并（不重跑模型，直接把已有打分账本合入 SFT）
python3 attach_reward_outputs.py data/chat_output_traces_sft.jsonl \
  --scores data/score_results_deepseek.jsonl \
  -o data/chat_output_traces_sft_scored.jsonl
```

有 `session_key` 的样本以它作为唯一关联键。`q_id` 可能重复。新分数仍会记录输入与评分配置指纹用于审计，但 `RESUME=True` 默认按 `session_key` 与轨迹内容续跑（中途改提示词不会导致已打完的条目全量重评，受影响的样本后续按名单单独补评即可）；仅在需要强制按新配置全量重评时传 `--strict-config-hash`。

规则门控可能调整合并结果的 `decision`。`final_score` 和 `rm_decision` 保留模型维度分数算出的结果。改动纯规则后可以通过第 3 步重新合并；改动提示词后，受影响的样本需要重新请求评分。补评时可将所选会话写入单独的输入文件，用 `--no-attach` 写入独立账本。核对补评分数后，可以在独立输出中用原始账本加补评账本合并，补评账本的同一 `session_key` 放在后面。

## 1216 断点续跑和耗时诊断

在转换目录运行 `python3 resume_1216.py --check` 只读核对进度。旧进程退出后，用一条命令续跑。

```bash
python3 /data01/whyu11/uav_workspace/chat_with_bot/转换/resume_1216.py
```

原进程仍在运行或被 Ctrl+Z 挂起时，入口会拒绝写入。旧脚本收到 Ctrl+C 后可能继续等待线程退出，以实际退出为准。已经返回并写入账本、session_key 与轨迹哈希匹配且十维评分有效的记录会复用。中断时尚未落盘的请求需要重发。已完成合并的整份文件直接跳过，部分完成的文件先备份到 `data/rm_ab_1216/resume_时间戳/`。入口会验证本批输入、评审模板和脚本，确认旧进程退出才会把已测试的候选脚本切换为正式文件。旧脚本备份为 `data/rm_ab_1216/before_1216.py.bak`。

续跑固定使用原模型、并发 20、温度 0、首轮 12288、超长重试 20480 和原兜底。新增 `--pipeline-files` 让两个文件共享同一请求池，降低前一文件收尾时的闲置。未传此选项时仍按文件串行。文件内最终顺序不变。服务端的批次组合可能变化，零温也无法保证重打分数绝对一致。

### 1216 小样本实验

本次等待任务只读核对正式批次，最多等 24 小时。948 条全部成功且合并、打分进程已退出后，才会切换候选脚本并进行独立实验。如已手动通过续跑入口切换过，直接使用同一版本。每组启动前要求服务连续三次无运行与排队请求。每组最多等 4 小时。进度见 `data/rm_ab_1216/after_1216.log`。实验不修改正式账本或自动推广采样参数。

- 对同一批 40 条重跑原参数、仅超长重试温度 0.4 和上限 16384 的 A、思考阶段温度 0.6 和 top_p 0.95 的 B。按首轮、扩容、关闭思考的比例分层，兼顾模型、长输入、低分。排除逼近上下文上限的样本，保留全部轨迹。
- `data/rm_ab_1216/trial/sample.json` 保留样本清单和历史评分。三组 JSONL 按 index 回查评分及每次尝试，记录 finish_reason、reasoning_tokens 和用时。缺失的推理统计记为未知。截断时若服务提供思考内容，用末尾至多 4096 字中重复的 64 字滑窗占比辅助判断复读。该统计不影响请求和评分。
- `data/rm_ab_1216/trial/report.json` 逐组更新，含总墙钟时间、累计请求时长、重试率、关思考比例、长输入统计、均分差、MAE、分级和红线一致率。比较的是原始 RM 账本，后处理规则不变。只有对历史和重跑对照的总分、十维分、分级、红线逐条一致，且实际触发过实验采样、无传输或上下文错误、兜底率未增、墙钟与累计请求时长均降低时，才标记为可复核。样本通过不能保证全量无差异。
