# 复杂任务图规划 SOP（`plan_task_graph.py` 一页闭环）

> 适用：独立接口步骤（`scan` 扫描战壕/道路、`record_start/stop`、`photo`、`set_mode` 红外/高清、`track`、`observe`、`hover`、`wait`、`report`、`transit` 纯飞行途经点）、条件分支（`found`/`not_found`/`timeout`）、发现后动态位置、或跨机先后依赖。**本入口只规划不下发；无需读取 `artifact-pipeline.md` 或 `combined-tasks.md`。**

## 4 步标准执行动作序列（SOP）

1. **查事实（1 轮极简并行）**：
   - 运行模式由 `AGENTS.md` 静态开关决定，禁止调用 `self_check.py` 或预先探测环境。
   - **合并查库 + 批量偏移**：多地点只调 **1 次** `query_location.py`（`WHERE region_name IN (...)`）；需算多个相对偏移时读 `spatial-compute` 调 **1 次** `calc_offset.py --batch '[...]'`；性能极值/机型筛选**先用 `prepare_candidates(center_lon, center_lat, ...)` 筛周边可达池再排序**，严禁脱离目标坐标全库挑机；区分真垂直起降固定翼用 `uav_model='VTOL'`（`takeoff_mode='vtol'` 全库通用）。
2. **构图并一次并发规划**：
   - 单图将任务图 JSON 写入 `artifacts/requests/tg_<唯一名>.json`，执行：
     `uav_runtime/.venv/bin/python uav_runtime/run.py skills/mission-planning/scripts/plan_task_graph.py --input-file artifacts/requests/tg_<唯一名>.json`
   - **3–5 组独立复杂任务（如各组指定不同机型/速度、各自含 2 段顺序任务或条件分支）必用批量多线程模式（`groups`）**：直接把 `{"groups":[{"group_id":"A", ...}, ..., {"group_id":"E", ...}]}` 写入 **1 份** JSON，调 **1 次** `plan_task_graph.py` 即可在后台多线程并发求解且**单组失败天然隔离、绝不连坐其余组**——**严禁**手写 5–12 个单组文件反复二分重跑！
   - **严禁**再重复跑普通 `--pipeline` 或多次试探 `plan_task_graph`。
   - **纯飞行（`transit`）与超预算硬截断**：`transit` 节点在 `params` 中直接填 `lon`/`lat`（或 `target` 登记地名）后，规划器会自动核算航程、电量并组装 `follow_path` 动作（单机 `uav_ids` 或 `required_drones:1` 会自动绑定到全部节点，未点名纯飞行也可自动选机），无需再手调 `offline-preview.md` 估算。`search`/`patrol` 节点已自带转场段，无需在其前方额外加同坐标 `transit`；“等待下一步指令”在任务末尾按 `hover`（不返航）处理，在中段出现时如实标注时长待人工指令确定，严禁自行编造秒数。一旦返回超预算（`INFEASIBLE`），立刻止损按超预算交付，禁止手算大圆距离、禁止反事实假设、禁止再套跑 `--pipeline`。
   - 若工具返回 `INFEASIBLE` / `BLOCKED` / `TIME_RESERVATION`，直接读 [diagnostics.md](diagnostics.md) 按表处置（仅当任务参数本身物理合理、只是点名机 `CANDIDATE_EXCLUDED` 且 `retained_uav_ids` 非空或需查周边替代机时，调 1 次 `prepare_candidates`；**若因物理性能硬冲突、`ALTITUDE_INFEASIBLE` 超载荷探测/升限上限、指定系列全库无满足条件或载荷交集为空导致失败，立刻停止并按模板 B 拦截反问，严禁换机生成备选或输出动作 JSON，严禁逐架换机号重写 JSON 试跑**）。
3. **目标校验（仅带检测目标时）**：
   - 读 `target-detection/SKILL.md`，用 `summary.task_keys`（或对应分支 `summary.scenarios[*].task_key`）作 `search_id`，仅对带检测目标的搜索执行机调 `validate_targets.py`。
   - **扫描对象（战壕/道路）放在 `scan` 节点，绝不塞进 `targets`。**
