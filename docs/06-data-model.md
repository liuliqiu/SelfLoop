# 06 数据模型

> **版本说明（v0.1.0）**：v0.1.0 采用 `scripts` / `tasks` / `runs` 三表，schema_version = 1，见 [10-v0.1.0-design.md](10-v0.1.0-design.md) §11。本文档为 v0.2+ 的完整调度模型。v0.4.0 新增 `planner_entries`、`planner_summaries`、`planner_meta`，schema v5，见 [18-v0.4.0-weekly-planner.md](18-v0.4.0-weekly-planner.md) §5。

## 1. 存储选择

- **SQLite** 是运行状态、调度状态、历史记录和审计事件的唯一持久化来源。
- 通过 SQLAlchemy 2.x（async）+ `aiosqlite` 访问；连接初始化时设置：
  - `PRAGMA journal_mode = WAL`
  - `PRAGMA synchronous = NORMAL`
  - `PRAGMA foreign_keys = ON`
  - `PRAGMA busy_timeout = 5000`
- 同一进程内所有写事务通过一个 `asyncio.Lock` 串行化；CLI 只读命令可并发读取（WAL 允许读写并行）。
- 不支持多进程同时写同一数据库；由数据目录锁保证只有守护进程会写运行状态。

### 1.1 为什么不是 JSON 文件

调度需要「条件更新 + 创建运行」的原子事务、运行历史需要索引与分页、CLI/API 需要并发读；SQLite 以零运维成本提供这些能力。代价是单写者和模式迁移，已在设计中接受。

## 2. 数据目录

```text
var/
├── task-center.db          # SQLite 主库（含 -wal / -shm）
├── daemon.lock             # 单实例锁（flock）
├── backups/                # 可选备份目录
├── logs/
│   ├── daemon.log
│   └── runs/<run_id>/attempt-<n>.{stdout,stderr}.log
└── tmp/
```

- 目录权限 `0700`，数据库与日志文件 `0600`。
- 数据目录由配置 `core.data_dir` 决定，相对路径基于配置文件所在目录。
- `var/` 默认加入 `.gitignore`，不得提交运行数据。

## 3. 实体关系

```text
tasks 1 ──── N triggers        (task_name)
tasks 1 ──── N runs            (task_name)
runs  1 ──── N attempts        (run_id, ON DELETE CASCADE)
runs  1 ──── N events          (run_id, 逻辑关联，无外键)
tasks 1 ──── N events          (task_name, 逻辑关联)
```

- 任务删除采用 `active = false` 软删除，保留历史；因此 `runs.task_name` 可以保留外键。
- 触发器配置被删除时，历史运行中的 `trigger_id` 仍然保留为文本，不设外键。
- 事件是审计记录，允许在运行被清理后保留（`run_id` 不设外键）。

## 4. 表定义

所有时间字段均为 **UTC ISO-8601 文本**，固定格式 `YYYY-MM-DDTHH:MM:SS.ffffff+00:00`，保证字典序即时间序。布尔值用 `INTEGER 0/1` 存储。JSON 字段用 `TEXT` 存储规范化 JSON（键排序、UTF-8、无多余空格）。

### 4.1 `schema_meta`

| 列 | 类型 | 约束 | 说明 |
| --- | --- | --- | --- |
| `key` | TEXT | PK | 元数据键 |
| `value` | TEXT | NOT NULL | 元数据值 |

初始记录：

| key | value |
| --- | --- |
| `schema_version` | `1` |
| `created_at` | 当前 UTC 时间 |
| `app_version` | 创建/升级时的 Task Center 版本 |

### 4.2 `tasks`

| 列 | 类型 | 约束 | 说明 |
| --- | --- | --- | --- |
| `name` | TEXT | PK | 任务名，全局唯一 |
| `description` | TEXT | NOT NULL DEFAULT `''` | 描述 |
| `manifest_path` | TEXT | NOT NULL | 清单绝对路径或相对项目根目录路径 |
| `manifest_hash` | TEXT | NOT NULL | 清单 SHA-256 |
| `definition_json` | TEXT | NOT NULL | 完整清单快照 |
| `tags_json` | TEXT | NOT NULL DEFAULT `'[]'` | 标签数组 |
| `enabled_default` | INTEGER | NOT NULL DEFAULT 1 | 清单 `enabled` |
| `enabled_override` | INTEGER | NULL | CLI/API 运行时覆盖；NULL 表示未覆盖 |
| `active` | INTEGER | NOT NULL DEFAULT 1 | 清单是否仍存在；0 = 已移除 |
| `synced_at` | TEXT | NOT NULL | 最近一次同步时间 |
| `created_at` | TEXT | NOT NULL | 首次同步时间 |
| `updated_at` | TEXT | NOT NULL | 最近更新时间 |

