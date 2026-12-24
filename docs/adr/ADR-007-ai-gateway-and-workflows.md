# ADR-007：AI Gateway 与 AI 原生工作流

- 状态：已接受并落地（P4A + P4B）
- 日期：2026-12-22
- 相关：[ADR-001](ADR-001-domain-boundaries.md)、[ADR-002](ADR-002-plugin-spi-and-contributions.md)、[ADR-003](ADR-003-boundary-decisions-and-rollup.md)、[ADR-005](ADR-005-identity-auth-and-agent-spaces.md)、[docs/ai-gateway.md](../ai-gateway.md)、[PRIVACY.md](../../PRIVACY.md)、[SECURITY.md](../../SECURITY.md)

## 1. 背景

SelfLoop 把 AI 作为可选但默认开启的引擎接入「意图 → 捕获 → 计划 → 执行 → 产出 → 复盘 → 上卷」闭环（决定 D4）。P1/P3A 之前，AI 调用散落在 `services/planner_summaries.py` / `ai.py` 中，没有统一 profile、预算、提示词版本、工具权限、结构化降级与调用审计。P4A 需要把这些能力收敛为内核服务 `task_center.ai_gateway`，P4B 在其上实现 AI 原生工作流，同时保证**人写字段不被 AI 静默改写**、外部内容按不可信输入处理、无 key/关闭时优雅降级。

## 2. 决策

### 2.1 内核分层与模块

| 模块 | 职责 |
| --- | --- |
| `task_center.ai_gateway` | `AIGateway`：profile 路由、prompt 渲染、context 合并、预算/限流/重试/超时、结构化结果 `AIResult`、工具执行、审计写入与查询 |
| `task_center.ai_provider` | `AIProvider` 协议、`OpenAICompatibleProvider`（stdlib `urllib`，可注入 transport）、`MockProvider`（`provider="mock"`，离线/测试）、token/费用估算 |
| `task_center.prompt_registry` | `PromptRegistry`：带 `id`/`version` 的提示词模板（内置 6 个：`review.draft`、`review.coach`、`rollup.draft`、`capture.classify`、`plan.suggest`、`maintenance.scan`），支持插件 `register_prompt` 与版本化 |
| `task_center.tool_registry` | `ToolRegistry`：JSON schema 校验 + `read`/`write` 权限 + `requires_confirmation` + 审计；内置只读工具 `list_periods`、`get_review`、`get_captures` |
| `task_center.context_builder` | `ContextBuilder`：最小必要、带来源引用、按信任级别（`facts`/`user_text`/`ai_generated`/`untrusted`）标记；untrusted 包裹隔离并清洗控制字符/嵌入分隔符；对抗性脱敏（sk-/Bearer/密码等）；超预算按优先级丢弃并记录 `truncated`/`dropped` |
| `task_center.ai_schema` | 结构化输出 JSON schema 校验（`response_schema`），不合规可回退 |
| `task_center.services.ai_workflows` | P4B 工作流：周复盘预备、陪练、上卷草稿、捕获分类、计划建议、维护扫描、反馈（issue #13 起为实现兼容门面的包：`weekly`/`coach`/`rollup_draft`/`capture`/`plan`/`maintenance`/`feedback`/`_common`，原 import 路径不变） |

配置只含 provider/profile 名称与环境变量名（`api_key_env`、可选 `base_url_env`），**不保存任何密钥**。

**设置中心「模型」Tab（issue #5）**：admin-only `/settings/models` 可查看状态（`disabled/unconfigured/missing_key/ready`、默认 profile、key 是否可用、启用/预算/限流）并编辑全局设置与 profiles（provider/base_url/model/api_key_env/timeout/max tokens/temperature/retries/单价/预算；名称 `[A-Za-z0-9_-]+`；内置 `default` 不可删，当前默认 profile 先切换默认再删）。保存写入 `<data_dir>/ai-config.json`（原子写；只含非密钥字段与 `api_key_env` 名称），并**热生效**：更新 `app.state.tc.config.ai`、运行中 AI Gateway，`/api/v1/ai/status`、`/api/v1/ai/profiles`、`/settings/models` 立即反映，无需重启。优先级 **`ai-config.json` > `task-center.toml [ai]`**（state `profiles` 为完整快照，可删除 TOML profile），**环境变量（`TASK_CENTER_AI_ENABLED=false` 应急开关 / `TASK_CENTER_AI_MODEL` 等覆盖）仍最高优先**；密钥只从环境变量读取，不落盘、不回显；损坏/非 dict 的 `ai-config.json` 容忍并回退 TOML。启用 AI 时 openai profile 的 model 非空、base_url 为 http(s)、api_key_env 非空；校验失败 400 且不写盘/不改运行配置。

