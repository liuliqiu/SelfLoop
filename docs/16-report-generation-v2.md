# 16 技术雷达周报 v2：文件输入、进展过滤与反馈

> **状态**：✅ 已实现（384 tests）。
>
> **一句话**：周报从可移植的 `inputs/` 文件生成，按历史周报抑制重复内容、标注数据周期，默认不按长度分节，并用上一期链接点击数据有限度调整分类配额。

## 1. 背景

当前 `build_report()` 只读取 SQLite（默认 `var/radar/radar.db`）：`weekly_items()` 取本周 observations，`runs_for_week()` 取运行记录，raw/markdown 只用于过程文档溯源。本地只有服务器同步下来的 output/markdown/raw 时，无法生成周报。

同时，现有周报有几个问题：

- 同一 URL 连续多周出现，重复展示。
- 月度/季度/年度数据的“抓取周”和“数据周期”混在一起。
- 单个分类可能一次展示 20 条以上，阅读压力大。
- 链接代理已有点击统计，但没有反馈到报告生成。
- 过程文件有数据流和选择明细，但没有历史、反馈和分节依据。

## 2. 范围

### 2.1 做

- 抓取时写出便携 `inputs/<week>/<run_id>.json`。
- 周报支持 `--input-dir` 从文件夹读取，兼容 SQLite。
- 新增 `export_inputs.py` 从已有 SQLite 回填 inputs。
- `sync_radar.py` 同步 `inputs/`。
- 历史周报去重、新进展判定。
- 月度/季度/年度周期标注。
- 按条数拆分分类小节。
- 读取 Task Center 点击数据，有限度调整分类配额。
- 过程文件记录输入、历史、反馈、分节、推荐。
- 周报拆为总览索引 + 每分类一个 Markdown 分册，文件前缀改为 `radar-`。
- 内容型来源在抓取时可选生成 AI 摘要；周报用 AI 摘要作为链接介绍，并把条目链接指向抓取结果 Markdown。
- 保留 `SectionRewriter` 分节重写扩展点（本版本仍不接 provider）。

### 2.2 不做

- 不对榜单型来源逐条调用 AI，不做 AI 分类或语义去重。
- 不修改 SQLite schema。
- 不修改 Task Center 链接 API；内容型链接复用已有 `/artifacts/view`。
- 不抓取外链正文。
- 不自动修改 taxonomy 或配置。
- 不删除历史报告。

## 3. 输入文件

### 3.1 路径

```text
var/radar/
├── inputs/<week>/<run_id>.json
├── raw/<week>/
├── markdown/<week>/
├── output/<week>/
└── radar.db
```

`inputs_dir` 可配置，默认 `inputs`，相对 `home`。

### 3.2 JSON 契约

```json
{
  "schema_version": 1,
  "week": "2026-W47",
  "taxonomy_sha256": "...",
  "run": {
    "run_id": "abc...",
    "source": "cih_index",
    "fetch_type": "content",
    "status": "success",
    "started_at": "2026-11-16T13:29:18+00:00",
    "finished_at": "2026-11-16T13:29:20+00:00",
    "item_count": 2,
    "error": "",
    "raw_paths": ["raw/2026-W47/...html"],
    "markdown_path": "markdown/2026-W47/...md"
  },
  "items": [
    {
      "source": "cih_index",
      "external_id": "newhouse-2026-10",
      "title": "2026年10月百城新建住宅价格指数",
      "url": "https://...",
      "summary": "...",
      "author": "中指研究院",
      "language": "zh",
      "tags": ["中指云", "百城价格指数"],
      "score": null,
      "score_label": "月度指数",
      "published_at": "2026-10-31T00:00:00+08:00",
      "extra": {
        "period": {"kind": "month", "label": "2026年10月"},
        "ai_summary": "10月百城新建住宅均价环比微涨、同比涨幅扩大，上涨城市数量增加……",
        "ai_summary_status": "ok",
        "ai_summary_model": "configured-model",
        "ai_summary_generated_at": "2026-11-16T13:29:21+00:00",
        "ai_summary_input_chars": 8210,
        "ai_summary_prompt_version": "content-summary-v1"
      },
      "rank": 1,
      "fetch_category": "finance",
      "confidence": 1.0,
      "reason": "finance: 房地产(+1.5)"
    }
  ]
}
```

- 路径存相对 home 的形式，跨机器可读。
- `run.fetch_type` 为 `list` 或 `content`；旧文件缺少时按来源元数据推断。
- `extra.ai_summary*` 为可选字段，只有内容型来源且启用 AI 时存在；旧文件/关闭 AI 时报告回退 `summary`。
- 失败 run 也写文件，`items` 为空，保留错误。
- 文件名只由 `run_id` 决定，重复导出幂等。
- `schema_version` 不兼容时报告应报错，不静默跳过。

