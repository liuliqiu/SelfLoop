# 04 调度与触发器

> **版本说明（v0.2.0）**：本文档是长期设计。v0.2.0 只实现任务级 5 段 cron + 进程内调度器；interval/condition/YAML/自动重试/系统级服务推迟到后续版本。v0.2.0 的实际范围、数据和 API 见 [14-v0.2.0-scheduling.md](14-v0.2.0-scheduling.md)。

## 1. 概念

| 概念 | 说明 |
| --- | --- |
| 触发器（Trigger） | 清单中声明的规则，类型为 `cron`、`interval`、`condition` |
| 调度状态（Schedule） | 数据库中每个触发器一行，保存 `next_due_at`、`last_fire_at`、`state_json`、配置哈希 |
| 到期（Due） | `next_due_at <= now` 且触发器与任务均启用 |
| 触发（Fire） | 一次触发决策；可能创建一个运行，也可能因并发/队列策略创建 `skipped` 运行 |
| 运行（Run） | 一次逻辑执行，记录触发来源、计划时间、参数、清单快照 |

触发器只负责「什么时候该触发」，执行器只负责「怎么执行」，两者通过数据库中的 `queued` 运行解耦。

## 2. 时间与时区

- 数据库、API、日志统一使用 **UTC**；内部比较使用 UTC 时间。
- 配置项 `core.timezone`（默认系统本地时区）决定 cron 的解释时区和 CLI 展示时区。
- 每个 cron 触发器可以用 `timezone` 覆盖全局时区，必须是合法的 IANA 时区名（如 `Asia/Shanghai`）。
- 时区规则由 `zoneinfo` 与 `croniter` 处理；夏令时（DST）语义：
  - 不存在的本地时刻（春季跳变）**跳过**，不触发；
  - 重复的本地时刻（秋季回拨）**只触发一次**，取较早的 UTC 时刻；
  - 必须有针对 DST 的单元测试。
- 展示层负责 UTC → 配置时区的转换；API 返回 ISO-8601（带 `+00:00` 或 `Z`）。

## 3. 触发器通用字段

| 字段 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `id` | string | 自动生成 | 任务内唯一，`^[a-z][a-z0-9_-]{0,63}$` |
| `type` | enum | 必填 | `cron` / `interval` / `condition` |
| `enabled` | bool | `true` | 单触发器开关 |

- 省略 `id` 时生成 `{type}-{hash8}`，哈希基于除 `id`、`enabled` 外的规范化配置。修改配置会导致 ID 变化，调度状态重新初始化；需要跨修改保留状态时显式指定 `id`。
- `enabled: false` 的触发器保留调度行和历史，但不参与到期查询；重新启用时重新计算下一次到期时间（不补跑）。
- 触发器类型专属字段必须与类型匹配；出现其他类型的字段视为 schema 错误。

## 4. cron 触发器

```yaml
triggers:
  - id: weekday_morning
    type: cron
    expr: "0 7 * * 1-5"
    timezone: "Asia/Shanghai"
```

### 4.1 语法

- 使用 5 段表达式：`分钟 小时 日 月 星期`。
- 支持 `*`、列表 `,`、范围 `-`、步长 `/`，以及英文月份/星期缩写（由 croniter 支持）。
- 不支持秒级字段、`@daily` 等宏、`L`/`W`/`#` 扩展。需要秒级精度时使用 interval（最小 10 秒）。
- 星期：`0` 或 `7` 表示周日，`1` 表示周一；范围 `1-5` 表示工作日。
- 表达式在触发器时区中解释。示例：
  - `0 7 * * *`：每天 07:00
  - `*/15 * * * *`：每 15 分钟
  - `30 2 1 * *`：每月 1 日 02:30
  - `0 9 * * 1-5`：工作日 09:00

### 4.2 下一次到期时间

- 使用 `croniter(expr, base_in_trigger_tz).get_next(datetime)`，结果转为 UTC 存储。
- 基准时间取「当前 tick 时间」，不取旧的到期时间；因此守护进程延迟或停机后不会连续补跑。
- 若计算失败（理论上仅配置错误，已在同步时校验），记录错误事件、禁用该触发器，并继续处理其他触发器。

