# ADR-002：插件 SPI、贡献点集合与启停隔离

- 状态：已接受（P0/P1 最小缝已落地；P2A 插件运行时已落地，见 §2.10）
- 日期：2026-12-21
- 相关：[ADR-001](ADR-001-domain-boundaries.md)、[ADR-008](ADR-008-plugin-ownership-and-dependencies.md)、[docs/planning/规划输入说明.md](../planning/规划输入说明.md) §4.4–§4.7、§12.2–§12.3

## 1. 背景

旧 Task Center 没有插件接入点：个人功能直接改核心代码与配置；没有生命周期、没有迁移归属、没有贡献点、没有失败隔离。规划确定第一批 SPI 固定为 6–8 个，不贪多；不把“插件运行时”本身做成新的复杂度来源。

## 2. 决策

### 2.1 插件清单 `PluginManifest`

插件通过清单声明自己，P0 只约定最小字段：

```toml
[plugin]
id = "review"                 # 全局唯一；小写字母/数字/下划线
name = "周期复盘"
version = "0.1.0"
api_version = "1"             # 声明兼容的内核 SPI 主版本
entrypoint = "task_center_review.plugin:Plugin"
requires = ["capture>=1.0", "ai>=1.0"]

[plugin.capabilities]         # 声明与审计用途，不是沙箱边界
storage = true
ui = true
ai = true

[plugin.contributions]
job_handlers = ["review.prepare_weekly", "review.rollup"]
capture_sources = []
review_sections = ["review.intent", "review.input", "review.output", "review.change"]
ai_tools = ["review.draft", "review.quiz"]
prompt_providers = ["review.weekly-prompts"]
ui_slots = ["nav.review", "review.sections"]
api_routes = []
cli_commands = ["review"]
config_schema = "review"
  # 落地：P2 的 PluginManifest.config_schema 为声明式表（[plugin.config_schema.<key>]），
  # 设置中心「配置」Tab 按其渲染/校验并保存到 plugins-state.json configs（热应用）。
```

- `id` 全局唯一；`version` 使用 semver；`api_version` 为内核 SPI 版本（最小版为 `"1"`）。
- 内核提供 `PluginRegistry` 读取/校验清单；缺少 `id`/`version`/`api_version`/`entrypoint`、`api_version` 不兼容、`requires` 不满足时拒绝加载并记录原因。
- 配置放 `[plugins.<id>]`，由插件的 `ConfigSchema`（Pydantic model）校验；旧 `[visuals]`、`[health]` 键在迁移期保持可用或给出迁移提示（P2）。

### 2.2 贡献点集合（最小版）

每个贡献点是一个版本化 Protocol，`api_version = 1`：

| 贡献点 | 协议（示意） | 当前/规划提供方 |
| --- | --- | --- |
| `JobHandler` | `async def run(ctx: JobContext) -> JobResult` | `automation.argv`、`garmin.fetch_weekly`、`review.prepare_weekly`、`tech_radar.fetch` |
| `CaptureSource` | `async def poll(ctx) -> list[Capture]` | garmin、tech-radar、link click、uploads、run 输出 |
| `ReviewSectionProvider` | `async def section(ctx) -> ReviewSection`（id、标题、正文、顺序、来源引用、是否允许 AI 改写） | garmin 健康区块/跑步动态、tech-radar 链接区块、visuals 指标区块 |
| `AITool` | JSON schema + handler + 读/写权限 | `review.draft`、`review.quiz`、`capture.classify` |
| `PromptProvider` | `id` + `version` + 模板/变量 | review 复盘提示词、assistant 系统提示词 |
| `UISlot` | 导航 / 首页卡片 / 复盘页区块 / 设置页插槽 | visuals 卡片、garmin 设置、assistant 面板 |
| `APIRoute` | `APIRouter` 挂载 | `health`、`visuals`、`links`（迁移期） |
| `CLICommand` | Typer 子命令挂载 | `health`、`metrics`、`plugin` |
| `ConfigSchema` | 插件配置 Pydantic model | `[plugins.garmin]`、`[plugins.review]` |

约定：

