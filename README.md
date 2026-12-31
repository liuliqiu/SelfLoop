# SelfLoop

SelfLoop 是原 Task Center 的插件化 / AI 原生化重构：本地优先、自托管的「周期复盘 + 自动化执行 + AI 原生工作流」中心。把通用的「周期 → 意图 → 捕获 → 计划 → 执行 → 产出 → 复盘 → 上卷」内核与个人/集成功能（Garmin 健康/跑步、技术雷达、可视化出图等）通过插件 SPI 与贡献点解耦；AI 作为默认引擎接入闭环，但未配置或关闭时不外发、不阻塞人工流程。

- **当前版本**：`v0.5.0`（包发行名 `self-loop`、Python 模块 `task_center`、CLI `self-loop`、URL 路径与配置键保持兼容，**不重命名**）。
- **测试**：当前 **1375 tests**（`uv run pytest -q`，schema `v16`），ruff / ruff format / mypy 全绿；CI 在 Python 3.11 与 3.13 运行。
- **许可证**：MIT（见 [LICENSE](LICENSE) 与 [docs/open-source-scope.md](docs/open-source-scope.md)）。
- **设计事实来源**：架构决策见 `docs/adr/ADR-001` ~ `ADR-009`（AI Gateway 见 [ADR-007](docs/adr/ADR-007-ai-gateway-and-workflows.md)，插件所有权/冲突让位见 [ADR-008](docs/adr/ADR-008-plugin-ownership-and-dependencies.md)，动态过程 + 静态总结见 [ADR-009](docs/adr/ADR-009-review-process-static-summary.md)），插件见 [docs/plugins.md](docs/plugins.md)，流程见 [docs/flows.md](docs/flows.md)，开发者路径见 [docs/plugin-dev-guide.md](docs/plugin-dev-guide.md)，术语见 [docs/glossary.md](docs/glossary.md)；`docs/01`–`docs/24` 为历史/专题设计（冲突时以新 ADR 为准）；`docs/selfdev/` 为开发归档。
- **旧名兼容**：旧 Task Center 的包名/CLI `self-loop`、模块 `task_center` 保留；旧单用户数据在 schema 升级时归入默认 admin 空间（见 [docs/migration-strategy.md](docs/migration-strategy.md)）。

## 当前功能总览

### 导航栏管理与命令面板（#15 / #16）

- **设置 → 导航管理**（`/settings/nav`，admin only，`data-settings-tab="导航"`）：列出可显示在侧边栏的导航项——核心项（概览 `/`、智能体 `/agents`、文件中心 `/artifacts`）与已启用插件贡献的 `nav` slot 条目（review 周期、automation 自动化（`/automation`，页内脚本/任务/运行三 Tab）、assistant 助手、visuals 可视化、radar 最新结果、link-proxy 链接等；`capture` 收件箱不作为独立导航项，而是智能体页组的第四个 Tab），每项显示标题/href/分组（核心/插件名）/当前显示状态；可勾选/取消「显示」并用顺序数字排序（数字越小越靠前；`设置 /settings` 固定显示不可隐藏）。
- **偏好存储**：全局 admin 偏好写入 `<data_dir>/plugins-state.json` 的可选 `nav` 键：`{"nav": {"hidden": ["/periods"], "order": ["/agents", "/"]}}`；保存保留 `plugins` 与 `configs` 不丢失，旧格式无 `nav` 键时默认全部显示/默认顺序。保存 POST `/settings/nav`（admin + CSRF）后刷新即生效（无需重启）；`/settings/nav/reset` 恢复默认。
- **隐藏 ≠ 禁用**：隐藏仅让该入口不出现在侧边栏（与命令面板）中；页面、插件路由/API/CLI、设置 Tab 仍正常，插件保持 loaded。禁用插件后其 nav 条目不出现（配置里的隐藏偏好保留，重新启用后仍按偏好隐藏），设置页的导航管理不受隐藏影响、可随时恢复。
- **Ctrl+K / Cmd+K 命令面板**（`src/task_center/web/static/command_palette.js`，原生 JS 无构建）：登录后任意页面按 `Ctrl+K`/`Cmd+K` 打开浮层（再次按下或 Esc 关闭），输入框实时过滤（标题/keywords/分组，大小写不敏感子串），↑↓ 移动高亮，Enter 跳转，点击/遮罩关闭；数据来自 `GET /api/v1/nav`。
- **命令面板 API**：`GET /api/v1/nav`（需登录，未登录 401 JSON）返回 `{"items": [{"title", "href", "group", "keywords", "kind"}]}`：核心页面（概览/智能体/请求/投递/文件中心/上传文档）、已启用插件 nav 条目与发现插件的设置链接（`/settings/plugins/{id}`，含已启用/已禁用标识与 CLI 命令关键词）、设置各 Tab（仅 admin 返回；非 admin 不包含任何 `/settings*` 项）；与 #15 的 `hidden` 偏好一致过滤隐藏导航项，去重且顺序稳定。

### 账号、空间与共享（U1–U4）

- **本地账号**：`human` / `agent` 两类；首个人类账号自动成为 `admin`，之后默认 `member`；密码只存 stdlib `scrypt` 哈希。
- **登录 / Session / CSRF**：`/login` 页面登录；服务端 session（HttpOnly、SameSite=Lax，`tc_session` cookie），默认 7 天过期；所有写请求（页面表单与 `/api/v1` 的 POST/PUT/PATCH/DELETE）需要 CSRF（`X-CSRF-Token` 或 `_csrf`），缺失返回 403；`/health` 匿名。旧 `safe_mode` / `--full` 已退役为无安全语义的兼容参数。
- **API token**：`self-loop token create|list|revoke`；明文只显示一次，库中存 SHA-256；Bearer token 用于 AI 账号/脚本（不需要 CSRF）。
- **owner 隔离**：所有业务表带 `owner_id`（空间主人）/`actor_id`（操作者）；1 账号 = 1 空间；人类只能读写自己的空间，对**自己创建**的智能体（AI 账号）空间只读可见；其他人类（含 admin）不可读；AI 只能读写自己的空间。
- **智能体**：`self-loop agent create|list`、页面 `/agents`、`/api/v1/agents*`；智能体（AI 账号，`type=agent`）拥有自己的周期/复盘/捕获/计划与每周活动视图（`/agents/{id}/activity`）。侧边栏只保留一个「智能体」入口，`/agents`、`/requests`、`/deliveries`、`/capture` 共用顶部四 Tab（智能体/请求/投递/收件箱，收件箱 Tab 仅在 `capture` 插件已加载时显示）。
- **Request / Deliverable / Delivery**：人类向自己的智能体发请求（状态 `pending → running → done / failed`）；AI 产出 Deliverable；完成后结果作为**副本**投回请求者空间。投递 = 复制一份到目标空间（`delivery_copies` + `deliveries` 记录），副本独立单向、原件不动、不回流、不自动同步、**无写回标记**、**无需接收确认**；可再次投递留多条记录。页面 `/requests`、`/deliveries`，API `/api/v1/requests*`、`/api/v1/deliveries*`、`/api/v1/copies*` 与 `/api/v1/me/*`。

### 插件运行时与内置插件（P2A–P2D, P5A）

