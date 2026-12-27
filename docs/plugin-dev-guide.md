# SelfLoop 插件开发指南（从流程到上线）

> 本页面向**插件开发者**：把「模板 → 配置 → 钩子 → 测试 → 启停/卸载」串成一条可执行路径。
> 事实来源：插件运行时/清单/生命周期/贡献点细节见 [docs/plugins.md](plugins.md)；流程与代码符号对照见 [docs/flows.md](flows.md)；架构决策见 [ADR-002](adr/ADR-002-plugin-spi-and-contributions.md)。
> 当前尚未实现、不要当成已有能力：`CaptureSource` 进入运行时注册、Web 端插件安装/上传、插件沙箱/权限隔离、`interval`/`condition` 调度。已实现：插件的 `permission=read` AI 工具会进入助手（`/assistant`）只读工具循环（issue #26，写工具仍不会直接执行，只能经助手建议 + 用户确认）。清单 `provides`/`consumes`/`conflicts_with` 已实现（见 [ADR-008](adr/ADR-008-plugin-ownership-and-dependencies.md) 与 [docs/plugins.md](plugins.md) §2）。

## 0. 推荐阅读路径

1. [docs/flows.md](flows.md)：先看「全景图」和「流程术语 ↔ 代码符号对照表」，确定你的功能属于哪条流程（启动/周期与上卷/捕获与复盘/请求投递/AI 工作流/定时 Job）。
2. [docs/plugins.md](plugins.md)：运行时如何发现/校验/加载/卸载插件，清单字段、`PluginContext`、事件总线、`plugin_migrations`、配置与启停优先级。
3. [docs/adr/ADR-002-plugin-spi-and-contributions.md](adr/ADR-002-plugin-spi-and-contributions.md)：内核与插件依赖方向（插件只 import 内核公开接口 + 自己的代码，插件间不互相 import）、贡献点契约、失败隔离、非沙箱边界。
4. [plugins/template/](../plugins/template/)：最小可复制模板（`plugin.toml` + `plugin.py`），演示 JobHandler / ReviewSectionProvider / CLI 三类贡献与 `provides`/`consumes`/`conflicts_with` 声明示例。
   - 自描述声明：`provides = ["kind:id", ...]` 声明你拥有的 artifact（如 `job_handler:my-plugin.echo`、`review_section:my-plugin.weekly`、`cli:my-plugin`），`consumes = [...]` 声明期望别人提供的 artifact（仅展示/诊断，缺失不阻止加载；硬依赖用 `requires`），`conflicts_with = ["other-plugin"]` 声明互斥（对方启用时你的插件声明式让位，不加载/不注册，`plugin info` 会显示 `conflict_reason`）。内置 owner 表见 [ADR-008](adr/ADR-008-plugin-ownership-and-dependencies.md)；改完用 `self-loop plugin info <id> --graph` 查看依赖/被依赖/冲突关系。
5. 需要更全示例时看 [plugins/example/](../plugins/example/)（JobHandler / ReviewSectionProvider / CLI / API / UI nav / Event / `config_schema`）。

> 安全与策略提醒（贯穿全文）：
> - **设置中心仅 admin**：`/settings` 及 `/settings/*`（插件、账号、配置、模型、插件贡献的设置 Tab）都只对 `admin` 可见/可写；未登录走登录跳转，非 admin 返回 403；写请求要 CSRF（页面表单 `_csrf` 或 `X-CSRF-Token`）。插件自己贡献的设置页面/路由**必须自行校验 admin**（参考 `plugins/review/settings_pages.py` 的 `_require_admin`）。
> - **插件非沙箱**：进程内 Python 插件是受信任代码，`capabilities` 只用于展示/审计，不构成权限边界；Web 端不提供任意安装；只放置/启用可信插件。
> - **默认禁用策略**：仓库所有内置/示例/模板插件清单都是 `enabled = false`，新插件默认禁用，必须由管理员显式启用（CLI 或设置页），并且没有批量开启入口。

## 1. 插件如何挂到流程上

先找流程环节，再选贡献点，最后参考已有插件的最小实现。下表对齐 [docs/flows.md](flows.md) 的六条流程：

