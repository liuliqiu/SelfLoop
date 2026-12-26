# Garmin 健康数据取数脚本

本文档定义 `scripts/health/` 下的 Garmin 健康数据工具：负责登录、抓取、归一化、按天/按周落盘，并把周聚合接入周总结与历史追加。它不新增数据库表、不接 `/visuals` 出图。

状态：✅ 已实现（v0.4.1 之后的独立脚本；周总结接入与每周定时为 2026-12 追加）。

## 1. 范围

- 按自然日抓取四类数据：睡眠、身体电量、训练状态、HRV。
- 输出按天 JSON、按 ISO 周的聚合 JSON，以及一个 `index.json` 汇总。
- 生成周总结时自动把周健康数据追加到 `## 本周数据`。
- 新增 `task-center health append`，把 `## 本周健康（Garmin）` 追加到历史周总结；支持 `--dry-run`、幂等跳过和 `--update` 整节替换。
- 新增每周一 06:00（Asia/Shanghai）抓取最近完整 ISO 周的脚本与 Task Center 任务注册命令。
- 支持交互登录一次并保存 token；后续只读 token。
- 支持 `--fixture` 使用本地样例响应离线运行，方便无凭据时验证和测试。
- 不实现：账号密码落盘、自动续期守护、数据库表、图表、日志自动轮转。

## 2. 命令行

```bash
# 首次登录（交互输入邮箱、密码和 MFA），保存 token 后继续抓取最近 7 天
uv run python scripts/health/fetch_garmin.py --login

# 只读 token，抓取指定区间（含首尾）
uv run python scripts/health/fetch_garmin.py --from 2026-12-07 --to 2026-12-13

# 只抓某个 ISO 周（内部换算成周一到周日），并输出周聚合
uv run python scripts/health/fetch_garmin.py --week 2026-W50

# 指定输出目录并保存原始响应
uv run python scripts/health/fetch_garmin.py --from 2026-12-07 --to 2026-12-13 \
  --out var/health --save-raw

# 离线验证：使用本地 fixture，不读取 token、不发起网络请求
uv run python scripts/health/fetch_garmin.py \
  --fixture tests/unit/fixtures/garmin_health --from 2026-12-07 --to 2026-12-08

# 历史周总结追加健康小节；先 dry-run，确认后再去掉 --dry-run
uv run task-center health append 2026-W49 --dry-run

# 注册每周一 06:00（Asia/Shanghai）抓取最近完整 ISO 周的任务（幂等）
uv run task-center health register-fetch-task

# 手动执行上一周抓取（定时任务内部也调用这个脚本）
uv run python scripts/health/fetch_prev_week.py --out var/health
```

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `--from YYYY-MM-DD` | 今天往前 6 天 | 起始日期，含当天 |
| `--to YYYY-MM-DD` | 今天 | 结束日期，含当天；必须不早于 `--from` |
| `--week YYYY-Www` | 无 | 只抓该 ISO 周并输出周聚合；不能与 `--from`/`--to` 同时使用 |
| `--out DIR` | `var/health` | 输出根目录 |
| `--login` | 关闭 | 交互登录并保存 token；登录后仍会继续抓取 |
| `--fixture DIR` | 无 | 从本地样例响应读取；不读取 token、不发网络请求 |
| `--save-raw` | 关闭 | 额外把原始响应写入 `<out>/raw/` |
| `--cn` | 关闭 | 使用 Garmin 中国区域名（`garmin.cn` / `connectapi.garmin.cn`）；登录时用于选择区域，读取 token 时显式 `--cn` 会覆盖 token 内记录的区域 |

日期按运行机器的本地日历计算。`--from`/`--to` 使用 `datetime.date.fromisoformat` 校验，`--week` 使用 ISO 周（周一到周日）；非法日期、非法周或倒置区间返回非零退出码。

