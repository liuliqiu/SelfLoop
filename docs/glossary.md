# SelfLoop 领域词典（Glossary）

> **权威版本**：多用户/空间/共享模型以《SelfLoop 多用户与 AI 协作架构建议-简化版 v2》（`docs/planning/`）及 `docs/adr/ADR-004`~`ADR-006` 为准。本词典明确**不采用** Tenant / Workspace / Membership / Connection / Assignment / Handoff / Inbox / RBAC 权限矩阵等企业级概念；如出现冲突，以 ADR 为准。

## 周期与复盘（review 领域）

| 术语 | 英文 | 含义 |
| --- | --- | --- |
| 周期 | **Period** | 周期容器，聚合根与时间槽。`kind` 为 `week` / `month` / `quarter` / `year` / `multi_year`；`kind + key` 唯一；`start_date/end_date` 对 `week` 是 ISO 周一~周日，对父周期是已有归属子周期的上卷派生范围（无子周期为空；自然日历边界只在内部容器计算使用），状态 `open / closed / archived`。5–10 天是“何时去做盘点”的窗口，不是周期长度。 |
| 复盘 | **Review** | 一个周期的复盘内容。每 Period 至多一份；状态 `draft / confirmed / skipped`。四栏：输入 Input / 输出 Output / 改变 Change（做了 Did、自身 Self）/ 下一步 Next；四栏都可选但 UI 引导填写。`output` 与 `change_self` 是人写字段，AI 生成内容必须独立标记 `ai_generated`，不能静默写入人写字段。 |
| 意图 | **Intent** | 本周期最想推进什么；属于该周期复盘内容或独立字段，可从父周期对齐。 |
| 捕获 | **Capture** | 捕获项：链接、文件、笔记、运行输出、健康数据、雷达条目等；保留来源、原始引用、发生时间；默认进收件箱，不要求当场分类。 |
| 证据 | **Evidence** | 把 Capture / Artifact / Run / 健康 / 链接等挂到 Review 的某个角色（`input / output / change`）上；保存**文本快照**，避免后续修改失真。 |
| 计划项 | **PlanItem** | 周期内的轻量计划项；可关联周期；状态 `open / done / partial / dropped`；不强制填写输入/输出/改变三元组；与自动化 `Task` 无强绑定。 |
| 产出物 | **Artifact** | 产出物：文件/报告/Markdown；复用文件中心（`/artifacts`）与文档上传（`/uploads`）能力；产出本身也是 Evidence。 |
| 执行记录 | **Run** | 一次自动化执行记录（argv/cwd/状态/日志/摘要/退出码）；现有模型保持不变；`run.finished` 可产 Evidence。 |
| 边界决定 | **BoundaryDecision** | 上卷归属决定：记录父子周期对 + 归属位置（跨月周 `prev/next`，默认多数日期所在月；多年块长度 `3/4/5` 与锚点）+ 决定时间 + 依据 + 决定人；用户决定优先于默认；只影响上卷归属；可审计、可重算。见 ADR-003。 |
| 上卷 | **Rollup** | 子周期 → 父周期（月/季/年/多年块）的汇总；计算覆盖率与缺口；只汇总已确认的子复盘；不静默覆盖人工编辑内容。 |
| 覆盖率 / 缺口 | **Coverage / Gap** | 分子 = 归属到父周期且已确认的子复盘数；分母 = 归属到父周期且应在内的子周期数；缺失周显示缺口，不静默漏。 |
| 多年块 | **MultiYear** | 长度可选 3/4/5 年（默认 5 年），锚点由用户创建块时确定；只汇总完整包含的子周期，不完整年份标注“未完整覆盖”。kind 名建议 `multi_year`，显示名可配置。 |
| 补课 / 跳过 | **Catch-up / Skipped** | 连续漏几周可批量生成草稿、一次确认多周或显式 `skipped`；`skipped` 不惩罚、不红点、不断签。 |

## 自动化与插件（automation / kernel）

