---
name: data-query
description: 【唯一查库入口】负责：只读 SQL 查询无人机资源库、状态库、地点库及候选机预算筛选（prepare_candidates），可与 spatial-compute / trajectory-generation / mission-orchestration 等自由组合完成非规划类查询分析。不负责：空间偏移计算、航迹规划与完整任务规划（完整飞行任务已由 mission-planning 的 plan_mission.py 内部查库，无需另读本技能）。
---

# 数据查询（唯一数据库权威源）

## SOP 路由
- 查机况/电量/载荷/起飞点/地点/常见静态性能 → 直接按本页 SQL 查询。
- 查型号/悬停/垂直速度/抗风温湿度/探测距离等扩展字段 → 仅此时读 [table-schema.md](references/table-schema.md)。
- 排查候选筛选规则、预算折减或转换预筛细节 → 仅此时读 [candidates.md](references/candidates.md)。

## 1. 三张只读表与脚本映射

| 查询对象 | 脚本路径（接 `run.py` 后） | 表名 | 常用字段 |
|---|---|---|---|
| 静态资源 | `skills/data-query/scripts/query_uav_resource.py` | `uav_resource` | `uav_id,alias,max_endurance(min),max_range(m),max_flight_radius(m),cruise_speed,max_speed(m/s),max_altitude(m),return_reserve(%)` |
| 机况状态 | `skills/data-query/scripts/query_uav_status.py` | `uav_status` | `uav_id,mission_status(空闲/执行中/离线/状态未知),longitude,latitude,altitude,battery_level(%),health_score,payload_status,flight_remain(m),fov(deg)` |
| 地点库 | `skills/data-query/scripts/query_location.py` | `geo_library` | `region_name,alias(;分隔),longitude,latitude,altitude,region_shape,region_length_m,region_width_m,region_area_m2,region_center_longitude,region_center_latitude` |

### 标准 SQL 模板（互不依赖查询同轮并行）
```bash
# 地点：多地点优先合并为单条 SQL（WHERE region_name IN (...)）；按地名同时匹配正式名和别名；按坐标反查登记边界用小范围精确过滤（严禁拉全表 SELECT * FROM geo_library）
uav_runtime/.venv/bin/python uav_runtime/run.py skills/data-query/scripts/query_location.py \
  --sql "SELECT * FROM geo_library WHERE region_name = '教学楼' OR instr(';' || COALESCE(alias,'') || ';',';教学楼;') > 0"
# 坐标反查登记区域（仅当用户只给坐标要求飞“该坐标边界/整区”却未给尺寸时；已给形状与尺寸则直接计算不查库）：
# --sql "SELECT * FROM geo_library WHERE abs(longitude - 121.619) < 0.002 AND abs(latitude - 24.994438) < 0.002"

# 状态/资源：数字机号归一化 UAV-XXX（73/73号机/UAV-73 → UAV-073），多机用 IN (...)
uav_runtime/.venv/bin/python uav_runtime/run.py skills/data-query/scripts/query_uav_status.py \
  --sql "SELECT uav_id,mission_status,longitude,latitude,battery_level,health_score,payload_status,flight_remain,fov FROM uav_status WHERE uav_id IN ('UAV-073','UAV-258')"
```

