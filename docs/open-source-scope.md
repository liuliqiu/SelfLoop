# SelfLoop 开源范围与许可证说明

- 日期：2026-12-21（P0）
- 相关：[LICENSE](../LICENSE)、[docs/adr/ADR-001-domain-boundaries.md](adr/ADR-001-domain-boundaries.md)、[docs/adr/ADR-002-plugin-spi-and-contributions.md](adr/ADR-002-plugin-spi-and-contributions.md)、[docs/migration-strategy.md](migration-strategy.md)

## 1. 许可证

- **SelfLoop 采用 MIT 许可证**：仓库根目录已有 [LICENSE](../LICENSE)（MIT License, Copyright (c) 2026 Liu Liqiu）。README 顶部已补充 SelfLoop 定位说明。
- 决定 D1：`review`（周期复盘引擎）作为通用一方插件开源；个人数据、提示词、来源配置和真实内容私有。
- MIT 允许使用、复制、修改、合并、发布、分发、再许可和销售；需保留版权声明与许可声明；软件按“现状”提供、无担保。
- 历史说明：旧 README 末尾“许可证 待定”已由本文件与 MIT LICENSE 取代；此后新增文件在仓库内默认同样以 MIT 发布，除非文件头明确标注不同许可。
- 第三方依赖许可证由其各自项目决定（`uv.lock` 锁定版本）；贡献指南与发布流程在 P5 补齐。

## 2. 开源核心 vs 私有边界

### 2.1 开源核心（MIT）

| 部分 | 说明 |
| --- | --- |
| 内核（Kernel） | 配置、插件清单/发现/启停/失败隔离、Job 运行时、事件总线、调度器、SQLite/迁移、文件/产物存储、AI Gateway（provider 抽象、Prompt/Tool Registry、审计）、doctor/可观测性 |
| SPI / 贡献点 | `JobHandler`、`CaptureSource`、`ReviewSectionProvider`、`AITool`、`PromptProvider`、`UISlot`、`APIRoute`、`CLICommand`、`ConfigSchema`（最小版） |
| 一方插件（通用） | `automation`（Script/Task/Run/调度/执行/摘要）、`capture`（收件箱/证据基础能力）、`review`（Period/Review/Intent/Evidence/PlanItem/BoundaryDecision/上卷）、`assistant`（AI 助理壳/工作流，P4） |
| 迁移与兼容层 | 旧 schema v5 适配器（读旧写新）、旧单用户数据迁移脚本（P2/P3） |
| 示例与模板 | 插件模板、示例插件、样例数据（**不含真实数据**）、契约测试、隔离/架构测试 |
| 文档 | `docs/adr/`、`docs/glossary.md`、`docs/migration-strategy.md`、本文件，以及旧 Task Center 设计文档（`docs/01`–`docs/21`） |

### 2.2 个人/集成插件（可私有、不入开源核心）

| 插件 | 内容 | 处理 |
| --- | --- | --- |
| `tech-radar` | 抓取脚本（GitHub Trending、AI Index、掘金、Hacker News、Product Hunt、知乎、华尔街见闻、财联社、凤凰网、中指云、易车等）、周报生成、链接代理使用、来源/分类配置 | 代码可留在仓库但作为可选插件；**个人来源配置、真实抓取结果、AI 摘要提示词与密钥不入仓** |
| `garmin`（健康/跑步） | 健康取数脚本、FIT 解析、周卡片回写 | 可选依赖（`garmin-fit-sdk`、`garth`）；token、真实健康/跑步数据不入仓 |
| `visuals` | imagekit 出图场景与缓存 | 可选外部工具（Node imagekit）；`imagekit_path` 等个人路径不入仓 |
| `sync` | 服务器结果同步（rsync/SSH） | 个人主机/路径配置不入仓 |
| `assistant` 的个人提示词/工作流 | 复盘提示词、系统提示词、个人工作流 | 模板开源；**个人提示词与调优内容私有** |

边界原则：**代码与契约开源；个人配置、真实数据、提示词调优、来源清单、密钥、个人路径私有**。插件卸载后核心可启动、页面降级、核心测试通过。

## 3. 不入仓清单（真实数据 / 提示词 / 来源配置 / 密钥）

| 类别 | 示例 | 现状/措施 |
| --- | --- | --- |
| 运行数据 | `var/`（`task-center.db`、`output/`、`var/radar/`、`var/health/`、`var/radar-server/`、日志、锁、上传） | `.gitignore` 已忽略 `var/`、`output/`；**不要删除旧 `.gitignore` 规则** |
| SQLite 数据库 | `*.db`、`*.sqlite*` 及其 WAL/SHM | 位于 `var/` 下被忽略；不得移出 `var/` 提交 |
| 环境与密钥 | `.env`、`.env.*`（保留 `.env.example`）、`task-center.local.toml`、`tech-radar.local.toml`、Garmin token（`.config/garmin/`、`garmin-token*`）、AI API key、易车签名密钥 | `.gitignore` 已忽略；`.env.example` 只含占位符（如 `sk-...`） |
| 缓存/工具目录 | `.venv/`、`__pycache__/`、`.pytest_cache/`、`.mypy_cache/`、`.ruff_cache/`、`.coverage*`、`.uv-cache/` | 已忽略 |
| 真实来源配置 | 个人订阅源/关键词/分类清单、本机路径（`/Users/...`、`~/...`） | `tech-radar.toml` 为默认示例；个人覆盖放忽略的 `tech-radar.local.toml` |
| 真实内容 | 周计划卡片、周总结、复盘草稿、健康/跑步数据、雷达真实结果、Markdown 上传、个人提示词与调优文本 | 全部在 `var/` 或私有插件配置，不入仓 |
| 个人绝对路径配置 | `allowed_roots` 中的个人目录、`imagekit_path`、同步主机 | 本机配置不入仓 |

P0 核对结论：当前待提交内容中未发现 `.env`、SQLite 数据库、日志、缓存目录或真实密钥；`.gitignore` 保留原有全部规则，`var/`、`output/`、`.env*`（除 `.env.example`）、本地 toml、Garmin token、缓存均被忽略（详见 `docs/planning/selfloop-baseline-checklist.md`）。

## 4. 许可证与贡献说明

- 提交贡献即同意以 MIT 许可发布（P5 补 CONTRIBUTING 与 DCO/CLA 视需要）。
- 不得在 PR/issue/测试 fixture 中放入真实个人数据、密钥、token 或真实抓取结果；测试使用合成数据与 fixture。
- 新增依赖需检查许可证兼容性（MIT 兼容；GPL/AGPL 类需讨论）。
- 个人插件作者可自行选择许可，但与本仓库核心的接口仍按 MIT 的 SPI 契约。
