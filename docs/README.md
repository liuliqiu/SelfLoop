# SelfLoop 设计文档

本目录是 SelfLoop 的**设计事实来源**（source of truth）。任何行为变更都必须先在这里完成设计，再修改代码；代码与文档不一致时，以文档为准并立即修正其中一方。

## 1. 项目一句话

SelfLoop 是一个本地优先的任务中心：v0.1.0 已实现「一条 shell 命令 → 可复用脚本 → 参数化执行 → 回看输入/输出/错误/摘要」；v0.2.0 加入任务级 cron 定时；v0.2.1 加入报告链接代理、点击统计和文件中心查看；v0.2.2 默认安全阅读模式，新增最新结果页和文档上传；v0.3.0 增加定时成功策略；v0.4.0 增加周计划、周总结、父总结与可选 AI 汇总；当前包版本为 v0.5.0；v0.3.0 规划中备份/恢复、每日定时备份已实现（[23](23-backup-and-restore.md)），gc/通知/指标等其余运维功能尚未实现；interval/condition 在后续版本。

## 2. 阅读顺序

### 2.1 SelfLoop 当前文档（先读这些）

| 顺序 | 文档 | 内容 | 主要读者 |
| --- | --- | --- | --- |
| 0 | [ui-interaction-guidelines.md](ui-interaction-guidelines.md) | 前端交互规范：SSR + 渐进增强、同页局部加载、query/hash 状态恢复、原生 `<dialog>` 弹窗、反馈/可访问性与测试约定 | 前端/插件开发者 |
| 0 | [flows.md](flows.md) | 主线一句话 + Mermaid 全景图；六条流程（启动与插件加载 / 周期与上卷 / 捕获→证据→周复盘 / 请求与投递 / AI Gateway 与工作流 / 定时 Job）的触发者、入口、service、表、插件、失败降级；三页签周期中心 / 多轮复盘对话 / 材料层级与逐次链接点击 / Markdown 定稿与下一步候选幂等 / 复盘理念设置 / 3 张时序图；场景 → 贡献点决策表；流程术语 ↔ 代码符号对照表 | 用户、插件开发者、架构 |
| 0 | [plugin-dev-guide.md](plugin-dev-guide.md) | 插件开发者路径（flows → plugins → ADR-002 → template）；从模板到上线、清单字段现状、`config_schema`/`ctx.config`/`settings_section`、钩子对照表、降级与协作约定、测试示例 | 插件开发者 |
| 0 | [plugins.md](plugins.md) | 插件运行时事实来源：发现/清单/生命周期/贡献点/事件总线/`plugin_migrations`/配置与启停/失败隔离/内置插件与模板 | 插件开发者、架构 |
| 0 | [ai-gateway.md](ai-gateway.md) | AI Gateway 配置、profile、prompt/tool、审计/预算/限流与 AI 工作流（预备/陪练/上卷/分类/计划/维护/反馈） | 用户、运维、插件开发者 |
| 0 | [review-material-digest.md](review-material-digest.md) | 复盘材料汇总（issue #38）：AI 生成首条汇总与 prompt 约束、`material_digest.v1` 结构化输入、材料/输出 revision 与过期标记、重新汇总入口与 W52 线上重新生成步骤 | 用户、运维、开发者 |
| 0 | [review-ai-eval.md](review-ai-eval.md) | 复盘 AI 改造与质量测评（issue #44）：编辑范围 patch 保护、第一人称/元话语/来源清洗、去重与粒度、`review_quality.py` 校验、历史清理脚本 `scripts/clean_review_statements.py`、离线 replay/live 测评与基线 | 用户、运维、开发者 |
| 0 | [assistant.md](assistant.md) | AI 助手会话/工具循环（`assistant.chat` 默认 v3、`github_activity`/`github_get_item` 只读工具、`list_plugins` 真实 loaded、写建议确认）与 `/assistant` 页面/路由契约 | 用户、开发者 |
| 0 | [security/incident-response.md](security/incident-response.md) | API key / token 泄露应急 runbook（issue #48）：先止血/先轮换、记录与判定范围、清理工作区与 Git 历史、恢复验证与复盘、SelfLoop 角色分工、合成值纸面演练与仍缺的自动化 | 运维、仓库管理员、所有人 |
| 0 | [security/secret-scan.md](security/secret-scan.md) | 本地密钥扫描与提交前门禁（issue #46）：安装 `.githooks/pre-commit`、staged/tree/history 命令、精确白名单与加白流程、失败处理；CI 仅兜底 | 贡献者、所有人 |
| 0 | [security/dependency-audit.md](security/dependency-audit.md) | CI 供应链（issue #49）：第三方 action 固定 40 位 SHA 与升级流程、最小权限/`persist-credentials: false`、Dependabot（github-actions + uv，分组不自动合并）、`uv.lock` OSV 审计（定时 + push/PR，high/critical 失败，artifact 报告）、限时例外审批与漏洞分诊 | 贡献者、维护者、所有人 |
| 0 | [adr/ADR-001](adr/ADR-001-domain-boundaries.md) ~ [ADR-009](adr/ADR-009-review-process-static-summary.md) | 架构决策：领域边界、插件 SPI 与贡献点、BoundaryDecision 与上卷、空间/归属/隔离、认证与智能体空间、投递副本与请求、AI Gateway 与工作流、插件所有权声明与冲突让位、动态过程 + 静态总结 | 架构、开发者 |
| 0 | [migration-strategy.md](migration-strategy.md)、[glossary.md](glossary.md)、[open-source-scope.md](open-source-scope.md) | 旧 Task Center → SelfLoop 迁移策略、领域词典、开源范围 | 所有人 |
| 0 | [task-center-overview.md](task-center-overview.md) | 入口概览（旧结构 + 新模型指针） | 所有人 |

