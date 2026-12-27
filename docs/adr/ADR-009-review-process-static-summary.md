# ADR-009：动态过程 + 静态总结，取消复盘状态机

- 状态：已接受
- 日期：2026-12-26
- 相关：[ADR-003](ADR-003-boundary-decisions-and-rollup.md)、[docs/06-data-model.md](../06-data-model.md)

## 1. 背景

周期复盘同时包含三件事：

1. **材料**：当前周期可见的卡片、捕获、文件、运行、链接、子周期总结等；
2. **过程**：围绕当前周期讨论、补充事实、处理缺口、形成工作稿的动态过程；
3. **总结**：复盘结束后保存下来的 Markdown 结果。

旧实现把三者放进 `reviews` 同一行：

- `reviews.status = draft/confirmed/skipped` 状态机要求先“结束复盘”再“确认”；
- 过程状态存在 `reviews.ai_meta.review_chat`；
- `reviews.markdown` 每轮对话都被草稿覆盖；
- 材料虽然通过 `review_materials` 动态查询，但“确认”时又尝试冻结证据；
- 父周期覆盖率只统计 `confirmed`，产生“草稿未确认”缺口；
- 旧 `planner_summaries` 迁移后停在 draft，无法出现在新总结页。

这与实际使用不符：**复盘的过程本身就是确认过程；有静态总结就不需要再复盘。**

## 2. 决策

### 2.1 三层语义

- **材料动态**：继续实时查询，不做静态冻结快照；对话补充材料动态进入材料与 AI 上下文。
- **过程动态**：新增 `review_processes`（每周期一条）保存消息、工作稿、缺口、补充材料、下一步候选与已建卡映射。
- **总结静态**：`reviews` 行只代表已保存的静态总结，`reviews.markdown` 是唯一权威内容。

### 2.2 取消复盘状态机

- 删除 `reviews.status` / `confirmed_at` 及 `draft/confirmed/skipped` 状态语义。
- **有静态总结（`reviews.markdown` 非空）即已确认**。
- “未确认草稿”只是 `review_processes` 工作稿在复盘工作台的展示，不是持久化的 Review 状态。
- 保存总结是单步过程动作；不再有单独的“确认复盘”状态转换。
- 跳过复盘是 `review_processes.skipped_at` 独立标记，不占用总结状态。

### 2.3 静态总结可显式编辑

- 已有静态总结后不再进入复盘过程（过程写接口拒绝）。
- 允许对静态总结 Markdown 做显式编辑；编辑不启动复盘过程。
- 每次编辑前把旧 Markdown、编辑人、时间、说明写入 `review_summary_revisions`。
- 编辑会更新 `reviews.updated_at`，父周期可据此判断上卷可能过期。

### 2.4 父周期与覆盖率

- 父周期材料和上卷覆盖率分子只统计**已有静态总结**的直接子周期。
- 覆盖率缺口：`missing_period`（周期不存在）、`missing_review`（尚未保存总结）、`skipped`（已跳过）。
- 父周期上卷 AI/规则草稿只写父周期 `review_processes`，不自动覆盖静态总结；父周期已有静态总结时返回 `reason=summary_exists` 并报告 stale。
- `review_summary_revisions` 保存总结修改历史。

### 2.5 旧数据迁移

- schema v12 → v13：
  - `confirmed` Review 保留为静态总结；若 `markdown` 为空用旧字段/legacy 内容补全一次。
  - 旧适配器产生且带 `ai_meta.legacy.legacy_content` 的 draft 提升为静态总结。
  - 其他 draft 过程状态迁入 `review_processes`，不再作为总结。
  - skipped 写为 `review_processes.skipped_at`。
- 新增 `scripts/migrate_legacy_summaries.py`：把旧 `planner_summaries.content` 原样写入 `reviews.markdown`（不生成草稿/过程/状态），元数据保存到 `ai_meta.legacy`；默认 dry-run，`--apply` 前自动 SQLite 备份，支持幂等重跑、冲突跳过、自定义区间跳过和可选 `--with-entries` 迁移旧周计划卡片。

### 2.6 材料数据源、四段式与来源隔离（#33）

