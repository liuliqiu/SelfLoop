# SelfLoop 流程总览（flows）

> 适用范围：当前 HEAD 已实现的能力（P2 插件运行时、P3 周期/复盘/捕获/上卷、U4 请求与投递、P4 AI Gateway 与 AI 工作流、P5 个人插件抽离、设置中心热启停/配置/模型）。
> 后续 issue 中规划的 `provides`/`consumes`、自动 AI 工具循环、跨空间显式授权、Web 插件安装、interval/condition 调度、通知/GC 等**尚未实现**，本页不把它们写成已完成能力。
> 插件开发落地步骤见 [plugin-dev-guide.md](plugin-dev-guide.md)；插件运行时/清单/贡献点事实来源见 [plugins.md](plugins.md)；架构决策见 [adr/ADR-001](adr/ADR-001-domain-boundaries.md) ~ [adr/ADR-007](adr/ADR-007-ai-gateway-and-workflows.md)。

## 0. 主线一句话与全景

**主线一句话**：SelfLoop 以 `Period` 为聚合根，把「周期（周/月/季/年/多年块）→ 意图 → 捕获 → 计划 → 执行 → 产出 → 复盘 → 上卷」串成闭环；插件通过贡献点接入各环节，AI Gateway 默认开启但未配置/关闭时结构化降级，个人/集成功能可禁用而不影响内核启动。

```mermaid
flowchart LR
    P["周期 Period<br/>week / month / quarter / year / multi_year"] --> I["意图 Intent<br/>Review.intent"]
    I --> C["捕获 Capture<br/>captures 收件箱"]
    C --> PL["计划 PlanItem<br/>plan_items"]
    PL --> E["执行 Execute<br/>自动化 Task → Run / 人工推进"]
    E --> O["产出 Output / Artifact<br/>runs 结果 / uploads / links / 外部数据"]
    O --> R["复盘 Review<br/>四栏 + Evidence + 周总结"]
    R --> RU["上卷 Rollup<br/>rollup_plan / AI 草稿"]
    RU --> P

    subgraph K["内核（Kernel）"]
        PG["AI Gateway<br/>profiles / prompts / tools / 预算 / ai_invocations"]
        PR["PluginRuntime<br/>discover → load → register → unload"]
        SCH["Scheduler + JobHandler<br/>task_schedules"]
        REQ["Request → Deliverable → Delivery<br/>请求与投递副本"]
    end

    subgraph PL2["插件贡献点"]
        RV["review：/periods* /planner* /summaries* + settings_section"]
        CP["capture：/capture + capture.poll"]
        GM["garmin：health CLI + garmin.health section"]
        AU["assistant：/assistant /ai/audit"]
        TR["radar：/results"]
        LP["link-proxy：/links /l/{id} /api/v1/links"]
        VS["visuals：/visuals /visuals/render /visuals/image/{path}"]
        WV["weekly-visuals：/visuals/weekly /visuals/refresh（requires visuals）"]
        AT["automation：/ /automation(脚本/任务/运行) + automation.argv"]
        RD["reader：artifact opener（文件中心「阅读」→ /reader）+ 笔记/问答（无 nav）"]
    end

    PR --> PL2
    RV -. 页面/CLI .-> R
    CP -. 收件箱 .-> C
    GM -. ReviewSectionProvider .-> R
    PL -. 计划项 .-> PL
    AT -. Job 执行 .-> E
    PG -. AI 草稿/建议（人工采纳才写人写字段） .-> R
    PG -. 分类建议 .-> C
    PG -. 上卷草稿 .-> RU
    REQ -. 交付副本 .-> O
    RD -. artifact opener + 阅读页 .-> O
```

> 读图说明：箭头表示**数据/流程方向**，虚线表示插件或内核能力对该环节的贡献；AI 永不静默改写人写字段（`intent`/`input_summary`/`output_text`/`change_did`/`change_self`/`next_steps`）。

---

## 1. 启动与插件加载

**触发者**：进程启动（`self-loop serve` / ASGI `create_app`）、CLI 命令（`self-loop plugin ...`、`doctor`、`review ...` 等惰性加载启用插件）、管理员在设置页热启停。
**入口**：`create_app(config)`（`src/task_center/api/app.py`）、`PluginRuntime.load_all()`、lifespan、`/settings/plugins`、`/settings/plugins/{plugin_id}/{enable|disable}`、CLI `self-loop plugin list|info|enable|disable`。
**调用的 service/模块**：
- `task_center.config.load_config`（读取 `self-loop.toml`，合并 `<data_dir>/plugins-state.json` 的 `configs` 与 `plugins` 状态覆盖）；
- `task_center.api.app.create_app` → `PluginRuntime(config, app=app)` → `load_all()`；
- `task_center.plugins.PluginRegistry.discover/recompute`、`is_plugin_enabled`、`set_plugin_enabled`；
- `task_center.plugin_runtime.PluginRuntime._load_record / enable_plugin / disable_plugin / unload_all / apply_migrations`；
- `task_center.jobs`、`task_center.review_sections`、`task_center.tool_registry`、`task_center.prompt_registry`、`task_center.services.events`。

**写哪些表/文件**：
- 启动迁移登记：`plugin_migrations(plugin_id, version, applied_at, note)`（`apply_migrations` 幂等写入；`create_all` 自动建表，不提升 `schema_version`）；
- 启停/配置持久化：`<data_dir>/plugins-state.json`（`{"plugins": {"<id>": true|false}, "configs": {"<id>": {...}}}`；旧格式 `{"plugins": {...}}` 或裸 `{id: bool}` 兼容读取，原子替换写入；**不重写 `self-loop.toml`**）；
- 其它初始化：DB 打开、执行器/调度器启动、设置中心账号/模型写入 `users`/`api_tokens`/`sessions`（账号 Tab）与 `<data_dir>/ai-config.json`（模型 Tab）。

**涉及插件**：全部发现到的插件（项目根 `plugins/<id>/plugin.toml`、`plugins/*.toml`、entry points `task_center.plugins`）；内置 `automation`/`review`/`capture`/`assistant` 与个人/集成 `garmin`/`health-review`/`visuals`/`weekly-visuals`/`radar`/`link-proxy`/`reader`，示例/模板 `example`/`template`。清单可选声明 `provides`/`consumes`/`conflicts_with`：发现后注册表据 `provides` 计算 artifact owner 表并诊断重复提供冲突，`conflicts_with` 声明让位（`health-review` 在 `garmin` 启用时 `disabled` + `conflict_with:garmin`，不加载/不注册）；关系图见 `self-loop plugin info <id> --graph` 与 `/settings/plugins/{id}`（[ADR-008](adr/ADR-008-plugin-ownership-and-dependencies.md)）。

**默认禁用策略（现状）**：
- 所有内置插件清单均为 `enabled = false`，**首次安装默认全部禁用**，需管理员显式启用（`self-loop plugin enable <id>` 写 `plugins-state.json`，或在 `/settings/plugins` 热启用；CLI `plugin list` 输出 `default_disabled_policy: true`）。
- 启用判定优先级（`plugins.is_plugin_enabled`）：`plugins-state.json` 的 `state_overrides`（最高） > `[plugins.<id>].enabled` > `[plugins] disabled` 黑名单 > `[plugins] enabled` 白名单 > 清单 `enabled` 默认值。
- 热启停（设置页 `/settings/plugins`，仅 admin + CSRF）：`POST /settings/plugins/{id}/enable` → `runtime.enable_plugin` 持久化并热加载（含启用的依赖方、刷新周卡片/首页）；`POST /settings/plugins/{id}/disable` → `runtime.disable_plugin` 先卸载已加载的依赖方再卸载自身，返回受影响 id 列表；失败隔离（加载失败置 `error` 并记录 `error`，可重试；不拖垮核心）。
- CLI `self-loop plugin enable|disable` 写同一状态文件，对新进程/下次创建 app 生效；运行中的服务用设置页热启停（或重启）。

**失败降级**：
- 清单非法/TOML 语法错误/模块导入失败/`register` 抛错/依赖缺失、被禁用、版本不满足或成环：记录到 `runtime.errors()`，该插件置 `error` 并被禁用，其它插件与核心照常启动；
- `apply_migrations` 单插件失败：记录错误、回滚该插件贡献并置 `error`，保留旧数据；
- 重复贡献（JobHandler/CLI/ReviewSectionProvider/UI slot/AITool/Prompt 冲突）：记录贡献错误并跳过，不抛异常拖垮插件；
- 启动期间发现但被禁用/失败插件声明的 `job_handlers`（如 `automation.argv`）会移除内核兼容 fallback handler（`_suppress_disabled_defaults`）；
- 事件订阅回调异常：捕获记录到 `EventBus.errors()`，继续通知其余订阅者。

