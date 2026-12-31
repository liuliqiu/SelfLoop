# 02 架构设计

> **版本说明（v0.1.0）**：v0.1.0 在本文架构上增加本地 Web UI、脚本导入和文件选择器，由 Web 服务兼任执行器，不启动调度器；实现范围见 [10-v0.1.0-design.md](10-v0.1.0-design.md)。

## 1. 概览

Task Center 是一个单进程、本地优先的任务编排系统。一个进程内运行三个协作循环：

1. **调度器（Scheduler）**：读取触发器状态，计算到期事件，创建运行记录。
2. **执行器（Executor）**：领取排队中的运行，启动子进程，捕获日志，处理重试/超时/取消。
3. **HTTP API**：接受外部触发与查询，与管理循环共享同一套应用服务。

CLI 通过应用服务直接操作本地数据库（读操作、校验、离线执行），或通过 HTTP API 触发守护进程。数据库是调度和运行状态的唯一持久化来源。

```
                    +-------------------------------------------+
                    |              task-center serve            |
                    |                                           |
  CLI / API  -----> |  API (FastAPI)                            |
                    |      |                                    |
                    |      v                                    |
                    |  Application Services (tasks/runs/summary)|
                    |      |                    ^               |
                    |      v                    |               |
                    |  Scheduler loop ----> SQLite (WAL)        |
                    |      |                    ^               |
                    |      v                    |               |
                    |  Executor loop ----> subprocess + logs     |
                    +-------------------------------------------+
```

## 2. 设计原则

1. **数据库即状态**：调度、队列、运行、尝试都以数据库为准；内存只保存可重建的缓存和信号量。
2. **先声明，后执行**：任务由 YAML 清单声明；执行前完成校验、快照和哈希。
3. **执行隔离**：任务运行在独立子进程中，不污染守护进程；任何任务失败都不能拖垮调度器。
4. **一个事实来源**：CLI、API、调度器、执行器共享应用服务层，不各自实现业务规则。
5. **显式优于隐式**：默认不经过 shell、默认不补跑、默认单并发、默认绑定回环地址。
6. **设计先行**：公开契约先进入 `docs/`，实现跟随文档。

## 3. 组件与职责

| 组件 | 职责 | 不负责 |
| --- | --- | --- |
| `config` | 加载 TOML/环境变量，校验并解析路径、时区、端口 | 业务规则 |
| `manifests` | 读取 YAML、Pydantic 校验、哈希、参数校验与插值 | 写数据库、执行 |
| `registry` | 将清单同步到任务/触发器表，维护启用状态和重载 | 计算下次触发 |
| `scheduler` | 调度 tick、领取到期触发器、条件求值、创建运行、队列上限 | 启动子进程 |
| `triggers` | cron/interval/condition 的纯计算与状态机 | I/O、数据库 |
| `executor` | 领取排队运行、并发许可、子进程、日志、超时、取消、重试 | 决定是否该触发 |
| `storage` | SQLAlchemy 引擎/会话、表模型、仓储、事务 | HTTP/CLI 格式化 |
| `services` | 用例编排：触发、查询、汇总、重载、恢复 | 协议细节 |
| `api` | 路由、请求/响应模型、错误映射、OpenAPI | 业务规则 |
| `cli` | 参数解析、输出格式、退出码、HTTP 客户端 | 业务规则 |
| `clock` | 可注入的当前时间与 sleep，便于测试 | 其他 |
| `logging` | 守护进程日志、审计事件 | 任务输出（单独落盘） |

依赖方向：`cli`/`api` → `services` → `storage`/`executor`/`manifests`；`triggers` 与 `clock` 是纯依赖，不反向依赖上层。禁止在 CLI/API 中直接写 SQL 或启动子进程。

## 4. 运行模式与进程模型

### 4.1 守护进程模式（唯一调度者）

```bash
task-center serve [--host 127.0.0.1] [--port 8765] [--no-api]
```

