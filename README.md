# SelfLoop

> **SelfLoop 项目说明（P0/P1 基线迁移阶段）**
>
> SelfLoop 是原 Task Center 的插件化 / AI 原生化重构：目标是把通用的「周期复盘 + 自动化执行」内核与个人/集成功能（技术雷达、Garmin 健康/跑步、visuals 出图、服务器同步等）通过插件 SPI 与贡献点解耦，让 AI 作为默认引擎进入「意图 → 捕获 → 计划 → 执行 → 产出 → 复盘 → 上卷」闭环。
>
> - **当前阶段**：基线迁移 **P0（文档/基线）与 P1（做缝：先解耦、不改行为）**，并已进入 P2（插件化起步）与 P3–P5（周期模型、AI Gateway、个人插件抽离、开源打包/CI/文档/样例）。P1 已落地 `ReviewSectionProvider` + `JobHandler`，P2 起步已加 `PluginManifest` / `PluginRegistry` 与 `task-center plugin list|info|enable|disable`。当前共 **827 tests**（`uv run pytest -q`）。当前版本 **v0.5.0**；包名 `task-center`、Python 模块 `task_center`、CLI、URL 路径与配置键保持兼容，**不重命名**。
> - **旧项目保持运行**：旧 `task_center`（`/home/omar/code/task_center`）继续按原方式运行与维护；本仓库从旧工作树复制而来，旧单用户数据后续迁移到默认人类账号空间（见 [docs/migration-strategy.md](docs/migration-strategy.md)）。
> - **许可证**：MIT（见 [LICENSE](LICENSE)），开源范围见 [docs/open-source-scope.md](docs/open-source-scope.md)。
> - **设计事实来源**：SelfLoop 的新架构决策以 `docs/adr/`（ADR-001 ~ ADR-006）与 `docs/planning/` 下的规划输入为准；`docs/01`–`docs/21` 为旧 Task Center 历史设计，在新 ADR 与旧文档冲突时以新 ADR 为准。术语见 [docs/glossary.md](docs/glossary.md)。
> - **用户体系第一步已落地（schema v6）**：本地账号（`human`/`agent`）、密码哈希（stdlib `scrypt`）、登录页、服务端 session + CSRF、API token（Bearer）、CLI `user`/`token` 管理。旧 `safe_mode` 已退役为无安全语义的兼容字段，所有页面登录后可用；`/health` 保持匿名。详见下文「登录与账号」。
>
> **P1 已落地的插件缝**（行为/URL/CLI/配置/状态机均保持不变）：
> - `ReviewSectionProvider`（`task_center.review_sections`）：周总结通过贡献点收集区块，健康/跑步动态区块由内置插件 `health-review`（`plugins/health-review/`）加载时注册；可通过 `register_review_section_provider` / `clear_review_section_providers` / `reset_review_section_providers` 管理。
> - `JobHandler`（`task_center.jobs`）：调度器 tick 不再直接创建 Run，而是构造 `JobContext` 并调用注册的 handler；默认 handler 为 `automation.argv`（封装现有 Task → queued Run 行为）。未来插件可通过 `register_job_handler(handler_id, handler)` 接入自定义异步 handler，详见 [ADR-002](docs/adr/ADR-002-plugin-spi-and-contributions.md) §2.8。
>
> **P2 插件运行时与内置插件**：新增 `task_center.plugin_runtime` 与 `task-center plugin list|info|enable|disable`，支持从项目根 `plugins/<id>/plugin.toml`（或 `plugins/*.toml`）与 `task_center.plugins` entry points 发现插件、校验清单、依赖排序、真实加载贡献点、启停与失败隔离；`[plugins]` 配置可选，旧配置保持兼容；`doctor` 会提示插件错误/禁用状态。内置一方插件（默认启用）：`automation`（脚本/任务/运行/调度）、`review`（周计划/周总结页面与导航、`metrics`/`verify-week` CLI）、`capture`（捕获/收件箱插件壳，P3 落地）、`assistant`（AI 助手插件壳，P4 落地）、`health-review`（周总结健康区块）；禁用 `review` 后 `/planner*` `/summaries*` 404、导航隐藏、`metrics`/`verify-week` 命令消失，核心仍可启动；`plugins/example/` 与 `plugins/template/` 为可加载示例与可复制模板（默认禁用）。进程内插件是受信任代码，**不宣称沙箱**；不自动从 Web 安装。详见 [docs/plugins.md](docs/plugins.md)。
> **P3A 周期领域模型（schema v10）**：新增 `periods`（week / month / quarter / year / multi_year）、`reviews`（四栏 + intent + next_steps，`draft|confirmed|skipped`，人写字段与 `ai_meta` 分离）、`captures`（收件箱）、`evidence`（角色 + 文本快照）、`plan_items`、`boundary_decisions`（跨月周 prev/next，唯一归属、可审计历史）。领域服务：`services/periods.py`、`services/reviews.py`、`services/captures.py`、`services/rollup.py`（上卷覆盖率/缺口/过期标记/父草稿，只汇总已确认子复盘、不覆盖人工内容，多年块只含完整年份并标记未完整覆盖）、`services/period_migration.py`（旧 `planner_*` 只读适配器/幂等迁移）。JSON API（owner 隔离 + 读写权限 + CSRF）：`/api/v1/periods*`（ensure/list/get/close/adapt-legacy）、`/reviews*`（get/save/confirm/skip/evidence）、`/captures*`（CRUD + inbox）、`/plan-items*`、`/boundary-decisions*`、`/rollups*`。旧 `/planner`、`/summaries` 页面行为与旧表保持不变。详见 [ADR-003](docs/adr/ADR-003-boundary-decisions-and-rollup.md) §5 与 [docs/migration-strategy.md](docs/migration-strategy.md)。
> - **开源（P5）**：MIT 许可；包元数据已更新为 SelfLoop（保留 distribution/CLI `task-center`）；新增 CI（`.github/workflows/ci.yml`）、贡献/隐私/安全文档（[CONTRIBUTING.md](CONTRIBUTING.md)、[PRIVACY.md](PRIVACY.md)、[SECURITY.md](SECURITY.md)）、虚构样例（[examples/README.md](examples/README.md)）与仓库卫生守卫测试（`tests/unit/test_repo_hygiene.py`）。
>
> 以下为原 Task Center README 内容（安装 / 运行 / 配置 / 开发指导保持不变）。