**时序图：插件加载/卸载**

```mermaid
sequenceDiagram
    participant Caller as 进程/测试
    participant App as create_app(app.py)
    participant RT as PluginRuntime
    participant Reg as PluginRegistry
    participant Plugin as plugins/<id>/plugin.py
    participant Bus as EventBus
    participant DB as Database(plugin_migrations)

    Caller->>App: create_app(config)
    App->>RT: PluginRuntime(config, app=app)
    RT->>RT: 合并 plugins-state.json 的 state/configs
    App->>RT: load_all()
    RT->>Reg: discover()（plugins/ 目录 + entry points）
    Reg-->>RT: 校验清单/依赖排序/启用状态（失败隔离）
    loop 每个 status=enabled 的插件（依赖优先）
        RT->>RT: declare_migration(manifest.version, "manifest version")
        RT->>Plugin: 导入入口并实例化
        RT->>Plugin: register(ctx)
        Plugin->>RT: register_job_handler / review_section_provider / api_router / cli / ui_slot / ai_tool / prompt / subscribe_event / migration
        RT->>Bus: emit plugin.loaded {plugin_id, version}
    end
    App->>App: 安装内核 fallback dashboard（无插件拥有 GET / 时）+ week card 装配

    Caller->>App: lifespan 进入
    App->>DB: Database.open(config)
    App->>RT: database = db
    RT->>DB: apply_migrations(db)（幂等 insert plugin_migrations）
    App->>App: SchedulerManager.start()（若 scheduler.enabled）
    App-->>Caller: yield（服务就绪；/health 等可用）

    Note over App,Plugin: 运行中管理员热启停（/settings/plugins/{id}/enable|disable）
    App->>RT: enable_plugin/disable_plugin
    RT->>Plugin: register(ctx) / unload()/shutdown()
    RT->>RT: 撤销/重建 API 路由、CLI、UI slot、JobHandler、review provider、AI 工具/prompt、事件订阅
    RT->>Bus: emit plugin.loaded / plugin.unloaded

    Caller->>App: 关闭（lifespan finally）
    App->>RT: unload_all()
    RT->>Plugin: unload()/shutdown()（逐个）
    RT->>Bus: emit plugin.unloaded
    App->>App: scheduler.stop() → executor.stop() → database.close()
```

---

## 2. 周期生成与上卷

**触发者**：用户访问周期中心/时间线/复盘页/补课页、管理员在 `/settings/periods` 新建/删除多年块或设置边界归属；CLI `review prepare|save|skip`、`review status`；AI 调用准备/上卷；适配旧数据。
**入口**：
- 页面（`review` 插件，默认需启用）：周期中心顶部三页签 **周计划 `/planner` / 复盘 `/periods/review` / 总结 `/periods/summaries`**；`/periods`（本周期首页，保留卡片/快速捕获等）；`/periods/{kind}/{key}` 为复盘工作台（两栏：左侧 300px 紧凑材料栏，顶部「需要补充的重点」缺口框、分类 chips、按标签折叠的卡片分组、未关联材料组，点击卡片/材料原生 `<dialog>` 展开详情与关联调整；右侧主列为多轮讨论 + 当前草稿「卡片/内容」视图，草稿标题行含「保存为静态总结」按钮并打开候选勾选确认弹窗，无 JS 用 `?save=1` 打开同一弹窗；已有静态总结时只读并链接到总结页；跨月周保留紧凑归属月份切换与恢复默认；旧六段进行中过程读取时兼容迁移为四段+「其他」并补材料汇总首条消息）；总结页 `/periods/summaries` 顶部为按类型分组的单下拉（周/月/季/年/多年块，显示派生日期范围与总结状态，选中即切换、无可见「切换」按钮；无 JS 时 `<noscript>` 提交回退；URL 兼容 `?kind=&key=` 并规范化为 hash `#kind=...&key=...`），局部端点 `GET /periods/summaries/panel` 同页替换总结面板（`_period_summary_panel.html`），刷新/前进后退按 hash/query 恢复；总结页面包屑使用 `link_mode="summaries"` 指向 `/periods/summaries?kind=&key=` 并带 `data-summary-period-link` 同页加载，「打开复盘」仍指向 `/periods/{kind}/{key}`；静态总结下方提供「编辑总结」按钮 + 原生 `<dialog>` 弹窗（Markdown textarea + 修改说明）与修改历史，动态替换后重新初始化弹窗；旧 `/periods/calendar`（时间线/周期列表）与 `/periods/catchup`（补课）地址仍可达且归属「复盘」页签；`/settings/periods`（多年块/边界归属/复盘节奏/复盘理念，admin only）；旧 `/planner*` `/summaries*`；
- 复盘工作台 POST（`review` 插件，全部 owner/只读/CSRF 规则）：`/periods/{kind}/{key}/review/start|messages|supplements|summary/regenerate|draft|gaps/{index}|save`、`/periods/week/{key}/boundary|boundary/reset`（跨月周归属月份切换/恢复默认）；总结页提交 `POST /periods/{kind}/{key}/summary/edit`（成功后重定向回总结页并提示，旧版本记入修改历史）；`/periods/{kind}/{key}/prepare`；
- JSON API（内核 `period_routes.py`，前缀 `/api/v1`）：`POST /periods`、`GET /periods`、`GET /periods/{period_id}`、`POST /periods/{period_id}/close`、`PUT|POST /boundary-decisions`、`GET /boundary-decisions`、`DELETE /boundary-decisions/{decision_id}`、`POST /boundary-decisions/reset`、`GET /rollups/{period_id}`、`POST /rollups/{period_id}/regenerate`、`POST /periods/adapt-legacy`；#29 新增 `GET /periods/{period_id}/materials`、`POST /periods/{period_id}/review/start|messages|supplements|summary/regenerate|draft/append|gaps/{index}|save`、`GET /reviews/{id}/revisions`、`GET|POST|PUT /settings/review-philosophy`、`POST /settings/review-philosophy/reset`；
- CLI：`self-loop review prepare|status|save|skip|regenerate-summary`（`review` 插件；`regenerate-summary --week 2026-W52 [--dry-run]` 仅重新生成材料汇总）。

**调用的 service**：
- `services/review_cadence.ensure_period_chain(db, kind, key)`：按 `multi_year → year → quarter → month → week` 链幂等补全父周期，逐个调用 `services/periods.ensure_period`；
- `services/periods.ensure_period`（周/月/季/年/多年块 key 解析、默认父子关系；`year` 完整落在某个 `multi_year` 块内时挂到该块；创建/删除/边界决定后递归重算子上卷范围）、`container_bounds`（自然日历容器边界，仅内部枚举/定位）、`list_periods`（日期过滤按容器语义，返回派生范围）、`get_period_by_key`、`set_period_status/close_period/archive_period`、`delete_multi_year_period`（有复盘/关联数据时拒绝并提示）、`period_breadcrumb`；
- `services/periods.set_boundary_decision / get_boundary_decision / list_boundary_decisions / delete_boundary_decision / delete_boundary_decision_by_id`（`history` 追加保留旧决定，删除即回到默认）；
- `services/rollup.rollup_plan(db, parent_period_id)`：枚举子周期槽位并按 `BoundaryDecision`/默认归属唯一归属（不做 50/50 拆分）；计算覆盖率、缺口、`incomplete`（多年块边界年份）与 `stale`（父复盘记录的子复盘 `updated_at/status` 与当前不一致）；
- `services/rollup.generate_rollup_draft / regenerate_rollup`（P3A 规则拼接，`source="rollup_rules"`）与 `services/ai_workflows.generate_rollup_draft`（AI 草稿 + 规则回退，见 §5）；
- `services/period_migration.migrate_legacy_summaries` / `adapt_legacy` 与脚本 `scripts/migrate_legacy_summaries.py`（读旧 `planner_*` → 写 `periods` + 静态总结 `reviews` + 可选 `plan_items`，不创建草稿/过程/状态；幂等；`apply=False` 为 dry-run；`--apply` 前备份）。

**写哪些表**：`periods`（周期容器与父子关系）、`reviews`（静态总结，存在即已确认，`markdown` 唯一权威内容，`ai_meta` 存 legacy/rollup 元数据）、`review_processes`（动态对话/未确认草稿/补充材料/缺口/候选/跳过标记）、`review_summary_revisions`（显式编辑总结的历史版本）、`boundary_decisions`；保存总结时创建下一周期 `planner_entries`（`source` 记录 summary id/kind/key、候选 key/kind、章节与文本，用于幂等去重与可编辑）；迁移旧数据还会写 `plan_items`/`reviews`（旧表只读不改）。