- **材料由插件注册数据源提供**：内核 `material_sources` SPI（`MaterialSpec` 含 `description`/`tags`/`stage`、`MaterialQuery` 按时间范围查询、`MaterialItem`）；插件通过 `ctx.register_material_source` 注册并在禁用/卸载时自动注销。阶段元数据分 `我的输出`（含子类「协作产出」：与他人或 AI 协作）与 `外部输入`（他人或设备产出的数据，如 Garmin 手表测量）；具体材料项可覆盖默认阶段。
- 已迁移数据源：周计划卡片、文件（review 插件）、周期上下文意图/下一步（review 插件）、对话补充、周指标、捕获（capture）、运行（automation）、链接（link-proxy）、Garmin 健康/运动（garmin / health-review）。
- **材料组织**：周复盘以周计划卡片为核心，其他材料由规则/模型自动关联到卡片（`linked_by=manual/explicit/auto`），用户可通过 `/review/material-links` 修改/解除关联（手动覆盖优先）；未关联材料单独成组。材料按内容/标签分组而非时间维度，默认界面紧凑，点击卡片或材料用原生 `<dialog>` 弹窗查看详情并调整关联。
- **AI 材料汇总**：复盘开始时第一条 AI 消息为材料汇总（卡片、关联/未关联、分组与缺口）；月/季/年默认只读直接子周期已保存总结，需要时通过 `include_raw` / `?raw=1` 按时间范围核对原始材料。
- **四段式 + 其他**：默认 `目标回顾 / 进展与成果 / 反思与收获 / 下周期重点`，系统保留兜底段 `其他`（为空时保存的总结隐藏）；保持单一草稿层次，不拆讨论提纲/总结模板两层。AI 从行为与数据直接生成变化观察写入「反思与收获」，不编造感受。
- **意图闭环**：本周期意图优先取上一周期保存的「下一周期重点」（保存在总结 `ai_meta.next_period_focus`）；没有则在复盘中询问；复盘时顺便询问下一周期重点并写入「下周期重点」段落。
- **溯源不展示**：草稿/总结 Markdown 与页面不显示来源 ID/依据行；`sections[].sources` 与总结 `ai_meta.provenance` 单独保存；AI 正文禁止写 ID/URL，渲染前再清洗来源标记。
- Garmin 抓取任务改为每周一 06:00 抓取最近一个完整 ISO 周，并自动把已有任务的 executable/cwd/`--out` 更新为当前运行环境。

### 2.7 缺口收敛、运行材料过滤与关联修复（#37）

- **过去的计划卡片默认可信**：卡片是计划而非结果证据；不逐条追问过去卡片的完成度/是否上线，不做生活事项逐条核对；旧的计划卡片可事后调整，不默认怀疑。
- **缺口只收集真正需要用户输入的事项**：`kind` 为 `intent`（本周期意图/下一周期重点缺失，合并成一条简短问题）、`decision`（真正需要决策/取舍/阻塞）、`contradiction`（数据回答不了的明确矛盾/异常）或 `coverage`（外部数据源缺失只作材料覆盖提示，不是用户问题）。不生成运行 stderr 行数、自身改变/反思追问或可由材料/数据源回答的问题。
- **结构与限制**：每条缺口保存 `kind`、`question`（尽量 ≤40 字）、可选一句 `reason`、`priority`（1 最高–5 最低）、`sources` 与 `resolution`；按重要性排序、合并同类项与重复项，默认最多 3 条、硬上限 5 条。prompt/schema、规则回退、归一化与前端均按该结构工作。
- **现在补充 / 下周期加强**：`现在补充` 在增强模式下聚焦对话输入框并预填缺口问题，用户直接回答；随消息提交的 `gap_index` 会把该缺口标记为 `now`。`下周期加强` 仍写入 `strengthen` 并在保存总结时进入候选。
- **运行材料过滤与本地时间**：运行材料按任务/脚本聚合为「本周运行 N 次，成功/失败/无输出，关键摘要」；成功运行的普通「错误输出 N 行」只保留在结构化 metrics，不进入运行摘要、材料或缺口；仅失败、无产出或预期产出受影响时生成异常缺口；运行材料时间与复盘对话时间按配置时区展示。
- **关联修复**：数值 token（`19`、`30`、`12`、`2026` 等）不参与关键词匹配；关联优先显式来源（Garmin 回写日期、GitHub issue 编号），其次同标签/主题/关键词，同日期仅作弱信号；结果保留 `linked_by`（`explicit`/`auto`/`manual`）与手动覆盖。
- **旧 W52 缺口安全清理**：读取复盘过程时把旧的无结构/噪音缺口归一化为新结构、丢弃噪音并按需重新生成缺失的意图/覆盖提示；用户已处理的噪音缺口归档到 `state.gap_cleanup`，消息/草稿章节/补充材料/候选等历史保持不变；首次写入（继续对话/追加/保存）时持久化并记录 `state.gaps_normalized`（幂等）。

### 2.8 材料汇总、结构化材料包与版本标记（#38）

