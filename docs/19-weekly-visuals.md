# 19 最近周数据可视化（独立页面）

> 状态：✅ 已实现（独立分支 `Omar/tc-visuals-page`，包版本仍为 0.4.0）。
> 本文档只描述 `/visuals` 这一个独立页面；不改变周总结、不接入调度器、不修改站点数据。

## 1. 目标

把 `planner_metrics` 已经算出的最近 N 周数据映射成 `imagekit` 场景并渲染成 PNG，在本地 Web 界面中直接查看：

- 窗口默认最近 5 个完整周（不含当前未结束周），可用 `?weeks=` 调整。
- **只保留两张图**：
  - `combo`：体重（左轴折线）+ 跑量（右轴柱）。
  - `counts`：按周分组的训练次数（imagekit `group` 模式），一行一周，跑步/力量两种颜色，右侧对齐当周两个次数，顶部窗口合计。
- 每周下方只显示周标签、日期范围和技术数字；不再生成每周单图。
- 数据未记录时在图中显示缺口 / `未记录`，不插值、不编造。

## 2. 非目标

- 不修改 `generate_weekly_summary()`，不在周总结正文插入图片。
- 不新增定时任务，不把出图接入调度器或运行队列。
- 不新增数据库表、不写入站点数据；只读 `planner_entries`、`planner_summaries`、`planner_meta`。
- 不生成 `trend` 图，不生成每周单图，不提供每周图按钮。
- 不让前端传入 executable / argv / 任意模板；场景 JSON 由后端生成。
- 不引入 Node/npm 构建链；`imagekit` 是外部可选工具，通过子进程调用。
- 不做图片编辑、图片上传、历史版本管理。

## 3. 数据窗口

- 路由：`GET /visuals`。
- 查询参数：
  - `weeks`：窗口周数，`3–12`。默认 `5`；小于 3 取 3，大于 12 取 12，非法值回退默认并显示提示。上限 12 来自 imagekit `combo` / `counts.group` 的窗口约束。
  - `end`：窗口最后一周，`YYYY-Www`。默认当前本地周的前一周（最近一个完整 ISO 周）；非法值回退默认并显示提示。
- 数据来源：
  - 每周卡片：`planner.list_week_entries()`。
  - 手动/历史指标：`planner_metrics.resolve_week_metrics()`。
  - 汇总：`planner_metrics.collect_week_metrics_from_manual()`。
- 周标签使用 `weekutil.week_label()`；日期范围为周一到周日。
- 体重较上周复用 `planner_metrics` 的 `weight_delta_kg`：窗口内每周都会取上一周体重，因此跨窗口边界也正确。
- 页面只读；`POST /visuals/refresh` 只重新渲染 PNG，不写数据库。

## 4. 转换器

模块：`src/task_center/services/visuals_scenes.py`。

### 4.1 周数据模型

```python
@dataclass(frozen=True)
class WeekMetrics:
    week: str  # 2026-W49
    start: date  # 2026-11-30
    end: date  # 2026-12-06
    weight_kg: float | None
    previous_weight_kg: float | None
    weight_delta_kg: float | None
    run_km: float | None
    run_count: int | None
    strength_count: int | None
    commute_km: float | None
    work_days: int | None
    work_items: dict[str, int] | None
```

缺失值保持 `None`，不做插值。

### 4.2 `combo`：体重 × 跑量

窗口所有周映射为：

```json
{
  "schemaVersion": "1",
  "id": "window-combo",
  "canvas": { "width": 1200, "height": 840, "background": "paper" },
  "theme": { "preset": "ink" },
  "meta": {
    "title": "5 周体重与跑量",
    "alt": "组合图：W45–W49 体重 80.44…80.34 kg，跑量 14…23.3 km",
    "source": "Task Center 周数据"
  },
  "composition": {
    "use": "combo",
    "props": {
      "kicker": "WEEKLY · W45 → W49",
      "title": "5 周体重与跑量",
      "subtitle": "体重取左轴，跑量取右轴；缺口表示未记录。",
      "weeks": [{ "label": "W45", "note": "11-02" }],
      "line": { "label": "体重", "unit": "kg", "precision": 2, "values": [80.44] },
      "bars": { "label": "跑量", "unit": "km", "precision": 1, "values": [14.0] },
      "meanBar": true,
      "stat": {
        "label": "最新体重",
        "value": "80.34",
        "unit": "kg",
        "delta": "-0.37 kg",
        "deltaTone": "positive"
      },
      "footer": "来源：Task Center 周数据 · 未记录周留空"
    }
  }
}
```