**涉及插件**：`review`（`/periods*`、`/periods/calendar`、`/periods/catchup`、`/settings/periods` 与 `review`/`metrics`/`verify-week` CLI）；领域服务在 kernel `task_center.services.{periods,reviews,rollup,review_cadence,planner*}`；`ai_workflows` 经内核 AI Gateway（`assistant` 页面只读展示）。

**关键规则与失败降级**：
- #29/#33 复盘对话与材料：材料由插件注册的 `material_sources` 数据源按周期时间范围提供（`MaterialSpec` 含 description/tags/stage；周计划卡片、文件、周期上下文/意图、对话补充、周指标由 review 插件注册，捕获/运行/链接/Garmin 健康与运动分别由 capture/automation/link-proxy/garmin 插件注册）；阶段分「我的输出」（含协作产出子类）与「外部输入」；周材料以周计划卡片为核心自动关联（`linked_by=explicit/auto/manual`，显式来源如 Garmin 回写日期/GitHub issue 编号优先，数值 token 不参与关键词匹配，同日期仅弱信号；用户可经 `/periods/{kind}/{key}/review/material-links` 调整/解除），未关联材料单列，按标签/内容分组并以 `<dialog>` 弹窗展开；首条 AI 消息为材料汇总（AI 可用时完全由 AI 按 `review.chat` v2 约束生成，4–5 要点/约 200–400 字/不抄标题/无来源 ID 或 URL/不提问，规则极简 fallback 仅在 AI 不可用；结构化输入 `material_digest.v1` 含 cards/unlinked/data_points/context/coverage，摘要截断 160 字）；材料项带 `content_hash/snapshot_revision` 等 marker，材料变化在 `review_processes.state.material_revisions` 追加 revision 与 diff（复用未变 revision），旧汇总/缺口/草稿输出标记 `is_stale` 并保留历史；工作台「重新汇总材料」/`POST /periods/{kind}/{key}/review/summary/regenerate`/API `POST /periods/{period_id}/review/summary/regenerate` 仅替换 `material_summary` 消息并归档旧汇总，普通对话与草稿不变；月/季/年/多年默认只读直接子周期已保存总结 Markdown（未确认/缺期列缺口），需要时用 `include_raw`/`?raw=1` 核对原始材料；
- 动态过程 + 静态总结（ADR-009）：材料继续实时动态查询；过程状态存 `review_processes.state`（消息/工作稿/理念快照/补充材料/缺口/候选/已建卡映射），每轮对话只更新过程；打开复盘页 GET 只读，不自动创建过程或调用 AI，显式开始复盘；工作台无总结时显示未确认草稿，已有静态总结时只读展示并链接到总结页，不再进入复盘过程；总结页提供「编辑总结」按钮 + 弹窗显式编辑 Markdown（旧版本写入 `review_summary_revisions`，修改历史在总结页展示）；保存总结为单步动作，把过程工作稿写入 `reviews.markdown` 静态总结（无 draft/confirmed 状态），可同时幂等创建下一步候选卡片；正式总结页只展示静态总结；总结页交互遵循 [ui-interaction-guidelines.md](ui-interaction-guidelines.md)；
- #29 下一步候选：结束复盘从草稿 `next_steps` 与草稿「下一步」章节、以及标记「下周期加强」的缺口生成候选；确认只创建 `selected_keys` 中勾选项为下一周期 `PlannerEntry`（默认 work 标签、可再改日期/标签/内容），来源写入 `source`；重复确认/提交幂等（按 `candidate_key` 查回已建卡，不重复创建）；`下周期加强` 项保留在草稿 strengthen 与候选中；
- #38 材料汇总与版本（详见 [review-material-digest.md](review-material-digest.md)）：AI 可用时首条材料汇总完全 AI 生成（不拼接规则文本）；规则 fallback 只保留分类数量与一句概览、不列卡片标题、不提问；问题归 gaps。`material_digest.v1` 为 AI 输入与调试数据。材料/输出带 revision/stale 标记（`kind/generated_by/model/prompt/created_at/based_on_revision/is_stale`），材料变化后旧输出过期不静默覆盖；重新汇总只替换材料汇总消息，历史保留。部署后 W52 用 `self-loop review regenerate-summary --week 2026-W52 --dry-run` 预检后再执行（或页面按钮/API）。
- #29/#33 复盘理念与结构（#34 补充：旧六段状态迁移；#37 补充：缺口规则收敛）：默认四段 `目标回顾 / 进展与成果 / 反思与收获 / 下周期重点`，系统保留兜底段 `其他`（草稿可见、为空时保存的总结隐藏）；存 `<data_dir>/plugins-state.json` 的 `review_philosophy` 键；设置→周期可增删/改名/排序/恢复默认四方面（原生 JS，CSP 无内联脚本）；保存只影响下一次新开始复盘（开始时快照进 `review_processes.state.philosophy`），当前进行中复盘不变、不插消息、不重写草稿；单一草稿层次，不拆讨论提纲/总结模板；AI 从行为与数据直接生成变化观察写入「反思与收获」，不编造感受；首条 AI 消息为材料汇总；本周期意图取上周期 `ai_meta.next_period_focus`，缺失时与下一周期重点合并为一条简短 intent 缺口（最多 3 条/硬上限 5 条，结构化 `kind/question/reason/priority/sources/resolution`）；过去计划卡片默认可信，不追问完成度、stderr 行数、自身改变/反思，外部源缺失仅作 coverage 覆盖提示；缺口「现在补充」聚焦对话输入框并预填问题，「下周期加强」仍进入候选项；旧 W52 噪音缺口读取时归一化/丢弃并按需重生成，已处理项归档到 `state.gap_cleanup`，消息与草稿历史不丢，首次写入持久化 `state.gaps_normalized`；来源 ID/依据行不在页面/草稿/总结 Markdown 展示，`sections[].sources` 与 `reviews.ai_meta.provenance` 单独保存；管理员设置也受空间写权限/CSRF 约束；
- 周期 kind：`week`（ISO 周 `2026-W51`）、`month`（`2026-12`）、`quarter`（`2026-Q4`）、`year`（`2026`）、`multi_year`（`2026-2030`，长度 3/4/5，默认 5，锚点可非 1 月 1 日，结束 = 锚点 + n 年 - 1 天）；
- 默认归属：`week→month` 多数日期所在月（旧版本规则；`prev`/`next` 可覆盖；如 2026-W49 默认归 2026-12）；`month→quarter` 起始月所在季；`quarter→year` 起始年；`multi_year` 只汇总**完整包含**的年份，边界年份进入 `incomplete`（不静默计入/丢弃）；
- 跨月周显式切换：周周期页显示两个月份选项（标注天数与默认项），保存写 `BoundaryDecision` 并同步 `periods.parent_kind/parent_key/parent_id` 派生字段与父周期（旧父/新父及祖先链）的起止范围；恢复默认删除决定并重算；面包屑、日历父周期列、上卷目标与月度材料/覆盖率统一使用有效归属；
- 上卷范围：`week` 起止为 ISO 周一~周日；`month/quarter/year/multi_year` 的 `start_date/end_date` 是已有归属直接子周期的 `min(start) ~ max(end)`（递归；无子周期为空，页面显示“暂无上卷子周期”）；自然日历边界不落库到父周期，仅用于枚举槽位/按日期定位容器/多年块完整包含判断；`rollup` 槽位使用容器边界、输出子周期实际派生范围；
- 覆盖率（ADR-009）：分母 = 归属到父周期且**已存在**的子周期数；分子 = 其中**已有静态总结**的数量；已跳过（`review_processes.skipped_at`）计入分母不计入分子；缺失槽位为 `gaps`（`missing_period`/`missing_review`/`skipped`）；
- 只汇总已有静态总结的子周期；父周期 AI/规则上卷草稿写入父周期 `review_processes`，父周期已有静态总结时不自动改写（返回 `reason=summary_exists`，标记可能过期）；
- 输入非法/越权：`ValidationError`/`NotFoundError`/`ForbiddenError`（页面渲染错误页或 303 回带错误信息；API 返回对应 4xx）；
- `review` 插件被禁用/加载失败：`/periods*`、`/settings/periods` 路由撤销（404）、导航/设置 Tab/CLI 消失，周期领域服务与内核 API 仍在，核心启动不受影响；重新启用恢复。

---

## 3. 捕获 → 证据 → 周复盘（含 plan_items 与周总结）

