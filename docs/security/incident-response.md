# API key 泄露应急 runbook：发现泄露后按顺序做什么

> 适用：任何凭据（AI provider API key、GitHub token、SelfLoop Bearer token、登录 session/cookie、Garmin token 等）已经出现在文件、日志、提交、issue、聊天、截图或 CI 产物中的情况。
> 相关：[SECURITY.md](../../SECURITY.md)（漏洞报告与部署安全基线）、[PRIVACY.md](../../PRIVACY.md)（密钥与数据范围）。

**一句话顺序**：**先止血、先轮换 → 记录与判定范围 → 清理工作区与 Git 历史 → 恢复验证 → 复盘**。
**先轮换/撤销，后清理历史；仅删除文件或改提交不算解决；已经推送过的 secret 必须按已泄露处理。**

> 操作纪律：不要执行未确认的批量调用（重放、刷接口、批量删除/导出），不要把密钥粘贴到 issue、聊天、工单、截图或提交信息里。需要定位时只记录末四位或指纹（例如哈希前缀），不要复述完整密钥。所有示例均为占位符，不代表真实值。

---

## 1. 第一步：先止血、先轮换（发现后立即做）

目标：让**旧凭据立刻失效**，并在不扩大影响的前提下准备新凭据。此步不需要等 Git 历史清理完成。

### 1.1 按凭据类型执行

| 凭据类型 | 立即动作（轮换/撤销） | 说明 |
| --- | --- | --- |
| **AI provider API key**（`TASK_CENTER_AI_API_KEY`、profile 的 `api_key_env`、`TECH_RADAR_AI_API_KEY` 等） | 在 **provider 控制台**停用/吊销泄露的 key，创建新 key；检查用量/账单后把新 key 放回运行环境 | 不要只在本地删文件或删 commit；SelfLoop 的 `ai-config.json` 只保存环境变量名，不保存明文，旧 key 仍可能在原环境变量/服务管理器里生效 |
| **GitHub token / PAT**（`TASK_CENTER_GITHUB_TOKEN` 或 `token_env` 指定的变量） | 在 GitHub **Settings → Developer settings → Personal access tokens**（或组织 fine-grained token 设置）中撤销/删除旧 token，创建最小权限的新 token；如为 classic PAT，优先换成只读 fine-grained token | 同时查看 token 的最近使用/安全日志与仓库安全告警；GitHub 仓库管理员负责远端侧 |
| **SelfLoop API Bearer token**（`tc_...`） | 在项目目录执行 `self-loop token list <user>` 找到 token id（`tok_...`），再执行 `self-loop token revoke <token_id>`；需要继续使用时用 `self-loop token create <user> --name <new-name>` 创建新 token | 明文只在创建时打印一次；数据库只存 SHA-256 哈希。撤销后调用 `/api/v1/*` 会返回 401。若泄露的是 `SELF_LOOP_TOKEN` / `TASK_CENTER_TOKEN`，同步更新调用方环境变量（`scripts/tech_radar` 等） |
| **SelfLoop 登录 session / cookie** | 人类账号执行 `self-loop user set-password <user> --password '<new-password>'`（或管理员在 `/settings/accounts` 重置该账号密码），这会**使该账号全部旧 session 失效**；当前浏览器可再 `POST /logout` | `tc_session` 是 HttpOnly、SameSite=Lax 的服务端 session cookie，默认 7 天；被窃取的 cookie 在服务端失效前仍可用。仅清浏览器 cookie **不等于**撤销服务端 session。`tc_csrf`/CSRF token 不是登录凭据，但泄露后可配合被窃 cookie 发起写请求，按同一次账号失陷处理 |
| **Garmin token**（`~/.config/garmin/token` 或 `SELF_LOOP_GARMIN_TOKEN` / `TASK_CENTER_GARMIN_TOKEN`） | 在 Garmin 账号侧修改密码/退出所有设备使旧 token 失效；删除旧 token 文件；更新环境变量后重新 `python scripts/health/fetch_garmin.py --login`（仅在确认无泄露后） | Garmin token 能读取健康/运动个人数据，泄露时按敏感个人数据事件处理，检查相邻个人账号凭据 |
| **其它相邻凭据**（`.env` 中的 `TECH_RADAR_*`、`YICHE_PC_SECRET`、SSH 密钥、证书、反向代理基础账号等） | 只要怀疑主机、账号或 `.env` 同时失陷，就一起轮换；`YICHE_PC_SECRET` 是公开前端签名常量，不等同私密凭据，但仍不要提交本地覆写文件 | 如果只是单个 provider key 泄露，**不要求停整个 SelfLoop 服务**；但应停止相关调用（如临时关闭 AI：`[ai].enabled = false` 或 `TASK_CENTER_AI_ENABLED=false`，或只停用相关 token/脚本任务）并核对审计 |

