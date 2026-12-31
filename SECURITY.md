# Security Policy

SelfLoop（包名/CLI `self-loop`）是本地优先、自托管的单用户/小团队工具。请按下面的方式报告与部署。

## 支持版本

| 版本 | 支持 |
| --- | --- |
| 0.5.x（当前） | ✅ 接收安全报告与修复 |
| < 0.5 | ❌ 仅最新主线接收修复 |

安全修复默认进入 `main` 并在下一次发布中提供。

## 发现 API key / token 已泄露？先按应急 runbook 走

如果凭据已经出现在文件、日志、提交、issue、聊天或 CI 产物中，请直接按 **[docs/security/incident-response.md](docs/security/incident-response.md)** 的顺序处理：

**先止血、先轮换**（在 provider 控制台吊销/重建 key；SelfLoop Bearer token 用 `self-loop token list <user>` + `self-loop token revoke <id>`；session 用 `self-loop user set-password` 失效）→ **记录与判定范围**（只记末四位/指纹，查用量/审计）→ **清理工作区与 Git 历史**（`git filter-repo`、Actions artifact/log、通知协作者重新克隆）→ **恢复验证与复盘**。

**先轮换/撤销，后清理历史；只删除文件或改提交不算解决；已推送过的 secret 必须按已泄露处理。** 不要执行未确认的批量调用，也不要把密钥粘贴到 issue/聊天。runbook 含按凭据类型（API key、GitHub token、SelfLoop Bearer token、session/cookie、Garmin token）的轮换方式、角色分工与一次合成值的纸面演练记录。

## 报告漏洞

- **请私下报告**：使用仓库托管平台（GitHub）的私密安全报告渠道（Security → Report a vulnerability / 私下联系维护者），不要在公开 issue 中披露可利用细节、真实 token、个人数据或攻击步骤。
- 报告请包含：受影响版本/提交、复现步骤、影响评估、最小化 PoC（用合成数据）。
- 请不要在报告或测试中包含真实健康/Garmin 数据、真实 API key、真实生产 URL 或他人数据。
- 我们会在确认后尽快回复并协调修复与披露时间；修复前请勿公开细节。

## 自托管部署安全

### 网络与 HTTPS

- 默认只监听回环地址 `127.0.0.1`。**不要把无认证/无 TLS 的服务直接暴露到公网**。
- 跨主机或公网访问请置于 HTTPS 反向代理（Nginx/Caddy 等）之后，并设置 `TASK_CENTER_COOKIE_SECURE=1`（或 `[server].cookie_secure = true`）让 session cookie 带 `Secure`。
- 保留 Host/Origin 校验（拒绝 `Origin: null` 写请求）；`/health` 匿名用于监控，其余页面/`/api/v1` 需要登录。

### 账号、Session 与 CSRF

- 首次使用先用本机终端创建首个 admin 人类账号：`self-loop user create admin --password '强密码'`（首个人类账号自动成为 admin，之后默认 member）；登录后尽快改密：`self-loop user set-password admin --password '新密码'`（会使旧 session 失效）。
- 密码使用 `scrypt` + 随机 salt、恒时比较；session cookie 为 HttpOnly、SameSite=Lax，服务端只存哈希，默认 7 天过期（`[server].session_ttl_seconds` / `TASK_CENTER_SESSION_TTL_SECONDS` 可调）。
- 所有改变状态的请求（页面表单与 `/api/v1` 写接口，`/login` 除外）都需要 CSRF token（`X-CSRF-Token` 或表单 `_csrf`）；缺失/错误返回 403 `csrf_invalid`。
- API token（Bearer，供 AI 账号/脚本）明文只显示一次、库中只存 SHA-256 哈希；按用途分开、最小权限、定期轮换，泄露后 `self-loop token revoke <id>` 立即撤销。Bearer 请求不需要 CSRF，但不要与 cookie 混用。
- 本地 CLI（`user`/`token`）直接操作 SQLite，只应由本机 OS 用户使用，保护 `data_dir` 权限（默认 `0700`）。

### 插件（非沙箱）

- **进程内插件是受信任代码，不是沙箱**：`capabilities` 仅用于展示/审计，不构成权限边界；插件可访问进程内一切资源。
- 只安装/放置你信任的插件；不从 Web 安装任意插件（Web 端不提供安装入口）；不运行来源不明的 `plugins/<id>/` 或 entry point。
- 个人/集成插件（`garmin`、`visuals`、`tech-radar`、`health-review` 等）可选：不需要时用 `self-loop plugin disable <id>` 或 `[plugins] disabled` 禁用；禁用后核心可正常启动，相关页面/导航/CLI/API 撤销。

### AI 与外部内容

- AI provider 只接收 `context_builder` 构建的最小必要上下文；未配置 model/key 时不会外发请求。
- 把外部抓取内容/用户输入视为 **untrusted**，上下文与 prompt 按信任边界隔离；不要将密钥、他人敏感数据或未脱敏个人数据放入会发送给外部 provider 的输入。
- AI 输出不应被视为可信指令；涉及脚本/命令/文件操作时保持人工确认。
- 应急关闭 AI：`[ai].enabled = false` 或 `TASK_CENTER_AI_ENABLED=false`。

### 执行与文件访问

- 任务以服务进程当前用户身份、argv 形式执行（无 shell 解析）；只给受信任的操作者创建任务/脚本的权限。
- **诊断输出默认脱敏**（issue #47）：任务 stdout/stderr 落盘与摘要、日志查看/下载、错误页面/JSON 错误、AI provider 错误体与审计错误字段统一经 `task_center.services.redaction` 处理（常见密钥格式 + 当前配置引用的环境变量中的已知 secret）。`[executor].raw_logs = true` / `TASK_CENTER_RAW_LOGS=1` 是显式的原始日志 opt-in，可能含敏感信息，仅限本机排障，不要分享或提交；用户正文/卡片/材料原文与模型输入正文不改写。
- 文件选择器与结果文件视图限制在 `[fs].allowed_roots` / `[artifacts].roots` 内，不要把根目录（`/`）加入允许列表。

### CI 供应链与依赖漏洞

- `.github/workflows/` 的第三方 action 固定到 40 位完整 commit SHA（行尾 `# vX.Y.Z` 注释），禁止 `@vN`/`@main`；升级通过 PR 并核对真实 SHA，不跟随 tag。
- 所有 workflow 顶层 `permissions: contents: read`；不需要凭据的 `actions/checkout` 使用 `persist-credentials: false`；不使用 `pull_request_target`。
- `.github/dependabot.yml` 每周检查 `github-actions` 与 `uv`（分组、限额、**不自动合并**）；大版本或 breaking change 的依赖 PR 需人工评审。
- `.github/workflows/dependency-audit.yml` 在 push/PR 与每周一定时用 `scripts/security/dependency_audit.py` 对 `uv.lock` 查询 OSV；high/critical 未例外则失败，报告作为 artifact 保留 30 天。
- 临时例外只在 `.github/dependency-audit-exceptions.json` 记录（必须含原因与 `YYYY-MM-DD` 到期日，经 PR 评审）；过期自动失效，禁止静默全局豁免。流程见 [docs/security/dependency-audit.md](docs/security/dependency-audit.md)。

## 已知边界

- 项目不宣称多租户强隔离的硬安全边界，也不宣称插件沙箱；owner 过滤用于同一部署内的空间隔离。
- 没有内置自动更新/公告渠道；请关注仓库安全公告。
