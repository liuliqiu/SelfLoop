# 23 · 备份与恢复（backup）

> 状态：✅ 已实现（issue #41）· 服务 [`src/task_center/services/backup.py`](../src/task_center/services/backup.py) · CLI `self-loop backup ...`

## 1. 定位

SelfLoop 内核级备份/恢复入口：本地优先、纯标准库（`sqlite3` 在线备份 API + 文件复制）、无外部依赖。目标是让长期运行的自托管实例（如 47）在误操作/磁盘故障时可恢复数据库、主配置、插件状态、上传文档与健康 JSON，且失败不留下半成品。

- **不是**整机/全 `data_dir` 镜像：默认不含日志、artifact roots（如 `var/radar`）、缓存、`.env`、密钥与 Garmin token。
- 不修改数据库 schema、不新增表；不改变服务端路由/页面权限/现有配置键行为。
- 服务层的异步函数（`create_backup`/`list_snapshots`/`verify_backup`/`restore_backup`）经 `asyncio.to_thread` 包装同步实现，不阻塞事件循环；CLI 直接调用 `*_sync` 入口。

## 2. 配置

`self-loop.toml` 新增可选 `[backup]`（缺省向后兼容）：

```toml
[backup]
# 快照目录：默认 <data_dir>/backups（位于已忽略的 var/ 下）；可配置绝对路径
dir = "var/backups"
keep = 7                 # 保留最近 N 份，至少保留 1 份
include_uploads = true   # 当前空间上传文档
include_health = true    # <health.data_dir> 下的 JSON
```

- `backup.dir` 为相对路径时相对项目根解析，绝对路径原样使用。
- `keep < 1`、非整数、布尔字段非 bool、`dir` 为空字符串均报 `ConfigError`。
- `Config.backup_dir` 返回解析后的快照目录。

## 3. 快照布局与范围

每份快照为 `<backup_dir>/<YYYYMMDDTHHMMSSZ>/`（目录权限 `0700`，文件 `0600`）：

| 路径 | 内容 | 来源 |
| --- | --- | --- |
| `manifest.json` | `format_version=1`、`created_at`（UTC）、`app_version`、`schema_version`、`scope`、`files[]`（相对路径/size/sha256）、`db_integrity`、`warnings` | 内核生成 |
| `task-center.db` | 一致性的 SQLite 快照 | `sqlite3.Connection.backup`（`mode=ro` 只读源连接）→ 临时文件，再执行 `PRAGMA integrity_check` 与读取 `schema_version` |
| `config/<主配置>` | 项目主配置（`self-loop.toml` 或实际加载的 `config_path`） | 仅主 TOML；不含 `.env` / `*.local.toml` |
| `state/plugins-state.json` | 插件启停/配置/导航状态 | `<data_dir>/`（存在才复制） |
| `state/ai-config.json` | AI 设置（只含环境变量名，无密钥明文） | 同上 |
| `state/onboarding.json` | 首次引导标记 | 同上 |
| `files/uploads/legacy/...` | 旧全局上传目录 | `artifacts.upload_dir` |
| `files/uploads/spaces/<owner>/...` | 各空间上传文档 | `<data_dir>/spaces/*/uploads/**` |
| `files/health/...` | 健康周/日 JSON | `<health.data_dir>/**/*.json`（存在才复制） |

**默认不包含**（`manifest.scope.excluded` 与 `warnings` 明确列出）：

- `logs/`、artifact roots（`var/radar`、`var/tech-radar` 等）、缓存目录；
- SQLite `-wal`/`-shm` 文件（数据库快照通过在线备份 API 生成，不直接复制运行中的 db/wal）；
- `.env`、`*.local.toml`、密钥/证书文件、Garmin token（`~/.config/garmin/` 或 `garmin-token*`）。

> 说明：`var/radar` 默认**不纳入备份**。它可由抓取/重新生成，体积也可能较大；若需要纳入，请另行备份该目录或调整 `artifacts.roots` 之外的方案。

### 一致性与安全细节

- 数据库：只读 URI 连接 + `Connection.backup` 到临时文件，校验 `integrity_check == ok` 后原子 `os.replace` 为 `task-center.db`；备份连接产生的副作用文件会清理，快照内不出现 `-wal`/`-shm`。
- 符号链接：复制上传/健康目录时拒绝/跳过根外符号链接与符号链接目录（记入 `warnings`），不跟随。
- 失败清理：任何步骤失败都会删除临时目录 `.tmp-*`，不推进保留序列（既有快照不受影响）。
- 权限：`<backup_dir>`、快照目录与子目录 `0700`；文件 `0600`；锁文件 `0600`。
- 并发：`<backup_dir>/.lock` 上 `flock(LOCK_EX)` 阻止重叠的创建/清理/恢复（默认等待 2s，超时报 `backup_locked`；进程退出自动释放）。

## 4. CLI

`self-loop backup ...`（也可 `uv run python -m task_center.cli backup ...`）：

