# SVG 架构图生成规范与改造指南

> 版本：v1（2026-12-21）
> 用途：**直接发给负责修改 SVG 生成脚本项目的 AI Agent**。本文件提炼了“任务中心架构蓝图”系列图（4 张：总体架构、周期上卷、AI 原生层、实施路线）的生成要点，并给出可直接复用的 SVG 实例与改造清单。
> 读者：修改 SVG 生成脚本项目的 Agent（能读写代码、能运行渲染、能看到输出图）。

---

## 0. 给 AI Agent 的工作说明

### 0.1 先做什么

1. 读本文件全部；
2. 读目标项目的 README、入口脚本、依赖与现有输出；
3. 用现有脚本生成 1 张图，对比本文件的“黄金标准”截图，找出差距；
4. 按 §8 的改造清单逐项改代码；
5. 改完后**重新渲染**，并对照 §6 的自检清单逐项检查。

### 0.2 约束

- 不引入新的系统依赖（优先用项目已用语言/库；Python 可用 `pillow`/`cairosvg`/`playwright` 或直接写 SVG 文件，Node 可用 `sharp`）；
- 保持现有 CLI/API 兼容（能不改接口就不改；必须改时先给出迁移说明）；
- 改动要能复现：同一份输入 + 同一个脚本，输出应稳定；
- 中文排版优先：任何环境都要显式指定 CJK 字体回退；
- 交付时附上“改前/改后”对比图与自检结论。

### 0.3 必须回传的结果

- 改动的文件清单与理由；
- 一张或多张改后生成的 PNG；
- 按 §6 的自检清单逐项勾选结果；
- 遗留问题与建议。

---

## 1. 参考成图与可复现事实

4 张参考图（本仓库 `17-任务中心插件化AI化/`）：

- `架构蓝图.svg` / `.png`：总体架构（分层、内核、插件、边界）
- `周期上卷.svg` / `.png`：周期层级 + 归属决定
- `AI原生层.svg` / `.png`：调用方 → AI 网关 → Provider
- `实施路线.svg` / `.png`：P0–P5 阶段 + 验收

### 1.1 实际生成方式（参考）

- **SVG 是手写的**（不是 Mermaid / Graphviz / 程序化布局生成）；
- 转换命令（Node + sharp，sharp 位于 DSH 依赖内）：

```powershell
node -e "const sharp=require('C:/Users/Omar/AppData/Local/pi-node/current/node_modules/@deepseek-ai/dsh/node_modules/sharp'); sharp('xxx.svg').png().toFile('xxx.png');"
```

- 中文渲染验证过：`Microsoft YaHei` 在 SVG 里可被 sharp 正确渲染（字体回退链为 `Microsoft YaHei, PingFang SC, Noto Sans CJK SC, sans-serif`）。

> 手写适合一次性、强排版的图；**项目化以后应改为“数据 + 规则 + 布局参数”生成**，见 §7。

---

## 2. 核心原则（要改时先看这 8 条）

1. **一图一主题**：一张图只回答一个问题（“架构是什么” / “周期如何上卷” / “AI 怎么分层” / “路线是什么”）。不要把架构、时序、路线塞进同一张。
2. **固定宽度**：统一 `width=1240`（或 `1280`），`height` 随内容。宽度固定、比例统一，系列图摆在一起才整齐。
3. **留白与边距**：画布边距 ≥ 30px；模块之间留白 ≥ 20px；文字离边框 ≥ 12px。
4. **色彩做语义**：颜色不是装饰，而是层级/领域/风险；全局不超过 5–6 种主色，浅底 + 深字。
5. **字阶清晰**：标题 26–28 / 副标题 13–14 / 模块名 13–15 粗体 / 说明 11–12 常规 / 注释 10–12 灰。字号差≥2，确保一眼分层。
6. **对齐与单线纪律**：同一行/列对齐（等间距）；箭头尽量一路直线；不交叉。
7. **来源可追溯**：每个图表都应有标题、副标题（可注日期/版本/依据）；外部数据/文档在页脚注明。
8. **中文为先**：字体回退链、行高、换行、全角/半角混排都要考虑；英文标识放行内但不破坏对齐。

