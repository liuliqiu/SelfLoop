# 插件开发指南（P2 插件运行时）

本页说明 SelfLoop 的插件运行时：发现 → 校验清单 → 依赖排序 → 真实加载 Python 入口 → 注册贡献点 → 迁移登记 → 启停 → 卸载撤销 → 失败隔离。

> 相关文档：[docs/flows.md](flows.md)（六条主流程、Mermaid 全景/时序图、场景 → 贡献点决策表、流程术语 ↔ 代码符号对照表）；[docs/plugin-dev-guide.md](plugin-dev-guide.md)（从模板到上线的开发者路径、钩子对照表、降级与协作约定、`config_schema`/`settings_section` 实操）。本页是插件运行时与清单/贡献点的事实来源。

> **不宣称沙箱**：进程内 Python 插件是受信任代码。清单中的 `capabilities` 仅用于展示/审计，不构成权限边界；插件可以访问进程内一切资源。不受信任的扩展应走子进程/独立服务（不在当前范围）。Web 端**不提供**任意插件安装，所有插件必须显式放置/启用。

## 1. 发现方式

`PluginRegistry.discover()`（运行时由 `PluginRuntime.load_all()` 触发）扫描两个来源：

1. **本地 `plugins/` 目录**（`config.project_root / "plugins"`，可用 `plugins_dir` 覆盖以便测试）：
   - `plugins/<id>/plugin.toml` + 相邻 `plugin.py`（推荐）
   - `plugins/*.toml` 单文件清单（仅元数据，无入口代码时标记 `loaded: false`）
2. **Python entry points**：group `task_center.plugins`。entry point 可返回 `PluginManifest`、映射、可调用对象，或直接返回带 `manifest` 属性/`get_manifest()` 与 `register(ctx)` 的插件类/实例。

## 2. 清单字段（`PluginManifest`）

```toml
[plugin]
id = "example"                  # 必填；kebab-case
name = "示例插件"               # 必填
version = "0.1.0"               # 必填；semver
api_version = "1"               # 必填；当前内核兼容主版本 1
description = "..."             # 可选
entrypoint = "plugin.py:Plugin" # 可选；module:attr、module 或 plugin.py[:attr]
module = "pkg.mod"              # 可选；点分模块路径（等价入口写法）
requires = ["base>=1.0"]        # 可选；依赖声明
provides = ["cli:example-hello"] # 可选；本插件拥有的 artifact（kind:id，非空、无重复）
consumes = ["job_handler:base.run"] # 可选；期望其他插件提供的 artifact（仅展示/诊断，缺失不阻止加载）
conflicts_with = ["other-plugin"]   # 可选；互斥插件 id（kebab-case，不含自身）；对方启用时本插件让位
enabled = false                 # 可选；清单默认启停（字段缺省为 true，但仓库内置/示例/模板清单均显式 false；实际启停受 plugins-state.json 等覆盖，见 §7）

[plugin.capabilities]           # 可选；仅展示/审计，不是沙箱
ui = true
ai = false

[plugin.contributions]          # 可选；表或数组，原样保留供审计/文档
job_handlers = ["example.run"]
review_sections = ["example.weekly"]
cli_commands = ["example-hello"]
api_routes = ["/api/v1/plugins/example/ping"]
ui_slots = ["nav", "settings_section"]

# 可选：设置中心「配置」Tab 的键值表单声明（每个 key 一张表）
[plugin.config_schema.data_dir]
label = "健康数据目录"       # 显示名，默认 key
type = "path"                # string(默认) | text | boolean | integer | number | path | select
default = "var/health"       # 与 type 匹配的默认值（可选）
required = true              # 默认 false
restart_required = true      # 默认 false；页面显示「需重启生效」徽标
help = "数据根目录"           # 说明文字（可选）
placeholder = "var/health"   # 可选

[plugin.config_schema.mode]
type = "select"
options = ["fast", "slow"]   # select 必填的非空字符串数组
default = "fast"
```

`provides` / `consumes` / `conflicts_with` 均可选（旧清单缺省为空，向后兼容）：`provides`/`consumes`
接受 `kind:id` 形式的非空字符串数组（不允许重复），`conflicts_with` 接受 kebab-case 插件 id 数组
（不允许重复或指向自身）；非法值在清单校验阶段抛 `PluginManifestError`（按插件隔离）。artifact id
约定与内置 owner 表见 [ADR-008](adr/ADR-008-plugin-ownership-and-dependencies.md)。

`config_schema` 也可写在顶层扁平清单中；旧清单不含该字段时默认为空 dict（兼容）。`type` 非法、
`default` 与 type 不匹配、`select` 缺少 `options` 或其默认值不在 `options` 中、值不是表等都会在清单
校验时抛 `PluginManifestError`（被隔离记录为该插件 `error`）。

也接受字段直接在顶层的扁平写法（无 `[plugin]` 段）。未知字段忽略。

入口解析规则：

- `entrypoint = "plugin.py:Plugin"` 或 `module = "plugin"` / `entrypoint = "pkg.mod:Plugin"`：
  - 相对路径 `.py` 或 `plugin.py`：按清单目录 `importlib.util.spec_from_file_location` 加载（模块名带唯一后缀，避免污染）；
  - 点分模块名：临时把清单目录加入 `sys.path` 后 `importlib.import_module`；
  - `:attr` 指向类/实例/对象；无 `:attr` 时优先取模块的 `Plugin`，其次模块自身（含 `register`）。
- 若既无 `entrypoint`/`module` 又无相邻 `plugin.py`：只登记元数据（`loaded: false`），不报错。
- 加载失败（模块导入错误、`register` 抛错）隔离记录，状态置 `error` 并禁用该插件，不影响其他插件/核心启动。

## 3. 生命周期约定

入口对象（模块或实例/类）需提供：

- `register(ctx)`：必填。**同步**调用；若返回 awaitable 会以 best-effort 调度（推荐在 `register` 内同步完成注册，不要在 `register` 中做 I/O）。
- `unload()` 或 `shutdown()`：可选。在禁用/卸载时调用（同步；返回 awaitable 同样 best-effort）。
- 作为类（如 `class Plugin`）时会无参实例化；作为模块时直接调用模块级 `register`。

启动顺序：`app` 在 `create_app(config)` 中同步发现并加载启用插件（以注册 API 路由/UI slot/CLI），数据库打开后 `lifespan` 调用 `apply_migrations(database)` 幂等登记迁移；关闭时 `unload_all()` 撤销全部贡献点并发出 `plugin.unloaded` 事件。CLI 按当前配置惰性加载启用插件以挂载命令。

## 4. `PluginContext` 与贡献点

每个启用插件收到独立的 `PluginContext`：

- `plugin_id`、`manifest`、`config`（`[plugins.<id>]` 表内容）、`app_config`（全局 `Config`）、`registry`、`db`/`database`（lifespan 打开后可用）
- `event_bus`（内存 `EventBus`）
- `migrations`（`register(version, note="")`；也提供 `ctx.register_migration(version, note)`）