周总结读取的健康目录由配置 `[health].data_dir` 或环境变量 `TASK_CENTER_HEALTH_DIR` 控制，默认 `var/health`；`fetch_garmin.py --out` 必须指向同一个目录，周总结才会看到 `weekly/<ISO周>.json`。

## 3. 认证与 token

### 3.1 交互登录

`--login` 使用 `garth 0.5.x`：

1. 终端读取邮箱与密码（密码用 `getpass`，不进入 argv 和 shell 历史）。
2. 需要 MFA 时由 `garth` 提示输入验证码。
3. `client.dumps()` 得到 token 字符串，写入 token 文件并设为 `0600`。
4. 父目录按需创建，权限 `0700`。

token 文件默认路径：

```text
~/.config/garmin/token
```

内容就是 `garth` 的 base64 token 字符串，与 `running_page` 的 `GARMIN_SECRET_STRING` 用法一致。文件里不写邮箱、密码或验证码。

### 3.2 环境变量覆盖

设置 `TASK_CENTER_GARMIN_TOKEN` 时优先使用该值，不读取 token 文件：

```bash
export TASK_CENTER_GARMIN_TOKEN="$(cat ~/.config/garmin/token)"
```

该值与 `running_page` 的 `garmin_sync_cn_global.py` 接收的 secret string 相同，可直接复用。环境变量只在进程内读取，不落盘、不打印。

### 3.3 安全约束

- 仓库不包含任何 token、账号、密码、验证码或个人健康数据。
- `.gitignore` 忽略 `.config/garmin/` 和常见本地 token 文件名，默认 token 路径在仓库外。
- 脚本日志只输出路径、日期、类别和错误摘要，不输出 token、请求头或 cookie。
- 真实登录只在主人本机手动执行；测试和 CI 只使用 `--fixture` 或 mock。

## 4. 端点

所有请求通过 `garth` 的已认证客户端发出，基地址由 `garth` 决定。`--cn` 时先配置 `garmin.cn`。

| 类别 | 方法与端点 | 说明 |
| --- | --- | --- |
| displayName | `GET /userprofile-service/socialProfile` | 取 `displayName`；失败时回退 token/客户端中的用户名 |
| 睡眠 | `GET /wellness-service/wellness/dailySleepData/{displayName}?date=YYYY-MM-DD&nonSleepBufferMinutes=60` | 每个自然日一次 |
| 身体电量 | `GET /wellness-service/wellness/bodyBattery/reports/daily?startDate=YYYY-MM-DD&endDate=YYYY-MM-DD` | 按 `BODY_BATTERY_WINDOW_DAYS = 7` 天窗口切片请求，再按返回日期分摊到每天 |
| 训练状态 | `GET /metrics-service/metrics/trainingstatus/aggregated/YYYY-MM-DD` | 每个自然日一次 |
| HRV | `GET /hrv-service/hrv/YYYY-MM-DD` | 每个自然日一次；不支持 HRV 的账号可能返回 JSON `null` |

`{displayName}` 必须做 URL 编码。

### 4.1 每类单独容错

四类请求互不影响：

- 先解析 displayName；失败只影响依赖它的睡眠，身体电量、训练状态、HRV 继续。
- 每个类别捕获网络错误、HTTP 非 2xx、JSON 解析错误和响应结构异常，记入当天的 `errors` 与 `index.json` 的 `failed`。
- 单类失败时该天对应字段为 `null`，其他类别正常写盘。
- 身体电量按 7 天窗口请求；某个窗口失败只影响该窗口覆盖的天，错误写入这些天的 `errors.body_battery`，其他窗口和其他类别继续。
- 某一类失败不阻止脚本继续处理其他日期；只要有任何一类取到数据，退出码为 `0`，失败在 `index.json` 中标出。
- 无任何有效数据（token 失效、全部请求失败或全部响应为空）时返回非零。

### 4.2 `missing`：接口成功但没有数据

`missing` 用来区分「请求失败」和「请求成功但数值为空」：

