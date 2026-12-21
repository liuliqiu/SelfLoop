# SelfLoop 基线核对表（回传规划输入 §0.3）

- 日期：2026-12-21（P0）
- 对应：[docs/planning/规划输入说明.md](规划输入说明.md) §0.3；本文件在 workspace 基线仓库中实际读代码/配置/测试后填写。
- 结论：仓库为旧 `task_center` 当前工作树复制而来的 SelfLoop 新项目仓库（保留 MIT LICENSE），当前仍等价 Task Center v0.4.0 基线；本次 P0 只新增文档与 README/AGENTS 顶部说明，未改 `src/task_center/`、测试、CLI、URL、配置键。

## 1. §0.3 核对表

| 核对项 | 规划输入假设 | 仓库实际 | 差异影响 |
|---|---|---|---|
| 仓库路径与 `main` 当前提交 | 未提供 | 新仓库：SelfLoop workspace（从旧 `/home/omar/code/task_center` 工作树复制；旧仓库 `main` 提交 `0a3e7c5`，工作树包含复制时未提交变更，如 Garmin 跑步/v0.4.1 等）。workspace 自身未带独立 git 历史（无本仓库提交），无法用本仓库 git 证明旧 main 状态；旧仓库保持运行不动 | 旧 main 状态以旧仓库为参考；P1 前不依赖本仓库 git 历史；旧仓库工作树变更需在后续正式迁移前在旧仓库整理提交（本任务不改旧仓库） |
| 包名、模块布局（`src/task_center/...`） | 见 §2 | 一致：`pyproject.toml` name `task-center`，version `0.4.0`，脚本入口 `task-center = task_center.cli:app`；`src/task_center/` 含 `config.py`、`timeutil.py`、`weekutil.py`、`errors.py`、`ai.py`、`markdown.py`、`__main__.py`、`parsing/`、`storage/`、`executor/`、`scheduler/`、`services/`、`api/`、`web/`、`cli/` | 无；P0 不重命名包/模块/CLI |
| 当前 schema 版本与迁移方式 | v5，见总览 | 一致：`storage/db.py` `SCHEMA_VERSION = "5"`；9 表：`schema_meta`、`scripts`、`tasks`、`task_schedules`、`links`、`runs`、`planner_entries`、`planner_summaries`、`planner_meta`。迁移方式为内联：`Database._init_schema()` 用 `Base.metadata.create_all` + `schema_meta.schema_version` 检查；v1/v2/v3 → 补 schedule 成功列并升 v5，v4 → 仅升版本（v5 只新增 planner 表由 create_all 建），其他版本报 `DatabaseError`；**无独立迁移框架、无 `plugin_migrations`** | P2 需引入 `plugin_migrations`（或最小迁移表）；P3 旧表适配需在此机制上做 |
| `services/planner_summaries.py` 是否直接引用 health / visuals / ai | 假设存在 | 实际（按文件 import 核对）：直接 `from task_center.ai import AiError, ParentSummaryAI`；`from task_center.services import health`；`from task_center.services.planner_metrics import (...)` 且 `planner_metrics.py` 自身 `from task_center.services import health`；`from task_center.services.planner import (...)`。**未直接 import visuals/weekly_visuals**。此外：`services/planner.py` import `planner_metrics`（`planner_metrics.resolve_week_metrics`、`render_week_data_section`，接收 `health_data` 参数）；`services/health_runs.py` import `planner` 并直接写 `PlannerEntry`（机器块回写）；`api/app.py` import `ai.build_parent_ai`；`services/weekly_visuals.py` import `planner, planner_metrics`；`cli/main.py` 引用 health/planner 等 | P1 改动范围：把 `planner_summaries` 对 `health`、`planner_metrics`（间接 health）、`ai` 的直接依赖改为 `ReviewSectionProvider` 贡献点；`health_runs` 写卡片改为贡献点/事件；`weekly_visuals` 读指标改为 provider；架构测试断言 `planner_summaries` 不 import health/visuals/planner_metrics |
| 调度器是否只接受 `Task` / `Run` | 假设是 | 一致：`scheduler/manager.py` `Scheduler(db, config, executor)`，tick 调 `schedules.list_due/claim_due`，按 `schedule.task_id` 调 `tasks.get_task_optional`，构造 `queued` Run；同任务运行中跳过；missed_grace 不补跑；成功后按 `success_policy` 调 `schedules.record_scheduled_success`。**无 JobHandler/插件 handler 概念**，`scheduler/cron.py` 只做 cron 解析/next_run | 可自然承载 `JobHandler`：P1 把到期触发改为调用 handler（默认 `automation.argv` 保持现行为）；queued/running 语义与 Run 状态机保持不变 |
| 配置键结构 `[ai]`、`[visuals]`、`[health]` | 见总览 §7 | 一致：`config.py` 的 `Config` 字段与 TOML 分节 `[core]`（`data_dir`、`timezone`、`log_level`）、`[server]`（`host/port/open_browser`）、`[fs]`（`allowed_roots`）、`[executor]`、`[scheduler]`、`[artifacts]`、`[ai]`（`AiConfig`：enabled/provider/base_url/model/api_key_env/timeout_seconds/max_input_chars/max_output_tokens/temperature/prompt_version，默认 `enabled=False`）、`[visuals]`（`VisualsConfig`：imagekit_path/output_dir）、`[health]`（`HealthConfig`：data_dir，默认 `var/health`）。另有 `safe_mode`（默认 True，`serve --full` 关闭） | P2 迁移 `[ai]`→AI Gateway、`[visuals]/[health]`→`[plugins.*]` 需保留旧键兼容；D4 默认开启 AI 与旧默认关闭需迁移提示 |
| 测试数量与目录结构 | 613 tests，`tests/unit` + `tests/api` | 测试文件 55 个（`tests/unit/` 52 个含 `test_tech_radar_*` 等 + `tests/api/` 3 个：`test_api.py`、`test_planner_pages.py`、`test_visuals_pages.py`）；静态 `def test_` 计数 571（含参数化用例后总收集数预期约 613，以 pytest 实际收集为准，见本文 §3 验证记录；AGENTS.md/总览均记载 613） | 回归基线以 `uv run pytest -q` 实际结果为准；P0 不改测试 |
| CLI 命令清单 | 见总览 §4.8 | 一致：Typer app `task-center`：`version`、`init [dir] [--force]`、`serve [--host/--port/--full/--open/--no-open]`（`--full` 设 `safe_mode=False`）、`doctor`、`verify-week <week>`；子命令组 `metrics set`；`health append`、`health clean-markers`、`health runs`、`health register-fetch-task` | 旧 CLI 保留；后续只增 `plugin` 等子命令；`--full` 迁移期保留，认证就绪后由登录替代（ADR-005） |
| 现有 Web 页面与导航 | 见总览 §4.7 | 一致：页面/模板 28 个（`base`、`dashboard`、`scripts*`、`import`、`tasks*`、`runs*`、`run_*`、`planner*`、`summaries`、`summary_*`、`visuals`、`uploads`、`links`、`artifacts*`、`results`、`error` 等）；JSON API `/api/v1`：`/commands/parse`、`/scripts*`、`/tasks*`（含 schedule）、`/runs*`（含 cancel/rerun/delete/logs）、`/fs/*`、`/links`；`/health`；`safe_mode` 时按路径白名单放行阅读页，管理页 404；默认无鉴权（仅 Host/Origin 校验、回环绑定） | UI 槽位（UISlot）需覆盖导航、首页卡片、复盘页区块、设置页；P0 不新增页面 |
| 是否存在 `docs/adr/` 目录 | 未知 | 仓库实际**没有** `docs/adr/`（本次 P0 新建并写入 ADR-001~ADR-006）；`docs/` 下为旧设计文档 `01`–`21`、`README.md`、`task-center-overview.md` 与 `planning/`（4 份规划输入：规划输入说明、task-center-overview、简化版 v2、SVG 架构图生成规范） | ADR 为 SelfLoop 新决策事实来源；与旧 `docs/01–21` 冲突时以 `docs/adr/` 与 `docs/glossary.md` 为准 |
| 许可证 / 开源状态 | 未确认 | 仓库根已有 **MIT LICENSE**（Copyright (c) 2026 Liu Liqiu），README 末尾旧“许可证 待定”未同步（本次已在 README 顶部补充 MIT 定位说明，未删除旧正文）；无 CONTRIBUTING/CI 配置；`pyproject.toml` 含个人邮箱与作者名；`tech-radar.toml` 有个人相对/绝对路径（`home = "var/radar"`、`remote_home = "~/code/task_center/var/radar/"`）；`samples/weekly-visuals/` 有示例 PNG；`.env.example` 仅占位符 | 开源范围见 `docs/open-source-scope.md`；个人配置/路径/邮箱在 P5 开源打包前需清理或示例化 |