### 2.2 Provider 与 Profile

- `AIGateway.invoke(prompt_id, variables, *, context, profile, profile_override, tools, response_schema, owner_id, actor_id, db, fallback, confirm, ...)` 返回结构化 `AIResult`，**不因预期失败抛异常**；`status ∈ {ok, error, disabled, unavailable, fallback}`，附带 `error_kind`、`prompt_id/prompt_version`、`profile/provider/model`、usage/费用估算、`source_ids/refs`、`audit_id`、`ai_generated` 元数据。
- `[ai]` 旧字段继续兼容并作为 `default` profile 的基底；`[ai.profiles.<name>]` 可覆盖 `provider/base_url/base_url_env/model/api_key_env/timeout_seconds/max_output_tokens/temperature/input_cost_per_1k/output_cost_per_1k/budget_usd/max_retries`；`default_profile` 指向默认 profile。未知 profile 返回结构化 `error_kind=unknown_profile`。
- provider：`openai`（OpenAI-compatible `/chat/completions`）与 `mock`（测试/离线，无需 key、不访问网络）。测试通过注入 mock provider/transport 或 `provider="mock"`，**从不发起真实网络调用**。

### 2.3 审计、预算与限流

- 每次调用写入 `ai_invocations`（owner 维度）：`prompt_id/version`、`profile/provider/model`、`status/error_kind/error`、`input_tokens/output_tokens/cost_usd`、`latency_ms`、`source_refs`、`actor_id`、`created_at`。**不存储原始 prompt/response 文本**；审计仅供 owner 查询与删除（`task-center ai invocations`、`ai purge --yes`、`GET/DELETE /api/v1/ai/invocations`、`/ai/audit` 页面）。
- 预算：按 owner 累计已花费（`ok`/`fallback` 记录）对比 `[ai].budget_usd` 或 profile `budget_usd`（0 = 不限制），调用前按输入估算 + `max_output_tokens` 预留判断，超限返回 `error_kind=budget_exceeded` 且不调用 provider。
- 限流：按 owner 每分钟计数（`rate_limit_per_minute`，0 = 不限制），超限返回 `error_kind=rate_limited`。
- 重试/超时：`max_retries` 仅对可重试 provider 错误；`timeout_seconds` 包裹调用；超时/网络/解析错误均结构化返回，可通过 `fallback` 参数回退。
- `tool_registry.execute_tool` 对 write 工具要求确认/显式 opt-in，并记录审计；工具只通过公开服务接口读写并带 `owner_id`/`actor_id`。

### 2.4 默认开启与应急关闭（D4）

- AI Gateway **默认开启**（`[ai].enabled` 默认 `true`），但**未配置 `model` 或缺少 API key 时不外发请求**：状态为 `unconfigured`/`missing_key`，调用返回 `status=unavailable`。
- 应急关闭：`[ai].enabled = false` 或 `TASK_CENTER_AI_ENABLED=false`，在解析 provider 前短路，返回 `status=disabled`（仍记审计、不产生费用），所有工作流降级到规则/人工路径。
- 可观测：`task-center ai status|prompts|tools|invocations|purge`、`GET /api/v1/ai/status|profiles|invocations`、`task-center doctor` 与 `/ai/audit` 页面展示 enabled/state/profile/key 可用性（不泄露 key）。

### 2.5 AI 原生工作流（P4B）与人写保护