- `sleep_score`：睡眠接口成功、睡眠时长等有值，但 `dailySleepDTO.sleepScores` 为 `null`。
- 类别名（`sleep` / `body_battery` / `training_status` / `hrv`）：该类别接口成功，但所有核心数值都为 `null`。例如 `/hrv-service/hrv/{date}` 返回 JSON `null` 时，`hrv` 写 `null`，`missing` 加 `hrv`。
- 请求失败只进 `errors` / `failed`，不进 `missing`。
- `fetched` 只列出「请求成功且有至少一个核心数值」的类别；只有 `missing` 的类别不算抓到了数据。

`index.json` 中每天同时写 `missing`。如果一天四类核心数值全部为 `null`：

- `ok` 写 `false`；
- `reason` 写 `"接口有响应但数值为空"`（有响应但无数据）；
- 如果所有类别都请求失败，`reason` 写 `"所有类别请求失败"`；
- 部分类别失败但有其他数据时，`reason` 写 `"部分类别失败"`。

## 5. 归一化结构

### 5.1 每天文件 `<out>/daily/YYYY-MM-DD.json`

```json
{
  "date": "2026-12-13",
  "fetched_at": "2026-12-13T13:41:48Z",
  "sleep": {
    "total_minutes": 452,
    "score": null,
    "deep_minutes": 70,
    "light_minutes": 250,
    "rem_minutes": 110,
    "awake_minutes": 22,
    "start": "2026-12-12T23:18:00",
    "end": "2026-12-13T07:20:00",
    "start_utc": "2026-12-12T15:18:00Z",
    "end_utc": "2026-12-12T23:20:00Z"
  },
  "body_battery": {
    "max": 80,
    "min": 20,
    "charged": 60,
    "drained": 70
  },
  "training_status": {
    "weekly_load": 480,
    "load_tunnel_min": 280,
    "load_tunnel_max": 640,
    "load_level_trend": 3,
    "fitness_trend": 1,
    "training_status_code": 2,
    "feedback_phrase": null,
    "load_band": "in_range",
    "vo2_max": 45.0,
    "fitness_age": 30
  },
  "hrv": null,
  "missing": ["sleep_score", "hrv"],
  "errors": {}
}
```

规则：

- 缺失、空值或类型不符一律写 `null`，不用 `0` 顶替，不猜测。
- 时间字段：`start`/`end` 为 Garmin 返回的**本地墙钟时间**，格式 `YYYY-MM-DDTHH:MM:SS`，不带时区；`start_utc`/`end_utc` 为对应的 GMT 时间，带 `Z`。本地字段缺失时 `start`/`end` 为 `null`，UTC 字段仍尽量保留。
- `sleep.total_minutes` 来自 `dailySleepDTO.sleepTimeSeconds`；深/浅/REM/清醒分钟来自对应 `*SleepSeconds`；睡眠分取自 `sleepScores.overall.value`，没有就 `null`。
- `body_battery` 的 `max`/`min` 优先使用响应里的最高/最低字段，没有时从 `bodyBatteryValuesArray` 的有效档位推导；`charged`/`drained` 直接取同名字段。身体电量请求按 `BODY_BATTERY_WINDOW_DAYS = 7` 天切片，Garmin 对 35 天区间会返回 HTTP 400。
- `deep_minutes`：如果 `dailySleepDTO.deepSleepSeconds` 键存在且值为 `0`，写 `0`；字段缺失或值为 `null` 时写 `null`。判断依据是键存在性和原始值，不把 `0` 当作缺失。
- 训练状态从 `mostRecentTrainingStatus.latestTrainingStatusData` 选择设备：
  - 优先 `primaryTrainingDevice` 为 `true` 的第一个；
  - 没有主设备时取 `deviceId` 最大的那个；
  - `weekly_load` 取 `weeklyTrainingLoad`；`load_tunnel_min`/`load_tunnel_max` 取 `loadTunnelMin`/`loadTunnelMax`；
  - `training_status_code` 保留原始 `trainingStatus` 数字，不做不可靠的文案映射；
  - `feedback_phrase` 保留原始 `trainingStatusFeedbackPhrase`，可能为 `null`；
  - `load_band` 用 `weekly_load` 与 tunnel 比较：`below`（低于下限）、`in_range`（区间内）、`above`（高于上限）；缺任一值则 `null`；
  - `vo2_max` 优先取 `mostRecentVO2Max.generic.vo2MaxPreciseValue`，其次 `vo2MaxValue`；`fitness_age` 取 `mostRecentVO2Max.generic.fitnessAge`。