### 1.2 轮换时不要做的事

- 不要先花时间重写 Git 历史而把旧 key 留在 provider 侧继续可用。
- 不要为了“测试旧 key 是否失效”而执行批量请求、批量导出或重放日志里的调用；确认失败只需一次最小调用或看 provider 状态。
- 不要把完整旧 key、新 key、cookie、token 贴进 issue、聊天、提交信息、演练记录或截图中；记录只留末四位/指纹。
- 不要在未确认调用方范围前修改或批量调用生产接口；不确定时先停相关任务/定时任务，再逐个确认。

### 1.3 新凭据的放法

- 优先使用服务管理器/部署环境注入环境变量；本地 `.env` 仅作开发用途，必须被 `.gitignore` 忽略且权限为 `0600`，不要提交。
- AI key 只通过 `api_key_env` 指定的环境变量提供；设置页 `/settings/models` 只填环境变量名，绝不填明文。
- SelfLoop token 按用途分开（人类/智能体/脚本各自独立），创建时可选 `--expires-at <ISO 时间>`，不要复用同一个 token 给多台主机。

---

## 2. 第二步：记录与判定范围（与轮换并行）

只记录用于追踪的事实，不复制完整密钥。

### 2.1 最小记录表

| 字段 | 记录方式（示例） |
| --- | --- |
| 发现时间 | UTC 与本地时间，例如 `YYYY-MM-DDTHH:MMZ` |
| 发现来源 | gitleaks/secret scan、GitHub secret scanning 告警、provider 账单/用量邮件、日志巡检、外部报告等 |
| 凭据类型 | provider API key / GitHub PAT / SelfLoop Bearer token / session cookie / Garmin token |
| 所在位置 | 文件路径、日志路径、提交 hash、分支/tag、Actions run、制品/缓存/截图；路径用仓库相对路径或 `<data_dir>/...` 占位 |
| 凭据标识 | **只写末四位或指纹**（如 `sk-…<last4>`、token 哈希前 8 位），不要写完整值 |
| 是否推送远端 | 已 push / 只在本地 / 不确定（不确定按已推送处理） |
| 是否被复制 | 是否进入缓存、备份、构建产物、Actions artifact/log、issue/PR 评论、聊天记录、截图、其他主机 |
| 影响面初判 | 单个 key / 单个 token / 同账号多凭据 / 主机或账号控制权可能失陷 |

### 2.2 判定范围与审计核对

- **provider 侧**：查看 provider 控制台的用量、调用记录、错误/限流记录、计费异常、API key 列表与创建时间；如有异常消费或未知来源调用，按控制权失陷扩大范围（同时旋转该账号下其它 key、绑定邮箱/账号密码、支付方式等相邻凭据）。
- **GitHub 侧**：查看 PAT 的最近使用、组织/仓库安全日志、secret scanning 告警、Actions 运行记录与 artifact/log 是否包含凭据；确认 token scope 是否超出只读需求。
- **SelfLoop 侧（本机服务操作者）**：
  - `self-loop token list <user>`：看 `ACTIVE`、`CREATED_AT`、`LAST_USED_AT`、`REVOKED_AT`，判断泄露 token 是否被使用及是否有未知 token。
  - `self-loop ai status`、`self-loop ai invocations --limit 50`、`self-loop ai usage --month <YYYY-MM>`：核对最近 AI 调用与费用（审计行不存原始输入输出与密钥）。
  - 检查 `<data_dir>/logs/`、运行日志（runs 输出/错误）、上传文档、artifact roots、`<data_dir>/backups/` 快照是否出现凭据/指纹；备份默认不含 `.env`/密钥文件，但可能包含其它被复制进数据的敏感内容。
  - 检查关联账号：token 属于哪个人类/智能体、是否同账号还有其它 token、人类账号是否有活跃 session（必要时直接使其失效，见第 1 步）。`sessions` 表只存哈希，默认 7 天过期。