规则：

- `weeks` 至少 3 个（imagekit 约束）；`line.values` / `bars.values` 与 `weeks` 等长。
- 缺失体重/跑量写 `null`；imagekit 会显示虚线占位和「未记录」。
- 体重下降标 `deltaTone=positive`，上升标 `negative`，持平/缺失不标。
- 最多一条峰值注释；没有数据时省略。
- 不写目标线。

### 4.3 `counts`：按周分组的训练次数

```json
{
  "schemaVersion": "1",
  "id": "window-counts",
  "canvas": { "width": 1200, "height": 800, "background": "paper" },
  "theme": { "preset": "ink" },
  "meta": {
    "title": "5 周训练次数",
    "alt": "按周分组训练次数：W45–W49 跑步 2/2/3/2/3 次（合计 12），力量 4/2/3/1/3 次（合计 13）",
    "source": "Task Center 周数据"
  },
  "composition": {
    "use": "counts",
    "props": {
      "kicker": "TRAINING · W45 → W49",
      "title": "5 周训练次数",
      "subtitle": "按周分组，跑步 12 次、力量 13 次；缺口留白。",
      "unit": "次",
      "group": {
        "series": [{ "label": "跑步" }, { "label": "力量", "tone": "accent" }],
        "weeks": [
          { "label": "W45", "note": "11-02", "values": [2, 4] },
          { "label": "W46", "note": "11-09", "values": [2, 2] },
          { "label": "W47", "note": "11-16", "values": [3, 3] },
          { "label": "W48", "note": "11-23", "values": [2, 1] },
          { "label": "W49", "note": "11-30", "values": [3, 3] }
        ],
        "maxWeeks": 12
      },
      "stat": { "label": "W45–W49 合计", "value": "25", "unit": "次" },
      "footer": "来源：Task Center 周数据"
    }
  }
}
```

规则：

- `group.series` 固定两条：跑步（默认主色）与力量（`tone=accent`）。
- `group.weeks` 按旧 → 新排列；`values` 与 series 等长，缺失写 `null`，记录为 0 写 `0`。
- 顶部 `stat` 为窗口内已记录次数合计；全部未记录时 `value=未记录`。
- `maxWeeks=12`；窗口由查询参数限制在 3–12 周。
- 使用 imagekit 的 `group` 模式；默认配置仍指向 `~/code/ai_image`，如果该副本尚未包含 `group` 模式，可用 `TASK_CENTER_IMAGEKIT_PATH` 指向包含该功能的新版 imagekit。

## 5. 出图与缓存

### 5.1 配置

```toml
[visuals]
imagekit_path = "~/code/ai_image"
output_dir = "output/visuals"
```

环境变量覆盖：

- `TASK_CENTER_IMAGEKIT_PATH`
- `TASK_CENTER_VISUALS_OUTPUT_DIR`

默认 `imagekit_path` 为 `~/code/ai_image`；`output_dir` 相对项目根目录解析，默认 `output/visuals`。`output/` 不提交。

### 5.2 子进程

- 检查 `imagekit_path` 存在、`bin/imagekit.ts` 存在、`node` 可用；任一缺失只记录错误，不抛 500。
- 命令：`node bin/imagekit.ts render <scene.json> --out <week_dir>`，`cwd=imagekit_path`。
- 使用 `asyncio.create_subprocess_exec`，不经过 shell；单图超时 45 秒；失败/超时/未生成 PNG 都转成页面错误提示。
- 最多 2 个渲染子进程并发。
- 场景 JSON 写入对应周目录，便于排查。

### 5.3 缓存