- `hrv` 取自 `hrvData.hrvSummary`（或同层字段）：`lastNightAvg`、`weeklyAvg`、`status`；整个响应为 `null` 时 `hrv` 写 `null` 并加入 `missing`。

### 5.2 汇总 `<out>/index.json`

```json
{
  "generated_at": "2026-12-13T13:41:48Z",
  "from": "2026-12-07",
  "to": "2026-12-13",
  "mode": "live",
  "dates": ["2026-12-07", "2026-12-08"],
  "days": [
    {
      "date": "2026-12-07",
      "ok": true,
      "fetched": ["sleep", "body_battery", "training_status"],
      "failed": {},
      "missing": ["sleep_score", "hrv"],
      "file": "daily/2026-12-07.json"
    },
    {
      "date": "2026-12-08",
      "ok": false,
      "fetched": ["sleep", "body_battery"],
      "failed": {"training_status": "HTTP 500"},
      "missing": ["sleep_score", "hrv"],
      "reason": "部分类别失败",
      "file": "daily/2026-12-08.json"
    }
  ],
  "weekly": ["weekly/2026-W50.json"],
  "totals": {
    "days": 2,
    "categories_ok": 5,
    "categories_failed": 1
  }
}
```

- `mode` 为 `live` 或 `fixture`。
- `fetched` 表示该类别请求成功且有核心数值；`failed` 是类别到错误信息的映射；`missing` 是成功但缺数据的字段/类别。
- `ok` 在没有任何类别请求失败、且至少一类有核心数值时为 `true`；单独缺 `sleep_score`/`hrv` 不会把它变成 `false`。任一类请求失败或四类全空时为 `false`。
- 四类核心数值全为 `null` 时 `ok` 为 `false`，`reason` 为 `"接口有响应但数值为空"`；全部请求失败时 `reason` 为 `"所有类别请求失败"`。
- `weekly` 列出本次写入的周聚合文件。
- 不记录 displayName、token、请求头或原始响应。

### 5.3 周聚合 `<out>/weekly/<YYYY-Www>.json`

每次运行都会按 ISO 周写聚合文件；区间跨多周时写多个文件。

```json
{
  "week": "2026-W50",
  "generated_at": "2026-12-13T13:41:48Z",
  "mode": "live",
  "from": "2026-12-07",
  "to": "2026-12-13",
  "covered_days": 7,
  "days_with_data": 7,
  "dates": ["2026-12-07", "...", "2026-12-13"],
  "missing": ["sleep_score", "hrv"],
  "sleep": {
    "avg_total_minutes": 452.0,
    "total_minutes": 3164,
    "avg_start": "23:10:00",
    "avg_end": "07:00:00",
    "avg_deep_minutes": 50.0,
    "avg_light_minutes": 250.0,
    "avg_rem_minutes": 110.0,
    "avg_score": null
  },
  "body_battery": {
    "avg_max": 80.0,
    "avg_min": 20.0,
    "week_min": 10,
    "charged_total": 420,
    "drained_total": 450
  },
  "training_status": {
    "weekly_load_total": 3300,
    "weekly_load_avg": 471.4,
    "load_tunnel_min": 280,
    "load_tunnel_max": 640,
    "vo2_max_latest": 45.0,
    "fitness_age_latest": 30
  },
  "hrv": {
    "avg_night": null
  }
}
```

聚合规则：

