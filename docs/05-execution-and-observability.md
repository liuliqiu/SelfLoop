# 05 执行与可观测性

> **版本说明（v0.1.0）**：v0.1.0 实现子进程、日志、超时、取消和摘要，不含调度触发、attempt 与自动重试；执行模型见 [10-v0.1.0-design.md](10-v0.1.0-design.md) §9–10。本文档保留长期完整设计。

## 1. 运行与尝试

一次「运行（Run）」表示一次逻辑触发；一次运行包含 1..N 次「尝试（Attempt）」。重试不创建新运行，而是追加尝试，便于把「一次触发」的完整生命周期聚合在一起，同时保留每次子进程的细节。

### 1.1 运行状态机

```text
                 +----------+
   create ------>|  queued  |----> skipped（overlap / queue_full）
                 +----------+
                   |      |
          cancel   |      | executor 领取
                   v      v
              cancelled  running <-----------+
                   |         |                |
                   |         | attempt 失败且可重试
                   |         v                |
                   |      retrying -----------+（等待退避后下一次尝试）
                   |         |
                   |         | cancel
                   |         v
                   |      cancelled
                   |
                   +----> success / failed / timed_out / cancelled / interrupted
```

- **终态**：`success`、`failed`、`timed_out`、`cancelled`、`interrupted`、`skipped`。
- **非终态**：`queued`、`running`、`retrying`。
- `retrying` 表示当前没有子进程在跑，正在等待下一次尝试；仍占用任务并发名额。
- `skipped` 不创建尝试，表示触发被并发策略或队列上限拒绝，保留记录用于观测。
- 状态只能沿上图方向迁移；任何实现不得从终态回到非终态。

### 1.2 尝试状态机

```text
running --> success
        --> failed
        --> timed_out
        --> cancelled
        --> interrupted
```

- 尝试没有 `queued`；执行器领取运行后立即创建 `running` 尝试。
- `interrupted` 仅由崩溃恢复产生。

## 2. 执行流水线

```text
queued run
  -> 获取全局许可 + 任务级许可
  -> 生成 attempt_no、attempt 记录（running）
  -> 解析 argv/env/cwd（占位符已在运行创建时替换）
  -> 启动子进程（新会话/进程组，stdin=DEVNULL）
  -> 并发读取 stdout/stderr 到日志文件
  -> 监控超时 / 取消 / 进程退出
  -> 结束尝试，记录 exit_code、错误分类、字节数
  -> 可重试？是：run=retrying，等待退避，回到获取许可
             否：run=终态，释放许可，写审计事件
```

关键约束：

- 必须在拿到全局与任务级许可后才创建尝试。
- 尝试开始前再次检查运行是否已被取消；已取消则直接结束为 `cancelled`。
- 启动失败（可执行文件不存在、cwd 缺失、权限不足）也要落一条失败尝试，错误类型 `spawn_error`。
- 所有状态写入以数据库为准；内存中的运行集合只作为执行器的调度辅助。

## 3. 子进程

### 3.1 启动参数

- 使用 `asyncio.create_subprocess_exec`，不通过 shell，除非清单使用 `shell`。
- `cwd`：解析为绝对路径；必须存在且是目录。
- `env`：按 [03-task-definition.md](03-task-definition.md) §3.5 构造；不继承完整环境。
- `stdin`：`/dev/null`。任务不应等待交互输入；需要输入时使用文件或参数。
- `stdout` / `stderr`：独立管道，分别落盘。
- 进程组：POSIX 下 `start_new_session=True`（`setsid`），以便超时/取消时用 `os.killpg` 终止整棵进程树。
- 不设置资源限制（v1）；不改变用户身份。

### 3.2 shell 模式

- 仅当清单声明 `shell: "..."` 时执行 `["/bin/sh", "-c", command]`。
- shell 模式下退出码取 shell 的退出码；被信号杀死时按信号分类。
- 文档与启动日志应能看出该任务使用了 shell，便于安全审计。

## 4. 输出捕获