## 2. 差异清单与影响

| # | 差异/发现 | 影响 | 建议 |
|---|---|---|---|
| 1 | 规划输入称“现状假设需核对”；仓库实际与总览基本一致，但 `planner_summaries` 未直接 import visuals（只经 `health`、`planner_metrics`、`planner`、`ai`）；visuals 通过 `weekly_visuals → planner/planner_metrics` 间接依赖 planner；`health_runs` 直接 import `planner` 并写 `PlannerEntry` | P1 解耦范围需包含 `planner_metrics`（其 import health）、`weekly_visuals`、`health_runs`，不只是 `planner_summaries` | P1 先定义 `ReviewSectionProvider`，把健康/跑步/指标区块改为 provider；架构测试覆盖这几个模块 |
| 2 | 无独立 schema 迁移框架与 `plugin_migrations`，仅内联版本检查 | P2 插件迁移登记需新增最小迁移机制；P3 旧表适配需在不破坏 v5 读取的前提下进行 | P2 设计最小 `plugin_migrations`；迁移前备份 `var/` |
| 3 | 旧 `docs/` 无 `docs/adr/`，README 许可证“待定”与 MIT LICENSE 不一致 | 新决策事实来源需显式建立 | 本次新增 ADR-001~006、glossary、open-source-scope、migration-strategy；README 顶部说明 MIT |
| 4 | 无账号/鉴权/归属字段；旧数据无 `owner_id`/`actor_id`；`safe_mode`/`--full` 是路径白名单而非权限模型 | 多用户与 AI 空间（ADR-004/005）需 P2 引入表与列并迁移旧数据 | 按 `docs/migration-strategy.md`：默认人类账号空间、旧表补列、读旧写新、双写窗口与回滚 |
| 5 | 配置中个人路径/个人配置：`tech-radar.toml` 的 `remote_home = "~/code/task_center/var/radar/"`（指向旧仓库），`health.data_dir` 默认 `var/health`，`visuals.imagekit_path` 默认 `~/code/ai_image`；`.env.example` 有占位符密钥 | 开源前需清理/示例化个人路径；旧路径语义在迁移时需映射到空间目录 | P5 清理；P2 文件按空间目录时保留兼容读取 |
| 6 | 测试文件 571 个静态 `def test_`（含参数化后预计 ~613）；AGENTS/总览写 613；本环境尚未跑 pytest | 基线以实际 pytest 收集/通过数为准 | 见 §3 验证记录；若基线环境失败如实记录，不删测试 |
| 7 | 规划输入提到 `task-center serve` 进程内调度器只接 `Task`/`Run`；`scheduler/manager.py` 构造 Run 并依赖 `tasks.get_task_optional`/`schedules.*` | P1 改 handler 时需保持现有 Run 生命周期/状态机与成功策略不变 | P1 默认 handler `automation.argv` 行为等价回归 |
| 8 | workspace 为新项目复制目录，未检出新仓库 git 历史；旧仓库 `/home/omar/code/task_center` 保持运行 | 无法在本仓库验证旧 main commit `0a3e7c5` 与工作树差异；本任务不改旧仓库、不提交 | 正式迁移前在旧仓库整理提交；新仓库首次提交由维护者完成 |
| 9 | `scripts/` 含技术雷达与 Garmin 独立工具，仍有个人来源/主机配置与 fixture 数据；`tests/unit/fixtures/` 为合成/录制 fixture | 开源时需确认 fixture 不含真实个人数据 | P5 开源范围检查；本文件记录为待核对项 |
| 10 | 运行时数据检查：workspace 根无 `.env`、无 `*.db`/`*.sqlite*`、无 `*.log`、无 `.pytest_cache`/`.mypy_cache`/`.ruff_cache`/`.venv` 等缓存目录；仅有 `.env.example` 占位符；`.gitignore` 保留 `var/`、`output/`、`.env*`（除 `.env.example`）、`task-center.local.toml`、`tech-radar.local.toml`、Garmin token、缓存规则，未删除旧规则 | 符合“不提交运行数据/密钥”要求 | P0 无需改 `.gitignore` |

## 3. 验证记录（本 P0 任务）

- 运行一次：`uv sync --all-groups && uv run pytest -q`、`uv run ruff check .`、`uv run ruff format --check .`、`uv run mypy src scripts`。
- 结果：
  - `uv run pytest -q`：**613 passed**（20.45s，与预期一致）；
  - `uv run ruff check .`：All checks passed；
  - `uv run ruff format --check .`：首次发现 `docs/planning/SVG架构图生成规范与改造指南.md` 的 Python 代码块少一个空行（ruff 会检查 Markdown 中 ```python 代码块），补一个空行后 220 files already formatted；
  - `uv run mypy src scripts`：Success: no issues found in 122 source files。
- 文档格式：新增文档全部为中文 Markdown；未改 Python 源码、未删测试、未改包名/模块/CLI/URL/配置键。
- 基线清理确认：workspace 内无 `.env`（仅 `.env.example` 占位符）、无 SQLite/日志/缓存目录；`.gitignore` 原有规则全部保留（`var/`、`output/`、`.venv/`、缓存、`.env*` 除 `.env.example`、本地 toml、Garmin token）。
