# 07 接口：配置、CLI 与 HTTP API

> **版本说明（v0.1.0）**：v0.1.0 以本地 Web UI + `/api/v1` 为主，CLI 只保留 `serve`/`init`/`doctor`/`version`；v0.1.0 契约见 [10-v0.1.0-design.md](10-v0.1.0-design.md) §12。本文档保留长期 CLI/API 方向。v0.4.0 页面路由与 `[ai]` 配置见 [18-v0.4.0-weekly-planner.md](18-v0.4.0-weekly-planner.md) §11–12。

## 1. 配置

### 1.1 文件位置

- 默认读取项目根目录的 `self-loop.toml`（旧名 `task-center.toml` 仍可读，`SELF_LOOP_CONFIG`/`TASK_CENTER_CONFIG` 及 `--config` 优先）。
- 优先级：命令行参数 > 环境变量 > 配置文件 > 内置默认值。
- `--config PATH` 或 `TASK_CENTER_CONFIG` 指定配置文件；文件不存在时除 `init`/`doctor` 外报错。
- 配置中的相对路径（`data_dir`、`tasks_dir`）相对于**配置文件所在目录**；项目根目录即该目录。
- 本机覆盖配置：`self-loop.local.toml`（不提交），通过 `--config` 使用；或使用环境变量。

### 1.2 示例

```toml
# self-loop.toml
[core]
data_dir = "var"
tasks_dir = "tasks"
timezone = "Asia/Shanghai"     # IANA 时区；默认系统本地时区
log_level = "INFO"             # DEBUG | INFO | WARNING | ERROR
log_format = "text"            # text | json

[scheduler]
tick_seconds = 1.0             # 0.2 - 60
batch_size = 100               # 单 tick 最多领取的到期触发器
max_parallel_runs = 4          # 全局并发运行上限
max_queued_runs = 1000         # 全局排队/活动运行上限

[executor]
default_timeout = "1h"         # 清单未声明 timeout 时的默认值
kill_grace = "10s"             # SIGTERM 后等待 SIGKILL 的时间
shutdown_grace = "30s"         # 优雅关闭等待进行中运行的时间
max_log_bytes = 52428800       # 每个 stdout/stderr 文件最大字节数（50 MiB）

[ai]
# v0.4.0：周计划父总结的可选 AI 汇总；默认关闭
enabled = false
provider = "openai"
base_url = "https://api.openai.com/v1"
model = ""
api_key_env = "TASK_CENTER_AI_API_KEY"
timeout_seconds = 60
max_input_chars = 48000
max_output_tokens = 4000
temperature = 0.2
prompt_version = "planner-parent-v1"

[health]
# Garmin 周健康数据根目录；fetch_garmin.py --out 应指向这里
data_dir = "var/health"

[api]
enabled = true
host = "127.0.0.1"
port = 8765

[retention]
runs_days = 90
logs_days = 30
events_days = 90
```

### 1.3 环境变量

前缀 `TASK_CENTER_`，嵌套键用双下划线：

```bash
export TASK_CENTER_CORE__DATA_DIR=/srv/task-center/var
export TASK_CENTER_CORE__TIMEZONE=UTC
export TASK_CENTER_API__PORT=9000
```

常用快捷变量（等价覆盖）：

| 变量 | 等价配置 |
| --- | --- |
| `TASK_CENTER_CONFIG` | 配置文件路径（最高优先级的环境变量） |
| `TASK_CENTER_DATA_DIR` | `core.data_dir` |
| `TASK_CENTER_TASKS_DIR` | `core.tasks_dir` |
| `TASK_CENTER_TIMEZONE` | `core.timezone` |
| `TASK_CENTER_HEALTH_DIR` | `health.data_dir`（Garmin 周健康数据根目录，默认 `var/health`） |

环境变量值按配置字段类型解析；非法值启动失败并给出字段名。

### 1.4 校验规则

- 时区必须是 `zoneinfo` 可加载的 IANA 名称。
- `tick_seconds` 0.2–60；`batch_size` 1–1000；`max_parallel_runs` 1–64；`max_queued_runs` 1–100000。
- 端口 1–65535；非回环 `host` 启动时警告。
- `max_log_bytes` ≥ 1 MiB；`kill_grace`/`shutdown_grace` ≥ 1s。
- 保留天数 ≥ 1；`logs_days` 可以小于 `runs_days`。

## 2. CLI

### 2.1 约定