贡献点注册 API（均按 `plugin_id` 记录所有权，禁用/卸载时全部撤销）：

```python
def register(self, ctx):
    ctx.register_job_handler("example.run", handler)  # -> task_center.jobs registry
    ctx.register_review_section_provider(provider)  # -> review_sections registry（参与周总结）
    ctx.register_cli_command("example-hello", callback, help="…")  # self-loop CLI 子命令
    ctx.register_api_router(router, prefix="/api/v1/plugins/example")  # FastAPI APIRouter
    ctx.register_api_route("/api/v1/plugins/example/ping", endpoint, methods=("GET",))
    ctx.register_ui_slot("nav", {"title": "示例插件", "href": "/example"})  # base.html 导航显示
    # 设置中心 Tab（GET /settings，仅 admin 可见，页面内再按 admin 权限渲染）
    ctx.register_ui_slot(
        "settings_section",
        {"title": "示例设置", "href": "/settings/example", "widget": "tab"},
    )
    # 通用 artifact opener：文件中心列表/详情对匹配后缀的普通文件显示操作按钮
    ctx.register_artifact_opener(
        {
            "title": "示例打开",
            "suffixes": [".md", ".txt"],
            "url_builder": lambda artifact: (
                f"/example-open?root={artifact['root_id']}&path={artifact['relative']}"
            ),
        }
    )
    # 文件源与最近区块（issue #39）：插件把生成结果挂入文件中心，不改内核模板
    ctx.register_file_source(
        {
            "id": "example",
            "root": "var/example",  # 必须在 artifacts.roots 允许根内
            "views": [
                {
                    "id": "output",
                    "title": "示例结果",
                    "group": "result",
                    "base_path": "output",
                    "include_in_recent": True,
                    "show_in_quick": True,
                }
            ],
        }
    )
    ctx.register_file_center_section(
        {
            "slot": "recent",
            "id": "example.latest",
            "title": "最新示例",
            "order": 50,
            "provider": lambda context: {"title": "最新示例", "entries": []},
        }
    )
    ctx.subscribe_event("request.created", callback)  # 卸载自动取消订阅
    ctx.emit_event("plugin.example.pinged", {"ok": True})
    ctx.register_migration(manifest.version, "initial")
```

AI 工具（`register_ai_tool`）与助手（issue #26）：

- 插件贡献的工具带 `permission`（`read` | `write`）、`source=plugin:<id>`；`read` 工具会进入 `/assistant` 的只读工具循环（与内核只读工具一起出现在 `allowed_read_tools`），调用使用当前 actor/owner context、回合超时与逐工具审计（`ai_tool_invocations`）；`write` 工具不会进入直接执行白名单，只能通过写工具建议 + 用户确认路径。
- 工具 handler 可声明 `_context` 参数接收 `db`/`actor`/`owner_id`/`config` 等；返回结果应自控大小（列表使用 `items/total/returned/has_more` 分页 envelope），助手对超预算结果返回完整结构化 envelope 而不会从 JSON 中间截断。
- 助手的内置只读工具（内核）：`list_periods`/`get_review`/`get_captures`/`list_requests`/`list_deliveries`/`get_recent_runs`/`get_run_summary`/`get_ai_status`/`list_plugins` + issue #26 新增 `get_activity_overview`/`list_cards`/`get_card`/`list_summaries`/`get_summary`/`list_files`/`read_file`；所有列表工具支持 `start_date`/`end_date`（闭区间本地日期，按 `config.timezone`）与 `limit`/`offset` 分页；`list_plugins` 在 `run_turn(..., plugin_runtime=...)` 传入运行中 runtime 时使用其 registry 的真实 `loaded` 状态（启用/禁用同步），无 runtime 时回退发现（详见 [docs/assistant.md](assistant.md)）。插件只读工具示例：`github` 插件的 `github_activity` / `github_get_item`（issue #40）；`self-loop ai tools` 会加载已启用插件并列出其工具（禁用后消失）。

约定：

