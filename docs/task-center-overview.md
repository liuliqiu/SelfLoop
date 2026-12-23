# Task Center 项目总览

> 基于仓库当前 `main` 与 `docs/`（2026-12-21 整理）· 包版本 **v0.4.0** · 当前测试 **613 tests**（含 v0.4.1 `/visuals`、Garmin 健康/跑步扩展）

## 1. 项目定位

**Task Center** 是一个**本地优先（local-first）的个人任务中心**：把跑通的 shell 命令沉淀为可复用脚本，参数化后保存为任务，在本地 Web 界面选择文件/目录并执行，随后查看输入、输出、错误、日志和摘要。

核心领域模型：

```text
Script（命令模板 + 参数定义 + 执行设置）
        │
        └── Task（脚本 + 一组保存的参数值，可定时/重跑）
                    │
                    └── Run（一次实际执行：argv/cwd/状态/日志/摘要/退出码）
```

一句话理解：**Script 是可复用命令模板，Task 是脚本+参数，Run 是一次执行记录**。SQLite 是唯一状态源；服务是单进程本地服务，默认只监听回环地址。

## 2. 技术栈

| 类别 | 选型 |
| --- | --- |
| 语言/包管理 | Python 3.11+，uv（`pyproject.toml`、`uv.lock`） |
| Web/API | FastAPI + Uvicorn + Jinja2 + 原生 JS/CSS（无 Node 构建） |
| 数据 | SQLAlchemy 2 async + aiosqlite（SQLite，WAL，`foreign_keys=ON`） |
| 校验/配置 | Pydantic v2、pydantic-settings、tomllib |
| 调度 | croniter + 进程内调度器 |
| CLI | Typer + Rich |
| 文档渲染 | markdown-it-py |
| 辅助依赖 | python-multipart（上传）、garmin-fit-sdk、garth（Garmin 扩展） |
| 可选外部工具 | imagekit（Node，`/visuals` 出图）、GitHub/新闻源抓取脚本 |
| 质量工具 | pytest / pytest-asyncio / ruff / mypy（strict） |

## 3. 总体架构

单进程 `task-center serve` 内同时运行：

1. **Web/HTTP API（FastAPI）**：页面 + JSON API；
2. **进程内调度器（Scheduler）**：把到期任务 cron 转成 `queued` Run；
3. **进程内执行器（Executor）**：领取 queued Run，以 argv 子进程执行，采集日志/超时/取消/摘要；
4. **SQLite 数据库**：脚本、任务、定时、运行、链接、周计划、周总结的唯一持久化状态。

```text
                        ┌─────────────────────────────┐
                        │      task-center serve      │
                        │      （单进程 / 本机）        │
 Browser / CLI ──────►  │  FastAPI (页面 + /api/v1)     │
                        │        │                    │
                        │        ▼                    │
                        │  services/（用例编排层）       │
                        │   │       │        │        │
                        │   ▼       ▼        ▼        │
                        │ scheduler executor storage  │
                        │   │       │        │        │
                        │   ▼       ▼        ▼        │
                        │ SQLite  子进程 argv  日志文件   │
                        │ (var/task-center.db)         │
                        └─────────────────────────────┘
          scripts/（技术雷达抓取/周报/sync、Garmin 健康/跑步）为独立脚本，
          不进入服务进程，但可被 task-center 定时调用或写入结果目录。
```

### 依赖方向（AGENTS.md 约定）

```text
web / api / cli  →  services  →  storage / executor / parsing
scheduler        →  services
```

- 禁止在 Web/API/CLI 里直接写 SQL 或启动子进程；
- 业务规则集中在 `services/`，CLI、API、调度器、执行器共享；
- 数据库即状态：队列/运行状态以 SQLite 为准，内存只做可重建缓存/信号量。

## 4. 目录与模块