- 每个扩展点有最小版本化接口（`api_version = 1`），插件在清单里声明兼容范围；
- 贡献点即契约：卸载提供方后消费方降级（不显示对应 section/slot），不崩溃；
- `JobHandler` 与 `AITool` 只通过公开服务接口读写数据，不能直接写 SQL、不能直接起子进程；
- P1 先落地 `ReviewSectionProvider` 与 `JobHandler` 两个，验证边界后再补其余。

### 2.3 发现方式

- **entry points**：在插件包 `pyproject.toml` 声明 `[project.entry-points."task_center.plugins"]`；
- **本地 `plugins/` 目录**：数据目录/仓库根下的 `plugins/<id>/` 显式声明启用（清单文件 + 入口模块）；
- **Web 不做任意插件一键安装**；所有插件必须显式启用；
- 发现后按 `requires` 做依赖排序，缺失依赖或环依赖则拒绝加载。

### 2.4 启停与生命周期

- 生命周期：发现 → 校验清单 → 依赖排序 → 迁移登记 → 注册贡献点 → 启用；停止时按逆序注销。
- 启用/禁用由配置 `[plugins.<id>].enabled`（默认按清单/显式启用）控制；P2 提供 `task-center plugin list/enable/disable/info` 与对应 API（可先只做 list/disable）。
- **卸载**：删除插件后核心可启动、页面降级、核心测试通过；插件表可保留（孤儿数据只读）或显式导出/清理。
- 内核维护 `plugin_migrations` 表记录每个插件的迁移版本；迁移失败时禁用该插件。

### 2.5 失败隔离

- 加载失败（清单非法、entry point 导入失败、依赖缺失）→ 记录原因、禁用该插件、服务继续启动；
- 迁移失败 → 禁用插件、保留旧数据、`doctor` 给出修复建议；
- 运行时失败（贡献点抛异常）→ 捕获并记录，对应 section/slot 降级/隐藏；不得拖垮服务或回滚其他插件；
- `doctor` 输出插件状态、禁用原因与修复建议；
- 事件订阅者在异常时被隔离（记录并继续）。

### 2.6 不宣称沙箱

**进程内 Python 插件是受信任代码。** `capabilities` 声明仅用于审计与展示，不构成权限边界；插件可以访问进程内一切资源。不受信任的扩展未来走子进程/独立服务（不在本 ADR 范围）。文档与 UI 中不得把 `capabilities` 描述为“沙箱”或“安全隔离”。

### 2.7 P1 落地：`ReviewSectionProvider`（最小缝）

- 模块：`task_center.review_sections`（无循环依赖，可独立导入）。
  - `ReviewSection`：`id`、`title`、`content`、`order`、`source_refs`、`allow_ai_rewrite`；
  - `ReviewContext`：`week`、`start`、`end`、`config`、`data_dir`、`payload`、`entries`、`metrics`；
  - `ReviewSectionProvider` Protocol：`async def section(ctx) -> ReviewSection | list[ReviewSection] | None`；
  - 注册 API：`register_review_section_provider`、`get_review_section_providers`、`clear_review_section_providers`、`reset_review_section_providers`、`collect_review_sections`、`strip_review_sections`。
- 默认内置 provider：`task_center.services.review_health.HealthReviewSectionProvider`，只负责把现有 Garmin 健康/跑步动态渲染为 `garmin.health` section，输出行内容、顺序、格式与旧版周总结一致；同时实现 `strip_managed_content` 供父总结/追加流程剥离健康块。
- 周总结 `services/planner_summaries.py` 不再直接依赖 `services.health`，只通过 `review_sections` 收集区块；无 provider（例如 `clear_review_section_providers()`）时优雅降级，仍生成 `## 本周数据` 但不含健康/跑步行。provider 抛异常时记录日志并跳过，不拖垮周总结。
- 禁用方式：测试/嵌入式可通过 `clear_review_section_providers()` 禁用到下次 `reset_review_section_providers()`；调用 `reset_review_section_providers()` 恢复默认内置 provider。现有配置键、URL、CLI 不变。

### 2.8 P1 落地：`JobHandler`（最小缝）