### 4.3 错过触发（missed run）

- 守护进程启动或长时间阻塞后，若 `next_due_at` 已过期：**不补跑**，直接计算 `now` 之后的第一个时刻。
- 记录一条 `schedule.missed` 审计事件，包含任务、触发器、原计划时间、跳过次数（如可计算）。
- 这是 v1 的明确语义；未来可通过触发器级 `catch_up` 选项改变。

## 5. interval 触发器

```yaml
triggers:
  - id: poll_exports
    type: interval
    every: "15m"
    jitter: "30s"
```

| 字段 | 类型 | 默认 | 约束 |
| --- | --- | --- | --- |
| `every` | duration | 必填 | 10s ≤ every ≤ 365d |
| `jitter` | duration | `0s` | 0 ≤ jitter < every |

语义：

- 首次调度：`next_due_at = now + every + U(0, jitter)`。
- 后续调度：以**计划时间**为锚点，`next = previous_scheduled + every + U(0, jitter)`，避免执行耗时导致节奏持续漂移。
- jitter 每次调度独立采样，用于打散多个任务的同一时刻触发。
- 若计算出的 `next <= now`（守护进程阻塞/停机），推进到 `now` 之后的下一个锚点，**不补跑**；记录 `schedule.missed` 事件。
- 修改 `every` 或 `jitter`（`id` 不变）时，从当前时间重新锚定；保留 `last_fire_at`。
- 禁用后重新启用：从启用时刻重新锚定，不补跑。

## 6. condition 触发器

```yaml
triggers:
  - id: import_when_ready
    type: condition
    every: "1m"
    cooldown: "10m"
    fire_on: transition
    when:
      all:
        - type: file_exists
          path: "/data/incoming/ready.flag"
        - type: task_last_status
          task: extract_orders
          status: ["success"]
```

| 字段 | 类型 | 默认 | 约束 |
| --- | --- | --- | --- |
| `every` | duration | `"1m"` | 10s ≤ every ≤ 1d；求值周期 |
| `cooldown` | duration | `0s` | ≥ 0；两次触发之间的最小间隔 |
| `fire_on` | enum | `transition` | `transition` / `always` |
| `when` | Condition | 必填 | 见 6.2 |

### 6.1 求值周期

- 调度器为每个启用的条件触发器维护 `next_due_at`（下一次**求值**时间）。
- 求值后 `next_due_at = now + every`；不使用固定锚点，避免失败重试造成堆积。
- 求值与状态更新、运行创建在同一事务中提交，防止重启后重复触发。

### 6.2 条件表达式

条件是一个 JSON/YAML 对象，节点为以下之一：

```yaml
# 组合节点（恰好一个键）
all: [node, node, ...]     # 全部为真
any: [node, node, ...]     # 任一为真
not: node                  # 取反

# 谓词节点
type: file_exists
path: /abs/or/relative/path

type: file_age
path: /data/export.csv
older_than: "1h"           # 可选，至少提供 older_than/newer_than 之一
newer_than: "24h"          # 可选

type: task_last_status
task: extract_orders
status: ["success"]        # 非空列表

type: task_no_run_within
task: extract_orders
within: "24h"

type: task_last_success_within
task: extract_orders
within: "2h"
```

| 谓词 | 为真的条件 | 无数据时 |
| --- | --- | --- |
| `file_exists` | 路径存在（文件或目录） | 假 |
| `file_age` | 路径存在且年龄满足 `older_than`/`newer_than` 边界 | 假 |
| `task_last_status` | 目标任务最近一次运行的终态属于 `status` | 假 |
| `task_no_run_within` | 目标任务在 `within` 内没有任何运行（含所有状态） | 真 |
| `task_last_success_within` | 目标任务最近一次成功运行在 `within` 内 | 假 |

规则：