---

## 3. 画布与栅格

- 画布：`width=1240`（固定），`height` 以 20 为粒度，内容驱动；背景统一 `#f8fafc`。
- 边距：左/右 30–36；顶部标题区 60–80；底部留 ≥ 40。
- 栅格：8px 基线（坐标尽量取 8 的倍数）。
- 推荐尺寸：组件框高 44–72；行间距 16–24；块内标题与说明行距 20–22。
- 块宽：三列布局用 `(W - 2*margin - gaps) / 3`；六阶段路线用 ~190px/块。
- 模块间最小空隙：16；同列垂直间距：16–20；同组内边距：16–20。

---

## 4. 色彩系统（直接复用）

浅底 + 深字 + 语义色（参考 4 张图使用）：

| 语义 | 背景 | 描边 | 标题/文字 |
|---|---|---|---|
| 中性/内核 | `#f1f5f9` | `#cbd5e1` | `#0f172a` / `#475569` |
| 交互层 | `#eef2ff` | `#c7d2fe` | `#312e81` |
| AI/强调 | `#f5f3ff` | `#c4b5fd` / `#ddd6fe` | `#5b21b6` / `#6d28d9` |
| 开源/通用插件 | `#f0fdf4` | `#86efac` | `#14532d` / `#166534` |
| 个人/集成插件 | `#fffbeb` | `#fcd34d` | `#78350f` / `#92400e` |
| 周期/警示 | `#fef3c7` | `#f59e0b` | `#78350f` |
| 正文文字 | — | — | `#334155` |
| 次要文字 | — | — | `#64748b` |
| 画布背景 | `#f8fafc` | — | — |

规则：

- 同一语义在不同图里颜色保持一致；
- 背景与描边同色系，描边略深；
- 文字用深色；次要说明用灰（`#475569`/`#64748b`），不要用浅灰 `#cbd5e1`（对比度不够）；
- 强调用紫色系（AI）或橙/红（风险），不要用高饱和纯色；
- 图注与分组用不同底色区分，但不要超过 5 个色族。

---

## 5. 字体、文字与文本长度

| 用途 | 字号 | 字重 | 颜色 |
|---|---|---|---|
| 主标题 | 26–28 | 700 | `#0f172a` |
| 副标题/说明 | 13–14 | 400 | `#64748b` |
| 分组标题 | 13 | 700 | `#475569` |
| 模块名（主） | 13.5–15 | 700 | 语义深色 |
| 模块说明 | 11–12 | 400 | `#475569` / `#6d28d9` |
| 注释/图例 | 10.5–12 | 400 | `#64748b` |

字体回退：

```
Microsoft YaHei, PingFang SC, Noto Sans CJK SC, sans-serif
```

排版建议：

- 中文约 2 字符/汉字宽度（按字号估算），行内文字**单行**优先；
- 模块内说明 2 行以内；超过就换行或拆卡；
- 标题 1 行，副标题 1 行；不要把长句塞进小框；
- 框内文本用 `text-anchor="middle"` + 固定中心点 x（`cx = x + w/2`），手动选好 `y`；
- 若用自动换行：按 **字符数估算**（CJK≈1 宽单位，ASCII≈0.55），并留 10–15% 余量；
- 行距 ≥ 字号 × 1.4；
- 同层文本基线对齐，不要一高一低。

---

## 6. 组件库（直接抄）

### 6.1 预定义与阴影

```xml
<defs>
  <marker id="arrow" markerWidth="10" markerHeight="10" refX="9" refY="5" orient="auto-start-reverse">
    <path d="M0,0 L10,5 L0,10 z" fill="#64748b"/>
  </marker>
  <filter id="shadow" x="-10%" y="-10%" width="120%" height="120%">
    <feDropShadow dx="0" dy="3" stdDeviation="4" flood-color="#0f172a" flood-opacity="0.10"/>
  </filter>
</defs>
```

### 6.2 画布 + 标题 + 副标题