- 运行时 `task_center.plugin_runtime`：从项目根 `plugins/<id>/plugin.toml`（或 `plugins/*.toml`）与 `task_center.plugins` entry points 发现、校验清单、依赖排序、加载、启停、失败隔离；贡献点含 `JobHandler`、`ReviewSectionProvider`、`AITool`、`PromptProvider`、`APIRoute`、`CLICommand`、`UISlot`、通用 `artifact_opener`（文件中心单文件操作入口，issue #25：`ctx.register_artifact_opener(suffixes/title/url_builder)`，`plugin_id` 由运行时注入，禁用/卸载自动撤销）、事件订阅、迁移登记（`plugin_migrations`）。清单可选声明 `provides`/`consumes`/`conflicts_with`（artifact id 约定 `kind:id`；重复提供与 `conflicts_with` 声明式让位在 `plugin list`/`plugin info`/`doctor`/设置页可见；owner 表见 [ADR-008](docs/adr/ADR-008-plugin-ownership-and-dependencies.md)）。CLI：`self-loop plugin list|info|enable|disable`（`plugin info <id> --graph` 输出依赖/被依赖/提供/消费/冲突 ASCII 图）；`doctor` 提示插件状态与关系诊断。
- **默认禁用策略**：仓库随附的全部内置/示例/模板插件清单 `enabled = false`，首次安装默认全部禁用；由管理员在 `/settings/plugins` 热启用或 `self-loop plugin enable <id>` 显式启用（无批量开启；`<data_dir>/plugins-state.json` 优先级最高，见 [docs/plugins.md](docs/plugins.md)）。下列「一方通用」/「个人/集成」是仓库随附、可由管理员启用的默认推荐集合。
- **一方通用插件（core 仓库随附、默认禁用、可显式启用）**：`automation`（统一入口 `/automation` + 页内脚本/任务/运行三 Tab，兼容旧 `/scripts` `/tasks` `/runs` 页面与 API、`automation.argv` JobHandler）、`review`（`/periods*` 周期首页/复盘/收件箱/日历/补课页面、`/planner*` `/summaries*`、`review`（含 `regenerate-summary`）/ `metrics` / `verify-week` CLI、导航）、`capture`（收件箱 `/capture`，作为智能体页组第四 Tab，与捕获/归档/转证据入口、`capture.poll` JobHandler）、`assistant`（`/assistant` AI 助手对话页、`/ai/audit` 审计与反馈页、info API）。
- **内置个人/集成插件（随附、默认禁用、完全可选）**：`garmin`（`health` CLI：`append` / `clean-markers` / `runs` / `register-fetch-task`，并贡献周总结健康区块）、`health-review`（独立健康区块插件；当 `garmin` 存在时让位，仅保留旧布局/测试兼容）、`visuals`（通用「JSON → image」渲染：`/visuals` 页面、`POST /visuals/render`、`/visuals/image/{path}`、导航；默认内置零依赖 SVG 引擎，imagekit 可选）、`weekly-visuals`（周数据可视化消费者，`requires = ["visuals"]`，贡献 `/visuals/weekly` 与旧 `/visuals/refresh` 兼容路径）、`radar`（原 `tech-radar`，`/results`、`radar` CLI（兼容别名 `tech-radar`）、导航；分类/规则由仓库根 `radar.toml` 配置）、`link-proxy`（`/links` `/l/{id}` `/api/v1/links` 链接代理与点击统计、导航；已从 `tech-radar` 拆出，二者互不依赖）、`reader`（文档阅读插件：不注册 `nav`，通过通用 `artifact_opener` 为文件中心的 `.pdf`/`.md`/`.markdown`/`.html`/`.htm` 贡献「阅读」入口 → `/reader?path=...`，阅读页左侧文档 + 右侧笔记/问答面板；PDF 用本地打包的 PDF.js，Markdown 安全渲染，HTML 清洗后禁脚本沙箱 iframe；笔记/会话按 owner 隔离并绑定文档内容哈希版本，旧版本笔记保留不误挂；问答仅基于选区/当前页/章节并带出处可跳回，AI 未配置时明确提示；所有路由复用文件中心 owner/访问范围检查；禁用后入口消失、`/reader*` 404，上传文件与已有笔记保留）、`github`（issue #36/#40：GitHub 数据源插件——按账号 GitHub 用户名/Git 提交邮箱归属 commits/issues/PRs，配置 `projects`（`别名 = owner/repo`，可多行）与 `token_env`（默认 `TASK_CENTER_GITHUB_TOKEN`，只读环境变量），贡献复盘材料源 `github` 并注册只读 AI 助手工具 `github_activity` / `github_get_item`；缺项目/缺 token/未填身份时结构化降级到 notes 不抛异常、不泄露 token；见 [docs/22-github-data-source.md](docs/22-github-data-source.md)）。
- **示例与模板（默认禁用）**：`plugins/example/`（JobHandler/ReviewSectionProvider/CLI/API/UI/Event 全量演示）、`plugins/template/`（可复制最小模板）。
- 启停：`/settings/plugins`（仅 admin，热生效）；或 `self-loop plugin enable|disable <id>`（写入 `<data_dir>/plugins-state.json`，重启/下次创建 app 生效）；或 `[plugins] enabled/disabled` 配置。禁用后相关页面 404、导航/CLI/API 撤销，核心仍可启动。
- **插件非沙箱**：进程内插件是受信任代码，`capabilities` 仅用于展示/审计；Web 不提供任意安装，只安装可信插件。

### 周期复盘与捕获（P3A/P3B）