- **控制权被夺的信号**：出现非本人创建的 token/用户、异常管理员操作、主机登录异常、`.env`/配置文件被修改、反向代理或 DNS/证书被改。此时应同时旋转**相邻凭据**（SelfLoop admin 密码、所有 provider key、GitHub token、Garmin token、SSH/证书、部署平台 token），并考虑临时停服隔离。
- **如果只是单个 key 泄露**：不必停整个服务，但必须停止相关调用（关闭对应功能或撤销对应 token）并完成上面的审计核对；结论写进记录表。

---

## 3. 第三步：清理与历史（仅在轮换确认完成后）

> 前提：第 1 步的新 key/新 token 已生效、旧凭据已确认失效。否则清理历史没有意义，旧凭据仍可能被使用。

### 3.1 工作区与当前分支

1. 删除工作区中的泄露文件/行（如 `.env`、临时日志、`*.local.toml`、测试脚本里的硬编码 key），确认 `.gitignore` 已覆盖（`.env`、`.env.*`、`self-loop.local.toml`、`task-center.local.toml`、`tech-radar.local.toml`、`*.pem`、`*.key`、`var/`、`output/`、`*.log`、`.config/garmin/`、`garmin-token*`）。
2. 从索引移除误提交文件（若仍在跟踪）：`git rm --cached <path>`，提交修复。
3. 清理日志、缓存、制品与备份中含 secret 的内容：
   - 本机 `<data_dir>/logs/`、运行输出、`<data_dir>/backups/` 中旧快照、`var/`/`output/` 下的导出与缓存；旧快照若无法确认不含 secret，按已泄露处理并删除/轮换备份保留。
   - CI 的 Actions artifact/log、缓存、测试报告；GitHub Actions 的日志/artifact 可能在删除后仍被缓存，按 GitHub 文档/支持流程清理。
   - 反向代理访问日志、服务管理器日志、shell history、临时目录中的导出文件。
4. **仅删除工作区文件不算解决**：历史提交、远端分支/tag、fork、PR ref、CI 缓存和别人已有 clone 仍可能保留旧值。

### 3.2 Git 历史重写（需要仓库管理员配合）

必须同时覆盖所有分支与 tag；已推送过的提交重写后需要协调强制推送。

```bash
# 在仓库外临时目录做 mirror clone，避免影响当前工作区
git clone --mirror <repo-url> <temp-dir>/repo.git
cd <temp-dir>/repo.git

# 方式 A：彻底移除泄露文件路径（适合 .env、日志、密钥文件）
git filter-repo --invert-paths --path <leaked-path>

# 方式 B：原位替换泄露内容（适合写进配置/文档的值；<replacements-file> 放仓库外，用完删除）
#   <replacements-file> 每行形如：literal:<old-secret-value>==>***REMOVED***
git filter-repo --replace-text <replacements-file>

# 核对：所有历史与分支/tag 都不再出现指纹/旧值
git log --all --name-only --pretty=format: | sort -u
git grep -n '<fingerprint-or-last4>' $(git rev-list --all) || true
git tag -l

# 经仓库管理员确认后强制推送（会改写远端历史）
git push --force --mirror
```

- 本机若没有 `git-filter-repo`，使用团队已批准的历史清理工具或请仓库管理员处理；不要为此临时引入未审查的依赖。
- 强制推送后，通知所有协作者**重新克隆**（`git pull` 可能把旧对象合并回来）；旧 clone、fork、缓存、PR 引用、构建缓存仍可能保留旧 secret，必要时请平台支持清理。
- 重写历史会改变 commit hash；在记录中写明旧/新引用（如需要），不要在提交信息里写旧密钥。
- 如果仓库无法安全重写（多人协作/受保护分支/平台缓存不可控），按“已推送即已泄露”接受旧凭据永久暴露的事实，靠第 1 步轮换兜底。