- 同一数据目录只允许一个守护进程：启动时对 `var/daemon.lock` 加 `flock` 排他锁，失败则退出（退出码 3）。
- 默认同时启动调度器、执行器和 API；`--no-api` 仅运行调度与执行。
- 收到 SIGINT/SIGTERM 后：停止创建新运行，等待进行中的运行至多 `executor.shutdown_grace`（默认 30s），之后终止子进程并标记 `cancelled`/`interrupted`，最后释放锁。
- API 与调度器共享事件循环；数据库写入通过单一写锁串行化，避免 SQLite `database is locked`。

### 4.2 CLI 模式

| 命令类型 | 行为 | 是否需要守护进程 |
| --- | --- | --- |
| `init` / `task validate` / `doctor` | 本地执行，不依赖运行状态 | 否 |
| `task list/show` / `runs list/show/logs` / `status` | 直接读 SQLite（只读） | 否 |
| `run` / `runs cancel` / `task reload` | 优先调用本地 HTTP API | 是 |
| `run --local` | 在 CLI 进程内执行一次任务并写库 | 否，且要求数据目录锁未被占用 |

`--local` 用于调试与离线补跑。若检测到守护进程持有锁，拒绝执行，避免绕过全局/任务级并发控制。CLI 与 API 使用相同的应用服务，因此记录格式一致。

### 4.3 客户端发现

- API 地址来自配置 `api.host` / `api.port`，CLI 可用 `--api-url` 覆盖。
- CLI 通过 `GET /health` 判断守护进程是否可用；不可用时给出启动提示，退出码 3。
- API 只面向本机，默认无鉴权；监听非回环地址时必须在启动日志中警告。

## 5. 关键流程

### 5.1 启动

1. 加载配置，解析并创建数据目录、日志目录（权限 `0700`）。
2. 获取 `daemon.lock`。
3. 初始化数据库（WAL、`busy_timeout`、schema）。
4. 加载并校验全部清单；任何清单错误默认阻止启动（可用 `--allow-invalid-tasks` 跳过坏文件，见 09 路线图）。
5. 同步任务与触发器；保留触发器状态（按 trigger id 匹配）。
6. 崩溃恢复：
   - 将 `running` 的尝试标记为 `interrupted`，对应运行标记为 `interrupted`（不自动重试）；
   - `queued` 运行保留，重启后继续；
   - 对 `next_due_at` 已过去的 cron/interval，**不补跑**，直接推进到下一个未来时刻；condition 立即重新求值。
7. 启动执行器、调度器、API，注册信号处理。

### 5.2 定时触发（cron / interval）

1. 调度 tick（默认每 1s）查询 `next_due_at <= now` 且启用的触发器。
2. 在事务中按 `id + next_due_at` 做条件更新，推进到下一个到期时刻；仅当更新成功（rowcount = 1）才创建运行。
3. 创建 `queued` 运行（含参数默认值、清单快照、触发来源、计划时间），提交事务。
4. 通知执行器有新运行。
5. 执行器按并发许可领取并执行。

### 5.3 条件触发

1. 条件触发器同样以 `next_due_at` 表示下一次**求值**时间。
2. 求值得到布尔结果；读取并更新 `state_json` 中的 `last_result`、`last_fire_at`。
3. 默认仅在 `false → true` 且不在冷却期时创建运行；`fire_on: always` 时在条件为真且冷却期外每次求值都触发（受并发策略约束）。
4. 求值异常记录审计事件，结果按假处理，并在下一个周期重试。
5. 条件求值、状态更新与运行创建在同一个事务中完成，避免重启后重复触发。

### 5.4 手动触发

1. CLI 或 API 校验任务存在、启用、参数合法。
2. 检查任务并发策略：可用则创建 `queued`；`on_overlap: skip` 且已满则创建 `skipped` 运行并返回；`queue` 则排队。
3. 返回运行对象（API `202`）；CLI `--wait` 轮询至终态并映射退出码。

