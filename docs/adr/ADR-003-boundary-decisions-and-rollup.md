# ADR-003：BoundaryDecision 语义与上卷归属

- 状态：已接受（P0），细节在 P3 实施阶段定稿
- 日期：2026-12-21
- 相关：[ADR-001](ADR-001-domain-boundaries.md)、[ADR-006](ADR-006-delivery-copy-and-requests.md)、[ADR-009](ADR-009-review-process-static-summary.md)、[docs/planning/规划输入说明.md](../planning/规划输入说明.md) §5、决定 D2
- 注：§2.4、§2.5 与 §5 中关于 Review `confirmed/draft/skipped` 状态机、确认冻结证据、只汇总已确认子复盘的旧实现约定，已由 ADR-009（动态过程 + 静态总结、取消复盘状态机）替代；归属决定与覆盖率/缺口计算规则仍然有效。

## 1. 背景

用户的任务管理以约一周为周期（周期长度固定为 ISO 周，周一至周日；5–10 天是“何时去做盘点”的窗口），层级为 周 → 月 → 季 → 年 → 多年块。ISO 周跨月时（4 天/3 天）归属不固定；多年块长度由用户决定（3/4/5 年）。规划决定 **D2：上卷边界由用户决定，不采用硬编码的固定归属**。

## 2. 决策

### 2.1 `BoundaryDecision` 是什么

`BoundaryDecision` 记录一对父子周期之间的上卷归属决定：

| 字段（最小语义） | 说明 |
| --- | --- |
| 决定对象 | 跨月周（`week → month`）或多年块（`multi_year` 的长度/锚点） |
| 父子周期对 | 子周期 id + 父周期 id（或多年块的起始年/结束年） |
| 决定位置 | `prev`（前一个月）/ `next`（后一个月）；多年块为长度 `3/4/5` 与锚点起始日期 |
| 决定人 | 哪个账号（`actor_id`；见 ADR-004）做的决定 |
| 决定时间 | UTC 时间戳 |
| 依据/备注 | 可选说明文本 |
| 是否用户决定 | 区分用户显式决定与系统默认值 |

- 按「周期 + 决定人」记忆；父复盘引用该决定。
- 审计记录不可静默覆盖；修改决定产生新记录/更新时间，保留可追溯性。

### 2.2 默认值

| 决定对象 | 可选值 | 默认 | 记忆方式 |
| --- | --- | --- | --- |
| 跨月周归属 | `prev` / `next` | **多数日期所在月**（如 2026-W49 归 2026-12） | 按「周期 + 决定人」记忆；父复盘引用 |
| 多年块长度 | `3` / `4` / `5` 年 | 5 年（用户可改，未来块用新长度） | 用户配置 |
| 多年块锚点 | 起始日期 | 建议从 1 月 1 日或某个自然年起的整年块 | 用户创建 `multi_year` 块时确定 |

- **用户决定优先于默认**：只要存在显式决定，就按决定归属；没有显式决定时按默认（跨月周多数日期所在月 / 5 年）。
- 大量默认值可在决定前修改；变更块长度不会改写已封存的旧复盘，旧块保持其归属。
- 多年块沿用 `multi_year` kind（显示名可配置为“多年块”；`five_year` 仅作为可配置文案，最终命名在 P3 表设计 ADR 确认）。

### 2.3 归属规则

1. **只影响上卷归属**：决定只影响子周期计入哪个父周期的证据/摘要/覆盖率，**不改变**子周期自身的日期、内部数据与复盘内容。
2. 一个跨月周**只计入被决定的一个父月**；另一父月复盘显示“借入/借出”标注，避免误以为漏周。
3. `week → month` 是 M:N（一个月 4 或 5 周、跨月周 4/3 或 3/4 天），**不做 50/50 拆分**，保持计数可解释；权重模式作为未来扩展点另议。
4. 多年块默认只汇总**完整包含**的子周期；不完整包含的边界年份显示“未完整覆盖”标记，**不静默计入或丢弃**。
5. **可审计、可重算**：决定与默认都可审计；修改决定后可重算上卷归属、覆盖率与父复盘草稿（重算不静默覆盖人工编辑内容，见 §2.4）。
6. 多年块长度只对未来块生效；已封存块保留创建时的长度与锚点。