本地优先的脚本与任务中心：

## 快速开始（开源安装）

要求 Python 3.11+、[uv](https://docs.astral.sh/uv/) 0.11+、macOS/Linux。前端为 Jinja2 + 原生 JS/CSS，无 Node 构建。SelfLoop 的 Python 导入包仍为 `task_center`、CLI 仍为 `task-center`、PyPI/发行名仍为 `task-center`（兼容旧安装）。

```bash
# 1. 获取代码
git clone https://github.com/liuliqiu/LikeWater.git
cd LikeWater

# 2. 安装依赖（含 dev 组：pytest/ruff/mypy/httpx）
uv sync --all-groups
uv run task-center --help

# 3. 初始化配置与数据目录（生成 task-center.toml 与 var/）
uv run task-center init

# 4. 创建首个 admin 人类账号（首个人类账号自动成为 admin，之后默认 member）
uv run task-center user create admin --password '换成你的强密码'
uv run task-center user list

# 5. 启动服务（默认 http://127.0.0.1:8765），浏览器打开后先登录 /login
uv run task-center serve --open
```

- 仅安装核心运行时（不含开发/测试依赖）：`uv sync`。个人集成依赖（`garmin-fit-sdk`、`garth`）在可选依赖 `garmin`/`personal`/`all` 中，核心不强制。
- 页面与 `/api/v1` 默认需要登录；`/health` 保持匿名；写请求需要 CSRF（页面/同源 API）或 Bearer token（AI 账号/脚本）。详见下文「登录与账号」。
- 首次启动前必须至少有一个账号，否则登录页会提示先运行 `task-center user create`。

### 启动冒烟（在临时目录，不污染仓库）

以下流程在干净副本上用独立临时数据目录与端口验证，命令与结果可复现：

```bash
TMP=$(mktemp -d)
git archive HEAD | tar -x -C "$TMP/proj"     # 或复制工作区但不含 .venv/var/output
cd "$TMP/proj"
uv sync --all-groups
TASK_CENTER_DATA_DIR="$TMP/data" uv run task-center user create admin --password 'Smoke-Test-Passw0rd!'
TASK_CENTER_DATA_DIR="$TMP/data" TASK_CENTER_HOST=127.0.0.1 TASK_CENTER_PORT=18876 \
  uv run task-center serve --no-open --port 18876 &
PID=$!
# 等待启动后验证（期望 health=200、login=200、未登录首页 303 跳转 /login）
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:18876/health
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:18876/login
kill $PID; rm -rf "$TMP"
```

本次 P5B 实测结果（Python 3.13，`uv 0.9.x`）：干净副本 `uv sync --all-groups` 成功，`/health` → `200`，`/login` → `200`，未登录 `/` → `303`（跳转 `/login`）。`TASK_CENTER_DATA_DIR` 决定 SQLite/日志数据目录；`TASK_CENTER_HOST`/`TASK_CENTER_PORT`（或 `serve --host/--port`）覆盖监听地址与端口。

### 运行测试与静态检查

```bash
uv sync --all-groups
uv run pytest -q                 # 当前 827 tests（含架构守卫与仓库卫生测试）
uv run ruff check .
uv run ruff format --check .
uv run mypy src scripts
```

CI（`.github/workflows/ci.yml`）在 Python 3.11 与 3.13 上执行相同命令（`uv sync --all-groups`、`ruff check`、`ruff format --check`、`mypy src scripts`、`pytest -q`），使用 `astral-sh/setup-uv` 与 `uv.lock` 缓存。

### 插件开发

见 [docs/plugins.md](docs/plugins.md)（事实来源）。最小可复制模板：[plugins/template/](plugins/template/)（默认禁用；复制到 `plugins/<my-plugin>/`、改 `plugin.toml` 后 `task-center plugin enable <my-plugin>`）；可加载示例：[plugins/example/](plugins/example/)（默认禁用）。进程内插件是受信任代码，**不宣称沙箱**，不要运行不受信任的插件。

### AI 配置概览

AI Gateway 默认开启但**未配置 model/API key 时不会外发请求**（返回结构化 `unavailable`）。密钥只从环境变量读取：

```bash
export TASK_CENTER_AI_API_KEY='...'       # 不写入仓库/配置
# 可选：[ai] provider/base_url/model、[ai.profiles.*] 或 provider = "mock" 离线/测试
uv run task-center ai status
uv run task-center ai invocations         # 审计（owner 内）
```

详见下文「配置」与 [docs/ai-gateway.md](docs/ai-gateway.md)。

### 可选个人/集成插件

`garmin`（Garmin 健康/跑步）、`visuals`（周数据可视化）、`tech-radar`（技术雷达结果/链接）及 `health-review`（周总结健康区块）是个人/集成插件，默认启用但完全可选：不启用/不配置时不抓取外部数据；需要精简时用 `[plugins] disabled = ["garmin", "visuals", "tech-radar", "health-review"]` 或 `task-center plugin disable <id>` 禁用，核心服务仍可启动。

### 开源文档与样例

- [CONTRIBUTING.md](CONTRIBUTING.md)：开发环境、测试/静态检查、插件开发、架构约束、PR 规范。
- [PRIVACY.md](PRIVACY.md)：本地/自托管数据、AI 外发范围、密钥管理、审计与删除、备份。
- [SECURITY.md](SECURITY.md)：漏洞报告、HTTPS 反向代理、session/CSRF/token、插件非沙箱、prompt 注入边界。
- [examples/README.md](examples/README.md)：**全部虚构**的样例配置、捕获项与复盘 JSON（不含真实个人/健康/Garmin 数据）。
- [LICENSE](LICENSE)（MIT）与 [docs/open-source-scope.md](docs/open-source-scope.md)。把一条已经跑通的 shell 命令导入为可复用脚本，管理参数与任务，在本地 Web 界面中选择文件/目录并主动执行，然后查看输入、输出、错误和简洁摘要。

> **状态：当前包版本 v0.5.0（SelfLoop，兼容 `task-center` v0.4.0 行为）。** v0.1.0 已实现；v0.1.1 支持 `cd`/解释器/`uv run`/`--help` 参数命名；v0.2.0 增加任务级 cron 定时；v0.2.1 增加报告链接代理、点击统计和结果文件查看；v0.2.2 默认安全阅读模式，新增最新结果页和 Markdown 上传；v0.3.0 增加定时成功策略；v0.4.0 增加周计划、周总结、父总结与可选 AI 汇总（schema v5）；v0.5.0 为 SelfLoop 插件化/周期模型/AI Gateway/开源打包里程碑（包名与 CLI 保持兼容）。v0.3.0 规划的 gc、备份、通知、指标尚未实现。定时由 `task-center serve` 进程内调度器执行；只在服务运行时生效。复杂 Bash 命令 wrapper、AI 解析器、interval/condition/YAML/自动重试仍待后续版本。`scripts/` 另含独立的技术雷达抓取/周报/服务器结果同步辅助工具。

## 解决什么问题

很多脚本只在终端里跑过一次，路径、参数和历史都散落着。Task Center 把这条链路收敛：

- **从命令到脚本**：粘贴 `rsync ...` 或 `cd ~/code/scripts && python3 x.py ...`，自动识别工作目录、脚本路径、固定选项和参数。
- **参数化管理**：文本、数字、开关、下拉、文件/目录、多值；可编辑默认值、必填和路径约束。
- **本地 Web UI**：选择脚本 → 表单自动生成 → 文件/目录选择器 → 命令预览 → 执行。
- **历史参数**：最近参数组一键填充，单字段提供历史建议。
- **任务复用**：脚本 + 保存参数 = 任务；可命名、编辑、复制、归档、重跑。
- **运行记录**：参数、实际 argv、cwd、stdout/stderr、退出码、耗时、错误。
- **定时**：每个任务可配置一个 5 段 cron；显示下一次运行；错过超过 60 秒不补跑；同任务运行中跳过。
- **简洁摘要**：成功/失败/超时/取消一行说清；rsync 可从 `--stats` 提取文件数、大小和速度。
- **报告链接代理**：技术雷达周报链接经 Task Center `/l/{id}` 跳转并计数；`/links` 查看关注内容，`/artifacts` 查看结果文件。
- **周计划**：周一到周日七列看板；卡片支持 Markdown、层级 tag（工作/生活 + 子标签）、可选时间段；标签 chip 筛选、前后周切换、选择周弹窗、双击就地编辑。
- **周总结**：每周首次访问自动汇总上一周卡片，按 tag 生成 Markdown；可编辑、重新生成。父总结只能从同级、已结束、无父总结的连续区间创建，避免留下中间未归属总结；详情页以树形展示子总结。
- **周数据可视化**：独立 `/visuals` 页面读取最近 3–12 周指标，用可选外部 imagekit 生成「体重×跑量 combo」和「按周分组训练次数 counts」两张窗口图；每周只显示技术数字。数据未记录时留空，渲染失败只提示、不影响数据表。
- **父总结与追加**：创建父总结优先用 AI 按 tag 汇总，AI 不可用时回退规则汇总；可把已结束的相邻总结追加到父总结，由 AI 合并内容（追加必须启用 AI）。
- **登录与账号**：页面与 `/api/v1` 默认需要登录；密码只存 `scrypt` 哈希，session 只存 token 哈希，写操作校验 CSRF；AI 账号通过 API token 访问。旧安全阅读模式/`--full` 已退役为兼容参数。
- **最新结果**：按当前 ISO 周向前查找 `output/<week>/radar-<week>/`，没有则自动回退最近可用周，展示分类文件头信息。
- **Markdown 上传**：只接受 `.md`/`.markdown`，保存到独立目录，并出现在结果文件根列表。
- **安全基线**：argv 执行、不用 shell；回环绑定、Origin/Host 校验、拒绝 `Origin: null` 写请求；文件访问限制在允许根目录。

## 快速开始

要求 Python 3.11+、uv 0.11+、macOS/Linux。

```bash
# 安装依赖（含开发依赖）
uv sync --all-groups

# 可选：在目标目录生成 task-center.toml 与 var/
uv run task-center init

# 首次使用：创建首个 admin 人类账号（之后创建默认是 member）
uv run task-center user create admin --password '换成你的强密码'
uv run task-center user list

# 启动服务，浏览器访问后先登录（/login）
uv run task-center serve --open
```

所有页面（概览 / 脚本 / 任务 / 运行记录 / 链接 / 最新结果 / 周计划 / 周总结 / 可视化 / 上传 / 结果文件）登录后均可用；`--full` 仍接受但已弃用，不再是安全开关。

1. 「导入脚本」粘贴一条命令：
   ```bash
   rsync -rltv --progress --stats "/Users/liqiuliu/Pictures/照片导出-2026/" "/Volumes/My Passport/Pictures/照片导出2/"
   ```
2. 确认识别结果：`-rltv`/`--progress`/`--stats` 固定，源路径多值，目标目录可不存在；可修改参数显示名、类型和默认值。
3. 保存脚本「照片备份」。
4. 点击「立即运行」，用文件选择器选源/目标，或套用最近参数。
5. 运行结束后查看摘要、stdout、stderr；可把当前参数「保存为任务」以后重跑。
6. 在任务详情页设置 cron 定时；定时只在 `task-center serve` 运行时生效。
7. 生成技术雷达周报后，「最新结果」会自动展示最近一周的分类分册；「结果文件」页可查看全部文件。
8. 退出登录在侧边栏底部；`POST /logout` 会清除服务端 session。

常用命令：

```bash
uv run task-center version
uv run task-center doctor          # 检查配置、目录、数据库、允许根、端口、插件、AI 状态
uv run task-center ai status       # AI Gateway：enabled / profiles / provider / key 可用性
uv run task-center ai prompts      # 内置 PromptRegistry 列表
uv run task-center ai tools        # ToolRegistry 工具与权限
uv run task-center ai invocations  # 最近 AI 调用审计（owner 内）
uv run task-center ai purge --yes  # 删除默认空间 AI 调用审计
uv run task-center plugin list     # 列出发现的插件（--json 可机读）
uv run task-center plugin info example
uv run task-center serve --no-open --port 8876
```

插件目录：项目根 `plugins/<id>/plugin.toml`（或 `plugins/*.toml`），以及 Python entry points（group `task_center.plugins`）。内置插件：

- `automation`（`plugins/automation/`，默认启用）：脚本/任务/运行/调度页面与 `/api/v1/scripts|tasks|runs`，以及 `automation.argv` JobHandler。
- `review`（`plugins/review/`，默认启用）：`/planner*`、`/summaries*` 页面、周计划/周总结导航入口，以及 `metrics set` / `verify-week` CLI；禁用后页面 404、导航隐藏、CLI 命令消失（领域服务仍在 core，可兼容导入；`health-review` 的区块仍由 review 生成的周总结使用）。
- `capture`（`plugins/capture/`，默认启用）：捕获/收件箱插件壳（占位页面 `/capture`、导航、`capture.poll` 占位 JobHandler、`CaptureSource` 占位接口）；P3A/P3B 将实现捕获/收件箱模型，P4B 接入 AI 分类；禁用后核心正常。
- `assistant`（`plugins/assistant/`，默认启用）：AI 助手插件壳（占位页面 `/assistant`、导航、只读 info 路由，不调用真实 AI）；P4A 的 AI Gateway 是内核能力（`task_center.ai_gateway`），P4B 在此基础上实现助手流程；禁用后核心正常。
- `health-review`（`plugins/health-review/`，默认启用）：周总结「本周数据」的 Garmin 健康与跑步动态行；禁用后周总结仍生成但无健康/跑步行，核心服务与 CLI 正常启动。
- `example`（`plugins/example/`，默认禁用）：演示 JobHandler / ReviewSectionProvider / CLI / API / UI nav / Event。
- `template`（`plugins/template/`，默认禁用）：可复制的最小模板（JobHandler / ReviewSectionProvider / CLI），复制到 `plugins/<my-plugin>/` 后 `task-center plugin enable <my-plugin>` 即可启用。

可选配置：

```toml
[plugins]
# enabled = ["example"]   # 白名单；不写则按清单 enabled 默认
# disabled = ["health-review", "review", "capture", "assistant"]

# [plugins.example]
# enabled = false
```

命令：`task-center plugin list|info|enable|disable`、`task-center doctor`。禁用/卸载插件后贡献点会在下次启动时撤销（禁用 `review` 即移除周计划/周总结页面、导航与 `metrics`/`verify-week` CLI；禁用 `health-review` 即移除健康区块）。禁用 `capture`/`assistant` 后占位页面 404、导航隐藏，核心仍可启动。进程内插件不宣称沙箱（是受信任代码），也不从 Web 自动安装；详见 [docs/plugins.md](docs/plugins.md)。

## 配置

默认读取当前目录的 `task-center.toml`；`init` 会生成一份。关键配置：

```toml
[core]
data_dir = "var"
timezone = "Asia/Shanghai"

[server]
host = "127.0.0.1"
port = 8765
open_browser = true

[fs]
# 文件/目录选择器允许访问的根目录
allowed_roots = ["~", "/Volumes"]

[executor]
max_parallel = 2
max_queue = 50
default_timeout = "1h"
kill_grace = "5s"
shutdown_grace = "10s"
max_log_bytes = 104857600

[scheduler]
enabled = true
tick_seconds = 5
batch_size = 50
missed_grace_seconds = 60

[artifacts]
# 结果文件查看页的只读根目录；默认技术雷达输出
roots = ["var/radar"]
# Markdown 上传的独立目录；会自动显示在“结果文件”根列表
upload_dir = "var/radar-uploads"
max_preview_bytes = 1048576
upload_max_bytes = 10485760

[ai]
# AI Gateway 默认开启；应急关闭：enabled = false 或 TASK_CENTER_AI_ENABLED=false
# 不配置 model/API key 时不会外发请求，调用返回结构化 unavailable/降级
provider = "openai"
base_url = "https://api.openai.com/v1"
model = ""                     # 例如 "gpt-4o-mini"；也可只配 profiles
api_key_env = "TASK_CENTER_AI_API_KEY"   # 密钥只从环境变量读取，不写进配置
timeout_seconds = 60
max_input_chars = 48000
max_output_tokens = 4000
temperature = 0.2
prompt_version = "planner-parent-v1"
budget_usd = 10.0              # 每 owner 累计预算上限（USD，0 = 不限制）
rate_limit_per_minute = 60     # 简单限流（0 = 不限制）
max_retries = 1                # provider 可重试错误的重试次数

# 可选：按任务选用模型 profile（cheap/strong/classify/review…）
# 未写字段回退到上面的 [ai] 旧字段；也可用 provider = "mock" 做本地假响应
# [ai.profiles.cheap]
# provider = "openai"
# model = "gpt-4o-mini"
# base_url_env = "TASK_CENTER_CHEAP_BASE_URL"   # 可选：用环境变量覆盖 base_url
# api_key_env = "TASK_CENTER_CHEAP_KEY"
# timeout_seconds = 30
# max_output_tokens = 1000
# temperature = 0.1
# input_cost_per_1k = 0.00015     # 费用估算（USD / 1K tokens）
# output_cost_per_1k = 0.0006
# budget_usd = 2.0                # 可选：该 profile 的 budget 覆盖
# [ai.profiles.strong]
# model = "gpt-4o"
# max_output_tokens = 4000
# [ai.profiles.mock]              # 测试/离线：不访问网络、无需 key
# provider = "mock"
# model = "mock-model"
# default_profile = "default"

[visuals]
# 独立 /visuals 页面的可选出图工具；不配置也能启动，只是页面提示无法出图
imagekit_path = "~/code/ai_image"
output_dir = "output/visuals"
```

- 需要选择 `/mnt`、`/media` 等路径时加入 `allowed_roots` 并重启。
- `/visuals` 需要外部 imagekit 与 Node；可用 `TASK_CENTER_IMAGEKIT_PATH`、`TASK_CENTER_VISUALS_OUTPUT_DIR` 覆盖配置。图片按指标哈希缓存，页面「重新生成」强制刷新。
- 结果文件页只读，且只允许 `[artifacts].roots` 下的 Markdown/JSON/文本文件。
- 定时只在 `task-center serve` 运行时生效；笔记本休眠/关机等同于停机，超过 `missed_grace_seconds` 不补跑。
- 任务以当前用户身份、argv 形式执行；不支持 shell 管道/重定向/变量/未引用通配符。
- 任务继承服务进程环境；暂不提供自定义 env UI。
- AI Gateway（P4A）：默认开启（D4），应急关闭用 `[ai].enabled = false` 或 `TASK_CENTER_AI_ENABLED=false`；密钥只从环境变量读取（`api_key_env`），缺失时返回结构化 `unavailable`，不崩溃；`provider = "mock"` 可离线/测试。CLI `task-center ai status|prompts|tools|invocations|purge` 与 `GET /api/v1/ai/status` 可查看 profile/provider/key 可用性与最近调用；`doctor` 提示 AI 状态。详见 [docs/ai-gateway.md](docs/ai-gateway.md) 与 [ADR-007](docs/adr/ADR-007-ai-gateway-kernel.md)。

## 登录与账号（schema v6）

安全模式（`safe_mode`）已退役：不再通过路径白名单隐藏页面，改为**登录 + 后续归属校验**。数据库 schema v5 会自动迁移到 v6，新增 `users`、`sessions`、`api_tokens`，现有业务数据不动。

### 首次初始化 / Bootstrap

首次启动前先在本机终端创建人类账号（首个人类账号自动成为 `admin`，之后默认 `member`）：

```bash
uv run task-center user create admin --password '你的强密码'
uv run task-center user create alice --password '...'            # member
uv run task-center user create bob --password '...' --admin      # 明确管理员
uv run task-center user set-password admin --password '新密码'    # 同时使该用户旧 session 失效
uv run task-center user list
```

- 人类账号必须设置密码；密码使用 stdlib `hashlib.scrypt` + 随机 salt，存储格式含算法/参数/salt/hash，校验使用恒时比较。
- AI 账号（`--type agent`）无密码、不能设为 admin，且必须由人类账号创建：
  ```bash
  uv run task-center user create helper-ai --type agent --created-by <人类用户 id 或用户名>
  ```
  未提供 `--created-by`、创建者不存在或创建者不是人类账号都会被拒绝。

### 页面登录 / Session / CSRF

- 未登录访问业务页面会 303 跳转到 `/login?next=...`；`/login`、`/health`、`/static/*` 保持匿名。
- `POST /login` 验证用户名密码，成功设置 HttpOnly、SameSite=Lax 的 `tc_session` cookie；`POST /logout` 删除服务端 session。
- 所有会改变状态的请求（页面表单与 `/api/v1` 的 POST/PUT/PATCH/DELETE，`/login` 除外）都需要 CSRF token：请求头 `X-CSRF-Token` 或表单字段 `_csrf`，缺失/错误返回 403 `csrf_invalid`。页面模板与 `static/app.js` 已自动带上。
- Session 默认 7 天过期，可通过 `[server] session_ttl_seconds` 或环境变量 `TASK_CENTER_SESSION_TTL_SECONDS` 调整（最小 60 秒）。
- 登录失败会返回清晰错误「用户名或密码错误」。若还没有任何账号，登录页会提示先运行 `task-center user create`。

### API token（AI 账号 / 脚本）

```bash
# 明文 token 只打印一次；数据库只保存 SHA-256 哈希
uv run task-center token create helper-ai --name automation
uv run task-center token list helper-ai
uv run task-center token revoke <token_id>
```

```bash
curl -H "Authorization: Bearer tc_xxx" http://127.0.0.1:8765/api/v1/scripts
curl -X POST -H "Authorization: Bearer tc_xxx" -H "Content-Type: application/json" \
  -d '{"url":"https://example.com","title":"x"}' http://127.0.0.1:8765/api/v1/links
```

- `/api/v1/*` 未登录返回 401 JSON（`error.code=unauthenticated`）；Bearer token 会查找 active 用户、更新 `last_used_at`，过期或已撤销的 token 返回 401。
- Bearer token 请求不是 cookie 认证，不需要 CSRF token；同源 cookie session 访问 `/api/v1` 写接口仍需要 CSRF。
- 同源页面/API 使用 cookie session；可用 `request.state.current_user`（`id/name/type/role/created_by/status`）或 `task_center.api.deps.get_current_user` 获取当前认证上下文（供后续 owner 过滤使用）。

### HTTPS / 部署安全边界

- 默认建议只监听回环地址 `127.0.0.1`。若需跨主机或公网访问，请置于 HTTPS 反向代理后，并设置 `TASK_CENTER_COOKIE_SECURE=1`（或 `[server] cookie_secure = true`）让 cookie 带 `Secure`；本地 HTTP 回环下 cookie 不带 `Secure`。
- Host/Origin 校验继续保留，`/health` 匿名可用于监控；`/l/{id}` 等跳转在登录后访问。
- 本地 CLI（`user`/`token`）直接操作 SQLite，只应由本机 OS 用户使用；多用户归属过滤/空间隔离在后续阶段实现，当前登录主要提供身份与写操作保护，仍不要把服务直接暴露到公网。

## 技术雷达（可选辅助工具）

`scripts/` 下有一个独立于 Task Center 运行时的抓取/周报工具：抓取 GitHub Trending、AI Index、稀土掘金、Hacker News、Product Hunt、知乎热榜、华尔街见闻最多阅读榜、财联社、凤凰网，以及中指云百城新建/二手住宅价格指数（月度），保存原始响应与 Markdown 源文档，并按五个分类生成周报和过程文档。

```bash
# 每日抓取（也可逐个运行 scripts/fetch/fetch_*.py）
uv run python scripts/fetch/fetch_daily.py

# 每月抓取中指云房价指数（不进入每日任务）
uv run python scripts/fetch/fetch_monthly.py

# 生成上一周周报 + 过程文档
uv run python scripts/report_weekly.py --week last

# 从服务器同步结果到 var/radar-server（output/markdown/raw/inputs，不复制数据库）
uv run python scripts/sync_radar.py

# 从同步文件夹生成周报（不读 SQLite）
uv run python scripts/report_weekly.py \
  --input-dir var/radar-server --output-dir var/radar/output --week 2026-W46

# 启用 Task Center 链接代理：先启动服务，再生成报告
uv run task-center serve --no-open
uv run python scripts/report_weekly.py --week last
```

数据默认写入 `var/radar/`；分类与目录配置见 [tech-radar.toml](tech-radar.toml)，用法见 [scripts/README.md](scripts/README.md) 和 [文档 13](docs/13-tech-radar.md)。来源分为榜单型 `list` 与内容型 `content`（目前中指云、易车）；内容型可选 OpenAI-compatible AI 摘要（默认关闭，失败回退规则摘要），周报链接指向抓取 Markdown。月度源包含中指云百城房价和易车新能源零售品牌/车企榜，易车输出品牌排行、车企排行与子品牌份额（份额分母为榜单内合计）。GitHub 无法直连时，可用 `.env` 的 `TECH_RADAR_PROXY_ENABLED` / `TECH_RADAR_PROXY_URL` 控制代理，用 `tech-radar.local.toml` 配置 SSH SOCKS5 自动隧道；也可在可直连的服务器上使用 `--no-proxy` 运行。服务器结果用 `scripts/sync_radar.py` 回传到 `var/radar-server/`，默认只同步结果文件和便携 `inputs/`、不复制 SQLite；本地周报可用 `--input-dir` 直接读取同步文件夹，并按历史周报抑制重复内容、标注数据周期，默认不按长度分节；输出为 `radar-<week>.md` 总览和 `radar-<week>/` 下的分类分册（如 `AI 算法.md`、`财经.md`）。Task Center 运行时，榜单型周报链接会写入代理 URL，并可用于点击反馈；内容型链接使用 `/artifacts/view`，需 `artifacts.roots` 覆盖数据目录；服务不可用时自动保留原始链接并给出 warning；过程文档始终保留原始链接。结果文件可在 Task Center「结果文件」页只读查看。设计见 [文档 16](docs/16-report-generation-v2.md)。

## 文档

设计文档是项目的唯一事实来源。**v0.1.0 以文档 10 为准，v0.2.0 定时以文档 14 为准，v0.2.1 链接代理以文档 15 为准，v0.2.2 安全阅读模式以文档 17 为准，v0.4.0 周计划/周总结以文档 18 为准**；03–07 描述长期方向。

| 文档 | 内容 |
| --- | --- |
| [docs/10 v0.1.0 设计](docs/10-v0.1.0-design.md) | **v0.1.0 基础设计**：验收、实现状态与已知差异 |
| [docs/README.md](docs/README.md) | 索引、术语、设计先行规则 |
| [01 需求](docs/01-requirements.md) | 长期目标、范围、用户故事、验收标准 |
| [02 架构](docs/02-architecture.md) | 长期架构、组件、技术选型、设计决策 |
| [03 任务定义](docs/03-task-definition.md) | v0.2+ YAML 清单、参数、环境变量、校验 |
| [04 调度与触发器](docs/04-scheduling-and-triggers.md) | 长期 cron/interval/condition 语义 |
| [14 v0.2.0 最小定时](docs/14-v0.2.0-scheduling.md) | **v0.2.0**：任务级 cron、进程内调度器、schema v2 |
| [15 v0.2.1 链接代理与结果文件](docs/15-v0.2.1-link-proxy-and-artifacts.md) | **v0.2.1**：`/l/{id}` 代理、点击统计、`/artifacts`、schema v3 |
| [05 执行与可观测性](docs/05-execution-and-observability.md) | 长期执行、日志、重试、汇总 |
| [06 数据模型](docs/06-data-model.md) | 长期表结构、状态机、事务 |
| [07 接口](docs/07-interfaces.md) | 长期配置、CLI、HTTP API |
| [08 开发指南](docs/08-development.md) | 环境、测试、代码规范、Git 流程 |
| [09 路线图](docs/09-roadmap.md) | 版本节奏、验收标准、风险 |
| [11 命令导入增强](docs/11-command-import-enhancement.md) | v0.1.1 cd 前缀、解释器脚本、uv run 与 --help 参数命名 |
| [12 Bash wrapper 与 AI 解析器](docs/12-ai-parser-and-shell-wrapper.md) | 复杂命令包装、AI 生成解析插件的设计与安全约束 |
| [13 技术雷达](docs/13-tech-radar.md) | 独立抓取/文件归档/周报/过程文档工具 |
| [16 周报 v2](docs/16-report-generation-v2.md) | 文件输入、进展过滤、周期标注、分节、点击反馈 |
| [17 v0.2.2 安全阅读模式](docs/17-v0.2.2-reader-mode.md) | **v0.2.2**：默认安全模式、最新结果页、Markdown 上传、`--full` |
| [18 v0.4.0 周计划与周总结](docs/18-v0.4.0-weekly-planner.md) | **v0.4.0**：周看板、周总结、父总结连续区间、追加、AI 汇总、schema v5 |
| [19 最近周数据可视化](docs/19-weekly-visuals.md) | **v0.4.1**：独立 `/visuals` 页面、planner 指标 → imagekit 场景、缓存与降级 |

贡献者与 AI Agent 还必须阅读 [AGENTS.md](AGENTS.md)。

## 项目结构

```text
.
├── AGENTS.md
├── README.md
├── CONTRIBUTING.md       # 贡献指南（开发/测试/插件/架构约束/PR）
├── PRIVACY.md            # 数据、AI 外发、密钥、审计与删除
├── SECURITY.md           # 漏洞报告与自托管部署安全
├── LICENSE               # MIT
├── pyproject.toml
├── uv.lock
├── .github/workflows/ci.yml  # CI（ruff / mypy / pytest，Python 3.11 + 3.13）
├── docs/                 # ADR、规划、插件指南、历史设计（docs/selfdev 为归档）
├── plugins/              # 插件：automation/review/capture/assistant 通用 + garmin/visuals/tech-radar/health-review 个人可选 + template/example
├── examples/             # 虚构样例（配置、captures/review JSON），不含真实数据
├── scripts/              # 技术雷达/健康等独立辅助工具（不进入服务核心依赖）
├── tech-radar.toml       # 技术雷达路径/抓取/分类配置
├── src/task_center/
│   ├── api/              # FastAPI app、JSON API、页面
│   ├── parsing/          # 命令解析、参数校验、模板渲染
│   ├── storage/          # SQLAlchemy 模型与 SQLite
│   ├── executor/         # 子进程、日志、超时/取消、摘要
│   ├── services/         # 脚本/任务/运行/文件选择/链接/结果文件/上传/周期复盘/可视化/AI
│   ├── web/              # Jinja2 模板 + CSS/JS
│   └── cli/              # init/serve/doctor/version/plugin/user/token/ai
├── tests/                # unit / api（含架构守卫与仓库卫生测试）
└── var/                  # 运行时数据（忽略）
```

## 开发

```bash
uv sync --all-groups
uv run task-center version
uv run ruff check .
uv run ruff format --check .
uv run mypy src scripts
uv run pytest -q
```

当前 **827 tests**（`uv run pytest -q`）。前端为 Jinja2 + 原生 JS/CSS，无 Node 构建。详细约定见 [CONTRIBUTING.md](CONTRIBUTING.md) 与 [docs/08-development.md](docs/08-development.md)。

### 已知差异（v0.1.0）

- 导入向导的槽位角色（固定 ↔ 参数/开关）目前只读；参数定义可编辑，需要不同命令结构时重新导入。
- 复杂 Bash 管道/重定向暂不能导入；Bash wrapper 与 AI 解析器已设计但未实现（见文档 12）。
- 「运行并同时保存任务」拆成「运行」和「保存为任务」两个入口。
- 暂无自动清理/备份/通知/调度；详见文档 10 §17.2。

## 设计先行

任何行为变更都必须先更新 `docs/`，再实现代码；脚本/参数模型、API 路径、状态枚举和配置项属于公开契约。v0.1.0 的详细设计、工作拆分和验收标准见 [docs/10-v0.1.0-design.md](docs/10-v0.1.0-design.md)。

## 许可证

MIT（见 [LICENSE](LICENSE)；SelfLoop 开源范围见 [docs/open-source-scope.md](docs/open-source-scope.md)）。