```text
task_center/
├── src/task_center/
│   ├── config.py / timeutil.py / weekutil.py / errors.py / ai.py / markdown.py
│   ├── parsing/        # 命令解析、--help 参数识别、模板/参数校验
│   ├── storage/        # SQLAlchemy 模型、SQLite 连接/迁移
│   ├── executor/       # 子进程执行、日志、超时、取消、摘要
│   ├── scheduler/      # 进程内 cron 调度器
│   ├── services/       # 用例编排（脚本/任务/运行/定时/文件/链接/结果/上传/周计划/周总结/可视化/健康）
│   ├── api/            # FastAPI app、JSON API、页面路由、请求/响应 schema
│   ├── web/            # Jinja2 模板 + static JS/CSS
│   └── cli/            # Typer CLI：init/serve/doctor/version/metrics/health/verify-week
├── scripts/            # 独立辅助工具：技术雷达 fetch/report/sync、health/garmin
├── docs/               # 设计文档（事实来源）
├── tests/              # unit / api（613 tests）
├── tech-radar.toml     # 技术雷达配置（本机覆盖 tech-radar.local.toml 忽略）
└── var/                # 运行时数据（数据库/日志/结果/上传，git 忽略）
```

### 4.1 `config.py`

- 读取当前目录 `task-center.toml`（`init` 生成）及环境变量覆盖；
- 配置分节：`[core]`、`[server]`、`[fs]`、`[executor]`、`[scheduler]`、`[artifacts]`、`[ai]`、`[visuals]`、`[health]`；
- `ensure_dirs()` 创建 `var/`、日志、上传/结果目录并设权限（如 0700）；`init_project()` 生成模板配置与目录结构。

### 4.2 `parsing/`（命令解析）

- 解析粘贴的 shell 命令：识别开头 `cd` 工作目录、解释器脚本（`python3 x.py` / `bash x.sh`）、`uv run`、脚本路径、固定选项、可变参数；
- `parsing/help.py` 可运行 `--help`（带超时/输出截断/允许根检查）辅助参数命名；
- 输出脚本定义：`executable`、`argv_template`、`params`、`cwd`、warnings；解析结果可审查后保存，不直接执行；
- 参数类型支持：文本、数字、开关、下拉、文件/目录选择、多值；支持默认值/必填/路径约束/历史参数。

### 4.3 `storage/`（数据库模型，schema v5）

SQLite 文件默认 `var/task-center.db`，异步 SQLAlchemy + WAL + 写锁串行化。

| 表 | 作用 | 关键字段 |
| --- | --- | --- |
| `schema_meta` | schema 版本元数据 | key/value |
| `scripts` | 脚本模板 | id、name、description、executable、argv_template(JSON)、params(JSON)、cwd、timeout_seconds、source_command、warnings、version、content_hash、archived_at、run_count |
| `tasks` | 任务（脚本+参数） | id、name、script_id、params(JSON)、archived_at、last_run_at、run_count |
| `task_schedules` | 任务定时 | task_id(PK)、cron、enabled、next_run_at、last_fire_at、last_error、allow_dangerous、success_policy、last_success_at |
| `links` | 报告链接代理/点击统计 | id、url、title、source、click_count、first/last_clicked_at（url+source 唯一） |
| `runs` | 执行记录 | id、script_id、task_id、script_snapshot/params/definition、argv、command_preview、cwd、status、时间戳、pid/exit_code/signal、error_type/message、stdout/stderr 路径与字节/行/截断、summary/summary_text、cancel_requested_at、requested_from |
| `planner_entries` | 周计划卡片 | id、entry_date、tag、start_time、end_time、content |
| `planner_summaries` | 周总结/父总结 | id、title、period_kind、period_start/end、parent_id、content、source、meta(JSON)（起止唯一） |
| `planner_meta` | 周计划元数据 | key/value/updated_at |

`Run.status`：`queued` → `running` → 终态 `success` / `failed` / `timed_out` / `cancelled` / `interrupted`。时间统一 UTC 存储/API，界面按配置时区显示（默认 `Asia/Shanghai`）。

### 4.4 `executor/`（执行器）

