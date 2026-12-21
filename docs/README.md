# Task Center 设计文档

本目录是 Task Center 的**设计事实来源**（source of truth）。任何行为变更都必须先在这里完成设计，再修改代码；代码与文档不一致时，以文档为准并立即修正其中一方。

## 1. 项目一句话

Task Center 是一个本地优先的任务中心：v0.1.0 已实现「一条 shell 命令 → 可复用脚本 → 参数化执行 → 回看输入/输出/错误/摘要」；v0.2.0 加入任务级 cron 定时；v0.2.1 加入报告链接代理、点击统计和结果文件查看；v0.2.2 默认安全阅读模式，新增最新结果页和 Markdown 上传；v0.3.0 增加定时成功策略；v0.4.0 增加周计划、周总结、父总结与可选 AI 汇总；当前包版本为 v0.4.0，v0.3.0 规划的运维功能尚未实现；interval/condition 在后续版本。

## 2. 阅读顺序

| 顺序 | 文档 | 内容 | 主要读者 |
| --- | --- | --- | --- |
| 1 | [01-requirements.md](01-requirements.md) | 长期背景、目标、范围、用户故事、非功能需求 | 所有人 |
| 2 | [10-v0.1.0-design.md](10-v0.1.0-design.md) | **v0.1.0 唯一设计依据**：脚本导入、参数、Web UI、执行、摘要、数据、API、计划 | 所有人 |
| 3 | [02-architecture.md](02-architecture.md) | 长期架构：组件、进程模型、技术选型与决策 | 开发者 |
| 4 | [03-task-definition.md](03-task-definition.md) | 长期方向：YAML 清单、参数、环境变量、校验 | 任务作者、开发者 |
| 5 | [04-scheduling-and-triggers.md](04-scheduling-and-triggers.md) | 长期 cron/interval/condition 触发语义 | 开发者、运维 |
| 6 | [05-execution-and-observability.md](05-execution-and-observability.md) | 长期执行设计：运行生命周期、子进程、日志、重试、汇总 | 开发者、运维 |
| 7 | [06-data-model.md](06-data-model.md) | 长期数据模型；v0.1.0 表结构见文档 10 | 开发者 |
| 8 | [07-interfaces.md](07-interfaces.md) | 长期 CLI/HTTP API 契约；v0.1.0 见文档 10 | 使用者、集成方 |
| 9 | [08-development.md](08-development.md) | 开发环境、测试、代码规范、提交规范 | 贡献者 |
| 10 | [09-roadmap.md](09-roadmap.md) | 版本节奏、里程碑、风险、未来方向 | 所有人 |
| 11 | [11-command-import-enhancement.md](11-command-import-enhancement.md) | v0.1.1：cd、解释器脚本、uv run、--help 参数命名（已实现） | 所有人 |
| 12 | [12-ai-parser-and-shell-wrapper.md](12-ai-parser-and-shell-wrapper.md) | Bash wrapper 与 AI 解析器插件设计 | 所有人 |
| 13 | [13-tech-radar.md](13-tech-radar.md) | 独立技术雷达：抓取类型、SSH SOCKS5 代理、文件归档、周报、内容型 AI 摘要、过程文档 | 所有人 |
| 14 | [14-v0.2.0-scheduling.md](14-v0.2.0-scheduling.md) | v0.2.0 最小定时：任务级 cron、进程内调度器、schema v2 | 所有人 |
| 15 | [15-v0.2.1-link-proxy-and-artifacts.md](15-v0.2.1-link-proxy-and-artifacts.md) | v0.2.1 链接代理、点击统计、结果文件查看 | 所有人 |
| 16 | [16-report-generation-v2.md](16-report-generation-v2.md) | 技术雷达周报 v2：文件输入、进展过滤、周期、分节、点击反馈、分类分册、内容型 AI 摘要 | 所有人 |
| 17 | [17-v0.2.2-reader-mode.md](17-v0.2.2-reader-mode.md) | v0.2.2 安全阅读模式、最新结果页、Markdown 上传 | 所有人 |
| 18 | [18-v0.4.0-weekly-planner.md](18-v0.4.0-weekly-planner.md) | v0.4.0 周计划、周总结、父总结、追加、AI 汇总、schema v5 | 所有人 |
| 19 | [19-weekly-visuals.md](19-weekly-visuals.md) | 最近周数据可视化独立页面：planner metrics → imagekit 场景 → PNG；`/visuals` | 所有人 |
| 20 | [20-garmin-health.md](20-garmin-health.md) | Garmin 健康数据取数脚本：睡眠/身体电量/训练状态/HRV、token、fixture、按天 JSON | 所有人 |
| 21 | [21-garmin-runs.md](21-garmin-runs.md) | Garmin 跑步 FIT 动态：活动列表、FIT 解析、按公里分段、周聚合、周计划卡片回写 | 所有人 |