- 领域模型（schema v16，ADR-009）：`periods`（`week`/`month`/`quarter`/`year`/`multi_year`）、`reviews`（**静态总结**：每周期至多一条、`markdown` 唯一权威内容，存在即已确认；旧六字段仅历史兼容）、`review_processes`（**动态过程**：消息/未确认草稿/缺口/补充材料/候选/`skipped_at` 跳过标记）、`review_summary_revisions`（总结 Markdown 显式编辑历史）、`captures`、`evidence`（历史兼容）、`plan_items`、`boundary_decisions`、`link_clicks`；`planner_entries.source` 记录下一步候选来源卡片。材料保持动态查询；工作台三态为「已有静态总结 / 未确认草稿 / 尚未保存总结」，已有总结后不再进入复盘过程，只允许编辑 Markdown。v13 重建 `reviews` 并迁移旧 `confirmed/draft/skipped` 数据；v14 修复跨月周派生父周期（恢复多数日期所在月默认，2026-W49 → 2026-12，显式边界决定优先）；v15 父周期 `start_date/end_date` 改为已有归属子周期的上卷派生范围（无子周期为空，自然边界仅作内部容器计算），并重算旧数据派生范围；旧 `planner_summaries` 可用 `scripts/migrate_legacy_summaries.py` 直接迁为静态总结（旧月/父总结按覆盖区间多数月份映射，标题月份不一致跳过报告 `month_mismatch`）。v16 为 `users` 增加账号级 `github_username` / `git_emails`（见 [docs/22-github-data-source.md](docs/22-github-data-source.md)）与 GitHub 材料源/助手工具。
- 上卷：覆盖率/缺口/过期标记/父草稿；只汇总已确认子复盘，不覆盖人工内容；`multi_year` 只含完整年份并标记未完整覆盖。长周期（月/季/年/多年）复盘材料只读直接子周期**已确认**的总结 Markdown；未确认不进入材料，缺期/未确认列出缺口并提供「去补这一期复盘」入口，绝不回读子周期原始卡片/捕获/文件/运行。
- UI：`/periods` 周期中心顶部收为三个页签：**周计划 / 复盘 / 总结**（旧 `/periods/calendar`、`/periods/catchup` 地址仍可达，不产生死链；跨月周在周复盘页提供显式归属月份切换（默认多数日期所在月）；`/periods?tab=` 重定向保留）。`/periods/review` 落到当前周复盘工作台；周工作台材料由插件注册的数据源按周期时间范围提供（周计划卡片、捕获、文件、运行、链接、Garmin 健康/运动、周期上下文等，声明 description/tags/阶段元数据），以周计划卡片为核心自动关联材料并支持用户调整/解除关联，未关联材料单列，材料栏顶部显示「需要补充的重点」缺口框，按标签/内容折叠分组并用原生弹窗展开详情；月/季/年默认只读直接子周期已保存总结，可按需核对原始材料；右侧为多轮讨论 + 同一份「当前复盘草稿」（标题行「卡片/内容」切换 + 「保存为静态总结」按钮，点击弹窗勾选下一步候选并确认；旧六段进行中过程读取/写入时迁移为四段+其他并补材料汇总首条消息），首条 AI 消息为材料汇总（AI 可用时完全由 AI 按 `review.chat` v2 约束生成：4–5 要点/约 200–400 字/覆盖主题结果数据未关联材料与缺口/不抄卡片标题/无来源 ID 或 URL/不提问；规则 fallback 仅在 AI 不可用时给极简分类数量+概览；输入为结构化 `material_digest.v1`；材料项带 `content_hash/snapshot_revision`，材料变化追加 `material_revisions` 与 diff 并把旧输出标记 `is_stale`、保留历史；工作台「重新汇总材料」/API 仅替换材料汇总消息不删普通对话；详见 [docs/review-material-digest.md](docs/review-material-digest.md)；#44 增加编辑范围保护/第一人称校验/历史清理与离线质量测评，见 [docs/review-ai-eval.md](docs/review-ai-eval.md)），默认四段（目标回顾/进展与成果/反思与收获/下周期重点）+ 保留「其他」兜底段（空时保存隐藏），AI 将基于行为/数据的变化观察直接写入「反思与收获」，来源 ID/依据行不在页面和 Markdown 展示（结构化溯源单独保存）；缺口收敛为最多 3 条（硬上限 5，结构化 `kind/question/reason/priority/sources/resolution`，过去计划卡片默认可信，不追问完成度/stderr 行数/自身反思，外部源缺失仅作 coverage 覆盖提示）；「现在补充」聚焦对话输入框并预填问题可直接回答，「下周期加强」保持候选项；补充材料立即进入材料列表/AI 上下文/同一草稿；「结束复盘」只保留 Markdown 定稿并显示未补齐提醒，确认弹窗无视图切换，可继续讨论或确认；下一步与「下周期加强」候选可勾选，确认只创建勾选项为下一周期 `PlannerEntry` 卡片（带 `source`，可编辑，重复确认幂等）。`/periods/summaries` 以按类型分组的单下拉选中即同页切换（无可见切换按钮；局部 `GET /periods/summaries/panel` + hash `#kind=&key=` 记录位置，支持刷新/前进后退，无 JS 时表单回退）并展示静态总结 Markdown（渲染 + 源文），有「编辑总结」按钮 + 原生弹窗编辑与修改历史，面包屑跳总结页（「打开复盘」跳复盘页）；`/periods/summaries` 兼容旧 `?kind=&key=`，`/periods/calendar` 时间线含周期列表与覆盖缺口，`/periods/catchup` 补课批量预备/确认/跳过（`skipped` 不惩罚）、`/capture` 收件箱（筛选、编辑、归档、关联周期、转证据、AI 分类建议）、`/settings` 设置中心（admin only；核心 Tab：设置 `/settings`、插件 `/settings/plugins`、账号 `/settings/accounts`、配置 `/settings/config`、模型 `/settings/models`，另有插件贡献设置 Tab，如 review 插件的「周期」Tab `/settings/periods`：多年块新建/删除、边界归属决定、复盘理念增删/改名/排序/恢复默认四方面、复盘节奏只读展示；理念保存后下一次新开始复盘生效，当前进行中复盘继续用开始时那套理念，不打断对话/不插消息）。「插件」Tab 支持插件列表/详情与启用/禁用热生效（默认全部禁用，无批量开启）。「账号」Tab（仅 admin）列出所有人类与智能体账号（名称/类型/角色/状态/创建者/创建时间）及其 API token（名称、ID、状态、创建时间、最后使用；不显示哈希与明文）：顶部按钮以原生 `<dialog>` 弹窗创建人类账号（admin/member）与智能体（AI 账号，必须指定人类创建者，可选同时生成 token）；列表行内「重置密码」按钮以弹窗重置人类账号密码（重置后该账号旧 session 立即失效；重置当前登录 admin 自己密码会回到登录页重新登录）；可为任意账号创建 token 与撤销 token。**token 明文只在创建时的本次响应页面显示一次**，不写入 URL/日志/数据库（库中只存 SHA-256 哈希），再次访问页面不再显示。「配置」Tab（仅 admin，`/settings/config`）按插件清单 `[plugin.config_schema.<key>]` 渲染键值表单（string/text/boolean/integer/number/path/select，含 label/help/默认值/当前保存值/required/「需重启生效」徽标），校验后保存到 `<data_dir>/plugins-state.json` 的 `configs` 并热应用到运行中插件（已启用插件热重载；禁用插件仅保存不启用；优先级 保存值 > `self-loop.toml [plugins.<id>]` > 默认值）。「导航」Tab（仅 admin，`/settings/nav`）管理侧边栏导航项显示/隐藏与顺序（见「导航栏管理与命令面板」）；「模型」Tab（仅 admin，`/settings/models`）集中配置 AI 模型：顶部状态卡（`disabled/unconfigured/missing_key/ready` 中文映射、默认 profile、key 是否可用、启用/预算/限流）、全局设置（启用开关、默认 profile、预算、限流，`POST /settings/models/global`）、profile 列表（`default` + 自定义 profiles 的 provider/model/base_url/api_key_env/key 状态/单价/预算/默认/编辑/设为默认/删除）与新建/编辑表单：保存到 `<data_dir>/ai-config.json`（优先级 `ai-config.json` > `self-loop.toml [ai]`；环境变量 `TASK_CENTER_AI_ENABLED=false`、`TASK_CENTER_AI_MODEL` 等仍最高优先），校验失败返回 HTTP 400 且不写盘/不改运行配置；成功即热生效（`app.state.tc.config.ai`、运行中 AI Gateway、`/api/v1/ai/status` 与 `/api/v1/ai/profiles` 立即反映，无需重启）。**密钥只从环境变量读取，设置页只填环境变量名（`api_key_env`），绝不保存/回显明文密钥**；`default` profile 不可删除、当前默认 profile 需先切换默认再删除。
- 旧 `/planner`、`/summaries` 与旧 `planner_*` 表保持兼容，由 `services/period_migration.py` 提供只读 dry-run 与幂等适配（`POST /api/v1/periods/adapt-legacy`）。

### AI Gateway 与 AI 工作流（P4A/P4B）