```xml
<rect width="1240" height="860" fill="#f8fafc"/>
<text x="36" y="46" font-size="28" font-weight="700" fill="#0f172a">Task Center 大架构蓝图 v1 · 2026-12-21</text>
<text x="36" y="72" font-size="14" fill="#64748b">内核 + 可卸载插件 + 周期领域 + AI 子系统（AI 默认开启）· 只做规划，不含实现</text>
```

### 6.3 分组容器（带阴影 + 小标题）

```xml
<g filter="url(#shadow)">
  <rect x="30" y="190" width="1180" height="236" rx="16" fill="#ffffff" stroke="#94a3b8" stroke-width="1.4"/>
  <text x="50" y="220" font-size="13" font-weight="700" fill="#475569">内核 Kernel（稳定 SPI，不 import 插件）</text>
  <!-- 内部模块 -->
</g>
```

要点：容器 `rx=14–16`；内部子卡片 `rx=9–10`；分组标题放在左上角，字号 13、加粗、灰；容器保持浅描边，避免抢镜。

### 6.4 子模块卡片（标题 + 说明 2 行）

```xml
<rect x="50" y="236" width="175" height="72" rx="10" fill="#f1f5f9" stroke="#cbd5e1"/>
<text x="137" y="260" font-size="14" text-anchor="middle" fill="#0f172a" font-weight="700">Job 运行时</text>
<text x="137" y="280" font-size="11.5" text-anchor="middle" fill="#475569">handler 注册 · 队列</text>
<text x="137" y="296" font-size="11.5" text-anchor="middle" fill="#475569">并发 · 超时 · 重试</text>
```

要点：所有文字 `x = 框中心`；标题 `y = 框顶 + 24–28`；说明行距 16–18；高度固定 72（或 56/64）便于网格。

### 6.5 带箭头连接

```xml
<line x1="440" y1="356" x2="492" y2="356" stroke="#6d28d9" stroke-width="2" marker-end="url(#arrow)"/>
```

要点：直线、水平/垂直优先；起点与终点落在框边缘；箭头宽度 2；不要穿过文字。

### 6.6 流程行（“A → B → C”型）

```xml
<rect x="430" y="122" width="360" height="44" rx="9" fill="#fef3c7" stroke="#f59e0b"/>
<text x="610" y="149" font-size="15" text-anchor="middle" fill="#78350f" font-weight="700">多年块：3 / 4 / 5 年（用户选）</text>
```

要点：同一列相同宽高；垂直堆叠用同一个 `x` 和 `width`，间距 16–20；箭头放在框之间、指向“上卷方向”。

### 6.7 数据/阶段卡片（左列清单）

```xml
<text x="60" y="178" font-size="12" fill="#334155">• 周日起：AI 预备周复盘草稿</text>
```

要点：用真实圆点 `•` 做列表；行距 22；左边距 20；不要用 `-`，不要用项目符号图片。

### 6.8 页脚注释

```xml
<text x="36" y="750" font-size="12" fill="#64748b">关系：Web/CLI/API → 内核 → 插件（事件/贡献点双向）· 内核 AI 网关向上供使用方、向下接 Provider</text>
```

要点：2–4 行、12 号、灰；每行一件事；可作为“怎么读这张图”的导读。

---

## 7. 从手写到脚本：输入数据模型 + 布局规则

### 7.1 数据模型

做一个“图定义”而不是直接拼 SVG 字符串。推荐结构（Python dict / JSON / TOML 均可）：