刚接触项目时至少阅读 01、10、02、08、09；修命令导入时读 11，修定时时读 14，改链接代理/结果文件时读 15，改技术雷达周报时读 13/16，改默认阅读模式时读 17，改周计划/周总结时读 18，改周数据可视化时读 19，改 Garmin 健康取数时读 20，改 Garmin 跑步动态/卡片回写时读 21。**实现 v0.1.0 时以文档 10 为准，v0.2.0 定时以文档 14 为准，v0.2.1 链接代理以文档 15 为准，v0.2.2 安全阅读模式以文档 17 为准，v0.4.0 周计划/周总结以文档 18 为准，技术雷达周报以文档 16 为准**；文档 03–07 描述的是长期方向，与当前版本的差异已在各文档开头标注。

## 3. 设计先行规则

1. **先文档，后代码。** 新功能或行为变更先新增/修改 `docs/` 中的设计，再实现。
2. **一次变更内保持一致。** 实现、测试、文档、路线图状态在同一个提交序列中更新。
3. **版本文档优先。** 当前版本有专门设计（如 `10-v0.1.0-design.md`）时，与长期文档冲突以版本文档为准。
4. **记录决策。** 影响面较大的决策写入版本设计或 [02-architecture.md](02-architecture.md) 的「设计决策」表；被推翻时保留原因。
5. **契约优先。** 脚本/参数模型、API 路径、状态枚举、配置项属于公开契约，修改需要同步文档和兼容性说明。
6. **不写未设计的行为。** 如果实现中发现设计缺口，先补文档，再继续编码。

## 4. 术语表

| 术语 | 英文 | 含义 |
| --- | --- | --- |
| 脚本 | Script | 可复用的命令模板 + 参数定义 + 执行设置（v0.1.0 核心定义） |
| 任务 | Task | 脚本 + 一组保存的参数值，可命名、可重跑（v0.1.0） |
| 运行 | Run | 一次实际执行，含输入快照、输出、错误、摘要 |
| 任务清单 | Manifest | 长期方向：YAML 文件；v0.1.0 不使用 |
| 触发器 | Trigger | v0.2+：产生运行请求的规则（cron/interval/condition） |
| 条件 | Condition | v0.2+：结构化谓词布尔表达式 |
| 守护进程 | Daemon | 长期设计中同时承载调度/执行/API 的进程；v0.1.0 由 Web 服务兼任 |
| 数据目录 | Data dir | SQLite、日志、锁文件所在目录，默认 `var/` |
| 执行摘要 | Summary | 运行结束后的一行/结构化摘要 |

> v0.1.0 中「任务」是「脚本 + 保存参数」，一次执行叫「运行」。长期文档曾把定义称为 Task；阅读 03–07 时注意版本差异。

## 5. 文档约定

- 规范性用语：**必须**（MUST）、**应该**（SHOULD）、**可以**（MAY）。
- 时间：数据库和 API 使用 UTC ISO-8601；界面按配置时区展示。
- 示例中的路径相对于项目根目录，除非以 `/` 开头。
- 代码标识符、配置键、枚举值保持英文，解释使用中文。
- 状态标记：`✅ 已实现`、`🚧 进行中`、`📝 已设计未实现`、`❌ 非目标`。

