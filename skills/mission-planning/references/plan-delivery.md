# 方案交付与拦截模板

## 1. 正常规划交付（优先沿用 `summary.delivery_draft`）

`assemble_plan.py` 与 `plan_task_graph.py` 已在 `summary.delivery_draft` 中按标准结构生成了结论、结束策略、参数表格、预算范围、告警及未核对现场障碍/目标未验证声明。回复时**直接基于 `summary.delivery_draft` 输出日常中文**，并核对以下 4 项：

1. **数值与区域**：沿用 `summary` 原值（`estimated_range_m`、`estimated_battery_after`、`takeoff_to_jobs_m`、`reserved_airborne_time_s`、`max_distance_m`），补充清晰的区域来源与默认参数，不手算篡改；多分支任务在表格中逐分支列出并与下方动作代码块一一对应（动作与预算相同的分支可合并）。
2. **动作序列展示**：
   - `summary.show_actions` 为 `true` 且规划通过（非 `INFEASIBLE`/`BLOCKED`、非纯可行性咨询）时，必须在 `### 动作序列` 下用合法 ` ```json ` 代码块逐机完整输出 `[...]` 数组（保留外层方括号与全部 `cmd`/`task_id`/`step_id`/`params` 字段，严禁去掉方括号、删字段或直接贴外层机号字典）。
   - 若返回 `summary.actions_file`，用 `read_file` 读该文件 **1 次**，按机号逐个取出对应的 `[...]` 数组原样输出，禁止拆读原始大产物。
   - 前置拦截、不可行/报错、纯可行性咨询或 `show_actions=false` 时**不展示动作序列**；某组全部候选机不可行时，不把已淘汰机列入方案表格。
3. **交付请求 JSON（仅普通 `--pipeline` 且 `assemble_plan` 返回 `artifact_created=true`、非纯可行性咨询时写入）**：
   写入 `artifacts/requests/delivery_<task_key>.json`（复杂任务图保留原图 JSON 即可；失败或拦截时不写）：
   ```json
   {
     "task_key": "<summary.task_key>",
     "artifact_file": "<assemble_plan返回的artifact_file>",
     "participants": ["UAV-003"],
     "targets": [],
     "policies": {"land_on_return": true}
   }
   ```
   - 默认 `{"land_on_return": true}`；仅明确要求盘旋/悬停/待命/不返航时写 `{"land_on_return": false, "on_search_complete": "HOLD"}`。
   - 发现后跟踪：在 `policies` 增加 `"on_first_confirmed": "APPROACH_AND_TRACK", "tracking_target_ids": ["<target_id>"]`。
4. **日常中文表达**：全文纯中文（无英文开场白）；禁用 `dry-run`、`离线校验`、`本地校验`、`mock`、`submitted`、`中央下发通道`、`任务入口`、`规划工具`、`独立接口步骤`、`task_graph_plan`、脚本及绝对路径等内部术语；仅说明实际生成或受阻的内容及未下发状态。未核对的要求逐项列出，不承诺确认后执行。

---

## 2. 模板 B：前置拦截 / 性能不达标（严禁生成替代方案或动作 JSON）

> 适用于 `mission-planning/SKILL.md` 第零步的 4 类拦截（能力/性能不匹配、地点或尺寸缺失、搜索目标缺失、违背物理常识）。异机独立多组中仅受阻组套用本模板，其余合法独立组正常交付。

```markdown
### 任务无法下发（<按实填写：当前能力不足 / 性能参数不达标 / 必要信息缺失 / 任务设定不符合常理>）
- **拦截原因**：<一句话指出原指令中具体受阻项，如“要求投掷灭火弹/机载喊话/布设线缆，超出当前载荷与动作能力”“未给出矩形巡逻区的具体地点”“要求圆周搜索但未指明搜索目标”“要求在陆地阵地上空搜索海底潜艇，不符合客观常识”>
- **当前能力 / 条件边界**：<简要说明系统仅支持高清/红外/激光雷达感知与飞行、覆盖/绕边/搜索/巡逻/扫描/跟踪/拍照录像/上报等能力，或说明缺失的必填条件/实测性能上限>
- **处理状态**：本次任务（或受阻任务组）未生成可执行动作序列，尚未下发。

### 请您确认或调整
<直接反问用户，给出 1–2 个清晰可行的补充或调整方向。>
```

---

## 3. 模板 C：在线提交与运行状态（仅 `ONLINE_EXEC` 模式）

```markdown
### 任务执行状态
- **当前状态**：<任务已下发（尚未收到起飞消息） / 任务下发失败 / 故障处置中>
- **详情说明**：<一句话说清执行机、任务内容及失败原因或处置安排>
```
