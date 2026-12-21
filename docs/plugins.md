# 插件最小骨架（P2 起步）

本页说明 P2 起步落地的最小插件清单/注册表骨架（模块 `task_center.plugins`）。
它只负责**发现、校验清单、依赖排序、启停、失败隔离**，不把现有模块拆成独立插件包，也不改变现有配置键、CLI、URL 或行为。

> **不宣称沙箱**：进程内 Python 插件是受信任代码。清单中的 `capabilities` 仅用于展示/审计，不构成权限边界；插件可以访问进程内一切资源。不受信任的扩展应走未来的子进程/独立服务（不在当前范围）。

## 发现方式

`PluginRegistry.discover()` 会扫描两个来源，均无需额外依赖：

1. **本地 `plugins/` 目录**（项目根下，即 `config.project_root / "plugins"`）：
   - `plugins/<id>/plugin.toml`（推荐，一个插件一个目录）
   - `plugins/*.toml`（单文件清单）
2. **Python entry points**：group `task_center.plugins`（在插件包 `pyproject.toml` 中声明
   `[project.entry-points."task_center.plugins"]`）。entry point 可指向 `PluginManifest`、映射（TOML 同形 dict）或返回这两者的可调用对象。

本地清单不会导入/执行任何插件代码；entry point 只解析清单对象，不调用插件入口。
Web 端**不提供**任意插件一键安装；所有插件必须显式放置/启用。

## 清单字段（`PluginManifest`）

```toml
[plugin]
id = "example"                # 必填；kebab-case（小写字母/数字/连字符，如 tech-radar）
name = "示例插件"              # 必填；非空
version = "0.1.0"             # 必填；semver
api_version = "1"             # 必填；当前内核只兼容主版本 1（"1" / "1.x"）
description = "..."           # 可选
entrypoint = "pkg.mod:Plugin" # 可选；module:attr 形式
module = "pkg.mod"            # 可选；点分模块路径
requires = ["base>=1.0"]      # 可选；插件 id，可带 >= <= == > < 版本约束
enabled = true                # 可选；清单默认启停状态（默认 true）

[plugin.capabilities]         # 可选；布尔或嵌套表；仅展示/审计，不是沙箱
storage = true
ui = true
ai = false

[plugin.contributions]        # 可选；表或数组，原样保留供未来贡献点注册
job_handlers = ["example.run"]
ui_slots = ["nav.example"]
```

也接受把字段直接写在清单顶层的扁平写法（无 `[plugin]` 段）。未知字段会被忽略以保持前向兼容。

校验失败（`PluginManifestError`）：非法 `id`/`version`/`api_version`、空 `name`、非法 `requires`、非布尔 `enabled`、`capabilities`/`contributions` 类型错误等。

## 配置 `[plugins]`（可选）

旧配置不含 `[plugins]` 时行为完全不变。支持的配置：

```toml
[plugins]
enabled = ["a", "b"]          # 可选：若设置，则只有列出的插件启用（白名单）
disabled = ["example"]        # 可选：强制禁用

[plugins.example]
enabled = false               # 单插件覆盖，优先级最高
```

优先级：`[plugins.<id>].enabled`（overrides） > `disabled` 列表 > `enabled` 白名单（若设置）> 清单 `enabled`。

环境变量覆盖（逗号分隔）：

- `TASK_CENTER_PLUGINS_ENABLED=a,b`：覆盖白名单；
- `TASK_CENTER_PLUGINS_DISABLED=x,y`：追加禁用项。

`task-center init` 生成的配置带有注释掉的 `[plugins]` 示例。

## 注册表 API（`task_center.plugins`）

- `PluginRegistry(plugins_dir=..., config=...)` / `PluginRegistry.from_config(config)` / `load_plugins(config)`
- `discover(entry_points=...)` → 返回按依赖排序的记录（健康的启用插件按依赖在前，随后是禁用插件与错误记录）
- `list()` / `get(id)` / `errors()`（`{id 或来源键: 错误信息}`）
- `register(manifest, source=...)` 内存登记；`set_enabled(id, bool)` 仅改当前内存态
- 状态：`enabled` / `disabled` / `error`；来源：`local` / `entry_point` / `registered`

## 失败隔离与依赖

- 单个清单解析失败、entry point 导入/形状错误：记录到 `errors()`，状态标记 `error`，不影响其他插件与服务启动。
- 依赖缺失、依赖被禁用、依赖版本不满足、依赖环：该插件标记 `error` 并记录原因；依赖它的插件级联标记 `error`（`依赖插件加载失败`）。
- 已禁用插件不校验其依赖。
- 这些规则只是最小骨架；不执行迁移、不自动注册贡献点、不宣称运行时隔离。

## CLI

```bash
task-center plugin list            # 表格：id/version/api_version/status/source/error
task-center plugin list --json     # JSON（含 errors）
task-center plugin info <id>       # 单项详情
task-center plugin enable <id>     # 仅当前进程内存态；持久化请写配置
task-center plugin disable <id>    # 同上
task-center doctor                 # 输出插件统计、错误与禁用提示（无插件时正常）
```

`enable` / `disable` 只修改当前进程内的注册表内存态，并提示如何写入 `task-center.toml` 持久化（`[plugins.<id>] enabled = true/false`）。

## 示例与模板

仓库内提供 `plugins/example/plugin.toml`，默认 `enabled = false`，用于演示字段与本地发现；它不会被服务自动加载，也不影响现有测试与 `plugin list`。

最小模板：

```toml
[plugin]
id = "my-plugin"
name = "我的插件"
version = "0.1.0"
api_version = "1"
description = "说明"
enabled = false
requires = []

[plugin.capabilities]
storage = false
ui = false
ai = false

[plugin.contributions]
job_handlers = []
ui_slots = []
```

## 边界（当前不做的）

- 不把现有模块（health/visuals/tech-radar 等）拆为独立插件包；
- 不实现迁移登记、事件总线、自动贡献点挂载、Web 插件管理/安装；
- 不宣称沙箱或权限隔离；
- 发现失败只禁用/记录，并在 `doctor` 提示。