有效启用状态：`COALESCE(enabled_override, enabled_default) AND active`。

索引与约束：

- PK `name`。
- `active = 0` 的任务不出现在默认任务列表中（`--all` 可查），不参与调度。

### 4.3 `triggers`

| 列 | 类型 | 约束 | 说明 |
| --- | --- | --- | --- |
| `task_name` | TEXT | NOT NULL, FK → tasks.name, ON DELETE CASCADE | 所属任务 |
| `trigger_id` | TEXT | NOT NULL | 触发器 ID（任务内唯一） |
| `type` | TEXT | NOT NULL | `cron` / `interval` / `condition` |
| `config_json` | TEXT | NOT NULL | 规范化后的完整配置 |
| `config_hash` | TEXT | NOT NULL | 配置哈希（不含 `id`/`enabled`） |
| `enabled` | INTEGER | NOT NULL DEFAULT 1 | 触发器开关 |
| `next_due_at` | TEXT | NULL | 下一次到期/求值时间；禁用时为 NULL |
| `last_fire_at` | TEXT | NULL | 最近一次触发（或条件求值触发）时间 |
| `state_json` | TEXT | NOT NULL DEFAULT `'{}'` | 条件状态等 |
| `created_at` | TEXT | NOT NULL | 创建时间 |
| `updated_at` | TEXT | NOT NULL | 更新时间 |

主键：`(task_name, trigger_id)`。索引：

- `idx_triggers_due (enabled, next_due_at)`：调度 tick 的到期查询。
- `idx_triggers_task (task_name)`。

`state_json` 示例：

```json
{"last_result": true, "last_fire_at": "2026-11-11T07:00:00.000000+00:00", "error_count": 0}
```

### 4.4 `runs`

| 列 | 类型 | 约束 | 说明 |
| --- | --- | --- | --- |
| `id` | TEXT | PK | `r_<32位小写十六进制>`，UUID4 |
| `task_name` | TEXT | NOT NULL, FK → tasks.name | 任务 |
| `trigger_id` | TEXT | NULL | 触发 ID；手动为 NULL |
| `trigger_type` | TEXT | NOT NULL | `cron` / `interval` / `condition` / `manual` |
| `status` | TEXT | NOT NULL | 运行状态枚举 |
| `params_json` | TEXT | NOT NULL DEFAULT `'{}'` | 解析后的参数 |
| `definition_json` | TEXT | NOT NULL | 运行创建时的清单快照 |
| `manifest_hash` | TEXT | NOT NULL | 快照哈希 |
| `scheduled_at` | TEXT | NOT NULL | 计划时间；手动触发等于创建时间 |
| `created_at` | TEXT | NOT NULL | 请求创建时间 |
| `queued_at` | TEXT | NOT NULL | 入队时间（通常等于 created_at） |
| `started_at` | TEXT | NULL | 第一次尝试开始时间 |
| `finished_at` | TEXT | NULL | 终态时间 |
| `attempts_count` | INTEGER | NOT NULL DEFAULT 0 | 已创建的尝试数 |
| `max_attempts` | INTEGER | NOT NULL | 快照的重试上限 |
| `error_type` | TEXT | NULL | 最终错误分类 |
| `error_message` | TEXT | NULL | 最终错误摘要（截断至 2000 字符） |
| `skip_reason` | TEXT | NULL | `overlap` / `queue_full` |
| `requested_by` | TEXT | NOT NULL | `scheduler` / `cli` / `api` / `system` |
| `cancel_requested_at` | TEXT | NULL | 取消请求时间 |

索引：

- `idx_runs_task_created (task_name, created_at DESC)`：任务历史。
- `idx_runs_status_created (status, created_at DESC)`：汇总与队列查询。
- `idx_runs_created (created_at DESC)`：全局列表与保留清理。

约束：