> 说明：`docs/flows.md`、`docs/plugin-dev-guide.md`、`docs/plugins.md`、`docs/ai-gateway.md`、`docs/assistant.md`、`docs/review-material-digest.md`、`docs/review-ai-eval.md` 与 ADR-001~009 是当前已实现行为的文档；`#9` 等后续 issue 的能力尚未实现，不在这些文档中写成已完成。`docs/planning/` 为规划输入，`docs/selfdev/` 仅保留脱敏后的每日 `YYYY-MM-DD.md` 开发汇总；原始 session/trace/task/result 等运行产物不入库。

### 2.2 历史/专题设计（`docs/01`–`docs/24`，冲突时以新 ADR 为准；18 为已实现 v0.4.0 设计，22/23/24 为已实现 v0.5.0 专题）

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
| 13 | [13-tech-radar.md](13-tech-radar.md) | 独立技术雷达：抓取类型、SSH SOCKS5 代理、文件归档、周报、内容型 AI 摘要、过程文档；`radar.toml` 分类/规则配置 | 所有人 |
| 14 | [14-v0.2.0-scheduling.md](14-v0.2.0-scheduling.md) | v0.2.0 最小定时：任务级 cron、进程内调度器、schema v2 | 所有人 |
| 15 | [15-v0.2.1-link-proxy-and-artifacts.md](15-v0.2.1-link-proxy-and-artifacts.md) | v0.2.1 链接代理、点击统计、文件中心查看；§6.2 文件中心阅读入口与通用 artifact opener SPI（issue #25，reader 插件、PDF.js 4.10.38 Apache-2.0） | 所有人 |
| 16 | [16-report-generation-v2.md](16-report-generation-v2.md) | 技术雷达周报 v2：文件输入、进展过滤、周期、分节、点击反馈、分类分册、内容型 AI 摘要 | 所有人 |
| 17 | [17-v0.2.2-reader-mode.md](17-v0.2.2-reader-mode.md) | v0.2.2 安全阅读模式、最新结果页、文档上传 | 所有人 |
| 18 | [18-v0.4.0-weekly-planner.md](18-v0.4.0-weekly-planner.md) | v0.4.0 周计划、周总结、父总结、追加、AI 汇总、schema v5（✅ 已实现；v0.5.0 继续由 review 插件提供 `/planner*`、`/summaries*` 兼容路径，新周期模型见 ADR-009、flows.md 与 README） | 所有人 |
| 19 | [19-weekly-visuals.md](19-weekly-visuals.md) | 最近周数据可视化独立页面：planner metrics → imagekit 场景 → PNG；`/visuals` | 所有人 |
| 20 | [20-garmin-health.md](20-garmin-health.md) | Garmin 健康数据取数脚本：睡眠/身体电量/训练状态/HRV、token、fixture、按天 JSON | 所有人 |
| 21 | [21-garmin-runs.md](21-garmin-runs.md) | Garmin 跑步 FIT 动态：活动列表、FIT 解析、按公里分段、周聚合、周计划卡片回写 | 所有人 |
| 22 | [22-github-data-source.md](22-github-data-source.md) | GitHub 数据源插件（commits/issues/PRs 归属、卡片 #编号/别名自动关联、降级 notes）与账号基本信息（GitHub 用户名/Git 邮箱，schema v16） | 所有人 |
| 23 | [23-backup-and-restore.md](23-backup-and-restore.md) | 备份与恢复（issue #41）：`self-loop backup create/list/verify/restore/register-schedule`、快照布局与范围（SQLite 在线备份）、保留与锁、恢复安全、每日定时、不含 radar 说明 | 运维、用户 |
| 24 | [24-daily-card-drafts.md](24-daily-card-drafts.md) | 每日周计划卡片草稿（issue #42）：本地 git + `docs/selfdev` 日志 → 每天卡片草稿 Markdown/JSON；参数、归属去重、输出字段与限制 | 所有人 |