### 2.4 上卷流程与覆盖率

1. 子周期复盘已确认（或到达父周期到期时间，周日起预备、周一前完成、+3 天宽限，季末后 5 天、年末后 10 天、多年块结束后 15 天）。
2. Rollup Planner 读取每对父子周期的 `BoundaryDecision`（默认或用户决定），解析归属。
3. 计算**覆盖率与缺口**：
   - 分子 = 归属到父周期且**已确认**的子复盘数；
   - 分母 = 归属到父周期且**应在内**的子周期数；
   - 只对存在的子周期计数；缺失周显示缺口。
4. 生成/刷新父复盘草稿：AI 汇总证据，产出四栏（输入/输出/改变/下一步）草稿，带来源引用与 AI 标记（`ai_generated`）。
5. 人审阅 → 人工确认；**不自动覆盖人工编辑内容**。
6. **只汇总已确认的子复盘**；未确认的显示“覆盖率 3/4，第 4 周待确认”，不静默漏。
7. 子复盘变更 → 父复盘标记“可能过期”，可重新生成。
8. 多年块边界不完整包含的年份显示“未完整覆盖”。

### 2.5 补课与跳过（相关语义）

- 连续漏几周 → 补课模式：按周批量生成草稿（一周一张卡），可一次确认多周或显式 `skipped`；
- `skipped` 不惩罚、不红点、不断签；下周期按正常节奏继续；
- `skipped` 的子复盘不计入“已确认”分子，但在覆盖率分母中按“应存在”计入或显式标注（P3 测试矩阵覆盖）。

## 3. 必须由测试覆盖的矩阵（P3）

- 跨月周（归属 prev / next / 默认多数日期所在月）；
- 3/4 天跨月周（如 W49 1/6、W13 3/4，默认归多数日期月份，prev/next 可覆盖）；
- 一个月 4 周、5 周的覆盖率；
- 多年块 3 / 4 / 5 年、锚点非 1 月 1 日；
- 不完整覆盖的边界年份（不静默计入/丢弃）；
- 用户决定覆盖默认、修改决定后重算；
- 子复盘变更后父复盘“可能过期”；
- 只汇总已确认子复盘、未确认显示缺口、`skipped` 不计入已确认；
- 决定不影响子周期自身日期与数据。

## 4. 后果

- P3 新增 `boundary_decisions` 等表并实现 Rollup Planner 与覆盖率/缺口计算；
- 旧 `planner_summaries` 的父子总结关系迁移为 Period 层级（旧表保留只读）；
- 旧固定“连续区间父总结”的行为由可配置的归属决定替代，默认值与旧版本一致（周按多数日期所在月；兼容说明见 `docs/migration-strategy.md`）。

## 5. P3A 实施定稿（schema v10）

- 新表：`periods`、`reviews`、`captures`、`evidence`、`plan_items`、`boundary_decisions`，全部带 `owner_id`/`actor_id`（ADR-004）。旧 `planner_*` 表保留不删，`schema_version` 由 9 → 10（新增表由 `Base.metadata.create_all` 创建，v5..v9 旧库升级时只补新表，不改旧数据）。
- 周期 key 约定：`week` = `2026-W51`（ISO 周）；`month` = `2026-12`；`quarter` = `2026-Q4`；`year` = `2026`；`multi_year` = `<起始年>-<结束年>`（如 `2026-2030`）。`multi_year` 长度 3/4/5 与锚点存在 `periods.config`：`{"length": n, "anchor_date": "YYYY-MM-DD"}`，锚点可非 1 月 1 日，结束日期 = 锚点 + n 年 - 1 天。
- 父子关系：`periods` 同时存 `parent_kind`/`parent_key` 与可空 `parent_id`；`year` 若被某个 `multi_year` 完整包含，则初始挂到该多年块（`parent_kind=multi_year`）。
- 默认归属：`week → month` 归多数日期所在月（旧版本规则；如 2026-W49 → 2026-12）；`month → quarter` 归起始月所在季；`quarter → year` 归起始年。
- `prev` / `next` 显式决定的语义：
  - `week → month`：`prev` = 周一所在月，`next` = 周日所在月（仅跨月周有区别；显式决定优先于默认）；
  - `month → quarter`：`prev` = 上一个季度，`next` = 下一个季度（可跨年）；
  - `quarter → year`：`prev` = 上一年，`next` = 下一年。
