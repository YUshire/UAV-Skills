---
name: trajectory-generation
description: 【航迹预览】负责：不派机执行前提下的 A→B 距离/航线查询（query-path）或区域路径只读预览（query-area），可与 data-query / spatial-compute 等自由组合。不负责：凡指派或选定无人机执行飞行/巡逻/搜索的完整任务（即使直接给经纬度坐标也必须走 mission-planning，严禁落入本页只做预览）。
---

# 航迹入口

| 当前需要 | 只读对应页 |
|---|---|
| 两点距离/航线、单项区域路径，或纯飞行/周期单趟只读预览 | [offline-preview.md](references/offline-preview.md) |
| 手动单独调用 `planning_routes.py`（`costs`/`build`，非 `--pipeline`） | [planning-routes.md](references/planning-routes.md) |

所有坐标为 WGS84，距离/高度为米；本地结果为离线合成几何（未检查现场障碍），不可冒充避障航迹或直接下发。