**触发者**：用户在 `/periods` 快速捕获或 `/capture` 收件箱录入/编辑/归档/关联周期/转证据；在复盘页添加证据、填写四栏并确认/跳过；在补课页批量预备/确认/跳过；在旧 `/planner*` 维护计划项/周计划，在旧 `/summaries` 生成周总结；CLI `review ...`；AI 分类/预备/计划建议（人工采纳）。
**入口**：
- 页面：`/periods`（快速捕获表单 `POST /periods/captures`）、`/capture`（`capture` 插件：创建/编辑/归档/关联周期/转证据/AI 分类建议）、`/periods/{kind}/{key}`（保存/确认/跳过/证据/计划项/AI 按钮/上卷）、`/periods/catchup`（批量预备/确认/跳过）、`/planner*` `/summaries*`（`review` 插件，旧版周计划/周总结）、`/capture/{id}/evidence`；
- JSON API（`/api/v1`）：`POST|GET /captures`、`GET /captures/inbox`、`GET|PUT|DELETE /captures/{id}`、`POST|GET /plan-items`、`GET|PUT|DELETE /plan-items/{id}`、`GET|POST /periods/{period_id}/review`、`GET|PUT /reviews/{review_id}`（PUT/PATCH 带 `markdown` 为显式编辑）、`GET /reviews/{review_id}/revisions`、`GET|POST /reviews/{review_id}/evidence`、`DELETE /evidence/{evidence_id}`、`POST /periods/{period_id}/close`；
- CLI：`self-loop review prepare|status|save|skip|regenerate-summary`（`review` 插件；`regenerate-summary --week 2026-W52 [--dry-run]` 仅重新生成材料汇总）。

**调用的 service**：
- `services/captures.create_capture / update_capture / archive_capture / link_capture / list_captures / inbox / delete_capture`（`source ∈ manual/link/text/file/run/upload/health/other`；状态 `inbox/linked/archived`）；
- `services/period_actions.create_capture_from_form / assert_write_space / resolve_target / review_items_for_capture`；
- `services/captures.create_plan_item / update_plan_item / list_plan_items / delete_plan_item`（状态 `open/done/partial/dropped`，可关联 `period_id`）；
- `services/reviews.get_review_for_period / save_summary / save_review / edit_summary_markdown / list_summary_revisions`（静态总结没有 `draft/confirmed/skipped` 状态；编辑 Markdown 前保存旧版本；`get_or_create_review` 仅作拒绝创建草稿的兼容守卫）；
- `services/reviews.add_evidence / list_evidence / delete_evidence`（角色 `input/output/change`；来源类型 `capture/artifact/run/link/upload/health/other`；保存 `text_snapshot`，capture 来源可自动快照）；
- `services/review_cadence.prepare_week_review / prepare_weeks / week_catchup_entries / skip_weeks / week_rhythm`（准备只初始化动态过程，不生成/确认总结；`skipped` 不惩罚、不断签；`GRACE_DAYS=3`）；
- `services/planner_summaries.generate_weekly_summary`（旧 `/summaries` 周总结：通过 `review_sections.collect_review_sections(ReviewContext)` 聚合插件贡献区块，再渲染为周总结内容；`strip_review_sections` 用于父总结/追加时剥离插件管理区块）；`services/planner` / `planner_metrics` 仍供旧 `/planner*`/`/summaries*` 与兼容导入使用；
- `task_center.review_sections`：`ReviewSection(id, title, content, order, source_refs, allow_ai_rewrite)`、`ReviewContext(week, start, end, config, data_dir, payload, entries, metrics)`、`collect_review_sections`（按 `order` 排序、异常隔离跳过）。

**写哪些表**：`captures`、`evidence`、`reviews`、`plan_items`、`periods`（`ensure_period`/链）；旧 `/planner` `/summaries` 写旧 `planner_entries`/`planner_summaries`/`planner_meta`（保留兼容，不迁移新表，除非显式 `POST /api/v1/periods/adapt-legacy`）。

**涉及插件**：`capture`（`/capture`、`/api/v1/plugins/capture/info`、`capture.poll`；收件箱为智能体页组第四 Tab，无独立导航项）；`review`（`/periods*`、`/planner*`、`/summaries*`、`review`/`metrics`/`verify-week` CLI、导航、设置 Tab）；`garmin`（`health` CLI + `garmin.health` `ReviewSectionProvider`，参与旧周总结「本周数据」区块）；`health-review`（`conflicts_with = ["garmin"]`，`garmin` 启用时声明式让位不注册，仅在 `garmin` 禁用或不存在的旧布局/测试中加载注册同一 provider）；`assistant`（`/ai/audit` 展示 AI 调用/反馈）。

**失败降级**：
- 捕获校验/越权/未找到返回 4xx，页面回显错误；无写权限的只读空间（如创建者查看 AI 空间）拒绝写入；
- 补课/跳过：已确认或跳过不重复改写，跳过不计惩罚；
- ReviewSectionProvider 抛异常：`collect_review_sections` 记录并跳过该 provider，周总结仍生成；无 provider 时 `## 本周数据` 仍在但无健康/跑步区块；
- `garmin` 或 `health-review` 均禁用/卸载：`/summaries` 周总结无健康/跑步行，`health` CLI 消失，核心与复盘/捕获流程正常；
- `capture` 插件禁用：`/capture` 404、收件箱 Tab 隐藏（智能体/请求/投递三 Tab 仍正常）、`capture.poll` 撤销；`POST /periods/captures`（review 插件贡献）与内核 API 仍在（领域服务在 core）；
- `review` 插件禁用：周期/复盘页面与 CLI 消失，但内核 `reviews`/`captures`/`plan_items` API 仍在。

**时序图：周总结聚合（旧 `/summaries` + 插件区块）**

```mermaid
sequenceDiagram
    participant U as 用户/页面
    participant RV as review 插件(/summaries)
    participant PS as services.planner_summaries
    participant RS as kernel review_sections
    participant GM as garmin/health-review provider
    participant DB as SQLite
    participant AI as AI Gateway(可选)

    U->>RV: GET /summaries 或 POST /summaries/generate-week
    RV->>PS: ensure_previous_week_summary / generate_weekly_summary(db, config, start)
    PS->>DB: list_week_entries / resolve_week_metrics（旧 planner_*）
    PS->>RS: collect_review_sections(ReviewContext{week,start,end,data_dir,entries,metrics})
    RS->>GM: await provider.section(ctx)
    GM->>DB: 读取 owner 健康数据目录 weekly/<ISO周>.json
    GM-->>RS: ReviewSection(id="garmin.health", content, order)
    alt provider 抛异常
        RS-->>PS: 记录日志并跳过该 provider（其余继续）
    end
    PS->>AI: 可选 AI 汇总（旧父总结/追加；失败则规则内容）
    PS->>DB: 写 planner_summaries（source=cards 等）
    PS-->>RV: summary dict
    RV-->>U: 渲染 /summaries/{id}

    Note over PS: 新周期模型：周复盘确认后由 rollup_plan / generate_rollup_draft 上卷到月/季/年/多年块
```

---

## 4. 请求与投递（Request → Deliverable → Delivery）

**触发者**：人类账号（向自己创建的智能体发请求、查看请求/投递、编辑/再次投递副本）；智能体通过 API token（或创建者页面操作）接单/交付/标记失败；人类之间可投递副本。
**入口**：
- 页面（内核 `api/app.py`）：`/agents`（智能体）、`/requests`（请求）、`/deliveries`（投递/副本），三页共用顶部 Tab 条（智能体/请求/投递；`capture` 插件加载后追加第四个 Tab「收件箱」→ `/capture`）；`/deliveries/copy/{copy_id}/edit`、`POST /deliveries/copy/{copy_id}/redeliver`；创建/接收/交付/失败页面表单；
- JSON API（`/api/v1`）：`POST|GET /agents`、`GET /agents/{id}`、`POST /agents/{id}/tokens`、`GET /agents/{id}/activity`、`POST|GET /requests`、`GET /requests/{id}`、`GET /me/requests`、`GET /me/requests/{id}`、`POST /me/requests/{id}/accept`、`POST /me/requests/{id}/deliver`、`POST /me/requests/{id}/fail`、`GET /me/deliverables`、`GET /me/activity`、`GET /deliverables`、`GET /deliverables/{id}`、`GET|POST /deliveries`、`GET /deliveries/{id}`、`GET /copies`、`GET|PUT /copies/{id}`；
- CLI：`self-loop agent create|list`、`self-loop request send|list|deliveries`、`self-loop token create|list|revoke`；
- 事件：`request.created`、`request.status_changed`、`request.delivered`、`delivery.created`（供插件订阅）。