- 重复注册：JobHandler、CLI 命令、ReviewSectionProvider、同 slot 同标题/链接的 UI 条目冲突时记录错误并跳过（不抛异常拖垮插件）；`automation.argv` 由内置 `automation` 插件注册（未发现该插件时内核保留兼容默认 handler，禁用/卸载 automation 时撤销），健康 `ReviewSectionProvider` 由 `garmin` 插件注册；`health-review` 声明 `conflicts_with = ["garmin"]`，当 `garmin` 被发现且启用时由注册表声明式让位（`disabled`，`conflict_reason = "conflict_with:garmin"`，不加载/不注册），仅在 `garmin` 禁用或不存在时加载注册。
- 冲突诊断：注册表 `conflicts()` 记录 `duplicate_artifact`（两个启用插件提供同一 artifact：`artifact 'X' 同时由 A 与 B 提供`）与 `conflict_shadowed`（`conflicts_with` 让位）；`plugin list`/`plugin info`/`doctor`/`/settings/plugins/{id}` 均显示。设置页插件列表 `/settings/plugins` 仅保留 ID、名称、版本、API、状态、操作列，依赖/提供/来源/路径与关系诊断集中在插件详情页。`conflicts_with` 让位的插件即使被显式启用仍让位，需先禁用/移除对方。`register_cli_command` 同时接受普通可调用函数与 `typer.Typer` 子命令组（如 review 的 `metrics`/`review`、radar 的 `radar` CLI 与兼容别名 `tech-radar`、garmin 的 `health` CLI）。
- CLI 命令回调为普通可调用对象（Typer 会按函数签名解析选项）；`register_api_route` 的 `endpoint` 可直接是 async 函数。
- `register_api_router`/`register_api_route` 在无 FastAPI app 的上下文（如 `plugin list`/`doctor`）中是空操作（不报错）。
- UI slot `"nav"` 的条目会出现在 `base.html` 侧边导航；核心「设置」入口（`/settings`）与侧边栏渲染仅对 admin 可见，非 admin 访问 `/settings` 返回 403。
- 核心设置中心自带「设置」`/settings`、「插件」`/settings/plugins`（插件管理/热启停）、「账号」`/settings/accounts`（仅 admin：账号列表为主，顶部按钮弹窗创建人类/智能体账号、行内按钮弹窗重置密码、API token 创建/撤销；token 明文只显示一次，密码重置使该账号旧 session 失效）、「配置」`/settings/config`（仅 admin：按插件清单 `[plugin.config_schema.<key>]` 渲染键值表单，见 §7.1）、「模型」`/settings/models`（仅 admin：AI Gateway 模型配置——状态卡、全局启停/默认 profile/预算/限流、profiles 新建/编辑/设为默认/删除，保存到 `<data_dir>/ai-config.json` 并热生效；密钥只填环境变量名、不落盘/不回显，优先级 `ai-config.json` > `self-loop.toml [ai]`，env 最高优先）五个核心 Tab，另有「导航」Tab `/settings/nav` 管理侧边栏导航显示/顺序（`nav` 偏好写入 `<data_dir>/plugins-state.json` 的 `nav` 键，见 §4 与 §7.2）；模型 Tab 详见 [docs/ai-gateway.md](../ai-gateway.md) 与 [ADR-007](adr/ADR-007-ai-gateway-and-workflows.md)。
- UI slot `"settings_section"` 的条目作为插件贡献的「设置 Tab」出现在核心设置页 `GET /settings`（`plugin_settings_entries` 上下文来自 `runtime.ui_slot_entries("settings_section")`，热生效随插件加载/卸载增删）；条目的 `title`/`href` 用于 Tab 导航，`widget: "tab"` 为默认形态（其它形态预留）。插件贡献的设置页面/路由需自行校验 admin（非 admin 403），禁用/卸载后其路由撤销（404）且 Tab 消失，`/settings` 仍可访问（空态）。
- 导航偏好（issue #15/#16）：`build_context()` 通过 `task_center.navigation.effective_nav` 读取 `<data_dir>/plugins-state.json` 可选 `nav` 键（`{"hidden": ["/periods"], "order": ["/agents", "/"]}`，键为 nav 条目的 `href`），过滤 `plugin_nav_entries` 与核心导航（`sidebar_nav` 渲染到 `base.html`）；核心「设置」`/settings` 固定显示不可隐藏。隐藏仅从侧边栏/命令面板移除，页面/路由/API/CLI/设置 Tab 仍正常，插件仍为 loaded；禁用插件后其 nav 条目自然不出现（隐藏偏好保留）。管理入口为设置中心「导航」Tab `GET /settings/nav`（admin only；POST `/settings/nav` 保存显示/顺序、POST `/settings/nav/reset` 恢复默认，均需 CSRF；保存保留 `plugins` 与 `configs`）。`GET /api/v1/nav`（需登录）返回命令面板条目 `{"items": [{title, href, group, keywords, kind}]}`：核心页面、已启用插件 nav 条目、发现插件的设置链接（`/settings/plugins/{id}`）与仅 admin 返回的设置各 Tab（含插件 `settings_section` 条目），同样按 `hidden` 过滤并去重排序。
- 其它 slot（如 `"dashboard"`）可通过 `runtime.ui_slot_entries(slot)` 查询。
- **通用 `artifact_opener` SPI（文件中心单文件操作，issue #25）**：`ctx.register_artifact_opener(opener)` 为文件中心列表与详情页贡献「按文件后缀显示的操作入口」（如 `reader` 插件的「阅读」）。`opener` 可为映射或带同名属性的对象，字段：
  - `suffixes`：非空后缀列表（大小写不敏感、自动补前导 `.` 并去重，如 `[".pdf", ".md"]` 或 `["PDF"]`）；
  - `title`：按钮文字（非空，如「阅读」）；
  - `url_builder`：可调用对象，接收当前 artifact 映射（含 `root_id`/`relative`/`path`/`name`/`suffix` 等；文件中心 URL 统一使用 `root_id` + 相对路径，不应对浏览器输出 `path` 绝对路径）并返回**站内绝对路径** URL（必须以 `/` 开头、不能是 `//` 开头、不能含 `\` 或控制字符；否则记录日志并跳过该入口）。
  - `plugin_id` 由运行时注入并记录所有权，插件不能伪造；`unload`/禁用/卸载时随其它贡献点自动撤销（`runtime.artifact_openers()` / `artifact_opener_entries(artifact, kind=...)` 只返回已加载插件的 opener；`contributions()["artifact_openers"]` 显示 `plugin_id:title`）。
  - 文件中心渲染规则：`/artifacts` 仅对普通文件（`kind == "file"`）且后缀匹配时渲染 opener 按钮（`data-artifact-opener="<plugin_id>"`）；目录与非匹配后缀不显示；`/artifacts/view` 详情页渲染匹配 opener。内核模板只遍历通用 opener 列表，不写死 `reader`/`/reader`；原有上传、列表、预览、下载入口不变。
  - 访问范围复用：opener 只生成入口 URL，插件路由必须复用内核 `services.artifacts.readable_roots(database, config, actor)` 与 `read_artifact_bytes(config, raw_path, upload_roots=...)` 做与 `/artifacts` 相同的 owner/realpath/后缀/大小检查，不得直接信任查询参数中的任意文件系统路径。
- **通用文件源 `file_source` SPI（文件中心，issue #39）**：`ctx.register_file_source({"id", "root", "views"})` 为文件中心贡献按用途分组的文件源（物理文件源；`root` 必须在 `artifacts.roots` 允许根内）。`views` 每项含 `id`/`title`/`description`/`group`（`result|document|custom|raw`）/`base_path`（根内相对子目录）/`include_in_recent`/`show_in_quick`/`order`。内核据此生成「文件浏览」左侧导航、最近页快捷入口与最近文件聚合；URL 仍使用 `root_id + relative`。同一物理 root 被插件视图覆盖时隐藏通用平铺入口；禁用/卸载撤销贡献，磁盘文件保留；跨插件重复或非法声明抛 `PluginRegistrationError` 并隔离。`runtime.file_sources()` 只返回已加载插件贡献，`contributions()["file_sources"]` 输出摘要。
- **通用文件中心区块 `file_center_section` SPI（issue #39）**：`ctx.register_file_center_section({"slot": "recent", "id", "title", "order", "provider"})` 为「最近」页贡献结构化区块。provider 可同步/异步，接收含 `config`/`database`/`actor`/`owner_ids`/`upload_roots` 的上下文，返回 `title`/`subtitle`/`badges`/`warning`/`entries`/`actions`；条目/动作使用 `artifact_path` 由内核转为相对链接（越界忽略并记录 warning），或站内 `href`；不返回原始 HTML。provider 失败只跳过该区块；`runtime.file_center_sections(slot)` 仅返回已加载插件贡献，`contributions()["file_center_sections"]` 输出摘要。内核模板不含 `radar` 等具体插件判断（radar 插件已迁移为文件源 + 最近区块）。
- 卸载/禁用：调用 `unload()`/`shutdown()`，撤销 job handler、review provider、CLI 命令、API 路由、UI slot、artifact opener、文件源、最近区块、事件订阅，并更新运行态记录。

## 5. 事件总线

模块 `task_center.services.events`：

- `get_event_bus()` / `subscribe_event(event, cb, plugin_id=...)` / `emit_event(event, payload)` / `clear_event_bus()`
- `EventBus.subscribe/emit/unsubscribe/unsubscribe_owner/subscribers/errors/clear`
- 同步回调直接执行；async 回调在有事件循环时 `create_task`、否则 `asyncio.run`；订阅者异常被捕获并记录在 `bus.errors()`，不传播、不影响其他订阅者。
- 内核实际发出的事件：`plugin.loaded`、`plugin.unloaded`、`request.created`、`request.status_changed`、`request.delivered`、`delivery.created`（插件可订阅，也可用 `ctx.emit_event` 发自定义事件）。

## 6. `plugin_migrations` 表

内核维护的 `plugin_migrations(plugin_id, version, applied_at, note)`（主键 `plugin_id+version`；由 `create_all` 为新旧数据库自动建表，无需提升 `schema_version`）。

- 加载每个启用插件时自动登记清单版本（`note="manifest version"`），插件可用 `ctx.register_migration(version, note)` 追加自己的迁移版本。
- `PluginRuntime.apply_migrations(database)` 幂等写入：已存在记录跳过；写入失败记录错误并禁用该插件（保留旧数据）。
- 重复启动幂等；测试可查询 `plugin_migrations` 验证。

## 7. 配置与启停

旧配置不含 `[plugins]` 时行为完全不变。

```toml
[plugins]
enabled = ["a", "b"]          # 可选白名单（若设置，只有列出的启用）
disabled = ["example"]        # 强制禁用