- 睡眠：`total_minutes` 为有值天数求和；`avg_*` 为有值天数平均；`avg_start`/`avg_end` 对有值的本地时间做 24 小时圆周平均，输出 `HH:MM:SS`。
- 体电量：`avg_max`/`avg_min` 为日均值；`week_min` 为周内每日最低值的最小值；`charged_total`/`drained_total` 为有值天数求和。
- 训练：`weekly_load_total`/`weekly_load_avg` 是每日 Garmin `weeklyTrainingLoad` 的求和/平均（Garmin 本身是滚动 7 天负荷，本文件不再二次折算）；负荷区间分别取本周最后一个有值的 tunnel 下限/上限；VO2max 与体能年龄取本周最后一个有值的日期。
- HRV：`avg_night` 为有值天数平均，没有则 `null`。
- `covered_days` 是本周实际覆盖的日期数；`days_with_data` 是至少有一类核心数值的日期数；`missing` 是本周所有日 `missing` 的并集。

### 5.4 原始响应（可选）

`--save-raw` 写入：

```text
<out>/raw/body_battery/YYYY-MM-DD_YYYY-MM-DD.json  # 每个 7 天窗口一个响应
<out>/raw/YYYY-MM-DD/sleep.json
<out>/raw/YYYY-MM-DD/training_status.json
<out>/raw/YYYY-MM-DD/hrv.json
```

原始响应含个人数据，默认关闭，且位于 `var/`（已忽略）或用户显式指定的目录。

### 5.5 周总结「本周数据」

生成周总结（以及重新生成周总结）时，会读取 `<health.data_dir>/weekly/<ISO周>.json`，在 `## 本周数据` 的现有字段之后追加固定键行：

```text
- 平均睡眠: 6h22（382 分钟）
- 睡眠分段: 深睡 24 分 / REM 101 分（周均）
- 体电量: 日均最高 71 / 日均最低 12，周内最低 7
- 训练负荷: 1801（合适区间 200-500）
- VO2max: 45.6（体能年龄 30）
- 健康数据缺失项: 睡眠分、HRV
- 跑步动态: 触地平衡 50.2%（左 50.2 / 右 49.8）· 触地时间 262 ms · 垂直振幅 63.9 mm
- 跑步步幅/垂直比率: 步幅 812 mm · 垂直比率 8.1%（周均）
```

规则：

- 周文件不存在：只写一行 `- 健康数据: 未记录`，不编造。
- 某个字段为 `null`：对应值写「未记录」；例如训练负荷缺失时写 `- 训练负荷: 未记录`。
- `missing` 映射：`sleep_score` → 睡眠分，`hrv` → HRV，`sleep`/`body_battery`/`training_status` → 睡眠/体电量/训练状态；没有缺失时写 `- 健康数据缺失项: 无`。
- 跑步动态两行读取同一周文件的 `runs` 聚合（见 [21](21-garmin-runs.md)）；周内没有跑步、周文件不存在或没有动态字段时只写 `- 跑步动态: 未记录`。`runs` 平均值在当周每次跑步都有距离时按距离加权，否则按次数等权。
- 平均值取整：睡眠分钟四舍五入；深睡/REM/体电量取整；VO2max 保留一位小数；体能年龄取整；触地时间/步幅取整，触地平衡/垂直振幅/垂直比率保留一位小数。
- 父总结规则不变：创建或 AI 追加父总结时，会先剥离 `## 本周健康（Garmin）` 小节和 `## 本周数据` 里的健康行、跑步动态行，不把健康/跑步数据复制到父总结。

### 5.6 历史周总结追加

```bash
# 只打印会追加或替换的 Markdown，不写库
uv run task-center health append 2026-W49 --dry-run

# 已存在健康小节时，用最新渲染整节替换
uv run task-center health append 2026-W49 --update --dry-run
uv run task-center health append 2026-W49 --update

# 部署后再执行真正的追加
uv run task-center health append 2026-W49
```

