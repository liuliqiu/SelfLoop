# Garmin 跑步 FIT 动态与周计划卡片回写

本文档定义 `task-center health runs`：拉取 Garmin 活动列表、下载原始 FIT、解析高阶跑步动态、按次/按周落盘，并把机器生成的摘要写回周计划卡片。它复用 [20-garmin-health.md](20-garmin-health.md) 的 token 和 `health.data_dir`，不新增数据库表。

状态：✅ 已实现（2026-12 独立 CLI；本轮只做 `--dry-run` 卡片验证）。

## 1. 范围

- 拉取指定日期区间的活动列表，筛选跑步类活动（`activityType.typeKey` 为 `running` 或以 `running`/`_running` 结尾，含 trail/track/treadmill）。
- 下载 `/download-service/files/activity/{activityId}` 的 FIT zip，解出 `.fit`，用 `garmin-fit-sdk` 解析。
- 归一化每次跑步的概要、跑步动态和按公里分段；缺失字段写 `null` 并进入 `missing`。
- 写入 `<health.data_dir>/runs/YYYY-MM-DD-<activityId>.json`。
- 把本周跑步动态合并进 `<health.data_dir>/weekly/<ISO周>.json` 的 `runs` 字段，保留既有健康字段。
- 按天查找/新建 `life/运动` 卡片，只替换 `<!-- garmin:run --> … <!-- /garmin:run -->` 包裹的机器内容。
- 本轮不部署站点、不真实写入线上周计划；只在本机用 `--dry-run` 验证卡片内容。

不实现：自动登录/续期、增量游标、图表、数据库表、跑步课程/轨迹地图、分段按 GPS 距离拟合。

## 2. 命令行

```bash
# 拉最近 3 周真实跑步；只打印卡片内容，不写周计划数据库
uv run task-center health runs --cn --from 2026-11-23 --to 2026-12-13 --dry-run

# 落盘 run JSON + weekly runs，但不碰周计划卡片
uv run task-center health runs --cn --from 2026-11-23 --to 2026-12-13 --no-cards

# 离线 fixture（不读 token、不发网络请求）
uv run task-center health runs --fixture tests/unit/fixtures/garmin_runs \
  --from 2026-12-07 --to 2026-12-08 --dry-run

# 指定输出目录（默认取配置 health.data_dir，通常是 var/health）
uv run task-center health runs --from 2026-11-30 --to 2026-12-06 --out var/health
```

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `--from YYYY-MM-DD` | 今天往前 6 天 | 起始日期，含当天 |
| `--to YYYY-MM-DD` | 今天 | 结束日期，含当天；必须不早于 `--from` |
| `--out DIR` | 配置 `health.data_dir` | 输出根目录 |
| `--dry-run` | 关闭 | 只打印会写入的卡片内容，不写周计划数据库；run JSON/weekly 仍会落盘 |
| `--no-cards` | 关闭 | 完全不查找、更新或新建周计划卡片 |
| `--cn` | 关闭 | 使用中国区域名（`garmin.cn`） |
| `--fixture DIR` | 无 | 读取本地活动列表与 FIT 样例；不读取 token、不发网络请求 |

日期按运行机器本地日历计算。非法日期或倒置区间返回非零退出码。

## 3. 数据源与 token

- token 默认读取 `~/.config/garmin/token`，或环境变量 `TASK_CENTER_GARMIN_TOKEN`；内容与 [20](20-garmin-health.md) 相同。
- 活动列表：`GET /activitylist-service/activities/search/activities?startDate=YYYY-MM-DD&endDate=YYYY-MM-DD&start=<offset>&limit=<n>`，每页最多 100 条，按返回数量判断是否继续翻页。
- FIT 下载：`GET /download-service/files/activity/{activityId}`，返回 zip；解压出第一个 `.fit` 后解析。
- 只保留 `activityType.typeKey` 为 `running` 或以 `running`/`_running` 结尾的活动（含 `trail_running`、`treadmill_running`）；其他类型跳过。
- 活动日期优先取列表的 `startTimeLocal`，因此卡片按运动发生地本地日期匹配；FIT 的 `session.start_time` 只用于 UTC 与分段。