| 术语 | 英文 | 含义 |
| --- | --- | --- |
| 脚本 | **Script** | 命令模板 + 参数定义 + 执行设置（现有模型保持）。 |
| 任务 | **Task** | 自动化任务 = 脚本 + 一组保存的参数（可定时/重跑）；与周期里的 `PlanItem` 是不同概念。 |
| 任务处理器 | **JobHandler** | 插件注册的异步任务处理器（`async def run(ctx) -> JobResult`），由内核 Job 运行时执行；调度器到点触发 handler，不关心其语义。 |
| 调度器 | **Scheduler** | 进程内 cron/at 触发器；当前只接受 `Task` / `Run`，P1 改为可调用 `JobHandler`。 |
| 插件清单 | **PluginManifest** | 插件声明：`id`、`name`、`version`、`api_version`、`entrypoint`、`requires`、`capabilities`、`contributions`。`capabilities` 仅用于声明/审计，**不是沙箱**。 |
| SPI 版本 | **api_version** | 内核 SPI 最小版本化接口；当前最小版为 `1`，插件声明兼容范围。 |
| 贡献点 | **Contribution Point** | `JobHandler` / `CaptureSource` / `ReviewSectionProvider` / `AITool` / `PromptProvider` / `UISlot` / `APIRoute` / `CLICommand` / `ConfigSchema`。 |
| 一方插件 | **First-party Plugin** | 官方提供、与内核一起开源/维护的插件：automation / capture / review / assistant（开源核心部分）。 |
| 个人/集成插件 | **Personal / Integration Plugin** | 可选、可私有的插件：tech-radar（结果页/CLI）、link-proxy（链接代理 `/links` `/l/{id}` `/api/v1/links`）、garmin、visuals、sync 等；不进入开源核心。 |
| 内核 | **Kernel** | 稳定 SPI 与基础设施：配置、插件清单/启停、Job 运行时、事件总线、调度器、DB/迁移、文件/产物、AI Gateway、审计/doctor。永不 import 插件。 |

## AI

| 术语 | 英文 | 含义 |
| --- | --- | --- |
| AI 网关 | **AI Gateway** | 内核能力：provider/profile 路由、超时/重试/限流/预算、结构化输出、Prompt Registry、Tool Registry、Context Builder、审计/反馈。默认开启（D4），保留 `ai.enabled=false` 应急开关。 |
| 工具 | **AITool** | AI 可调用的工具：JSON schema + handler + 读/写权限；读默认按归属开放，写需确认/显式授权。 |
| 提示词提供方 | **PromptProvider** | 提供带 `id/version` 的提示词模板与变量；提示词是代码资产。 |
| AI 标记 | **ai_generated** | 表示内容由 AI 生成的元数据（prompt id/version、model、时间、来源证据 ID）。 |
| AI 每周活动 | **AI Weekly** | 智能体（AI 账号）的每周活动视图：这周接了什么请求、做了什么（Runs）、交付了什么（Deliverables/Deliveries）、还有什么没完成。**不新增表**，复用 Request/Run/Deliverable/Delivery 按 agent 账号聚合；展示形态待定，建议“复用周期/Review 视图 + AI 活动列表”。 |

## 账号、空间与共享（简化版 v2）

| 术语 | 英文 | 含义 |
| --- | --- | --- |
| 账号/用户 | **User** | 人或 AI 账号；`type` = `human` / `agent`；`role`；人类有密码哈希，AI 有 API token；AI 的 `created_by` 记录创建者/负责人。 |
| 空间 | **Space** | 个人空间；**1 账号 = 1 空间**；默认私有、空间之间数据隔离。 |
| 主人 | **Owner** | 数据主人（账号）；所有数据表带 `owner_id`（唯一主人）。 |
| 操作者 | **Actor** | 本次操作的实际执行者（`actor_id`），用于审计；跨空间操作须记录。 |
| 负责人/创建者 | **created_by** | 创建 AI 账号的人类账号；是其智能体（AI 账号）空间只读透明的唯一默认可见者（其他人类/ admin 不可读，除非收到副本或显式授权）。 |
| 请求 | **Request** | 向智能体投递的任务/请求：`from_owner`、`to_owner`、`instruction`、`attachments`、`status`（`pending → running → done/failed`）、`result_ref`。 |
| 交付物 | **Deliverable** | AI/空间产出的结果：`request_id`、`owner`（产出者/空间）、`type`、`data_ref`。 |
| 投递 | **Delivery** | 唯一共享机制：把源数据复制一份投给目标账号空间；记录来源/投递人/时间/类型/origin/`source_ref`/`copy_ref`；副本独立单向、原件不动、不自动同步；无写回标记（要回传再投一次）；无需接收确认（收到即生效并记 Delivery）。 |
| 投递副本 | **Delivery Copy** | 投递生成的数据副本，归接收者所有，可读可改；与原件无自动同步；修改不回流。 |
| 显式授权 | **Explicit Grant** | 默认私有之外的读取/写入例外之一（另一种是投递副本）；限定范围与时间，记录审计。admin 不默认绕过。 |

## 明确不采用的概念

`Tenant`、`Workspace`（租户）、`Membership`、`RBAC 权限矩阵`、`Connection`、`Assignment 状态机`、`lease`（租约）、`Inbox`（作为多人协作中转箱）、`Handoff`、多人同时编辑/锁/合并、投递可写回标记、接收确认状态机。