### 5.5 执行与结束

1. 执行器领取 `queued` 运行，获取全局与任务级并发许可。
2. 创建尝试记录，解析 argv/env/cwd，启动子进程（独立进程组）。
3. 并发读取 stdout/stderr 写入日志文件，同时监控超时与取消信号。
4. 进程退出后记录退出码、错误分类、字节数、结束时间；确定是否需要重试。
5. 更新尝试与运行终态，写审计事件，释放许可，通知等待者。

细节见 [05-execution-and-observability.md](05-execution-and-observability.md)。

### 5.6 正常关闭与崩溃

- 正常关闭：停止调度 → 停止接收新运行 → 等待执行器宽限期 → 终止剩余子进程 → 标记状态 → 关闭数据库。
- 崩溃：数据库中的 `running` 状态成为孤儿；下次启动统一标记 `interrupted`。由于不自动重试，避免任务副作用重复；需要重跑由人工或下一次触发决定。
- 调度推进与运行创建同事务，因此不会出现「时间已推进但运行丢失」；但进程在子进程结束后、终态写入前崩溃，会留下 `interrupted`，这是可接受的「至少一次尝试」语义。

## 6. 并发模型

- **事件循环**：调度器、执行器、API 都在同一个 asyncio 事件循环中；阻塞操作（文件、子进程管道）不直接阻塞循环。
- **数据库**：SQLAlchemy 2.x async + aiosqlite；每个用例使用短会话；写操作通过进程内 `asyncio.Lock` 串行化；WAL 允许 CLI 并发读。
- **运行并发**：全局 `asyncio.Semaphore(max_parallel_runs)` + 每任务 `asyncio.Semaphore(max_parallel)`；调度器负责决定是否入队，执行器只在拿到两个许可后启动。
- **队列**：以数据库 `queued` 状态为准，内存事件仅用于唤醒；重启后队列自动恢复。
- **单实例**：文件锁保证同一数据目录只有一个调度者，因此不需要分布式锁。
- **任务数量增长**：tick 查询有索引 `(next_due_at, enabled)`；单次 tick 限制领取数量（默认 100），剩余下一 tick 继续。

## 7. 错误处理与恢复

| 场景 | 处理 |
| --- | --- |
| 清单语法/schema 错误 | 启动或 reload 失败；旧注册表保持有效（reload 原子替换） |
| 单个任务执行失败 | 记录尝试失败，按策略重试；守护进程继续 |
| 子进程无法启动 | `spawn_error`，按策略重试 |
| 超时 | SIGTERM → 宽限 → SIGKILL，`timed_out`，可重试 |
| 取消 | 设置 `cancel_requested_at`，终止进程组，`cancelled`，不重试 |
| 条件求值异常 | 事件记录，按假处理，下个周期重试 |
| 数据库临时忙 | `busy_timeout` + 写锁重试；超过阈值记录错误 |
| 守护进程崩溃 | 启动恢复：`interrupted`，队列保留，调度不补跑 |
| 端口占用 | 启动失败，退出码 3，提示更换端口或使用 `--no-api` |

领域异常（`TaskNotFound`、`TaskDisabled`、`RunNotFound`、`ManifestError`、`ConfigurationError`、`Conflict`）由 services 抛出，CLI 映射为退出码，API 映射为固定错误结构。

## 8. 安全边界