```bash
# 创建一份快照；成功后按 [backup].keep 清理最旧合法快照（至少留 1 份）
self-loop backup create [--json]

# 列出有效快照（只识别合法命名 <timestamp>Z 且有有效 manifest 的目录）
self-loop backup list [--json]

# 校验快照：manifest 必要字段、files[] 的安全相对路径/size/sha256、DB integrity_check
self-loop backup verify <snapshot-id|path> [--json]

# 恢复：先 verify；无 --yes 拒绝；--dry-run 只打印将恢复内容
self-loop backup restore <snapshot-id|path> --yes [--dry-run] [--json]

# 幂等注册每日定时备份（默认每天 04:15，success_policy=keep）
self-loop backup register-schedule [--cron "15 4 * * *"] [--user <账号>] [--json]
```

退出码：成功 `0`；校验失败/创建或恢复失败/业务拒绝 `1`；缺少 `--yes`/配置错误 `2`。`--json` 输出机器可读对象（错误时含 `ok=false` 与 `code`）。

`manifest`/`verify` 对以下情况给出明确失败原因：文件缺失、大小不一致、sha256 不一致、数据库损坏、manifest 缺失/损坏/缺字段、非法路径（绝对路径、`..` 穿越、不在允许布局内如 `logs/`）、快照内符号链接、重复路径。

### 每日定时任务（`register-schedule`）

复用现有 `scripts`/`tasks`/`schedules` 服务（同 Garmin `register-fetch-task` 方式）幂等创建/更新：

- 脚本名 **SelfLoop 每日备份**：可执行文件为当前 `sys.executable`，argv `-m task_center.cli backup create --json`，`cwd` 为项目根。
- 任务名 **SelfLoop 每日备份**：关联上述脚本。
- cron 定时：默认 `15 4 * * *`（服务器本地时区，如 `Asia/Shanghai` 的 04:15），`success_policy=keep`。
- 重复运行不重复创建脚本/任务，可更新 cron；已归档的同名脚本/任务会明确报错。
- 执行器依赖：任务由 `automation` 插件提供的 `automation.argv` JobHandler 执行。若该插件被禁用，注册仍可完成但结果带明确 `warnings`；调度触发时找不到 handler 会禁用该定时并在 `last_error` 记录「未知的 JobHandler: automation.argv（若为自动化任务，请启用 automation 插件）」，服务本身继续正常运行、不影响其它任务。

## 5. 恢复步骤

```bash
# 1) 停服（避免当前 DB 被占用；运行中恢复会因数据库独占锁检查被拒绝）
# 2) 先校验快照
self-loop backup verify <snapshot-id>
# 3) 预览将恢复的文件（不改任何文件）
self-loop backup restore <snapshot-id> --yes --dry-run
# 4) 正式恢复
self-loop backup restore <snapshot-id> --yes
# 5) 重启服务并检查 /health
self-loop serve
```

恢复行为：

- 先 `verify`，失败直接拒绝；无 `--yes` 拒绝。
- 尝试对当前 DB 获取独占锁（`PRAGMA locking_mode=EXCLUSIVE` + `BEGIN EXCLUSIVE`）；被占用/有活动事务时拒绝并提示先停止服务（`database_busy`）。
- 当前存在数据时自动创建一份 `pre-restore` 安全快照（`kind = "pre-restore"`，不参与 `keep` 清理，保留在备份目录）后再覆盖。
- DB：复制到临时文件 + `os.replace` 原子替换，并清理旧 `-wal`/`-shm`/`-journal`。
- 配置/状态/上传/健康：按快照内相对路径写回（覆盖同名文件，**不删除**当前额外文件），采用临时文件 + 原子替换。
- 安全：只处理快照布局内的相对路径；校验解析后的目标仍在对应允许根目录（项目根、`data_dir`、上传目录、健康目录、`spaces/<owner>/uploads`）内；拒绝路径穿越、绝对路径与目标链上的符号链接（`symlink_target`/`path_outside_root`/`invalid_restore_path`）。
- 恢复后需重启服务（配置/数据库在启动时加载）。恢复不自动重新启用已禁用插件，也不恢复当时不存在的文件。

## 6. 限制

- 仅支持单机本地目录；不做远端/对象存储同步，也不加密快照（依赖目录权限 `0700` 与宿主磁盘/OS 账户安全）。
- 不备份日志、artifact roots（含 `var/radar`）、缓存、`.env`、密钥与 Garmin token：这些需另行备份或可重新生成。
- 不做跨 schema 版本迁移恢复：恢复后的数据库需与当前程序 schema 兼容（`schema_version` 记录在 manifest 便于核对）。
- 上传/健康恢复只覆盖快照中存在的同名文件，不删除当前额外文件（避免误删新数据）。
- 备份期间若外部进程正在写库，快照为在线备份 API 的一致点（包含已提交事务，不含未提交事务）。

## 7. 安全说明

- 快照包含 `plugins-state.json`/`ai-config.json` 中的配置（仅环境变量名，不含密钥明文）与数据库（含用户密码哈希、token 哈希、业务数据）及上传文档，应按敏感数据保护：目录 `0700`、文件 `0600`，不要提交到 git 或公开分享。
- `manifest.json` 不记录任何密钥值；`warnings` 明确列出未纳入的敏感/缓存内容。
- 恢复前自动 `pre-restore` 快照可作为回滚点；恢复操作本身需要 `--yes` 显式确认并先通过完整性校验。