- `status = 'skipped'` 时 `attempts_count = 0`、`finished_at` 非空、`skip_reason` 非空。
- 终态运行必须有 `finished_at`；非终态不得有 `finished_at`。
- `status = 'success'` 的运行最终尝试 `exit_code = 0`。
- `max_attempts` 在运行创建时从清单快照复制，之后不随清单修改而变化。

### 4.5 `attempts`

| 列 | 类型 | 约束 | 说明 |
| --- | --- | --- | --- |
| `id` | INTEGER | PK AUTOINCREMENT | 内部主键 |
| `run_id` | TEXT | NOT NULL, FK → runs.id, ON DELETE CASCADE | 所属运行 |
| `attempt_no` | INTEGER | NOT NULL | 从 1 开始 |
| `status` | TEXT | NOT NULL | 尝试状态 |
| `pid` | INTEGER | NULL | 子进程 PID |
| `started_at` | TEXT | NOT NULL | 启动时间 |
| `finished_at` | TEXT | NULL | 结束时间 |
| `exit_code` | INTEGER | NULL | 退出码；信号终止可能为负 |
| `term_signal` | INTEGER | NULL | 终止信号编号 |
| `error_type` | TEXT | NULL | 错误分类 |
| `error_message` | TEXT | NULL | 错误摘要（≤ 2000 字符） |
| `stdout_path` | TEXT | NULL | stdout 日志绝对路径 |
| `stderr_path` | TEXT | NULL | stderr 日志绝对路径 |
| `stdout_bytes` | INTEGER | NOT NULL DEFAULT 0 | 写入字节数 |
| `stderr_bytes` | INTEGER | NOT NULL DEFAULT 0 | 写入字节数 |
| `stdout_truncated` | INTEGER | NOT NULL DEFAULT 0 | 是否超过上限 |
| `stderr_truncated` | INTEGER | NOT NULL DEFAULT 0 | 是否超过上限 |

约束：

- 唯一键 `(run_id, attempt_no)`；索引 `idx_attempts_run (run_id)`。
- `status = 'running'` 时 `finished_at` 为 NULL；终态时非 NULL。
- 尝试一旦写入终态，不允许修改（日志字节数在结束时一次性写入；如有需要可在关闭文件后补充）。

### 4.6 `events`

| 列 | 类型 | 约束 | 说明 |
| --- | --- | --- | --- |
| `id` | INTEGER | PK AUTOINCREMENT | 自增 |
| `at` | TEXT | NOT NULL | 事件时间（UTC） |
| `kind` | TEXT | NOT NULL | 事件类型，如 `run.finished` |
| `task_name` | TEXT | NULL | 关联任务 |
| `run_id` | TEXT | NULL | 关联运行 |
| `actor` | TEXT | NOT NULL | `scheduler` / `cli` / `api` / `system` |
| `data_json` | TEXT | NOT NULL DEFAULT `'{}'` | 事件附加数据 |

索引：

- `idx_events_at (at DESC)`
- `idx_events_run (run_id)`
- `idx_events_task_at (task_name, at DESC)`

事件只增不改；保留策略独立于运行保留（默认 90 天）。

## 5. 状态枚举

### 5.1 `runs.status`

| 值 | 终态 | 说明 |
| --- | --- | --- |
| `queued` | 否 | 已创建，等待执行许可 |
| `running` | 否 | 有尝试正在执行 |
| `retrying` | 否 | 等待下一次尝试（退避中） |
| `success` | 是 | 成功 |
| `failed` | 是 | 失败（非零退出/信号/启动失败/内部错误） |
| `timed_out` | 是 | 超时 |
| `cancelled` | 是 | 用户取消或优雅关闭 |
| `interrupted` | 是 | 守护进程崩溃/异常退出 |
| `skipped` | 是 | 并发/队列策略跳过 |

### 5.2 `attempts.status`

`running`、`success`、`failed`、`timed_out`、`cancelled`、`interrupted`。

### 5.3 错误类型与跳过原因

- `error_type`：`nonzero_exit`、`timeout`、`signal`、`spawn_error`、`cancelled`、`interrupted`、`internal_error`。
- `skip_reason`：`overlap`、`queue_full`。

枚举使用字符串而非 SQLite `CHECK` 约束，便于未来扩展；应用层 Pydantic/枚举负责校验。读取未知值时报错并提示升级。