- `file_age` 的年龄 = `now - mtime`；同时给出两个边界时必须同时满足。边界必须为非负时长。
- 路径：绝对路径，或相对于项目根目录的路径；不展开 `~`、环境变量或占位符。路径解析在求值时进行。
- `task_last_status` 的 `status` 只接受终态：`success`、`failed`、`timed_out`、`cancelled`、`skipped`、`interrupted`。不包含 `queued`/`running`/`retrying`。
- 目标任务不存在（已被删除）视为求值错误，结果为假并记录事件。
- 条件节点最大深度 5、最大节点数 32；`all`/`any` 至少一个子节点；不允许未知键。
- 条件**不能**执行 shell、调用外部命令或动态代码；新增谓词必须改代码并补文档。

### 6.3 触发语义

状态保存在 `state_json`：

```json
{"last_result": true, "error_count": 0}
```

`last_fire_at` 单独存储在 `triggers.last_fire_at` 列，便于查询与冷却计算；`state_json` 只保存求值状态。

- `transition`（默认）：首次求值结果为真，或上一次为假、本次为真时，视为一次跃迁；跃迁且不在冷却期 → 触发。
- `always`：结果为真且不在冷却期 → 每次求值都触发（仍受并发策略限制）。
- 冷却期：`now - last_fire_at < cooldown` 时抑制触发。**冷却抑制会消费跃迁**：条件保持为真时不会在冷却结束后自动补触发；需要持续重试请用 `fire_on: always`。
- 每次「决定触发」都会更新 `last_fire_at`，即使最终因 `on_overlap: skip` 或队列满而创建 `skipped` 运行。这样避免条件反复产生 skipped 记录。
- 求值异常：记录 `condition.error` 事件，`last_result` 保持不变或置假（实现统一置假），不触发；下个周期继续。连续错误只记录事件，不禁用触发器；可通过 `status` 观察。
- 条件触发器自身的运行不影响条件求值（除非条件引用了本任务，见下）。
- 自引用（`task` 等于当前任务）是允许的，但只读取最近一次运行，不会递归；任务作者需自行避免逻辑死循环。

### 6.4 示例：看门狗

```yaml
name: watchdog_extract
command: ["python", "scripts/alert.py", "extract_orders 超过 2 小时没有成功"]
triggers:
  - type: condition
    every: "5m"
    cooldown: "1h"
    when:
      not:
        type: task_last_success_within
        task: extract_orders
        within: "2h"
```

条件在「最近成功超过 2 小时」时持续为真；`cooldown: 1h` 保证每小时最多告警一次。这里用 `transition` 不够（首次为真后不会重复），所以应使用 `fire_on: always`：

```yaml
    fire_on: always
```

文档示例必须明确这一点，避免用户误用。

## 7. 手动触发

- 所有**启用**的任务都可以通过 CLI `run` 或 API `POST /tasks/{name}/runs` 触发，不需要声明触发器。
- 手动触发**不**检查条件、不占用调度器的 `next_due_at`；直接创建 `queued` 运行（`trigger_type = manual`）。
- 任务的 `on_overlap` 与全局队列上限同样生效；被跳过时创建 `skipped` 运行，原因 `overlap`。
- 任务被禁用时拒绝，返回 `409 task_disabled`。
- 手动触发可以传参数；参数校验规则与定时触发一致。

## 8. 触发 ID、同步与状态保留

- 数据库主键为 `(task_name, trigger_id)`；`runs.trigger_id` 为文本，不设外键，保留已删除触发器的历史。
- reload 时按 ID 匹配：
  - 新增：初始化 `next_due_at`（cron：下一次未来时刻；interval：now + every；condition：now）。
  - 删除：删除调度行；历史运行保留。
  - 配置哈希变化：保留 `last_fire_at`，重新计算 `next_due_at`；condition 重置 `last_result`（防止旧表达式状态污染新表达式），并记录 `trigger.reconfigured` 事件。
  - 仅 `enabled` 变化：保留状态；重新启用时按「新增」逻辑重新锚定。