## 4. 归一化

### 4.1 单次跑步 `<out>/runs/YYYY-MM-DD-<activityId>.json`

```json
{
  "activity_id": "672054511",
  "date": "2026-12-13",
  "activity_type": "running",
  "name": "东莞市 跑步",
  "start_time": "2026-12-13T16:19:02",
  "start_time_utc": "2026-12-13T08:19:02Z",
  "summary": {
    "distance_km": 10.02,
    "duration_seconds": 3809,
    "duration_text": "1:03:29",
    "avg_pace_seconds_per_km": 380,
    "avg_pace": "6'20\"",
    "avg_heart_rate": 170,
    "max_heart_rate": 187,
    "avg_cadence_spm": 185,
    "calories": 704,
    "elevation_gain_m": 99,
    "start_time": "2026-12-13T16:19:02"
  },
  "dynamics": {
    "gct_balance_percent": 50.56,
    "gct_balance_left_percent": 50.56,
    "gct_balance_right_percent": 49.44,
    "gct_time_ms": 257.6,
    "vertical_oscillation_mm": 68.3,
    "vertical_ratio_percent": 7.81,
    "step_length_mm": 858.2
  },
  "splits": [
    {
      "index": 1,
      "distance_km": 1.0,
      "duration_seconds": 377,
      "pace_seconds_per_km": 378,
      "pace": "6'18\"",
      "avg_heart_rate": 150,
      "avg_cadence_spm": 182,
      "gct_balance_percent": 50.44,
      "gct_time_ms": 261.0,
      "vertical_oscillation_mm": 68.7,
      "missing": []
    }
  ],
  "splits_basis": "km",
  "missing": []
}
```

规则：

- 概要优先取 FIT `session`：`total_distance`、`total_timer_time`、`avg_heart_rate`、`max_heart_rate`、`total_calories`、`total_ascent`；只有 FIT 缺字段时才回退活动列表的 `distance`、`duration`、`averageHR`、`maxHR`、`calories`、`elevationGain`。
- 配速 = 用时 / 距离；输出秒/公里和 `M'SS"` 文本。
- 步频统一为每分钟步数（spm）。FIT 的 `avg_cadence`/`cadence` 常为单脚值，`<= 120` 时乘 2；活动列表的 `averageRunningCadenceInStepsPerMinute` 已是 spm，直接取整。
- `gct_balance_percent` 是 FIT `avg_stance_time_balance` 的原始值；FIT 语义为左脚触地时间占比，因此 `gct_balance_left_percent` 等于它，`gct_balance_right_percent = 100 - left`。不把 50/50 当作缺失。
- 垂直振幅、垂直比率、触地时间、步幅直接取自 `session` 的 `avg_vertical_oscillation`、`avg_vertical_ratio`、`avg_stance_time`、`avg_step_length`。
- 缺失/空值一律 `null`，并进入根 `missing`；`missing` 使用本文件字段名（例如 `avg_heart_rate`、`gct_time_ms`），不写 `0` 顶替，不猜测。
- `start_time` 是活动列表的本地墙钟时间；`start_time_utc` 是 FIT 会话开始时间（带 `Z`）。

### 4.2 分段

- 默认按 FIT `record` 的累计 `distance` 每 1000 米切一段，时间为该段首条记录到下一段首条记录（最后一段到末条记录）。
- 每段输出距离、用时、配速、平均心率、步频、触地平衡、触地时间、垂直振幅；段内缺失字段写 `null` 并进入该段 `missing`。
- 没有带距离的 `record` 时回退到 FIT `lap`，`splits_basis` 写 `lap`；否则写 `km`。
- 最后不足 1 公里的一段按实际距离输出，不补足。

### 4.3 周聚合 `weekly/<ISO周>.json` 的 `runs`

每次运行把本次跑步按本地日期归入 ISO 周，合并到既有周文件；已有 `sleep`/`body_battery`/`training_status`/`hrv` 字段保持不变。

