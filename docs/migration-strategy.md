# SelfLoop 迁移策略

- 日期：2026-12-21（P0）
- 相关：[ADR-001](adr/ADR-001-domain-boundaries.md)、[ADR-004](adr/ADR-004-spaces-ownership-and-isolation.md)、[ADR-005](adr/ADR-005-identity-auth-and-agent-spaces.md)、[ADR-006](adr/ADR-006-delivery-copy-and-requests.md)、[docs/planning/selfloop-baseline-checklist.md](planning/selfloop-baseline-checklist.md)

## 1. 原则

1. **旧项目继续运行**：旧 `task_center` 仓库（`/home/omar/code/task_center`）保持原样运行与维护，不在此次迁移中改动；本仓库从旧工作树复制而来，作为 SelfLoop 新项目仓库。
2. **先文档/基线，再分批代码**：P0/P1 不改 schema、不改行为、不改对外契约；P2/P3 分批落地插件与周期模型。
3. **旧表保留只读**：旧 schema v5 的 9 张表不删除、不重命名；新模型使用新表/新命名空间，通过适配器**读旧写新**迁移。
4. **每阶段可回滚**：保留旧表与备份/双写窗口；失败时切回旧读取路径。
5. **对外兼容优先**：URL、CLI 命令、配置键、包名/模块名 `task_center` 在 P1/P2 迁移期保持不变，最后才按版本演进。

## 2. 旧数据现状（schema v5，9 张表）

`schema_meta`（版本元数据）；`scripts`、`tasks`、`task_schedules`、`runs`（automation 领域）；`links`（链接代理/点击）；`planner_entries`、`planner_summaries`、`planner_meta`（review 领域雏形）。

数据库默认 `var/task-center.db`（WAL、`foreign_keys=ON`、`busy_timeout=5000`、写串行化）。schema 迁移方式：`Database._init_schema()` 用 `Base.metadata.create_all` + `schema_meta.schema_version` 检查；当前仅内联 v1/v2/v3/v4 → v5 的列/表兼容逻辑（v4→v5 仅新增 planner 表由 create_all 创建），没有独立迁移框架或 `plugin_migrations`。P2 引入插件迁移登记前，新表仍遵循此内联方式或引入最小迁移表（P2 决策）。

## 3. 目标映射（旧 → 新）

| 旧表/资产 | 新归属 | 迁移方式 |
| --- | --- | --- |
| `scripts`、`tasks`、`runs` | `automation_*` | 适配器读旧写新；表结构基本保留，补 `owner_id`/`actor_id` |
| `task_schedules` | `automation_*` | 同上；调度器改为调用 `JobHandler`，定时行为不变（5 段 cron、漏跑超 `missed_grace_seconds` 不补跑、同任务运行中跳过） |
| `planner_entries` | `review_*` 的 `plan_items`（`PlanItem`） | 适配器映射：`entry_date` → 周期归属；`tag`/`start_time`/`end_time`/`content` 保留；Garmin 机器块 `<!-- garmin:run -->` 作为证据快照/附件保留 |
| `planner_summaries`（周总结/父总结） | `review_*` 的 `reviews` + `periods` | 周/月/季/年总结 → 对应 `Period` + **静态总结** `reviews.markdown`（原样保留旧 `content`，不生成草稿/过程/状态；`ai_meta.legacy` 保留旧标题/来源/父 ID/AI 元数据）；旧表只读保留，`/summaries` 仍可访问 |
| `planner_meta` | `review_*` 元数据或 `core_*` | `auto_week`、周指标人工覆盖等迁入对应元数据；保留只读兼容 |
| `links` | `techradar_*` / `capture_*` | 链接代理与点击统计归 tech-radar 插件；旧记录保留只读，可被 capture 源读取 |
| `schema_meta` | `core_*` | 保留；新表版本记录继续使用或新增 `plugin_migrations` |

**不跨插件外键**：新表间引用用 ID + 必要文本快照；复盘确认时快照证据（ADR-001、规划输入 §4.7）。

## 4. 迁移阶段

### 阶段 0（P0/P1，本次）：基线与做缝

- P0：文档/基线（ADR-001~006、glossary、open-source-scope、本文件、baseline-checklist、README/AGENTS 顶部说明）；不改 `src/task_center/`。
- P1：解耦不改行为——`services/planner_summaries.py` 对 `services.health`、`planner_metrics`（间接 health）、`ai` 的直接 import 改为 `ReviewSectionProvider` 贡献点；`services/planner.py` 不再依赖 `planner_metrics`（改为 provider）；`health_runs` 回写卡片改为贡献点/事件；调度器接入 `JobHandler`；加 import 扫描架构测试与“无 Garmin/visuals 插件也能启动”测试。**无数据迁移**，schema 仍 v5，URL/CLI/配置不变。

### 阶段 1（P2）：插件运行时 + 账号/空间基础