- 每次尝试的日志文件：

```text
var/logs/runs/<run_id>/attempt-<n>.stdout.log
var/logs/runs/<run_id>/attempt-<n>.stderr.log
```

- 以二进制块（默认 64 KiB）并发读取两个管道，写入对应文件；不缓存完整输出到内存。
- 目录 `0700`，文件 `0600`。
- 每个文件默认最多写入 `executor.max_log_bytes`（默认 50 MiB）。达到上限后：
  - 停止写入并标记该流 `truncated = true`；
  - 继续排空管道（丢弃数据），避免子进程因管道写满而阻塞；
  - 不因此终止任务。
- 日志按字节保存，不强制 UTF-8；CLI/API 读取时以 UTF-8 解码并对非法字节替换，避免报错。
- **默认脱敏**（issue #47）：stdout/stderr 在落盘前按行经 `task_center.services.redaction` 脱敏，摘要、错误消息、日志查看与下载响应同样脱敏；常见格式（`sk-`/`sk-ant-`、GitHub PAT、Bearer/Authorization、cookie、密码/密钥赋值、带用户名密码的 URL、JWT、PEM、长高熵 token）与当前配置引用的环境变量中的已知 secret 都会被替换。
- 仍不打印环境变量或参数中的敏感值（参数本身会存库，敏感参数应避免使用明文）；用户正文、卡片/材料原文不改写。
- **原始日志 opt-in**：仅排障时显式设置 `[executor].raw_logs = true` 或 `TASK_CENTER_RAW_LOGS=1`（默认 `false`）可保留未脱敏的 stdout/stderr 落盘；原始日志可能包含敏感信息，不要分享/提交，排障后请关闭并清理。需要额外脱敏的环境变量名可写入 `[executor].known_secret_envs`（只写变量名，不写值）。
- 日志路径由 Task Center 生成，只包含运行 ID 与尝试序号，不拼接任务名/参数，避免路径注入。

## 5. 超时、取消与终止

### 5.1 超时

- 时钟从子进程成功启动开始计时，达到清单 `timeout` 后：
  1. 向进程组发送 `SIGTERM`；
  2. 等待 `executor.kill_grace`（默认 10s）；
  3. 仍存活则发送 `SIGKILL`；
  4. 尝试标记 `timed_out`，不管最终退出码是什么。
- 超时属于可重试错误（若配置了重试）。

### 5.2 取消

- API/CLI 取消设置 `runs.cancel_requested_at` 并通知执行器。
- `queued` 运行：立即标记 `cancelled`，不创建尝试。
- `retrying` 运行：立即标记 `cancelled`，不开始下一次尝试。
- `running` 运行：终止进程组（SIGTERM → 宽限 → SIGKILL），尝试与运行标记 `cancelled`；即使进程随后以 0 退出也保持取消语义。
- 取消是幂等的：重复取消终态运行返回冲突（API `409`），CLI 提示已结束。
- 正常关闭守护进程时，进行中的运行在 `executor.shutdown_grace` 后走终止流程，标记 `cancelled`（优雅关闭）或 `interrupted`（崩溃恢复）。

### 5.3 进程树

- 通过进程组终止，覆盖任务派生的子进程。
- 若子进程自行 `setsid` 逃离进程组，Task Center 无法保证终止；这是任务作者的责任，文档需说明。
- 守护进程崩溃可能留下仍在运行的子进程；v1 不做自动孤儿清理（避免 PID 复用误杀），重启时只修正数据库状态为 `interrupted`。

## 6. 重试

- 是否重试由 `retries.max_attempts` 决定；`max_attempts = 3` 表示最多 3 次尝试。
- 第 n 次重试前等待 `min(delay * backoff^(n-1), max_delay)`；等待期间运行状态为 `retrying`。
- 可重试错误：`nonzero_exit`、`timeout`、`signal`、`spawn_error`。
- 不重试：`cancelled`、`interrupted`、`internal_error`（避免放大内部缺陷）。
- 重试不重新解析参数、不重新读取清单；使用运行创建时保存的快照与解析结果，保证同一次运行的输入稳定。
- 每次尝试独立记录日志、PID、起止时间、退出码和错误。
- 运行的 `attempts_count` 在每次尝试结束后更新；最终错误取最后一次尝试的错误。