[plugins.example]
enabled = false               # 单插件覆盖
foo = "bar"                   # 插件私有配置，经 ctx.config 读取
```

优先级：`<data_dir>/plugins-state.json`（`plugin enable/disable` 写入的运行时状态，最高） > `[plugins.<id>].enabled` > `disabled` > `enabled` 白名单 > 清单 `enabled`。环境变量仍可用：`TASK_CENTER_PLUGINS_ENABLED`、`TASK_CENTER_PLUGINS_DISABLED`。

CLI：

```bash
self-loop plugin list [--json]     # 反映真实 status/loaded/error，含 provides/consumes/conflicts 与冲突摘要
self-loop plugin info <id> [--json] # 含 provides/consumes/conflicts_with/conflict_reason
self-loop plugin info <id> --graph  # 依赖/被依赖/提供/消费/冲突 ASCII 关系图（--tree 别名）
self-loop plugin enable <id>       # 持久化到 <data_dir>/plugins-state.json，重启生效
self-loop plugin disable <id>      # 同上；重启后该插件不再加载、贡献点不存在
self-loop doctor                   # 展示已加载/错误/禁用插件与提示
```

`enable`/`disable` 不重写 `self-loop.toml`（保留注释/格式），使用 JSON sidecar；状态为 `error` 的插件不能直接 enable。禁用后的插件在下次创建 app/CLI 时不再加载，其 API 路由 404、CLI 命令不存在、UI/nav 条目不显示、事件订阅不再触发。

### 7.1 插件配置：manifest schema、plugins-state.json 与「配置」Tab

- **声明**：`[plugin.config_schema.<key>]`（`label`/`type`/`default`/`required`/`options`/`help`/`restart_required`/`placeholder`，
  字段见 §2）。插件在 `register(ctx)` 中通过 `ctx.config` 读取配置（dict）。
- **持久化**：设置中心保存写入 `<data_dir>/plugins-state.json` 的 `configs`：
  `{"plugins": {"garmin": true}, "configs": {"garmin": {"data_dir": "var/health"}}}`。
  旧格式 `{"plugins": {...}}`（无 `configs`）仍可读取；写 `plugins` 布尔状态时保留 `configs`，
  写某个插件的 `configs` 时保留 `plugins` 布尔与其他插件配置（原子替换）。
- **优先级**：`configs` 保存值 > `self-loop.toml [plugins.<id>]`（保留其中其他 key） > schema `default`；
  `plugins-state.json` 的 `plugins` 布尔状态在启用判定中仍为最高优先级（见 §7）。
  `PluginRuntime` 构造时也会就地合入 state configs（直接构造 `Config` 也生效），并同步
  `runtime.config.plugins.configs` 与 `app.state.tc.config.plugins.configs`。
- **配置 Tab**：`GET /settings/config`（仅 admin，非 admin 403，未登录跳转登录）列出所有带
  `config_schema` 的插件卡片（名称/id/状态/描述/来源；`?plugin=<id>` 可聚焦），按字段类型渲染
  控件（string/path→input、text→textarea、boolean→checkbox、integer/number→number、select→select），
  显示 label/help/默认值/当前值/来源、required 标记与「需重启生效」徽标；无可配置插件时显示空态。
- **校验与保存**：`POST /settings/config/{plugin_id}`（仅 admin + CSRF）按 schema 解析表单：
  required 缺失/空字符串报错；boolean 缺省为 false，支持 `true/false/on/off/1/0`；integer 必须整数、
  number 必须有限数字；select 必须在 `options` 中；string/path 不允许控制字符并限长；未知表单字段忽略。
  校验失败不落盘（303 回 `/settings/config?plugin=...&error=...`）；成功写入 state `configs` 并
  **热应用**：已启用（已加载）插件安全 unload 后重新加载（不修改持久化启用状态，刷新 week card/dashboard），
  禁用插件只保存不加载，error 插件若持久化为启用会重试加载、仍失败则记录/显示 error 且不写回禁用状态；
  未知插件或未声明 schema 返回 404。
- **restart_required**：仅作提示徽标（如 `garmin.data_dir`「健康数据目录」）；保存总会尽量热重载，
  但插件若自行依赖进程级资源（如已打开的数据库/外部工具），该字段提醒管理员重启以完全生效。

### 7.2 导航偏好：plugins-state.json 的 nav 键

- 设置中心「导航」Tab（`/settings/nav`，admin only）列出核心导航（概览 `/`、智能体 `/agents`、
  文件中心 `/artifacts`）与已启用插件的 `nav` slot 条目；「设置」`/settings` 固定显示不可隐藏。
  每项可勾选显示/隐藏并填写顺序数字（数字越小越靠前，未填项保持默认相对顺序）。
- 保存写入 `<data_dir>/plugins-state.json` 的可选 `nav` 键：
  `{"plugins": {...}, "configs": {...}, "nav": {"hidden": ["/periods"], "order": ["/agents", "/"]}}`。
  写 `nav` 时保留 `plugins` 与 `configs`；写 `plugins`/`configs` 时保留 `nav`；旧格式无 `nav` 键
  视为全部显示 + 默认顺序。偏好为全局管理员偏好，对所有页面渲染生效。
- 隐藏只影响侧边栏与命令面板推荐，**不等于禁用插件**：页面、插件 API/CLI、设置 Tab 与
  `runtime.ui_slot_entries("nav")` 仍包含该条目（插件保持 loaded）。禁用插件后其 nav 条目不出现，
  隐藏偏好保留并在重新启用后继续生效。
- `POST /settings/nav`（admin + CSRF）保存；`POST /settings/nav/reset` 恢复默认；保存后刷新即生效，无需重启。
- 命令面板 API `GET /api/v1/nav`（登录用户）返回 `{"items": [{title, href, group, keywords, kind}]}`：
  核心页面（含 `/requests` `/deliveries` `/uploads`）、已启用插件 nav 条目、发现插件及设置链接
  （仅 admin，`/settings/plugins/{id}`）、设置各 Tab（仅 admin，含插件 `settings_section` 条目）；
  与 `nav.hidden` 一致过滤隐藏导航项（设置类条目不过滤），按 `href` 去重、顺序稳定。
  前端 `web/static/command_palette.js` 用 Ctrl/Cmd+K 打开面板并实时过滤 `title/keywords/group`。

## 8. 失败隔离

- 清单非法、`plugin.toml` TOML 语法错误、模块导入失败、`register` 抛错、依赖缺失/禁用/版本不满足/环：记录到 `errors()`，该插件标记 `error` 并被禁用，其他插件和核心服务照常启动。
- 迁移登记失败：记录错误并禁用该插件。
- 事件订阅者异常：捕获记录到 `EventBus.errors()`，继续通知其余订阅者。
- `doctor` 汇总已加载/错误/禁用状态与修复提示。
- 不宣称运行时/权限隔离。

## 9. 内置插件与模板

### 内置插件列表

| 插件 id | 目录 | 默认 | 贡献点 | 说明 |
| --- | --- | --- | --- | --- |
| `automation` | `plugins/automation/` | 默认禁用（清单 `enabled=false`，需显式启用） | API `/api/v1/scripts|tasks|runs`、页面 `/automation`（`?tab=scripts|tasks|runs`）、旧 `/scripts*` `/tasks*` `/runs*`、`/` 概览、JobHandler `automation.argv`、单一 UI nav（自动化） | 脚本/任务/运行/调度领域入口（issue #27 合并为单一侧边栏入口 + 页内三 Tab） |
| `review` | `plugins/review/` | 默认禁用（需显式启用） | 页面 `/periods*`（周期中心：本周期/时间线/补课；周期中心 Tab 含周计划/周总结）与旧 `/planner*` `/summaries*`、设置页 `/settings/periods`（多年块/边界归属/复盘节奏，admin only）、CLI `review` / `metrics`（`metrics set`）`/ `verify-week`、UI nav（周期）、UI `settings_section`（周期） | 周期复盘领域入口；领域服务仍在 `task_center.services.planner*`/`periods`/`reviews` 等 |
| `capture` | `plugins/capture/` | 默认禁用（需显式启用） | 真实收件箱页面 `/capture`（作为智能体页组第四 Tab「收件箱」，不注册独立 `nav` slot）、API `/api/v1/plugins/capture/info`、JobHandler `capture.poll` | 捕获/收件箱领域插件：捕获 CRUD/归档/关联周期/转证据，AI 分类建议由 P4B 工作流提供（不自动改写）；捕获/证据领域服务仍在内核 `services.captures` 等 |
| `assistant` | `plugins/assistant/` | 默认禁用（需显式启用） | 对话页 `/assistant`（历史会话/消息、工具调用、AI 生成标记、写入建议确认/忽略、删除会话）+ `POST /assistant/messages`、`POST /assistant/actions/{cid}/{aid}/{adopt,reject}`、`POST /assistant/conversations/{cid}/delete`、`/ai/audit`（本月 AI 用量看板 + AI 状态/审计/反馈页）、API `/api/v1/plugins/assistant/info`、UI nav（助手） | AI 助手插件：对话经由内核 `services/assistant.py`（owner 隔离会话、只读工具循环、写建议 pending 确认）与 `task_center.ai_gateway`；AI 工作流由 `services/ai_workflows/`（包门面 `__init__.py`）提供，用量聚合由内核 `services/ai_usage.py` 提供；AI 未配置/关闭时页面提示并降级 |
| `garmin` | `plugins/garmin/` | 默认禁用（需显式启用） | CLI `health`（`append`/`clean-markers`/`runs`/`register-fetch-task`）、`ReviewSectionProvider` (`garmin.health`) | 个人/集成插件：Garmin 健康/跑步 CLI 与周总结健康区块；禁用后 CLI 消失、周总结无健康行 |
| `health-review` | `plugins/health-review/` | 默认禁用（需显式启用） | `ReviewSectionProvider` (`garmin.health`) | 独立旧布局/兼容区块；`provides = ["review_section:garmin.health"]`、`conflicts_with = ["garmin"]`：`garmin` 发现且启用时声明式让位（`disabled`，原因 `conflict_with:garmin`）；`garmin` 禁用或不存在时正常加载注册 |
| `visuals` | `plugins/visuals/` | 默认禁用（需显式启用） | 页面/路由 `/visuals`（通用 JSON → image 渲染页）、`POST /visuals/render`（表单/上传/JSON API）、`/visuals/image/{path}`（安全文件路由）、UI nav（可视化）、`config_schema.engine`（`svg`/`imagekit`，默认 `svg`） + `imagekit_path`/`output_dir` | 瘦身后的通用渲染插件（issue #9）：只做纯 Python SVG（默认、零外部依赖）+ 可选 imagekit 引擎 + `input_hash` 缓存；不依赖周指标/Garmin |
| `weekly-visuals` | `plugins/weekly-visuals/` | 默认禁用（需显式启用；`requires = ["visuals"]`） | 页面 `/visuals/weekly`、旧 `POST /visuals/refresh` 兼容路径（303 → `/visuals/weekly`）；图片仍由 `visuals` 的 `/visuals/image/{path}` 提供 | 周数据可视化消费者插件（issue #9）：原 `/visuals` 周指标 UI 移到这里，复用内核 `services.visuals_scenes`/`weekly_visuals`（imagekit 场景与缓存）；`visuals` 禁用时因依赖不满足报错/不加载，禁用本插件时通用 `/visuals` 仍正常 |
| `radar` | `plugins/radar/` | 默认禁用（需显式启用） | 页面 `/results`、CLI `radar`（兼容别名 `tech-radar`）、UI nav（最新结果）、`config_schema.rules_file` | 个人/集成插件（issue #11 由 `tech-radar` 改名）：雷达结果页与 CLI；抓取脚本仍在 `scripts/tech_radar` 独立运行；链接代理已拆到 `link-proxy`，生成周报仍调用内核 `services.links`（未启用 `link-proxy` 时保留原始 URL 降级）。旧配置键 `[plugins.tech-radar]` 与 `plugins-state.json` 旧 key `tech-radar` 仍作为 `radar` 的别名读取（两者同时存在时 `radar` 优先） |
| `link-proxy` | `plugins/link-proxy/` | 默认禁用（需显式启用） | 页面 `/links`、`/l/{id}` 匿名代理跳转、API `POST|GET /api/v1/links`、UI nav（链接） | 个人/集成插件：链接代理/点击统计入口（issue #10 从 `tech-radar` 拆出）；领域服务与 `links` 表仍在内核 `task_center.services.links`；不依赖 `radar`，禁用后 `/links` `/l/{id}` `/api/v1/links` 404，而 `radar` `/results` 与核心仍正常 |
| `github` | `plugins/github/` | 默认禁用（需显式启用） | `material_source:github`（commits/issues/PRs，按账号基本信息归属；卡片 `#编号`/别名显式引用关联）；`config_schema.projects`（仓库/别名）、`config_schema.token_env`（默认 `TASK_CENTER_GITHUB_TOKEN`，不保存 token） | 个人/集成插件（issue #36）：按复盘空间 owner 的 GitHub 用户名 / Git 提交邮箱归属周期内开发材料，真实 issue/PR 状态随材料提供；缺 token/身份/仓库或 API 失败降级为材料 notes 覆盖缺口；见 [22-github-data-source.md](22-github-data-source.md) |
| `reader` | `plugins/reader/` | 默认禁用（需显式启用） | 通用 `artifact opener`（`.pdf`/`.md`/`.markdown`/`.html`/`.htm` → `/reader?path=`，按钮「阅读」）、阅读页 `/reader`、文件字节 `/reader/file`、本地静态资源 `/reader/static/{asset_path:path}`、API `/reader/api/document`、笔记 `POST /reader/notes` 与 `/reader/notes/{note_id}/delete`、问答 `POST /reader/qa`、AI 提示词 `reader.qa@1`；**无 `nav` slot** | 文档阅读插件（issue #25）：在文件中心提供 PDF/Markdown/HTML 阅读入口（启用后列表/详情显示「阅读」，禁用后入口消失、`/reader*` 404、文件中心其余功能正常）；PDF 用仓库内置本地 PDF.js（`plugins/reader/static/pdfjs`，4.10.38，Apache-2.0，离线可用、无 CDN/原生 iframe），Markdown 服务端安全渲染，HTML 白名单清洗后放入禁脚本 `sandbox=""` srcdoc iframe；文档版本按内容哈希，旧笔记保留在旧版本；笔记/会话/文档版本表由插件首次使用时幂等自建（`reader_documents`/`reader_blocks`/`reader_notes`/`reader_messages`，按 owner 隔离）；问答仅带当前选区/当前页（PDF）/当前章节或块（Markdown/HTML），回答带出处（页码/块）并可点击跳回原文，AI 未配置/关闭时明确提示不崩溃，回答仅在用户明确操作时保存为笔记；所有路由复用内核 `services.artifacts` 的 owner/realpath/后缀/大小检查 |
| `example` | `plugins/example/` | 默认禁用 | JobHandler / ReviewSectionProvider / CLI / API / UI nav / Event | 可加载示例 |
| `template` | `plugins/template/` | 默认禁用 | JobHandler / ReviewSectionProvider / CLI | 可复制的最小插件模板 |

