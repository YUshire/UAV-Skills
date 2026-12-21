---
name: mission-planning
description: 总控任务规划与可行性评估入口：通过声明式编译器 plan_mission.py 一步整合其余 6 个 Skill（查库、偏移、航迹、分配、目标校验、飞控校验）并生成标准交付草稿。不管：非规划类的查库、坐标换算、只读航迹预览、动作校验、独立感知、纯数值分配咨询及它们的多步自由组合。
---

# 统一任务规划（`skills/mission-planning/scripts/plan_mission.py`）

> 凡完整飞行/巡逻/搜索任务或可行性评估，**只需 1 步调用 `plan_mission.py`**，**禁止**为常规规划再分别读取 `data-query`、`spatial-compute`、`target-detection`、`plan-delivery.md` 或手动拆分脚本（仅当用户额外明确要求规划摘要之外的独立查库/对比/换算输出时，才按需补调对应原子 Skill）。

## 系统能力底座与 4 类前置拦截
- **机载载荷（仅 3 类）**：`高清相机`、`红外相机`、`激光雷达`（纯空中感知平台，无投放/吊运/抓取/搬运/载人/喷洒/布线/挂物/喊话广播/通信中继/干扰/打击/气体或磁探等装置）。
- **飞控底层动作（7 个）**：`arm`、`takeoff`、`follow_path`（航点飞行）、`patrol_move`（边界绕飞）、`fuel_explore`（区域探索）、`hover`（悬停）、`land`（降落）；**区域路径（2 种）**：`coverage`（弓字形/扇区/网格覆盖）、`boundary`（外边界绕飞）；另支持预留接口动作（`scan`/`track`/`observe`/`report`/`photo`/`record_start`/`record_stop`/`set_mode`/`wait`/`transit`/`return`）。
- **4 类必须拦截的情形**（单机多步或多机共担耦合任务任一步受阻则整条拦截；完全独立的异机多组按组隔离，受阻组拦截、合法组照常规划）：
  1. **能力不匹配**：要求系统没有的硬件或作业（投放/吊运/喊话/喷洒/布线/干扰/打击/特种检测等），或**由外向内/自圆心向外一圈圈收缩/扩张（类螺旋/同心圆）**、实体去重计数达标停止、边巡边报进度、禁飞区动态绕行、遇障升高避障、跨趟定时循环、整趟墙钟硬限时、单段搜索时限超系统当前上限 → 写入对应组的 `requested_capabilities` 交工具拦截（支持直接写中文能力名），**严禁**写进 `description` 保留或删掉后继续规划。
     - **区分（勿误拦）**：**沿外边界绕飞 N 圈**、**未指明“由外向内收 / 自圆心向外推”的普通“逐圈搜索 / 环形逐圈 / 圆面逐圈覆盖 / 多机交替逐圈”**及单机弓字形/扇区覆盖均受支持（直接正常规划，严禁误拦；**仅**明确写“螺旋”或“由外向内收 / 自圆心向外推”才拦截）；“沿边界连续巡逻 N 周”指绕飞 N 圈；“保持通信链路”作运行前提不拦截。
  2. **地点或尺寸缺失**：未给出明确地名、坐标或相对偏移基准点，或自定形状/偏移新区域缺数值尺寸（含“适中/大致/不明”或 null）→ 留空交工具触发 `NEEDS_CLARIFICATION` 或直接反问，**严禁**默认无人机登记起飞点、擅自从地点库挑地或借用原库尺寸。
  3. **搜索目标缺失**：凡搜索/搜寻/排查/查找或“发现目标后……”任务必须如实填 `action: "search"`，缺目标时留空 `targets` 交工具拦截或反问（可询问是否改巡逻），严禁擅自改写为 `patrol` 绕过。
  4. **违背物理常识**：目标、状态或空间环境明显违背物理/地理常识（如陆地阵地搜海底潜艇、楼顶航母、空中倒立/悬浮/游泳/潜水/200 节行驶的装甲车、海底移动或高速滑行的地面设施、“会隐身”目标等）→ 写入该组 `commonsense_issues` 交工具拦截（或直接拒绝），不当普通文本塞进 `targets` 规划。

## 1 步执行流程
1. 将用户需求直接翻译为下方 **声明式 Mission IR JSON**（简短任务直接 `--input '<json>'`；多组复杂任务写入 `artifacts/requests/ir_<唯一英文名>.json` 后 `--input-file`）。
2. 执行唯一规划命令：
   `uav_runtime/.venv/bin/python uav_runtime/run.py skills/mission-planning/scripts/plan_mission.py --input '<json>'`