- **信任边界**：任务清单作者可信；任务命令等价于本机该用户权限。Task Center 不是沙箱。
- **默认无 shell**：`command` 为 argv 数组，直接 `exec`；`shell` 字段是显式选择，会使用 `/bin/sh -c`。
- **环境变量**：只注入基础变量、显式 `env` 和 `env_passthrough` 白名单；不把守护进程完整环境传给任务。
- **网络**：默认回环绑定；无鉴权。若监听外网，用户需自行加反向代理与访问控制（v1 不支持 token）。
- **文件权限**：数据目录 `0700`，数据库/日志 `0600`；**诊断输出默认脱敏**（issue #47）：任务 stdout/stderr 落盘与摘要、日志查看/下载、错误页面/JSON 错误、AI provider 错误与审计错误字段统一经 `task_center.services.redaction` 处理（`sk-`/`sk-ant-`、GitHub PAT、Bearer/Authorization、cookie、赋值、带凭据 URL、JWT、PEM 与长高熵 token，以及当前配置引用的环境变量中的已知 secret）。仅在显式设置 `executor.raw_logs = true` / `TASK_CENTER_RAW_LOGS=1` 时保留原始日志（可能含敏感信息，仅限本机排障，不要分享）；用户正文、卡片/材料原文和模型输入正文不做改写。
- **条件**：只支持内置结构化谓词，禁止 `eval`、shell 或任意代码。
- **路径**：任务 `cwd` 与日志路径必须解析为绝对路径；清单路径限制在 `tasks_dir` 下加载。

## 9. 技术选型

| 领域 | 选择 | 理由 |
| --- | --- | --- |
| 语言 | Python 3.11+ | 生态成熟，脚本任务天然适配；uv 管理 |
| 包管理 | uv + `uv_build` | 快速、锁定文件、现代 src 布局 |
| CLI | Typer + Rich | 类型驱动、子命令清晰、表格输出 |
| API | FastAPI + Uvicorn | 类型化 schema、OpenAPI、异步 |
| 校验/配置 | Pydantic v2 + pydantic-settings | 统一 schema、环境变量覆盖 |
| 存储 | SQLite（WAL）+ SQLAlchemy 2 async + aiosqlite | 零运维、事务、持久调度；异步不阻塞事件循环 |
| 清单 | YAML + PyYAML | 可读性好，适合嵌套条件 |
| cron | croniter | 只负责 cron 数学，避免自研解析器 |
| 时间 | 标准库 `zoneinfo` + UTC 存储 | 无额外依赖，正确处理时区 |
| 进程 | asyncio subprocess + POSIX 进程组 | 超时、取消、隔离 |
| 日志 | 标准库 logging + 文件 | 无额外依赖；任务日志单独落盘 |
| 测试 | pytest + pytest-asyncio + httpx | 单元/集成/API 测试 |
| 质量 | ruff + mypy | 快速 lint/format + 静态类型 |

`croniter` 仅用于计算下一次 cron 时间；调度、去重、状态管理均由 Task Center 自己控制，不引入 APScheduler 等带独立 job store 的框架。

## 10. 设计决策

| ID | 决策 | 备选方案 | 理由与影响 |
| --- | --- | --- | --- |
| D1 | 任务用 YAML 清单声明 | Python 装饰器注册、数据库写入 | 语言无关、可版本控制、可校验；代价是表达力受 schema 限制 |
| D2 | 单进程同时承载调度/执行/API | API 与 worker 分离 | 本地优先、部署简单；代价是无法横向扩展 |
| D3 | SQLite + WAL 作为唯一状态源 | PostgreSQL、JSON 文件 | 零运维、事务可靠；代价是单写者，规模上限明确 |
| D4 | 自研调度循环 + DB 存储状态 | APScheduler、系统 cron | 条件触发、重启恢复、去重需要统一事务；代价是自研代码需重点测试 |
| D5 | 子进程执行 | 进程内调用函数 | 隔离、语言无关、可超时杀进程；代价是参数传递通过 argv/env |
| D6 | 结构化条件谓词 | `eval` 表达式、shell 条件 | 安全、可测试、跨平台；代价是新增谓词需改代码 |
| D7 | 日志文件 + DB 元数据 | 日志写入数据库 BLOB | 避免数据库膨胀、支持流式读取；代价是备份需同时覆盖文件和 DB |
| D8 | UTC 存储、配置时区解释 | 全部本地时间 | 避免夏令时/迁移歧义；展示层转换 |
| D9 | async SQLAlchemy | 同步 SQLAlchemy + 线程池 | 与 asyncio 运行时一致；代价是测试需 async fixture |
| D10 | v1 无鉴权、默认回环 | 内置 token/RBAC | 降低复杂度；通过部署边界控制风险 |
| D11 | v0.x 用 `create_all` + schema 版本号 | 立即引入 Alembic | 快速迭代；1.0 前引入正式迁移并禁止破坏性变更 |
| D12 | 任务清单是定义源，DB 是运行态缓存 | DB 作为定义源 | 定义可 review、可回滚；运行时启用/禁用作为覆盖存 DB |
| D13 | 动态材料 + 动态过程 + 静态总结（ADR-009）：过程存 `review_processes`，静态总结存 `reviews.markdown`，无复盘状态机 | 把材料/过程/总结分层，避免状态机阻塞历史总结显示 | 有静态总结即已确认，可显式编辑 Markdown 并保留修改历史；未确认草稿只在工作台展示；旧数据直接迁成静态总结 |