**调用的 service**：
- `services/requests.create_agent/list_agents/get_agent/agent_activity/agent_overview`；
- `services/requests.create_request`（仅 `type=human` 可发起；目标必须是该人类创建的活跃智能体；附件做快照存入 `requests.attachments`；状态 `pending`；发 `request.created`）；
- `services/requests.accept_request`（`pending → running`，幂等；发 `request.status_changed`）、`fail_request`（`pending/running → failed`，`done` 不可再失败；发 `request.status_changed`）；
- `services/requests.deliver_request`（要求请求处于 `pending/running`：写一条 `Deliverable` → 调 `delivery.deliver(actor=agent, source_owner=agent, target_owner=请求者, kind="request_result", source_ref={table: deliverables, id, request_id, owner_id})` → 把请求状态置 `done` 并写 `result_ref`（mask=`copy`，指向 `delivery_copies`）→ 发 `request.delivered`）；
- `services/delivery.deliver`（`_check_target`：只能从自己的空间投递、目标活跃、不允许同空间；允许 人→自己的智能体、智能体→其创建者、人→人；写 `delivery_copies` 副本与 `deliveries` 记录，`origin` 保留来源/投递人/时间；发 `delivery.created`）、`deliver_upload`、`list_deliveries`、`list_copies`、`update_copy`（副本独立可改，不回流原件）。

**写哪些表**：`users`（智能体账号/负责人 `created_by`）、`sessions`、`api_tokens`、`requests`、`deliverables`、`delivery_copies`、`deliveries`；文件类投递按目标空间复制文件（`deliver_upload`）。

**涉及插件**：无插件贡献点；属于内核 U4 能力。插件可订阅 `request.*`/`delivery.created` 事件做扩展（如 `example` 插件示例订阅 `request.created`）；页面不依赖 `review`/`capture` 等插件。

**关键约定与失败降级**：
- 请求状态机：`pending → running → done / failed`；非法转换返回 409 `ConflictError`；已完成不能改失败；交付要求标题/内容非空、长度限制、无 NUL；
- 投递副本**独立单向**：副本归接收者，修改不回流原件，原件更新不自动同步；无写回标记；**无需接收确认**；再次投递会新增 `delivery_copies` + `deliveries` 记录；`origin` 自带来源信息；
- 可见性：人类只能看自己的空间与自己创建的智能体空间（只读）；其他人类（含 admin）不可读，越权返回 403/404；同空间投递被拒；目标非活跃被拒；AI 不能向人类/其他 AI 发起请求或写别人空间；
- 失败隔离：请求/交付失败不自动回滚已写数据；`deliver_request` 校验失败不会把请求置 `done`；页面表单错误回显错误信息；API 统一 `{"error": {"code", "message"}}`；
- 说明：当前没有后台自动执行/自动交付请求的守护逻辑，`accept`/`deliver`/`fail` 由智能体账号通过 API/页面/CLI 显式触发（自动工具循环等属于后续 issue，未实现）。

**时序图：请求 → 交付（Request → Deliverable → Delivery 副本）**

```mermaid
sequenceDiagram
    participant H as 人类账号(请求者)
    participant API as 内核 API/页面
    participant RQ as services.requests
    participant DL as services.delivery
    participant AG as 智能体账号(API token/页面)
    participant DB as SQLite
    participant Bus as EventBus

    H->>API: POST /api/v1/requests {target_agent_id, instruction, attachments}
    API->>RQ: create_request(db, config, actor=human, ...)
    RQ->>DB: INSERT requests(status=pending, attachments=快照)
    RQ->>Bus: emit request.created
    RQ-->>H: request pending

    AG->>API: POST /api/v1/me/requests/{id}/accept
    API->>RQ: accept_request(...)
    RQ->>DB: UPDATE requests status=running
    RQ->>Bus: emit request.status_changed
    AG-->>API: running

    AG->>API: POST /api/v1/me/requests/{id}/deliver {title, body, type, data}
    API->>RQ: deliver_request(db, actor=agent, ...)
    RQ->>DB: INSERT deliverables(request_id, owner_id=agent, ai_generated=true, source=ai_request)
    RQ->>DL: deliver(source_owner=agent, target_owner=human, source_ref=deliverable, kind=request_result)
    DL->>DB: INSERT delivery_copies(owner_id=human, origin, source_ref) + deliveries(记录)
    DL->>Bus: emit delivery.created
    RQ->>DB: UPDATE requests status=done, result_ref={mask:copy, copy_id, delivery_id}
    RQ->>Bus: emit request.delivered
    RQ-->>H: request done + copy（/deliveries 可读可改，不回流原件）

    opt 副本再次投递 / 人类之间投递
        H->>API: POST /api/v1/deliveries {source_type: copy|upload|deliverable, target_owner, ...}
        API->>DL: deliver / deliver_upload
        DL->>DB: 新增 delivery_copies + deliveries（多条记录）
    end

    opt 失败分支
        AG->>API: POST /api/v1/me/requests/{id}/fail
        API->>RQ: fail_request(...)
        RQ->>DB: UPDATE requests status=failed, message
        RQ->>Bus: emit request.status_changed
    end
```

---

## 5. AI Gateway 与 AI 工作流

**触发者**：用户在周期页/复盘页/收件箱页点击 AI 按钮（预备、陪练、上卷、分类、计划建议、维护扫描）；管理员在 `/settings/models` 配置模型；（周期首页在进入准备阶段时可惰性确保周草稿）；CLI `self-loop ai ...` 与 `self-loop review prepare`。
**入口**：
- AI Gateway 核心：`task_center.ai_gateway.AIGateway(config.ai, db=...)` 的 `invoke(prompt_id, variables, *, context, profile, response_schema, owner_id, actor_id, ...)`、`status()`、`list_ai_invocations`/`delete_ai_invocations`；
- 工作流 API（`/api/v1`，`ai_workflow_routes.py`）：`POST /periods/{id}/ai/prepare`、`POST /reviews/{ref}/ai/prepare`、`POST /periods/{id}/ai/weekly-draft`、`POST /reviews/{id}/ai/coach`、`POST /reviews/{id}/ai/draft`（adopt/ignore）、`POST /periods/{id}/ai/rollup`、`POST /periods/{id}/ai/plan-suggest`、`GET /ai/suggestions`、`POST /ai/suggestions/{id}/adopt|ignore`、`POST /captures/ai/classify`、`POST /captures/{id}/ai/suggestion`、`POST /ai/maintenance/scan`、`GET|POST /ai/feedback`；以及 `GET /api/v1/ai/status|profiles|invocations`、`DELETE /api/v1/ai/invocations`；
- 页面：`/periods`、`/periods/{kind}/{key}`、`/capture` 内 AI 按钮；`/ai/audit`（`assistant` 插件，AI 状态/审计/反馈）、`/assistant`（说明页）、`/settings/models`（admin，模型/预算/限流，保存 `<data_dir>/ai-config.json` 热生效）；
- CLI：`self-loop ai status|prompts|tools|invocations|purge`、`self-loop review prepare`；`self-loop doctor` 汇总 AI 状态。

**调用的 service**：
- `services/ai_workflows.prepare_review_draft` / `prepare_weekly_review` / `ensure_weekly_draft`（`review.draft`；AI 草稿只写入 `review_processes.state`，不写静态总结；AI 不可用/关闭/失败回退规则草稿 `fallback=true`；人工 `adopt/ignore` 只更新过程工作稿）；
- `services/ai_workflows.coach`（`review.coach`；对话存 `review.ai_meta.coach_messages`，**从不写 `output_text`**；不可用返回结构化 `disabled/unavailable`，不阻塞人工复盘）；
- `services/ai_workflows.generate_rollup_draft`（`rollup.draft`；只汇总已确认子复盘，覆盖率/缺口/来源写入 `ai_meta.rollup`；父复盘已确认不自动覆盖（需 `force`）；不可用回退规则草稿）与 `services/rollup.generate_rollup_draft`（纯规则 `rollup_rules`）；
- `services/ai_workflows.classify_captures` / `decide_capture_suggestion`（`capture.classify`；只写建议到 `capture.meta.ai_suggestions`/`ai_suggestions`，不自动归档/删除/合并；人工 accept/ignore）；
- `services/ai_workflows.suggest_plan` / `list_suggestions` / `adopt_plan_suggestions` / `ignore_suggestion`（`plan.suggest`；建议存 `ai_suggestions(kind=plan)`，只有显式人工 `adopt` 才调用 `captures.create_plan_item` 创建 `PlanItem`）；
- `services/ai_workflows.maintenance_scan`（`maintenance.scan`；只读规则 + 可选 AI 摘要，结果存 `ai_suggestions(kind=maintenance)`，不改删业务数据：缺复盘/草稿未确认/陈旧捕获/重复链接/陈旧上卷等）；
- `services/ai_workflows.record_feedback` / `list_feedback`（`ai_feedback`，`useful/not_useful`，关联 invocation/目标）；
- `ai_gateway` + `ai_provider`（`openai` OpenAI-compatible / `mock`）+ `prompt_registry`（6 个内置版本化提示词：`review.draft`、`review.coach`、`rollup.draft`、`capture.classify`、`plan.suggest`、`maintenance.scan`；插件可 `register_prompt`）+ `tool_registry`（JSON schema/读写权限/写确认/审计；内置只读 `list_periods`、`get_review`、`get_captures`；插件可 `register_ai_tool`）+ `context_builder`（最小必要、来源引用、信任分级 `facts/user_text/ai_generated/untrusted`、untrusted 清洗、密钥脱敏、显式截断）。