```json
{
  "runs": {
    "count": 4,
    "total_distance_km": 35.8,
    "average_weighting": "distance",
    "avg_gct_balance_percent": 50.4,
    "avg_gct_balance_left_percent": 50.4,
    "avg_gct_balance_right_percent": 49.6,
    "avg_gct_balance_deviation_percent": 0.8,
    "avg_gct_time_ms": 260.2,
    "avg_vertical_oscillation_mm": 69.1,
    "avg_vertical_ratio_percent": 8.2,
    "avg_step_length_mm": 812.0,
    "gct_time_trend": "down",
    "gct_time_trend_per_run_ms": -1.2,
    "vertical_oscillation_trend": "flat",
    "vertical_oscillation_trend_per_run_mm": 0.0,
    "gct_balance_deviation_trend": "down",
    "gct_balance_deviation_trend_per_run_percent": -0.1,
    "activities": [
      {"date": "2026-12-08", "activity_id": "672054511", "distance_km": 10.02}
    ]
  }
}
```

- `avg_*` 只对有值的跑步求平均；当周每次跑步都有正距离时按距离加权（`average_weighting = "distance"`），否则按次数等权（`average_weighting = "count"`）；没有值时为 `null`。
- `avg_gct_balance_deviation_percent` 为每次跑步 `|left - right|` 的加权平均值，越小越均衡。
- 趋势按跑步开始时间排序后对有效值做线性斜率（首尾差 / 间隔数）：向上为 `up`、向下为 `down`、阈值内为 `flat`、少于两次为 `null`。`*_trend_per_run_*` 保留斜率数值；趋势不按距离加权。
- 走低对跑步动态通常意味着改善（触地时间、垂直振幅、左右偏差下降）；字段只描述方向，不替用户判断好坏。
- 周文件不存在时创建只含 `week` 和 `runs` 的对象；周总结的健康行仍按 [20](20-garmin-health.md) 的缺失规则显示「未记录」。
- 周总结「本周数据」在健康行之后读取本文件的 `runs` 聚合，生成两行跑步动态；没有跑步或没有动态时只写 `- 跑步动态: 未记录`。生成/核验/父总结剥离规则见 [18](18-v0.4.0-weekly-planner.md) §7.1。

## 5. 周计划卡片回写

### 5.1 查找与新建

- 只处理 `tag = life/运动` 的卡片。
- 当天有跑步时，先找该天正文像跑步的卡片：正文含 `跑步`、`慢跑`、`公里` 或 `km`（不区分大小写）。
- 有多张时优先已含 `<!-- garmin:run -->` 的卡片，否则取最早创建的一张；不批量改其他卡片。
- 找不到时新建一张：日期为跑步本地日期，`tag = life/运动`，不设置开始/结束时间，正文只含机器块。
- 一天多次跑步合并进同一张卡片、同一个机器块；每条跑步两行，多跑时第一行加 `HH:MM` 前缀区分。

### 5.2 机器块

机器生成内容必须包在不可见注释中：

```markdown
<!-- garmin:run -->
跑步 6.17 km · 配速 5'42" · 心率 152
触地平衡 50.8%（左 49.9 / 右 50.1）· 触地时间 260ms · 垂直振幅 69.7mm · 步幅 789mm · 步频 178
<!-- /garmin:run -->
```

- 重跑时整段替换第一个开始标记到最后一个结束标记之间的内容；标记外的文字一字不动。
- 周总结正文渲染卡片时，只删除整行等于 `<!-- garmin:run -->` / `<!-- /garmin:run -->` 的两行标记，保留中间跑步数据行；卡片存库内容不变，其他 HTML 注释和主人写的注释不动。已生成的总结可用 `task-center health clean-markers <周> [--dry-run]` 清理。
- 周总结的跑步里程/次数只读机器块：卡片含机器块时，标记外的主人手写距离/次数不参与周汇总，避免重复累加；没有机器块时才按手写文字解析。核验会先移除机器块，避免把单次 `跑步 13.14 km` 当作周总计。
- 没有标记时把机器块追加到正文末尾；已有正文与机器块之间空一行。
- 缺失字段不编造：概要只拼有值的部分；跑步动态全缺时第二行写 `跑步动态未记录`。
- 触地平衡显示一位小数；触地时间取整毫秒；垂直振幅一位小数；步幅取整毫米；步频取整。
- `--dry-run` 只打印 `[dry-run] 更新/新建卡片` 和目标正文，不调用周计划写服务。