- **AI 生成首条材料汇总**：AI 可用时首条「材料汇总」消息完全由 AI 生成，不再把规则汇总拼到 AI 回复前；`material_summary_text()` 仅作 AI 不可用时的极简 fallback（分类数量 + 一句概览，不列卡片标题、不提问）。问题仍归 `draft.gaps`。
- **prompt v2 约束**（`review.chat`）：4–5 条要点、约 200–400 字；覆盖主题/已确认结果/健康运动周指标/值得注意的未关联材料/覆盖缺口；禁止抄卡片标题清单、来源 ID/URL、编造结果、重复缺口提问；计划不能写成结果；输出再经 `_sanitize_material_summary` 清洗来源 ID/URL 与提问行。
- **结构化材料包 `material_digest.v1`**：`review_materials.build_material_digest` 输出 period/meta/cards（含 linked_materials）/unlinked/data_points（runs/health/metrics）/context（current_intent/previous_next_focus）/coverage；摘要条目截断（160 字）并剥离来源 ID/URL，来源引用保留在结构化字段；AI prompt 使用 digest JSON 而不是平铺原始条目；materials API 也返回 digest 用于规则降级/调试。
- **材料/输出版本标记**：材料项带 `stage/tags/source/source_id/time/content_hash/snapshot_revision`；`review_processes.state.material_revisions` 持久化历史 revision（`id/created_at/material_diff` 增/改/删数量+来源+明细、`source_count`、snapshot），材料未变复用，变化生成新 revision；读接口只派生 pending diff，不写库。AI/规则输出（messages、summary、draft、`draft.gaps_meta`）带 `kind/generated_by/model/prompt/created_at/based_on_revision/is_stale`；材料 revision 变化后旧输出标记 `is_stale=true`，不静默覆盖；旧汇总归档到 `material_summary_history`、旧草稿归档到 `draft_history`；旧过程状态无这些字段时兼容读取并在下次写入补建。
- **重新汇总材料**：工作台「重新汇总材料」按钮 + `POST /periods/{kind}/{key}/review/summary/regenerate` + `POST /api/v1/periods/{period_id}/review/summary/regenerate` + CLI `self-loop review regenerate-summary --week 2026-W52 [--dry-run]`；仅替换/补写 `material_summary` 消息，普通对话与草稿缺口不变，旧汇总保留在历史；已有静态总结时拒绝（`summary_exists`）。W52 线上步骤见 [docs/review-material-digest.md](../review-material-digest.md)。

## 3. 后果

- schema v13 新增 `review_processes`、`review_summary_revisions`，重建 `reviews` 表去掉状态列。
- 复盘工作台三态：已有静态总结 / 未确认草稿 / 尚未保存总结；已有总结时只读+编辑 Markdown。
- 正式总结页只展示静态总结，不把未确认草稿当正式总结。
- 打开复盘页 GET 只读，不再自动创建过程或调用 AI；开始复盘需显式动作。
- 旧的旧版 `/summaries`、`/planner` 路径和旧表 `planner_*` 保持不变，仍可访问。

### 2.8 复盘 AI 编辑范围保护与质量测评（#44）

- **事实/指令分离**：`review_chat.classify_turn(state, message)` 识别 `answer/edit/delete_span/ordinary`，消息带 `turn_kind` 与 `target_titles`；编辑/删除指令只留在对话历史，不进 `statements`、不渲染进段落；未点名段落视为全文可编辑（点名按章节标题匹配）。
- **patch 模式与服务端保护**：`review.chat@v3` 编辑类回合输出 `patches:[{title, content}]`，服务端传 `editable_titles`；越权标题、未授权 `sources/gaps/next_steps/strengthen` 改动被丢弃并带校验错误重试一次；未出现在 patches 的段落与受保护字段逐字段保留上一版（字节级不变）；首次校验失败重试一次，仍失败保留上一版草稿并提示，不写脏数据；兼容旧完整 `sections` 输出但不静默覆盖受保护字段。
- **第一人称与质量校验**：正文以「我」写给未来的自己；禁止「你补充的/你给出的/你确认的/用户明确说法/原话」等元话语；材料只是数据。`review_quality.py` 提供生产与测评共用的纯校验函数（元话语/编辑指令泄露、来源 ID/URL 清洗、重复行/bullet、第一人称、下周期重点粒度、缺口约束、来源合法性）。
- **去自动拼接**：删除 `_normalize_sections` 把 `statements` 拼成 `- 用户明确说法：...` 的逻辑；`statements` 仅结构化保存；`_apply_next_and_strengthen` 不再把 `next_steps+strengthen` 追加到「下周期重点」正文；下周期重点约束为 1–3 条高层目标、不拆执行清单、不重复、与 `strengthen` 去重。
- **历史清理**：新增 `scripts/clean_review_statements.py`（默认 dry-run，`--apply` 自动备份 SQLite，幂等）清理 `statements` 中编辑指令/元对话与段落 `- 用户明确说法：` 行；保留 `messages` 与 `draft_history`；默认不改静态总结 Markdown（可选 `--include-summaries`）。
- **离线测评与基线**：新增 `review_eval.py` 与 `scripts/eval_review.py`，`--mode replay`（离线固定 mock，进 pytest/CI）与 `--mode live`（手动，可选 `--judge`/`--max-cost`，未配置记录未执行不编造分数）；`--export-week` 仅导出到 `var/review-eval/`（不提交，不改静态总结）。fixtures 在 `tests/fixtures/review_eval/cases/*.json`，基线在 `tests/fixtures/review_eval/baseline.json`；详见 [docs/review-ai-eval.md](../review-ai-eval.md)。
