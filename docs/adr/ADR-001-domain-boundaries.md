# ADR-001：领域边界与单进程单 SQLite 决策

- 状态：已接受（P0）
- 日期：2026-12-21
- 相关：[ADR-002](ADR-002-plugin-spi-and-contributions.md)、[ADR-003](ADR-003-boundary-decisions-and-rollup.md)、[ADR-004](ADR-004-spaces-ownership-and-isolation.md)、[docs/planning/规划输入说明.md](../planning/规划输入说明.md)

## 1. 背景

Task Center v0.4.0 把两类中心叠在同一层代码里：

1. **通用自动化执行中心**：`Script → Task → Run`、cron 调度、子进程执行、日志、摘要；
2. **个人周期复盘中心**：周计划/周总结/父总结、技术雷达抓取与周报、链接代理、Garmin 健康/跑步、`/visuals` 出图、服务器同步、AI 摘要。

结果是个人逻辑横穿核心：`services/planner_summaries.py` 直接 `import` 了 `task_center.ai`、`task_center.services.health`、`task_center.services.planner_metrics`（后者又 import `health`）；`services/planner.py` 依赖 `planner_metrics`；`health_runs` 直接写周计划卡片；配置、页面、CLI 把 `[health]`、`[visuals]`、`health` 命令做成一等入口。每加一个个人功能都要同时改模型、services、路由、模板、导航、CLI、配置，开源时也无法按需裁剪。

SelfLoop 的目标是把内核收窄为稳定 SPI，把个人功能做成可卸载插件，同时把任务管理升级为以 `Period` 为聚合根的连续模型。

## 2. 决策

### 2.1 四个领域

| 领域 | 职责 | 归属 |
| --- | --- | --- |
| **automation（自动化）** | `Script → Task → Run`；cron/手动触发；argv 子进程执行、日志、超时/取消/摘要；任务级成功策略 | 一方插件（开源），从现有 `parsing/`、`executor/`、`scheduler/`、`scripts/tasks/runs/schedules` 迁出 |
| **capture（捕获）** | 收件箱与证据来源：把链接、文件、运行输出、健康数据、雷达条目等收进收件箱，默认不要求当场分类；保留来源与原始引用 | 一方插件（开源）；具体来源（garmin、tech-radar、link click、uploads、run 输出）由各自插件作为 `CaptureSource` 提供 |
| **review（周期复盘）** | 以 `Period` 为聚合根：周/月/季/年/多年块；`Review`、`Intent`、`Evidence`、`PlanItem`、`BoundaryDecision`；上卷、覆盖率、补课与跳过 | 一方插件（开源，决定 D1）；从现有 `planner_*` 迁移演进 |
| **集成 / 个人插件（integration）** | 外部数据源与个人化能力：tech-radar、garmin（健康/跑步）、visuals（出图）、sync（服务器同步）、assistant（AI 助理） | 可选、可私有插件；不影响核心启动 |

### 2.2 内核与插件的依赖方向

```text
api / web / cli  →  services（插件贡献点）  →  kernel
kernel            →  只 import 自己的接口，永不 import 插件
插件              →  只 import kernel 公开接口 + 自己的代码，插件之间不互相 import
```

- 插件之间只通过事件、贡献点、公开服务接口交互；
- 每个能力只有一个 owner（见规划输入 §4.5 能力归属矩阵）；
- 建议用 `import-linter` 或一条 import 扫描测试 + “无插件启动”测试把约束固化为架构守卫（P1 起实施）。
- 说明：P0 阶段包名仍为 `task_center`，上述 `kernel` / 插件包名是目标结构（P2 拆分时确定），本 ADR 只定边界面。

### 2.3 单进程、单 SQLite、本地优先

**决定**：SelfLoop 保持单进程本地服务（FastAPI + 进程内调度器 + 进程内执行器）和单一 SQLite 数据库；不做微服务、不拆库、不引入外部消息队列/缓存服务。

理由：

1. **数据一致性与可解释性**：状态全在 SQLite，任务队列与运行状态以数据库为唯一事实来源；无双写、无分布式事务。
2. **本地优先与隐私**：个人数据、复盘、AI 上下文都在本机；后续多用户/空间模型（ADR-004）也靠同一库内的 `owner_id` 隔离实现，而不是靠拆库。
3. **部署与贡献门槛低**：`uv sync` + `task-center serve` 即可运行；开源用户无需运维中间件。
4. **插件运行时的复杂度可控**：进程内插件足够覆盖一方与个人插件需求；插件表 `plugin_migrations` 由内核登记，仍在一个库内迁移。

代价与缓解：

- 单写者：SQLite WAL + 写操作串行化；写事务保持短小，不在事务中做子进程/网络/长文件操作。
- 插件崩溃可能拖垮进程：ADR-002 用失败隔离（加载/注册/运行时异常捕获、禁用插件、降级页面、doctor 提示）缓解；不宣称沙箱，不受信任扩展未来走子进程/独立服务。
- 后续多用户：不拆库，按 `owner_id` 强制过滤 + 事务边界保证隔离（ADR-004）。

### 2.4 数据命名空间与所有权（目标）

| 命名空间 | 关键表 | 所有者 |
| --- | --- | --- |
| `core_*` | schema 元数据、迁移、审计、插件状态、事件 outbox（可选） | 内核 |
| `plugin_migrations` | 插件迁移记录 | 内核 |
| `automation_*` | scripts / tasks / task_schedules / runs | automation |
| `capture_*` | captures / evidence | capture |
| `review_*` | periods / reviews / plan_items / boundary_decisions | review |
| `garmin_*` | health_days / runs / fits | garmin |
| `techradar_*` | sources / weekly_runs / links | tech-radar |

规则：不跨插件外键（引用用 ID + 必要时文本快照）；插件迁移由插件负责、内核只登记；复盘确认时快照证据。具体表名与版本在 P2/P3 实施阶段确认；P0/P1 保持 schema v5 与现有 9 张表不变。

## 3. 与旧文档的差异

- 旧 `docs/02-architecture.md` 描述的是 Task Center 单体分层；本 ADR 把自动化、捕获、复盘、集成划为四个领域，并引入“内核 / 插件”边界。
- 现有 `Task`（脚本 + 参数 + 定时）保留在 automation 领域；周期里的计划项命名为 `PlanItem`，避免与 `Task` 混淆。
- 多年块建议沿用 `multi_year` kind，显示名可配置（“多年块”）；`five_year` 仅作为可配置文案，最终命名由 P3 实施 ADR 确认（见 ADR-003）。

## 4. 后果

- P1：先把周总结对 health/visuals/ai 的直接依赖改成 `ReviewSectionProvider` 贡献点，把调度器改为可接 `JobHandler`，并加架构测试；行为与 URL 保持不变。
- P2：落地插件清单、发现、启停、失败隔离、插件迁移登记、事件总线与贡献点注册表。
- P3：落地 `Period / Review / ...` 模型与 `BoundaryDecision` 上卷；旧表保留只读、适配器读旧写新。
- P0 文档阶段不改 `src/task_center/` 业务代码、不改包名/CLI/URL/配置键。