```json
{
  "title": "Task Center 大架构蓝图 v1",
  "subtitle": "内核 + 可卸载插件 + 周期领域 + AI 子系统",
  "width": 1240,
  "sections": [
    {
      "id": "interaction",
      "title": "交互层",
      "style": "interaction",
      "x": 30, "y": 96, "w": 1180, "h": 74,
      "layout": "row",
      "items": [
        { "label": "Web UI", "desc": "周期视图 · 复盘编辑器 · 收件箱 · 助手" },
        { "label": "HTTP API /api/v1", "desc": "插件贡献路由" },
        { "label": "CLI", "desc": "task-center ..." }
      ]
    },
    {
      "id": "kernel",
      "title": "内核 Kernel（稳定 SPI，不 import 插件）",
      "style": "neutral",
      "x": 30, "y": 190, "w": 1180,
      "layout": "row",
      "items": [
        { "label": "配置 · 时区", "desc": ["插件清单/加载/启停", "失败隔离"] },
        { "label": "Job 运行时", "desc": ["handler 注册 · 队列", "并发 · 超时 · 重试"] }
      ]
    }
  ],
  "connectors": [
    { "from": "interaction", "to": "kernel", "kind": "down" },
    { "from": "automation", "to": "kernel", "kind": "up", "label": "event" }
  ],
  "notes": ["关系：Web/CLI/API → 内核 → 插件"]
}
```

### 7.2 布局规则（可直接实现的）

1. **分区域（section）**：先定义框（x/y/w/h），再往内排 item；区域之间用垂直间距串联。
2. **等分**：`item_w = (section_w - 2*padding - (n-1)*gap) / n`；`item_h` 固定（如 72）。
3. **自动高度**：`section_h = padding_top + heading_h + item_h + padding_bottom`；让使用者只写内容，高度自动算。
4. **自动换行**：`wrap_text(text, max_px, font_px, cjk_weight)`，按宽度折行；避免固定写死 `\n`。
5. **连接器**：优先直线（同轴水平/垂直）→ 必要时折线（L 型）→ 最后才曲线；箭头不穿文字；跨区连接从区域边缘出。
6. **文字中心**：`text_anchor="middle"`、`x=cx`；列表左对齐用 `x = left + 20`。
7. **行高**：`line_h = max(16, font_px * 1.4)`；多行文本用同一个 `x`，`y` 递增 `line_h`。
8. **颜色只引用语义 key**：`style: "interaction" | "neutral" | "ai" | "open" | "personal" | "period"` → 查表得到 fill/stroke/title/desc；不要在内容里硬编码颜色。
9. **Z 顺序**：背景 → section → item → connector → label → footer；阴影只挂在 section 上，子卡片不挂，避免层层阴影变脏。
10. **稳定性**：先排序/校验（同一 section item 数量相同才等分；多了包到第二行）；不依赖随机数/map 顺序。

### 7.3 最小伪代码

```python
CANVAS_W = 1240
SIDES = {"margin": 30, "gap": 20, "pad": 16, "item_h": 72, "head_h": 28}


def render(doc):
    svg = [header(doc)]
    y = doc["top"]
    for sec in doc["sections"]:
        sec_h = SIDES["head_h"] + SIDES["item_h"] + 2 * SIDES["pad"]
        n = len(sec["items"])
        item_w = (CANVAS_W - 2 * SIDES["margin"] - (n - 1) * SIDES["gap"]) / n
        x0 = SIDES["margin"] + SIDES["pad"]
        for i, it in enumerate(sec["items"]):
            x = x0 + i * (item_w + SIDES["gap"])
            # 标题：cx 居中，y = y + head_h + pad + 24
            # 说明：逐行，y += 18
            svg.append(item(x, y + SIDES["head_h"], item_w, SIDES["item_h"], it))
        y += sec_h + SIDES["gap"]
    svg.append(connectors(doc["connectors"]))
    svg.append(footer(doc))
    return "\n".join(svg)
```

---

## 8. 渲染与自检流程

1. 写/生成 `.svg`；
2. 渲染为 PNG（sharp / cairosvg / rsvg-convert / playwright 任选，固定一个）；
3. **必须看图**：打开 PNG，检查以下清单；发现问题回到 SVG 修，再渲染；
4. 交付：SVG + PNG + 自检记录。

渲染命令（Node + sharp，路径按实际调整）：

```powershell
node -e "const sharp=require('<sharp-path>'); sharp('out.svg').png({density:144}).toFile('out.png');"
```

Python 备选：`cairosvg`（`cairosvg.svg2png(url=..., write_to=...)`）或 `rsvg-convert out.svg -o out.png`。