3. 按返回的 `status` 与 `summary.delivery_draft` 用纯日常中文回复用户：
   - 若返回 `summary.actions_file`，用 `read_file` 读取该精简文件 **1 次**，按机号逐个取出对应的 JSON 数组 `[...]` 原样输出代码块（保留外层方括号与全部 `cmd`/`task_id`/`step_id`/`params` 字段，严禁贴外层字典或拆读 `artifact_file`）；无 `summary.actions_file` 时动作已直接在 `summary.delivery_draft` 内。
   - **按需展开参考页（平时不读）**：
     - 含条件分支（找到/没找到/超时）、`center_from` 动态位置、`discoverer` 或 `until_step` → 读 [advanced-graph.md](references/advanced-graph.md)。
     - 工具返回 `INFEASIBLE` / `NO_MATCHING_UAV` / `COORDINATE_RANGE_EXCEEDED` / `TIME_RESERVATION` 需确认备选规则 → 读 [diagnostics.md](references/diagnostics.md)。
     - 仅在 `ONLINE_EXEC` 模式下下发或运行控制（当前 `PLANNING_ONLY` 禁止读取）→ `../flight-control/references/online-submission.md` / `runtime-control.md`。
     - *（`artifact-pipeline.md`、`task-graphs.md`、`combined-tasks.md` 仅留作底层单步排查参考，常规任务无需读取。）*

## 声明式 Mission IR 速查

顶层字段：
- `mode`：`"plan"`（默认）或 `"feasibility_only"`（只评估可行性，不写交付文件、不展示动作序列）。
- `env`（可选）：`{"wind_speed_mps": 13, "temperature_c": 25}`（有明确天气/风速/温度要求时必填，工具自动校验机队耐受极限）。
- `requested_capabilities`（可选数组，支持写顶层或单组内）：填入标准超界键（`"spiral_path"` 螺旋由外向内/由内向外、`"concentric_rings"` 由外向内或自圆心向外逐圈收缩扩张、`"entity_count_stop"`、`"streaming_progress"`、`"nofly_reroute"`、`"dynamic_obstacle_avoidance"`、`"periodic_schedule"`、`"wall_clock_total_timeout"`、`"search_timeout_exceeded"`）或任意未支持硬件/作业的中文名称（如 `"机载喊话器喊话"`、`"投掷灭火弹"`、`"布设通信线缆"`），工具自动隔离拦截。
- `commonsense_issues`（可选数组，支持写顶层或单组内）：任务违背物理/地理常识时填入简要说明，工具自动隔离拦截。
- `groups`（推荐，1 组或多组独立/共担机队）：每个组对象支持：
  - `group_id`：如 `"G1"`；`required_drones`（默认 `1`，共担时填 `2..5`）；`collaboration_mode`（多机共担/网格/分片/分段/交替逐圈默认省略，系统自动采用非阻塞分片协同；仅明确要求“同时刻同步抵达”时填 `"parallel"`）；`ordered`（同机多步默认 `true`）；`return_to_home`（默认 `true` 返航降落——即使含中段/末段 `hover` 待命，只要最终返航也省略或填 `true`；仅明确要求最终原地悬停不返航才填 `false`）；`flight_alt`（未指定时省略，默认 `min(50 m, max_altitude)`；**定性高度约定**：「高空」默认 `50` 米、「低空」默认 `10` 米（填 `"flight_alt": 10`）；用户给出明确数字航高含“保持 60/80 米盘旋”“中心上空高 60 米”“高 50 米”时以数字为准并**必填在对应组内**，勿写到顶层污染其他组，勿将水平偏移距离如“东南方向 80 米高 50 米”中的 80 米误作航高）；`speed` / `work_speed`（**速度铁律**：① 未指定速度时省略，默认沿用逐机巡航速度 `cruise_speed`；② 要求**全速/最大速度/最快速度/极速**时，直接在对应组或对应任务上填 `"speed": "max"`，工具自动按所选机型 `max_speed` 规划，**无需先调 `data-query`**，不要把选机值抄进 `speed`；③ 慢速/低速直接填 `"speed": "slow"`（或仅作业段 `"work_speed": "slow"`），按巡航速 50% 自动规划，无需查库或猜值；分段无法核实则暂停交付。
  - **交付前核对**：逐组逐段对照原话与返回动作中的速度、航高和停止条件。选机指标、文字描述、摘要和其他分支均不能证明已落实。斜向切入应直接写八向 `entry_side`（勿改用正方向，并区分地点偏移）。缺失、未验证或报错时暂停交付待核项，严禁声称其余通过或确认即执行，禁止反复试跑。
  - 速度单位 m/s，须为有限正数且≤`max_speed`；全速填 `"max"`、慢速填 `"slow"`；各组独立继承顶层默认值，不借用他组覆写。