| 流程步骤 | 可用贡献点 | 在流程中生效的位置 | 示例插件 / 文件 | 关键测试 |
| --- | --- | --- | --- | --- |
| 1. 启动与插件加载 | 入口 `register(ctx)` / `unload()`/`shutdown()`；`subscribe_event("plugin.loaded"/"plugin.unloaded")` | `create_app` 构造时 `PluginRuntime.load_all()`；lifespan `apply_migrations`；关闭 `unload_all()` | `plugins/template/plugin.py`、`plugins/example/plugin.py` | `tests/unit/test_plugin_runtime.py`、`tests/unit/test_plugins.py` |
| 1. 设置页（插件管理/配置） | `config_schema` + `ctx.config`；`settings_section` UI slot | `/settings/plugins` 热启停与详情；`/settings/config` 配置表单；`/settings` 设置 Tab | `plugins/garmin/plugin.toml`（`data_dir`）、`plugins/example/plugin.toml`（`greeting`/`verbose`）、`plugins/review/plugin.py`（`settings_section` → `/settings/periods`） | `tests/api/test_settings_plugins.py`、`tests/api/test_settings_config.py`、`tests/api/test_settings_pages.py`、`tests/api/test_navigation.py` |
| 2. 周期生成与上卷 | `APIRouter`/`APIRoute`（页面/API）、`CLICommand`、`settings_section`（多年块/边界归属在 `/settings/periods`） | `/periods*`、`/settings/periods`；领域服务在 kernel `services.{periods,rollup,review_cadence}` | `plugins/review/plugin.py` + `pages.py`/`period_pages.py`/`settings_pages.py`/`cli.py` | `tests/unit/test_periods_reviews.py`、`tests/unit/test_rollup.py`、`tests/api/test_settings_pages.py`、`tests/api/test_period_pages.py` |
| 3. 捕获 → 证据 → 周复盘 | `APIRouter`/`APIRoute`（`/capture`）、`JobHandler`（`capture.poll`）、`ReviewSectionProvider`（给旧周总结加区块）；收件箱作为智能体页组第四 Tab（`agent_tabs.html`，由 `loaded_plugins` 控制显示） | `/capture` 收件箱；`/periods/{kind}/{key}` 证据与计划项；`/summaries` 周总结通过 `review_sections.collect_review_sections` 聚合 | `plugins/capture/plugin.py`（`/capture`、`capture.poll`）、`plugins/garmin/plugin.py`（`ReviewSectionProvider` + `health` CLI）、`plugins/health-review/plugin.py`（让位兼容） | `tests/unit/test_captures.py`、`tests/unit/test_review_sections.py`、`tests/unit/test_review_plugins.py`、`tests/api/test_agent_inbox_tab.py`、`tests/unit/test_personal_plugins.py` |
| 4. 请求与投递 | 主要订阅事件：`request.created`、`request.status_changed`、`request.delivered`、`delivery.created`；页面/API 由内核提供 | `/agents`、`/requests`、`/deliveries`；`services.requests`、`services.delivery` | `plugins/example/plugin.py`（订阅 `request.created` 示例） | `tests/unit/test_delivery.py`、`tests/unit/test_plugin_runtime.py`（requests 事件）、`tests/api/test_collab_api.py` |
| 5. AI Gateway 与 AI 工作流 | `register_ai_tool`（`ToolRegistry`）、`register_prompt`（`PromptRegistry`）；页面/审计由 `assistant` 插件与内核提供 | AI Gateway `invoke` 使用插件工具/提示词；`/ai/audit` 展示审计与反馈 | `plugins/assistant/plugin.py`（`/assistant`、`/ai/audit`、`/api/v1/plugins/assistant/info`）；工具/prompt 贡献示例见 `tests/api/test_ai_api.py` | `tests/api/test_ai_api.py`、`tests/unit/test_ai_gateway.py`、`tests/unit/test_prompt_registry.py`、`tests/unit/test_tool_registry.py` |
| 6. 定时 / Job | `register_job_handler`；导航/页面/API 由 `automation` 提供 | `SchedulerManager.tick` 按 `handler_id_for_schedule` 调用 handler；结果按 `JobResult.status` 记录/跳过/停用 | `plugins/automation/plugin.py`（`automation.argv`）、`plugins/capture/plugin.py`（`capture.poll` 占位返回 `skipped`） | `tests/unit/test_job_handlers.py`、`tests/unit/test_scheduler.py`、`tests/unit/test_plugin_runtime.py` |
| 个人/集成页面（Garmin/可视化/周可视化/技术雷达/链接代理/文档阅读） | `APIRouter`/`APIRoute`、`CLICommand`（Typer 子命令组）、`UISlot("nav")`、`ReviewSectionProvider`、`artifact opener` | `/visuals`（通用 JSON 渲染）、`/visuals/weekly` + `/visuals/refresh`（`weekly-visuals`，`requires=["visuals"]`）、`/results`、`/links` `/l/{id}` `/api/v1/links`、`health` / `radar`（兼容 `tech-radar`）CLI、`/reader*`（`reader`，无 `nav`） | `plugins/garmin/`、`plugins/visuals/`、`plugins/weekly-visuals/`、`plugins/radar/`、`plugins/link-proxy/`、`plugins/reader/` | `tests/unit/test_personal_plugins.py`、`tests/unit/test_link_proxy_plugin.py`、`tests/api/test_visuals_pages.py`、`tests/api/test_visuals_generic_pages.py`、`tests/unit/test_visual_render.py`、`tests/unit/test_garmin_health.py`、`tests/unit/test_garmin_runs.py`、`tests/api/test_reader_plugin.py`、`tests/unit/test_artifact_openers.py`、`tests/unit/test_reader_renderers.py` |

> 说明：内置 `review`/`capture`/`assistant`/`automation` 是「一方通用插件」，个人/集成插件是 `garmin`/`health-review`/`visuals`/`weekly-visuals`/`radar`/`link-proxy`/`reader`（`weekly-visuals` 是 `visuals` 的消费者插件，`requires=["visuals"]`，演示插件依赖与复用通用内核服务 `services.visual_render`/`weekly_visuals`；`reader` 演示通用 `artifact_opener` 贡献点与插件自管表幂等初始化）；领域服务（`services/periods.py` 等）仍在内核中，插件主要贡献入口（页面/API/CLI/导航/设置 Tab/区块/JobHandler/文件 opener）。新插件应优先只调用这些公开 service，不直接写 SQL。

## 2. 从模板到上线

以下步骤全部在当前仓库根目录执行（`uv run` 使用项目环境）。

### 2.1 复制模板并改清单

```bash
cp -r plugins/template plugins/my-plugin
```

编辑 `plugins/my-plugin/plugin.toml`：

```toml
[plugin]
id = "my-plugin"                # 必填，kebab-case，全局唯一（复制模板后必须改掉 template）
name = "我的插件"                # 必填
version = "0.1.0"               # 必填，semver
api_version = "1"               # 必填，当前内核兼容主版本 1
description = "一句话说明"       # 可选
entrypoint = "plugin.py:Plugin" # 可选；相对 .py 路径:attr / 点分模块:attr / 模块名
enabled = false                 # 保持 false：遵循默认禁用策略，由管理员显式启用
requires = []                   # 可选；依赖声明，如 ["garmin>=0.1.0"]

[plugin.capabilities]           # 可选；仅展示/审计，不是沙箱
ui = true
ai = false

[plugin.contributions]          # 可选；声明性元数据，供审计/文档（不会自动注册任何东西）
job_handlers = ["my.handler"]
review_sections = ["my.section"]
cli_commands = ["my-cli"]
api_routes = ["/api/v1/plugins/my-plugin/info"]
ui_slots = ["nav", "settings_section"]
```