- 可执行文件：`self-loop`（旧别名 `task-center` 仍可用；也支持 `python -m task_center`）。
- 全局选项：`--config PATH`、`--api-url URL`、`--json`、`--no-color`、`-v/--verbose`。
- `--json` 输出机器可读 JSON（无 Rich 表格、无颜色）；错误也输出 JSON，便于脚本处理。
- 人类输出使用 Rich 表格；时间按配置时区展示，并附时区名。
- 命令成功退出码 0；失败按 §2.6。
- CLI 读取类命令直接读 SQLite，不要求守护进程；触发/取消/重载需要守护进程（`--local` 除外）。

### 2.2 命令总览

| 命令 | 作用 | 需要守护进程 |
| --- | --- | --- |
| `self-loop init [DIR]` | 初始化配置、任务目录、数据目录 | 否 |
| `self-loop doctor` | 环境、配置、目录、数据库、端口自检 | 否 |
| `self-loop serve` | 启动调度器 + 执行器 + API | — |
| `self-loop status` | 汇总状态 | 否（读库） |
| `self-loop task list` | 任务列表 | 否 |
| `self-loop task show NAME` | 任务详情 | 否 |
| `self-loop task validate [PATH...]` | 校验清单 | 否 |
| `self-loop task reload` | 重新加载清单并同步注册表 | 是 |
| `self-loop task enable NAME` | 启用任务（写运行时覆盖） | 否 |
| `self-loop task disable NAME` | 禁用任务 | 否 |
| `self-loop run NAME` | 主动触发一次运行 | 是（或用 `--local`） |
| `self-loop runs list` | 运行历史 | 否 |
| `self-loop runs show ID` | 运行与尝试详情 | 否 |
| `self-loop runs logs ID` | 查看 stdout/stderr | 否 |
| `self-loop runs cancel ID` | 取消运行 | 是 |

### 2.3 命令细节

```bash
# 初始化（不覆盖已有文件，除非 --force）
self-loop init
self-loop init /srv/task-center

# 自检
self-loop doctor [--json]

# 启动守护进程
self-loop serve [--host 127.0.0.1] [--port 8765] [--no-api]

# 汇总（默认最近 24h）
self-loop status [--window 24h] [--json]

# 任务
self-loop task list [--tag report] [--all] [--json]
self-loop task show daily_report [--json]
self-loop task validate [tasks/daily_report.yaml] [--json]
self-loop task reload [--json]
self-loop task enable daily_report
self-loop task disable daily_report

# 触发
self-loop run daily_report \
  [--param date=2026-11-11]... \
  [--wait] [--wait-timeout 1h] [--local] [--json]

# 运行历史
self-loop runs list [--task daily_report] [--status failed] \
  [--limit 20] [--offset 0] [--json]
self-loop runs show r_<id> [--json]
self-loop runs logs r_<id> [--attempt 1] [--stream stdout|stderr] \
  [--tail 200] [--follow]
self-loop runs cancel r_<id>
```

参数规则：

- `--param` 可重复；值为字符串，按清单类型转换。布尔值接受 `true/false/1/0`。
- `run` 不带 `--wait` 时立即返回运行 ID 和初始状态。
- `run --wait` 轮询至终态；`--wait-timeout` 到期返回 124，运行继续在后台执行。
- `run --local` 在 CLI 进程内同步执行，要求数据目录锁未被守护进程占用；语义等价于一次手动触发，但绕过 API。主要用于调试。
- `task enable/disable` 写数据库中的运行时覆盖，不修改 YAML；`task reload` 不会清除覆盖。
- `task validate` 不带路径时校验 `tasks_dir` 下全部顶层清单。

### 2.4 输出示例

```text
$ self-loop status --window 24h
SelfLoop  status (last 24h, Asia/Shanghai)
Runs: 42   Success: 38   Failed: 2   Timed out: 1   Running: 1   Skipped: 0
Success rate: 92.7%   Avg: 12.4s   P95: 48.1s

TASK             LAST STATUS   LAST RUN              NEXT RUN              RUNS
daily_report     success       2026-11-11 07:02      2026-11-12 07:00      1
import_orders    failed        2026-11-11 06:15      2026-11-11 21:15      8
```

`--json` 结构见 §3.8。

### 2.5 配置文件与任务清单的关系

- `self-loop.toml` 决定去哪里找清单、数据库放哪里。
- 任务清单是任务定义的来源；CLI 不提供创建任务的命令（避免生成不可 review 的 YAML）。
- `self-loop init` 只生成一份最小示例清单（`tasks/hello.yaml`，如不存在），不覆盖用户文件。

### 2.6 退出码

| 退出码 | 含义 |
| --- | --- |
| 0 | 成功 |
| 1 | 目标运行失败、被跳过，或一般操作失败 |
| 2 | 参数/配置/清单校验错误 |
| 3 | 守护进程不可用、数据目录锁冲突、端口占用 |
| 4 | 任务或运行不存在 |
| 5 | 冲突（任务禁用、运行已结束等） |
| 6 | 内部错误 |
| 124 | `--wait-timeout` 到期 |
| 130 | 用户中断（Ctrl-C） |