- `boundary_decisions` 唯一键 `(owner_id, child_kind, child_key, parent_kind)`；覆盖决定时把旧值追加到 `history`（可审计）；删除即回到默认。决定只影响上卷归属，不修改子周期的起止日期/状态或复盘内容；`periods.parent_kind/parent_key/parent_id` 为派生字段，随决定保存/重置同步更新（schema v14 对旧 v13 数据按多数月份默认与显式决定做一次幂等修复，不改子周期起止日期与 `updated_at`）。
- **Period 起止日期 = 子上卷范围（schema v15）**：保留 `periods.start_date/end_date`，但 `week` 为 ISO 周一~周日；`month/quarter/year/multi_year` 由**已存在且归属到它的直接子周期**递归派生：`start_date = min(child.start_date)`、`end_date = max(child.end_date)`；无已存在子周期时为空范围（页面显示“暂无上卷子周期”），不再伪造自然月/季/年边界。自然日历边界只作为内部**容器边界**（`key_bounds` / `multi_year` 配置）用于枚举候选子周期、跨月周归属判断、按日期定位容器、多年块完整包含判断；`rollup` 枚举槽位使用容器边界、输出子周期实际派生范围。重算触发：创建周期/周期链、子周期创建/删除、`BoundaryDecision` 设置/重置（旧父与新父及祖先链）、schema 升级；schema v15 全量幂等重算，不改复盘内容。
- 上卷解析：`services/rollup.py` 的 `rollup_plan` 为每个父周期枚举可能归属的子周期槽位（跨月周/跨季月会被相邻父周期各枚举一次，再按决定/默认只保留唯一归属，因此一个子周期只属于一个父周期，绝不 50/50）；周周期页（跨月周）提供显式归属月份切换并支持恢复默认，切换后立即影响面包屑、日历父周期列、上卷目标与月度材料/覆盖率。
- 覆盖率（按 ADR-009 更新）：分母 = 归属到父**且已存在**的子周期数；分子 = 其中**已有静态总结（`reviews.markdown` 非空）**的子周期数；已跳过（`review_processes.skipped_at`）计入分母不计入分子；不存在的槽位作为 `gaps`（`missing_period`）列出，不静默丢弃。尚无总结记为 `missing_review`，不再存在 `confirmed/unconfirmed` 状态。
- `multi_year`：只汇总**完整包含**的年份；边界年份列入 `incomplete`（`reason=incomplete_coverage`），既不计入覆盖率也不丢弃。
- 父周期上卷（按 ADR-009 更新）：只聚合已有静态总结的直接子周期；AI/规则上卷草稿写入父周期 `review_processes`（不再直接写总结）；父周期已有静态总结时 `regenerate` 不自动修改并返回 `reason=summary_exists`；父总结的 `ai_meta.rollup.sources` 记录子总结 `summary_id/updated_at`，子总结变化即 `stale=True`。人工显式保存/编辑总结才会写 `reviews.markdown`。
- 旧数据（按 ADR-009 更新）：`services/period_migration.py` 的 `migrate_legacy_summaries` / `adapt_legacy` 与脚本 `scripts/migrate_legacy_summaries.py` 把 `planner_summaries.content` 原样写入静态总结 `reviews.markdown`（不生成草稿/过程/状态，元数据保存到 `ai_meta.legacy`）；`planner_entries` 可选迁为 `plan_items`（确定性 id `pi_legacy_<entry_id>`，幂等）；旧月/父总结（`period_kind=month` 或标题 `YYYY年M月`）按覆盖区间多数日期所在月映射到规范月周期（标题年月与多数月份不一致跳过报告 `month_mismatch`），普通自定义区间跳过报告 `custom_interval`；原区间与映射信息保存在 `ai_meta.legacy`；旧表保留只读。
