# AI Gateway 与 AI 工作流

本文是 SelfLoop **AI Gateway（P4A）与 AI 原生工作流（P4B）** 的使用与运维说明；架构决策见 [ADR-007](adr/ADR-007-ai-gateway-and-workflows.md)，隐私边界见 [PRIVACY.md](../PRIVACY.md)，安全边界见 [SECURITY.md](../SECURITY.md)。

## 1. 默认行为与应急关闭

- **默认开启**（决定 D4），但**未配置 `model` 或缺少 API key 时不会外发请求**：状态为 `unconfigured` / `missing_key`，调用返回结构化 `unavailable`，页面与人工流程照常可用。
- 应急关闭：`[ai].enabled = false` 或环境变量 `TASK_CENTER_AI_ENABLED=false`；关闭后所有调用返回 `disabled`（仍记审计、不产生费用），工作流降级到规则/人工路径。
- 密钥只从环境变量读取（由 `api_key_env` 指定），不写入配置、数据库或日志。
- 测试与离线演示可用 `provider = "mock"`（不访问网络、无需 key）。

## 2. 配置（`self-loop.toml` 的 `[ai]` 与 `<data_dir>/ai-config.json`）

配置优先级（高 → 低）：**环境变量**（`TASK_CENTER_AI_ENABLED`、`TASK_CENTER_AI_MODEL`、`TASK_CENTER_AI_BASE_URL` 等，应急开关最高优先） > **`<data_dir>/ai-config.json`**（设置中心「模型」Tab 保存） > **`self-loop.toml [ai]` / `[ai.profiles.*]`** > 默认值。

- **设置中心「模型」Tab**（`/settings/models`，仅 admin）：查看状态卡（`disabled/unconfigured/missing_key/ready`、可用/不可用、默认 profile、key 是否可用、启用/预算/限流），不可用时状态卡显示明确原因与修复提示；修改全局设置（enabled/default_profile/budget_usd/rate_limit_per_minute），新建/编辑/设为默认/删除 profile。Profile 表格含「可用状态」列（绿色「可用」或「不可用」+ 原因）与辅助的「Key 状态」列（已设置/未设置/无需 Key）；行上带 `data-model-available` / `data-model-unavailable-reason` 属性。保存写入 `<data_dir>/ai-config.json` 并**热生效**（`app.state.tc.config.ai` 与运行中 AI Gateway 立即切换，`/api/v1/ai/status`、`/api/v1/ai/profiles` 即时反映；新进程通过 `load_config` 读取）；校验失败返回 HTTP 400 且不写盘/不改运行配置。
- **可用状态判定**（`AIGateway.profile_status(profile)` 与 `status()`；`/api/v1/ai/status` 的 `profiles` 每项含 `available: bool`、`unavailable_reason: str`，可用时原因为空字符串，并保留已有 `key_available` 等字段兼容；`status()` 顶层同样含 `available`/`unavailable_reason`）：AI 全局关闭 → 不可用，原因「AI 已关闭」；provider 为 `mock` → 可用（无需 Key）；openai 缺少 `model` → 「未配置模型」；openai 缺少 `api_key_env` 对应环境变量 → 「缺少 API Key（环境变量 `<name>` 未设置）」；其它配置不完整（如 `api_key_env` 为空、不支持 provider、`base_url` 为空）给出明确原因。
- **密钥只从环境变量读取**：`ai-config.json` 只保存 `api_key_env`（环境变量名）与 `base_url_env` 等，**绝不保存/回显明文 API key**；页面只显示 key 是否已设置（按 env 判断）。
- **`ai-config.json` 合并**：顶层字段（`enabled/provider/base_url/model/api_key_env/timeout_seconds/max_input_chars/max_output_tokens/temperature/max_retries/prompt_version/default_profile/budget_usd/rate_limit_per_minute`）覆盖 TOML `[ai]` 同名字段；若文件含 `profiles`，则作为**完整 profiles 快照**覆盖 TOML `[ai.profiles.*]`（支持在 UI 删除 profile）。文件损坏/非 dict 时容忍并回退到 TOML（不阻止启动）。
- **校验**：provider 仅 `openai|mock`；openai 需 http(s) `base_url` 与非空 `api_key_env`；启用 AI 时 openai profile 的 `model` 不能为空（`enabled=false` 允许空）；数值范围复用 `config.py`（timeout 1-600、max_input_chars 1000-1,000,000、max_output_tokens 100-100,000、temperature 0-2、max_retries 0-5、cost/budget/rate_limit >= 0）；`default_profile` 必须存在；profile 名 `[A-Za-z0-9_-]+` 且不可重复；内置 `default` profile 不可删除，当前默认 profile 需先切换默认再删除。
- **全局设置**：`POST /settings/models/global`（enabled/default_profile/budget_usd/rate_limit_per_minute）；profile 操作：`POST /settings/models/profiles`（新建）、`POST /settings/models/profiles/{name}`（编辑）、`POST /settings/models/profiles/{name}/delete`（删除）、`POST /settings/models/default`（设为默认），均为 admin + CSRF。