- 按 ISO 周查 `planner_summaries` 中周期完全匹配的周总结；找不到时返回错误。
- 默认已存在 `## 本周健康（Garmin）` 小节时幂等跳过，提示「已存在」。
- `--update` 时已存在小节会被**整节替换**：只替换 `## 本周健康（Garmin）` 到下一个二级标题之前，其余正文一字不改；不存在小节时等同于追加。
- 追加/替换使用站点现有 `planner_summaries.update_summary` 服务（与总结编辑页同一服务），不直接拼 SQL。
- `--dry-run` 只打印 `## 本周健康（Garmin）` 小节（已有小节时打印将替换成的内容），不修改数据库。
- 周健康文件不存在时追加 `- 未记录: 全部`，并写 `- 跑步动态: 未记录`。
- 小节格式固定：

```text
## 本周健康（Garmin）

- 平均睡眠: 6h22（382 分钟，深睡 24 分 / REM 101 分）
- 体电量: 日均最高 71 / 最低 12，周内最低 7
- 训练负荷: 1801（区间 200-500）
- VO2max: 45.6，体能年龄 30
- 未记录: 睡眠分、HRV
- 跑步动态: 触地平衡 49.9%（左 49.9 / 右 50.1）· 触地时间 263 ms · 垂直振幅 62.6 mm
- 跑步步幅/垂直比率: 步幅 792 mm · 垂直比率 7.8%（周均）
```

- 跑步动态两行来自同一周文件的 `runs` 聚合，规则与「本周数据」一致；没有跑步时只写 `- 跑步动态: 未记录`。
- 本轮只实现并用 `--dry-run --update` 验证，不在本地站点真实写入；部署后在服务器执行不带 `--dry-run` 的命令。

### 5.7 每周定时抓取

新增 `scripts/health/fetch_prev_week.py`：

- 按 `Asia/Shanghai` 计算截至运行时刻最近一个完整 ISO 周（周一到周日），调用 `fetch_garmin.py --cn --from <周一> --to <周日> --out <health.data_dir>`；定时任务为每周一 06:00（`0 6 * * 1`），`register-fetch-task` 会把已有任务的 executable/cwd/`--out` 同步到当前运行环境。
- 日志追加到 `<health.data_dir>/fetch-prev-week.log`，同时输出到 Task Center 运行日志。
- 可用 `--today YYYY-MM-DD` 覆盖「今天」做回填/调试；正常定时不传。

注册每周一 06:00 的 Task Center 任务：

```bash
cd /path/to/task_center
uv run task-center health register-fetch-task
```

命令会通过 Task Center 自己的服务幂等创建/复用：

- 脚本 `Garmin 上周健康取数`：当前虚拟环境 Python + `-m scripts.health.fetch_prev_week --out <health.data_dir>`，工作目录为项目根目录，超时 3600 秒。
- 任务 `Garmin 上周健康取数`：无参数。
- 定时：cron `0 6 * * 1`，启用，使用 Task Center 全局时区（应为 `Asia/Shanghai`）。

命令会打印脚本 ID、任务 ID、下次运行时间，以及执行记录入口。重复执行不会重复创建脚本/任务，只会复用并更新定时。

界面替代路径（`task-center serve --full`）：

1. `/scripts/import` 导入命令 `python -m scripts.health.fetch_prev_week --out var/health`（或使用注册命令自动创建）。
2. `/tasks/new` 保存为任务。
3. 任务详情页 `/tasks/<task_id>` 设置 cron `0 6 * * 1`、启用定时。

查执行记录：

- 页面：`/tasks/<task_id>` 的最近运行、`/runs` 列表、`/runs/<run_id>` 详情与 stdout/stderr。
- API：`GET /api/v1/runs?task_id=<task_id>`、`GET /api/v1/runs/<run_id>`、`GET /api/v1/runs/<run_id>/logs`。
- 文件日志：`<health.data_dir>/fetch-prev-week.log`。

部署前提：