- 模块：`task_center.jobs`（无循环依赖，可独立导入）。
  - `JobContext` dataclass：`job_id`、`handler_id`、`task_id`、`script_id`、`cron`、`scheduled_for`、`next_run_at`、`trigger_time`、`timezone`、`allow_dangerous`、`last_fire_at`，以及 `db`、`config`、`executor`、`task`、`script`、`schedule` 上下文引用；
  - `JobResult` dataclass：`status`（`success`/`skipped`/`error`）、`outcome`、`run_id`、`message`、`disable_schedule`；
  - `JobHandler` Protocol：`async def run(ctx: JobContext) -> JobResult`；
  - `JobHandlerRegistry`：`register(handler_id, handler)`、`get`、`list`、`clear`、`reset`；模块级 API 为 `register_job_handler`、`get_job_handler`、`list_job_handlers`、`clear_job_handlers`、`reset_job_handlers`。
- 默认内置 handler：`automation.argv`（`AutomationArgvJobHandler`），调用公开 `runs.has_active_task` / `runs.create_run` 服务，保持现有 Task 定时行为：`requested_from="schedule"`、运行中跳过、`allow_dangerous` 确认、队列满/被拒绝/未知异常的既有错误与禁用语义、成功后 `record_success` 与日志完全一致。
- 调度器（`scheduler/manager.py`）不再直接创建 Run：tick 解析到期 schedule → 构造 `JobContext` → 通过 `handler_id_for_schedule(schedule)` 取 handler（默认为 `automation.argv`；当前不改数据库 schema，schedule 对象可选暴露 `handler_id` 字段即可覆盖）→ 调用 `handler.run(ctx)` → 按 `JobResult` 应用现有的成功/跳过/错误/禁用策略。未知 handler id 记录错误并禁用该 schedule；handler 抛异常被捕获，不拖垮 tick，并按既有“调度内部错误”语义处理。
- 未来插件接入：在插件 `contributions.job_handlers` 中声明 handler id，启动时调用 `register_job_handler(handler_id, handler_instance)`；handler 只通过公开服务接口读写数据，不直接写 SQL/起子进程。现有 Task cron 配置、URL、CLI、状态机与 queued/running/executor 逻辑均不变。

### 2.9 P2 起步落地：最小清单/注册表骨架

- 模块：`task_center.plugins`（无循环依赖，可独立导入）：
  - `PluginManifest`：`id`（kebab-case）、`name`、`version`（semver）、`api_version`（当前兼容 `"1"`）、`description?`、`entrypoint?`/`module?`、`requires?`（`id` 或 `id>=x.y` 简单约束）、`capabilities?`（布尔/嵌套表，仅展示审计）、`contributions?`（表或数组，原样保留）、`enabled?`；构造与 `from_mapping()` 均校验；接受 `[plugin]` 表或扁平写法。
  - `PluginRegistry`：`discover()` 扫描本地 `plugins/<id>/plugin.toml`、`plugins/*.toml` 与 `importlib.metadata.entry_points(group="task_center.plugins")`；校验清单、检查 `requires`（缺失/禁用/版本不满足/环）、依赖排序、按配置启用/禁用、失败隔离；提供 `list()`/`get()`/`errors()`/`register()`/`set_enabled()`；`load_plugins(config)` 便捷函数。
  - 配置 `[plugins]`：可选 `enabled` 白名单、`disabled` 列表、`[plugins.<id>].enabled` 覆盖；env `TASK_CENTER_PLUGINS_ENABLED`/`TASK_CENTER_PLUGINS_DISABLED`（逗号分隔）；缺省保持旧行为。
  - CLI：`task-center plugin list [--json]`、`task-center plugin info <id> [--json]`、`plugin enable/disable <id>`（仅当前内存态并提示配置写法）；`doctor` 输出插件统计、错误与禁用提示，无插件时正常。
- 边界：本地清单只解析不导入插件代码；entry point 仅解析清单对象；不迁移/不自动挂载贡献点/不宣称沙箱/不从 Web 安装。详见 [docs/plugins.md](../plugins.md)。

