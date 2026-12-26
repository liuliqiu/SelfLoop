# 复盘材料汇总：AI 结构化汇总、material_digest.v1 与版本标记（issue #38）

## 1. AI 生成首条材料汇总

- AI 可用时，复盘首条「材料汇总」消息**完全由 AI 生成**：`review_chat._invoke_update` 不再把规则文本拼到 AI 回复前。
- `review_materials.material_summary_text()` 仅在 AI 不可用/未配置时作为极简 fallback：只保留分类数量和一句概览（卡片/关联/未关联数量），不列卡片标题清单，也不提问。
- 材料汇总负责整理材料；问题只归「需要补充的重点」（`draft.gaps`）。
- `review.chat` prompt v2（`prompt_registry.py`）明确汇总约束：
  - 4–5 条要点、约 200–400 个中文字符；
  - 覆盖本周主线/主题、已确认进展与结果、健康/运动/周指标数据要点、未关联材料中值得注意的内容、覆盖缺口；
  - 只写材料能确认的事实；计划/安排不能写成结果；
  - 禁止逐条抄写卡片标题或堆砌卡片清单；禁止输出来源 ID/URL；禁止编造结果；不要在汇总里重复或提出缺口问题。
- 输出清洗（`review_chat._sanitize_material_summary`）再次移除来源 ID、Markdown/裸 URL，并去掉提问行。
- 重新汇总使用同一 prompt 的特殊发言标记 `(重新汇总材料)`；此时系统只读取 `reply` 作为新材料汇总，不覆盖当前草稿/缺口。

## 2. 结构化材料包 `material_digest.v1`

`review_materials.build_material_digest(materials, period=..., revision=...)` 构造结构化 digest，并作为 AI prompt 的 `{materials}` 输入（JSON）；不再平铺原始条目列表。

```json
{
  "schema": "material_digest.v1",
  "period": {"kind": "week", "key": "2026-W52", "start": "2026-12-21", "end": "2026-12-27"},
  "meta": {"revision_id": "mrev_...", "generated_at": "...", "source_count": 25},
  "cards": [
    {
      "card_id": "card_...",
      "title": "...",
      "date": "2026-12-21",
      "tags": ["work", "plan"],
      "stage": "self_output",
      "summary": "...",
      "linked_materials": [
        {"source_id": "...", "title": "...", "source": "文件", "summary": "...", "tags": ["file"], "stage": "external_input", "time": "...", "href": "..."}
      ]
    }
  ],
  "unlinked": [
    {"source_id": "...", "title": "...", "source": "运行", "summary": "...", "tags": ["run"], "stage": "self_output", "time": "...", "href": "..."}
  ],
  "data_points": {
    "runs": {"count": 6, "success": 6, "summary": "共 6 次运行，成功 6 次"},
    "health": {"status": "未采集", "reason": "..."},
    "metrics": {}
  },
  "context": {"current_intent": null, "previous_next_focus": null},
  "coverage": {"cards": 15, "files": 4, "runs": 6, "linked": 8, "unlinked": 2, "health": 0, "gaps": []}
}
```

- 卡片为骨架、按标签/主题聚合；未关联材料单独列在 `unlinked`。
- 每条摘要截断至 `DIGEST_SUMMARY_LIMIT`（160 字）并移除来源 ID/URL；来源引用保留在结构化字段（`source`、`source_id`、`href`）中。
- `data_points` 汇总运行次数/成功数、健康采集状态与摘要、周指标数值；`context` 给出当前意图与上一周期重点；`coverage` 给出各来源/关联覆盖计数与缺口。
- 同一 digest 也用于规则降级/调试：`GET /api/v1/periods/{period_id}/materials` 在 `materials.digest` 与响应 `material_digest` 返回。

## 3. 材料与输出版本标记

### 3.1 材料项标记

每个材料项（categories/items、cards、cards[].materials、unlinked 为同一份字典）包含：

- `stage`、`tags`、`source`、`source_id`、`time`
- `content_hash`：内容 + 卡片关联（`related_card_ids`/`linked_by`）的稳定 SHA-256 前 20 位
- `snapshot_revision`：该项所属的材料快照 revision id（GET 预览时为 `mrev_pending_<hash>`，不落库）

### 3.2 材料快照 revision（持久化在 `review_processes.state`）

- `state.material_revision`：当前最新 revision id。
- `state.material_revisions`：只追加的历史列表（不覆盖）；每项：

```json
{
  "id": "mrev_...",
  "created_at": "UTC ISO",
  "source_count": 25,
  "material_diff": {
    "added": {"count": 1, "sources": ["对话补充"], "items": [{"source_id": "...", "title": "...", "source": "...", "content_hash": "..."}]},
    "changed": {"count": 1, "sources": ["周计划 · 工作"], "items": [{"source_id": "...", "changed_fields": ["content"], "previous": {}}]},
    "removed": {"count": 0, "sources": [], "items": []},
    "counts": {"added": 1, "changed": 0, "removed": 0},
    "has_changes": true
  },
  "snapshot": [{"source_id": "...", "content_hash": "...", "snapshot_revision": "mrev_..."}]
}
```