- 在服务器上运行，`~/.config/garmin/token` 已放好中国区 token；本地不会替服务器登录。
- 服务器已安装项目虚拟环境和依赖，`task-center serve` 正在运行且 scheduler 已启用。
- `[health].data_dir`（或 `TASK_CENTER_HEALTH_DIR`）与 `fetch_garmin.py --out` 一致，且目录可写。
- Task Center 时区必须为 `Asia/Shanghai`；注册命令在时区不一致时会报错退出。
- 请在最终部署的虚拟环境里执行注册命令；脚本记录的是执行时的 `sys.executable`。虚拟环境路径变化后需要在页面重新导入/创建任务。
- 日志不会自动轮转，需要时手动清理 `<health.data_dir>/fetch-prev-week.log`。

## 6. Fixture 模式

`--fixture DIR` 从本地目录读取与真实响应相同的 JSON，不导入 token、不构造 HTTP 客户端、不访问网络。目录布局：

```text
<fixture>/
├── profile.json                 # 可选：{"displayName": "fixture-user"}
├── sleep/
│   └── YYYY-MM-DD.json          # dailySleepData 响应
├── body_battery.json            # 区间响应；也支持 body_battery/YYYY-MM-DD.json 单日响应
├── training_status/
│   └── YYYY-MM-DD.json          # aggregated 响应
└── hrv/
    └── YYYY-MM-DD.json          # hrv 响应；可用 JSON null 模拟不支持 HRV
```

- 缺少某个文件按该类别失败处理，错误写 `fixture file not found: ...`，其他类别继续。
- `profile.json` 仅用于提供 displayName；缺失时不影响归一化和输出。
- fixture 使用自造的脱敏样例，不提交真实个人 ID 或健康数据；训练 fixture 用两个假 `deviceId` 覆盖「主设备优先」和「最大设备兜底」。
- 睡眠 fixture 的 `dailySleepDTO.sleepScores` 为 `null`，HRV fixture 为 JSON `null`，与实测旧款 Forerunner / 中国区账号一致。

## 7. 依赖与目录

- 运行时依赖：`garth>=0.5,<0.6`（当前锁定 `0.5.21`，通过 `uv add 'garth>=0.5,<0.6'` 加入并写入 `uv.lock`）；`garth` 自带 `requests` HTTP 客户端。固定 0.5.x 是为了避开 0.8.x 引入的 logfire/OpenTelemetry 依赖及其 pytest 插件冲突，本脚本不加载遥测。
- 配置：`[health] data_dir = "var/health"`；环境变量 `TASK_CENTER_HEALTH_DIR` 覆盖。周总结读取 `<data_dir>/weekly/<ISO周>.json`。
- 代码：
  - `scripts/health/fetch_garmin.py`：CLI、日期/ISO 周、按天/按周输出与汇总。
  - `scripts/health/garmin_client.py`：token、端点 URL、请求、归一化、设备选择、fixture 读取。
  - `scripts/health/fetch_prev_week.py`：计算最近完整 ISO 周、调用取数、写文件日志。
  - `src/task_center/services/health.py`：读取周健康文件、渲染「本周数据」健康行和追加小节、父总结剥离。
  - `src/task_center/services/planner_summaries/`（包；门面 `__init__.py`，周总结生成/重新生成见 `weekly.py`/`regenerate.py`，`append_health_section` 见 `health.py`）。
  - `src/task_center/cli/main.py`：`task-center health append` 与 `register-fetch-task`。
  - `scripts/health/__init__.py`：包标记。
- 测试：`tests/unit/test_garmin_health.py`（取数/归一化/切片）、`tests/unit/test_health.py`（周总结接入/追加/定时注册）、fixture 放 `tests/unit/fixtures/garmin_health/`。

## 8. 测试要点