**默认禁用策略（issue #3 起）**：仓库内全部内置/示例/模板插件清单均为 `enabled = false`；首次安装默认全部禁用，由管理员在设置页 `/settings/plugins` 热启用或 `self-loop plugin enable <id>` 显式启用（无批量开启）。`plugins-state.json` 的 `plugins` 布尔状态优先级最高（见 §7）。README 中「一方通用插件 / 内置个人插件」描述的是**仓库随附、可由管理员启用的默认推荐集合**，不是首次安装即启用。

`automation` / `review` / `capture` / `assistant`（仓库随附的一方通用插件，默认禁用、需显式启用）与 `garmin` / `health-review` / `visuals` / `weekly-visuals` / `radar` / `link-proxy` / `reader` / `github`（个人/集成插件，可启用/禁用/卸载）均由项目根 `plugins/` 发现并加载：

- **`github`**：material source `github`（issue #36）与只读 AI 助手工具（issue #40）：按周期查询 `projects` 配置仓库的 commits / issues / PRs，使用当前空间 owner 的 `github_username` / `git_emails`（设置→账号「基本信息」，schema v16）归属我的开发，输出 `source=GitHub`、`tags=["dev","github"]`、真实状态与仓库/编号/时间/链接 metadata；issue/PR 材料带显式 `references` 让周计划卡片里的 `#17`、`LikeWater#18` 等自动关联；`token_env` 只填环境变量名、不保存明文；token/身份/仓库缺失或 API 失败写入材料 `notes` 覆盖缺口，不生成用户提问 gap。`provides = ["material_source:github", "ai_tool:github_activity", "ai_tool:github_get_item"]`、`contributions.ai_tools = ["github_activity", "github_get_item"]`、`capabilities.ai = true`：注册两个 `permission=read` 工具（`github_activity` 日期范围/仓库别名/kinds/分页查询、`github_get_item` 单条 issue/PR 详情与 ≤1000 字正文摘录），进入助手只读白名单；禁用/卸载后 material source 与 AI 工具自动注销。详见 [22-github-data-source.md](22-github-data-source.md) 与 [assistant.md](assistant.md)。