4. **按 `summary` 交付（无需拆产物）**：
   - `summary` 已包含 `planning_status`、`show_actions`、`task_keys`、`budget_scope`、`reply` 以及去重后的 `scenarios`（含各分支 `task_key`、`assignments`、`reserved_airborne_time_s`、`takeoff_to_jobs_m`、`violations`、`pending`）。
   - 按 [plan-delivery.md](plan-delivery.md) 用日常中文逐项说明执行机、区域/对象、先后/并行、触发条件、时长（缺则标待补）、结束动作、全部 `violations`/`pending` 告警及未下发/未验证边界；**但凡生成了规划（非 `INFEASIBLE`/`BLOCKED`），`summary.scenarios[*].assignments[*].actions` 已按机组装好动作 JSON，回复中必须用合法 ` ```json ` 代码块逐机完整展示，严禁遗漏**；保留原图请求文件作为意图记录。

## 输入 Schema 速查（一次写对，禁止试错）

顶层字段：`nodes`（必填，1..64）、`edges`（最多 256）、可选 `flight_alt`（未指定时省略，默认 `min(50 m, max_altitude)`，须 `> 0.3`）、`speed`（全局速度）、`work_speed`（仅作业段速度，转场仍按巡航速度；如“贴边慢速”用 `work_speed` 而非压低全局 `speed`）、`search_timeout`（默认 1200）、`return_to_home`（布尔值：**默认 `true`，未指定是否返航时省略；仅全部任务均须原地悬停/待命/不返航时设 `false`；同一任务图内同时存在“返航组”与“原地待命组”时直接省略顶层 `return_to_home`，仅给待命机末节点加 `hover`，规划器自动区分单程悬停与往返返航，禁止拆成多份图文件**）、`uav_ids`、`exclude_uavs`、`payload`、`constraints`、`solver_options`、`max_duration_s`、`observed_events`、`runtime_bindings`。**3–5 机无条件分支独立多组优先合并写入同一份任务图 JSON 一次完成（已支持单机 `return` 中段重置与每节点独立 `uav_id`）；仅当存在多个不同区域的独立任务组且超过 1 组含条件分支时，才按组拆成独立任务图并行规划——【铁律】同一区域的 2–5 机共担/分段/分片/网格包干/圆边排查任务（哪怕含 `found` 事件出边），严禁手拆成 N 份单机图，必须写成 1 个共享节点 + `required_drones: N`！**

- **`constraints` 精确类型（严禁写错）**：
  - `fixed_assignments`：`{"节点id": "UAV-XXX"}`（单机固定字典）
  - `allowed_assignments`：`{"节点id": ["UAV-A", "UAV-B", ...]}`（节点允许机号数组字典）
  - `single_owner_jobs`：`["节点id"]`（禁止拆分的节点数组）
  - `required_drones`：**全局正整数 `1..64`（绝非字典！）**，表示本次实际出动总架数；2~5 机共担同一区域用 `allowed_assignments`（或顶层 `uav_ids`）+ 全局 `required_drones` 组合实现。
  - `collaboration_mode`：可选 `"parallel"`（仅明确要求同时/同步抵达重叠作业时使用）或 `"relay"`（**分段/分头/分片/网格包干/交替/接力等不要求同时刻到达的多机共担任务统一设 `"relay"`**，避免近机在空中空等远机超预算）。
  - `max_uavs_per_job`：可选 `1..64` 整数（默认 `5`）。

| 节点字段 | 严格契约 |
|---|---|
| `id` | 唯一编号，字母开头，仅 `[A-Za-z0-9_-]` |
| `action` | 区域动作：`search`、`patrol`；接口动作：`scan`、`track`、`observe`、`record_start`、`record_stop`、`photo`、`set_mode`、`hover`、`wait`、`report`、`transit`、`return`、`land` |
| `uav_id` | 仅单架指定机时填。**多机共担或自动选机时省略节点层 `uav_id`**，改在顶层 `constraints` 写 `allowed_assignments` 与全局整数 `required_drones` |
| `actor_mode` | 可选 `"discoverer"`：多机共担搜索后置的 `report`/`track`/`hover`/`observe` 节点，表示由最先发现目标的那一架在运行期执行 |
| `job` | **仅 `search`/`patrol` 必填**（`place` 或 `center_lon/center_lat` + `shape` + 尺寸 + 可选 `path_mode:"coverage"|"boundary"`、`partition_mode:"auto"|"grid"|"perimeter"|"strip"|"sector"`、`entry_side:"south"|"north"|"east"|"west"`、`direction:"cw"|"ccw"`、`laps`、`search_timeout`、`name`；沿边界搜索/绕飞 N 圈搜目标设 `action:"search", path_mode:"boundary", laps:N`；发现后动态区域用 `"center_from":{"from_step":"S1","field":"target_position"}` 且须受 `found` 约束）。**严禁在 `job` 内写 `job_id`/`uav_id`/`task_type`** |
| `params` | **仅允许**：`duration_s`（正秒数）、`stop_condition`（如 `"target_out_of_region"`，用于“目标越界/移出区域则停止跟踪”）、`mode`、`target`、`targets`、`description`、`until_step`、`lon`/`lat`（或 `longitude`/`latitude`，供 `transit` 传精确坐标）。`transit`/`report`/`scan`/`track`/`observe` **不写 `job`**；`track` 的 `params.target` 填目标名称字符串（如 `"发现目标"`），**严禁**写 `{"from_step":...,"field":"target"}`（动态引用唯一合法格式为 `{"from_step":"S1","field":"target_position"}` 且仅限 `found` 分支）。**【反擅自主张红线】`description` 仅用于说明已登记闭集动作的参数细节，严禁把系统不支持的载荷/物理作业/交互动作塞入 `description` 冒充“能力步骤保留”！** |
| `join` | 默认 `all`（全部前置满足）；`any`（任一满足）。未指定结束动作时省略显式 `return`/`land`；**若写了显式 `return` 节点请省略顶层 `return_to_home`（工具自动去重，不重复计算返航）**；仅待命收尾加 `hover`；汇合互斥分支须设 `join:"any"` |

- **依赖边与“完成前项”语义**：`{"from":"S1","to":"T1","on":"completed|found|not_found|timeout"}`（省略 `on` 默认 `completed`；后三者仅来自 `search` 且互斥；仅含 `on:"found"` 出边时，规划器自动将未发现与超时合并为 1 支 `not_found`，无需为超时做多余推理）。连续多目标搜索中，“完成前项后再执行后项”用 `on:"completed"`（无论发现目标并报告还是扫完规定圈数/超时，均视为前项完成并转入后项，绝不无限循环）；仅明确要求“发现才继续”时用 `on:"found"`。`T1(track, stop_condition:"target_out_of_region")` 后无需额外添加无指定机号的 `return` 节点（默认 `return_to_home: true` 已自动涵盖返航）。无界循环（“直到找到”）须先说明需有限终止条件或展开为有界节点。
- **模糊/动态语义默认建模约定（禁止发散与反复改图）**：
  - **未点名机号**：用户仅说“找架续航较好/空闲的无人机”而未指定机号时，**省略顶层 `uav_ids` 与节点 `uav_id`**，让规划器自动在全部可达机中择优（避免手选单机漏掉默认航高即可行的更近机）；
  - **载荷保真**：用户未明确指定载荷（如仅说“扫描战壕”未提激光雷达）时，严禁擅自加 `payload` 过滤；
  - **前置四项公理守门（与 `mission-planning/SKILL.md` 第零步完全一致）**：凡任务含**封闭能力白名单之外的载荷/物理作业/交互/路径/控制要求**、**违背物理常识或性能硬冲突**、**缺失显式地点或明确尺寸**（严禁默认起飞点、严禁擅自挑地借库），或 **`search` 节点缺少具体搜索目标**，须在第零步直接按模板 B 拦截反问，**禁止建图、禁止写进 `description` 保留、禁止换机兜底**（单机顺序多步与多机共担耦合任务任一步受阻则整条拦截；仅完全独立的异机任务组按组隔离）。用户指定了区域形状并给出尺寸时完全以用户为准覆盖登记区；“某地周围 N 米内”以该显式基准地中心为圆心、半径 `N` 米圆形；“保持链路”作运行前提不拦截；工具会自动从 `photo`/`scan(激光)`/`set_mode` 推导隐含载荷并与顶层 `payload` 取**交集**，若无可达交集机按实阻断/反问，禁止静默派单载荷机替代；
  - “多目标分头找”直接按给定区域与机组各建 1 个 `search` 节点（未把目标逐一绑死到特定区域时，各搜索节点均挂全部待找目标列表）；
  - “确认找到后由能接手的那架跟着，其余继续搜”直接建省略 `uav_id` 的 `track` 节点并用 `on:"found"` 连接即可，未明确的跟踪执行机/时长交由工具自动标 `pending`（`NEEDS_EXECUTOR`/`NEEDS_DURATION`/`RUNTIME_TRAJECTORY`），**禁止**脑补续搜节点（如 `S1b/S2b`）或在思考中反复推翻建模方案。

## 示例（多机分组共担 + 条件跟踪 + `constraints` 精确写法）
```json
{
  "uav_ids": ["UAV-343","UAV-382","UAV-292","UAV-231"],
  "flight_alt": 50.0,
  "constraints": {
    "allowed_assignments": {"S1": ["UAV-343","UAV-382"], "S2": ["UAV-292","UAV-231"]},
    "required_drones": 4
  },
  "nodes": [
    {"id":"S1","action":"search","job":{"name":"区域A","center_lon":121.628265,"center_lat":23.998125,"shape":"rectangle","length":12,"width":8},"params":{"targets":["穿蓝色上衣的人","穿橙色上衣的人"]}},
    {"id":"S2","action":"search","job":{"name":"区域B","center_lon":119.613196,"center_lat":23.5693,"shape":"rectangle","length":20,"width":10},"params":{"targets":["穿蓝色上衣的人","穿橙色上衣的人"]}},
    {"id":"T1","action":"track","params":{"target":"发现目标","description":"确认找到人后由能接手的那架跟踪，其余继续搜"}},
    {"id":"T2","action":"track","params":{"target":"发现目标","description":"确认找到人后由能接手的那架跟踪，其余继续搜"}}
  ],
  "edges": [{"from":"S1","to":"T1","on":"found"},{"from":"S2","to":"T2","on":"found"}]
}
```
> 常见单节点写法速查（均不写 `job`）：
> - **扫描（`scan`）**：单区域扫描直接用 `S1(action:"search", job:{"place":"..."})` → `SC1(action:"scan", params:{"targets":["战壕"],"description":"扫描战壕并采集数据"})`（`completed` 边连接，勿额外加 `transit`，未指定载荷不传 `payload`）。
> - **纯飞行途经点（`transit`）**：`{"id":"M1","action":"transit","uav_id":"UAV-107","params":{"target":"屏东万金机械化步兵营区","description":"飞往(120.4875,22.674313)"}}`。

## 结果判读与执行边界
- 外层 `status=OK` 仅代表正常返回；以 `summary.planning_status` 为准：`PLANNED` / `CONDITIONAL` / `NEEDS_DATA` / `INFEASIBLE` / `BLOCKED`。
- `reserved_airborne_time_s` 已包含起降、完整搜索时限、已知等待与返航（勿与单节点阶段耗时混淆）；出现 `TIME_RESERVATION` 告警必须如实告知，但不能断言物理无解（可建议缩短搜索时限）。
- 严格同高冲突（多机自动错高 +0.3m）与扫描中实时同时检测/中断跟踪均如实说明尚未满足或未验证；严禁把条件图或几何前段拼进旧 `queue_batch` 下发；即使有分支不可行，回复仍须保留全部节点、触发条件、时长与结束动作。