```toml
[ai]
enabled = true                     # 应急关闭：false 或 TASK_CENTER_AI_ENABLED=false
provider = "openai"                # openai（OpenAI-compatible）| mock
base_url = "https://api.openai.com/v1"
model = ""                         # 例如 "gpt-4o-mini"；也可只在 profiles 配置
api_key_env = "TASK_CENTER_AI_API_KEY"
timeout_seconds = 60
max_input_chars = 48000
max_output_tokens = 4000
temperature = 0.2
prompt_version = "planner-parent-v1"   # 旧 planner 父总结兼容字段
default_profile = "default"
budget_usd = 10.0                  # 每 owner 累计预算上限（USD，0 = 不限制）
rate_limit_per_minute = 60         # 每 owner 每分钟限流（0 = 不限制）
max_retries = 1                    # 可重试 provider 错误的次数（0-5）

# 可选：按任务选 profile；未写字段回退到 [ai] 旧字段
# [ai.profiles.cheap]
# provider = "openai"
# model = "gpt-4o-mini"
# base_url_env = "TASK_CENTER_CHEAP_BASE_URL"   # 可选：用环境变量覆盖 base_url
# api_key_env = "TASK_CENTER_CHEAP_KEY"
# timeout_seconds = 30
# max_output_tokens = 1000
# temperature = 0.1
# input_cost_per_1k = 0.00015
# output_cost_per_1k = 0.0006
# budget_usd = 2.0                # 可选：该 profile 的预算覆盖
# [ai.profiles.mock]
# provider = "mock"
# model = "mock-model"
```

常用环境变量：`TASK_CENTER_AI_ENABLED`、`TASK_CENTER_AI_MODEL`、`TASK_CENTER_AI_BASE_URL`、`TASK_CENTER_AI_API_KEY`（以及 `TASK_CENTER_AI_API_KEY_ENV`、`TASK_CENTER_AI_TIMEOUT`、`TASK_CENTER_AI_MAX_INPUT_CHARS`、`TASK_CENTER_AI_MAX_OUTPUT_TOKENS`）。

## 3. 组件与保证