## 6. 事务与不变量

### 6.1 触发事务

```text
BEGIN IMMEDIATE
  UPDATE triggers SET next_due_at = :next, last_fire_at = :now, updated_at = :now
   WHERE task_name = :task AND trigger_id = :id AND next_due_at = :expected AND enabled = 1
  -- rowcount 必须为 1
  INSERT INTO runs (...)
  INSERT INTO events (kind = 'trigger.fired', ...)
COMMIT
```

运行创建、调度推进、事件写入必须原子提交。任何一步失败都回滚，下一 tick 重试（`next_due_at` 未变）。

### 6.2 条件事务

```text
BEGIN IMMEDIATE
  读取 trigger.state_json 与任务最近运行（条件谓词）
  求值 when
  计算是否触发（跃迁/always/cooldown）
  UPDATE trigger.state_json, last_fire_at, next_due_at
  如触发：INSERT runs + events
COMMIT
```

求值涉及的读取也在事务内，避免读到不一致的最近运行。求值本身应快速；不支持在事务中执行网络/子进程操作。

### 6.3 运行终态

- 尝试终态与运行终态在同一事务内更新（重试时只更新尝试 + 运行 = retrying）。
- 事件写入与状态更新同事务，避免出现「有状态无事件」或反之（事件尽力而为，失败不应阻止终态？设计选择：同事务，事件失败则回滚状态，保证一致性；事件表是本地 SQLite，失败概率低）。
- 取消请求是单独的事务，只设置 `cancel_requested_at`；执行器轮询/等待该字段，避免长事务。

### 6.4 队列查询

```sql
SELECT * FROM runs
WHERE status = 'queued'
ORDER BY created_at ASC
LIMIT :n;
```

领取后由执行器在内存中持有，不立即改状态；创建尝试时再改为 `running`。为避免同一进程重复领取，执行器维护 `in_flight` 集合。重启后集合为空，`queued` 记录自然恢复。

### 6.5 汇总查询

- 按 `created_at` 在窗口内聚合。
- 成功率的分子/分母使用 `status` 过滤，`skipped` 排除。
- 每任务最近运行：`runs` 按 `(task_name, created_at DESC)` 取第一条；可接受子查询或窗口函数（SQLite 3.25+ 支持窗口函数）。

## 6.6 周期复盘：动态过程 + 静态总结（schema v13/v15，ADR-009）