### 3.3 GitHub Actions 与远端制品

- 删除/过期相关 Actions artifact 与日志；用 `gh run list --repo <owner>/<repo>` 定位 run，在 UI/API 清理 artifact（仓库管理员/有权限的维护者操作）。
- 检查 fork/PR 头分支、缓存与 GitHub Pages/Release 制品是否包含 secret；清理后重新触发必要构建。
- 在仓库/组织设置中确认 secret scanning、push protection、Actions secrets 权限按最小范围配置；CI 中只使用 GitHub Secrets/环境变量，不把密钥写入仓库文件或日志。

---

## 4. 第四步：恢复验证与复盘

### 4.1 恢复验证清单

- [ ] **旧凭据失效**：provider 控制台显示旧 key 已停用/吊销（或一次最小调用返回 401/权限错误）；SelfLoop 旧 Bearer token 调用 `/api/v1/*` 返回 401（`error.code=unauthenticated`），或 `resolve` 不再识别；GitHub 旧 PAT 调用返回 401；旧 Garmin token 无法取数。
- [ ] **新凭据可用**：按最小范围做一次明确、非批量的确认调用（例如 `self-loop ai status` 状态变 `ready` 且仅确认必需的一条请求；`token list` 显示新 token `ACTIVE=True`；GitHub 插件/脚本一次只读请求成功）。
- [ ] **日志/导出/备份无密钥**：对 `<data_dir>/logs/`、运行输出、artifact、备份快照、CI 日志按“末四位/指纹”或敏感字段扫描，确认无完整密钥；不要直接把密钥作为扫描命令行参数留在 shell history（可用文件或环境变量，命令本身不含值）。
- [ ] **相关 token/session 已失效**：`self-loop token list <user>` 中旧 token `ACTIVE=False` 且有 `REVOKED_AT`；被泄露的人类账号已 `self-loop user set-password`，旧 cookie/session 访问返回未登录/401；浏览器重新登录后拿到新 session。
- [ ] **secret scan 通过**：当前树与历史扫描通过，例如本地运行 `python3 scripts/security/precommit_scan.py --tree` / `--history`（或 `gitleaks dir --config .gitleaks.toml --redact --no-banner .` / `gitleaks git --config .gitleaks.toml --redact --no-banner .`；历史扫描需完整 clone），以及已安装的 `.githooks/pre-commit` 与 CI 的 `secret-scan` 任务通过；合成 fixture 只能按 [secret-scan.md](secret-scan.md) 做精确例外（行内 `gitleaks:allow`、路径+行 allowlist 或审核后的 `.gitleaksignore` 指纹），不能重新放行整个目录、关闭规则或删除扫描。
- [ ] **配置/服务状态**：新环境变量已生效（必要时重启服务），`self-loop doctor` 正常；确认没有遗留的旧 key/token 仍被定时任务、脚本、CI、其他主机使用。

### 4.2 记录待办与复盘结论

在私密安全记录/内部工单中写明（不要放在公开 issue）：

- 时间线：发现、止血/轮换、清理、验证各时间点，以及操作人角色。
- 根因：为什么凭据进入文件/日志/提交（如缺少 `.gitignore`、调试打印、测试硬编码、CI 日志未脱敏）。
- 影响与证据：末四位/指纹、是否推送、是否被使用、账单/审计异常结论。
- 已完成的轮换与清理清单、仍待处理的项（谁在何时负责）。
- 改进项：补充检测/自动化/文档/测试；对应 issue 编号与截止时间。
- 复盘结论与经验教训；不要包含完整凭据和个人敏感信息。

---

## 5.  SelfLoop 的角色与入口分工