### 2.10 P2A 落地：插件运行时、贡献点、事件总线与迁移登记

- 模块 `task_center.plugin_runtime`：`PluginRuntime`、`PluginContext`、`MigrationRegistry`、`load_runtime`。
  - 真实加载本地 `plugins/<id>/plugin.toml` + 相邻 `plugin.py`（相对路径或点分模块）与 entry points（group `task_center.plugins`，支持返回 manifest 对象或带 manifest/register 的类/实例）；无入口代码的清单保持 `loaded: false`。
  - 生命周期：`register(ctx)`（同步推荐；awaitable best-effort），可选 `unload()`/`shutdown()`；启用/禁用/卸载时撤销全部贡献点。
  - 贡献点：`register_job_handler`（接入 `jobs` registry，scheduler 直接调用）、`register_review_section_provider`（接入 `review_sections`，参与周总结）、`register_cli_command`（`task-center` 动态子命令，禁用后消失）、`register_api_router`/`register_api_route`（挂载到 FastAPI app，禁用后 404）、`register_ui_slot`（`nav` 槽位渲染到 `base.html`，其它槽位可查询）、`subscribe_event`/`emit_event`（自动取消订阅）、`register_migration`。所有贡献点带 `plugin_id` 所有权；重复/冲突记录错误并跳过。
  - 失败隔离：坏清单、坏模块、`register` 抛错、迁移登记失败均记录并禁用该插件，不影响其他插件与核心启动。
- 事件总线 `task_center.services.events`：`EventBus`（subscribe/emit/unsubscribe/unsubscribe_owner/errors）、模块级 `get_event_bus`/`subscribe_event`/`emit_event`/`clear_event_bus`；同步/async 回调兼容，订阅者异常隔离记录。内核发出 `plugin.loaded/unloaded`、`request.created/status_changed/delivered`、`delivery.created`。
- 迁移登记：新增 `plugin_migrations(plugin_id, version, applied_at, note)` 表（`create_all` 自动兼容旧库，无需提升 `schema_version`）；加载启用插件时登记清单版本与插件声明的迁移版本；`apply_migrations` 幂等，重复启动跳过。
- 启停：`PluginsConfig.state_overrides` 读取 `<data_dir>/plugins-state.json`（CLI `plugin enable/disable` 写入，最高优先级，兼容旧配置）；`PluginRegistry` 记录 `loaded`/`entry_point_name` 并支持 `mark_loaded`/`mark_failed`。`create_app` 构造时加载启用插件，lifespan 内打开 DB 后登记迁移并在关闭时卸载；CLI 惰性加载启用插件命令并感知状态变化。
- CLI/doctor：`plugin list/info` 显示真实 `status`/`loaded`/`error` 与运行时贡献；`plugin enable/disable` 持久化；`doctor` 显示已加载/错误/禁用插件与提示。
- 示例：`plugins/example` 更新为可加载插件（JobHandler/ReviewSectionProvider/CLI/API/UI/Event）。文档见 [docs/plugins.md](../plugins.md)。
- 边界：不宣称沙箱；不提供 Web 安装；不拆现有模块为独立插件包。

### 2.11 P2D 落地：一方插件 review / capture / assistant 脚手架