### 自检清单（逐项打勾）

- [ ] 标题、副标题齐全，日期/版本/依据可追溯；
- [ ] 中文正常显示，无豆腐块/方框；
- [ ] 文字没有溢出框、没有互相重叠、没有被箭头穿过；
- [ ] 所有模块按网格对齐，同列等宽，间距一致；
- [ ] 箭头方向正确、连接正确，未穿过文字；
- [ ] 颜色符合语义，同一语义前后一致；不超过 5–6 色族；
- [ ] 字阶层次明显（标题/模块/说明/注释至少 3 级）；
- [ ] 无空洞（大块空白）也无拥挤（<12px 边距）；
- [ ] 关键结论能一眼看到（层级、分组、顺序）；
- [ ] 有页脚导读或图例说明“怎么读”；
- [ ] 与上一版（或参考图）并排看，风格、字号、配色一致。

---

## 9. 完整示例

以下是一个**完整、可直接渲染**的 SVG（≈ 架构蓝图图的简化版），可作为黄金样例：

```xml
<svg xmlns="http://www.w3.org/2000/svg" width="1240" height="420" viewBox="0 0 1240 420" font-family="Microsoft YaHei, PingFang SC, Noto Sans CJK SC, sans-serif">
  <defs>
    <marker id="arrow" markerWidth="10" markerHeight="10" refX="9" refY="5" orient="auto-start-reverse">
      <path d="M0,0 L10,5 L0,10 z" fill="#64748b"/>
    </marker>
    <filter id="shadow" x="-10%" y="-10%" width="120%" height="120%">
      <feDropShadow dx="0" dy="3" stdDeviation="4" flood-color="#0f172a" flood-opacity="0.10"/>
    </filter>
  </defs>

  <rect width="1240" height="420" fill="#f8fafc"/>
  <text x="36" y="46" font-size="28" font-weight="700" fill="#0f172a">示例：三层架构</text>
  <text x="36" y="72" font-size="14" fill="#64748b">交互层 → 内核 SPI → 插件（事件 / 贡献点）</text>

  <g filter="url(#shadow)">
    <rect x="30" y="96" width="1180" height="74" rx="14" fill="#ffffff" stroke="#cbd5e1"/>
    <text x="50" y="124" font-size="13" font-weight="700" fill="#475569">交互层</text>
    <rect x="160" y="108" width="300" height="50" rx="10" fill="#eef2ff" stroke="#c7d2fe"/>
    <text x="310" y="130" font-size="15" text-anchor="middle" fill="#312e81" font-weight="700">Web UI</text>
    <text x="310" y="148" font-size="11.5" text-anchor="middle" fill="#475569">周期视图 · 复盘 · 收件箱</text>
    <rect x="480" y="108" width="230" height="50" rx="10" fill="#eef2ff" stroke="#c7d2fe"/>
    <text x="595" y="130" font-size="15" text-anchor="middle" fill="#312e81" font-weight="700">CLI</text>
    <text x="595" y="148" font-size="11.5" text-anchor="middle" fill="#475569">task-center ...</text>
  </g>

  <line x1="620" y1="170" x2="620" y2="188" stroke="#64748b" stroke-width="2" marker-end="url(#arrow)"/>

  <g filter="url(#shadow)">
    <rect x="30" y="190" width="1180" height="120" rx="16" fill="#ffffff" stroke="#94a3b8" stroke-width="1.4"/>
    <text x="50" y="220" font-size="13" font-weight="700" fill="#475569">内核 Kernel</text>
    <rect x="50" y="236" width="175" height="60" rx="10" fill="#f1f5f9" stroke="#cbd5e1"/>
    <text x="137" y="260" font-size="14" text-anchor="middle" fill="#0f172a" font-weight="700">配置 · 时区</text>
    <text x="137" y="280" font-size="11.5" text-anchor="middle" fill="#475569">插件加载 / 启停</text>
    <rect x="245" y="236" width="175" height="60" rx="10" fill="#f1f5f9" stroke="#cbd5e1"/>
    <text x="332" y="260" font-size="14" text-anchor="middle" fill="#0f172a" font-weight="700">Job 运行时</text>
    <text x="332" y="280" font-size="11.5" text-anchor="middle" fill="#475569">队列 / 超时 / 重试</text>
    <rect x="440" y="236" width="175" height="60" rx="10" fill="#f1f5f9" stroke="#cbd5e1"/>
    <text x="527" y="260" font-size="14" text-anchor="middle" fill="#0f172a" font-weight="700">事件总线</text>
    <text x="527" y="280" font-size="11.5" text-anchor="middle" fill="#475569">提交后分发 · 幂等</text>
  </g>

  <line x1="620" y1="310" x2="620" y2="330" stroke="#64748b" stroke-width="2" marker-end="url(#arrow)"/>

  <g filter="url(#shadow)">
    <rect x="30" y="330" width="1180" height="60" rx="12" fill="#ffffff" stroke="#cbd5e1"/>
    <text x="50" y="356" font-size="13" font-weight="700" fill="#475569">插件</text>
    <rect x="160" y="342" width="240" height="36" rx="8" fill="#f0fdf4" stroke="#86efac"/>
    <text x="280" y="365" font-size="12.5" text-anchor="middle" fill="#14532d" font-weight="700">automation</text>
    <rect x="410" y="342" width="240" height="36" rx="8" fill="#f0fdf4" stroke="#86efac"/>
    <text x="530" y="365" font-size="12.5" text-anchor="middle" fill="#14532d" font-weight="700">capture</text>
    <rect x="660" y="342" width="240" height="36" rx="8" fill="#f0fdf4" stroke="#86efac"/>
    <text x="780" y="365" font-size="12.5" text-anchor="middle" fill="#14532d" font-weight="700">review</text>
    <rect x="910" y="342" width="240" height="36" rx="8" fill="#fffbeb" stroke="#fcd34d"/>
    <text x="1030" y="365" font-size="12.5" text-anchor="middle" fill="#78350f" font-weight="700">garmin（可选）</text>
  </g>
</svg>
```