- 从数据库领取 `queued` Run（FIFO），受全局并发信号量与配置限制；
- `start_new_session=True` 以 argv 形式启动子进程（**不经过 shell**，无管道/通配符解释），`stdin=DEVNULL`、清理/最小化环境；
- 并发采集 stdout/stderr 写入 Run 日志文件，统计字节/行数，达到 `max_log_bytes` 后截断但继续排空管道；
- 处理超时（`timeout_seconds` → SIGTERM → `kill_grace` → SIGKILL）、取消（`cancel_requested_at`）、进程启动失败、非零退出；
- 生成执行摘要（`summary` / `summary_text`：成功/失败/超时/取消一行说明，rsync `--stats` 可提取文件数/大小/速度等）；
- 重启时恢复：未完成 Run 标记 `interrupted` 或按实现清理（不误报成功），queued 队列可恢复。

### 4.5 `scheduler/`（调度器）

- `scheduler/cron.py`：cron 表达式校验与下次时间计算（基于 croniter + 时区）；
- `scheduler/manager.py`：定时 tick（默认 5s，可配 `tick_seconds`），查询到期 `task_schedules`；
- 触发逻辑：到期的启用任务创建 `queued` Run；同任务已有运行中则跳过（避免重叠）；错过超过 `missed_grace_seconds`（默认 60s）**不补跑**，只推进下一次；
- 支持定时成功策略（`success_policy`，成功后暂停/维护策略）；失败/手动运行不暂停；
- 定时只在 `task-center serve` 运行时生效（无独立守护进程/系统 cron 依赖）。

### 4.6 `services/`（用例编排）

| 模块 | 职责 |
| --- | --- |
| `common.py` | 公共 dict 序列化、参数校验、非空校验等 |
| `scripts.py` | 创建/查询/修改/归档/复制脚本；规范化 cwd；内容 hash/version |
| `tasks.py` | 创建/查询/修改/归档/复制任务；解析脚本 cwd |
| `runs.py` | 创建运行（校验参数/并发/保存为任务）、预览命令、查询、取消、重跑、删除、日志、参数历史、dashboard 数据 |
| `schedules.py` | 任务 cron 增删改查、到期列表、原子领取、错过处理、成功策略更新/禁用 |
| `commands.py` | 调用解析器、`--help` 自省（异步子进程、超时/终止、允许根限制） |
| `fs.py` | 文件/目录选择器：只列路径/元数据（不读内容），限定 `[fs].allowed_roots`，可创建目录 |
| `links.py` | 链接校验/去重入库、点击计数、列表查询 |
| `artifacts.py` | 文件中心（`/artifacts`、`/artifacts/view`、`/artifacts/download`）：路径 realpath 限制在 `artifacts.roots` 与可读上传目录、扩展名/大小限制、Markdown/JSON 预览、二进制文档下载 |
| `results.py` | 「最新结果」：按当前/最近 ISO 周查找 `output/<week>/radar-<week>/` 分类文件头信息 |
| `uploads.py` | 文档上传：`.md/.markdown/.txt/.docx/.xlsx/.pptx/.pdf/.csv/.json/.html/.htm/.xml`，文本要求 UTF-8 与无 NUL、大小限制、原子写入 `artifacts.upload_dir`；二进制仅保存/下载 |
| `planner.py` | 周看板：条目 CRUD、移动日期、标签校验/chips、周视图、生成周总结 Markdown |
| `planner_metrics.py` | 从周计划内容提取运动/体重/工作天数等指标、冲突校验/人工指标覆盖 |
| `planner_summaries.py` | 周总结自动生成（上一周首次访问）、手动创建、树形父子总结、连续区间父总结、追加合并、AI 汇总/规则回退 |
| `visuals_scenes.py` / `weekly_visuals.py` | 最近 3–12 周指标 → imagekit 场景/PNG 缓存、失败降级 |
| `health.py` | Garmin 健康/跑步摘要渲染、周总结健康行/跑步动态行、历史追加/替换 |
| `health_runs.py` | Garmin 跑步活动列表/FIT 解析/按公里分段/周聚合/卡片机器块回写 |
| `ai.py`（顶层） | 可选 OpenAI-compatible AI 汇总调用（urllib + `asyncio.to_thread`），失败回退规则 |