- `plugins/review/`（默认启用）：把周期复盘领域入口抽为真实一方插件。`plugins/review/pages.py` 承载旧 `/planner*`、`/summaries*` 页面路由，`plugins/review/period_pages.py` 承载 `/periods*` 新周期页面（周期首页/复盘/收件箱入口/日历/补课）（`plugin.py` 通过 `ctx.register_api_router` 挂载）；`plugins/review/cli.py` 提供 `metrics`（`metrics set`）、`verify-week` 与 `review`（`prepare`/`status`/`confirm`/`skip`）CLI 命令（`ctx.register_cli_command`；CLI 运行时支持 Typer 子命令组）；`ctx.register_ui_slot("nav", ...)` 注册本周期/周期日历/补课/周计划/周总结导航。核心 `api/app.py` 不再定义或直接导入 review 路由，`cli/main.py` 不再硬编码 `metrics_app`/`verify_week`/`review`；`services/planner*.py`、`services/periods.py`、`services/reviews.py` 保留在 core 作兼容导入与领域服务，`review_sections.py` 仍是 kernel SPI。启用时 `/periods*` 与旧 `/planner*` `/summaries*` 页面、`review`/`metrics`/`verify-week` CLI、URL/行为/owner 隔离不变；禁用/卸载后核心启动、登录、health、plugins、requests、deliveries、automation 正常，`/periods*` `/planner*` `/summaries*` 404，导航不显示对应入口，CLI 命令消失；重新启用恢复。
- `plugins/capture/`（默认启用，P3A/P3B 已落地真实实现）：真实收件箱页面 `/capture`（作为「智能体」页组第四个 Tab「收件箱」，不注册独立侧边栏导航项）、API `/api/v1/plugins/capture/info`、`capture.poll` JobHandler；提供捕获 CRUD/归档/关联周期/转证据入口（页面路由 `plugins/capture/pages.py`），领域服务 `services/captures.py` 等保留在 core。AI 分类建议由 P4B 工作流（`services/ai_workflows/` 包门面 `__init__.py`，经 AI Gateway）提供，只写建议不自动改写。
- `plugins/assistant/`（默认启用，P4A/P4B 已落地真实实现）：`/assistant` 说明页、`/ai/audit` AI 状态/审计/反馈页（含 `POST /ai/feedback`）、只读 `/api/v1/plugins/assistant/info`、导航（助手）。AI Gateway（`task_center.ai_gateway`）与 AI 工作流（`services/ai_workflows/` 包门面 `__init__.py`）由内核提供，插件页面只读展示/记录反馈，不直接调用真实 AI。
- 架构守卫：测试断言 `api/app.py` 不含 review 页面路由/导入、`cli/main.py` 不含 review CLI 硬编码；禁用 review/capture/assistant 时核心可启动且领域页面 404；review/capture/assistant 加载、贡献、卸载、失败隔离均有测试；`plugin list` 包含全部内置插件。文档见 [docs/plugins.md](../plugins.md)。

### 2.12 P5A 落地：个人/集成插件抽离与禁用降级

- `plugins/garmin/`（默认启用）：个人/集成插件，贡献 `health` CLI（`append`/`clean-markers`/`runs`/`register-fetch-task`）与 `garmin.health` `ReviewSectionProvider`；Garmin SDK 在取数路径惰性导入，核心启动与测试不依赖 token/个人数据。禁用/卸载后 `health` CLI 消失、周总结仍生成但无健康/跑步行。
- `plugins/health-review/`（默认启用）：独立旧布局/兼容区块，注册 `garmin.health` `ReviewSectionProvider`；当发现 `garmin` 插件（无论启用或禁用）时让位不注册，使 `garmin` 成为唯一健康区块来源；仅在仅安装该插件的旧布局/测试中注册。
- `plugins/visuals/`（默认启用）：个人插件，贡献 `/visuals`、`POST /visuals/refresh`、`/visuals/image/{path}` 页面/路由与导航（可视化）；可选 imagekit 外部工具仅在出图时调用，不配置也能启动。
- `plugins/tech-radar/`（默认启用）：个人/集成插件，贡献 `/results` `/links` `/l/{id}` 页面/代理路由、`POST|GET /api/v1/links` API、`tech-radar` CLI 与导航（最新结果/链接）；`scripts/tech_radar`、`scripts/fetch` 外部抓取工具仍独立运行，不被服务核心导入。
- 禁用降级：以上个人/集成插件均可用 `[plugins] disabled` 或 `task-center plugin disable <id>` 禁用；禁用/卸载后对应页面 404、导航/CLI/API 撤销，核心登录/health/plugins/requests/deliveries/automation/review 等正常启动。
- 当前三方分类：内核；core 仓库默认启用的一方通用插件（automation/review/capture/assistant）；个人/集成插件（garmin/health-review/visuals/tech-radar，可禁用/卸载）。不存在尚未迁出的个人运行时模块。

### 2.13 issue #6 落地：周期中心 Tab 与内核设置框架（`settings_section` SPI）