> 注：上例 `marker-end` 的清晰度取决于渲染器；若箭头显示不理想，改用显式 `<path d="M620,310 L612,302 L628,302 Z" fill="#64748b"/>` 画三角，可跨渲染器一致。

渲染检查：中文可读、三行等宽卡、箭头不穿字、颜色语义一致。

---

## 10. 确定性指南（脚本如何不踩坑）

- **坐标必须落网格**：`x` / `y` 取整数，相差常量（间距/内边距）固定；
- **箭头长度固定**（例如 36px：`y1 = box_bottom + 4`、`y2 = next_top - 8`）；不要时大时小；
- **不要自动“fit”到内容**，先定义尺寸再画；
- **文字宽度估算**给 10–15% 余量，宁可框宽一点；
- **字体回退链写死**；不要依赖系统默认；
- **每次渲染只变一个因素**，便于定位；
- **两份 SVG 对比**用 `diff`；PNG 对比可并排看；
- **同一组图，共用一套样式表**（颜色/字号/圆角/间距常量抽出来）。

---

## 11. 常见错误对照表

| 错误现象 | 原因 | 正确做法 |
|---|---|---|
| 文字溢出框 | 没按宽度估算、字体过小、字数过多 | 估算宽度留 15% 余量；或缩字号/加宽 |
| 中文显示成方框 | 缺 CJK 字体或没写回退链 | 写 `Microsoft YaHei, PingFang SC, Noto Sans CJK SC, sans-serif` |
| 元素重叠 | 未定义固定高度/间距 | 统一 `item_h` + `gap`，自动高度 |
| 箭头穿字 | 连接器按连线画，未避让 | 连接器从框边缘出发；必要时手动指定折线 |
| 阴影脏/糊 | 子卡片也加了阴影、多层叠加 | 只给分组容器加阴影；子卡片不加深 |
| 颜色乱 | 硬编码颜色 | 语义表映射；同一语义同色 |
| 间距不齐 | 每个块单独写坐标 | 网格/等分公式 |
| 字号没层次 | 只用 1–2 个字号 | 至少 3 级：标题/模块/说明 |
| 文字基线不齐 | 不同 `y` 随意写 | 基线 = 框内固定偏移；多行按行距递增 |
| 对齐不齐 | `text-anchor` 混用 | 标题居中、说明居中；列左对齐用 left+pad |
| 中文换行错 | 按空格分词 | 按字符估算换行（CJK 1 单位，ASCII 0.55） |
| 页面拉太长 | section 高度固定成 860 但内容多 | 高度由内容计算；`y` 动态累加 |