- 自动生成的 ID 在配置变化时会变化，表现为「删除旧触发器 + 新增触发器」，状态不保留。需要稳定状态时显式指定 `id`。

## 9. 调度循环

调度器是一个 asyncio 循环，默认每 1 秒执行一次 tick：

```text
loop:
  now = clock.utcnow()
  due = repository.find_due_triggers(now, limit=batch_size)
  for trigger in due:
      if trigger.type in (cron, interval):
          next_due = compute_next(trigger, now)
          if repository.claim(trigger, expected_due, next_due, now):
              runs.create_from_schedule(trigger, now)
      elif trigger.type == condition:
          evaluate_and_maybe_fire(trigger, now)   # 单事务
  repository.enforce_queue_limit(now)
  cleanup_finished_in_memory_state()
  sleep(tick_seconds)
```

### 9.1 领取（claim）

- 领取使用条件更新：

```sql
UPDATE triggers
SET next_due_at = :next_due, last_fire_at = :now, updated_at = :now
WHERE task_name = :task AND trigger_id = :id
  AND next_due_at = :expected_due
  AND enabled = 1
```

- 仅当影响行数为 1 才创建运行；运行创建与领取在同一事务中提交。
- 单守护进程下这主要防御 reload、CLI 并发和未来多进程；不可省略。

### 9.2 批次与公平性

- 每次 tick 最多领取 `scheduler.batch_size`（默认 100）个到期触发器，按 `next_due_at` 升序；剩余下一 tick 处理。
- 同一 tick 内多个触发器按到期时间排序，避免某个任务长期饥饿。
- 队列上限 `scheduler.max_queued_runs`（默认 1000）按全局 `queued + running + retrying` 计数；超限时新触发创建 `skipped` 运行并记录 `queue_full` 事件。

## 10. 并发与重叠

- 调度器在创建运行前检查任务并发策略（见 [03-task-definition.md](03-task-definition.md) §3.4）。
- `on_overlap: skip`：达到 `max_parallel` 时创建 `skipped` 运行，`skip_reason = overlap`；不进入执行队列。
- `on_overlap: queue`：创建 `queued` 运行，执行器获得许可后启动；顺序按 `created_at`。
- 手动触发和定时触发遵循同一策略，避免「手动绕过限制」。
- 取消中的运行仍计入活动数，直到真正结束。

## 11. 重启、停机与时钟

- 调度状态完全持久化；重启后从 `triggers.next_due_at` 恢复。
- 停机期间错过的 cron/interval **不补跑**；启动时推进到未来（见 4.3、5）。
- condition 在启动后立即重新求值，不等待原 `next_due_at`；首次为真按跃迁处理（可能触发一次）。
- 依赖系统绝对时间。NTP 大幅回拨可能导致重复到期或延迟触发；v1 不做时钟跳变检测。部署环境应开启时间同步。
- 单守护进程锁保证不会有两个调度器同时推进；CLI 的只读命令不受影响。

## 12. 测试要点

必须有自动化测试覆盖：

1. cron 下一次时间：普通表达式、月末、闰年、工作日、时区、DST 缺失/重复时刻。
2. 停机后跳过错过触发，且 `next_due_at` 在未来。
3. interval 不漂移、jitter 范围、配置变化后的重新锚定。
4. condition 首次为真触发、持续为真不重复、冷却消费跃迁、`always` 重复触发、求值异常。
5. 领取竞争：并发调用 claim 只有一个成功（可用两个 session 模拟）。
6. 队列上限、overlap `skip`/`queue`、skipped 记录原因。
7. reload 保留/重置触发器状态。
8. 时间推进使用注入时钟，不依赖真实 sleep。

## 13. 已知限制

- 最小时间粒度：cron 1 分钟，interval/condition 10 秒。
- 不支持补跑、秒级 cron、分布式锁、跨节点调度。
- 时钟跳变不做补偿。
- 条件只读取本机文件与数据库中的运行状态，不能直接读取外部系统（可先写一个任务把外部状态落库，再用条件引用）。