`run --wait` 的映射：`success` → 0；`failed`/`timed_out`/`interrupted`/`skipped` → 1；`cancelled` 且由本次 Ctrl-C 发起 → 130。

## 3. HTTP API

### 3.1 基本约定

- 基础路径：`/api/v1`；健康检查为 `GET /health`（不带版本）。
- 默认地址：`http://127.0.0.1:8765`。
- 请求/响应：JSON（日志内容除外）；时间 ISO-8601 UTC；时长字段为毫秒整数。
- 无鉴权，仅建议监听回环地址。监听非回环时启动日志警告。
- OpenAPI：`GET /openapi.json`，交互文档 `GET /docs`。
- 兼容性：v1 内只做向后兼容的增量变更（新增字段/端点）；破坏性变更升级到 `/api/v2`。
- 分页：`limit` 默认 50、最大 200；`offset` 默认 0；列表响应包含 `items`、`total`、`limit`、`offset`。

### 3.2 错误格式

```json
{
  "error": {
    "code": "task_disabled",
    "message": "task 'daily_report' is disabled",
    "details": {"task": "daily_report"}
  }
}
```

| HTTP | code | 场景 |
| --- | --- | --- |
| 400 | `invalid_request` | 请求体/查询参数语义错误 |
| 404 | `task_not_found` / `run_not_found` / `log_not_found` | 资源不存在 |
| 409 | `task_disabled` / `task_inactive` / `run_terminal` | 状态冲突 |
| 422 | `invalid_params` / `manifest_error` / `reload_failed` | 校验失败，`details` 含字段错误 |
| 500 | `internal_error` | 未预期异常（响应含 request id，不泄露堆栈） |
| 503 | `daemon_not_ready` | 启动中/数据库不可用 |

### 3.3 健康检查与重载

```http
GET /health
```

```json
{
  "status": "ok",
  "version": "0.1.0",
  "uptime_seconds": 123.4,
  "scheduler": "running",
  "database": "ok"
}
```

`POST /api/v1/reload`：重新读取全部清单并同步注册表。成功返回：

```json
{"tasks": 12, "triggers": 18, "errors": []}
```

任何清单错误返回 `422 reload_failed`，旧注册表保持有效，`details.errors` 给出文件与字段。

### 3.4 任务

```http
GET /api/v1/tasks?tag=report&include_inactive=false
GET /api/v1/tasks/{name}
POST /api/v1/tasks/{name}/runs
```

任务对象：

```json
{
  "name": "daily_report",
  "description": "生成每日经营报表",
  "enabled": true,
  "enabled_source": "manifest",
  "active": true,
  "tags": ["report"],
  "manifest_hash": "9f2c...",
  "manifest_path": "tasks/daily_report.yaml",
  "synced_at": "2026-11-11T12:00:00.000000+00:00",
  "triggers": [
    {
      "id": "every_morning",
      "type": "cron",
      "enabled": true,
      "next_due_at": "2026-11-12T23:00:00.000000+00:00",
      "last_fire_at": "2026-11-11T23:00:00.000000+00:00"
    }
  ]
}
```

`GET /tasks/{name}` 额外返回 `definition`（完整清单快照，可能包含环境变量明文，仅本机 API 暴露）。

触发请求：

```http
POST /api/v1/tasks/daily_report/runs
Content-Type: application/json

{"params": {"date": "2026-11-11"}}
```

- 成功返回 `202 Accepted` 和运行对象；若因并发/队列被跳过，运行对象 `status = "skipped"`，仍返回 202（已记录）。
- 参数未知/类型错误 → 422 `invalid_params`。
- 任务禁用/移除 → 409。

### 3.5 运行

```http
GET /api/v1/runs?task=daily_report&status=failed&trigger_type=cron&limit=50&offset=0
GET /api/v1/runs/{id}
POST /api/v1/runs/{id}/cancel
```

运行对象（列表项）：

```json
{
  "id": "r_3f9a0c2e7b5d4a1e9c8b7a6d5e4f3a2b",
  "task_name": "daily_report",
  "trigger_id": "every_morning",
  "trigger_type": "cron",
  "status": "success",
  "params": {"date": "2026-11-11"},
  "scheduled_at": "2026-11-11T23:00:00.000000+00:00",
  "created_at": "2026-11-11T23:00:00.500000+00:00",
  "started_at": "2026-11-11T23:00:01.000000+00:00",
  "finished_at": "2026-11-11T23:00:14.000000+00:00",
  "attempts_count": 1,
  "max_attempts": 2,
  "error": null,
  "skip_reason": null,
  "requested_by": "scheduler",
  "cancel_requested_at": null,
  "duration_ms": 13000,
  "manifest_hash": "9f2c..."
}
```