**写哪些表**：`ai_invocations`（每次调用审计：prompt/version、profile/provider/model、status/error_kind、tokens/cost、latency、source_refs、actor_id；**不存原始 prompt/response 文本**）、`ai_suggestions`（计划/维护/捕获建议，`kind/status/items/ai_meta`）、`ai_feedback`；工作流写 `review_processes.state`（AI 草稿/coach/rollup 草稿，不写静态总结）、`captures.meta`（捕获分类建议）、`plan_items`（仅人工采纳计划建议时）；配置写 `<data_dir>/ai-config.json`（不含密钥）。

**涉及插件**：`assistant`（`/assistant`、`/ai/audit`、`/ai/feedback`、info API、导航；不直接调用真实 AI）；`review`/`capture` 提供 AI 按钮页面与相关路由；插件可通过 `ctx.register_ai_tool` / `ctx.register_prompt` 贡献 AI 能力（禁用/卸载撤销，冲突隔离）；AI Gateway 本身是内核能力，不依赖任何插件启用。

**降级规则（现状）**：
- 默认开启（`[ai].enabled` 默认 `true`），但**未配置 `model` 或缺少对应 key 时不外发**：状态 `unconfigured`/`missing_key`，调用返回 `status=unavailable`；
- 应急关闭：`[ai].enabled=false` 或 `TASK_CENTER_AI_ENABLED=false` → `status=disabled`（仍记审计、不产生费用）；
- 预算（`budget_usd`，按 owner 累计，0=不限）超限 `error_kind=budget_exceeded`；限流（`rate_limit_per_minute`）超限 `error_kind=rate_limited`；超时/网络/解析/结构化校验失败均结构化返回，可回退；
- 工作流降级：周复盘预备与上卷草稿回退规则草稿（`fallback=true`）；陪练/分类/计划建议/维护扫描返回结构化 `disabled/unavailable`（计划建议/维护扫描仍有规则建议写入 `ai_suggestions`）；人工流程（编辑/确认/跳过/补课/计划项/手动分类）始终可用；
- 人写字段保护：所有 AI 输出带 `ai_generated` 元数据；AI 只写独立 `ai_meta` 或建议表，人工显式采纳才写人写字段；
- 配置优先级：环境变量（应急开关/覆盖）> `<data_dir>/ai-config.json`（设置页模型 Tab 保存并热生效）> `self-loop.toml [ai]`/`[ai.profiles.*]` > 默认值；密钥只从环境变量读取（`api_key_env` 只存变量名，不落盘/不回显）。

---

## 6. 定时 / Job（Scheduler + JobHandler）

**触发者**：`self-loop serve` 运行中的进程内调度器（`scheduler.enabled=true`，默认 tick 5 秒、`batch_size=50`、`missed_grace_seconds=60`）；`automation` 插件负责脚本/任务/运行入口（统一页面 `/automation`），Task 定时写入 `task_schedules`。
**入口**：
- 页面/API（`automation` 插件）：`/`（仪表盘）、`/automation`（页内脚本/任务/运行三 Tab）及兼容旧路由 `/scripts*`、`/tasks*`、`/runs*`；`/api/v1/scripts*`、`/api/v1/tasks*`、`/api/v1/runs*`、`POST /api/v1/commands/parse`；
- 调度器内部：`SchedulerManager`（`src/task_center/scheduler/manager.py`）定时 tick；`task_center.jobs.JobHandlerRegistry`；`schedules.claim_due/advance_missed/record_success/record_error/disable_with_error/record_scheduled_success`；
- 插件贡献：`ctx.register_job_handler(handler_id, handler)`（内置 `automation.argv` 由 `automation` 插件注册；`capture.poll` 由 `capture` 插件注册，当前为占位返回 `skipped`）。

**调用的 service**：
- `services.schedules.list_due / claim_due`（并发安全领取到期调度）；`handler_id_for_schedule(schedule)` 取 handler id（schedule 可选 `handler_id` 属性，缺省 `automation.argv`）；
- `AutomationArgvJobHandler`（`services/automation_jobs.py`）：若任务已有排队/运行中的 Run 则返回 `skipped`（`active_run`）；否则调用 `runs.create_run(..., requested_from="schedule", confirm_dangerous=ctx.allow_dangerous)` 创建 Run；执行器/调度器按现有运行生命周期执行；
- `JobResult(status ∈ success/skipped/error, outcome, run_id, message, disable_schedule)`；
- `schedules.record_scheduled_success`（成功策略：任务成功后暂停到次月第一次触发，`success_policy=keep` 保持）；
- 失败隔离路径：未知 handler / cron 计算失败 / 任务或脚本不存在或已归档 → `disable_with_error` 停用调度；`QueueFullError` → `record_error`（保留调度）；`ConflictError/ValidationError` → `disable_with_error`；`skipped` → 记 `last_error` 不计数成功；`error` → 按 `disable_schedule` 停用或仅记录；handler 抛任意异常由 tick 捕获，记录「调度内部错误，本次运行未创建」，不拖垮其它调度。

**写哪些表**：`task_schedules`（`next_run_at`/`last_fire_at`/`last_error`/`enabled`/`success_policy`）、`runs`（由 `automation.argv` 创建，`requested_from="schedule"`）、`scripts`/`tasks`（只读校验）、`logs`（运行日志文件，非 DB）；`plugin_migrations`/`plugins-state.json` 不参与调度 tick。

**错过宽限**：tick 计算 `late_seconds = now - next_run_at`；超过 `missed_grace_seconds` 时调用 `advance_missed` 把 `next_run_at` 推进到下一次并在 `last_error` 记录「错过计划时间…本次未运行」，**不补跑**（`result.skipped += 1`）；同任务运行中跳过（`automation.argv` 返回 `skipped`）。

**涉及插件**：`automation`（注册 `automation.argv`、页面/API/导航；禁用/卸载时其声明的 job handler 被内核移除，调度器遇到引用它的 schedule 会因未知 handler 停用并记录，不崩溃）；`capture`（注册 `capture.poll` 占位 handler；禁用/卸载后撤销；当前内核不会自动为 `capture.poll` 创建定时任务，尚无内置来源轮询实现）；插件自定义 handler 只需 `ctx.register_job_handler` 并在 `task_schedules` 中有对应触发（当前无 `handler_id` 列，schedule 对象可暴露 `handler_id` 属性；数据库 schema 未改）。

**失败降级**：调度器 tick 内逐条隔离；单条异常/禁用不改写其它调度；`scheduler.enabled=false` 时调度器不启动（手动运行/页面仍可用，`automation` 插件提供）；`automation` 插件禁用时核心启动、登录、其它插件正常，`/automation`、`/scripts*` `/tasks*` `/runs*` 404、导航消失。

---

## 7. 「场景 → 该用什么贡献点」决策表（给插件开发者）