刚接触 SelfLoop 时先读 2.1 的当前文档（flows → plugin-dev-guide/plugins → ADR-001~009 → ai-gateway）；需要追旧 Task Center 背景时再读 01、10、02、08、09；修命令导入时读 11，修定时时读 14，改链接代理/文件中心时读 15，改技术雷达周报时读 13/16，改默认阅读模式时读 17，改周计划/周总结时读 18，改周数据可视化时读 19，改 Garmin 健康取数时读 20，改 Garmin 跑步动态/卡片回写时读 21，改 GitHub 数据源/账号基本信息/只读助手工具时读 22，改备份/恢复时读 23，改每日卡片草稿时读 24，改复盘 AI 质量/测评时读 review-ai-eval，改助手会话/工具循环时读 assistant。**实现 v0.1.0 时以文档 10 为准，v0.2.0 定时以文档 14 为准，v0.2.1 链接代理以文档 15 为准，v0.2.2 安全阅读模式以文档 17 为准，v0.4.0 周计划/周总结以文档 18 为准，技术雷达周报以文档 16 为准**；文档 03–07 描述的是长期方向，与当前版本的差异已在各文档开头标注。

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
| v0.2.1 链接代理与文件中心 | ✅ | `/l/{id}` 代理、点击统计、`/links`、`/artifacts`、schema v3；见 [15](15-v0.2.1-link-proxy-and-artifacts.md) |
| v0.2.2 安全阅读模式 | ✅ | 默认只开放最新结果/上传/文件中心/代理；`--full` 显示管理页；见 [17](17-v0.2.2-reader-mode.md) |
| v0.3.0 定时成功策略 | ✅ | 任务成功后暂停到次月第一次触发；schema v4；见 [14](14-v0.2.0-scheduling.md) §13 |
| v0.4.0 周计划与周总结 | ✅ | 七列周看板（标签 chip、选择周、双击就地编辑）、周总结、父总结连续区间、追加、可选 AI 汇总；schema v5；见 [18](18-v0.4.0-weekly-planner.md) |
| v0.3.0 版本号 | ✅ | 包版本更新为 0.3.0；gc/备份/通知/指标等运维功能仍按 [09](09-roadmap.md) 规划中 |
| 备份与恢复（#41） | ✅ | `self-loop backup create/list/verify/restore/register-schedule`、快照目录 `0700`/文件 `0600`、SQLite 在线备份一致性快照、`[backup]` 配置（keep/包含项）、保留清理与 `.lock` 并发保护、`pre-restore` 快照、每日 04:15 定时脚本任务（依赖 automation 插件）；不新增 schema；见 [23](23-backup-and-restore.md) |
| v0.4.0 版本号 | ✅ | 包版本更新为 0.4.0；schema v5；401 → 496 tests；v0.4.1 可视化后共 516 tests；Garmin 健康取数后共 580 tests |
| v0.5.0 版本号 | ✅ | 包版本 0.5.0、schema v16、当前 **1375 tests**；#30–#44 交付（复盘改版、材料智能化、GitHub 数据源/助手工具、文件中心三 Tab、备份/恢复、每日卡片草稿、review AI 质量）；见 `docs/selfdev/2026-12-27.md` |
| 最近周数据可视化 | ✅ | 独立 `/visuals` 页面：最近 N 周指标 → imagekit combo + 按周分组 counts → 两张 PNG，缓存与错误降级；见 [19](19-weekly-visuals.md) |
| 技术雷达辅助工具 | ✅ | 独立抓取/SSH SOCKS5 代理/文件归档/周报/过程文档；月度源含中指云、易车；list/content 类型与内容型 AI 摘要；分类/规则配置化到 `radar.toml`（插件 `tech-radar` 改名 `radar`，保留 CLI/旧键兼容）；见 [13](13-tech-radar.md) |
| 技术雷达周报 v2 | ✅ | 文件输入、进展过滤、周期标注、分节、点击反馈、分类分册、内容型抓取 Markdown 链接；见 [16](16-report-generation-v2.md) |
| Garmin 健康取数脚本 | ✅ | 睡眠/身体电量（7 天窗口切片）/训练状态/HRV 按天 JSON、ISO 周聚合、missing/空数据标记、周总结健康行、历史追加、每周日定时；见 [20](20-garmin-health.md) |
| Garmin 跑步 FIT 动态 | ✅ | 跑步活动列表、FIT 下载解析、概要/跑步动态/按公里分段、weekly `runs` 聚合、`life/运动` 卡片机器块回写、周总结「本周数据」跑步动态两行；见 [21](21-garmin-runs.md) |
| GitHub 数据源与账号基本信息（#36） | ✅ | 账号/owner 级 `github_username` / `git_emails`（schema v16 增量迁移，设置→账号「基本信息」表单校验/CSRF/隔离）；`plugins/github/` 默认禁用 material source `github`：按周期查询配置仓库 commits/issues/PRs 并归属我的开发，真实状态与显式 `#编号`/仓库别名引用自动关联周计划卡片，token 仅从环境变量读取；缺 token/身份/仓库/API 失败降级为材料 notes 覆盖缺口；见 [22](22-github-data-source.md) |
| 周期复盘对话化（#29） | ✅ | 周期中心收为周计划/复盘/总结三页签（旧 `/periods/calendar`、`/periods/catchup` 仍可达）；周材料覆盖卡片/捕获/文件/运行/逐次 LinkClick 链接（空类别不显示），长周期只读直接子周期已确认总结与缺口去补；多轮对话同一份草稿（卡片/Markdown 双视图同源、切换不调 AI）；结束仅 Markdown 定稿+候选勾选、PlannerEntry 来源幂等建卡；设置→周期「复盘理念」可增删改名排序恢复默认（仅下次新复盘生效、不打断当前）；schema v12 增量迁移（`link_clicks`、`reviews.markdown`、`planner_entries.source`），旧复盘/周总结仍可读 |
| 动态过程 + 静态总结（ADR-009，schema v13–v16） | ✅ | 材料动态、过程动态（`review_processes`）、总结静态（`reviews.markdown`，无 draft/confirmed 状态）；工作台三态（静态总结 / 未确认草稿 / 尚未保存总结）；已有总结后只可编辑 Markdown 并保留 `review_summary_revisions` 修改历史；父周期覆盖率只统计有静态总结的子周期；`scripts/migrate_legacy_summaries.py` 迁移旧周总结/父总结为静态总结（dry-run/备份/幂等/冲突跳过/可选周计划卡片）；旧 `/summaries` 与旧表保留；schema v14 修复跨月周派生父周期；schema v15 父周期起止改为子上卷派生范围、旧月总结按多数月份映射迁移、总结页同页 hash/局部加载与面包屑跳总结页 |
| P2 插件运行时 + 设置中心（#1–#6 已落地） | ✅ | 插件发现/清单/依赖/生命周期/贡献点/事件/`plugin_migrations`/默认禁用+设置页热启停与配置/账号/模型；周期 Period/Review/Capture/Evidence/PlanItem/BoundaryDecision/rollup；U4 请求与投递副本；AI Gateway + AI 工作流；个人插件 garmin/health-review/visuals/radar/automation/review/capture/assistant。流程见 [flows.md](flows.md)，开发者路径见 [plugin-dev-guide.md](plugin-dev-guide.md)，运行时见 [plugins.md](plugins.md)，AI 见 [ai-gateway.md](ai-gateway.md)，ADR 见 [adr/](adr/)（当前 1375 tests，schema v16） |
| GitHub 只读助手工具与 `list_plugins` loaded 修复（#40） | ✅ | `github_activity` / `github_get_item` 只读工具、`list_plugins` 使用运行中 runtime registry 真实 `loaded` 且无 `path`、`assistant.chat@v3` 默认；47 已配 `projects` 但缺 `TASK_CENTER_GITHUB_TOKEN`（线上验证待补，跟踪 #40）；见 [22](22-github-data-source.md)、[assistant.md](assistant.md) |
| 每日卡片草稿（#42） | ✅ | 纯标准库 `scripts/daily_cards.py` 从本地 git 提交与 `docs/selfdev` 日志生成每日卡片草稿 Markdown/JSON；见 [24](24-daily-card-drafts.md) |
| 复盘 AI 质量测评与清理（#44） | ✅ | `review.chat@v3` 编辑范围保护、第一人称/元话语/来源清洗/去重/粒度校验、`scripts/clean_review_statements.py`（默认 dry-run，`--apply` 先备份）、`scripts/eval_review.py` 离线 replay 10/10 基线；见 [review-ai-eval.md](review-ai-eval.md) |
| 本周交付（#30–#35，#37–#39） | ✅ | 复盘动态过程/静态总结与迁移（#30–#34）、模型 Profile 可用状态（#35）、缺口/运行材料收敛（#37）、AI 结构化材料汇总与 revision（#38）、文件中心三 Tab/文件源插件化与 relative path（#39）；汇总见 `docs/selfdev/2026-12-27.md` |

实现进度以 [09-roadmap.md](09-roadmap.md) 与文档 10 的工作计划为准。README 只做入口介绍，不重复设计细节。