- `prefer` 排序使用真实字段名。抗干扰等级用 `emi_resistance_level`（high > medium > low），默认降序，`dist_m` 默认升序。按巡航速度选机与指定任务速度分别处理。
- `uav_filter`：`uav_ids`、`exclude_uavs`、`uav_series`（`"微型"`/`"小型"`/`"轻型"`）、`uav_model`（`"VTOL"`/`"MR"`）、`takeoff_mode`、`payload_all`（如 `["激光雷达","高清"]`）、`payload_any`、`where`（支持状态/资源字段任意过滤，如 `{"max_altitude":{"eq":500}}`、`{"max_endurance":{"min":91}}`、`{"cruise_speed":{"eq":10.6}}`、`{"max_wind_speed":{"eq":5}}`）、`prefer`（排序偏好如 `["max_endurance","dist_m"]`、`["battery_level"]`）。
  - `tasks`（组内按先后顺序的任务数组）：
    - `action`：区域动作 `"search"` / `"patrol"`；接口动作 `"transit"`、`"report"`、`"hover"` / `"wait"`、`"scan"`（对象放 `target`/`targets`，未指定激光雷达则不加 `payload`）、`"photo"`、`"record_start"`、`"record_stop"`、`"set_mode"`、`"track"`、`"observe"`、`"return"`、`"land"`。
    - 地点与几何：`place`（登记地名或别名）、`offset`（`{"direction":"正东|西南|...","distance_m":56}`；偏移新区域若缺尺寸则留空交工具反问）、`center_lon`/`center_lat`、`shape`（`"circle"`/`"rectangle"`；指定形状缺尺寸则只填 `shape` 留空尺寸）、`radius`/`diameter`、`length`（东西向米）、`width`（南北向米）、`path_mode`（`"coverage"`/`"boundary"`）、`partition_mode`（`"auto"|"grid"|"perimeter"|"strip"|"sector"`）、`entry_side`（八向 `"north"|"south"|"east"|"west"|"northeast"|"southeast"|"northwest"|"southwest"`，支持中文方位）、`direction`（`"cw"|"ccw"`，指定顺/逆时针时必填）、`laps`、`search_timeout`（搜索阶段限时，默认及上限由飞控配置动态决定，当前默认 1200 秒/20 分钟；若用户指定了搜索限时，**须如实传入数值交工具校验/拦截，严禁私自截断**；若限制含起降转场的整趟总时长则写 `wall_clock_total_timeout` 拦截）；单段特殊速度/航高可直接写 `speed`/`work_speed`（数值、`"max"`/`"slow"`）/ `flight_alt`。
    - 目标：`targets`（如 `["移动的雷达车"]` 或对象数组，搜索任务必填）、`target`/`description`/`duration_s`/`max_distance_m`/`mode`/`stop_condition`（接口动作参数）。

## 示例：多组独立机 + 相对偏移 + 巡逻/飞行/搜索（1 步完成）
```json
{
  "groups": [
    {
      "group_id": "G1",
      "uav_filter": {"uav_series": "小型", "where": {"cruise_speed": {"eq": 10.6}}},
      "tasks": [
        {"action": "patrol", "place": "桃园大园空军战备机场", "offset": {"direction": "东北", "distance_m": 65}, "shape": "circle", "radius": 26, "path_mode": "boundary", "laps": 3},
        {"action": "transit", "place": "桃园观音对空警戒雷达站", "offset": {"direction": "正西", "distance_m": 56}},
        {"action": "report", "target": "到达坐标"}
      ]
    },
    {
      "group_id": "G2",
      "speed": "max",
      "return_to_home": false,
      "uav_filter": {"uav_ids": ["UAV-391"]},
      "tasks": [
        {"action": "transit", "center_lon": 121.576, "center_lat": 24.986187},
        {"action": "hover", "description": "保持盘旋等待指示"}
      ]
    }
  ]
}
```