- 两张图共用整个窗口的指标哈希；任一周指标变化都会使窗口缓存失效。
- 输出目录 `.cache.json` 记录每张图的哈希。
- 哈希相同且 PNG 存在时跳过渲染；数据变化或 PNG 缺失时重新渲染。
- `POST /visuals/refresh` 带 `force=true`，忽略缓存重新渲染两张图。
- 缓存只影响 PNG，不影响页面数据表。

### 5.4 输出目录

```text
output/visuals/
  2026-W49/
    window-combo.png / .svg / .json
    window-counts.png / .svg / .json
    .cache.json
```

两张窗口图放在最后一周目录。

## 6. 页面

- 路由：`GET /visuals`；导航「可视化」入口，安全模式与完整模式都显示。
- 顶部：周数下拉（3–12）、当前窗口最后一周、`重新生成` 按钮。
- 错误/提示：周数或周标签非法、imagekit 缺失、node 缺失、渲染失败都显示在页面顶部；页面继续显示数据表。
- 数据表：每周一行，列出体重、较上周、跑量、跑步次数、力量次数、上班行程、工作天数；缺失显示「未记录」。
- 图区：
  - 「体重 × 运动」：窗口 `combo` + 按周分组 `counts`。
- 「每周」：每块只显示周标签、日期范围和技术数字（体重、较上周、跑量、跑步次数、力量次数、上班行程、工作天数），不再生成单图。
- 图片通过 `GET /visuals/image/{相对路径}` 提供：
  - 只允许 `visuals.output_dir` 下的 `.png`；
  - `resolve()` 后必须仍在输出根内，拒绝 `..` 和符号链接逃逸；
  - 其他路径返回 404。

## 7. 安全

- 页面只读数据库；唯一写操作是输出目录中的场景/PNG/缓存。
- 不经过 shell；`node` 与 imagekit 路径来自配置，不接受前端传入。
- 场景 JSON 仅由后端生成，前端只传 `weeks`/`end`。
- `POST /visuals/refresh` 走现有 Host/Origin 校验。
- 导航入口不依赖隐藏；安全模式通过服务端路径白名单开放 `/visuals`。

## 8. 测试

- 转换器：窗口映射、`null` 缺口、按周分组 counts、两条序列颜色、计划只有两张图、哈希稳定。
- 渲染器：用假 harness（可执行脚本）模拟 node 生成 PNG，覆盖成功、缓存命中、强制刷新、imagekit 缺失、非零退出码；测试不运行真实 node。
- 路由：种子 W45–W49 数据，验证页面 200、周标签/关键数字、两张图 URL、渲染失败仍显示数据表、刷新 POST 带 force、图片路径校验、安全模式可访问。

## 9. 样张（W45–W49 真实指标）

以下两张 PNG 由本分支代码调用包含 `group` 模式的 imagekit 生成，提交在 `samples/weekly-visuals/`：

| 文件 | 场景 |
| --- | --- |
| `samples/weekly-visuals/window-combo.png` | 5 周体重 × 跑量 `combo` |
| `samples/weekly-visuals/window-counts.png` | 5 周按周分组训练次数 `counts.group` |

数据：体重 80.44 / 81.47 / 81.65 / 80.71 / 80.34 kg；跑量 14 / 12 / 20.6 / 11 / 23.3 km；跑步 2 / 2 / 3 / 2 / 3 次；力量 4 / 2 / 3 / 1 / 3 次。上班行程、工作天数在这份样张中未记录，页面按「未记录」显示。

## 10. 已知限制

- 首屏渲染两张图：本机实测 combo 约 4.6 秒、按周分组 counts 约 3.6 秒（中文字体匹配），两张并发渲染的墙钟约 4.6 秒；缓存命中后不再渲染。并发限制为 2。
- 依赖本机 Node 和 imagekit 的字体环境；缺少 CJK 字体时图中中文可能回退或告警（由 imagekit 报告）。
- `counts.group` 每周单序列值上限 60；超限时 imagekit 校验失败，页面退回数据表并提示，不篡改数字。
- 当前只支持 ISO 周；不处理 6/7/8 天自定义周期。
- 输出图片不自动清理；由用户或后续 `gc` 处理。