### 4.7 `api/` 与 `web/`（Web/API 层）

- FastAPI `create_app(config)`：启动/关闭时管理 scheduler + executor；挂载 `/api/v1` 路由与页面路由；中间件做 Host/Origin 校验；
- 统一异常处理将 `AppError`（`errors.py`，带 code/context）映射为 JSON 错误；
- **JSON API（`/api/v1`）**：
  - `POST /commands/parse` 命令解析；
  - `/scripts` CRUD、archive、duplicate、`param-history`、`preview`、`/scripts/{id}/runs`；
  - `/tasks` CRUD、archive、duplicate、schedule（GET/PUT/DELETE）、`/tasks/{id}/runs`；
  - `/runs` 列表/详情、cancel、rerun、delete、`/runs/{id}/logs`；
  - `/fs/roots`、`/fs/list`、`/fs/mkdir`（受限文件选择）；
  - `/links` 创建/列表；
  - 其它健康/页面 API 由 app 路由提供。
- **页面路由**：管理页（`/scripts*`、`/tasks*`、`/runs*`，需 `--full`）、阅读/日常页（默认安全模式开放 `/results`、`/planner`、`/summaries`、`/visuals`、`/uploads`、`/artifacts`、`/links`、`/l/{id}` 等）；
- **web**：Jinja2 模板 + `static/` 原生 JS/CSS；无 Node/React 构建；CSP 禁止内联脚本，前端用 `textContent` 防 XSS。

### 4.8 `cli/`（Typer 命令）

```text
task-center version
task-center init [dir] [--force]          # 生成 task-center.toml 与 var/
task-center serve [--host] [--port] [--full] [--open/--no-open]
task-center doctor                       # 检查配置/目录/数据库/允许根/端口
task-center verify-week <week>           # 校验某 ISO 周周总结与指标
task-center metrics set <week> ...        # 设置周指标（体重/上班行程/工作天数）
task-center health append <week> ...     # 历史追加/更新健康数据到周总结
task-center health clean-markers <week>  # 清理周总结机器标记行
task-center health runs [--cn] [--from/--to] [--fixture] [--dry-run]
task-center health register-fetch-task    # 注册每周 Garmin 抓取定时任务
```

### 4.9 独立辅助工具 `scripts/`

技术雷达脚本与 Garmin 健康/跑步脚本**不进入服务进程**，可独立运行或由 Task Center 定时调用：

- `scripts/fetch/`：抓取 GitHub Trending、AI Index、稀土掘金、Hacker News、Product Hunt、知乎热榜、华尔街见闻、财联社、凤凰网、中指云房价、易车等（支持 `--no-proxy`、`.env` 代理、SSH SOCKS5 自动隧道）；
- `scripts/report_weekly.py`：生成周报总览 + 分类分册（`radar-<week>.md` / `radar-<week>/`），支持从 `var/radar-server/` 文件输入、历史抑制、分节、点击反馈、内容型 AI 摘要（失败回退规则）；
- `scripts/sync_radar.py` / `export_inputs.py`：服务器结果同步到本地（不复制 SQLite）；
- `scripts/health/`：Garmin 健康取数（睡眠/身体电量 7 天切片/训练状态/HRV，按天 JSON + ISO 周聚合）与跑步 FIT 动态解析（触地平衡/触地时间/垂直振幅/步幅，按公里分段、周聚合、回写周计划卡片机器块）。

## 5. 功能一览（按版本）