### 5.3 清理已有总结中的机器块标记

```bash
# 只打印会删除多少行标记，不写库
uv run task-center health clean-markers 2026-W50 --dry-run

# 删除已生成周总结正文里的标记行，其余内容一字不改
uv run task-center health clean-markers 2026-W50
```

- 只删除整行（忽略首尾空白）等于 `<!-- garmin:run -->` 或 `<!-- /garmin:run -->` 的行；不删除机器块中间的跑步数据行。
- 其他 HTML 注释、主人手写注释、空行和正文顺序保持不变。
- `--dry-run` 输出“将删除 N 行”；没有标记时连续执行是幂等的，输出“没有标记，未修改”。
- 使用与总结编辑页相同的 `update_summary` 服务写库，只更新正文和 `edited_at/updated_at`。
- 新生成的周总结不需要手动清理：`build_weekly_content` 渲染卡片时已经去掉这两行标记。

## 6. 实现与依赖

- 代码：`src/task_center/services/health_runs.py`（活动、FIT、归一化、周聚合、卡片模板）；`src/task_center/cli/main.py`（`health runs`）。
- 依赖：`garmin-fit-sdk>=21.223.0`（官方 Garmin FIT SDK 的 Python 包，含类型 stub）；继续使用 `garth 0.5.x`。
- 不新增数据库表；卡片写入复用 `planner.create_entry` / `planner.update_entry`。
- 输出目录：`runs/` 与 `runs/index.json`；周聚合复用 `weekly/`。

## 7. 测试要点

- 活动列表分页、日期过滤、只保留 `running*`。
- FIT zip/裸 FIT 解析、session 概要、动态字段、步频换算。
- 缺失字段写 `null` 并进 `missing`，不用 0 顶替。
- 按公里分段、最后不足 1 公里、无 `record` 时回退 lap。
- 周聚合平均值（距离加权/次数回退）、左右偏差、趋势方向、合并时保留健康字段。
- 周总结「本周数据」跑步动态两行、无跑步/无动态写「未记录」、父总结剥离、核验不误报。
- 卡片有机器块时跑步里程/次数只读机器块，忽略标记外手写数字；一天多跑按机器块行数计数；工作/力量/工作项解析不受影响。
- 周总结渲染只删机器块标记行、保留数据行和其他注释；`health clean-markers --dry-run` 行数、实际清理幂等、卡片存库内容不变。
- 卡片机器块追加/替换、标记外文字保留、一天两次跑步、缺失动态降级。
- `--dry-run` 不写周计划数据库；`--no-cards` 完全不碰卡片。
- fixture 模式不读 token、不发网络请求。

## 8. 已知限制

- FIT 下载和解析按活动串行，最近三周约十余条通常可接受；大量历史回填会明显变慢，且受 Garmin 限流影响。
- 距离加权是 2026-12 加入的行为：此前已生成的 `weekly/<周>.json` 里的 `avg_*` 是简单平均；部署本版后需对相应区间重跑 `task-center health runs` 才会刷新为距离加权值。周总结只读取现有 `runs` 聚合，不会自行重算。
- 跑步动态只在支持该功能的表/表带上记录；没有动态的跑步（常见于旧表、部分跑步机模式）字段为 `null`，这是数据源限制，不是解析失败。
- 跑步机没有 GPS，但 FIT 通常仍有累计距离与步频；没有距离记录时只能回退 lap 或给不出分段。
- 分段按累计距离切公里，不按 GPS 轨迹重采样；GPS 漂移或暂停会让分段与手表自动圈略有差异。
- 活动日期按 `startTimeLocal` 本地日期匹配卡片；跨时区旅行时以手表本地日期为准。
- 只处理跑步类活动；骑行、步行、力量训练不解析。
- 不自动重试 429/网络错误；失败的 activity 会记入 `runs/index.json` 的 `errors`，下次重跑会覆盖同一天的 run JSON。
- 本轮只做卡片 `--dry-run` 验证，未在站点真实写入；部署后由主人另行执行不带 `--dry-run` 的命令。