**清单字段现状**（`task_center.plugins.PluginManifest`，详见 [docs/plugins.md §2](plugins.md#2-清单字段pluginmanifest)）：

| 字段 | 现状 | 说明 |
| --- | --- | --- |
| `id` / `name` / `version` / `api_version` | ✅ 已实现并校验 | `id` 必须 kebab-case；`version` 必须 semver；`api_version` 当前只兼容 `"1"` |
| `description` | ✅ 已实现 | 可选字符串 |
| `entrypoint` / `module` | ✅ 已实现 | `plugin.py:Plugin`、`plugin.py`、`pkg.mod`、`pkg.mod:Plugin`；无入口时只登记元数据（`loaded: false`） |
| `requires` | ✅ 已实现 | `id` 或 `id>=x.y` 简单约束；缺失/被禁用/版本不满足/成环则拒绝加载；禁用被依赖插件会连带卸载依赖方 |
| `enabled` | ✅ 已实现 | 清单默认值；**仓库内置/示例/模板均为 `false`**；实际启用还受 `plugins-state.json` / `[plugins]` 优先级影响 |
| `capabilities` | ✅ 已实现（仅元数据） | 展示/审计用途，不是权限边界 |
| `contributions` | ✅ 已实现（仅元数据） | 表或数组，原样保留供审计/文档；**注册贡献点是 `plugin.py` 里调用 `ctx.register_*` 完成的，不是靠清单声明** |
| `config_schema` | ✅ 已实现 | `[plugin.config_schema.<key>]`，驱动设置中心「配置」Tab 渲染/校验/保存；详见 §2.6 |
| `provides` / `consumes` | ✅ 已实现（展示/诊断） | `kind:id` 字符串数组（非空、无重复）：`provides` 声明你拥有的 artifact（注册表据此算 owner 表并诊断重复提供冲突）；`consumes` 声明期望别人提供的 artifact（仅展示/诊断/影响分析，缺失不阻止加载；硬依赖用 `requires`）。见 [ADR-008](adr/ADR-008-plugin-ownership-and-dependencies.md) |
| `conflicts_with` | ✅ 已实现 | kebab-case 插件 id 数组（不含自身/无重复）；对方已发现且启用时本插件声明式让位（`disabled`，`conflict_reason = "conflict_with:<id>"`，不加载/不注册）；对方禁用/不存在时正常加载。`plugin info`/`--graph`、`/settings/plugins/{id}` 可见（列表只保留 ID/名称/版本/API/状态/操作列） |

> 入口解析与发现：`PluginRegistry.discover()` 扫描项目根 `plugins/<id>/plugin.toml`（相邻 `plugin.py`）、`plugins/*.toml` 单文件清单，以及 Python entry points group `task_center.plugins`。同一个 id 只加载一次。

### 2.2 编写 `plugin.py` 的 `register(ctx)`

生命周期对象需提供 `register(ctx)`（**同步**调用，推荐在 `register` 内只做注册，不做 I/O；返回 awaitable 仅 best-effort 调度），可选 `unload()` 或 `shutdown()`（同步，禁用/卸载时调用）。作为类（如 `class Plugin`）会无参实例化；作为模块时直接调用模块级 `register`。

```python
from __future__ import annotations

from typing import Any

import typer

from task_center.jobs import JOB_STATUS_SUCCESS, JobContext, JobResult
from task_center.review_sections import ReviewContext, ReviewSection


class MyReviewSectionProvider:
    id = "my.section"
    order = 700

    async def section(self, ctx: ReviewContext) -> ReviewSection | None:
        return ReviewSection(
            id="my.section",
            title="我的区块",
            content=f"- 来自 my-plugin：{ctx.week}",
            order=700,
            source_refs=("my-plugin",),
            allow_ai_rewrite=False,
        )


class MyJobHandler:
    async def run(self, ctx: JobContext) -> JobResult:
        return JobResult(
            status=JOB_STATUS_SUCCESS,
            outcome="my.handler",
            message=f"fired for task={ctx.task_id}",
        )


class Plugin:
    def __init__(self) -> None:
        self.config: dict[str, Any] = {}

    def register(self, ctx: Any) -> None:
        # ctx: plugin_id / manifest / config / app_config / registry / db(或 database，lifespan 后可用)
        #      event_bus / migrations
        self.config = dict(ctx.config)

        ctx.register_job_handler("my.handler", MyJobHandler())
        ctx.register_review_section_provider(MyReviewSectionProvider())

        def _hello() -> None:
            typer.echo(f"my-plugin says hello ({self.config.get('greeting', 'hello')})")

        ctx.register_cli_command("my-cli", _hello, help="我的插件示例命令")

        async def _info() -> dict[str, Any]:
            return {"plugin": ctx.plugin_id, "config": dict(ctx.config)}

        ctx.register_api_route("/api/v1/plugins/my-plugin/info", _info, name="my_plugin_info")
        ctx.register_ui_slot("nav", {"title": "我的插件", "href": "/api/v1/plugins/my-plugin/info"})
        ctx.subscribe_event("request.created", lambda payload: None)
        ctx.register_migration(ctx.manifest.version, "initial")

    def unload(self) -> None:
        # 可选：清理自有资源；贡献点由运行时自动撤销
        return None
```

示例插件 `plugins/example/plugin.py` 演示了 `APIRouter`/`register_api_route`、`config_schema` + `ctx.config`、事件订阅与 `unload()`；内置插件通常把页面/API/CLI 拆在同目录兄弟模块，用 `importlib.util.spec_from_file_location` 加载并给模块名加唯一后缀，避免污染 `sys.modules`（见 `plugins/review/plugin.py` 的 `_load_sibling`）。

### 2.3 启用与检查

```bash
# 方式 A：CLI（持久化到 <data_dir>/plugins-state.json，对新进程/重启生效）
uv run self-loop plugin enable my-plugin
uv run self-loop plugin info my-plugin      # 查看 id/version/状态/loaded/error/贡献
uv run self-loop doctor                     # 插件汇总、错误隔离提示、默认禁用策略提示

# 方式 B：服务运行中由 admin 在 设置 → 插件（/settings/plugins）热启用/禁用
#   等价请求：POST /settings/plugins/my-plugin/enable|disable（需 admin + CSRF）
uv run self-loop my-cli                     # 若沿用示例命令名，验证动态子命令挂载
```

- 启用优先级：`<data_dir>/plugins-state.json`（`plugins` 布尔，最高） > `[plugins.<id>].enabled` > `[plugins] disabled` > `[plugins] enabled` 白名单 > 清单 `enabled`。环境变量 `TASK_CENTER_PLUGINS_ENABLED` / `TASK_CENTER_PLUGINS_DISABLED` 仍可用。
- 状态为 `error` 的插件不能直接 enable；先修复清单/代码，再 `plugin enable` 或重启。CLI `plugin enable/disable` **不重写 `self-loop.toml`**（保留注释/格式），只写 JSON sidecar。
- 服务运行中热启停：`PluginRuntime.enable_plugin` 会加载目标及被阻塞的已启用依赖方，并刷新周卡片/首页；`disable_plugin` 会先卸载已加载的依赖方。加载失败会把插件置 `error` 并记录，设置页显示错误，不影响其它插件与核心。
- 若插件清单含 `config_schema`，可在 `/settings/config` 为它填配置（见 §2.6）。

### 2.4 测试与验收

- 编写/运行测试时可参考：
  - 运行时/贡献/事件/迁移：`tests/unit/test_plugin_runtime.py`；
  - 清单发现/依赖/启停优先级：`tests/unit/test_plugins.py`；
  - 内置插件：`tests/unit/test_review_plugins.py`（review/capture/assistant）、`tests/unit/test_personal_plugins.py`（garmin/health-review/visuals/weekly-visuals/radar/link-proxy）、`tests/unit/test_link_proxy_plugin.py`（link-proxy 独立性与热启停）、`tests/api/test_reader_plugin.py` + `tests/unit/test_artifact_openers.py` + `tests/unit/test_reader_renderers.py`（reader 与通用 artifact opener）；
  - 设置页热启停/配置/导航：`tests/api/test_settings_plugins.py`、`tests/api/test_settings_config.py`、`tests/api/test_settings_pages.py`、`tests/api/test_navigation.py`；
  - AI 工具/prompt 贡献：`tests/api/test_ai_api.py`。
- 仓库级检查：`uv run pytest -q`、`uv run ruff check .`、`uv run ruff format --check .`、`uv run mypy src scripts`。`tests/unit/test_repo_hygiene.py` 会检查模板可复制、README/文档链接存在等。
- 可复制性的守卫测试：`tests/unit/test_repo_hygiene.py::test_plugins_template_ready_to_copy`（复制目录改 `plugin.toml` 后应可直接加载）。

### 2.5 禁用 / 卸载验证

```bash
uv run self-loop plugin disable my-plugin
# 或 admin 在 /settings/plugins 点「禁用」（热生效）
```

- 禁用后应在下一次创建 app/CLI 或热卸载时观察到：插件相关页面/API 404、导航条目消失、设置 Tab 消失、CLI 子命令消失、JobHandler 被撤销、ReviewSectionProvider 不再贡献（周总结仍生成但无该区块）、事件订阅取消、AI 工具/prompt 撤销。
- 卸载（移除代码）：删除 `plugins/my-plugin/` 目录；`<data_dir>/plugins-state.json` 里残留的 `plugins`/`configs` 条目不影响启动（未知插件忽略）。若插件登记过 `plugin_migrations`，该表记录保留（孤儿数据只读是预期行为）。
- 核心回归基线：禁用/移除任何非内核插件后，核心仍能启动并完成 `/health`、`/login`、`/settings`（admin）、`/agents`、`/requests`、`/deliveries` 等（参见 `tests/api/test_settings_plugins.py::test_fresh_install_all_bundled_plugins_disabled_and_core_works` 与 `tests/unit/test_review_plugins.py`、`tests/unit/test_personal_plugins.py`）。

### 2.6 配置（`config_schema` / `ctx.config` / 设置中心）

清单声明（每个 key 一张表）：

```toml
[plugin.config_schema.data_dir]
label = "数据目录"
type = "path"                 # string(默认) | text | boolean | integer | number | path | select
default = "var/my-plugin"
required = true               # 默认 false
restart_required = true       # 默认 false；页面显示「需重启生效」徽标（仅提示）
help = "说明文字"
placeholder = "var/my-plugin"

[plugin.config_schema.mode]
type = "select"
options = ["fast", "slow"]    # select 必填的非空字符串数组
default = "fast"
```

- **校验**：清单校验会拒绝非法 `type`、类型不匹配的 `default`、缺失/不含默认值的 `options` 等（`PluginManifestError`，插件被隔离为 `error`）。
- **保存**：`GET /settings/config`（仅 admin）列出所有带 `config_schema` 的插件卡片；`POST /settings/config/{plugin_id}`（仅 admin + CSRF）按 schema 解析表单，校验失败不落盘并 303 带 `error=`；成功写 `<data_dir>/plugins-state.json` 的 `configs[plugin_id]`（原子替换，保留 `plugins` 布尔与其他插件配置）。文件形如 `{"plugins": {"my-plugin": true}, "configs": {"my-plugin": {"greeting": "hi"}}}`。
- **热应用**：保存后 `PluginRuntime.apply_plugin_config` 合并配置并热重载（已启用插件 unload→reload；禁用插件只保存不加载；`error` 且持久化为启用的插件会重试加载，仍失败则保持 `error` 并显示错误，不改写启用布尔）。
- **读取 `ctx.config`**：`ctx.config` 是 `plugins-state.json` 的 `configs[<id>]` 与 `self-loop.toml [plugins.<id>]` 合并后的 dict（state 覆盖同 key，保留 TOML 其他 key）。**schema 的 `default` 不会自动注入 `ctx.config`**——它用于设置页显示与保存校验时对缺省字段兜底（`boolean` 缺省为 false；可选 `integer`/`number`/`select` 空值填 `default`；`string`/`path` 空值为 `""`）。因此插件读取配置时应自行兜底默认值，如 `plugins/example/plugin.py` 的 `self.config.get("greeting", "hello")`。
- **`restart_required`**：只作提示徽标；保存总会尝试热重载，但若插件在 `register` 时建立了进程级资源（如数据库连接/外部工具句柄），请提示管理员重启。
- 全局配置：`ctx.app_config` 是完整 `Config`（只读使用，不要修改），`ctx.db`/`ctx.database` 在 lifespan 打开数据库后可用（`create_app` 返回时可能为 `None`；CLI `plugin list/info` 上下文同理）。

### 2.7 文件中心 opener（`artifact_opener`）与插件自管表

如果插件想为文件中心的单个文件提供操作入口（如「阅读」「编辑」「预览」），使用通用 `artifact_opener` 贡献点（不要把入口写进内核模板，内核也不认识任何具体插件 id）：

```python
from urllib.parse import quote


class Plugin:
    def register(self, ctx):
        def _url_builder(artifact: dict) -> str:
            # artifact 含 root_id/relative/name/suffix 等；URL 用相对引用，必须返回站内绝对路径
            return "/my-open?path=" + quote(str(artifact.get("path") or ""), safe="")

        ctx.register_artifact_opener(
            {
                "title": "打开",  # 按钮文字（非空）
                "suffixes": [".md", ".txt"],  # 大小写不敏感，自动补前导点并去重
                "url_builder": _url_builder,  # 必填，可调用；返回 / 开头、非 //、不含 \ 或控制字符
            }
        )
```

契约与边界（详见 [docs/plugins.md §4](plugins.md#4-plugincontext-与贡献点)）：

- `plugin_id` 由运行时注入并记录所有权，插件不能伪造；禁用/卸载时 opener 随其它贡献点自动撤销（`runtime.artifact_openers()` / `artifact_opener_entries(artifact, kind=...)` 只返回已加载插件）。
- 文件中心 `/artifacts` 只对普通文件（目录不显示）且后缀匹配时渲染按钮；`/artifacts/view` 详情页同样渲染；原有上传/列表/预览/下载不变。
- opener 只负责生成入口 URL；插件路由必须复用内核文件中心访问范围（`task_center.services.artifacts.readable_roots` + `read_artifact_bytes`，与 `/artifacts` 相同的 owner/realpath/后缀/大小检查），不能直接接受任意文件系统路径。
- 参考实现：`plugins/reader/plugin.py`（`/reader?path=...`，无 `nav` slot）与测试 `tests/unit/test_artifact_openers.py`、`tests/api/test_reader_plugin.py`。
- issue #39 扩展：文件中心最近/文档/浏览/预览均渲染 opener 按钮；artifact 映射包含 `root_id`/`relative`/`name`/`suffix`/`source_id`/`group` 等字段（不要输出绝对 `path`）。

### 2.7.1 文件源（`file_source`）与最近区块（`file_center_section`）

如果插件生成了一类结果文件，想自动出现在文件中心（而不是改内核模板），注册一个物理文件源；需要最近页卡片时再注册结构化区块：

```python
class Plugin:
    def register(self, ctx):
        ctx.register_file_source(
            {
                "id": "my-plugin",
                "root": "var/my-plugin",  # 必须在 artifacts.roots 中配置
                "views": [
                    {
                        "id": "output",
                        "title": "我的结果",
                        "description": "生成的报告与导出",
                        "group": "result",  # result | document | custom | raw
                        "base_path": "output",  # root 内的相对子目录
                        "include_in_recent": True,
                        "show_in_quick": True,
                        "order": 40,
                    }
                ],
            }
        )
        ctx.register_file_center_section(
            {
                "slot": "recent",
                "id": "my-plugin.latest",
                "title": "最新结果",
                "order": 40,
                "provider": latest_section_provider,  # (context) -> dict | awaitable
            }
        )
```

契约与边界：

- `root` 只允许引用 `artifacts.roots` 允许根，不能借文件源越出安全边界；内核统一生成 `root_id + relative` URL，浏览器不出现绝对路径。
- `views` 按 `group` 分组渲染：`result` 结果、`document` 文档、`custom` 其他、`raw` 高级（默认不进入最近更新）；`show_in_quick` 决定快捷入口，`include_in_recent` 决定最近文件聚合。同一 root 被插件视图覆盖时隐藏通用平铺入口。
- `file_center_section` provider 返回结构化数据（`title`/`subtitle`/`badges`/`warning`/`entries`/`actions`），条目的 `artifact_path` 由内核转相对链接，越界引用被忽略并记录 warning；provider 可同步或异步，抛错只跳过本区块。不要返回原始 HTML。
- 禁用/卸载后文件源与区块自动消失，磁盘文件保留，插件专属路由 404；运行时接口 `runtime.file_sources()` / `runtime.file_center_sections("recent")` 只返回已加载插件贡献。
- 参考实现：`plugins/radar/plugin.py`（注册 `radar` 文件源与 `radar.latest` 最近区块，保留 `/results` 兼容）与测试 `tests/unit/test_file_center_plugins.py`、`tests/api/test_file_center_redesign.py`。

**插件自管表幂等初始化提示**：`ctx.register_migration(version, note)` / `ctx.migrations.register(...)` 只登记版本号到 `plugin_migrations`，**不执行建表 SQL**。如果插件需要自己的表（如 `reader` 的 `reader_documents`/`reader_blocks`/`reader_notes`/`reader_messages`），请在首次使用（或路由处理）时自行执行幂等 DDL（`CREATE TABLE IF NOT EXISTS` / `CREATE INDEX IF NOT EXISTS`），并可使用一个进程内/模块级标记避免重复执行；不要修改内核 `SCHEMA_VERSION`，也不要假设 `plugin_migrations` 会帮你建表。禁用/卸载时保留插件表与数据（原文件不删除、笔记可重新启用后读取）。

### 2.8 设置 Tab（`settings_section`）

插件贡献管理员设置页 Tab 的方式：

```python
ctx.register_ui_slot(
    "settings_section",
    {"title": "我的设置", "href": "/settings/my-plugin", "widget": "tab"},
)
# 同时注册自己的设置路由（务必 admin only + CSRF），参考 plugins/review/settings_pages.py
ctx.register_api_router(my_settings_router)
```

- `build_context` 的 `plugin_settings_entries = runtime.ui_slot_entries("settings_section")` 注入 `settings_tabs.html`；核心设置页 `/settings` 只对 admin 可访问，Tab 列表包含核心六个（设置/插件/账号/配置/模型/导航）+ 已启用插件贡献的 Tab；热启停时 Tab 随启用/卸载增删；禁用/卸载后路由撤销（404）并回退到空态/其他 Tab。
- 插件 `nav` slot 条目会出现在侧边栏与命令面板（`/api/v1/nav`），管理员可在设置中心「导航」Tab（`/settings/nav`）隐藏或调整顺序（偏好写入 `<data_dir>/plugins-state.json` 的 `nav` 键；隐藏仅影响侧边栏/命令面板，不等于禁用插件）。插件无需感知该偏好。
- 已实现示例：`review` 插件贡献「周期」Tab（`/settings/periods`：多年块新建/删除、边界归属决定、复盘节奏只读展示，admin only，仅操作 admin 自己空间，不接受 `owner_id`）。
- 插件贡献的设置页面**必须自己校验 admin**（非 admin 403；未登录走登录跳转），并走与核心页面一致的 CSRF 表单。

## 3. 钩子对照表

所有 `ctx.register_*` / `ctx.subscribe_event` 均按 `plugin_id` 记录所有权，禁用/卸载时自动撤销；冲突/重复注册会记录贡献错误并跳过，不拖垮插件（详见 [docs/plugins.md §4](plugins.md#4-plugincontext-与贡献点)）。

| 钩子（`PluginContext` 方法） | 生效的流程环节 | 行为与边界 | 测试示例文件 |
| --- | --- | --- | --- |
| `register_job_handler(handler_id, handler)` | 定时 / Job（§6） | 注册到 `task_center.jobs` 全局注册表；`handler` 实现 `async def run(ctx: JobContext) -> JobResult`；冲突/重复跳过；禁用/卸载撤销。内置 `automation.argv` 由 `automation` 注册；`capture.poll` 为占位 | `tests/unit/test_plugin_runtime.py`、`tests/unit/test_job_handlers.py`、`tests/unit/test_review_plugins.py`、`tests/api/test_settings_plugins.py` |
| `register_review_section_provider(provider)` | 捕获 → 证据 → 周复盘（旧 `/summaries` 聚合） | 注册到 `task_center.review_sections`；实现 `async def section(ctx: ReviewContext) -> ReviewSection \| list[ReviewSection] \| None`；按 `order` 排序；provider 抛异常会被记录并跳过 | `tests/unit/test_review_sections.py`、`tests/unit/test_plugin_runtime.py`、`tests/unit/test_personal_plugins.py`、`tests/unit/test_garmin_health.py` |
| `register_api_router(router, prefix=None)` | 任一路径的页面/API 入口 | `app.include_router(router, prefix=...)`；禁用/卸载移除该插件新增路由（404）；无 FastAPI app 上下文（`plugin list`/`doctor`）时为空操作 | `tests/unit/test_plugin_runtime.py`、`tests/unit/test_review_plugins.py`、`tests/unit/test_personal_plugins.py`、`tests/api/test_settings_plugins.py` |
| `register_api_route(path, endpoint, methods=("GET",), name=None)` | 单个 JSON/页面路由 | `app.add_api_route`；`endpoint` 可为 async；卸载移除；无 app 时为空操作；重复路径可被既有路由遮蔽/冲突需自测 | `tests/unit/test_plugin_runtime.py`、`tests/api/test_ai_api.py`、`tests/api/test_settings_config.py`、`tests/unit/test_personal_plugins.py` |
| `register_cli_command(name, callback, help="")` | CLI 入口（`self-loop <name>`，别名 `task-center`） | 接受普通可调用对象或 `typer.Typer` 子命令组；`name` 只能字母数字/`-`/`_`；重名冲突跳过；禁用/卸载后命令消失；CLI 运行时惰性加载启用插件 | `tests/unit/test_plugin_runtime.py`、`tests/unit/test_review_plugins.py`、`tests/unit/test_personal_plugins.py`、`tests/unit/test_ai_api.py`（`ai` CLI 与贡献） |
| `register_ui_slot(slot, entry)` | 导航 / 设置 Tab / 其他查询型 slot | `"nav"` 条目渲染到 `base.html` 侧边栏（admin 才能看到「设置」入口；非 admin 不可见）；`"settings_section"` 条目作为设置 Tab（`widget: "tab"`）；同 slot 同 `title+href` 冲突跳过；禁用/卸载撤销；其他 slot 可通过 `runtime.ui_slot_entries(slot)` 查询 | `tests/unit/test_plugin_runtime.py`、`tests/api/test_navigation.py`、`tests/api/test_settings_pages.py`、`tests/api/test_settings_plugins.py` |
| `register_artifact_opener(opener)` | 文件中心列表/详情页的单文件操作入口 | `opener` 含 `title`/`suffixes`/`url_builder`，`plugin_id` 由运行时注入；仅普通文件且后缀匹配时渲染；URL 必须站内 `/` 开头（`//`、`\`、控制字符拒绝）；禁用/卸载撤销；插件路由复用 `services.artifacts` 访问检查；示例见 §2.7 与 `plugins/reader/plugin.py` | `tests/unit/test_artifact_openers.py`、`tests/api/test_reader_plugin.py` |
| `register_file_source(source)` | 文件中心「文件浏览」左侧数据源、快捷入口与最近更新 | `source` 含 `id`/`root`/`views`；`root` 必须在 `artifacts.roots` 允许根内；view 含 `id`/`title`/`group`/`base_path`/`include_in_recent`/`show_in_quick`/`order`；禁用/卸载撤销；示例见 §2.7.1 与 `plugins/radar/plugin.py` | `tests/unit/test_file_center_plugins.py`、`tests/api/test_file_center_redesign.py` |
| `register_file_center_section(section)` | 文件中心「最近」页结构化区块 | `slot`（当前 `recent`）、`id`/`title`/`order`/`provider`；provider 返回结构化 view model，条目 `artifact_path` 由内核转相对链接；失败只跳过本区块；禁用/卸载撤销；示例见 §2.7.1 与 `plugins/radar/plugin.py` | `tests/unit/test_file_center_plugins.py`、`tests/api/test_file_center_redesign.py` |
| `register_ai_tool(tool)` | AI Gateway 工具调用（§5）与助手只读白名单 | 接受 `ToolDefinition`、映射或带属性的对象；写入 `ToolRegistry`（带 `permission`/`requires_confirmation`/来源 `plugin:<id>`）；写工具默认需确认；重名冲突记录并跳过；禁用/卸载撤销。**助手的 `_allowed_read_tools` 包含内核只读工具 + 当前已加载插件贡献且 `permission=read` 的工具**（写工具即使来自插件也不会进入直接执行白名单）；插件只读工具调用使用当前 actor/owner context、回合超时预算与逐工具 `ai_tool_invocations` 审计（`source` 记录为模型触发来源）；工具 handler 可声明 `_context` 参数接收 `db`/`actor`/`owner_id`/`config`/`date_context`；内置参考实现：`plugins/github/plugin.py` 的 `github_activity` / `github_get_item`（issue #40，manifest `provides` 声明 `ai_tool:<name>`、`contributions.ai_tools` 列表、`capabilities.ai=true`；`self-loop ai tools` 启用时列出、禁用后消失） | `tests/api/test_ai_api.py`（`test_plugin_can_contribute_ai_tool_and_prompt`、`test_plugin_ai_tool_conflict_is_isolated`）、`tests/unit/test_assistant_reads.py`（`test_plugin_read_tool_allowed_and_write_tool_rejected`）、`tests/unit/test_github_assistant_tools.py`（GitHub 只读工具、禁用/卸载撤销、`ai tools` CLI、助手工具循环）、`tests/unit/test_tool_registry.py`、`tests/unit/test_ai_gateway.py` |
| `register_prompt(prompt)` | AI Gateway 提示词（§5） | 接受 `PromptTemplate` 或映射（`id`/`version`/`system`/`user`/`description`/`response_schema`）；同 `id@version` 冲突跳过；禁用/卸载撤销；版本化查询用 `PromptRegistry` | `tests/api/test_ai_api.py`、`tests/unit/test_prompt_registry.py`、`tests/unit/test_ai_gateway.py` |
| `subscribe_event(event, callback)` / `emit_event(event, payload)` | 请求/投递/插件生命周期联动 | 订阅自动归属插件，卸载自动取消；同步回调直接执行，async 回调有事件循环时 `create_task`、否则 `asyncio.run`；回调异常被捕获并记录在 `EventBus.errors()`，不影响其他订阅者。内核实际发出：`plugin.loaded`、`plugin.unloaded`、`request.created`、`request.status_changed`、`request.delivered`、`delivery.created` | `tests/unit/test_plugin_runtime.py`（事件隔离/取消/requests 事件）、`tests/unit/test_delivery.py`、`plugins/example/plugin.py` |
| `register_migration(version, note="")`（或 `ctx.migrations.register(...)`） | 启动时 `plugin_migrations` 登记 | 加载启用插件时自动登记清单版本（`note="manifest version"`）；`PluginRuntime.apply_migrations(database)` 在 lifespan 中幂等写入 `plugin_migrations(plugin_id, version, applied_at, note)`；登记失败会记录并禁用该插件 | `tests/unit/test_plugin_runtime.py::test_plugin_migrations_idempotent_and_recorded`、`tests/unit/test_plugins.py` |
| `ctx.config` / `ctx.app_config` / `ctx.db` / `ctx.event_bus` / `ctx.registry` / `ctx.plugin_id` / `ctx.manifest` | 所有环节 | 见 §2.2、§2.6；`ctx.db` 在 lifespan 打开 DB 后可用 | `plugins/example/plugin.py`、`tests/api/test_settings_config.py` |

## 4. 降级与失败

### 4.1 提供方被禁用后，消费方看到什么

| 提供方贡献点 | 提供方被禁用/卸载/加载失败后，消费方/用户看到 |
| --- | --- |
| `APIRouter` / `APIRoute` | 该插件注册的页面/API 返回 404；其他路由与内核正常（如 `review` 禁用后 `/periods*`、`/planner*`、`/summaries*`、`/settings/periods` 404，但内核 `/api/v1/periods*` 仍在；`automation` 禁用后 `/` 回退内核 dashboard，`/scripts*` 等 404） |
| `CLICommand` | `self-loop <cmd>`（及旧别名 `task-center <cmd>`）不再存在；CLI 重新创建时按当前状态加载（`review` 禁用后 `review`/`metrics`/`verify-week` 消失；`garmin` 禁用后 `health` 消失；`radar` 禁用后 `radar` 与兼容别名 `tech-radar` 消失） |
| `UISlot("nav")` | 侧边导航不显示该入口（`review` 禁用后不显示「周期」等；设置入口是内核 admin 专属，不受影响） |
| `UISlot("settings_section")` | 设置页无对应 Tab；`/settings` 仍可访问（核心五个 Tab + 空态/其他插件 Tab）；插件贡献的设置路由 404 |
| `artifact opener` | 文件中心列表与详情页不再渲染该插件的按钮（示例：`reader` 禁用后「阅读」消失、`/reader*` 404），目录/非匹配后缀本就不显示；文件中心原有上传/列表/预览/下载与其它插件 opener 正常；插件路由若仍被访问返回 404，已有上传文件与插件自管数据保留 |
| `JobHandler` | 注册表无该 handler；若已有 schedule 指向该 handler，调度器 tick 会记录「未知的 JobHandler」并 `disable_with_error` 停用该调度，不影响其它调度；`plugins-state` / `automation` 声明的 handler 被禁用时内核 fallback 也会移除（`_suppress_disabled_defaults`） |
| `ReviewSectionProvider` | `collect_review_sections` 不再包含该区块（如禁用 `garmin` 后旧 `/summaries` 周总结仍生成，但「本周数据」无健康/跑步行；`health-review` 在发现 `garmin` 时本就主动让位）；provider 抛异常时记录日志并跳过该 provider |
| `AITool` / `Prompt` | `PromptRegistry`/`ToolRegistry` 不再含该条目（`self-loop ai prompts|tools` 可见变化）；AI Gateway 其余 prompt/tool 正常；插件只读 AI 工具也不再出现在助手后续回合的工具白名单/`allowed_read_tools` 中 |
| 事件订阅 | 卸载自动取消订阅，后续事件不再回调；插件间传递的自定义事件同理 |
| `plugin_migrations` | 记录保留（只读孤儿），不阻止启动；重新启用时 `apply_migrations` 幂等跳过已登记版本 |

> 降级原则来自 [ADR-002](adr/ADR-002-plugin-spi-and-contributions.md)：贡献点即契约，卸载提供方后消费方降级（不显示对应 section/slot），不崩溃；核心不依赖任何非内核插件。

### 4.2 订阅 `plugin.loaded` / `plugin.unloaded`

```python
class Plugin:
    def register(self, ctx):
        self.loaded = []

        def _on_plugin_event(payload: dict) -> None:
            # payload 例：{"plugin_id": "review", "version": "0.1.0"}
            # 或 {"plugin_id": "review", "loaded": False}（仅元数据插件）
            # 或 {"plugin_id": "review"}（unloaded）
            self.loaded.append(dict(payload))

        ctx.subscribe_event("plugin.loaded", _on_plugin_event)
        ctx.subscribe_event("plugin.unloaded", _on_plugin_event)

    def unload(self):
        self.loaded.clear()  # 订阅本身由运行时自动取消
```

注意事件顺序与隔离：`_load_record` 在本插件 `register(ctx)` 成功后才发出自身 `plugin.loaded`；加载失败/被禁用的元数据插件会发出 `{"plugin_id": ..., "loaded": False}`；`unload_plugin` 在调用 `unload()`/撤销贡献后发出 `plugin.unloaded`。订阅回调抛异常不会打断加载/卸载，只记录到 `EventBus.errors()`。

### 4.3 失败隔离与错误诊断

- **加载期失败**（`PluginManifestError`/坏 TOML/导入失败/`register` 抛错/依赖缺失或被禁用/版本不满足/环/迁移登记失败）：插件被隔离为 `status=error` 并在 `runtime.errors()` 记录原因；其他插件与核心照常启动；贡献错误（重复/冲突）记录在该插件的贡献错误里但不一定把插件置 `error`。
- **运行期失败**：贡献回调异常（事件订阅、ReviewSectionProvider、JobHandler、AI 工具等）各自捕获隔离；HTTP 层统一错误处理（`AppError` → JSON `{"error":{"code","message"}}` 或错误页；未预期异常 500，不泄露堆栈到页面）。
- **诊断入口**：
  - CLI：`self-loop plugin list [--json]`（含 `status/loaded/error/contributions`、`default_disabled_policy`）、`self-loop plugin info <id> [--json]`、`self-loop doctor`（已加载/错误/禁用插件与修复提示、默认禁用策略提示、AI 状态）；
  - 页面：`/settings/plugins`（列表/状态/错误/启用/禁用，admin only）、`/settings/plugins/{id}`（详情与贡献，admin only）、`/settings/config`（配置校验错误/热重载失败提示）；
  - 事件：`EventBus.errors()`（测试/诊断用）。
- 常见修复：`status=error` 的插件先看 `plugin info`/`doctor` 的错误文本；`error` 状态不能直接 `enable`，修复代码/清单/依赖后重试；依赖被禁用时先启用依赖；配置保存后热重载失败会保留已保存配置与启用状态并显示错误。

## 5. 插件间协作约定

- **不要 import 其他插件的模块**。插件只 import：内核公开模块（`task_center.*` 的 SPI/服务/API 辅助如 `task_center.api.pages.create_templates`、`task_center.jobs`、`task_center.review_sections`、`task_center.tool_registry`、`task_center.prompt_registry`、`task_center.services.*`）以及自己的代码。内置插件加载兄弟模块时用 `importlib.util.spec_from_file_location` + 唯一模块名（见 `_load_sibling`），避免 `sys.modules` 污染。
- **靠 id 约定协作**：例如 `garmin` 贡献 `ReviewSectionProvider` 的区块 id `garmin.health`；`automation` 注册 JobHandler `automation.argv`（内核 `DEFAULT_JOB_HANDLER_ID`，调度器通过 `handler_id_for_schedule` 取 id，schedule 缺省走它）；`capture` 注册 `capture.poll`。约定 id 是跨插件/内核的公开契约，改名属于破坏性变更。
- **依赖声明用 `requires`**：如 `requires = ["garmin>=0.1.0"]`；依赖缺失/被禁用/版本不满足/环时拒绝加载该插件；禁用被依赖插件会连带卸载依赖方（`disable_plugin` 返回受影响 id）；启用被依赖插件会加载之前被阻塞的已启用依赖方。`requires` 只表达依赖与加载顺序，不会自动导入/调用对方代码。
- **通过事件与公开服务交互**：订阅 `request.created`/`request.status_changed`/`request.delivered`/`delivery.created`/`plugin.loaded`/`plugin.unloaded` 或 `ctx.emit_event("my-plugin.x", {...})` 发自定义事件；数据访问通过 `task_center.services.*` 公开函数（带 `actor`/`owner_id`，遵守 owner 隔离）。
- **health-review 与 garmin 的兼容现状**：`garmin` 插件同时提供 `health` CLI 与 `garmin.health` `ReviewSectionProvider`；`health-review` 是独立旧布局/兼容区块插件，它在 `register(ctx)` 中检查 `ctx.registry.list()`，一旦发现存在 `garmin` 插件（**无论启用还是禁用**）就主动让位不注册 provider，使 `garmin` 成为唯一健康区块来源（这样禁用 `garmin` 就能隐藏健康区块）。只有仅安装 `health-review`（无 `garmin`）的旧布局/测试中它才注册 provider。新插件不要再重复注册 `garmin.health`。
- **不跨插件共享状态**：不要假设其他插件已加载；不要读写其他插件的私有文件/配置；需要数据用公开服务或事件。插件注册的 `AITool`/`Prompt` 冲突（重名或同 `id@version`）会被记录并跳过，命名请加插件前缀（如 `myplugin.*`）。
- **贡献点冲突语义**：JobHandler/CLI/ReviewSectionProvider（同一插件只允许一个）/UI slot 同 `title+href`/AITool/Prompt 冲突时记录贡献错误并跳过，不抛异常拖垮插件。

## 6. 常见坑与检查清单

- [ ] 复制模板后已修改 `id`（kebab-case，不能仍叫 `template`）、`name`、`entrypoint` 指向正确文件/类。
- [ ] 清单保持 `enabled = false`（默认禁用）；用管理员显式启用测试，而不是改回默认启用。
- [ ] `register(ctx)` 同步完成、不做 I/O；需要读取数据库/配置的重逻辑放到请求处理或事件回调里，并用 `ctx.db`（lifespan 后才可用）判空。
- [ ] 页面/路由遵守登录、owner 隔离、CSRF；设置相关页面/路由自行 admin 校验（非 admin 403）。
- [ ] 插件自己声明的配置没有自动注入 schema `default` 到 `ctx.config`——读取时自行兜底；`config_schema` 类型/`options`/`default` 与读取逻辑一致。
- [ ] `settings_section` 条目同时注册对应路由；禁用后路由 404 且 Tab 消失（用热启停验证）。
- [ ] 贡献文件中心入口优先用 `ctx.register_artifact_opener`（不要改内核模板/写死插件 id）；文件结果优先用 `ctx.register_file_source`，最近页卡片用 `ctx.register_file_center_section`；opener 路由复用 `services.artifacts` 访问范围检查，不信任任意 `path`；需要自管表时在首次使用处幂等 `CREATE TABLE IF NOT EXISTS`（`register_migration` 只登记版本不建表）；禁用/卸载不删除用户文件与数据。
- [ ] 订阅事件回调吞掉/记录自身异常（运行时也会隔离），卸载时 `unload()` 清理自有资源（贡献点自动撤销）。
- [ ] 测试覆盖：启用、禁用/卸载后降级、失败隔离、配置/迁移/事件（对照 §1/§3 的测试文件）。
- [ ] 跑全量校验：`uv run pytest -q`、`uv run ruff check .`、`uv run ruff format --check .`、`uv run mypy src scripts`；不在仓库留下临时文件/真实个人数据/密钥。
- [ ] 不把 `capabilities` 当安全边界，不在文档/UI 宣称沙箱；不提供 Web 任意安装。

## 7. 相关文档

- [docs/flows.md](flows.md)：六条流程、Mermaid 全景/时序图、场景 → 贡献点决策表、流程术语 ↔ 代码符号对照表。
- [docs/plugins.md](plugins.md)：插件运行时、清单、`PluginContext`、事件总线、`plugin_migrations`、配置与启停、失败隔离、内置插件与模板、边界。
- [docs/adr/ADR-002-plugin-spi-and-contributions.md](adr/ADR-002-plugin-spi-and-contributions.md)：插件 SPI 与贡献点集合、生命周期、失败隔离、非沙箱。
- [docs/ai-gateway.md](ai-gateway.md)：AI Gateway 配置、prompt/tool、审计/预算与 AI 工作流。
- [docs/adr/ADR-007-ai-gateway-and-workflows.md](adr/ADR-007-ai-gateway-and-workflows.md)：AI Gateway 与工作流失效/降级边界。
- [plugins/template/](../plugins/template/)、[plugins/example/](../plugins/example/)：可复制模板与可加载示例。