- `--sql` 仅允许单条 `SELECT` / `WITH … SELECT`（外层双引号、内层单引号），每个脚本只能查自己的表。`uav_status` **没有 `alias` 和 `max_flight_radius`**；`uav_resource` **没有 `payload`**，查红外/高清/激光雷达等载荷统一用 `uav_status.payload_status LIKE '%红外%'`（兼顾 `高清+红外` 组合载荷）。
- 禁止 `PRAGMA`/`sqlite_master` 枚举，禁止写入，禁止用宽泛 `LIKE`+`LIMIT` 决定地点或拿 `LIMIT` 样本冒充全机队。
- 地点多命中先结合地域/上下文收窄，仍有多个才列出询问；简称未命中再结合地域定向查；“默认位置”查 `alias LIKE '%默认位置%'`。
- **同机多条件与硬冲突先查交集**：同一架机需同时满足多段筛选条件（如“续航最长”叠加“电量充足的小型机”，或“VTOL机型”叠加“轻型机”，或显式抗风/升限/高空探测要求）时，必须先查库核验是否存在同时满足的交集机型；**一旦核验交集为空、明确存在物理性能硬冲突（如升限/抗风自相矛盾、系列最高升限低于所需航高、高空侦察/巡逻航高超出 `max_sensor_range_m` 有效探测上限）或周边 `prepare_candidates(reachable_lb=true)` 无满足条件的候选机，立即按模板 B 直接拦截反问、严禁换机生成备选或输出动作 JSON**（仅当任务参数物理合法且仅某点名机号非空闲/低电/超半径时，才可查 1 次周边合法替代机），严禁反复翻全表、争论字段定义或逐架换机号写 JSON 试跑。
- **按性能极值选机先筛周边**：遇到“抗风最高 / 续航最长 / 电量最高 / 升限最高 / 巡航速度最高 / 轻型机 / VTOL”等未点名选机时，**优先用 `prepare_candidates(center_lon, center_lat, uav_model/uav_series, sort_by, top_k)` 一次筛出周边可达的 Top-K 机号**（“轻型机”传 `uav_series:"轻型"`，“垂直起降机型/VTOL”传 `uav_model:"VTOL"`，因全库 `takeoff_mode` 均为 `vtol` 无区分度）；仅需抗风/角速度/下沉速度等扩展字段排序时，先用 `prepare_candidates(center_lon, center_lat)` 筛出周边 `reachable_lb=true` 的入围机号，再只对这批机号用 `WHERE uav_id IN (...)` 查 `uav_resource` 排序。**严禁不加目标坐标全库盲挑性能极值机（会导致挑出几百公里外不可达机）。**

## 2. 合格候选机与预算筛选（`prepare_candidates.py`）
```bash
# 点名机筛选；查全量周边替代机时去掉 uav_ids 并传作业中心 center_lon/center_lat
uav_runtime/.venv/bin/python uav_runtime/run.py skills/data-query/scripts/prepare_candidates.py \
  --input '{"uav_ids":["UAV-001","UAV-003"]}'
```
- 可选字段：`uav_ids`、`exclude_uavs`、`payload`（字符串数组，全部同时满足，如 `["红外"]`）、`uav_model`（如 `"VTOL"`/`"MR"`）、`takeoff_mode`（如 `"vtol"`）、`uav_series`（如 `"轻型"`/`"小型"`）、`sort_by`（`"dist_m"|"battery_level"|"max_endurance"|"max_altitude"|"cruise_speed"|"range_budget"`）、`top_k`（`1..64`）、`flight_alt`（未指定时省略，默认 `min(50 m, max_altitude)`）、`center_lon`/`center_lat`（成对，未点名时做附近与坐标转换预筛）、`job_radius_m`。
- 预筛自动核对：空闲、电量 >30%、健康度 >60、剩余航程有效、载荷/机型/升限满足；预算由工具扣除返航预留（至少 20%），不手工二次折减。点名机不满足返回 `CANDIDATE_EXCLUDED`（附 `available_candidates` 与 `max_recorded_altitude`）。
- **直接复用 `summary.candidates_top`（禁止拆读 `candidates-*.json`）**：返回摘要已按可达性与排序规则给出精简信息（含 `uav_id`/`uav_model`/`uav_series`/`takeoff_mode`/`payload`/`max_endurance_min`/`max_altitude_m`/`cruise_speed_mps`/`max_wind_speed_mps`/`load_range_m`/`max_sensor_range_m`/`battery_pct`/`dist_m`/`max_flight_radius_m`/`range_budget_m`/`time_budget_s`/`reachable_lb`）；给出周边替代机或选出 Top-K 机时**仅选用 `reachable_lb=true` 的机号**，严禁 `read_file` 或 `python -c` 解析候选大产物。

## 3. 字段语义与异常
- **语义铁律**：状态库坐标是**登记起飞点**（不是飞行实时位置）；电量/健康/剩余航程是快照记录（每次重查不复用旧对话）；`max_speed` 是上限而非默认巡航速度；地点入口坐标 ≠ 登记区域中心；载荷名称 ≠ 探测距离 ≠ 实际识别能力。
- **异常处理**：`NOT_FOUND` 核对全名/别名/地域补查 1 次，仍无再问；`INVALID_ARGUMENT` 对照本页字段修正重试 1 次；`truncated=true` 收窄或分页；`DATABASE_ERROR`/`ERROR` 停止依赖步骤。