- **`automation`**：单一侧边栏入口「自动化」→ `/automation`，页内「脚本 / 任务 / 运行」三 Tab（`?tab=scripts|tasks|runs`，缺失/非法回退 `scripts`；顶部主按钮随 Tab：脚本「导入脚本」→ `/scripts/import`、任务「新建任务」→ `/tasks/new`、运行无主按钮；统一 `q` 搜索按当前 Tab 服务端过滤并 owner 隔离，与 `include_archived`/`status`/`script_id`/`task_id`/`offset` 组合；任务行显示最近运行状态与时刻，无运行显示「尚未运行」；空态区分筛选无结果与尚无数据）。旧 `/scripts*` `/tasks*` `/runs*` 及详情/新建/编辑/运行路由继续可用并进入统一页面壳高亮对应 Tab；`/api/v1/scripts|tasks|runs`、`automation.argv` JobHandler 与 `/` 概览行为不变。禁用后 `/automation`、`/scripts*` `/tasks*` `/runs*` 与 API 404、导航入口消失，但核心登录/health/links/requests/deliveries 等仍正常；automation 的 Task/周计划链接与导航在 review 禁用时仍工作。
- **`review`**：`/periods*` 周期中心（`/periods` 本周期、`/periods?tab=timeline|catchup|planner|summaries` 303 跳转、`/periods/calendar` 时间线、`/periods/catchup` 补课、`/periods/{kind}/{key}` 复盘、收件箱入口）与旧 `/planner*` `/summaries*` 页面（周计划/周总结作为周期中心 Tab 复用旧 URL）、设置页 `/settings/periods`（多年块/边界归属/复盘节奏，admin only）、单一导航入口（周期）与设置 Tab（周期）、CLI `review`（`prepare`/`status`/`save`/`skip`）与 `metrics set`、`verify-week`。核心 `api/app.py` 不再定义或导入这些路由，`cli/main.py` 不再硬编码这些命令；启用时 URL/行为/owner 隔离与旧测试完全不变。禁用后核心启动、登录、health、plugins、requests、deliveries、automation 正常，`/periods*` `/planner*` `/summaries*` `/settings/periods` 返回 404，导航不显示「周期」、设置页无「周期」Tab（`/settings` 仍可访问并显示空态），`review`/`metrics`/`verify-week` CLI 命令消失；重新启用即恢复。领域服务 `task_center.services.planner*` 保留在 core 供兼容导入与 `planner_summaries` 使用（`ReviewSectionProvider` 聚合仍由 kernel SPI `task_center.review_sections` 提供，健康区块仍参与周总结）。
- **`capture`**：真实收件箱 `/capture`（筛选、创建/编辑、归档、关联周期、转证据），捕获/归档/转证据入口与 `capture.poll` JobHandler、`/api/v1/plugins/capture/info` API；不注册独立侧边栏导航项（`nav` slot），收件箱作为「智能体」页组（`agent_tabs.html`：智能体 / 请求 / 投递 / 收件箱）的第四个 Tab 呈现（仅当 capture 插件已加载时显示，`/capture` 页面复用 `loaded_plugins` 上下文渲染并高亮该 Tab）。旧 `/periods/captures` 与收件箱表单共用同一捕获领域服务；AI 分类建议由 P4B 工作流（`services/ai_workflows/` 包门面 `__init__.py` 经 AI Gateway）提供，只写建议不自动改写。禁用/卸载后核心正常，`/capture` 404、收件箱 Tab 隐藏、`capture.poll` 撤销；重新启用后 Tab 恢复。
- **`assistant`**：`/assistant` 对话页（issue #20 part B：AI 状态提示、历史会话列表/新建/删除、消息与「AI 生成」元数据、工具调用列表、写入建议确认/忽略、输入表单；会话按 owner 隔离存于 `<data_dir>/spaces/<owner_id>/assistant/`）、对话/采纳/拒绝/删除 POST 路由（登录 + 全局 CSRF + owner 隔离）、`/ai/audit` 页面（顶部「本月 AI 用量」区块：月份选择、调用次数/tokens/花费/剩余预算与告警、按 profile/model 拆分、无调用空态；下方为 AI 状态/审计/反馈与 `POST /ai/feedback`）与 `/api/v1/plugins/assistant/info` API、导航（助手）。对话经由内核 `services/assistant.py`（`run_turn` 只读工具循环、写建议 pending 不自动执行）与 `task_center.ai_gateway`，AI 工作流由 `services/ai_workflows/`（包门面 `__init__.py`）提供，用量聚合由内核 `services/ai_usage.py`（API `GET /api/v1/ai/usage`、CLI `ai usage`）提供；AI 未配置/缺 key/关闭时页面提示并给出清晰错误（不 500）。禁用/卸载后核心正常，相关页面 404/导航隐藏（内核 `/api/v1/ai/usage` 仍可用）。
- **`garmin`**：`health` CLI（`append`/`clean-markers`/`runs`/`register-fetch-task`）与周总结健康 `ReviewSectionProvider`（`garmin.health`）。个人/集成插件，禁用/卸载后 `health` CLI 消失、周总结仍生成但无健康/跑步行，核心正常启动。
- **`health-review`**：独立旧布局/兼容区块，注册 `garmin.health` `ReviewSectionProvider`；`conflicts_with = ["garmin"]`，当 `garmin` 启用时由注册表声明式让位（`disabled`，`conflict_reason = "conflict_with:garmin"`，不加载/不注册），使 `garmin` 成为唯一健康区块来源；`garmin` 禁用或不存在时本插件正常加载注册（热启停同步切换）。两者都禁用后周总结仍生成但无健康/跑步行。
- **`visuals`**：通用「JSON → image」渲染插件（issue #9 瘦身）：`/visuals` 页面支持粘贴/上传/选择 `<data_dir>/visuals/*.json` 文档、选择引擎、预览与下载；`POST /visuals/render` 接受表单（`document`/`file`/`source`/`engine`）或 JSON 请求体（`{"document": {...}, "engine": "svg"}`），`?format=json` 或 `Accept: application/json` 返回 `RenderResult` JSON；`/visuals/image/{path}` 安全提供 `visuals.output_dir` 下的 SVG/PNG 文件（realpath 白名单、目录穿越/隐藏文件/非图片 404，SVG `image/svg+xml`）。默认内置纯 Python `svg` 引擎（无 Node/imagekit 也能渲染，转义 XML，中文字体回退）；`imagekit` 为可选引擎，缺失时明确报错但不影响 `svg`；`config_schema.engine`（select `svg`/`imagekit`，默认 `svg`）与 `imagekit_path`/`output_dir` 覆盖 `[visuals]` 配置。插件本身不 import `planner_metrics`/`weekly_visuals`/`visuals_scenes`（AST 守卫见 `tests/api/test_visuals_generic_pages.py`）。
- **`weekly-visuals`**：周数据可视化消费者（issue #9）：`requires = ["visuals"]`，贡献 `/visuals/weekly`（原 `/visuals` 周数据 UI：周数/周标签/数据表/`combo` + `counts` 图）与旧 `POST /visuals/refresh` 兼容路径（强制重渲染后 303 到 `/visuals/weekly`）；复用内核 `services.{visuals_scenes,weekly_visuals}`（场景 JSON、imagekit 子进程与 `.cache.json` 缓存），不 import 其他插件模块。禁用 `visuals` 时因依赖不满足进入 `error` 不加载（`/visuals*` 404，核心正常）；禁用 `weekly-visuals` 时通用 `/visuals` 与 `/visuals/render` 仍正常，`/visuals/weekly` `/visuals/refresh` 404；两者同时启用时旧周视图与通用渲染均可用。
- **`radar`**：`/results` 最新结果页与 `radar` CLI（`results`；同时保留 `tech-radar` CLI 兼容别名）、导航（最新结果）。issue #11 由 `tech-radar` 改名：目录 `plugins/radar/`、模块前缀 `task_center_plugin_radar_`；旧配置 `[plugins.tech-radar]`、`[plugins] enabled/disabled` 中的 `tech-radar` 与 `plugins-state.json` 旧 key 均映射为 `radar`（两者并存时 `radar` 优先）；`self-loop plugin list` 只显示 `radar`。`config_schema.rules_file`（默认 `radar.toml`）指向分类与规则配置（见 `docs/13-tech-radar.md`）。链接代理路由已拆出到 `link-proxy`（不强制 `requires`）；生成周报的独立脚本仍调用内核 `services.links`，未启用 `link-proxy` 时降级保留原始 URL。禁用/卸载后 `/results` 404、导航与 CLI 消失，核心与 `link-proxy` 仍正常。
- **`link-proxy`**：`/links` 链接点击统计页（按当前用户可读空间过滤）、匿名 `/l/{id}` 代理跳转与点击计数（`system=True`）、`POST|GET /api/v1/links` API 与导航（链接）。独立于 `radar`：禁用 `radar` 后 `/links` `/l/{id}` `/api/v1/links` 仍可用；禁用 `link-proxy` 后这些路由 404 而 `radar` `/results` 仍可用（原先链接页不可用）。链接服务/表仍在内核 `task_center.services.links`。
- **`reader`**：文档阅读插件（issue #25，默认禁用、需显式启用，**不注册 `nav` slot**，启用前后都无「阅读」主导航项）。`provides = ["page:reader", "api:reader", "artifact_opener:reader"]`；在 `register(ctx)` 中通过 `ctx.register_artifact_opener` 为 `.pdf`/`.md`/`.markdown`/`.html`/`.htm` 贡献按钮「阅读」→ `/reader?path=<urlencoded path>`，并注册 `reader.qa@1` 提示词与 `/reader*` 路由；PDF 使用仓库内置本地 PDF.js（`plugins/reader/static/pdfjs`，`pdfjs-dist` 4.10.38，Apache-2.0，附 LICENSE/standard_fonts/cmaps，离线无需 CDN，页面用 canvas + 文本层支持翻页/缩放/选字）；Markdown 安全渲染（标题/段落/列表/引用/代码/表格/链接，原始 HTML 不执行），HTML 白名单清洗后放入 `sandbox=""`（无 `allow-scripts`）的 srcdoc iframe，样式不影响应用壳。文档版本由内容哈希确定，文本块 ID 在该版本内稳定（PDF 页码、Markdown 标题路径+块、HTML 块/标题），重传/改写后旧笔记保留在旧版本并明确提示，不自动挂到新内容；笔记/问答消息按 owner 隔离存于插件自管表（首次使用幂等建表，`register_migration` 仅登记版本号而非建表 SQL），笔记读写不修改原文件；问答经内核 `AIGateway`，仅带当前选区、当前页（PDF）或当前章节/块（Markdown/HTML）及必要上下文，回答附出处（页码或块，可点击跳回原文），AI 未配置/关闭/缺 key 时页面明确提示且接口返回可理解信息不崩溃，回答仅在用户明确操作时保存为笔记；所有阅读路由复用内核 `services.artifacts.readable_roots`/`read_artifact_bytes`（与 `/artifacts` 相同的 owner/realpath/后缀/大小检查，伪造路径或他人文件被拒绝）。禁用/卸载后文件中心 opener 消失、`/reader*` 404、文件中心其余功能正常，上传文件不删除、已有笔记保留（重新启用后可读；卸载时插件表记录保留为孤儿只读）。