`GET /runs/{id}` 额外包含 `attempts` 数组：

```json
[
  {
    "attempt_no": 1,
    "status": "success",
    "pid": 48213,
    "started_at": "...",
    "finished_at": "...",
    "exit_code": 0,
    "term_signal": null,
    "error_type": null,
    "error_message": null,
    "stdout_bytes": 1024,
    "stderr_bytes": 0,
    "stdout_truncated": false,
    "stderr_truncated": false
  }
]
```

取消：

- `POST /runs/{id}/cancel` → 200，返回更新后的运行对象；终态运行返回 409 `run_terminal`。
- 取消是异步的：返回时 `cancel_requested_at` 已设置，`status` 可能仍为 `running`，客户端轮询确认。

### 3.6 日志

```http
GET /api/v1/runs/{id}/logs?attempt=1&stream=stdout&tail_bytes=65536
```

- `stream`：`stdout`（默认）或 `stderr`。
- `tail_bytes`：可选，返回文件末尾 N 字节，默认 64 KiB，最大 1 MiB。
- 响应 `200 text/plain; charset=utf-8`，附带头：
  - `X-Log-Bytes`：文件总字节数；
  - `X-Log-Truncated`：`true/false`，表示按 tail 截取或原日志本身被截断；
  - `X-Log-Encoding`：固定 `utf-8`（非法字节以 U+FFFD 替换）。
- 日志不存在 → 404 `log_not_found`；尝试不存在 → 404。
- 不做服务端 follow；CLI 的 `--follow` 通过轮询 tail 实现。

### 3.7 触发器

```http
GET /api/v1/triggers?task=daily_report&enabled=true
```

返回触发器数组（含 `task_name`、`trigger_id`、`type`、`enabled`、`next_due_at`、`last_fire_at`、`config`）。`config` 中的环境变量等敏感信息按清单原样返回；本机 API 默认不对外暴露。

### 3.8 汇总

```http
GET /api/v1/summary?window=24h&upcoming=10
```

```json
{
  "generated_at": "2026-11-11T12:00:00.000000+00:00",
  "window": {
    "start": "2026-11-10T12:00:00.000000+00:00",
    "end": "2026-11-11T12:00:00.000000+00:00",
    "seconds": 86400
  },
  "totals": {
    "runs": 42,
    "queued": 0,
    "running": 1,
    "retrying": 0,
    "success": 38,
    "failed": 2,
    "timed_out": 1,
    "cancelled": 0,
    "interrupted": 0,
    "skipped": 0
  },
  "success_rate": 0.927,
  "durations_ms": {"avg": 12400, "p50": 9800, "p95": 48100},
  "tasks": [
    {
      "name": "daily_report",
      "last_status": "success",
      "last_run_at": "2026-11-11T07:02:00.000000+00:00",
      "runs": 1,
      "success": 1,
      "failed": 0,
      "success_rate": 1.0,
      "next_due_at": "2026-11-12T23:00:00.000000+00:00"
    }
  ],
  "upcoming": [
    {
      "task_name": "daily_report",
      "trigger_id": "every_morning",
      "trigger_type": "cron",
      "next_due_at": "2026-11-12T23:00:00.000000+00:00"
    }
  ],
  "top_failures": [
    {"task_name": "import_orders", "failed": 2, "last_error": "nonzero_exit: exit code 1"}
  ]
}
```

- `window` 支持 `1h`、`24h`、`7d`、`30d` 等；最大 90d。
- `success_rate` 分母不含 `skipped` 与未结束运行；无数据为 `null`。
- `upcoming` 默认 10，最大 100。
- 任务按名称排序；`top_failures` 按失败数降序，最多 10。

## 4. API 与 CLI 的一致性

- 两者调用同一 services 层，返回模型由同一 Pydantic schema 定义。
- CLI 的 `--json` 结构尽量与 API 资源对象一致；列表使用 `items/total/limit/offset` 包装。
- 错误码：CLI 文本模式展示 `message`，`--json` 输出与 API 相同的 `error` 结构。
- 时间字段：API 永远 UTC ISO；CLI 文本展示本地时区，`--json` 保持 UTC。

## 5. 兼容性规则

- 新增可选请求字段、响应字段、端点：向后兼容。
- 删除/重命名字段、改变默认值、改变状态语义：破坏性变更，必须更新本文档、加迁移说明并升级 API 主版本。
- 任务清单新增字段：必须可选且有默认值，否则视为破坏性变更。
- CLI 命令重命名：旧命令保留至少一个次版本并输出弃用提示（P1）。
