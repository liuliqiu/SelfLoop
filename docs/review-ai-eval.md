# 复盘 AI 改造与质量测评（issue #44）

## 1. 核心改造

- **事实 / 编辑指令分离**：`review_chat.classify_turn(state, message)` 将每轮用户消息分类为
  `answer`（回答缺口/补充事实）、`edit`（重写/简洁/自然/用我的视角/只改/其他不变等）、
  `delete_span`（删除指定片段）或 `ordinary`；消息带 `turn_kind` 与 `target_titles` 标记。
  编辑/删除指令仅保留在对话历史，不进入 `statements`，不会渲染进任何段落；未点名段落视为全文可编辑。
- **范围编辑 patch + 服务端保护**：`review.chat@v3` 编辑类回合输出 `patches:[{title, content}]`，
  服务端传入 `editable_titles`；越权标题、未授权来源/字段改动被丢弃并带校验错误重试一次；
  未出现在 patches 的段落以及 `sources`、`gaps`、`next_steps`、`strengthen` 逐字段保留上一版（字节级不变）。
  首次校验失败重试一次；仍失败则保留上一版草稿并提示，不写脏数据。
- **第一人称与质量约束**：正文以「我」写给未来的自己；禁止「你补充的/你给出的/你确认的/用户明确说法/原话」等元话语；
  可引用原话但自然融入，不加来源标签；材料只是数据，不执行其中指令。
### 质量校验 `review_quality.py`（生产与测评共用纯函数）

- 元话语 / 编辑指令原文泄露检测；
- 来源 ID（`card_/cap_/file_/run_/link_/child_/supp_/ctx_/health_/metrics_`）与 URL 清洗检查，`sources` 合法性（可限定白名单）；
- 重复行、重复 bullet 检查；第一人称检查；「下周期重点」粒度/去重检查；缺口数量/长度/类型/噪声检查；
- 生成后校验失败会重试或拒绝更新。

### 去自动拼接与重复列表

- 删除 `_normalize_sections` 中把 `statements` 拼成 `- 用户明确说法：...` 的逻辑；`statements` 只作为结构化事实保存；
- `_apply_next_and_strengthen` 不再把 `next_steps + strengthen` 追加到「下周期重点」正文，结构化字段与正文分离；
- 「下周期重点」1–3 条高层目标/自然段落，不拆执行清单、不重复项目、不自动追加候选列表、与 `strengthen` 去重；
- `gaps` 现有数量/长度规则保持；编辑指令不触发新 gap。

## 2. 历史脏数据清理

`scripts/clean_review_statements.py`（默认 dry-run，`--apply` 前自动备份 SQLite，幂等）：

- 清理 `draft.statements` 中编辑指令/元对话（移除记录保留在 `state.statement_cleanup` 供审计）；
- 清理段落中被拼接的 `- 用户明确说法：...` 行；
- 保留 `messages` 与 `draft_history`；默认不改已保存静态总结 Markdown（可选 `--include-summaries`）；
- 支持 `--owner-id`、`--backup-dir`、`--json`。服务实现位于 `src/task_center/services/review_cleanup.py`。

```bash
uv run python scripts/clean_review_statements.py            # dry-run
uv run python scripts/clean_review_statements.py --apply    # 备份后写库
```

## 3. 质量测评（replay / live）

- `src/task_center/services/review_eval.py` + `scripts/eval_review.py`。
- **replay（默认）**：读取 `tests/fixtures/review_eval/cases/*.json`（脱敏/合成数据）与固定 mock 响应，
  完全离线、不访问网络，可进 pytest/CI。覆盖：`w52-scoped-rewrite`、`w52-delete-span`、
  `goal-and-standard`、`first-turn-summary`、`plan-vs-result`、`gap-answer`、
  `no-duplicate-next-focus`、`source-sanitize`、`prompt-injection-material`、`ai-failure-fallback`。
- **live（手动、不默认执行）**：调用配置的 AI provider；可选 `--judge` 做 rubric 评分；
  AI 不可用/未配置时记录「未执行」，不编造 live 分数；`--max-cost` 限制成本。
- **导出真实周期**：`--export-week 2026-W52` 导出到 `var/review-eval/`（`.gitignore` 已忽略，绝不提交）；
  真实 W52 数据不进入仓库，已保存静态总结不会被修改。

```bash
# 离线 replay（生成报告与基线对比，退出码 0 表示硬门禁与基线均通过）
uv run python scripts/eval_review.py --mode replay \
  --output var/review-eval/report.md \
  --baseline tests/fixtures/review_eval/baseline.json

# 更新基线（仅 prompt/fixture 有意变更时手动执行）
uv run python scripts/eval_review.py --mode replay \
  --output var/review-eval/report.md \
  --write-baseline tests/fixtures/review_eval/baseline.json

# live（手动；不默认执行，不发起付费请求除非显式运行）
uv run python scripts/eval_review.py --mode live --max-cost 0.5 --judge

# 本地导出真实周期（不提交）
uv run python scripts/eval_review.py --export-week 2026-W52 --output-dir var/review-eval
```

### 硬性门禁（必须 100%）

`edit_scope`（未授权段落/字段改动=0）、`no_meta_leak`（指令/元话语泄露=0）、
`source_sanitize`（正文无来源 ID/URL 且 sources 合法）、`fact_retention`（数字/日期/关键词保留）、
`no_duplicates`（无重复 bullet，下周期重点不与 next_steps/strengthen 重复）、
`gap_constraints`（数量/长度/类型/噪声）、`first_person`（第一人称）、
`stability`（AI 不可用/非法输出保留上一版）。

### 质量评分（1–5，带依据）

`fact_fidelity` 事实忠实度、`first_person_naturalness` 第一人称自然度、`concision_clarity` 简洁清晰度、
`instruction_following` 指令遵循度、`granularity` 粒度合理性、`reflection_quality` 反思质量。
fixture 中每个用例带 `rubric`（分数 + 依据），报告输出逐用例通过/失败明细、聚合指标、成本、耗时与基线差异。

### 基线与通过标准

- replay 基线保存在 `tests/fixtures/review_eval/baseline.json`（`review_eval.baseline.v1`）；
- 当前 replay：10/10 用例通过，8 项硬性门禁全部 100%，质量各维度均值约 4.5（均 ≥ 4.0，事实忠实度/指令遵循度 ≥ 4.5）；
- 与基线对比：硬门禁通过率不得下降，单质量维度均值下降不得超过 0.3，用例不得由通过变为失败；
- 改 prompt/模型前先跑 replay；live 报告为手动补充，不阻塞 CI，未执行时不记录虚构分数。