### 3.3 周期字段

`items[].extra.period` 标准结构：

```json
{"kind": "month|quarter|year", "label": "2026年10月", "start": "2026-10-01", "end": "2026-10-31"}
```

中指云保留现有 `month` / `month_label`，并新增 `period`。其他源可按需使用。

## 4. 抓取与回填

- `pipeline.run_source()` 在 run 结束后写 inputs；成功、partial、failed 都写。
- 写入失败视为 artifact 错误，run 标为 partial/failed。
- `export_inputs.py` 从 `runs/items/observations` 回填历史 inputs。
- `sync_radar.py` 默认同步 `output/markdown/raw/inputs`；远端缺 `inputs/` 时 warning 并继续，兼容旧服务器。

## 5. 报告输入

新增 `report_input.py`：

- `auto`：有 `inputs/<week>/*.json` 用文件；否则有 `radar.db` 用数据库；都没有则报错。
- `files`：只允许文件。
- `db`：只允许数据库。

文件模式聚合规则：

- 同一 `(source, external_id)` 在一周内多次出现：`seen_count` 增加，`best_rank` 取最小，`best_score` 取最大。
- 跨源同内容标识（arXiv/DOI）、同 URL 或同标题继续用 `_dedupe` 合并；不同 arXiv/DOI 不按标题误合并。
- `item_key = source:external_id`；`item_id` 对文件模式用稳定哈希，便于过程文档引用。

CLI：

```bash
uv run python scripts/report_weekly.py \
  --input-dir var/radar-server \
  --input-mode auto \
  --output-dir var/radar/output \
  --week 2026-W46
```

- `--input-dir` 只读，不创建目录。
- `--output-dir` 默认取配置中的 `output_dir`，不跟随 `--input-dir`。
- `--history-dir` 默认 `<input-dir>/output`，并补充本地 `output_dir`。
- `--home` 保留旧行为。

## 6. 历史与重复抑制

历史读取前 N 周（默认 12）的 **process JSON**，因为 summary JSON 的链接可能是代理 URL；process JSON 保留原始 URL。只把 `decision == "selected"` 的条目视为展示过。

判定：

| 判定 | 条件 |
| --- | --- |
| `new` | 历史中没有 |
| `progress` | 再次出现，且新来源、标题/摘要实质变化、rank_score 上升、score 上升 ≥20%、出现新标签之一 |
| `repeat` | 再次出现但没有进展 |

- 默认 `repeat_policy = "suppress"`，重复条目只进过程文件。
- `--keep-repeats` 或 `repeat_policy = "include"` 保留并标注“重复”。
- 月度/季度/年度条目 period 相同按 repeat；新 period 按 new。
- 分类没有新增内容时显示“本周无新增”，不强行用重复内容填充。

## 7. 周期标注

- 条目正文显示 `数据周期：2026年10月`。
- 周报头部显示周报周期和本期包含的月度/季度/年度数据周期。
- summary JSON 和 process JSON 输出 `periods`。

## 8. 分节

默认 `max_items_per_section = 0`（不拆分）；需要限制小节长度时设为 N，CLI `--max-section-items`。

- 每个分类按最终顺序切块。
- 多节时标题为「AI Agent 方面最新进展（1/2）」。
- 概览表增加“分节”列。
- summary JSON 保留 `categories`，新增 `sections`。
- `0` 表示不拆分。

## 9. 点击反馈

- 扩展 `LinkProxyClient.list_links()` 读取现有 `GET /api/v1/links`。
- 从历史 process JSON 建立原始 URL → 分类/来源映射。
- 统计分类点击/展示、来源点击、最高点击条目、未匹配点击。
- `boost = clamp(1 + feedback_weight * (ctr/mean - 1), 0.85, 1.15)`，默认权重 0.15。
- 只微调分类展示配额，不改变分类顺序，不做无限放大。
- API 失败、无数据时不调整；报告仍成功。
- 摘要只在有数据时显示简短反馈；完整数据进过程文件。

## 10. 渲染

### 10.1 输出布局

周报不再把全部分类正文写进一个 Markdown，而是输出“总览索引 + 分类分册”：

```text
output/2026-W47/
├── radar-2026-W47.md              # 总览索引
├── radar-2026-W47.json            # 完整结构化数据
├── radar-2026-W47.process.md
├── radar-2026-W47.process.json
└── radar-2026-W47/
    ├── AI 算法.md
    ├── AI Agent.md
    ├── 其他技术.md
    ├── 其他业界.md
    └── 财经.md
```