- **诊断脱敏**（issue #47）：`task_center.services.redaction` 统一规则（`sk-`/`sk-ant-`、GitHub PAT、Bearer/Authorization、cookie、赋值、带凭据 URL、JWT、PEM、长高熵 token 及配置引用的已知 secret），默认开启；`[executor].raw_logs` 原始日志 opt-in。
- **AI Gateway**（`task_center.ai_gateway`，内核能力）：provider 抽象（OpenAI-compatible + `mock`）、`[ai.profiles.*]` 模型 profile、PromptRegistry（7 个内置版本化提示词）、ToolRegistry（只读内置工具 + 写确认 + 审计）、ContextBuilder（最小必要、来源引用、信任分级、untrusted 清洗、脱敏、显式截断）、预算/限流/重试/超时、`ai_invocations` 审计（不存原始 prompt/response）；`ai_tool_invocations`（schema v11）逐工具调用持久审计（工具名/权限/来源/状态/错误/是否确认/耗时/关联 `invocation_id`，不存参数与结果，独立于模型审计故用量统计不变），`/ai/audit` 页面新增「工具调用审计」表。
- **默认开启 + 应急关闭**：`[ai].enabled` 默认 `true`；未配置 `model` 或缺少 key 时不外发，返回 `unavailable`；应急关闭用 `[ai].enabled = false` 或 `TASK_CENTER_AI_ENABLED=false`；`provider = "mock"` 可离线/测试。密钥只从环境变量读取。设置中心「模型」Tab 可改 profile/model/base_url/api_key_env 等，保存到 `<data_dir>/ai-config.json` 并热生效（优先级 `ai-config.json` > `self-loop.toml [ai]`，env 仍最高优先；绝不落盘明文密钥）。
- **AI 工作流**：周复盘预备（AI 草稿 + 规则回退）、输出陪练、上卷草稿（规则回退）、捕获整理（仅建议）、计划建议（人工采纳才创建计划项）、维护提醒（只读建议）；AI 输出带 `ai_generated` 标记，**人写字段不被静默改写**，AI 不可用时降级且不阻塞人工流程。
- **AI 助手对话（issue #20，后端 + 插件 UI）**：`services/assistant.py` 提供 owner 隔离会话存储（`<data_dir>/spaces/<owner_id>/assistant/<conversation_id>.json`，0700 目录、原子写、id 校验、历史裁剪）、`run_turn`（最多 `max_steps` 步只读工具循环，只执行白名单只读工具；`assistant.chat` 提示词默认 v3——issue #26 增加日期上下文/相对时间与只读工具，issue #40 增加 GitHub 只读工具 `github_activity`/`github_get_item`，v1/v2 保留；`list_plugins` 使用运行中 `plugin_runtime.registry` 的真实 `loaded` 状态且不输出 `path`；启用 `github` 插件后助手可查当前账号 GitHub commits/issues/PRs 并组合 `get_activity_overview` 回答；工具不可用/未配置如实说明缺口；`ai_invocations` 与 `ai_tool_invocations` 审计；AI disabled/unavailable/error/timeout 均结构化返回不崩溃）、`proposed_actions` 写建议只生成 `pending` 不自动执行，以及 `adopt_action`/`reject_action`（仅 owner；采纳经 ToolRegistry 写确认执行 `create_capture`/`update_review_intent`/`create_plan_item`；拒绝不改业务数据）。ToolRegistry 新增只读 `list_requests`/`list_deliveries`/`get_recent_runs`/`get_run_summary`/`get_ai_status`/`list_plugins` 与写工具 `create_capture`/`update_review_intent`/`create_plan_item`（严格 schema、owner 隔离）。**assistant 插件 `/assistant` 对话页**（启用 assistant 插件后可用）：展示 AI 状态提示（`disabled`/`unconfigured`/`missing_key` 时明确提示并可去 `/settings/models` 配置；无真实 key 时不外发、提交返回清晰错误不 500）、当前 owner 的历史会话列表（按更新时间倒序、新建对话、删除会话）、消息气泡与「AI 生成」元数据（profile/model/prompt/usage/成本/invocation 摘要）、本次工具调用列表（name/status/结果摘要）、`proposed_actions` 写入建议卡片（参数 JSON、仅 `pending` 可「确认执行」/「忽略」，采纳后才落库业务表，重复采纳不重复创建）、输入表单（`POST /assistant/messages`，303 回会话）；采纳/拒绝/删除分别走 `POST /assistant/actions/{conversation_id}/{action_id}/adopt|reject` 与 `POST /assistant/conversations/{conversation_id}/delete`（登录 + 全局 CSRF + owner 隔离，他人会话/动作 404 不泄露，AI 空间只读规则不变）。路由契约与测试见 [docs/assistant.md](docs/assistant.md)。
- **AI 用量/成本看板**：`services/ai_usage.py` 聚合当前 owner 指定月份（`month=YYYY-MM`，默认本地月）的 `ai_invocations`：调用次数（成功/回退/失败）、输入/输出/总 tokens、花费、预算/剩余/使用率、告警（>=80% 接近、>=100% 超预算、`budget_usd=0` 不限制），并按 profile/模型/天拆分；只读、owner 隔离。API `GET /api/v1/ai/usage?month=YYYY-MM`（未登录 401，非法月份 400）；CLI `self-loop ai usage [--month] [--json]`；`/ai/audit` 顶部「本月 AI 用量」区块支持月份切换与无调用空态。
- 页面 `/ai/audit`（AI 用量/状态/审计/反馈）、入口按钮位于周期/复盘/收件箱页；CLI `self-loop ai status|prompts|tools|invocations|usage|purge`；API `/api/v1/ai/*` 与 `/api/v1/periods|reviews|captures/*/ai/*`。详见 [docs/ai-gateway.md](docs/ai-gateway.md) 与 [ADR-007](docs/adr/ADR-007-ai-gateway-and-workflows.md)。

### 自动化、结果与旧功能兼容

- **脚本/任务/运行**：由 `automation` 插件提供统一入口 `/automation`（侧边栏「自动化」），页内「脚本 / 任务 / 运行」三 Tab（`?tab=scripts|tasks|runs`），沿用旧 `/scripts` `/tasks` `/runs` 页面与 `/api/v1/scripts|tasks|runs` API；从命令导入脚本、参数化管理、Web 选择文件/目录执行、历史参数、任务复用、运行记录（stdout/stderr/退出码/耗时/摘要）、任务级 5 段 cron（仅 `serve` 运行时生效，错过不补跑，同任务运行中跳过）。
- **文件中心与链接**：`/l/{id}` 链接代理与点击统计（`/links`，由 `link-proxy` 插件提供）、`/results` 最新结果（由 `radar` 插件提供；旧名 `tech-radar` 仍兼容配置/CLI 别名）、`/artifacts` 文件中心（issue #39 改版：顶部三 Tab「最近」`/artifacts` /「我的文档」`/uploads` /「文件浏览」`/artifacts?tab=browse`；相对路径根引用不暴露服务器绝对路径；支持文件夹与上传管理，插件可贡献文件源与「最近」区块，`radar` 结果已迁移为文件源）；`/uploads` 上传文档（按 owner 隔离，默认 admin 兼容旧目录）。文件中心列表与详情页对匹配的普通文件渲染已加载插件贡献的 `artifact opener` 按钮（目录与非匹配后缀不显示，内核模板不含具体插件判断）；启用 `reader` 插件后 PDF、Markdown、HTML 文件出现「阅读」入口进入 `/reader?path=...`（左侧文档、右侧笔记/问答，PDF 支持翻页/缩放/选字；笔记按用户与文档内容哈希版本隔离，文档更新后旧笔记保留在旧版本并提示；问答带出处，仅带选区/当前页/章节，AI 未配置/关闭时明确提示，回答仅在用户明确操作时保存为笔记）；禁用/卸载 `reader` 后入口消失、`/reader*` 404，文件中心原有上传/列表/预览/下载不变。PDF 渲染使用仓库内置本地打包的 PDF.js（`plugins/reader/static/pdfjs`，`pdfjs-dist` 4.10.38，Apache-2.0，来源 npm 包 `pdfjs-dist-4.10.38.tgz`，含 LICENSE/`standard_fonts`/`cmaps`，离线可用、无 CDN、不用浏览器原生 PDF iframe）；详见 [docs/plugins.md](docs/plugins.md) 与 [docs/15-v0.2.1-link-proxy-and-artifacts.md](docs/15-v0.2.1-link-proxy-and-artifacts.md)。
- **周计划/周总结旧版**：`/planner` 七列看板、`/summaries` 周总结/父总结/追加/AI 汇总（由 `review` 插件提供，旧表与旧 URL 保留）。
- **Garmin / 可视化**：`health` CLI 与周总结健康/跑步区块；`/visuals` 为通用「JSON → image」渲染页（默认内置纯 Python SVG 引擎，零外部依赖；imagekit 可选）；周数据可视化由 `weekly-visuals` 消费者插件提供（`/visuals/weekly`，图片仍由 `/visuals/image/{path}` 提供，imagekit 不配置时页面显示数据表并提示）。

## 快速开始