- 端点 URL 与查询参数（含 displayName URL 编码、日期区间、`nonSleepBufferMinutes=60`）。
- 四类响应的归一化：真实训练状态结构、主设备/最大 deviceId 选择、load band、缺字段、`null` 响应。
- 身体电量 7 天窗口切片、窗口边界、单窗口失败隔离、原始响应按窗口保存。
- 深睡 `0` 与缺失/`null` 的区分。
- `missing` 与 `ok`/`reason`：睡眠分缺失、HRV 返回 `null`、四类全空。
- 单类失败不影响其他类，错误写入 daily 与 index。
- 周聚合：ISO 周换算、睡眠平均时长/时间、体电量、训练负荷/VO2max/体能年龄、缺失清单。
- `--week` 只跑该周；`--fixture` 模式不创建 HTTP 客户端、不发网络请求、不需要 token。
- 日期/ISO 周参数校验：非法日期、`from > to`、非法周、`--week` 与 `--from/--to` 冲突。
- 周总结接入：健康行顺序、缺文件「未记录」、字段 `null`「未记录」、缺失项映射。
- 父总结不复制健康行和 `## 本周健康（Garmin）` 小节。
- 历史追加/更新：`--dry-run` 不写库、默认幂等跳过、`--update` 只替换健康小节并保留其余正文、无周总结报错、固定小节格式（含跑步动态两行）。
- 每周定时：最近完整 ISO 周计算、日志文件、`register-fetch-task` 幂等创建脚本/任务/定时。
- token 文件权限、环境变量优先级、不把 token 写入输出。

## 9. 已知限制

- 上游 `garth` 的 0.6+ 引入 logfire/OpenTelemetry 且 0.8 标记 deprecated；本项目固定 0.5.x 以保持依赖轻量。`garth` 0.5 系列不再更新，未来如 Garmin 改动登录/端点导致失效，需要评估迁移到维护中的客户端。
- `garth` 的认证流程、字段和端点可能随 Garmin 改动；脚本只做容错和记录，不保证长期有效。
- 实测设备（旧款 Forerunner，中国区账号）没有睡眠分和 HRV：脚本把 `score`/`hrv` 写 `null`，并在 `missing` 中标记 `sleep_score`/`hrv`，不把它们算进 `fetched`。
- `trainingStatus` 是数字枚举，Garmin 没有稳定公开映射；脚本保留 `training_status_code`，不硬猜文案。可读状态优先使用 `feedback_phrase`（有值时），负荷趋势用 `load_band`。
- 训练周负荷是每日 `weeklyTrainingLoad` 的求和/平均；Garmin 的 `weeklyTrainingLoad` 本身是滚动 7 天值，所以周合计不是官方「自然周训练负荷」。
- 不同表型号返回字段不同：旧表可能没有 VO2max、体能年龄、深睡/REM 或 HRV，对应字段为 `null`。
- 身体电量端点对长区间有限制：实测 35 天返回 HTTP 400，7 天正常；脚本固定按 7 天窗口切片。单个窗口失败只影响该窗口覆盖的天，其他窗口继续。
- 睡眠本地时间字段在部分中国区账号上可能有双重时区偏移；脚本按 Garmin 返回的 local 字段原样转成墙钟时间，不自行修正。
- 不实现自动刷新失败后的交互重登录；token 过期时先运行 `--login`。
- 不实现限流重试；遇到 429 会记录失败，下一次手动运行再试。
- 周总结只读取 `<health.data_dir>/weekly/<ISO周>.json`；如果 `fetch_garmin.py --out` 指向别处，周总结会显示「未记录」。
- `health append` 只追加/更新到已存在的周总结；没有周总结时不会自动生成。
- 本轮只做 `--dry-run` 验证，未在本地站点真实写入历史周总结。
- 定时任务依赖 Task Center 服务常驻和 scheduler 启用；服务未运行或任务被禁用时不会采集。日志不自动轮转。
- 只取四类数据，不扩展活动、心率、压力、SpO2 等；跑步活动与 FIT 跑步动态由独立命令 `task-center health runs` 处理，见 [21](21-garmin-runs.md)。