| 组件 | 说明 |
| --- | --- |
| Provider | `openai`（OpenAI-compatible `/chat/completions`）与 `mock`；调用失败/超时/缺 key 均结构化返回，不崩溃 |
| Profile | 按任务选不同 provider/model/限额/价格/预算；`default_profile` 为默认 |
| PromptRegistry | 带 `id`/`version` 的模板：`review.draft`、`review.coach`、`rollup.draft`、`capture.classify`、`plan.suggest`、`maintenance.scan`、`assistant.chat`；插件可贡献 |
| ToolRegistry | JSON schema 校验 + `read`/`write` 权限 + 写确认 + 审计；内置只读 `list_periods`、`get_review`、`get_captures`、`list_requests`、`list_deliveries`、`get_recent_runs`、`get_run_summary`、`get_ai_status`、`list_plugins` 与写工具 `create_capture`、`update_review_intent`、`create_plan_item`（均 `requires_confirmation`）；插件可贡献 |
| ContextBuilder | 最小必要上下文、来源引用、信任标记（`facts`/`user_text`/`ai_generated`/`untrusted`）、untrusted 隔离清洗、密钥脱敏、超预算显式截断/丢弃 |
| 审计 | `ai_invocations`（owner 内）：prompt/版本、profile/provider/model、tokens/费用、延迟、状态、来源引用；**不存原始输入输出** |
| 工具调用审计 | `ai_tool_invocations`（schema v11，owner 内）：逐工具调用的持久记录——工具名、权限（`read`/`write`）、来源/触发（`assistant`/`gateway`/`adopt`/`direct`）、状态（`ok`/`error`/`invalid_args`/`confirmation_required`/`confirmation_denied`/`rejected`/`pending_suggestion`，`error_kind` 区分未知工具/写拒绝/不允许清单等）、是否成功、错误信息、是否确认、耗时 `duration_ms`、`conversation_id`、关联模型调用 `invocation_id`、`created_at`；**不存完整参数与工具结果**。与 `ai_invocations` 分表，不影响模型调用次数/tokens/成本/预算统计（`/api/v1/ai/usage` 数字不变） |
| 预算/限流 | 按 owner 累计花费与每分钟次数；超限在调用 provider 前拒绝并记审计 |
| 用量看板 | `task_center.services.ai_usage` 聚合当前 owner 指定月份（`YYYY-MM`，默认本地月）的 `ai_invocations`：调用次数（含成功/回退/失败）、输入/输出/总 tokens、花费、预算/剩余/使用率、告警（`ok`/`warning` >=80%/`over` >=100%/`unlimited` budget=0）、按 profile/model/天拆分；只读、owner 隔离（不泄漏他人数据） |

返回状态：`ok`（成功）、`error`（含 `error_kind`：`missing_key`/`unavailable`/`unknown_prompt`/`unknown_profile`/`budget_exceeded`/`rate_limited`/...）、`disabled`（应急关闭）、`unavailable`（缺 key/model）、`fallback`（使用回退结果）。

## 4. AI 工作流（P4B）

| 工作流 | 入口 | 说明 |
| --- | --- | --- |
| 周复盘预备 | 周期首页「预备复盘」、`/periods/{kind}/{key}` 页面、`POST /api/v1/periods/{id}/ai/prepare`、`self-loop review prepare` | 生成独立 `review.ai_meta.ai_draft`（`pending/accepted/ignored`）；AI 不可用/关闭时回退规则草稿；**不改人写字段**，人工采纳（adopt）才写入 |
| 输出陪练 | 复盘页陪练、`POST /api/v1/reviews/{id}/ai/coach` | 提问/找缺口；对话存 `ai_meta.coach_messages`，**从不写 `output_text`** |
| 上卷草稿 | 上卷页、`POST /api/v1/periods/{id}/ai/rollup`、`POST /periods/{kind}/{key}/rollup` | 只汇总已确认子复盘；覆盖率/缺口写入 `ai_meta`；已确认父复盘不自动覆盖；不可用回退规则 |
| 捕获整理 | 收件箱 `/capture` AI 分类、`POST /api/v1/captures/ai/classify` | 只记录建议到 `capture.meta`/`ai_suggestions`，不自动归档/删除/合并 |
| 计划建议 | 复盘页、`POST /api/v1/periods/{id}/ai/plan-suggest` | 建议存 `ai_suggestions`；显式 `adopt` 才创建 `PlanItem` |
| 维护扫描 | 周期首页提醒、`POST /api/v1/ai/maintenance/scan` | 只读建议（缺复盘、陈旧内容、重复链接等），不改删数据 |
| 反馈 | `/ai/audit` 页面、`GET|POST /api/v1/ai/feedback` | `useful`/`not_useful` 记入 `ai_feedback` |

所有 AI 输出附 `ai_generated` 元数据（prompt id/version、model、provider、时间、来源 ID、usage/费用、invocation id）；外部内容按 `untrusted` 输入并提示模型仅当数据处理。无真实 key 时：预备/上卷回退规则草稿，其余返回结构化 `disabled/unavailable`，人工流程不受影响。

## 5. CLI、API 与页面