| 你想做的事 / 场景 | 首选贡献点 | 注册 API | 参考实现与测试 |
| --- | --- | --- | --- |
| 给周期/复盘加页面或 JSON API | `APIRoute` / `APIRouter` | `ctx.register_api_router(router, prefix=...)` 或 `ctx.register_api_route(path, endpoint, methods=...)` | `plugins/review/plugin.py`、`plugins/capture/plugin.py`；`tests/unit/test_plugin_runtime.py`、`tests/api/test_settings_plugins.py` |
| 增加侧边栏入口 | `UISlot("nav")` | `ctx.register_ui_slot("nav", {"title": "...", "href": "..."})` | `plugins/automation/plugin.py`、`plugins/visuals/plugin.py`；`tests/api/test_navigation.py`、`tests/api/test_visuals_generic_pages.py` |
| 给文件中心单个文件增加操作入口（如「阅读」） | 通用 `artifact_opener` SPI | `ctx.register_artifact_opener({"title": "阅读", "suffixes": [".pdf", ".md"], "url_builder": lambda artifact: "/reader?path=..."})`（`plugin_id` 运行时注入；禁用/卸载撤销；路由复用 `services.artifacts.readable_roots`/`read_artifact_bytes` 访问范围检查） | `plugins/reader/plugin.py`；`tests/unit/test_artifact_openers.py`、`tests/api/test_reader_plugin.py` |
| 增加管理员设置 Tab（多年块/边界/自定义设置） | `UISlot("settings_section")` + 自己的 admin 路由 | `ctx.register_ui_slot("settings_section", {"title": "周期", "href": "/settings/periods", "widget": "tab"})` | `plugins/review/plugin.py` + `plugins/review/settings_pages.py`；`tests/api/test_settings_pages.py` |
| 给旧周总结「本周数据」等区块加一行/多行内容 | `ReviewSectionProvider` | `ctx.register_review_section_provider(provider)`（实现 `async def section(ctx) -> ReviewSection \| list[...] \| None`） | `plugins/garmin/plugin.py`、`plugins/health-review/plugin.py`；`tests/unit/test_review_sections.py`、`tests/unit/test_personal_plugins.py` |
| 定时执行自己的逻辑（轮询/抓取/提醒） | `JobHandler` | `ctx.register_job_handler("my.handler", handler)`（`async def run(ctx) -> JobResult`） | `plugins/automation/plugin.py`、`plugins/capture/plugin.py`；`tests/unit/test_job_handlers.py`、`tests/unit/test_review_plugins.py` |
| 增加 `self-loop` 子命令或子命令组 | `CLICommand` | `ctx.register_cli_command("my-cli", callback_or_typer, help="...")` | `plugins/garmin/plugin.py`、`plugins/radar/plugin.py`、`plugins/review/plugin.py`；`tests/unit/test_plugin_runtime.py`、`tests/unit/test_personal_plugins.py` |
| 让 AI 可调用自己的只读/写工具 | `AITool` | `ctx.register_ai_tool(ToolDefinition(...) 或 dict)`（写工具需 `requires_confirmation`/权限） | `tests/api/test_ai_api.py`（插件贡献工具/prompt 与冲突隔离）；内置见 `src/task_center/tool_registry.py` |
| 增加版本化提示词模板 | `PromptProvider` | `ctx.register_prompt(PromptTemplate(...) 或 dict)` | `tests/api/test_ai_api.py`；`src/task_center/prompt_registry.py` |
| 对请求/投递/插件生命周期做联动 | 事件订阅 | `ctx.subscribe_event("request.created", cb)`（可订阅 `plugin.loaded`/`plugin.unloaded`/`request.status_changed`/`request.delivered`/`delivery.created`；卸载自动取消） | `plugins/example/plugin.py`；`tests/unit/test_plugin_runtime.py`（事件隔离/取消/requests 事件） |
| 声明插件配置并在设置中心「配置」Tab 可编辑 | `config_schema` + `ctx.config` | `[plugin.config_schema.<key>]` + 在 `register` 读取 `ctx.config`（`register_migration(version, note)` 登记插件迁移） | `plugins/garmin/plugin.toml`、`plugins/example/plugin.toml`；`tests/api/test_settings_config.py`、`tests/unit/test_plugin_runtime.py`（迁移幂等） |
| 声明依赖另一个插件 | 无新贡献点，用清单 `requires` | `requires = ["other-plugin>=0.1.0"]`（缺失/禁用/版本不满足/环则拒绝加载；禁用被依赖插件会连带卸载依赖方） | `tests/unit/test_plugins.py`、`tests/api/test_settings_plugins.py`（依赖卸载） |

> 尚无贡献点：`CaptureSource` 目前只有 `plugins/capture/plugin.py` 内的占位 dataclass，并未接入运行时注册；Web 插件安装、沙箱均未实现。
>
> 文件中心（内核能力，非插件）：侧边栏单一「文件中心」入口（`/artifacts` 文件 Tab + `/uploads` 上传 Tab），上传支持 `.md/.markdown/.txt/.docx/.xlsx/.pptx/.pdf/.csv/.json/.html/.htm/.xml`，只读根与上传目录按 owner 解析（`services.artifacts.readable_roots`）。内核只提供通用 `artifact_opener` 贡献点；PDF/Markdown/HTML 的阅读入口由可选 `reader` 插件贡献（默认禁用、无 `nav`；`/reader?path=...` 页面左侧文档、右侧笔记/问答；PDF 用本地打包 PDF.js 4.10.38（Apache-2.0，`plugins/reader/static/pdfjs`），Markdown 安全渲染，HTML 清洗后禁脚本 `sandbox=""` iframe；笔记/会话按 owner 与文档内容哈希版本隔离，旧版本笔记保留提示；问答经 `AIGateway`，仅带选区/当前页/章节并附出处，AI 未配置/关闭时明确提示不崩溃；插件自管表 `reader_*` 首次使用时幂等建表，`register_migration` 只登记版本；禁用/卸载后入口与 `/reader*` 撤销，上传文件与已有笔记保留）。

---

## 8. 流程术语 ↔ 代码符号对照表

