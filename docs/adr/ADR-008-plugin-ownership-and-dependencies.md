# ADR-008：插件所有权声明、artifact owner 表与依赖/影响诊断

- 状态：已接受（issue #14 + #19 合并落地）
- 日期：2026-12-23
- 相关：[ADR-002](ADR-002-plugin-spi-and-contributions.md)、[docs/plugins.md](../plugins.md)、[docs/plugin-dev-guide.md](../plugin-dev-guide.md)

## 1. 背景

插件各自贡献 API 路由、CLI 命令、ReviewSection、JobHandler、设置 Tab 与导航条目，但此前：

- 清单没有任何自描述字段，谁提供哪个 artifact 只能靠 id 约定或读代码推断；
- 同一 artifact 被两个插件同时声明时没有集中诊断，只能在运行时靠重复注册失败隔离；
- `health-review` 插件通过 `plugin.py` 里的 `_garmin_discovered()` 特例「发现 garmin 就让位」，把所有权规则硬编码在插件代码而不是声明里；
- 没有依赖/被依赖/冲突关系图可查（CLI、`doctor`、设置页）。

## 2. 决策

### 2.1 清单自描述字段（可选，向后兼容）

```toml
[plugin]
id = "garmin"
# artifact id 使用 kind:id 约定（见 2.2），字符串数组，非空、不允许重复
provides = ["review_section:garmin.health", "cli:health"]
consumes = []
conflicts_with = ["other-plugin-id"]   # kebab-case 插件 id 列表，非空、不允许重复、不含自身
```

- `PluginManifest` 增加 `provides: tuple[str, ...]`、`consumes: tuple[str, ...]`、`conflicts_with: tuple[str, ...]`，缺省为空（旧清单不填仍合法）。
- `provides` / `consumes` 只接受 `kind:id` 形态（`^[a-z][a-z0-9_-]*(?::[A-Za-z0-9][A-Za-z0-9_.:/-]*)?$`），非空字符串、不允许重复；`conflicts_with` 只接受 kebab-case 插件 id、不允许重复或指向自身。
- 校验失败在清单加载阶段抛 `PluginManifestError`（与其它字段一致，按插件隔离）；`from_mapping`/`to_dict`、`PluginRecord.to_dict` 均包含这三个字段。
- 语义：
  - `provides`：本插件**拥有**的 artifact。注册表据此计算 owner 表。
  - `consumes`：本插件期望其它插件提供的 artifact。**仅用于展示/诊断/影响分析**，缺失不阻止加载（避免把软协作变成硬依赖；硬依赖仍用 `requires`）。
  - `conflicts_with`：互斥插件 id。对方在发现中且被要求启用时，本插件声明式让位（见 2.3）。

### 2.2 artifact id 约定与内置 owner 表

格式：`kind:id`，`kind` 小写（`review_section` / `cli` / `job_handler` / `api` / `page` / `nav` / `settings_tab` …），`id` 为具体标识（如 `garmin.health`、`health`、`periods`）。`consumes` 与 `provides` 使用同一命名空间。

| 插件 | 拥有的 artifact（`provides`） | 说明 |
| --- | --- | --- |
| `garmin` | `review_section:garmin.health`、`cli:health` | 健康区块与 `health` CLI 的唯一 owner |
| `health-review` | `review_section:garmin.health`（`conflicts_with = ["garmin"]`） | 旧布局/独立安装的 fallback；`garmin` 启用时声明式让位 |
| `automation` | `job_handler:automation.argv`、`api:scripts`、`api:tasks`、`api:runs`、`nav:automation` | 脚本/任务/运行领域入口与 `automation.argv`（issue #27 合并为单一 nav） |
| `review` | `settings_tab:periods`、`nav:periods`、`api:planner`、`api:summaries`、`cli:periods` | 周期中心页面/设置 Tab/CLI |
| `capture` | `job_handler:capture.poll`、`api:capture` | 收件箱页面（作为智能体页组第四 Tab「收件箱」，不注册独立 `nav` slot）与占位 JobHandler |
| `assistant` | `api:assistant`、`nav:assistant` | 助手页面/nav |
| `link-proxy` | `page:links`、`api:links`、`nav:links` | 链接代理页面/跳转/API |
| `radar` | `page:results`、`cli:radar`、`nav:results` | 结果页与 CLI（兼容别名 `tech-radar`） |
| `visuals` | `page:visuals`、`api:visuals`、`nav:visuals` | 可视化页面/刷新/出图路由 |
| `example` / `template` | 各自演示/模板贡献 | 示例与模板 |