- 引入 `plugin_migrations`、`users`、`spaces`（或 owner 代表空间）、审计表；新表与旧表共存。
- 旧表补 `owner_id`/`actor_id`：**旧单用户数据归默认人类账号空间**（初始化时创建默认人类账号，例如 `name="owner"` 或由首启向导设置；所有旧行 `owner_id` 指向该账号，`actor_id` 指向该账号或系统迁移 actor）。
- 文件按空间存放：旧 `var/radar`、`var/health`、`output/`、上传目录在迁移时复制/移动到 `<data_dir>/spaces/<default_owner_id>/...`（或先保留原位并由归属映射读取，P2 决定；保留备份）。
- AI 配置迁移：旧 `[ai]`（`enabled/provider/base_url/model/api_key_env/timeout_seconds/max_input_chars/max_output_tokens/temperature/prompt_version`）映射为 AI Gateway 配置/默认 profile；`[visuals]`、`[health]` 迁移到 `[plugins.visuals]`、`[plugins.health]`（保留旧键兼容或给出迁移提示）；`.env` 中密钥仍只通过环境变量读取，不入库不入仓。默认开启 AI（D4）与旧默认关闭的差异需在迁移提示中明确，保留 `ai.enabled=false` 应急开关。
- 旧任务/运行/周计划/周总结仍由适配器读取；新写入优先写新表（读旧写新）。

### 迁移脚本用法（ADR-009）

```bash
# 默认 dry-run，只输出报告不写库
uv run python scripts/migrate_legacy_summaries.py --config /path/to/self-loop.toml

# 确认报告后执行（先 SQLite backup 到 <data_dir>/backups/）
uv run python scripts/migrate_legacy_summaries.py --config /path/to/self-loop.toml --apply

# 可选同时迁移旧周计划卡片到 plan_items；可指定 --owner-id / --json
uv run python scripts/migrate_legacy_summaries.py --config /path/to/self-loop.toml --apply --with-entries
```

脚本把旧 `planner_summaries.content` 原样写成静态总结（`reviews.markdown`），不生成草稿、过程或状态；重复执行幂等，已有不同总结的周期列为冲突跳过；旧月/父总结（`period_kind=month` 或标题 `YYYY年M月`）按覆盖区间多数日期所在月映射到规范月周期，标题年月与多数月份不一致跳过并报告 `month_mismatch`，普通自定义区间跳过并报告 `custom_interval`；旧表不修改、`/summaries` 保持可访问。

### 阶段 2（P3）：周期模型与旧数据适配

- 新增 `periods`、`reviews`、`captures`、`evidence`、`plan_items`、`boundary_decisions` 表（schema v10）。Intent 作为 `reviews.intent` 字段落位（不单独建表）；`multi_year` 长度/锚点存在 `periods.config`。旧表保留，`schema_version` 9 → 10 只做增量建表。
- 新增 `ai_tool_invocations` 表（schema v11，issue #23 AI 逐工具调用持久审计）；`schema_version` 10 → 11 只做增量建表，旧表与 `ai_invocations` 语义不变。
- schema v13（ADR-009）：重建 `reviews` 去掉 `status/confirmed_at`，新增 `review_processes` 与 `review_summary_revisions`；旧 `confirmed`/适配器 legacy draft 转静态总结，其他 draft 转过程状态，skipped 转跳过标记。
- schema v14：跨月周默认归属恢复为多数日期所在月（2026-W49 → 2026-12），按显式 `BoundaryDecision` 优先幂等修复已有 `periods.parent_kind/parent_key/parent_id` 派生字段；不修改周期起止日期、`updated_at` 或总结内容。
- schema v15：父周期 `start_date/end_date` 改为已有归属直接子周期的上卷派生范围（递归，无子周期为空；自然日历边界仅作内部容器计算），启动时幂等全量重算并保留显式 `BoundaryDecision`，不改总结/复盘内容。旧月/父总结迁移按覆盖区间多数日期所在月映射到规范月周期（标题月份不一致报告 `month_mismatch`），原区间与映射信息保存在 `ai_meta.legacy`。
- 迁移旧 `planner_*`：`planner_entries → plan_items`（可选 `--with-entries`）、`planner_summaries → 静态总结 reviews.markdown + periods`（周/月/季/年日历区间，`content` 原样写入，不生成草稿/过程/状态，旧元数据放 `ai_meta.legacy`；`scripts/migrate_legacy_summaries.py` 默认 dry-run，`--apply` 前自动 SQLite 备份，幂等/冲突跳过）；custom 区间跳过并报告；`planner_meta` 保留旧表（只读兼容）。
- P3A/ADR-009 提供迁移服务 `services/period_migration.py`：`legacy_report()` 只读 dry-run 报告，`migrate_legacy_summaries(apply=True)` / `adapt_legacy(apply=True)` 幂等写静态总结与 `plan_items`（确定性 id `pi_legacy_<entry_id>`），脚本 `scripts/migrate_legacy_summaries.py`，API `POST /api/v1/periods/adapt-legacy`（`{"apply": false}` 为 dry run）。
- 旧表保留只读；P3A 不切换旧 `/planner` `/summaries` 读写路径（旧页面与旧测试保持通过），P3B 接新 UI 后双写窗口由适配器承担。
- 回滚：`periods/reviews/captures/evidence/plan_items/boundary_decisions` 为新增表，回退到旧版本只需恢复数据库备份；旧表未被修改。