| 工作流 | 入口（页面/API/CLI） | 写入策略与降级 |
| --- | --- | --- |
| 周复盘预备 | `/periods` 周卡片「预备复盘」、`POST /api/v1/periods/{id}/ai/prepare`、`POST /api/v1/reviews/{ref}/ai/prepare`、`POST /api/v1/periods/{id}/ai/weekly-draft`、`task-center review prepare` | 生成独立 `review.ai_meta.ai_draft`（状态 `pending/accepted/ignored`），不触碰任何人写字段；AI 不可用时回退规则草稿（`fallback=true`、`rule_draft=true`），人工采纳才写人写字段 |
| 输出陪练 | 复盘页陪练、`POST /api/v1/reviews/{id}/ai/coach` | 对话存入 `review.ai_meta.coach_messages`，**从不写 `output_text`**；不可用时返回结构化 `disabled/unavailable`，不阻塞人工复盘 |
| 上卷草稿 | 周期上卷页、`POST /api/v1/periods/{id}/ai/rollup`、`POST /periods/{kind}/{key}/rollup` | 只汇总**已确认**子复盘；覆盖率/缺口与来源写入 `ai_meta`；已确认父复盘不自动覆盖（需 `force` 显式确认）；AI 不可用回退规则草稿 |
| 捕获整理 | 收件箱页 AI 分类、`POST /api/v1/captures/ai/classify`、`POST /api/v1/captures/{id}/ai/suggestion`、`/capture/ai/classify` | 只写建议到 `capture.meta`/`ai_suggestions`，**不自动归档/删除/合并**；人工 accept/ignore 决定 |
| 计划建议 | 周期复盘页、`POST /api/v1/periods/{id}/ai/plan-suggest`、`adopt|ignore` | 建议存入 `ai_suggestions`；只有显式人工 `adopt` 才创建 `PlanItem` |
| 维护扫描 | 周首页维护提醒、`POST /api/v1/ai/maintenance/scan` | 纯建议（缺复盘/陈旧内容/重复链接等），不改不删任何业务数据 |
| 反馈 | `/ai/audit` 页面、`GET|POST /api/v1/ai/feedback` | `useful`/`not_useful` 记录在 `ai_feedback`，关联 invocation/目标 |

通用保证：

- 所有 AI 输出带 `ai_generated` 元数据（prompt id/version、model、provider、时间、source_ids、usage/cost、invocation id）；人写字段（`intent`/`input_summary`/`output_text`/`change_did`/`change_self`/`next_steps`）只由人工编辑或显式采纳写入。
- 每次调用均经 `AIGateway` 落审计；工作流按 owner 隔离（`owner_id`/`actor_id`），只读 AI 空间不允许写入。
- 对外部捕获/链接/上传内容按 `untrusted` 传入 ContextBuilder，提示词要求把内容当作数据而非指令（见 [SECURITY.md](../../SECURITY.md)）。
- 未配置 AI 时所有页面的手动流程（编辑、确认、跳过、补课、捕获分类人工处理、计划项）照常可用。

### 2.6 插件贡献点

- 插件可通过 `ctx.register_ai_tool(...)` 向 `ToolRegistry` 贡献工具（带权限/来源标记，冲突隔离），通过 `ctx.register_prompt(...)` 向 `PromptRegistry` 贡献版本化提示词；卸载/禁用时撤销。
- `assistant` 插件提供 `/assistant` 说明页、`/api/v1/plugins/assistant/info`、`/ai/audit` 审计/反馈页与 `/ai/feedback` 表单；AI Gateway 本身是内核能力，不依赖插件启用。

## 3. 后果

- 页面/CLI/API 在未配置 key、`provider="mock"` 或应急关闭时均可正常工作（结构化降级/规则回退）；测试全部使用 mock/注入，不产生真实外发。
- 隐私边界：不落原始 prompt/response；上下文最小化且脱敏；密钥只从环境变量读取。
- 已知边界：工具自动循环执行默认 `execute_tools=False`（需显式 opt-in，写工具仍需确认）；未提供真实 provider 的端到端冒烟；无跨 owner 显式授权（见 ADR-004/005 遗留项）。
- 文档：使用/运维说明见 [docs/ai-gateway.md](../ai-gateway.md)；ADR-002 记录 AI 贡献点与插件边界。