- **周期入口收敛**：`plugins/review/plugin.py` 只注册 1 条 `nav`（「周期」→ `/periods`），`base.html` 对 `/periods/*` `/planner*` `/summaries*` 页面统一 `page='periods'` 高亮「周期」；review 页面中时间线/补课/周计划/周总结共享 `period_tabs.html` 五个 Tab（本周期/时间线/补课/周计划/周总结），旧 URL 仍直接可访问（200），`/periods?tab=timeline|catchup|planner|summaries` 以 303 跳转对应旧 URL；`/periods/calendar` 不再包含多年块创建与边界归属表单（迁移至设置页）。
- **内核设置框架**：新增 admin-only `GET /settings`（非 admin 403，未登录走既有登录跳转）与 `settings.html`；`build_context` 增加 `plugin_settings_entries = runtime.ui_slot_entries("settings_section")`（随插件加载/卸载热生效）；侧边栏对 admin 显示「设置」入口。设置页仅提供插件贡献 Tab 与空态，不伪造插件/账号/模型配置（issue #3/#5 另做）。
- **review 设置 Tab**：review 插件注册 `settings_section`（「周期」→ `/settings/periods`，`widget: "tab"`），新增 `plugins/review/settings_pages.py`（GET/POST，admin only；禁用后路由 404）与 `settings_periods.html`：多年块列表/新建/删除（`periods.delete_multi_year_period` 校验 owner/kind，有 Review/计划项数据时拒绝并提示，删除时清理关联边界决定并解绑子周期）、边界归属决定（复用 `set_boundary_decision`/`delete_boundary_decision`/`list_boundary_decisions`，旧 `/periods/calendar/boundary*` POST 保留兼容）、复盘节奏只读展示（`review_cadence` 常量与本周 rhythm 示例）。设置路由只操作 admin 自己空间，不接受 `owner_id`。
- 文档：`docs/plugins.md` 补充 `settings_section` 注册示例与 admin 权限说明；README 描述 `/settings` 与设置里的「周期」Tab。

### 2.14 issue #14 + #19 落地：自描述所有权声明与冲突让位（见 ADR-008）

- 清单新增可选字段 `provides` / `consumes` / `conflicts_with`（artifact id 约定 `kind:id`；非空字符串数组、无重复；`conflicts_with` 为 kebab-case 插件 id、不含自身）；旧清单缺省为空，向后兼容。
- 注册表据此计算 artifact owner 表、报告 `duplicate_artifact`（两个启用插件提供同一 artifact）与 `conflict_shadowed`（`conflicts_with` 声明式让位，`PluginRecord.conflict_reason = "conflict_with:<blocker>"`，不加载/不注册贡献点）；`plugin list`/`plugin info [--graph]`/`doctor`/`/settings/plugins` 展示关系与冲突。
- `plugins/health-review/plugin.py` 移除 `_garmin_discovered()` 特例，改由 `conflicts_with = ["garmin"]` 驱动；`garmin` 禁用/不存在时 `health-review` 正常加载注册，热启停同步切换 owner。
- 内置 owner 表与冲突/让位规则见 [ADR-008](ADR-008-plugin-ownership-and-dependencies.md)。

## 3. 后果

- P1：定义 `ReviewSectionProvider`、`JobHandler` 协议；把周总结的 Garmin 健康行/跑步动态改为贡献点；调度器改为调用 handler 而非仅 `Task`（保持现有任务行为一致）；加 import 扫描测试与“无 Garmin/visuals 插件也能启动”的基线测试（先用开关模拟）。
- P2：落地清单/发现/启停/迁移登记/事件总线/注册表/UI 槽位/配置 schema/doctor，并抽出一方插件 `automation`/`review`（`capture`/`assistant` 随后在 P3A/P3B/P4A/P4B 落地真实实现），加插件模板、契约测试、卸载测试、失败测试；个人/集成插件 `garmin`/`visuals`/`tech-radar` 等已在 P5A 抽离为独立插件（见 §2.12）。
- 兼容：P1/P2 期间 URL、CLI 命令、配置键保持不变；旧 `[visuals]`/`[health]` 配置保留兼容。