**启停方式**（编辑配置或 CLI，重启后生效）：

```bash
self-loop plugin list                 # 应显示 automation/review/capture/assistant/garmin/health-review/visuals/weekly-visuals/radar/link-proxy/reader
self-loop plugin disable review       # 持久化到 var/plugins-state.json
self-loop plugin enable review        # 恢复
# 或 self-loop.toml:
# [plugins]
# disabled = ["review", "capture", "assistant", "garmin", "health-review", "visuals", "weekly-visuals", "radar", "link-proxy", "reader"]
```

**核心无 review/capture/assistant/个人插件也可启动**：去掉这些插件目录或禁用后，核心仍能启动并完成登录/health/plugins/requests/deliveries/automation；相应页面 404、导航项与 CLI 命令消失（`capture` 无独立导航项，其收件箱 Tab 在插件禁用/卸载后随之隐藏，前三个智能体 Tab 保持可用）。

### 示例与模板

> 从模板到上线的完整步骤（清单字段现状、`ctx.config` 注意点、钩子对照表、降级/协作约定、测试示例）见 [docs/plugin-dev-guide.md](plugin-dev-guide.md)；流程视角见 [docs/flows.md](flows.md)。

仓库 `plugins/example/` 是可加载示例（默认禁用）：`plugin.toml` + `plugin.py`，演示注册 JobHandler、ReviewSectionProvider、CLI 命令、API 路由、UI nav slot 与事件订阅。