```bash
uv run self-loop ai status        # enabled/state/default_profile/profiles/key 可用性（不显示密钥）
uv run self-loop ai prompts       # PromptRegistry（内置 + 插件）
uv run self-loop ai tools         # ToolRegistry 与权限
uv run self-loop ai invocations   # 最近调用审计（默认 admin 空间 / owner 内）
uv run self-loop ai usage         # 本月 AI 用量/花费/预算/按 profile 与模型拆分（--month YYYY-MM、--json）
uv run self-loop ai purge --yes   # 删除默认空间 AI 调用与工具调用审计
```

- JSON API（需登录 / Bearer；写请求需 CSRF 或 token）：`GET /api/v1/ai/status`（含 `available`/`unavailable_reason` 及 `profiles[].available`/`profiles[].unavailable_reason`）、`GET /api/v1/ai/profiles`、`GET /api/v1/ai/usage?month=YYYY-MM`、`GET|DELETE /api/v1/ai/invocations`、`GET /api/v1/ai/tool-invocations`（可按 `status`/`invocation_id`/`conversation_id` 过滤）、`GET /api/v1/ai/audit`（模型调用 + 工具调用合并审计，owner 隔离），以及 `/api/v1/periods/{id}/ai/*`、`/api/v1/reviews/{id}/ai/*`、`/api/v1/captures/ai/*`、`/api/v1/ai/suggestions*`、`/api/v1/ai/maintenance/scan`、`/api/v1/ai/feedback`。
- 用量 API（`GET /api/v1/ai/usage`）：`month` 默认当前本地月（按 `config.timezone`），非法格式/月份返回 400（`invalid_month`）；返回 `month`/`period`、`calls`/`succeeded`/`fallback`/`failed`/`status_counts`、`tokens{input,output,total}`、`cost_usd`、`budget_usd`、`remaining_usd`、`percent`、`status`（`ok|warning|over|unlimited`）、`warning`、`by_profile`、`by_model`、`by_day`；无调用返回 0 与空数组。严格按当前登录用户空间统计（忽略 `owner_id` 越权），不写库、不调用 provider。
- 页面：`/ai/audit`（顶部「本月 AI 用量」区块：月份选择 `?month=YYYY-MM`、调用次数/tokens/花费/剩余预算与使用率/告警、按 profile/model 小表、无调用空态；下方为 AI 状态/审计/反馈与「工具调用审计」表：逐工具记录时间/工具名/权限来源/状态/错误/耗时/关联模型 `invocation_id`，owner 隔离、管理员不越权；由 `assistant` 插件提供）、`/assistant`（助手说明页）、周期/复盘/收件箱页内的 AI 按钮。
- `self-loop doctor` 汇总 AI 状态提示。

## 6. 隐私与安全

- 不存储原始 prompt/response；审计只记录元数据与来源引用；owner 可查询/删除自己的审计与反馈。
- 只发送 `ContextBuilder` 构建的最小上下文；外部抓取/用户输入标记为 `untrusted` 并清洗；文本中的常见密钥形态会被脱敏。
- AI 输出不视为可信指令；写工具需要显式 opt-in/确认；AI 不静默写入人写字段。
- 详细隐私/安全说明见 [PRIVACY.md](../PRIVACY.md) 与 [SECURITY.md](../SECURITY.md)。

## 7. AI 助手对话后端（issue #20 part A）

- 会话存储、工具循环与建议采纳/拒绝见 [docs/assistant.md](assistant.md)；`assistant.chat` 提示词 v1 要求只读工具查询、写操作仅以 `proposed_actions` 建议且**不自动执行**。
- `run_turn` 默认最多 3 步模型调用、30s 总超时；回合使用一个绝对截止时间（单调时钟），模型调用与工具执行共享剩余预算，工具执行可被超时取消（`status=timeout`/`cancelled`，审计与工具状态一致），超时后不再启动后续工具或模型调用；仅执行 kernel 只读工具白名单；AI 关闭/缺 key/错误/超时返回结构化状态；每次模型调用写 `ai_invocations` 审计；`adopt_action` 经 ToolRegistry 写确认后执行，`reject_action` 不改动业务数据。
- UI 页面/插件接入（`plugins/assistant`）为 part B，本阶段占位页未改。