---

## 12. 改造清单（按优先级）

### P0（决定“像不像”的）

- [ ] 统一画布宽度与边距、背景色（`1240` / `margin 30` / `#f8fafc`）；
- [ ] 建立语义配色表并全局复用；
- [ ] 建立字号/行高常量（标题 28、分组 13、模块 14、说明 11.5）；
- [ ] CJK 字体回退链写进每个 SVG；
- [ ] 固定模块尺寸与间距（item_h 72 / gap 20 / pad 16）；
- [ ] 标题 + 副标题 + 页脚三件套。

### P1（决定“整不整齐”的）

- [ ] 等分布局公式 + 自动高度；
- [ ] 文字宽度估算与自动换行（CJK 权重）；
- [ ] 连接器直线优先，箭头标记；
- [ ] 阴影只加在分组容器；
- [ ] 渲染 + 看图自检流程（§8）；
- [ ] 中文字体在渲染环境可用性检查（缺字体时报警/给回退）。

### P2（决定“可维护、可复现”的）

- [ ] 图定义数据模型（section/item/connector/notes）与校验；
- [ ] 颜色/尺寸/字体全部配置化（theme 文件）；
- [ ] 确定性输出（无随机、无时间戳进图，除非显式版本号）；
- [ ] 输出 SVG + PNG，并提供并排对比工具；
- [ ] 单元测试：布局不重叠、文字不溢出（按估算宽度）、尺寸在画布内。

### P3（锦上添花）

- [ ] 多主题（light/dark）与高 DPI 输出；
- [ ] 折线/曲线连接器、自动避让；
- [ ] 图例自动生成；
- [ ] 与文档/CI 集成（markdown 引用、PR 自动出图）。

---

## 13. 验收标准（用这 4 张图的水平对照）

- 生成的图**和本仓库 4 张参考图并排放**，第一眼像同一套视觉系统（配色、字号层次、圆角、阴影强度、留白）；
- 随机抽 3 个节点读图：不需要解释就能说出“这是一张什么图、有几层、每层是什么、怎么读箭头”；
- 中文无豆腐块；无溢出/重叠；箭头不穿字；
- 同一份输入多次渲染，PNG 像素一致（确定性）；
- 新增一个节点只需改数据、不改布局代码。

---

## 14. 给 Agent 的启动提示词（可直接复制）

```text
你的任务：按仓库里的《SVG 架构图生成规范与改造指南》改造本项目的 SVG 生成脚本。
要求：
1. 先读指南全文、项目 README、入口脚本与依赖；
2. 用现有脚本生成一张图作为基线；
3. 按指南 §12 的 P0→P1→P2 逐项改造（Theme、布局、字体回退、连接器、渲染与自检）；
4. 引入 §7 的数据模型，让“加一个节点只需改数据”；
5. 每改完一项重新渲染并对照 §8 自检清单检查；
6. 最后给出：改动文件清单、改前/改后对比图、自检结果、遗留问题；
7. 不要引入新的系统依赖；保持现有 CLI/API 兼容；找不到信息就提问，不要臆造。
```

---

## 附：术语与单位

| 术语 | 含义 |
|---|---|
| section | 分组容器（带标题、阴影、浅描边） |
| item | 容器内子模块（标题 + 0–2 行说明） |
| connector | 连接器/箭头 |
| theme | 语义配色/字号/尺寸常量表 |
| baseline | 文本基线 y 坐标 |
| gutter | 列间距 |
| margin | 画布边距 |
| pad | 容器内边距 |
