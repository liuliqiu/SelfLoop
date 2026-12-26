# 前端交互规范（SSR + 渐进增强）

本规范约束 SelfLoop 的 Web 页面交互实现（Jinja2 + 原生 JS，无 Node 构建链）。新页面与交互改造默认遵循本规范；与 `docs/08-development.md` 的安全/分层约定冲突时，以更严格者为准。

## 1. 首屏 SSR + 渐进增强

- 首屏由服务端完整渲染（Jinja2）；无 JS 时页面必须仍可通过真实表单（`method=post` / `method=get`）和真实链接完成主要操作。
- 不使用内联 `<script>`、`onclick`/`onchange` 等内联事件；交互脚本使用 `/static/*.js` 外部文件（CSP 允许 `script-src 'self'`）。
- 表单逐步增强：例如总结页周期下拉默认由 `<form method="get">` 提交；增强后用 `change` 事件同页加载，选择按钮只放在 `<noscript>` 中作为无 JS 回退。
- 链接保留真实 `href`（可新标签打开/复制），JS 拦截只在同页交互确实改善体验时使用，并尊重修饰键（Ctrl/Cmd/Shift/Alt）与中键。

## 2. 同页优先

- 周期/标签/筛选/周期类型等视图切换优先局部 `fetch` 获取 HTML 片段并替换局部 DOM 区域，不整页刷新。
- 局部片段由服务端模板渲染（与首屏共享同一部分模板），不要在前端用字符串拼接业务 HTML。
- 替换区域要有稳定容器 id/`data-*` 标识（例如 `#summary-panel-region`、`#planner-workspace`）。
- 调用方保留滚动位置（`window.scrollY` 等），避免局部切换导致页面跳动。
- 局部端点保持与整页一致的 owner/只读/错误语义，返回可识别的片段结构。

## 3. URL 状态可恢复

- 可恢复的视图状态写入 URL query 或 hash；刷新、分享、浏览器前进/后退必须恢复同一位置。
- hash 格式由页面模块约定并保持稳定，例如：
  - 周计划：`#week=2026-W51&tag=work`
  - 周期总结：`#kind=week&key=2026-W51`
- 使用 `history.pushState` / `replaceState` 更新 URL；监听 `popstate` 与 `hashchange` 恢复状态。`pushState` 用于新导航，`replaceState` 用于首屏规范化。
- 兼容旧 query URL（如 `/periods/summaries?kind=week&key=2026-W51`）；增强脚本可规范化到 hash，但旧链接必须仍能 SSR 出正确内容。
- 局部请求失败时回退到完整页面 URL（同时携带 query 与 hash），不要留下半更新的页面。

## 4. 弹窗规范

- 优先使用原生 `<dialog>` + 现有 `.modal` 结构（`.modal-head` / `.modal-body` / `.modal-foot`）。
- 统一使用 `data-dialog-open="<dialog-id>"` 打开、`data-close-dialog` 关闭；按钮提供 `aria-haspopup="dialog"`、`aria-controls`，弹窗提供 `aria-labelledby` 或 `aria-label`。
- 支持 Esc 取消、点击遮罩关闭、关闭/取消按钮；打开时锁定 `body.dialog-open` 并把焦点移到首个可输入控件。
- 动态替换 DOM 后必须重新初始化新插入的弹窗，或使用事件委托；不要假设首屏 `DOMContentLoaded` 时存在全部弹窗。可复用 `window.TCSummaryDialog.init(root)` 一类显式初始化入口。
- 写操作编辑表单保留 CSRF hidden input、`method=post` 与真实 `action`；弹窗只是展示方式，不替代服务端校验。

## 4.1 复盘材料与列表展开

- 复盘页材料默认按标签/内容分组并保持紧凑（卡片 + 关联数量/未关联材料摘要），不把全部原始明细铺在首屏；材料缺口/待补充重点置于材料栏顶部显眼位置；草稿标题行提供「卡片/内容」切换与「保存为静态总结」按钮，点击打开候选勾选弹窗（无 JS 用 `?save=1` 打开）。
- 点击卡片或材料行使用 `data-dialog-open` 打开原生 `<dialog>` 查看完整内容、关联材料、原对象链接；写操作（如调整材料关联）保留 CSRF 与真实 `method=post` 表单，只读空间不渲染写控件；关联列表显示 `linked_by`（显式/自动/手动）来源徽标。
- AI 材料汇总作为复盘对话首条 AI 消息呈现（AI 可用时完全 AI 生成；规则 fallback 仅在 AI 不可用时显示「规则生成」）；原始材料细节收在弹窗里。
- 「需要补充的重点」每条显示类型（意图确认/需要决策/矛盾异常/材料覆盖）、简短问题与可选一句原因；`coverage` 仅作覆盖提示、不渲染操作按钮。「现在补充」增强模式下聚焦对话输入框并预填该问题（隐藏 `gap_index` 随消息提交后标记 `now`），无 JS 仍提交真实缺口表单；「下周期加强」保持记录到候选项。
- 材料相对上次快照 revision 变化或输出过期时，讨论区顶部显示 `data-material-stale-notice` 提示（旧汇总/草稿/缺口标「基于旧材料」并保留历史）；草稿可写时标题栏显示「重新汇总材料」表单按钮（`data-regenerate-material-summary`，POST `/periods/{kind}/{key}/review/summary/regenerate`，CSRF/owner 规则同其他写表单），仅替换材料汇总消息、保留对话与草稿。

## 5. 局部刷新与反馈

- 局部加载期间给替换区域设置 `aria-busy="true"` 与轻量 loading 样式/文案，完成后清除。
- 成功/失败要有明确反馈：内联 alert 或 toast；错误消息写明可执行的下一步。
- 写操作成功后采用明确的完整重定向（如 303 回目标页面并带 notice）或同页局部更新；不要静默失败。
- 避免重复请求：同一目标切换去重/中止旧请求（`AbortController` + 序号），防止快速切换时旧响应覆盖新状态。

## 6. 安全与可访问性

- 写请求沿用 CSRF、Origin/Host 校验与 owner/只读空间校验；只读空间不渲染写操作控件。
- 用户内容仅通过 Jinja 自动转义或 `textContent` 输出；禁止前端拼接未转义 HTML；Markdown 使用共享安全渲染器。
- 链接/按钮使用语义化元素与可读文本；状态区域提供 `aria-live`（谨慎使用）或明确标题；图标按钮提供 `aria-label`。
- 不把 token/密钥写入 URL、页面脚本或日志。

## 7. 测试约定

- 页面测试覆盖：首屏 SSR 内容、无内联脚本（`onclick=` 不出现）、真实回退表单/链接、局部端点各状态（有数据/空态/错误/只读空间）。
- 交互脚本测试至少检查关键行为 token：`change`、`fetch(`、局部端点路径、hash 读写（`pushState`/`replaceState`/`parseHash`）、`popstate`/`hashchange`、弹窗初始化与 `data-*` 钩子。
- 弹窗/编辑流程覆盖：按钮、`<dialog>`、表单、CSRF 缺失 403、保存后提示与历史记录。
- 局部端点测试确认返回片段（非整页）、只读空间无写控件、错误码/错误文案正确。
- 页面/模板变更后运行 `ruff check`、`ruff format --check`、`mypy src scripts` 与相关单元/API 测试。