| 角色 | 负责的入口/操作 | 具体做什么 |
| --- | --- | --- |
| **provider 控制台负责人**（AI/第三方 API） | provider 控制台、账单/用量页 | 停用/吊销泄露 key、创建新 key、设置额度/告警、核查异常调用与计费、在控制权失陷时轮换账号级凭据 |
| **本机 SelfLoop 服务操作者** | `self-loop` CLI、服务管理器环境变量、`<data_dir>` | `token list`/`revoke`/`create`；重置人类账号密码使 session 失效；替换运行环境中的 key/token 并重启；核对 `ai status`/`ai invocations`/`ai usage`、运行日志与备份；必要时临时关闭 AI（`[ai].enabled=false`/`TASK_CENTER_AI_ENABLED=false`）或停用相关任务，无需默认停整个服务 |
| **GitHub 仓库管理员** | GitHub 仓库/组织设置、Actions、分支保护、安全告警 | 撤销/重建 PAT、核查 token 使用与安全日志、清理 Actions artifact/log、协调 `git-filter-repo` 历史重写与强制推送、通知协作者重新克隆、开启/确认 secret scanning 与 push protection、管理仓库/组织 Secrets |
| **协作者/其他系统操作者** | 各自 clone、脚本、CI、部署环境 | 收到通知后重新克隆；更新自己维护的 token/环境变量；确认没有把旧值继续写回日志/配置/issue；发现异常及时上报 |

补充：

- 只是单个 key 泄露时，**不要求停整个 SelfLoop 服务**；停止相关调用（撤销对应 token、临时关闭对应 provider 或功能、暂停相关定时脚本）并核对审计即可。
- 若怀疑本机被入侵、admin 账号/会话被夺、多个凭据同时泄露：停止服务、限制网络/反向代理访问，按主机失陷流程处理并轮换全部相邻凭据。
- SelfLoop 不提供自动密钥托管/轮换服务；环境变量、`.env`、服务管理器与 provider 控制台是实际操作入口。

---

## 6. 纸面演练记录（合成测试值）

> 演练在仓库外的临时目录与本机回环环境中进行，使用一次性合成账号/测试值，不联网、不调用真实 provider、不触碰其它项目；未把任何真实密钥写入仓库。演练日期与动作按本次 issue 交付记录。

### 6.1 演练场景

- 模拟：在临时 Git 仓库的 `.env` 中放入合成测试 token（形如 `tc_xxx`，已误提交并存在 `main`、`feature` 分支与 tag `v0.0.1`），secret scan/巡检发现后按本 runbook 从发现走到验证。
- 环境：`self-loop init` 创建临时实例；`self-loop user create admin --password '<drill-password>'`；`self-loop user create agent-demo --type agent --created-by admin`；`self-loop token create agent-demo --name drill-old`（明文只写入临时 `0600` 文件，不写仓库/日志）。

### 6.2 按步骤演练结果

| 步骤 | 演练动作（占位符） | 观察/结果 |
| --- | --- | --- |
| 1. 发现与记录 | 模拟在 `.env`（已提交）发现合成 token `tc_xxx`；记录发现时间、来源（模拟 secret scan）、位置、末四位/指纹；演练仓库无远端，但按“可能已推送”处理，不执行任何批量调用 | 只记录指纹/占位符，没有把完整值写入文档或提交 |
| 2. 轮换 SelfLoop token | `self-loop token list agent-demo` 找到 `tok_<id>`（`drill-old`）；先验证旧 token 能解析为 active agent；随后 `self-loop token revoke <token_id>`；`self-loop token create agent-demo --name drill-new` | 撤销后旧 token 解析为无效（`None`/API 401）；`token list` 显示旧行 `ACTIVE=False` 且有 `REVOKED_AT`，新行 `ACTIVE=True`；明文仅创建时显示一次 |
| 2. 轮换 session | 为 `admin` 创建一个本地测试 session 并确认有效；执行 `self-loop user set-password admin --password '<new-password>'` | 重置密码后旧 session 解析失败；说明被泄露 cookie 可通过改密使全部旧 session 失效（`/logout` 仅清当前 session） |
| 2. 轮换 provider/GitHub/Garmin（纸面） | 在 provider/GitHub 控制台停用旧 key/token、创建新值、更新运行环境；Garmin 改密/移除本地 token | 演练未联网，未执行真实控制台操作；验证方式为旧值调用失败、新值最小调用成功、`self-loop ai status` 反映 `missing_key`/`ready` 变化 |
| 3. 清理与历史 | 确认轮换后，在临时 Git 仓库用 `git filter-repo --invert-paths --path .env` 并清理含合成值的文件；核对所有 refs | 重写后历史 `git grep` 无命中、`.env` 不再出现；分支与 tag `v0.0.1` 仍保留并指向重写后的提交；未执行真实远端强制推送/协作通知（离线演练） |
| 4. 恢复验证 | 检查旧 token 无效、新 token 有效、旧 session 失效；对临时仓库/日志做指纹搜索；列出 `gitleaks` 与 provider 用量核对为待执行/纸面项 | 本地可执行项全部通过；`gitleaks` 未随演练环境安装、未联网，改为记录验证命令并在 CI/本机安装后补跑；见下节缺口 |
| 5. 复盘 | 记录演练耗时点、手工步骤与缺口，形成待办（不写任何完整密钥） | 见“仍缺的自动化” |