仓库 `plugins/template/` 是**可复制的最小模板**（默认禁用），演示 3 类贡献：JobHandler (`template.echo`)、ReviewSectionProvider (`template.weekly`) 与 CLI 命令 (`template-hello`)。

```bash
# 方式 1：直接启用仓库自带示例
self-loop plugin enable example
self-loop plugin info example      # loaded: yes
self-loop example-hello
self-loop plugin disable example

# 方式 2：从模板复制并测试自己的插件
cp -r plugins/template plugins/my-plugin
# 编辑 plugins/my-plugin/plugin.toml（改 id/name/entrypoint/provides）与 plugin.py
self-loop plugin enable my-plugin
self-loop plugin info my-plugin    # loaded: yes；显示 provides/consumes/conflicts_with
self-loop plugin info my-plugin --graph  # 依赖/被依赖/提供/消费/冲突 ASCII 关系图
self-loop template-hello           # 若沿用模板 CLI 名称
self-loop doctor
uv run pytest -q                     # 契约/运行时测试参考 tests/unit/test_plugin_runtime.py
# 卸载：移除 plugins/my-plugin/ 目录（运行时状态可留在 var/plugins-state.json，不影响启动）
rm -rf plugins/my-plugin
```

启用示例（复制到目标项目 `plugins/` 或直接用仓库目录）：

```bash
self-loop plugin enable example
self-loop plugin info example      # loaded: yes
self-loop example-hello
self-loop plugin disable example
```

最小模板（完整可运行版本见 `plugins/template/`）：

```toml
[plugin]
id = "my-plugin"
name = "我的插件"
version = "0.1.0"
api_version = "1"
description = "说明"
entrypoint = "plugin.py:Plugin"
enabled = false
requires = []
```

```python
class Plugin:
    def register(self, ctx):
        def _hello():
            print("hello")

        ctx.register_cli_command("my-plugin-hello", _hello, help="示例")

    def unload(self):
        pass
```

## 10. 边界（当前不做）

- 当前三方分类：内核（SPI/运行时/调度/DB/AI Gateway/审计等）；core 仓库随附的一方通用插件（`automation` / `review` / `capture` / `assistant`，默认禁用、由管理员显式启用；`assistant` 的只读工具循环会消费插件贡献的 `permission=read` AI 工具）；个人/集成插件（`garmin` / `health-review` / `visuals` / `weekly-visuals` / `radar` / `link-proxy` / `reader`，可启用/禁用/卸载，不影响核心启动）。不存在尚未迁出的个人运行时模块（`scripts/` 下的外部抓取工具仍可独立运行，不由服务核心导入）；
- 不提供 Web 插件安装/上传，不宣称沙箱或权限隔离；插件间协作通过清单 `provides`/`consumes`/`conflicts_with` 声明、事件与公开服务（`consumes` 仅展示/诊断，缺失不阻止加载；硬依赖用 `requires`；owner 表与让位规则见 [ADR-008](adr/ADR-008-plugin-ownership-and-dependencies.md)）；
- 文件中心（内核，非插件）：侧边栏单一「文件中心」入口，内部为「最近」（`/artifacts`）/「我的文档」（`/uploads`，支持文件夹、上传、重命名、移动、删除）/「文件浏览」（`/artifacts?tab=browse` 或 `root`+`path`）三个 Tab；上传支持文档格式 `.md/.markdown/.txt/.docx/.xlsx/.pptx/.pdf/.csv/.json/.html/.htm/.xml`（Markdown 渲染，其他文本只读预览，二进制仅保存/下载）。内核贡献通用 `artifact_opener`、`file_source`、`file_center_section` SPI：PDF/Markdown/HTML 的「阅读」入口由可选的 `reader` 插件通过 opener 贡献；雷达插件的「报告结果/抓取正文/报告输入/原始数据」与「最新结果」区块通过文件源/最近区块贡献（默认禁用，禁用/卸载即消失，文件保留；内核模板不含 `reader`/`radar` 专用判断）；
- `async register` 仅 best-effort 调度，推荐同步注册；复杂初始化应在首次使用或事件回调中完成；
- 发现/加载失败只禁用并记录，在 `doctor` 提示。