| 版本/模块 | 功能 |
| --- | --- |
| **v0.1.0 基础** | 命令粘贴解析为脚本；参数管理（文本/数字/开关/下拉/文件目录/多值）；Web UI 表单/命令预览/文件选择器；手动执行；历史参数复用；脚本归档/复制；任务保存/重跑；Run 详情（参数、argv、cwd、stdout/stderr、退出码、耗时、摘要） |
| **v0.1.1 导入增强** | 开头 `cd` 目录识别、解释器脚本识别、`uv run`、`--help` 辅助参数命名 |
| **v0.2.0 定时** | 任务级 5 段 cron、进程内调度器、下次运行时间显示；运行中跳过；超过 60s 错过不补跑；schema v2 |
| **v0.2.1 链接与结果** | `/l/{id}` 链接跳转代理 + 点击计数；`/links` 关注列表；`/artifacts` 文件中心（只读浏览结果目录，区分上传来源，二进制文档可下载）；schema v3 |
| **v0.2.2 安全阅读模式** | 默认只开放最新结果/周计划/周总结/文件中心/上传文档/链接代理；`--full` 显示管理页；`/results` 最新周结果回退；文档上传（`.md`/`.markdown`/`.txt`/`.docx`/`.xlsx`/`.pptx`/`.pdf`/`.csv`/`.json`/`.html`/`.htm`/`.xml`，路径/大小/UTF-8 校验） |
| **v0.3.0 定时成功策略** | 定时任务 `success_policy` / 成功后暂停策略；schema v4 |
| **v0.4.0 周计划与周总结** | 七列周看板；卡片 Markdown/层级 tag/时间段；标签筛选、周切换、双击就地编辑；每周首次访问自动生成上一周总结（可编辑/重生成）；父总结连续区间树形管理；追加合并（需 AI）；可选 OpenAI-compatible AI 汇总/失败回退；schema v5 |
| **v0.4.1 周数据可视化** | 独立 `/visuals`：最近 3–12 周体重×跑量 combo、按周分组训练次数 counts；imagekit 出图、哈希缓存/强制刷新/失败降级 |
| **Garmin 扩展** | 健康取数（睡眠/身体电量/训练状态/HRV）按天 JSON、ISO 周聚合、周总结健康行/历史追加/每周日 22:00 抓取；跑步 FIT 动态解析、按公里分段、周计划卡片回写、周总结跑步动态 |
| **技术雷达** | 多源抓取（榜单型/内容型/月度源）、SSH SOCKS5 代理、文件归档、周报 v2、分类分册、历史抑制、链接代理/点击反馈、服务器同步 |

## 6. 主要业务流程

### 6.1 脚本导入到首次运行

1. 用户在 Web `/scripts/import` 粘贴 shell 命令；
2. 后端 `commands.parse_with_fallback` 解析命令（可选运行 `--help` 识别参数），返回 executable / argv 模板 / 参数 / cwd / warnings；
3. 用户确认参数显示名/类型/默认值/必填/路径约束 → 保存为 Script；
4. 在 `/scripts/{id}/run` 打开自动生成表单，用文件选择器（受限根目录）或历史参数填空；
5. `POST /api/v1/scripts/{id}/preview` 预览命令 → `POST .../runs` 创建 `queued` Run（可同时保存为 Task）；
6. 执行器领取 Run，argv 子进程执行，写日志/摘要，更新状态；前端轮询/刷新查看 `/runs/{id}` 详情；
7. 可选：把当前参数存为 Task，之后在任务页一键重跑或配置 cron。

### 6.2 手动执行与执行生命周期

```text
queued ──► running ──► success / failed / timed_out / cancelled
                │
                └──► interrupted（进程/服务异常中断）
```

- 创建 Run 时做参数校验、并发检查（运行中冲突策略）、保存脚本/参数快照（definition/argv/command_preview/cwd）；
- 执行器获得并发许可后启动独立进程组；实时读 stdout/stderr 写日志并统计；
- 超时：`SIGTERM` → `kill_grace` → `SIGKILL`，状态 `timed_out`；
- 取消：`cancel` 请求终止进程组，状态 `cancelled`；
- 失败：非零退出、启动失败、错误分类；生成摘要；
- 重跑：复制旧 Run 参数创建新 Run；删除：清理 Run 及日志文件。

### 6.3 定时触发流程

1. `serve` 启动时启动 scheduler 和 executor（单进程共享事件循环）；
2. scheduler 每 `tick_seconds` 检查 `task_schedules.next_run_at <= now` 且启用；
3. 到期的任务检查是否运行中（跳过/不重复触发）、计算下次时间并推进；创建 `queued` Run（task 参数快照）；
4. 超过 `missed_grace_seconds` 的漏跑只推进下次时间不补跑；
5. executor 按队列执行；根据 `success_policy` 在任务成功后暂停/调整后续触发；
6. 重启时 queued/running 恢复规则：不会误报成功，未完成运行标记 interrupted。