## 7. 并发与重叠

- 全局许可：`scheduler.max_parallel_runs`（默认 4）。
- 任务级许可：清单 `concurrency.max_parallel`。
- 执行器按 `created_at` 升序领取 `queued` 运行；只有在全局许可与任务许可都能**立即**获得时才启动，否则保留在队列中等待下一次调度。这样不会出现「持有全局名额却等待任务名额」的资源浪费。
- `on_overlap: skip` 的运行由调度器/服务层直接写为 `skipped`，不进入执行器。
- `on_overlap: queue` 的运行等待许可；队列超过全局上限时，新的触发写为 `skipped`（`queue_full`）。
- 活动计数包括 `queued`、`running`、`retrying`；取消中的运行计数到终态写入为止。

## 8. 错误分类

| `error_type` | 触发条件 | 终态 | 可重试 |
| --- | --- | --- | --- |
| `nonzero_exit` | 进程退出码非 0 | `failed` | 是 |
| `timeout` | 超过 `timeout` 被终止 | `timed_out` | 是 |
| `signal` | 被外部信号杀死，非 Task Center 发起 | `failed` | 是 |
| `spawn_error` | 可执行文件/cwd/权限/参数导致无法启动 | `failed` | 是 |
| `cancelled` | 用户取消或优雅关闭 | `cancelled` | 否 |
| `interrupted` | 守护进程崩溃/异常退出 | `interrupted` | 否 |
| `internal_error` | Task Center 内部异常（日志/数据库等） | `failed` | 否 |

- 成功只有一种：进程退出码为 0 且未被取消/超时。
- `skipped` 不是错误；`skip_reason` 取 `overlap` 或 `queue_full`。
- 进程被信号杀死时保存 `exit_code`（可能为负数）和信号名；CLI 展示可读信息。

## 9. 崩溃恢复

启动时（获取锁之后、开始调度之前）：

1. 查找 `attempts.status = running` 的记录 → 置为 `interrupted`，补 `finished_at`，记录错误。
2. 对应 `runs.status in (running, retrying)` → 置为 `interrupted`，补 `finished_at`。
3. `queued` 运行保持不变，随后由执行器继续领取。
4. 不自动重试 `interrupted` 运行；由用户手动重跑或下一次触发产生新运行。
5. 记录 `daemon.recovered` 审计事件，包含恢复数量。

理由：崩溃时子进程可能已产生外部副作用，自动重试会造成重复；宁可让人介入。

## 10. 日志与保留

### 10.1 目录

```text
var/
├── task-center.db
├── daemon.lock
├── logs/
│   ├── daemon.log              # 守护进程日志（可选滚动）
│   └── runs/
│       └── <run_id>/
│           ├── attempt-1.stdout.log
│           ├── attempt-1.stderr.log
│           └── attempt-2.stdout.log
└── tmp/                        # 临时文件（如需要）
```

### 10.2 保留策略

- 默认运行记录保留 90 天，日志保留 30 天（以运行 `created_at` 为准）。
- `task-center gc`（v1 加固阶段）删除过期运行、尝试、事件及日志目录；支持 `--dry-run`。
- v1 不自动后台清理；避免在用户不知情时删除数据。
- 删除任务不清除历史运行；只标记任务 `active = false`。
- 磁盘告警不在 v1 范围；`status` 可展示日志占用总量（P1）。

## 11. 审计事件

事件表记录「发生了什么」，运行表记录「结果」。v1 事件类型：

