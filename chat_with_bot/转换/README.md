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