## 6. 当前状态

| 阶段 | 状态 | 说明 |
| --- | --- | --- |
| M0 项目初始化与设计 | ✅ | Git、uv、设计文档、AGENTS.md |
| v0.1.0 设计稿 | ✅ | 脚本导入、参数/文件选择、Web UI、手动执行、摘要、数据/API |
| v0.1.0 P0–P6 实现 | ✅ | 见 [10-v0.1.0-design.md](10-v0.1.0-design.md) §15、§17 |
| v0.1.1 命令导入增强 | ✅ | 开头 cd 工作目录、解释器脚本、uv run、--help 参数命名；见 [11](11-command-import-enhancement.md) |
| v0.1.1 Bash wrapper | 📝 | 复杂命令包装；见 [12](12-ai-parser-and-shell-wrapper.md) |
| v0.1.2 AI 解析器 | 📝 | AI 生成可审查的解析插件；见 [12](12-ai-parser-and-shell-wrapper.md) |
| v0.1.1 其他打磨 | 📝 | 槽位角色切换、批量路径选择、保留清理等 |
| v0.2.0 最小定时 | ✅ | 任务级 cron、进程内调度器、schema v2；见 [14](14-v0.2.0-scheduling.md) |
| v0.2.1 链接代理与结果文件 | ✅ | `/l/{id}` 代理、点击统计、`/links`、`/artifacts`、schema v3；见 [15](15-v0.2.1-link-proxy-and-artifacts.md) |
| v0.2.2 安全阅读模式 | ✅ | 默认只开放最新结果/上传/结果文件/代理；`--full` 显示管理页；见 [17](17-v0.2.2-reader-mode.md) |
| v0.3.0 定时成功策略 | ✅ | 任务成功后暂停到次月第一次触发；schema v4；见 [14](14-v0.2.0-scheduling.md) §13 |
| v0.4.0 周计划与周总结 | ✅ | 七列周看板（标签 chip、选择周、双击就地编辑）、周总结、父总结连续区间、追加、可选 AI 汇总；schema v5；见 [18](18-v0.4.0-weekly-planner.md) |
| v0.3.0 版本号 | ✅ | 包版本更新为 0.3.0；gc/备份/通知/指标等运维功能仍按 [09](09-roadmap.md) 规划中 |
| v0.4.0 版本号 | ✅ | 包版本更新为 0.4.0；schema v5；401 → 496 tests；v0.4.1 可视化后共 516 tests；Garmin 健康取数后共 580 tests |
| 最近周数据可视化 | ✅ | 独立 `/visuals` 页面：最近 N 周指标 → imagekit combo + 按周分组 counts → 两张 PNG，缓存与错误降级；见 [19](19-weekly-visuals.md) |
| 技术雷达辅助工具 | ✅ | 独立抓取/SSH SOCKS5 代理/文件归档/周报/过程文档；月度源含中指云、易车；list/content 类型与内容型 AI 摘要；见 [13](13-tech-radar.md) |
| 技术雷达周报 v2 | ✅ | 文件输入、进展过滤、周期标注、分节、点击反馈、分类分册、内容型抓取 Markdown 链接；见 [16](16-report-generation-v2.md) |
| Garmin 健康取数脚本 | ✅ | 睡眠/身体电量（7 天窗口切片）/训练状态/HRV 按天 JSON、ISO 周聚合、missing/空数据标记、周总结健康行、历史追加、每周日定时；见 [20](20-garmin-health.md) |
| Garmin 跑步 FIT 动态 | ✅ | 跑步活动列表、FIT 下载解析、概要/跑步动态/按公里分段、weekly `runs` 聚合、`life/运动` 卡片机器块回写、周总结「本周数据」跑步动态两行；见 [21](21-garmin-runs.md)（当前 613 tests） |

实现进度以 [09-roadmap.md](09-roadmap.md) 与文档 10 的工作计划为准。README 只做入口介绍，不重复设计细节。