### 6.4 安全阅读模式

- 默认 `serve`：只开放阅读/日常页面（最新结果、周计划、周总结、可视化、文件中心/上传文档、链接代理），管理页面返回 404；定时器/执行器仍照常工作；
- `serve --full`：开放脚本/任务/运行/导入等完整管理页面；
- 所有写入 API 校验 Host/Origin、拒绝 `Origin: null`；默认只绑定 `127.0.0.1`；无用户鉴权。

### 6.5 周计划 → 周总结 → 父总结

1. `/planner` 七列看板按周显示 `PlannerEntry`（date/tag/time/content）；支持拖拽/移动日期、标签 chip 筛选、选择周、双击就地编辑、Markdown 渲染；
2. `/planner/metrics` 记录周指标（体重、上班行程、工作天数等）；周内容可关联 `<!-- garmin:run -->` 机器块；
3. 每周首次访问 `/summaries` 自动确保上一周总结存在；`generate_weekly_summary` 按 tag 汇总卡片内容与指标（健康/Garmin 数据在有 weekly JSON 时自动附加）；
4. 总结可手动编辑、重新生成、删除；父总结只能从同级、已结束、无父总结的连续区间创建，详情以树形展示子总结；
5. 追加：把已结束相邻总结合并进父总结（开启 AI 时由 AI 合并，失败回退规则）；`verify-week` 校验总结与周指标一致性。

### 6.6 每周可视化 `/visuals`

1. 读取最近 3–12 周 planner metrics（`weight_kg`/运动次数等）；
2. `visuals_scenes.py` 生成 combos（体重×跑量）与 counts（按周分组）场景 JSON；
3. 调用外部 imagekit（Node 子进程）渲染 PNG 到 `output/visuals`，按指标哈希缓存；
4. `/visuals` 页面展示图片与数据表；「重新生成」强制刷新；渲染失败仅提示不影响数据表；图片访问路径做校验。

### 6.7 链接代理与文件中心

- 周报生成时把榜单外链写入 `/l/{id}`（按 url+source 去重入库）；访问 `/l/{id}` 计点击后 302 跳转真实 URL；`/links` 按来源/点击查看；
- `/results` 展示当前 ISO 周最新结果（找不到自动回退最近可用周），读取 `output/<week>/radar-<week>/` 分类 Markdown 头部信息；
- `/artifacts` 文件中心（「文件」Tab）只读浏览配置的 `artifacts.roots` 下文件与用户上传（扩展名/大小/realpath 限制，Markdown 渲染、文本/JSON 预览，列表区分上传来源）；`/uploads`（「上传」Tab）支持上传文档格式到独立 `upload_dir`，上传页保留表单与已上传列表。

### 6.8 Garmin 健康/跑步扩展（独立脚本 + CLI 集成）

- `scripts/health/fetch_garmin.py` / `fetch_prev_week.py`：使用 Garmin token 或 fixture 模式抓取睡眠、身体电量、训练状态、HRV，按天写 `var/health/daily`、按 ISO 周聚合 weekly；
- `task-center health append` 将健康行历史追加/替换到对应周总结；`health register-fetch-task` 注册每周日 22:00 的抓取任务；
- `health runs` 拉取 Garmin 跑步活动，下载/解析 FIT 获取跑步动态，按公里分段与周聚合，回写 `life/运动` 计划卡片机器块并将跑步动态加入周总结「本周数据」。

## 7. 配置摘要（`task-center.toml`）

