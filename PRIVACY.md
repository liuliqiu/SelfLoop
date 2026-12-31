# Privacy

SelfLoop（包名/CLI `self-loop`）是**本地优先、自托管**工具。默认情况下所有数据都留在你运行服务的机器上；项目**不包含遥测**，也不会在未配置的情况下向任何第三方上传数据。

## 数据存放在哪里

所有运行时数据位于配置的 `data_dir`（默认 `var/`，可用 `[core].data_dir` 或环境变量 `TASK_CENTER_DATA_DIR` 修改）：

| 内容 | 位置（默认） | 说明 |
| --- | --- | --- |
| SQLite 数据库 | `var/task-center.db` | 用户/会话/API token、脚本/任务/运行日志、周期 `periods`/`reviews`/`captures`/`evidence`/`plan_items`/`boundary_decisions`、旧 planner 表、AI 调用审计等 |
| 运行日志/产物 | `var/logs/`、`output/`、`var/radar-uploads/` | 任务 stdout/stderr（默认脱敏，`raw_logs` opt-in 时原文）、上传的 Markdown、周报/可视化输出 |
| 健康/跑步（可选插件） | `var/health/`（`[health].data_dir` / `TASK_CENTER_HEALTH_DIR`） | 仅在你启用 `garmin`/`health-review` 插件并主动抓取时写入；数据来自 Garmin，token 默认在 `~/.config/garmin/token` |
| 可视化（可选插件） | `output/visuals/`（`[visuals].output_dir`） | 由外部 imagekit 生成的图片缓存 |
| 插件启停状态 | `<data_dir>/plugins-state.json` | 记录 `plugin enable/disable` 的覆盖状态 |

`data_dir` 在创建时会尽量设置 `0700` 权限。上传目录与产物根目录由 `[artifacts]` 配置，只读文件视图限制在 `artifacts.roots` 内。

## AI 与外部请求

- **默认不外发**：未配置 `[ai].model`/API key 时，AI Gateway 不会发送请求，调用返回结构化 `unavailable`；`provider = "mock"` 可离线/测试。
- **只发送构建的上下文**：调用外部 AI provider 时，发送的是 `context_builder` 为你指定的任务构建的上下文（如选定的复盘/捕获条目、来源引用），遵循最小必要原则；不会整库上传。
- **来源引用与 untrusted 标记**：外部抓取内容/用户输入在上下文中标记为 untrusted，供 prompt 注入防护与可追溯的 `source_refs` 使用。
- **Provider 由你配置**：`[ai]` / `[ai.profiles.*]` 决定 `base_url`、`model` 与 `api_key_env`；只有你配置了 provider 并触发 AI 功能时才会向该 provider 发送上述上下文。不配置就不外发。
- **无遥测**：服务不包含遥测/分析/崩溃上报；除你配置的 AI provider、抓取脚本（`scripts/`，独立运行）与你主动访问的外部 URL 外，不向第三方上传数据。

## 密钥与凭据

- API key **只从环境变量读取**（如 `TASK_CENTER_AI_API_KEY`、`TASK_CENTER_CHEAP_KEY`、`TECH_RADAR_AI_API_KEY`），或放在本机被忽略的本地配置/`.env`；**不要提交到仓库**。
- `.gitignore` 忽略 `.env`、`.env.*`（保留 `.env.example`）、`self-loop.local.toml`、`tech-radar.local.toml`、Garmin token（`.config/garmin/`、`garmin-token*`）、`var/`、`output/`、本地 db/缓存。
- 密码只存 stdlib `scrypt` 哈希；session token 只存哈希；API token 明文只显示一次，数据库只保存 SHA-256 哈希。
- 测试与示例仅使用合成假值；不要提交真实个人数据、真实 token 或真实 URL。

## 审计与删除

- AI 调用审计记录在 `ai_invocations`（owner 内可查）：`self-loop ai invocations`。
- AI 工具调用审计记录在 `ai_tool_invocations`（owner 内可查，仅元数据：工具名、权限、来源、状态、错误摘要、是否确认、耗时、关联模型调用；不存完整参数与结果），`self-loop ai purge --yes` 一并清除；`/ai/audit` 页展示。
- 清除审计：`self-loop ai purge --yes`（默认空间）。
- 删除全部数据：停止服务后删除 `data_dir`（默认 `var/`）；删除健康数据删 `var/health/`；删除上传/产物删对应 `artifacts` 目录。
- 删除账号/token：`self-loop token revoke <id>`；用户与数据清理请直接在停服后处理数据库或删除整个 `data_dir`。
- 备份：优先使用内核 CLI `self-loop backup create`（SQLite 在线备份一致性快照、含主配置/`state/`/上传/健康 JSON，默认不含 `logs/`、`var/radar` 等 artifact roots、`.env`、密钥与 Garmin token；详见 [docs/23-backup-and-restore.md](docs/23-backup-and-restore.md)）。也可停服后复制整个 `data_dir`（不含 `.env` 可另行安全保存）；不要在服务运行时仅复制 db 文件。`self-loop backup restore <id> --yes` 恢复前会自动生成 `pre-restore` 快照。

## 个人插件与自托管

- 个人/集成插件（`garmin`、`visuals`、`tech-radar`、`health-review` 等）为可选，可在 `[plugins] disabled` 或 `self-loop plugin disable <id>` 禁用；不启用/不配置时不会抓取外部数据。
- 自托管到跨主机/公网时请使用 HTTPS 反向代理并参考 [SECURITY.md](SECURITY.md)；你对自己的部署与数据备份负责。