| 事件 | 触发点 |
| --- | --- |
| `daemon.started` / `daemon.stopped` / `daemon.recovered` | 守护进程生命周期 |
| `task.synced` / `task.enabled` / `task.disabled` | 注册表变更 |
| `trigger.fired` | 调度器/条件决定触发 |
| `trigger.reconfigured` | reload 时配置哈希变化 |
| `schedule.missed` | 停机/延迟导致跳过触发 |
| `condition.error` | 条件求值异常 |
| `run.queued` / `run.skipped` | 运行创建 |
| `run.started` / `run.finished` | 执行生命周期 |
| `run.attempt_started` / `run.attempt_finished` | 单次尝试 |
| `run.cancelled` | 取消请求生效 |

事件包含 `at`、`kind`、`task_name`、`run_id`、`actor`（`scheduler`/`manual`/`api`/`system`）、`data_json`。事件不是审计级不可篡改日志，仅用于排障与展示。

## 12. 汇总（Summary）

`task-center status` 与 `GET /api/v1/summary` 使用同一服务计算：

- **窗口**：默认最近 24 小时，按运行 `created_at` 过滤；支持 `1h`、`24h`、`7d`、`30d` 等时长。
- **计数**：按状态统计 `queued`、`running`、`retrying`、`success`、`failed`、`timed_out`、`cancelled`、`interrupted`、`skipped`。
- **成功率**：`success / (success + failed + timed_out + cancelled + interrupted)`；分母不含 `skipped` 和未结束运行。分母为 0 时返回 `null`。
- **耗时**：以运行 `started_at → finished_at` 计算，只统计已结束且非 `skipped` 的运行；返回平均、P50、P95（最近秩法），单位毫秒。
- **每任务视图**：最近一次运行状态与时间、窗口内计数、成功率、下一次触发时间（取该任务所有启用触发器的最小 `next_due_at`）。
- **即将触发**：按 `next_due_at` 排序的前 N 个（默认 10）触发器。
- **失败 Top N**：按失败次数降序（默认 10），附最近错误摘要。

明确语义避免歧义：

- `skipped` 计入总数但不算失败，不拉低成功率。
- 手工触发与定时触发在汇总中合并；可按 `trigger_type` 细分（P1）。
- 时间窗口使用 UTC 计算，展示转换为配置时区。

## 13. 守护进程日志

- 标准库 `logging`，默认输出到 stderr；`core.log_format = text|json`，默认 `text`。
- 可选写入 `var/logs/daemon.log`，按大小滚动（默认 10 MiB × 5）。
- 每条日志尽量携带 `run_id`、`task_name`、`trigger_id` 结构化字段（JSON 模式）。
- 级别：`DEBUG`/`INFO`/`WARNING`/`ERROR`；默认 `INFO`。
- 不记录完整环境变量、参数值中的潜在秘密；参数以键名列表记录，值进入运行记录（运行记录本身也是敏感数据）。

## 14. 安全注意事项

- 任务以守护进程用户身份运行，拥有同等权限；不要以 root 运行不信任的任务。
- 日志文件权限 `0600` 且默认脱敏（`raw_logs` 显式 opt-in 例外）；运行记录中的参数可能是敏感数据；备份与访问控制由部署者负责。
- shell 模式要显式声明；CI 可使用 `task validate` 检查是否意外引入 shell。
- 任务输出可能包含控制字符；CLI 渲染时清理 ANSI/控制字符，避免终端注入（P1）。
- 运行 ID 由系统生成（`r_<uuid4hex>`），不来自用户输入，避免路径穿越。

## 15. 测试要点

1. 成功/非零退出/信号退出/启动失败的状态与错误分类。
2. stdout/stderr 同时写入、顺序可接受、字节数正确、截断标记。
3. 超时：SIGTERM 后退出、忽略 SIGTERM 后被 SIGKILL、子进程树被终止。
4. 取消：queued、retrying、running 三种时机。
5. 重试：次数、退避（用注入 sleep）、最终错误、日志按尝试分文件。
6. 并发：全局/任务级上限、skip/queue、队列上限。
7. 崩溃恢复：手工构造 running 记录，启动后变 interrupted；queued 保留。
8. 汇总数学：成功率分母、P95、空窗口、skipped 排除。
9. 日志权限与路径安全。