| 流程术语 | 领域对象 / 表名 | 主要 service 函数（模块） | 主要 URL / CLI |
| --- | --- | --- | --- |
| 周期 Period | `Period`（表 `periods`：`kind` ∈ `week/month/quarter/year/multi_year`，`key`，`start_date/end_date`，`parent_kind/parent_key/parent_id`，`status` ∈ `open/closed/archived`，`config`） | `periods.ensure_period`、`review_cadence.ensure_period_chain`、`periods.list_periods/get_period_by_key/set_period_status/close_period/archive_period/delete_multi_year_period/period_breadcrumb`、`period_home.build_home_context/resolve_period_view`、`period_migration.adapt_legacy` | 页面：`/periods`、`/periods/calendar`、`/periods/catchup`、`/periods/{kind}/{key}`、`/settings/periods`；API：`/api/v1/periods*`、`POST /api/v1/periods/{id}/close`、`POST /api/v1/periods/adapt-legacy` |
| 意图 Intent | `Review.intent`（`reviews` 表旧人写字段，历史兼容） | `reviews.save_review`、`reviews.save_summary` | API `PUT /api/v1/reviews/{id}`（含 `markdown` 时走显式编辑） |
| 捕获 Capture | `Capture`（表 `captures`：`source`、`title/body/link`、`status` ∈ `inbox/linked/archived`、`meta`、`occurred_at`） | `captures.create_capture/update_capture/archive_capture/link_capture/list_captures/inbox/delete_capture`、`period_actions.create_capture_from_form` | 页面：`/capture`、`POST /periods/captures`、`/capture/{id}/edit|archive|link`；API：`/api/v1/captures*`、`GET /api/v1/captures/inbox` |
| 证据 Evidence | `Evidence`（表 `evidence`：`review_id`、`role` ∈ `input/output/change`、`source_type`、`source_ref`、`text_snapshot`、`capture_id`） | `reviews.add_evidence/list_evidence/delete_evidence`（历史兼容，不再用于冻结材料） | API：`/api/v1/reviews/{id}/evidence`、`DELETE /api/v1/evidence/{id}` |
| 计划项 PlanItem | `PlanItem`（表 `plan_items`：`period_id`、`title/detail`、`status` ∈ `open/done/partial/dropped`） | `captures.create_plan_item/update_plan_item/list_plan_items/delete_plan_item`、`ai_workflows.suggest_plan/adopt_plan_suggestions/ignore_suggestion`（人工采纳才创建） | 页面：`POST /periods/{kind}/{key}/plan-items`、`/planner*`；API：`/api/v1/plan-items*`、`/api/v1/periods/{id}/ai/plan-suggest`、`/api/v1/ai/suggestions/{id}/adopt|ignore` |
| 静态总结 / 动态过程 | `reviews`（静态总结：`period_id` 唯一、`markdown` 唯一权威内容、无 `status/confirmed_at`、旧六字段兼容保留）、`review_processes`（动态过程 `state` + `skipped_at`）、`review_summary_revisions`（编辑历史） | `reviews.get_review_for_period/save_summary/edit_summary_markdown/list_summary_revisions`、`review_process.*`、`review_chat.start_or_resume/send_message/add_supplement/append_to_draft/resolve_gap/save_process_as_summary/build_review_view/build_candidates`、`review_gaps.normalize_gaps/rule_gaps/cleanup_legacy_gaps`、`review_materials.collect_materials`、`review_philosophy.*`、`review_cadence.*` | 页面：`/periods/review`、`/periods/{kind}/{key}`（三态：总结/未确认草稿/尚未保存；跨月周归属切换）、`/periods/summaries`（分组周期下拉选中即同页加载 + `GET /periods/summaries/panel` + hash `#kind=&key=` + 编辑总结弹窗 + 修改历史 + 面包屑跳总结页）、`/periods/catchup`、`/periods/calendar`、`/summaries*`、`/planner*`、`/settings/periods`；API：`/api/v1/periods/{id}/materials|review/*`、`/api/v1/reviews/{id}`、`/api/v1/reviews/{id}/revisions`、`/api/v1/settings/review-philosophy*`；CLI：`self-loop review prepare|status|save|skip`、`metrics set`、`verify-week` |
| 上卷 Rollup | 父周期静态总结 `reviews.ai_meta.rollup`（覆盖率/缺口/来源/未完整覆盖）+ 父周期 `review_processes` 动态草稿 | `rollup.rollup_plan`、`rollup.generate_rollup_draft/regenerate_rollup`、`ai_workflows.generate_rollup_draft` | 页面：`POST /periods/{kind}/{key}/rollup`、`POST /periods/{kind}/{key}/ai/rollup`；API：`GET /api/v1/rollups/{period_id}`、`POST /api/v1/rollups/{period_id}/regenerate`、`POST /api/v1/periods/{id}/ai/rollup` |
| 边界决定 BoundaryDecision | `BoundaryDecision`（表 `boundary_decisions`：`child_kind/child_key/parent_kind/parent_key/decision`、`decided_by/decided_at/note/history`；唯一键 `(owner_id, child_kind, child_key, parent_kind)`） | `periods.set_boundary_decision/get_boundary_decision/list_boundary_decisions/delete_boundary_decision/delete_boundary_decision_by_id`（同步子周期派生父字段）、`rollup._resolve_children`（按决定/默认多数日期归属） | 页面：`POST /periods/week/{key}/boundary|boundary/reset`、`POST /settings/periods/boundary|boundary/reset`（兼容旧 `POST /periods/calendar/boundary*`）；API：`/api/v1/boundary-decisions*` |
| 多年块 MultiYear | `Period(kind="multi_year")`，`config={"length": 3|4|5, "anchor_date": "YYYY-MM-DD"}` | `periods.ensure_period`（`_resolve_multi_year_input`）、`periods.delete_multi_year_period`、`rollup.rollup_plan`（`incomplete` 边界年份） | 页面：`/settings/periods/multi-year*`；API：`POST /api/v1/periods`（`kind=multi_year`） |
| 请求 Request | `AgentRequest`（表 `requests`：`from_user_id/to_user_id/instruction/attachments/status` ∈ `pending/running/done/failed`、`result_ref/message/created_at/finished_at`） | `requests.create_request/accept_request/fail_request/deliver_request/list_requests/agent_activity/agent_overview` | 页面：`/requests`；API：`POST|GET /api/v1/requests*`、`POST /api/v1/me/requests/{id}/accept|deliver|fail`；CLI：`self-loop request send|list|deliveries` |
| 交付物 Deliverable | `Deliverable`（表 `deliverables`：`request_id`、`owner_id`（产出者）`type/title/body/data/ai_generated/source`） | `requests.deliver_request`（创建）、`requests.list_deliverables/get_deliverable` | 页面：`/requests/{id}`、`/deliveries`；API：`GET /api/v1/deliverables*`、`GET /api/v1/me/deliverables` |
| 投递与副本 Delivery | `Delivery`（表 `deliveries`：`source_owner/target_owner/source_ref/copy_ref/kind/origin/delivered_by`）+ `DeliveryCopy`（表 `delivery_copies`：副本内容、`owner_id=target`、`origin`、`source_ref`；`kind` ∈ `summary/report/code/request_result/note` 等） | `delivery.deliver/deliver_upload/list_deliveries/list_copies/get_copy/update_copy`、`requests.deliver_request`（请求结果投回） | 页面：`/deliveries`、`/deliveries/copy/{id}/edit|redeliver`；API：`GET|POST /api/v1/deliveries*`、`GET|PUT /api/v1/copies*` |
| 插件迁移 PluginMigration | `PluginMigration`（表 `plugin_migrations`：主键 `plugin_id+version`、`applied_at/note`） | `PluginRuntime.declare_migration/apply_migrations`、`PluginContext.register_migration` | 启动 lifespan 自动执行；`self-loop plugin info <id>` 查看 |
| 插件状态 PluginsState | 文件 `<data_dir>/plugins-state.json`（`plugins` 布尔、`configs` 配置） | `plugins.set_plugin_enabled/set_plugins_enabled/set_plugin_config`、`config.read_plugin_state/read_plugin_configs`、`plugin_runtime.PluginRuntime.enable_plugin/disable_plugin/apply_plugin_config` | 页面：`/settings/plugins*`、`/settings/config*`；CLI：`self-loop plugin list|info|enable|disable` |
| AI 调用与建议 | 表 `ai_invocations`、`ai_suggestions`、`ai_feedback`；配置 `<data_dir>/ai-config.json` | `AIGateway.invoke/status`、`ai_gateway.list_ai_invocations/delete_ai_invocations/ai_status`、`ai_workflows.*`（见 §5） | 页面：`/ai/audit`、`/assistant`、`/settings/models*`；API：`/api/v1/ai/*`、`/api/v1/periods|reviews|captures/*/ai/*`；CLI：`self-loop ai status|prompts|tools|invocations|purge` |
| 定时 Job | `TaskSchedule`（表 `task_schedules`）、`JobHandler` 注册表、`JobResult` | `SchedulerManager.tick/handle_run_finished`、`schedules.list_due/claim_due/advance_missed/record_success/record_error/disable_with_error/record_scheduled_success`、`jobs.register_job_handler/get_job_handler/handler_id_for_schedule`、`automation_jobs.AutomationArgvJobHandler` | 页面：`/`、`/automation`（含旧 `/scripts*` `/tasks*` `/runs*`）；API：`/api/v1/scripts|tasks|runs*`；调度仅在 `self-loop serve` 运行时生效 |

---

## 复盘 AI 质量保护与测评（issue #44）

**触发者**：复盘工作台发送消息（`POST /periods/{kind}/{key}/review/messages`）、API `POST /api/v1/periods/{period_id}/review/messages`；维护者手动运行清理脚本与质量测评脚本。
**入口/服务**：`services/review_chat.classify_turn/send_message`、`services/review_quality.*`（纯函数校验）、`services/review_cleanup.run_cleanup`、`services/review_eval.run_eval/run_eval_live/export_week`；`prompt_registry` 的 `review.chat@v3`；`scripts/clean_review_statements.py`、`scripts/eval_review.py`。
**行为**：
- 每轮先分类 `answer/edit/delete_span/ordinary`，编辑/删除指令只进对话历史（消息带 `turn_kind`/`target_titles`），不进 `statements`、不渲染进段落；编辑类回合传 `editable_titles`，模型输出 `patches`。
- 服务端对越权段落/受保护字段（`sources`、`gaps`、`next_steps`、`strengthen`）做校验：未在 patches 的段落与字段逐字段保留上一版（字节级不变）；首次校验失败带错误重试一次，仍失败保留上一版草稿并提示，不写脏数据。
- 生成内容经 `review_quality` 校验（元话语/编辑指令泄露、来源 ID/URL、重复行/bullet、第一人称、下周期重点粒度、缺口约束、来源合法性）；`statements` 不再拼成 `- 用户明确说法：` 行；`next_steps/strengthen` 不再追加到「下周期重点」正文。
- 历史数据清理：`scripts/clean_review_statements.py` 默认 dry-run，`--apply` 前备份 SQLite、幂等；清理 `statements` 与段落 `- 用户明确说法：` 行，保留 `messages`/`draft_history`，默认不动静态总结（`--include-summaries` 可选）。
- 质量测评：`scripts/eval_review.py --mode replay` 离线固定 mock（fixtures `tests/fixtures/review_eval/cases/*.json`，基线 `tests/fixtures/review_eval/baseline.json`），`--mode live` 手动且未配置时记录未执行（不编造分数），`--export-week` 导出到 `var/review-eval/`（不提交、不改静态总结）。
**写哪些表/文件**：`review_processes.state`（messages/draft/draft_history）、`reviews` 仅 `--include-summaries` 时更新；脚本生成报告/基线 JSON 到 `var/review-eval/` 或指定路径；备份写入 `<data_dir>/backups/`。详见 [docs/review-ai-eval.md](review-ai-eval.md) 与 [ADR-009](adr/ADR-009-review-process-static-summary.md)。