要求 Python 3.11+、[uv](https://docs.astral.sh/uv/) 0.11+、macOS/Linux。前端为 Jinja2 + 原生 JS/CSS，无 Node 构建。

```bash
# 1. 获取代码
git clone https://github.com/liuliqiu/SelfLoop.git
cd SelfLoop

# 2. 安装依赖（含 dev 组：pytest/ruff/mypy/httpx）
uv sync --all-groups        # 仅运行时可用 uv sync；个人集成依赖在可选 extra garmin/personal/all
uv run self-loop --help   # 旧别名 task-center --help 仍可用

# 3. 初始化配置与数据目录（生成 self-loop.toml 与 var/；旧 task-center.toml 仍可读）
uv run self-loop init

# 4. 创建首个 admin 人类账号（首个人类账号自动成为 admin，之后默认 member）
uv run self-loop user create admin --password '换成你的强密码'
uv run self-loop user list

# 5. 启动服务（默认 http://127.0.0.1:8765），浏览器打开后先登录 /login
uv run self-loop serve --open
```

- 首次启动前必须至少有一个账号，否则登录页会提示先运行 `self-loop user create`。
- 未登录访问业务页面会 303 跳转 `/login`；`/health`、`/login`、`/static/*` 匿名。
- 示例配置见 [examples/self-loop.example.toml](examples/self-loop.example.toml)（仅回环、`provider="mock"`、禁用可选个人插件）与 [examples/plugins.toml](examples/plugins.toml)。旧名 `task-center` / `task-center.toml` / 环境变量 `TASK_CENTER_*` 仍兼容；`SELF_LOOP_*` 优先。

### 启动冒烟（临时目录，不污染仓库）

```bash
TMP=$(mktemp -d)
mkdir -p "$TMP/proj"
git archive HEAD | tar -x -C "$TMP/proj"
cd "$TMP/proj"
uv sync --all-groups
TASK_CENTER_DATA_DIR="$TMP/data" uv run self-loop user create admin --password 'Smoke-Test-Passw0rd!'
TASK_CENTER_DATA_DIR="$TMP/data" TASK_CENTER_HOST=127.0.0.1 TASK_CENTER_PORT=18876 \
  uv run self-loop serve --no-open --port 18876 &
PID=$!
# 期望：/health 200、/login 200、未登录 / 303 跳转 /login
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:18876/health
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:18876/login
kill $PID; rm -rf "$TMP"
```

`TASK_CENTER_DATA_DIR` 决定 SQLite/日志数据目录；`TASK_CENTER_HOST`/`TASK_CENTER_PORT` 或 `serve --host/--port` 覆盖监听地址与端口。

### 首次登录后的常用步骤

1. 用创建的 admin 账号登录 `/login`，侧边栏可进入「周期」中心（内含本周期/时间线/补课/周计划/周总结 Tab）与 admin 专属「设置」（`/settings`，含 review 插件贡献的「周期」设置 Tab `/settings/periods`）。
2. 在 `/periods` 写本周 Intent、粘贴链接/文本快速捕获到收件箱；在 `/capture` 整理捕获、关联周期或转为证据。
3. 在 `/periods/week/<ISO 周>` 填写四栏复盘并确认；在 `/periods/catchup` 批量补课或跳过。
4. 在 `/agents` 创建智能体（可同时生成 token），在 `/requests` 发请求并按需投递副本到 `/deliveries`（三页共用顶部 Tab）。
5. 可选：在「设置 → 模型」（`/settings/models`）配置 profile/model/base_url/api_key_env（或编辑 `[ai]`/`ai-config.json`），并设置环境变量 `TASK_CENTER_AI_API_KEY` 后启用 AI 工作流（默认开启但未配置不外发）。
6. 退出登录在侧边栏底部；`POST /logout` 清除服务端 session。

## 常用命令

```bash
uv run self-loop version
uv run self-loop doctor            # 配置/目录/数据库/允许根/端口/插件/AI 状态
uv run self-loop user create|list|set-password
uv run self-loop token create|list|revoke
uv run self-loop agent create|list
uv run self-loop request send|list|deliveries
uv run self-loop plugin list|info|enable|disable
uv run self-loop plugin info example --graph
uv run self-loop ai status|prompts|tools|invocations|purge
uv run self-loop backup create|list|verify|restore|register-schedule  # 备份/恢复（见下文）
uv run self-loop review prepare|status|save|skip   # 依赖 review 插件
uv run self-loop review regenerate-summary --week 2026-W52 [--dry-run]  # 仅重新生成材料汇总
uv run python scripts/migrate_legacy_summaries.py --config self-loop.toml        # 旧周总结/父总结迁移预览（dry-run）
uv run python scripts/migrate_legacy_summaries.py --config self-loop.toml --apply  # 先自动备份再迁移为静态总结
uv run self-loop metrics set / verify-week            # 依赖 review 插件
uv run self-loop health append|clean-markers|runs|register-fetch-task  # 依赖 garmin 插件
uv run self-loop radar results                         # 依赖 radar 插件（tech-radar 仍为兼容别名）
uv run self-loop serve --no-open --port 8876
```

## 配置

默认读取当前目录的 `self-loop.toml`（若不存在则回退读取旧名 `task-center.toml`；显式 `--config` 或 `SELF_LOOP_CONFIG`/`TASK_CENTER_CONFIG` 仍优先）；`self-loop init` 会生成一份 `self-loop.toml`（旧配置键保持兼容，不会覆盖已有旧配置）。完整示例见 [examples/self-loop.example.toml](examples/self-loop.example.toml)。关键配置：

```toml
[core]
data_dir = "var"
timezone = "Asia/Shanghai"

[server]
host = "127.0.0.1"
port = 8765
open_browser = true
# 跨主机/公网请置于 HTTPS 反向代理后：
# cookie_secure = true            # 或 TASK_CENTER_COOKIE_SECURE=1
# session_ttl_seconds = 604800    # 或 TASK_CENTER_SESSION_TTL_SECONDS

[fs]
allowed_roots = ["~"]             # 文件/目录选择器允许访问的根目录

[executor]
max_parallel = 2
max_queue = 50
default_timeout = "1h"
kill_grace = "5s"
shutdown_grace = "10s"
max_log_bytes = 104857600

[scheduler]
enabled = true
tick_seconds = 5
batch_size = 50
missed_grace_seconds = 60

[artifacts]
roots = ["var/radar"]             # 文件中心只读根目录
upload_dir = "var/radar-uploads"  # 默认 admin 的上传目录（其他 owner 在 spaces/<id>/uploads）
max_preview_bytes = 1048576
upload_max_bytes = 10485760

[ai]
# 默认开启；未配置 model/key 不外发；应急关闭：enabled=false 或 TASK_CENTER_AI_ENABLED=false
enabled = true
provider = "openai"               # openai | mock
base_url = "https://api.openai.com/v1"
model = ""                        # 例如 "gpt-4o-mini"；也可只配 profiles
api_key_env = "TASK_CENTER_AI_API_KEY"  # 密钥只从环境变量读取
timeout_seconds = 60
max_input_chars = 48000
max_output_tokens = 4000
temperature = 0.2
prompt_version = "planner-parent-v1"
default_profile = "default"
budget_usd = 10.0                 # 每 owner 累计预算（USD，0 = 不限制）
rate_limit_per_minute = 60        # 每 owner 每分钟限流（0 = 不限制）
max_retries = 1

# 可选 profile（未写字段回退 [ai]）
# [ai.profiles.cheap]
# provider = "openai"
# model = "gpt-4o-mini"
# api_key_env = "TASK_CENTER_CHEAP_KEY"
# input_cost_per_1k = 0.00015
# output_cost_per_1k = 0.0006
# budget_usd = 2.0
# [ai.profiles.mock]
# provider = "mock"
# model = "mock-model"

[visuals]
# 通用 /visuals JSON → image 渲染：默认 svg（内置纯 Python，零外部依赖）；imagekit 可选
engine = "svg"
imagekit_path = "~/code/ai_image"
output_dir = "output/visuals"

[health]
# Garmin 健康数据根目录（garmin 插件使用）
data_dir = "var/health"

[plugins]
# enabled = ["automation", "review", "capture", "assistant"]
# disabled = ["garmin", "visuals", "weekly-visuals", "radar", "link-proxy", "health-review"]
# [plugins.example]
# enabled = false
```

- 密钥只从环境变量读取：`TASK_CENTER_AI_API_KEY`、`TASK_CENTER_CHEAP_KEY`、`TECH_RADAR_AI_API_KEY` 等；`.env` 不提交（模板见 [.env.example](.env.example)）。设置页「模型」Tab 只保存环境变量名（`api_key_env`）到 `<data_dir>/ai-config.json`，绝不保存/回显明文密钥。
- AI 配置优先级：环境变量（应急开关/覆盖） > `<data_dir>/ai-config.json`（设置页「模型」Tab 保存） > `self-loop.toml [ai]` / `[ai.profiles.*]` > 默认值；`ai-config.json` 的 `profiles` 表是完整快照（可删除 profile），文件损坏/非 dict 时容忍并回退到 `self-loop.toml [ai]`，不阻止启动。示例：`{"enabled": true, "default_profile": "cheap", "profiles": {"default": {...}, "cheap": {"provider": "mock", "model": "mock-model", "budget_usd": 2.0}}}`。
- 文件中心只读，仅允许 `[artifacts].roots` 与可读上传目录下的文件；上传按 owner 隔离，旧 `upload_dir` 作为默认 admin 的兼容目录。
- 定时只在 `self-loop serve` 运行时生效；任务以服务进程用户身份、argv 形式执行（无 shell 管道/重定向/通配符）。
- 插件启停写入 `<data_dir>/plugins-state.json`，不重写 `self-loop.toml`。

### 备份与恢复

```bash
uv run self-loop backup create [--json]                       # 创建快照并按 keep 清理最旧
uv run self-loop backup list [--json]                         # 列出有效快照
uv run self-loop backup verify <snapshot-id|path> [--json]    # 校验 hash/size/DB integrity
uv run self-loop backup restore <snapshot-id|path> --yes [--dry-run] [--json]
uv run self-loop backup register-schedule [--cron "15 4 * * *"] [--user <账号>] [--json]
```

- 配置 `[backup]`（可选）：`dir` 默认 `<data_dir>/backups`、`keep` 默认 7、`include_uploads`/`include_health` 默认 true；快照目录 `0700`、文件 `0600`，含 `manifest.json`（sha256/size/版本/scope）、SQLite 在线备份 `task-center.db`、主配置 `config/<name>`、`state/plugins-state.json|ai-config.json|onboarding.json`、`files/uploads/`（legacy + `spaces/*/uploads`）与 `files/health/` JSON。
- 默认**不含** `logs/`、artifact roots（如 `var/radar`）、缓存、WAL/SHM、`.env`、密钥文件与 Garmin token。
- 保留 `keep` 份（至少 1 份，仅清理合法命名且有 manifest 的快照）；`<backup_dir>/.lock` 防重叠；创建失败清理临时目录不推进保留序列。
- 恢复前先 verify，需 `--yes`；数据库被占用时拒绝（先停服）；恢复前自动生成 `pre-restore` 安全快照；DB 原子替换并清理旧 WAL/SHM；上传/健康按快照相对路径覆盖写回、不删除当前额外文件；拒绝路径穿越与根外符号链接。
- `register-schedule` 幂等创建/更新名为「SelfLoop 每日备份」的脚本（`python -m task_center.cli backup create --json`）、任务与默认每天 04:15 的 cron（`success_policy=keep`）；执行依赖 `automation` 插件，禁用时调度明确失败记录且不影响服务。
- 设计细节见 [docs/23-backup-and-restore.md](docs/23-backup-and-restore.md)。

## 登录与账号

### 首次初始化 / Bootstrap

```bash
uv run self-loop user create admin --password '你的强密码'      # 首个 admin
uv run self-loop user create alice --password '...'            # member
uv run self-loop user create bob --password '...' --admin
uv run self-loop user set-password admin --password '新密码'    # 使旧 session 失效
uv run self-loop user list

# AI 账号（无密码、不能设 admin、必须由人类账号创建）
uv run self-loop user create helper-ai --type agent --created-by admin
# 或页面/CLI 的智能体入口
uv run self-loop agent create helper-ai
```

- 人类密码使用 stdlib `hashlib.scrypt` + 随机 salt，恒时比较；AI 账号由 `--created-by`/`agent create` 绑定创建者（负责人）。
- 页面与 `/api/v1` 默认需要登录；`/login`、`/health`、`/static/*` 匿名。登录失败返回「用户名或密码错误」。
- 写请求需要 CSRF：请求头 `X-CSRF-Token` 或表单字段 `_csrf`；页面模板与 `static/app.js` 已自动带上。
- Session 默认 7 天（`[server].session_ttl_seconds` / `TASK_CENTER_SESSION_TTL_SECONDS`，最小 60 秒）。

### API token（AI 账号 / 脚本）

```bash
uv run self-loop token create helper-ai --name automation   # 明文只打印一次
uv run self-loop token list helper-ai
uv run self-loop token revoke <token_id>

curl -H "Authorization: Bearer tc_xxx" http://127.0.0.1:8765/api/v1/scripts
curl -X POST -H "Authorization: Bearer tc_xxx" -H "Content-Type: application/json" \
  -d '{"url":"https://example.com","title":"x"}' http://127.0.0.1:8765/api/v1/links
```

- `/api/v1/*` 未登录返回 401 JSON（`error.code=unauthenticated`）；Bearer token 查找 active 用户并更新 `last_used_at`，过期/撤销返回 401；Bearer 请求不需要 CSRF。
- 同页请求使用 cookie session；当前用户可通过 `request.state.current_user` 获取。

### 空间与协作边界

- 每人/每个 AI 账号一个空间；业务查询/写入强制按 `owner_id` 过滤。
- 创建者对自己创建的智能体（AI 账号）空间只读可见（含周期/复盘/捕获/请求/交付/每周活动），**不可修改**；其他人类（包括 admin）不可读。
- AI 只能读写自己的空间；人类不能向别人的智能体或别的人类发请求。
- 共享只能通过**投递副本**：`POST /api/v1/deliveries` 或页面 `/deliveries`、`/requests`；副本归接收者，修改不回流，原件更新不自动同步，无需接收确认。

### HTTPS / 部署安全边界

- 默认只监听 `127.0.0.1`；跨主机/公网请置于 HTTPS 反向代理后并设置 `TASK_CENTER_COOKIE_SECURE=1`（或 `[server].cookie_secure = true`）让 cookie 带 `Secure`。
- Host/Origin 校验保留（拒绝 `Origin: null` 写请求）；`/health`、`/l/{id}` 匿名（报告链接代理保持可跳转，点击统计/链接管理仍需登录）。
- 本地 CLI（`user`/`token`）直接操作 SQLite，只应由本机 OS 用户使用；保护 `data_dir` 权限（默认 `0700`）。
- 详见 [SECURITY.md](SECURITY.md)。
- **API key / token 泄露应急**：发现凭据已泄露时按 [docs/security/incident-response.md](docs/security/incident-response.md) 操作——**先止血、先轮换**（provider 撤销 key、`self-loop token revoke <id>`、`self-loop user set-password` 失效 session），再清理工作区与 Git 历史；只删除文件或改 commit 不算解决，已推送过的 secret 按已泄露处理。
- **提交前密钥扫描**：新克隆执行一次 `git config core.hooksPath .githooks`（需本机 `gitleaks` 在 PATH）；hook 会拒绝 staged 的 `docs/selfdev/` 原始运行产物并用 `.gitleaks.toml` 扫描 staged diff（`--redact`，不回显完整密钥）。手动命令、精确白名单与加白流程见 [docs/security/secret-scan.md](docs/security/secret-scan.md)；CI 的 `secret-scan` 在 push/PR 之后运行，只作兜底。
- **CI 供应链与依赖审计**：`.github/workflows/` 的第三方 action 固定到 40 位 commit SHA（行尾 `# vX.Y.Z` 注释），Dependabot 每周检查 `github-actions` 与 `uv`（不自动合并）；`dependency-audit` workflow 每周一及 push/PR 用 `scripts/security/dependency_audit.py` 对 `uv.lock` 查 OSV，high/critical 失败并把 Markdown 报告作为 artifact 上传，临时例外需在 `.github/dependency-audit-exceptions.json` 记录原因与到期日。SHA 升级流程、Dependabot PR 处理与漏洞分诊见 [docs/security/dependency-audit.md](docs/security/dependency-audit.md)。

## 安全与自托管限制

**安全基线**：argv 执行不用 shell；回环绑定、Host/Origin 校验；任务日志/摘要/下载、错误页面/JSON 错误、AI provider 错误与审计错误字段默认统一脱敏（原始日志仅 `raw_logs` 显式 opt-in）；文件访问限制在允许根目录（realpath 白名单）；上传仅文档格式（`.md`/`.markdown`/`.txt`/`.docx`/`.xlsx`/`.pptx`/`.pdf`/`.csv`/`.json`/`.html`/`.htm`/`.xml`）且按 owner 存放；无 CORS；AI 密钥只从环境变量读取；AI 审计不存原始输入输出；AI 上下文对外部内容做 untrusted 隔离与脱敏。

**已知限制（如实列出）**：

- **单进程 / 单 SQLite**：不做多实例水平扩展、不拆库、无外部队列；适合本地/单机自托管。
- **插件非沙箱**：进程内插件是受信任代码，`capabilities` 不构成权限边界；仅安装可信插件，Web 不提供任意安装。
- **AI 无真实 key 时降级**：未配置 model/key 或 `ai.enabled=false` 时返回结构化 `unavailable`/`disabled`，预备/上卷回退规则草稿，其余工作流不执行；测试全部使用 mock，不发起真实调用。
- **旧 planner 兼容**：旧 `/planner` `/summaries` 与旧 `planner_*` 表仍可用；新周期模型通过适配器读旧写新，需要在 `/api/v1/periods/adapt-legacy` 显式触发。
- **旧数据共享只读路径**：默认 admin 仍可读取旧全局上传目录（`artifacts.upload_dir`）与旧健康数据目录（`var/health`）；其他 owner 使用 `spaces/<owner_id>/...` 隔离目录。
- **显式授权未实现**：跨空间只支持投递副本，没有按范围/时间的显式授权模型；AI 工具自动循环默认关闭（需显式 opt-in）。
- **运维功能部分实现**：备份/恢复（内核 CLI：create/list/verify/restore/register-schedule，见 [docs/23-backup-and-restore.md](docs/23-backup-and-restore.md)）已实现；Web 恢复向导、自动清理（gc）、通知、Prometheus 指标未实现；`docs/12` 的复杂 Bash wrapper 与 AI 解析器仍未实现；调度仅支持任务级 cron（interval/condition/YAML/自动重试未实现）。
- **文件/可视化外部依赖**：`visuals` 通用渲染默认使用内置纯 Python SVG 引擎（无 Node/imagekit 也能渲染）；`imagekit` 引擎与 `weekly-visuals` 的周数据出图需要外部 imagekit + Node（不配置时页面提示错误/保留数据表，不影响核心与 SVG 渲染）；Garmin 取数需要可选依赖 `garmin-fit-sdk`/`garth` 与 token；不配置时相关功能不可用但核心正常启动。
- **GitHub 线上配置缺口（47）**：47 已部署 `github` 插件并配置 `projects`（`SelfLoop = liuliqiu/SelfLoop`、`LikeWater = liuliqiu/LikeWater`），但尚未注入只读 PAT（`TASK_CENTER_GITHUB_TOKEN`），线上 GitHub 材料源与助手工具暂不可用，需按 [docs/22-github-data-source.md](docs/22-github-data-source.md) 配置环境变量后验证（跟踪 issue #40）；代码/测试已交付。
- **备份线上状态（47）**：内核备份/恢复（issue #41）已实现并在 47 完成手动快照 `20261227T195015Z`（verify 通过）、注册每日 04:15 定时任务「SelfLoop 每日备份」（依赖 `automation` 插件）与隔离目录恢复演练；自动轮转/通知、Web 恢复向导仍在规划中（见 [docs/23-backup-and-restore.md](docs/23-backup-and-restore.md) 与 `docs/selfdev/2026-12-27.md`）。
- **复盘 AI 质量（#44）**：`review.chat@v3` 编辑范围保护、第一人称/元话语/来源清洗与重复/粒度校验、`scripts/clean_review_statements.py` 历史清理与 `scripts/eval_review.py` 离线 replay 测评（10/10 基线）已实现，见 [docs/review-ai-eval.md](docs/review-ai-eval.md)。

## 插件开发

- 入门路径：[docs/plugin-dev-guide.md](docs/plugin-dev-guide.md)（从模板到上线：清单字段现状、`register(ctx)`、`config_schema`/`ctx.config`、`settings_section`、钩子对照表、降级与协作约定、测试示例）。
- 流程视角：[docs/flows.md](docs/flows.md)（六条主流程、Mermaid 全景/时序图、场景 → 贡献点决策表、流程术语 ↔ 代码符号对照表）。
- 运行时与清单/贡献点/启停/失败隔离事实来源：[docs/plugins.md](docs/plugins.md)。
- 最小可复制模板：[plugins/template/](plugins/template/)（默认禁用；复制到 `plugins/<my-plugin>/`、改 `plugin.toml` 后 `self-loop plugin enable <my-plugin>`）。
- 可加载示例：[plugins/example/](plugins/example/)（JobHandler / ReviewSectionProvider / CLI / API / UI / Event / `config_schema`）。
- 内置插件清单与贡献点见 [docs/plugins.md](docs/plugins.md)；插件之间通过事件/贡献点/公开服务交互，不互相 import。
- 插件默认禁用（需管理员显式启用）；设置页仅 admin 可访问；进程内插件是受信任代码，**不宣称沙箱**，不要运行不受信任的插件。

## 测试与静态检查

```bash
uv sync --all-groups
uv run pytest -q                 # 当前 1375 tests（含架构守卫与仓库卫生测试）
uv run ruff check .
uv run ruff format --check .
uv run mypy src scripts
```

CI（`.github/workflows/ci.yml`）在 Python 3.11 与 3.13 上执行相同命令，使用固定 SHA 的 `astral-sh/setup-uv` 与 `uv.lock` 缓存；另有 `secret-scan`（gitleaks）与 `dependency-audit`（每周一 + push/PR 对 `uv.lock` 查 OSV，high/critical 失败，报告见 Actions artifact）。

依赖审计本地命令：

```bash
uv run python scripts/security/dependency_audit.py --out dependency-audit-report.md --audit-level high
```

## 文档与样例

- [CONTRIBUTING.md](CONTRIBUTING.md)：开发环境、测试/静态检查、插件开发、架构约束、PR 规范。
- [PRIVACY.md](PRIVACY.md)：本地/自托管数据、AI 外发范围、密钥管理、审计与删除、备份。
- [docs/23-backup-and-restore.md](docs/23-backup-and-restore.md)：备份与恢复（范围/布局/CLI/恢复步骤/限制/安全/不含 radar 说明）。
- [docs/24-daily-card-drafts.md](docs/24-daily-card-drafts.md)：每日周计划卡片草稿（`scripts/daily_cards.py`，本地 git + `docs/selfdev` 日志，只读、纯标准库）。
- [docs/22-github-data-source.md](docs/22-github-data-source.md)：GitHub 数据源插件与账号基本信息（含只读助手工具，issue #36/#40）。
- [docs/review-material-digest.md](docs/review-material-digest.md)、[docs/review-ai-eval.md](docs/review-ai-eval.md)：复盘 AI 材料汇总（#38）与质量测评/清理（#44）。
- [SECURITY.md](SECURITY.md)：漏洞报告、HTTPS 反向代理、session/CSRF/token、插件非沙箱、prompt 注入边界。
- [docs/security/incident-response.md](docs/security/incident-response.md)：API key / token 泄露应急 runbook（先轮换后清历史、按凭据类型的撤销方式、记录与验证、角色分工、纸面演练与仍缺的自动化）。
- [docs/security/dependency-audit.md](docs/security/dependency-audit.md)：CI action SHA 固定与升级流程、Dependabot PR 处理、`uv.lock` OSV 依赖审计与限时例外审批、漏洞分诊。
- [docs/ui-interaction-guidelines.md](docs/ui-interaction-guidelines.md)：前端交互规范（SSR + 渐进增强、同页局部加载、query/hash 状态恢复、原生 `<dialog>` 弹窗、反馈与测试约定）。
- [docs/flows.md](docs/flows.md)：六条主流程（启动与插件加载、周期与上卷、捕获→证据→周复盘、请求与投递、AI Gateway 与工作流、定时/Job）、Mermaid 全景/时序图、贡献点决策表与术语↔代码符号对照表。
- [docs/plugin-dev-guide.md](docs/plugin-dev-guide.md)：插件开发者从模板到上线、钩子对照表、配置/设置 Tab、降级与插件间协作约定。
- [docs/plugins.md](docs/plugins.md)：插件运行时、清单字段、贡献点、内置插件、示例与模板（事实来源）。
- [docs/ai-gateway.md](docs/ai-gateway.md)：AI Gateway 配置、profile、prompt/tool、审计/预算与 AI 工作流；[docs/assistant.md](docs/assistant.md)：AI 助手会话/工具循环/写建议确认与 `/assistant` 页面/路由契约。
- [docs/adr/](docs/adr/)：ADR-001 ~ ADR-009（领域边界、插件 SPI、边界决定与上卷、空间与隔离、认证与智能体、投递副本与请求、AI Gateway 与工作流、插件所有权与让位、动态过程 + 静态总结）。
- [docs/README.md](docs/README.md)：设计文档总索引（含新文档与旧 `docs/01`–`docs/24` 历史设计）。
- [docs/migration-strategy.md](docs/migration-strategy.md)、[docs/open-source-scope.md](docs/open-source-scope.md)、[docs/glossary.md](docs/glossary.md)。
- [examples/README.md](examples/README.md)：**全部虚构**的样例配置、捕获项与复盘 JSON（不含真实个人/健康/Garmin 数据）。
- 历史设计（旧 Task Center）：[docs/README.md](docs/README.md) 索引 `docs/01`–`docs/24`；`docs/selfdev/` 仅保留脱敏后的每日 `YYYY-MM-DD.md` 汇总。

## 技术雷达（可选辅助工具）

`scripts/` 下有独立于服务运行时的抓取/周报工具（抓取 GitHub Trending、AI Index、掘金、Hacker News、Product Hunt、知乎、华尔街见闻、财联社、凤凰网、中指云房价、易车等），按分类生成周报与过程文档；由 `radar` 插件读取结果（`/results`），链接代理 `/links`、`/l/{id}`、`/api/v1/links` 由 `link-proxy` 插件提供（周报生成仍调用内核 `services.links`，未启用 `link-proxy` 时保留原始 URL）。用法见 [scripts/README.md](scripts/README.md)、[tech-radar.toml](tech-radar.toml) 与 [docs/13-tech-radar.md](docs/13-tech-radar.md)。

同一目录下的 `scripts/daily_cards.py` 从本地 git 提交与 `docs/selfdev/YYYY-MM-DD.md` 开发日志生成每日周计划卡片草稿（Markdown + JSON，只读、纯标准库、不联网），用法见 [docs/24-daily-card-drafts.md](docs/24-daily-card-drafts.md)。

```bash
uv run python scripts/fetch/fetch_daily.py           # 每日抓取
uv run python scripts/report_weekly.py --week last   # 生成上一周周报
uv run python scripts/sync_radar.py                  # 从服务器同步结果
uv run self-loop serve --no-open                   # 启用链接代理后重新生成周报
```

## 项目结构

```text
.
├── AGENTS.md
├── README.md
├── CONTRIBUTING.md / PRIVACY.md / SECURITY.md / LICENSE (MIT)
├── pyproject.toml / uv.lock
├── .github/
│   ├── dependabot.yml              # 每周更新 github-actions（SHA）与 uv 依赖（仅 PR，不自动合并）
│   ├── dependency-audit-exceptions.json  # 限时审计例外（原因 + 到期日）
│   └── workflows/
│       ├── ci.yml                  # ruff/format/mypy/pytest（3.11 + 3.13）+ secret-scan（gitleaks）
│       └── dependency-audit.yml    # uv.lock → OSV 审计（push/PR/每周一），报告上传 artifact
├── docs/                           # ADR(001-009)、flows、plugin-dev-guide、plugins、ai-gateway、迁移、术语、历史/专题设计（selfdev 为开发归档）
├── plugins/                        # automation/review/capture/assistant/github + garmin/visuals/weekly-visuals/radar/link-proxy/health-review/reader + example/template
├── examples/                       # 虚构样例（配置、captures/review JSON）
├── scripts/                        # 技术雷达/健康等独立辅助工具
├── tech-radar.toml / tech-radar.local.toml.example
├── src/task_center/
│   ├── api/                        # FastAPI app、JSON API、页面、认证/CSRF 中间件
│   ├── parsing/                    # 命令解析、参数校验、模板渲染
│   ├── storage/                    # SQLAlchemy 模型、SQLite、schema v16 迁移
│   ├── executor/                   # 子进程、日志、超时/取消、摘要
│   ├── scheduler/                  # 进程内 cron 调度（JobHandler）
│   ├── services/                   # 脚本/任务/运行/链接/结果/上传/周期复盘/请求投递/AI 工作流等
│   ├── ai_gateway.py / ai_provider.py / prompt_registry.py / tool_registry.py / context_builder.py
│   ├── plugin_runtime.py / plugins.py / jobs.py / review_sections.py
│   ├── web/                        # Jinja2 模板 + CSS/JS
│   └── cli/                        # init/serve/doctor/version/plugin/user/token/agent/request/ai + 插件挂载命令
├── tests/                          # unit / api（含架构守卫与仓库卫生测试）
└── var/                            # 运行时数据（忽略）
```

## 开发约定

- **设计先行**：行为/契约变更先更新 `docs/` 或新增 ADR；旧设计 `docs/01`–`docs/24` 与新 ADR 冲突时以新 ADR 为准。
- **架构约束**：内核只定义 SPI/贡献点，不直接 import 个人插件代码；个人/集成功能放在 `plugins/`；owner 隔离、认证与写保护是硬约束。详见 [CONTRIBUTING.md](CONTRIBUTING.md)。
- **不提交个人数据/密钥**：`var/`、`output/`、`.env`、本地 toml、db、token 均已忽略；测试使用合成 fixture。

## 许可证

MIT（见 [LICENSE](LICENSE)；开源范围见 [docs/open-source-scope.md](docs/open-source-scope.md)）。