| 节 | 关键项 | 说明 |
| --- | --- | --- |
| `[core]` | `data_dir`、`timezone` | 数据根目录（默认 `var`）、界面时区（默认 `Asia/Shanghai`） |
| `[server]` | `host`、`port`、`open_browser` | 默认 `127.0.0.1:8765` |
| `[fs]` | `allowed_roots` | 文件选择器允许根目录（默认家目录等，可加 `/Volumes` 等） |
| `[executor]` | `max_parallel`、`max_queue`、`default_timeout`、`kill_grace`、`shutdown_grace`、`max_log_bytes` | 并发/队列/超时/日志上限 |
| `[scheduler]` | `enabled`、`tick_seconds`、`batch_size`、`missed_grace_seconds` | 定时 tick/批量/漏跑宽限 |
| `[artifacts]` | `roots`、`upload_dir`、`max_preview_bytes`、`upload_max_bytes` | 文件中心只读根、文档上传目录与大小限制 |
| `[ai]` | `enabled`、`provider`、`base_url`、`model`、`api_key_env`、`timeout_seconds`、`max_input_chars`、`max_output_tokens`、`temperature`、`prompt_version` | 可选 AI 汇总（默认关闭，仅发送到显式配置端点；密钥只读 env） |
| `[visuals]` | `imagekit_path`、`output_dir` | `/visuals` 外部出图工具路径与输出目录（env 可覆盖） |
| `[health]` | 数据目录（默认 `var/health`） | Garmin 健康数据目录 |

## 8. 安全与运行约束

- **默认安全基线**：argv 执行、禁止 `shell=True`；命令模板由后端生成，前端只传参数值；默认仅绑定回环地址；mutating API 校验 Origin/Host、拒绝 `Origin: null`；Jinja 自动转义、CSP、无 CORS；
- **文件访问白名单**：fs 选择器只列元数据不读内容且限定 `allowed_roots`；文件中心只读 `artifacts.roots` 与可读上传目录；上传独立 `upload_dir`；均做 realpath/扩展名/大小/穿越/符号链接校验；
- **无鉴权**：单用户本机工具，不要直接暴露公网；长驻定时只在 `serve` 运行时生效；
- **不提交运行数据**：`var/`、`.venv/`、`.env`、SQLite、日志、个人配置不进入 git；
- **异步约定**：数据库/HTTP/子进程全 async，避免阻塞事件循环；子进程独立进程组清理；
- **SQLite**：WAL、`foreign_keys=ON`、`busy_timeout`、写操作串行化、SQL 参数化。

## 9. 开发与测试

```bash
uv sync --all-groups
uv run task-center version
uv run task-center serve --no-open --port 8876     # 默认安全阅读模式
uv run task-center serve --full --open             # 完整管理界面
uv run task-center doctor
uv run pytest                                      # 当前 613 tests
uv run ruff check .
uv run ruff format --check .
uv run mypy src scripts
```

- 设计先行：新功能/行为变更先更新 `docs/`，实现、测试、文档、路线图同步提交；
- 测试布局：`tests/unit/`（解析/执行/摘要/调度/链接/结果/上传/planner/visuals/health/tech_radar 等）与 `tests/api/`（ASGI 页面/API）；不访问真实网络，Garmin/技术雷达用 fixture；
- 代码约定：公开函数类型标注；领域异常放 `errors.py` 带 code；提交可用 Conventional Commits；`var/` 等运行数据禁止提交。

## 10. 当前限制与未实现（据文档/README）

- 运维类：gc、备份、通知、指标监控、鉴权/多用户、DAG/分布式未实现；
- 命令解析：复杂 Bash wrapper、AI 解析器（文档 12 已设计未实现）；任务不支持 shell 管道/重定向/变量/未引用通配符；暂不提供任务自定义 env UI；
- 调度：interval/condition、YAML manifest 触发器、自动重试尚未实现；仅任务级 cron；服务未运行时定时不生效，漏跑超过宽限不补跑；
- 可视化：`/visuals` 依赖外部 imagekit/Node；配置缺失时页面提示无法出图但不影响其它数据；
- Garmin 健康/跑步依赖 Garmin token/网络或 fixture；属独立脚本，不进入服务主进程；
- 技术雷达依赖外网抓取（支持代理/服务器同步）；部分来源为月度源或内容型；
- 服务无鉴权，默认回环地址，切勿直接暴露公网。