被推翻的决策不删除，追加「状态：已废弃，由 Dxx 替代」并说明原因。

## 11. 目录结构（规划）

```
task_center/
├── AGENTS.md                 # 贡献者/AI 工作约定
├── README.md                 # 项目入口
├── pyproject.toml            # 依赖、脚本入口、工具配置
├── uv.lock                   # 锁定依赖（提交）
├── docs/                     # 设计文档（先于代码更新）
├── src/task_center/
│   ├── __init__.py           # 版本号
│   ├── __main__.py           # python -m task_center
│   ├── config.py             # 配置加载与校验
│   ├── clock.py              # 可注入时钟
│   ├── errors.py             # 领域异常
│   ├── logging.py            # 守护进程日志配置
│   ├── cli/                  # Typer 命令
│   ├── api/                  # FastAPI app、路由、schema
│   ├── manifests/            # 清单 schema、加载、插值
│   ├── triggers/             # cron/interval/condition 纯逻辑
│   ├── scheduler/            # 调度循环、领取、入队
│   ├── executor/             # 子进程、日志、重试、取消
│   ├── storage/              # DB、表、仓储
│   └── services/             # 用例编排
├── tasks/                    # 用户任务清单（可提交）
│   └── examples/             # 示例任务
├── scripts/                  # 示例任务脚本
├── tests/                    # unit / integration / e2e
└── var/                      # 运行时数据（忽略，不提交）
    ├── task-center.db
    ├── daemon.lock
    └── logs/runs/<run_id>/
```

## 12. 扩展点

- **新触发器类型**：实现 `Trigger` 协议（计算下次到期 + 是否触发），在 schema 与注册表登记；调度循环无需改动。
- **新条件谓词**：在 `triggers/condition.py` 注册 `Predicate`，补充校验与测试；禁止引入动态代码执行。
- **新执行后端**：执行器抽象 `ProcessLauncher`，未来可接容器/远程；v1 只实现本地。
- **通知**：订阅审计事件（run.finished）实现 webhook，不侵入核心流程。
- **API/UI**：API 稳定后增加 Web UI；UI 只调用 API。
- **多 worker**：若未来拆分，需把数据库 claim 升级为带租约的队列；当前设计已把状态放在 DB，降低迁移成本。

## 13. 部署视图

- 单机安装：`uv sync --all-groups`，`task-center init`，编辑任务清单，`task-center serve`。
- 进程管理：v1 不内置 systemd/launchd 生成器；文档给出前台运行与进程守护建议（路线图）。
- 备份：停止守护进程后复制 `var/task-center.db` 与 `var/logs/`；运行中可用 SQLite online backup（路线图提供命令）。
- 升级：拉取代码 → `uv sync` → 运行迁移（如有）→ 重启守护进程。