新增插件必须声明 `provides`；若与表中 owner 重叠，必须显式通过 `conflicts_with` 声明让位关系或改换 artifact id。

### 2.3 冲突与声明式让位规则

1. **同一 artifact 被多个启用插件 `provides`**（且没有 `conflicts_with` 让位）：
   - 注册表在 `conflicts()` 中记录 `kind: "duplicate_artifact"`，消息形如 `artifact 'review_section:garmin.health' 同时由 A 与 B 提供`；不静默。
   - `artifact_owners()` 保留拓扑序中第一个 owner。
   - 运行时已有的贡献点重复注册隔离（`JobHandler`/`ReviewSectionProvider`/CLI/UI slot 等记录错误并跳过）保持不变，服务不崩溃；`plugin list` / `plugin info` / `doctor` / `/settings/plugins` 显示该诊断。
2. **`conflicts_with` 声明式让位**：
   - 若插件 A 的 `conflicts_with` 包含插件 B，且 B 被发现且被要求启用（enabled/loaded），则 A 被注册表标记为 `disabled`，`PluginRecord.conflict_reason = "conflict_with:<B>"`，不加载、不运行 `register(ctx)`、不注册任何贡献点；`conflicts()` 记录 `kind: "conflict_shadowed"`。
   - B 被禁用或不存在时，A 正常启用加载，`conflict_reason` 清空。
   - 双方互相声明（A 与 B 各自的 `conflicts_with` 都包含对方）时，按 id 字典序只保留较小 id 的活动，较大 id 让位（确定且不会双让位）。
   - 即使 B 与 A 都被显式强制启用（状态覆盖/配置白名单），规则不变：A 仍让位，`enable_plugin(A)` 返回的仍是 `disabled` + `conflict_reason`；要使用 A 必须先禁用/移除 B。
   - 热启停（`enable_plugin` / `disable_plugin` / 设置页按钮）会重新计算并同步加载/卸载，实现 owner 热切换（例如禁用 `garmin` 后 `health-review` 自动热加载并注册 `garmin.health`，反向亦然）。
3. **`health-review` 去特例**：移除 `plugins/health-review/plugin.py` 的 `_garmin_discovered()`，只保留正常 `register_review_section_provider`；让位完全由 manifest `conflicts_with = ["garmin"]` 驱动。

### 2.4 依赖/影响图（#19）

- 注册表提供 `relationships(plugin_id)`：`requires`、`required_by`（被哪些插件 `requires`，含传递基础）、`provides`、`consumes`、`conflicts_with`、`conflict_reason`、`blocker`、`conflicts`（相关诊断消息）；`format_relationship_graph()` 将其渲染为 ASCII 树。
- CLI：`task-center plugin info <id> --graph`（别名 `--tree`）打印关系图；`plugin info`（非 graph）与 `plugin list` 显示 `provides`/`consumes`/`conflicts_with` 与 `conflict_reason`；`plugin list --json` 增加 `conflicts` 与 `artifact_owners`；`doctor` 输出关系诊断与被让位插件原因。
- 设置页：`/settings/plugins` 列表仅保留 `ID`/`名称`/`版本`/`API`/`状态`/`操作` 列（不展示依赖/提供、来源/路径、关系与冲突诊断）；`/settings/plugins/{id}` 详情展示 `source`/`path`、`requires`/`required_by`/`provides`/`consumes`/`conflicts_with`、让位与冲突诊断以及 ASCII 关系图（服务端渲染，无需图表库）。
- 无 schema 变更（不新增表）；artifact owner 表是运行时从清单计算的内存视图。

## 3. 后果

- 插件所有权可被机器读取并集中诊断，重复提供/互斥冲突不再静默。
- `health-review` 与 `garmin` 的让位由声明驱动，行为与 `conflicts_with` 一致，且附带可诊断原因。
- `consumes` 缺失不阻止加载，因此它是声明式信息而非强制依赖；需要强制版本约束时使用 `requires`。
- 现有自定义插件无需改动（三个字段均可选）；声明了非法格式才会被清单校验拒绝。