- 文件名前缀从 `tech-radar-` 改为 `radar-`，因为报告同时包含技术和财经内容。
- 分类分册目录与总览文件同名（不含扩展名），每个分类一个文件。
- 分类文件名取分类 label 去掉“方面最新进展”后的短名，例如 `AI 算法方面最新进展` → `AI 算法.md`；重名时追加分类 key。
- 一个分类被拆成多个小节时，所有小节仍写入该分类的同一个文件。
- 总览索引不重复分类正文，只保留本期要点、分类概览、分册文件名、上期反馈、数据源状态和说明。
- 分类分册包含周报周期、分类统计、该分类的全部分节和条目。
- 内容型条目链接为 `/artifacts/view?path=<抓取 Markdown 绝对路径>`，介绍优先使用 `ai_summary`；榜单型条目仍使用代理/原链接。
- summary JSON 的 `item.url` 是实际展示链接；内容型同时保留 `source_url`、`fetch_type`、`ai_summary`、`display_summary`，`summary` 仍是确定性摘要。
- 历史读取同时兼容新 `radar-*` 和旧 `tech-radar-*` 文件；旧文件不删除、不重写。

### 10.2 摘要 Markdown

总览索引：

1. 标题（`雷达周报 · <week>`）、周报周期、数据周期、数据源计数
2. 本期要点（每分类最多 1 条，总最多 5 条）
3. 分类概览（新增/进展/展示/分节/上期点击）
4. 分类分册文件列表
5. 上期反馈（有数据时）
6. 数据源状态
7. 说明与缺口
8. 过程文件链接

分类分册：

1. 分类标题与周报周期
2. 分类统计（新增/进展/重复抑制/展示/分节）
3. 该分类的全部分节、周期、新增/进展/重复标记
4. 返回总览的文件名提示

过程 Markdown 增加：

- 输入模式、目录、dataset 文件；
- 历史窗口、抑制条目、最后展示周；
- 周期覆盖；
- 点击反馈和配额调整；
- 分节切分；
- 下一次建议；
- 保留现有分类变化、低置信度、选择明细、去重、限制。

## 11. 配置

```toml
[paths]
inputs_dir = "inputs"

[report]
max_items_per_section = 0
history_weeks = 12
feedback_weight = 0.15
repeat_policy = "suppress"
```

CLI 新增：

- `--input-dir`
- `--input-mode auto|files|db`
- `--output-dir`
- `--history-dir`
- `--history-weeks`
- `--max-section-items`
- `--keep-repeats`
- `--feedback/--no-feedback`

## 12. AI 扩展点

内容型摘要与分节重写是两个独立扩展点：

- **抓取时摘要**：`scripts/tech_radar/ai.py` 的 `ContentSummarizer`，只对 `fetch_type = "content"` 的来源调用；默认关闭，失败回退规则摘要。配置见 [13-tech-radar.md](13-tech-radar.md) §4。
- **周报分节重写**：`rewrite.py` 定义 `SectionRewriter` 协议：

```python
def rewrite(self, section, items, tz) -> str | None: ...
```

`render_summary_markdown(..., rewriter=None)`、`render_category_markdown(..., rewriter=None)` 和 `write_reports(..., rewriter=None)` 接受可选的 rewriter；默认不启用，不读 key、不联网。未来接入 AI 分节重写时必须支持失败回退。

## 13. 测试

- inputs 写入/读取、相对路径、失败 run、schema 错误。
- 文件模式、DB 模式、auto 回退。
- export_inputs 幂等和按周回填。
- 历史重复抑制、进展判定、period 相同/不同。
- 分节 0/1/N。
- 月度周期显示。
- 点击反馈、API 失败。
- CLI 参数、输入只读、输出目录。
- sync 包含 inputs、缺 inputs 继续。
- 内容型条目的 AI 摘要、缺失回退、抓取 Markdown 链接、`source_url`/`display_summary` 字段。
- 内容型条目不登记链接代理；榜单型行为不变。
- 现有周报/链接代理/CIH 测试不回归。

## 14. 验收

- [x] 服务器 W46 回填 inputs 并同步后，本地只用 `--input-dir var/radar-server` 能生成总览、JSON、过程文档和分类分册。
- [x] W47 报告默认抑制 W46 已展示的重复 URL，有进展时保留。
- [x] 中指云正文显示“数据周期：2026年10月”。
- [x] 分类超过上限时拆成多个小节；同一分类的所有小节写入同一个分类文件。
- [x] 输出使用 `radar-<week>.md` + `radar-<week>/<分类>.md`，旧 `tech-radar-*` 仍可读取。
- [x] 有点击数据时过程文件出现分类 CTR 和配额调整。
- [x] 无 Task Center 时报告仍成功。
- [x] 内容型条目链接到抓取 Markdown，介绍优先使用 AI 摘要；AI 关闭/失败时回退规则摘要。
- [x] 榜单型条目仍使用原链接/代理链接，行为不变。
- [x] `ruff` / `format` / `mypy` / `pytest` 全绿。
- [x] 不修改 SQLite schema，不提交运行数据。