### 阶段 3（P4/P5）：AI 原生与开源打包

- AI 配置迁移到 AI Gateway（profile/预算/prompt/tool），旧 `ai.py` 调用点迁到网关，保留 `ai.enabled=false` 降级。
- 拆分核心与个人插件；确保无真实数据/密钥入仓。

## 5. 双写窗口与回滚

- **双写窗口**：P3 迁移期间，旧客户端/旧路径仍可写 `planner_*` 时，由适配器同时写新表（或仅新表 + 回退读取旧表）。窗口期短、有明确起止；窗口结束后旧表只读。
- **回滚点**：
  1. 迁移前备份数据库文件与相关文件目录（`var/` 整体备份，明确恢复步骤）；
  2. 旧表保留不删除 → 可通过开关"读取旧表"回退读取路径；
  3. 每批迁移（automation / review / 个人插件）独立提交，可单独回滚；
  4. 新表写入失败时记录并保留旧表数据，不丢旧数据。
- **回滚验证**：每次迁移后跑旧测试全绿 + 迁移核对脚本 + 抽样页面检查。

## 6. 分批与插件化顺序

1. **automation**（`scripts/tasks/runs/schedules`）：表结构最稳定，先适配并接入 `JobHandler` 调度。
2. **review**（`planner_*` → Period/Review/BoundaryDecision）：与 P3 周期模型一起，映射规则最复杂（父总结、指标、Garmin 行）。
3. **capture**：新表，旧 `links`/uploads/run 输出作为来源接入。
4. **个人插件**（tech-radar / garmin / visuals / sync）：数据仍在文件层（`var/health`、`var/radar`、`output/visuals`），按空间目录归属，逐步从核心 import 中摘除。

## 7. URL / CLI / 配置兼容策略

- **用户可见品牌（issue #8 已完成）**：CLI 主名 `self-loop`、主配置文件名 `self-loop.toml`、页面标题与导航品牌 `SelfLoop`、启动/健康日志产品名 `SelfLoop` 已统一；文档/示例/脚本默认示例改为 `self-loop` / `self-loop.toml`。
- **旧名仍兼容**：CLI 别名 `task-center`（同一 `task_center.cli:app`，旧脚本/测试继续可用）；配置文件查找顺序 `self-loop.toml` → `task-center.toml`（显式 `--config` 优先，显式旧文件名可读；两者同时存在时 `self-loop.toml` 优先）；旧 `task-center.toml` 不会被自动覆盖；环境变量 `SELF_LOOP_*` 优先于 `TASK_CENTER_*`（如 `SELF_LOOP_CONFIG` > `TASK_CENTER_CONFIG`，`TASK_CENTER_*` 继续兼容）。
- **暂保留不改**：Python 导入包 `src/task_center` / `task_center`、分发名 `task-center`、数据库文件名 `task-center.db`、插件 entry point group `task_center.plugins` 按 issue #8 方案在模块/包层另计，本阶段不重命名；`/health` 响应字段契约与 URL 不变。
- **URL**：P1/P2 保留现有全部页面与 `/api/v1` 路径（`/scripts*`、`/tasks*`、`/runs*`、`/planner*`、`/summaries*`、`/visuals*`、`/results`、`/uploads`、`/artifacts*`、`/links`、`/l/{id}` 等）；新路由只增不改；插件路由挂载确保不与现有前缀冲突（如 `/api/v1/plugins/...` 或插件前缀）。旧书签/链接保持可用。
- **CLI**：主名 `self-loop init/serve/doctor/version/verify-week/metrics/health` 及参数（别名 `task-center` 保留；`serve --full` 迁移期保留，之后按 ADR-005 由登录替代，给出弃用提示/应急只读）；新增 `self-loop plugin list/enable/disable/info` 等只增不改。包名 `task-center`、模块 `task_center` 不在 P1/P2 重命名。
- **配置**：现有 `[core]/[server]/[fs]/[executor]/[scheduler]/[artifacts]/[ai]/[visuals]/[health]` 键继续可读；新增 `[plugins.<id>]` 与账户/安全配置节；旧键迁移映射并给提示（不静默丢弃）；`--full`、`safe_mode` 在新认证上线前保留。
- **数据库**：schema v5 保持可被新代码读取（适配器）；新 schema 版本升级只在迁移阶段显式进行，旧程序若打开新库应明确报版本不匹配（沿用现有 `schema_version` 检查机制）。
- **回环/本机默认**：认证就绪前继续默认 `127.0.0.1`、Host/Origin 校验、拒绝 `Origin: null`；认证就绪后再按 ADR-005 调整。

## 8. 风险与检查

- 迁移风险：旧表语义映射（父总结连续区间、`source` 取值、`meta.ai_status`）需在 P3 前用核对脚本验证。
- 回滚风险：文件按空间移动必须保留备份；双写窗口需明确关闭条件。
- 回归基线：P0 现有 613 tests 全绿作为起点；每次迁移后保持全绿并新增迁移/隔离测试。