- `periods`：周期容器（week/month/quarter/year/multi_year），与 ADR-003 一致。
- `reviews`（静态总结表，schema v13 重建）：每个周期至多一行，`markdown` 非空是唯一权威总结内容。存在静态总结即已确认，不再有 `status`/`confirmed_at` 列和 `draft/confirmed/skipped` 状态机；旧六字段列仅作历史兼容保留，新流程不据此推导总结。
- `review_processes`（动态过程表）：`period_id` 唯一；`state` JSON 保存消息、复盘理念快照、工作稿 sections、gaps（结构化 `kind/question/reason/priority/sources/resolution`）、supplements、候选与已建卡映射及 AI 草稿元数据；`skipped_at` 是独立的跳过复盘标记；旧缺口清理记录 `gaps_normalized`（版本/丢弃/保留计数）与 `gap_cleanup`（仅归档已处理的被丢弃缺口），消息与草稿历史不变。过程可继续讨论，但不直接写 `reviews.markdown`。
- `review_summary_revisions`：静态总结显式编辑历史（`summary_id`、旧 `markdown`、`note`、`edited_at/created_at`、`owner_id/actor_id`）。编辑总结不启动复盘过程。
- 材料（`review_materials`）继续动态查询，但具体类别由插件注册的 `material_sources` 数据源提供（`MaterialSpec` 含 description/tags/stage 与可选 `coverage_label`，`MaterialQuery` 支持时间范围；阶段分我的输出/协作产出子类与外部输入）；周复盘材料以周计划卡片为核心自动关联（`linked_by=explicit/auto/manual`；显式来源含 Garmin 回写日期与 GitHub issue 编号，数值 token 不参与关键词，同日期仅弱信号），未关联材料单列；用户关联覆盖保存在 `review_processes.state.material_links`；运行材料按任务/脚本聚合，成功运行普通 stderr 行数不进入摘要，材料/对话时间按配置时区显示；外部源缺失仅作 `coverage_notes`；月/季/年默认只读直接子周期已保存总结，按需 `include_raw` 核对原始材料；不做冻结快照；未确认草稿只在复盘工作台展示，不进入正式总结页、父周期材料或覆盖率。总结 `reviews.ai_meta` 另存 `next_period_focus`/`next_steps`/`strengthen`/`provenance`（溯源不渲染进 Markdown）。
- 父周期覆盖率分子 = 已有静态总结的子周期数；缺口：`missing_period` / `missing_review` / `skipped`；父周期 AI/规则上卷草稿写入父周期 `review_processes`，不自动覆盖静态总结。
- 增量列 `planner_entries.source` 保留：下一步候选创建的周计划卡片记录来源（`type=review`、`review_id/kind/key`、`candidate_key/kind`、`section`、`text`），用于幂等去重。
- schema v13 升级：v12 的 `confirmed` Review 保留为静态总结（`markdown` 为空时用旧字段/legacy 内容补全一次）；旧适配器产生的带 `ai_meta.legacy.legacy_content` 的 draft 提升为静态总结；其他 draft 状态迁入 `review_processes`；skipped 写入 `review_processes.skipped_at`。
- schema v14 数据修复：跨月 ISO 周默认归属恢复为“多数日期所在月”（如 2026-W49 → 2026-12），按显式 `BoundaryDecision` 优先、否则多数月份默认，幂等重算已有 `periods.parent_kind/parent_key/parent_id` 派生字段；不修改周期起止日期、`updated_at` 或任何总结内容。显式决定保存/重置时同步更新派生字段。
- schema v15 周期范围语义修复：`periods.start_date/end_date` 对 `week` 保持 ISO 周一~周日；对 `month/quarter/year/multi_year` 改为**已有归属直接子周期的上卷范围**（`min(child.start_date)` ~ `max(child.end_date)`，递归；无子周期为空字符串），自然日历边界仅保留在内部 `container_bounds`（`key_bounds` / `multi_year` 配置）用于槽位枚举、跨月归属、按日期定位容器与多年块完整包含判断。创建/删除周期或设置/重置 `BoundaryDecision` 时递归重算；`_migrate_v15_period_spans` 启动迁移幂等全量重算并保留显式决定优先级，不改总结/复盘内容与 `updated_at`。
- 老数据迁移：`scripts/migrate_legacy_summaries.py`（核心 `services/period_migration.migrate_legacy_summaries`）把旧 `planner_summaries.content` 原样写入 `reviews.markdown` 静态总结，元数据保存到 `ai_meta.legacy`（含 `mapped_kind/mapped_key/mapping_reason` 与原 `legacy_period_start/end`），不创建草稿/过程/状态；默认 dry-run，`--apply` 前 SQLite backup，幂等、冲突跳过，可选 `--with-entries` 迁移旧周计划卡片到 `plan_items`。旧月/父总结（`period_kind=month` 或标题 `YYYY年M月`）覆盖区间是子周并集而非自然月，按覆盖区间多数日期所在月映射到规范月周期，标题年月与多数月份不一致跳过报告 `month_mismatch`；普通自定义区间跳过报告 `custom_interval`。服务端重跑迁移后旧 10/11 月总结映射到 `month 2026-10` / `month 2026-11`，其 `Period` 派生范围与旧总结覆盖区间一致。旧 `planner_summaries`/`/summaries` 保持不变。

## 6.7 复盘材料汇总与版本标记（issue #38，无 schema 变更）

