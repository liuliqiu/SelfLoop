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

## 3. 后果

- schema v13 新增 `review_processes`、`review_summary_revisions`，重建 `reviews` 表去掉状态列。
- 复盘工作台三态：已有静态总结 / 未确认草稿 / 尚未保存总结；已有总结时只读+编辑 Markdown。
- 正式总结页只展示静态总结，不把未确认草稿当正式总结。
- 打开复盘页 GET 只读，不再自动创建过程或调用 AI；开始复盘需显式动作。
- 旧的旧版 `/summaries`、`/planner` 路径和旧表 `planner_*` 保持不变，仍可访问。