- 材料未变化时复用最新 revision（不新增记录）；材料新增/修改/删除（含关联调整）时在写入动作（开始/发言/补充材料/调整关联/重新汇总）时生成新 revision 与 diff。
- 读接口（复盘页 GET、materials API）只读：通过 `material_state_status` 计算待生成 diff 与 derived revision，不写库、不调用 AI；页面显示过期提示。
- 旧过程状态没有 `material_revisions` 也能正常读取；下一次写入自动补建 revision。

### 3.3 AI/规则输出标记与过期

所有 AI/规则输出携带以下字段（message 直接挂在消息 dict；draft 挂在草稿 dict；缺口集挂在 `draft.gaps_meta`）：

- `kind`: `material_summary` / `gap_set` / `draft_update`
- `generated_by`: `ai` / `rule`
- `model`（规则为 `""`）、`prompt`（AI 如 `review.chat@v2`，规则为 `rule`）
- `created_at`、`based_on_revision`、`is_stale`

材料 revision 变化时，`mark_outputs_stale` 把所有 `based_on_revision != 新 revision`（或缺失）的旧汇总/缺口集/草稿/普通 AI 回复标记 `is_stale=true`；旧内容不删除、不被静默覆盖。历史保留方式：

- 消息历史：`state.messages`（消息本身带标记；旧材料汇总被替换时归档到 `state.material_summary_history`）
- 草稿历史：`state.draft_history`（每次 AI/规则更新前归档旧草稿，最多保留最近 50 份）
- 重新汇总旧版本：`state.material_summary_history`（含 `archived_at`/`archived_reason`）

## 4. 重新汇总材料入口

- 复盘工作台「围绕当前周期讨论」标题栏：**重新汇总材料** 按钮（`data-regenerate-material-summary`，仅草稿可写时显示）。
- 页面表单：`POST /periods/{kind}/{key}/review/summary/regenerate`（owner/只读/CSRF 规则同其他复盘写路由）。
- JSON API：`POST /api/v1/periods/{period_id}/review/summary/regenerate`，返回 `generated_by`、`fallback`、`summary`、`message`、`archived`、`material_revision`、`materials`、`material_digest`、`process`、`state`。
- CLI：`self-loop review regenerate-summary --week 2026-W52 [--owner-id ...] [--dry-run]`。
- 行为：只替换/补写被标记为 `material_summary`（兼容旧数据：内容含「材料汇总」的 assistant 首条）的消息；普通用户/助手对话、草稿、缺口集原样保留；旧汇总归档到 `material_summary_history`。AI 不可用时回退极简规则汇总并标记 `generated_by=rule`。
- 已有静态总结（`reviews.markdown` 非空）的周期不允许重新汇总（`summary_exists`），与其他过程写接口一致。

## 5. 部署后重新生成 W52 线上材料汇总（安全步骤）

目标：把现有 W52 的旧规则迁移首条消息替换为按新规则由 AI 生成的汇总；保留其他旧对话与草稿内容。

1. **停写/备份**：先停止或确认没有正在进行的复盘写入，并备份 SQLite 数据库（例如 `cp var/task-center.db var/task-center.db.pre-issue38-$(date +%Y%m%d%H%M%S).bak`；WAL 模式下建议停服后备份，或使用 `sqlite3 var/task-center.db ".backup 'var/task-center.db.pre-issue38.bak'"`）。
2. **部署新代码并确认 AI 可用**：更新到包含 issue #38 的版本；确认 `uv run self-loop ai status` 为就绪（或服务端已配置可用模型/key）。
3. **预检（不调用 AI、不写库）**：
   ```bash
   uv run self-loop review regenerate-summary --week 2026-W52 --dry-run
   ```
   检查输出的 `revision`、`latest`、`material_changed`、`source_count`、`summary_generated_by`（旧规则迁移消息应为 `rule`）。如 W52 属于非默认 owner，加上 `--owner-id <owner_id>`。
4. **执行重新汇总（AI 生成并替换）**：
   ```bash
   uv run self-loop review regenerate-summary --week 2026-W52 --owner-id <owner_id>
   # 默认管理员空间可省略 --owner-id
   ```
   或重启服务后在 W52 复盘工作台点击「重新汇总材料」，或调用：
   ```bash
   curl -X POST "$SELFLOOP_URL/api/v1/periods/<period_id>/review/summary/regenerate" \
     -H "X-CSRF-Token: <csrf>" ...
   ```
   预期输出包含 `generated_by=ai status=ok archived=1 revision=mrev_...`。
5. **验收**：打开 `/periods/week/2026-W52`：首条材料汇总为 AI 生成（`材料汇总` 标记、`AI 生成`），不含来源 ID/URL/卡片清单/提问；普通对话、草稿与缺口保持原样；旧规则汇总保存在过程状态 `material_summary_history`（必要时可从备份或该历史核对）。如输出显示 `generated_by=rule status=fallback`，说明 AI 当时不可用，修复模型配置后重跑第 4 步即可（不会重复删除对话历史）。
6. **回滚**：若需整体回滚，停止服务后恢复第 1 步的数据库备份；仅需旧汇总文本时可直接从 `material_summary_history` 查阅（不自动删除其他历史）。