- 不新增表/列；材料快照 revision 与输出版本标记保存在 `review_processes.state`（JSON）中，向后兼容旧状态（缺失字段时读接口可正常展示，下次写入自动补建）。
- `state.material_revision`（最新 revision id）与 `state.material_revisions`（追加历史）：每条含 `id`、`created_at`、`source_count`、`material_diff`（`added/changed/removed` 的 `count/sources/items` 与 `counts/has_changes`）和 `snapshot`（材料项 marker 列表：`source_id/title/source/category/tags/stage/time/related_card_ids/content_hash/snapshot_revision`）。材料项自身也带 `content_hash` 与 `snapshot_revision`。
- 输出标记：assistant 消息与 `draft` 直接携带 `kind`（`material_summary`/`gap_set`/`draft_update`）、`generated_by`（`ai`/`rule`）、`model`、`prompt`、`created_at`、`based_on_revision`、`is_stale`；缺口集标记在 `state.draft.gaps_meta`。历史：`state.material_summary_history`（被替换的旧材料汇总）、`state.draft_history`（旧草稿快照，最多 50 份）。材料变化时旧输出 `is_stale=true`，旧内容不删除；读接口只派生过期提示，不写库。
- `review_materials.build_material_digest` 生成的 `material_digest.v1` 仅用于 AI prompt 与调试/API 返回，不落库；`GET /api/v1/periods/{period_id}/materials` 返回 `materials.digest` 与 `material_digest`。详见 [review-material-digest.md](review-material-digest.md)。

## 7. 模式版本与迁移

- `schema_meta.schema_version` 当前为 `15`（v0.1.0 为 1，后续版本逐级增量迁移；当前实现见 `storage/db.py` 的 `SCHEMA_VERSION` 与内联迁移 `_ensure_v12_columns` / `_migrate_v13` / `_migrate_v14_parent_links` / `_migrate_v15_period_spans`）。
- 空库：`metadata.create_all()` 建表，写入版本。
- 已有库：读取版本；等于当前版本则继续；小于当前版本要求执行迁移；大于当前版本拒绝启动（提示升级程序）。
- v0.x 阶段允许「破坏性 schema 变更 + 重置数据库」，但必须：
  1. 在 `docs/06-data-model.md` 记录变更；
  2. 提供 `task-center db reset --yes` 或迁移说明；
  3. 在 CHANGELOG/提交信息中标注。
- 1.0 之前引入 Alembic，之后所有变更必须提供向前迁移脚本，禁止静默丢数据。
- 迁移在获取数据目录锁之后、启动调度之前执行；失败则退出，不启动 API/调度。

## 8. 保留与清理

默认策略（可配置）：

| 数据 | 保留 | 清理方式 |
| --- | --- | --- |
| `runs` / `attempts` | 90 天 | 按 `created_at` 删除；级联删尝试 |
| 日志目录 | 30 天 | 按运行 `created_at` 删除目录 |
| `events` | 90 天 | 按 `at` 删除 |
| `tasks` | 永久 | 软删除 `active=0` |
| `triggers` | 随任务 | 删除触发器行 |

清理命令 `task-center gc [--dry-run] [--runs-days N] [--logs-days N]`：

- 分批删除（每批 500），避免长事务。
- 先删文件还是先删记录？先删除记录再删文件，避免孤儿记录；文件删除失败记录警告，下次重试。
- 删除运行会级联删除尝试；`events` 不级联，单独按时间清理。

## 9. 备份与恢复

- 停机备份：复制整个 `var/`（数据库 + 日志 + 配置）。
- 运行中备份：使用 SQLite Online Backup API（`task-center db backup`，P1）；不要直接复制 WAL 模式下的主库文件。
- 恢复：停止守护进程 → 替换 `var/task-center.db` 与日志目录 → 启动。程序会校验 schema 版本。
- 重建：删除 `var/` 后启动会创建空库；任务清单仍在，运行历史丢失。必须显式确认（`db reset --yes`）。

## 10. 数据量与性能

- 目标 5 万条运行、50 万条尝试以内；索引覆盖主要查询。
- 事件表增长最快，按时间清理；避免在高频 tick 中写无关事件。
- 条件求值查询「最近一次运行」使用索引 `(task_name, created_at DESC)`。
- 单条运行记录包含清单快照（通常几 KiB），5 万条约数百 MiB；可通过 `definition_json` 压缩（未来）或缩短保留期控制。
- 日志是磁盘主要占用；`status` 可展示 `var/logs` 总大小（P1），并提示 `gc`。

## 11. 安全与完整性

- 数据库文件不加密；依赖文件系统权限与磁盘加密。
- 运行参数和清单快照可能包含敏感配置；备份与访问控制由部署者负责。
- 外键开启防止孤儿尝试；触发器/运行历史通过文本 ID 保留，不强制外键。
- 所有 SQL 通过 SQLAlchemy 参数化，禁止字符串拼接用户输入。
- 路径字段（日志、清单）在写入前规范化；日志路径只由系统生成。