### 6.3 仍缺的自动化（演练中确认）

- 没有 `self-loop token rotate`：轮换需要手动 `create` 新 token + `revoke` 旧 token，缺少原子轮换/重叠窗口管理；`token create` 可选过期时间但无默认过期策略与到期提醒。
- 没有 `self-loop session list/revoke`：无法列出一个账号的活跃 session、最后使用时间或按 session 撤销；只能改密使该人类账号全部 session 失效，管理员/操作者看不到 session 审计，也无法单独撤销某个 agent/人类 session。旧 `sessions` 记录依赖 TTL 过期。
- 本地 secret scan 封装/提交前门禁已由 issue #46 补齐（`.githooks/pre-commit` + `scripts/security/precommit_scan.py`，用法见 [secret-scan.md](secret-scan.md)），但**仍需每个 clone 手工执行一次 `git config core.hooksPath .githooks`**，未安装钩子或使用 `--no-verify` 时仍依赖 push/PR 的 CI gitleaks 兜底；尚缺定时历史巡检、发现后自动开私密工单/通知的机制。
- 没有 Git 历史清理自动化/助手：`git-filter-repo`、mirror clone、强制推送、协作者通知、Actions artifact/log 清理均为手工流程，没有仓库内脚本或检查清单驱动；也没有对 fork/PR 缓存清理的自动化。
- 没有 provider 用量/账单异常自动核对或告警：只能人工去 provider 控制台看用量、调用记录与账单。
- 没有 token 使用审计/异常检测：`self-loop token list` 只有 `LAST_USED_AT` 汇总，没有逐次调用审计/撤销后使用告警，也没有“同 token 多处使用”检测。
- 没有自动凭据到期/轮换提醒与 secret manager 集成：环境变量由服务管理器人工维护，`ai-config.json`/`plugins-state.json` 只存环境变量名，缺少轮换排程。
- 没有备份/日志/制品中 secret 的自动过期清理：备份默认不含 `.env`/密钥文件，但旧快照、运行日志、artifact 仍需人工核对与过期。
- 没有事故记录模板/自动化复盘产物（当前用本 runbook 的最小记录表人工填写）；GitHub secret scanning/push protection 的开启状态也需仓库管理员在平台侧人工确认。

---

## 7. 相关文档

- [SECURITY.md](../../SECURITY.md)：漏洞私密报告、HTTPS 反向代理、session/CSRF/token 基线、插件非沙箱边界。
- [PRIVACY.md](../../PRIVACY.md)：本地/自托管数据、密钥与凭据存储范围、删除与备份。
- [docs/23-backup-and-restore.md](../23-backup-and-restore.md)：备份范围（不含 `.env`/密钥文件）、恢复与快照保留。
- [docs/22-github-data-source.md](../22-github-data-source.md)：`TASK_CENTER_GITHUB_TOKEN` 仅从环境变量读取、只读最小权限。
- [docs/ai-gateway.md](../ai-gateway.md)：AI key 只从 `api_key_env` 读取、应急关闭、审计与用量。
- [docs/20-garmin-health.md](../20-garmin-health.md)：Garmin token 位置、环境变量与权限。
- [docs/13-tech-radar.md](../13-tech-radar.md)：`SELF_LOOP_TOKEN`、`TECH_RADAR_AI_API_KEY` 等脚本环境变量。
