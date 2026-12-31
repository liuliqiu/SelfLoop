# 08 开发指南

> **版本说明（v0.1.0）**：v0.1.0 已实现 FastAPI + Jinja2 + 原生 JS 的本地 Web UI，无 Node 构建；新增 `jinja2`、`python-multipart` 依赖。先阅读 [10-v0.1.0-design.md](10-v0.1.0-design.md)。

## 1. 环境要求

- Python 3.11+；开发使用 `.python-version`（3.13）。
- [uv](https://docs.astral.sh/uv/) 0.11+。
- macOS 或 Linux；v1 不支持 Windows（依赖 POSIX 进程组与 `fcntl`）。
- 不需要外部数据库、消息队列或服务。

## 2. 初始化与常用命令

```bash
# 安装依赖（含开发依赖），生成/更新 .venv 与 uv.lock
uv sync --all-groups

# 运行 CLI
uv run self-loop --help
uv run self-loop version
uv run self-loop serve --no-open
uv run self-loop doctor

# 技术雷达辅助工具（独立于运行时）
uv run python scripts/fetch/fetch_daily.py
uv run python scripts/fetch/fetch_daily.py --no-proxy
uv run python scripts/fetch/fetch_monthly.py --no-proxy
uv run python scripts/report_weekly.py --week last

# 测试
uv run pytest
uv run pytest -q tests/unit/test_parsing.py
uv run pytest -q tests/unit/test_tech_radar_*.py

# 静态检查
uv run ruff check .
uv run ruff format --check .
uv run mypy src scripts

# 自动修复格式与可自动修复的 lint
uv run ruff format .
uv run ruff check --fix .
```

`uv.lock` **必须提交**，保证可复现安装。CI/发布使用 `uv sync --locked --all-groups`。

如果 `uv` 的缓存目录不可写（例如受限沙箱），可设置 `UV_CACHE_DIR` 到可写目录：

```bash
export UV_CACHE_DIR="${TMPDIR:-/tmp}/uv-cache-task-center"
```

## 3. 项目布局

```text
src/task_center/
├── __init__.py          # __version__
├── __main__.py          # python -m task_center
├── config.py            # 配置模型与加载
├── timeutil.py          # 时间/时长/格式化
├── errors.py            # 领域异常
├── parsing/             # v0.1.0：命令解析、槽位、rsync 规则
├── storage/             # SQLite 表、引擎、仓储
├── executor/            # v0.1.0：子进程、日志、超时、取消
├── services/            # 应用服务；links/artifacts/results/uploads
├── api/                 # FastAPI JSON API
├── web/                 # Jinja2 模板 + 静态 CSS/JS；/results、/uploads、/links、/artifacts
│   ├── templates/
│   └── static/
├── cli/                 # Typer 命令与输出
├── scheduler/           # v0.2.0：进程内 cron 调度循环
├── manifests/           # 后续：YAML 清单
└── triggers/            # 后续：cron/interval/condition

scripts/                 # 独立辅助工具：技术雷达抓取/周报（不进入服务进程）
tech-radar.toml          # 技术雷达路径/抓取/代理与规则文件入口配置
radar.toml                # 雷达分类与分类规则单文件配置（tags/keywords/source_defaults/fallback/scoring）
tech-radar.local.toml    # 本机覆盖（忽略）；SSH 隧道参数
.env                     # 本机环境（忽略）；代理开关/地址、SelfLoop URL
```

分层约定：

- `parsing`、`timeutil` 不依赖数据库/网络/CLI，便于单元测试。
- `storage` 只负责持久化，不包含业务判断。
- `services` 编排用例与事务；Web/CLI 不直接调用仓储层。
- `executor` 只负责「执行已入队的运行」，不决定是否创建运行。
- `web` 只做渲染和交互，不包含业务规则；所有写操作走 API/services。
- API schema 与领域模型分离；不要把 SQLAlchemy 模型直接返回给客户端。
- v0.2.0 启动 `scheduler`；v0.2.1 新增 links/artifacts；v0.2.2 新增 `services/results.py`、`services/uploads.py` 和安全模式路径白名单；v0.3.0 新增定时成功策略（schema v4）；`manifests`/`triggers` 仍未实现，可暂不存在。

### 3.1 大服务拆分与兼容门面（issue #13）

为避免单文件过大、职责混杂，两个核心服务已按工作流/职责拆分为包，并保留原模块路径作为 **import 门面**（现有 `from task_center.services import ...` / `services.ai_workflows` / `services.planner_summaries` 调用与测试 mock 路径不变，URL/API/行为不变）：

- `services/ai_workflows/`：`__init__.py` 门面 re-export 原公共 API 及测试用到的内部辅助；`_common.py`（常量、owner 校验、草稿字段解析、AI 草稿载荷、建议序列化等共享辅助）；`weekly.py`（周复盘预备）；`coach.py`（输出陪练）；`rollup_draft.py`（上卷草稿）；`capture.py`（捕获分类/建议决策）；`plan.py`（计划建议/列表/采纳/忽略）；`maintenance.py`（维护扫描）；`feedback.py`（AI 反馈）。
- `services/planner_summaries/`：`__init__.py` 门面；`_common.py`（标签常量、prompt、元数据与 `summary_dict`/`get_summary` 等）；`crud.py`（总结 CRUD/列表/详情/周期查询）；`weekly.py`（周总结生成/校验/自动补全）；`parent.py`（父总结规划与创建）；`append.py`（追加到父总结）；`render.py`（正文渲染与 prompt 辅助）；`health.py`（健康段落追加与跑步标记清理）；`regenerate.py`（重新生成）；`suggestions.py`（父总结建议）。

约定：子模块单向依赖 `_common`/`crud`/`render` 等基础模块，禁止反向 import 门面以避免循环；新增工作流放对应子模块并从门面导出；`tests/unit/test_architecture_guards.py`（health/visuals 隔离）与 `tests/unit/test_services_split.py`（门面 API、子模块独立导入、文件规模）提供守卫。

其余 >500 行服务（`health_runs`、`planner_metrics`、`requests`、`periods`、`reviews`、`planner`、`rollup`）本次**不强制拆分**：它们职责相对单一或调用面广，拆分收益低于回归风险；后续可按同一「包 + 门面」模式逐个迁移，优先拆出纯渲染/校验辅助。

## 4. 编码规范

### 4.1 Python

- 目标 Python 3.11；使用 `from __future__ import annotations`（如需）与内置泛型。
- 所有公开函数/方法必须有类型标注；避免 `Any`，必要时说明原因。
- 数据模型优先使用 `@dataclass(frozen=True)` 或 Pydantic；领域枚举使用 `StrEnum`。
- I/O 一律异步（数据库、HTTP、子进程）；纯计算保持同步。
- 禁止在事件循环中执行阻塞文件 I/O、`time.sleep`、同步 HTTP、`subprocess.run`。
- `scripts/` 是独立同步 CLI，不进入服务进程，允许使用同步 HTTP/SQLite/文件 I/O；不得被 `src/task_center/` 导入。
- 捕获异常时只捕获预期类型；不要用裸 `except` 吞掉 `CancelledError`。
- 路径使用 `pathlib.Path`；时间使用带时区的 `datetime`，禁止 naive datetime 进入存储层。
- 日志使用 `logging.getLogger(__name__)`，不要 `print`（CLI 用户输出除外）。

### 4.2 命名与文件

- 模块/函数/变量：`snake_case`；类：`PascalCase`；常量：`UPPER_SNAKE_CASE`。
- 一个文件一个主要职责；超过约 400 行考虑拆分。
- 对外契约（清单字段、API 字段、枚举值）不得随意改名。
- 新增依赖必须说明理由，并更新 `pyproject.toml` 与本文档。

### 4.3 错误与日志

- 领域错误定义在 `errors.py`，携带机器可读 `code` 与上下文。
- CLI 将领域错误映射为退出码（见 07）；API 映射为 HTTP 状态与错误结构。
- 不向用户暴露堆栈；`-v` 或服务端日志保留堆栈与 request id。
- 不记录环境变量全量、参数明文（运行记录除外）；任务日志/错误/下载默认统一脱敏（issue #47），原始日志仅通过 `raw_logs` 显式 opt-in；用户正文与材料原文不改写。

### 4.4 时间与随机

- 通过 `Clock` 注入 `now()`、`sleep()`；生产实现使用 UTC。
- 调度、重试、冷却的计算必须可用假时钟测试，禁止在业务代码直接 `datetime.now()`。
- jitter 使用可注入的随机源，测试时可固定种子。

### 4.5 数据库

- 所有写操作使用事务；运行创建（含 save_as_task）与终态更新必须原子提交。
- 避免在事务中执行子进程、网络或长时间文件操作。
- 仓储方法返回领域对象或行数据，不返回 Session。
- 时间统一写 UTC；JSON 字段使用 `json.dumps(..., sort_keys=True, ensure_ascii=False)`。
- v0.1.0 表结构以 [10-v0.1.0-design.md](10-v0.1.0-design.md) §11 为准；长期模型见 `docs/06-data-model.md`。

### 4.6 Web 前端（v0.1.0）

- 交互规范见 [ui-interaction-guidelines.md](ui-interaction-guidelines.md)：首屏 SSR + 渐进增强、无内联脚本、同页局部加载优先、可恢复状态写入 query/hash、原生 `<dialog>` 弹窗与动态初始化、loading/错误反馈、只读/CSRF 与测试约定。新页面与交互改造默认遵循。
- Jinja2 自动转义；用户内容不拼 HTML，日志/命令/参数用 `textContent` 渲染。
- 不使用内联 `<script>`/`onclick`；CSP 允许 `script-src 'self'`。页面不再注入 API token，交互脚本使用外部 JS。
- 写请求校验 `Origin`/`Host`，拒绝 `Origin: null`；不启用 CORS；默认只监听回环地址。
- 不使用 CDN、Node、npm、Vite；静态资源提交到 `src/task_center/web/static/`。
- 参数文件/目录只能通过 `/api/v1/fs/*` 浏览；结果文件通过只读 `/artifacts` 访问，服务端只允许 `artifacts.roots`；Markdown 上传写入独立的 `artifacts.upload_dir`。
- 周计划/周总结内容使用共享 `render_markdown`（`html=False`、`linkify=False`、启用 table、禁用 image），模板用 `|safe` 输出；原始 HTML 被转义。
- 默认安全模式是服务端路径白名单，不能只靠隐藏导航；`--full` 才显示管理页面。
- API 封装统一处理错误结构、Host/Origin 拒绝和网络重试；错误用 toast/字段错误展示。
- 日志中的 ANSI/控制字符在显示前清理；保留原始文件供下载。
- 页面在 1280px 桌面宽度完整可用；不做移动端适配。

## 5. 测试策略

### 5.1 分层

| 层 | 位置 | 内容 | 依赖 |
| --- | --- | --- | --- |
| 单元 | `tests/unit/` | 命令解析、槽位、参数校验、模板渲染、摘要、路径规则、链接登记/去重/点击、最新周扫描、Markdown 上传、周计划/周总结/父总结/追加/AI 客户端、技术雷达解析/分类/报告/链接代理 | 无网络；技术雷达用 tmp_path 和 fixture；AI 用假 transport |
| 集成 | `tests/integration/` | SQLite 临时库、仓储、执行真实短脚本、超时/取消、fs API | tmp_path、子进程 |
| API | `tests/api/` | httpx ASGITransport、Origin、错误码、分页、日志、代理跳转、artifacts、安全模式、上传、周计划/周总结页面与父总结/追加流程 | 临时 app |
| 端到端 | `tests/e2e/` | 启动服务/解析/运行/查询；浏览器手工验收 | 本机端口、临时目录 |

### 5.2 约定

- 使用 `pytest` + `pytest-asyncio`（`asyncio_mode = "auto"`）。
- 每个测试使用 `tmp_path` 创建独立数据目录，不污染仓库。
- 子进程测试使用 `sys.executable -c "..."`，避免依赖外部命令；测试超时用例要确保进程被清理。
- API 测试不监听真实端口（ASGITransport）；e2e 选择随机空闲端口。
- 不访问网络；需要外部状态时用临时文件模拟。技术雷达的 HTTP 客户端通过 `FakeHttpClient` 注入，fixture 放 `tests/unit/fixtures/tech_radar/`；SOCKS5 用本机假服务器测试，SSH 隧道用假进程测试。
- 新功能必须包含失败路径测试（非法输入、超时、取消、路径越界、Origin 拒绝）。
- v0.1.0 目标覆盖率：解析器/参数/摘要 ≥ 85%，整体 ≥ 75%。当前全量 **580 tests**（包版本 0.4.0，含 v0.4.1 可视化）；覆盖率是参考，不替代断言质量。

### 5.3 必测清单（v0.1.0）

- 用户 rsync 示例的解析、源/目标识别、末尾 `/` 保留。
- shell 元字符、通配符、变量展开被拒绝。
- 参数类型/必填/多值/路径存在性校验。
- 文件选择器根目录限制、`..`/符号链接逃逸拒绝。
- 执行成功/非零退出/超时/取消/启动失败的状态与日志。
- 服务重启后未完成运行标记 interrupted。
- 通用摘要与 rsync stats 摘要；摘要失败回退。
- Origin/Host 校验并拒绝 `Origin: null` 写请求；日志 XSS/控制字符清理。
- v0.2.1：链接 URL 校验/去重/点击、`/l/{id}` 302、报告摘要链接映射、`/links`、`/artifacts` 路径/符号链接/大小/Markdown 转义。
- v0.2.2：安全模式路由白名单、最新周选择/回退、Markdown 上传/拒绝/路径穿越、上传目录出现在 artifacts。

## 6. Git 工作流

- 主分支：`main`；功能分支可选（`feat/...`、`fix/...`），小改动可直接在 `main` 提交。
- 提交粒度：一个提交做一件事；文档、实现、测试尽量在同一提交序列内闭合。
- 提交信息使用 Conventional Commits：

```text
feat(parsing): recognize rsync source and destination
feat(web): add script import wizard
fix(executor): kill process group on timeout
docs(v0.1.0): clarify parameter history
test(summary): cover rsync stats parsing
chore(deps): add jinja2
```

- 允许的类型：`feat`、`fix`、`docs`、`test`、`refactor`、`chore`、`perf`、`build`、`ci`。
- 不提交：`.venv/`、`var/`、日志、数据库、密钥、`.env`、`self-loop.local.toml`、`tech-radar.local.toml`。
- 不重写已推送的历史；本地未推送的整理可以 rebase。
- 提交前运行：`uv run ruff check . && uv run ruff format --check . && uv run mypy src scripts && uv run pytest`。
- 提交前安全门禁：新克隆执行一次 `git config core.hooksPath .githooks`（需本机 `gitleaks` 在 PATH），之后 commit 会自动拒绝 staged 的 `docs/selfdev/` 原始产物并扫描 staged diff；手动命令、精确白名单与失败处理见 [security/secret-scan.md](security/secret-scan.md)。CI 的 `secret-scan` 在 push/PR 之后运行，只作兜底。

## 7. 设计先行流程

每个功能按以下顺序：

1. **确认需求**：v0.1.0 更新 `docs/10-v0.1.0-design.md`；长期需求更新 `docs/01-requirements.md`。
2. **写设计**：修改对应设计文档；明确字段、状态、错误、边界。
3. **记录决策**：影响架构的选择写入版本设计或 `docs/02-architecture.md` 的决策表。
4. **实现**：代码 + 测试；不实现文档外的行为。
5. **更新文档**：接口、数据模型、路线图状态同步更新。
6. **自检**：类型、lint、测试、手工冒烟。
7. **提交**：按提交规范拆分。

变更类型与必须更新的文档：

| 变更 | 文档 |
| --- | --- |
| v0.1.0 脚本/参数/UI/执行/摘要 | 10、09 |
| v0.2+ 任务清单字段 | 03、07 |
| 触发器语义 | 04、09 |
| 运行状态/错误分类 | 10（v0.1.0）、05、06 |
| 表结构/索引 | 10（v0.1.0）、06 |
| CLI 命令/参数/退出码 | 10（v0.1.0）、07、README |
| API 端点/字段/错误码 | 10（v0.1.0）、07 |
| 配置项 | 10（v0.1.0）、07、02 |
| 依赖/构建方式 | 08、pyproject |
| 版本范围/里程碑 | 09、10 |

## 8. 调试

```bash
# 启动本地 Web UI + 执行器
uv run self-loop serve --open

# 自检
uv run self-loop doctor

# 提高日志级别
uv run self-loop serve -v

# 查看数据库（开发库，v0.1.0）
sqlite3 var/task-center.db '.tables'
sqlite3 var/task-center.db 'select id, script_name, status from runs order by created_at desc limit 10;'
```

常见问题：

- **数据目录锁冲突**：已有 `serve` 进程；先停止，或使用不同 `data_dir`。
- **端口占用**：`--port` 换端口。
- **命令解析不对**：检查是否含 shell 元字符；确认使用 rsync 规则还是通用模式。
- **选不到目录**：检查 `[fs] allowed_roots` 是否包含该路径，修改后重启。
- **运行立即失败**：看 `spawn_error`，检查 cwd、可执行文件、权限。
- **页面 403 / 上传 `origin_invalid`**：检查 Host/Origin；写请求的 `Origin` 必须与浏览器地址栏的 scheme/host/port 一致。使用 `127.0.0.1`/`localhost` 访问，或绑定 `0.0.0.0` 后用实际 IP/域名访问；不要混用 `localhost` 与 `127.0.0.1`。反向代理应保留原始 `Host` 或设置 `X-Forwarded-Host`；现代浏览器的 `Sec-Fetch-Site` 可兜底。Safari/WebKit 若因 `Referrer-Policy: no-referrer` 把同源表单的 `Origin` 变成 `null`，服务已改用 `same-origin`；升级后强制刷新页面。仍失败时看服务日志中“拒绝 Origin”的 origin/host/forwarded 值。
- **日志为空**：任务可能未 flush；检查运行状态与日志文件。

## 9. 发布与版本

- 版本遵循 SemVer；v1.0 前允许破坏性变更，但必须写迁移说明。
- 发布步骤（规划）：更新 `__version__` 与 `pyproject.toml` → 更新文档/路线图 → `uv build` → 打 tag `vX.Y.Z`。
- 1.0 前引入 Alembic 与 CHANGELOG；发布包不包含 `var/` 与示例运行数据。
- 构建产物：wheel + sdist；入口 `self-loop`。

## 10. 完成定义（Definition of Done）

一个变更只有满足以下条件才算完成：

- [ ] 设计文档已更新，且与实现一致。
- [ ] 公开行为有测试（含失败路径）。
- [ ] `uv run ruff check .` 通过。
- [ ] `uv run ruff format --check .` 通过。
- [ ] `uv run mypy src scripts` 通过。
- [ ] `uv run pytest` 全部通过。
- [ ] 手工冒烟：导入一条命令、运行一次、查看日志与摘要。
- [ ] 没有提交运行时数据或密钥。
- [ ] 路线图/README 的状态（如适用）已更新。

## 11. 工具配置约定

- 行宽 100；`ruff` 启用 `E,F,I,UP,B,SIM,RUF`，测试文件放宽断言相关规则。
- `mypy` 对 `src` 与 `scripts` 启用严格类型检查；测试文件可放宽。
- `pytest` 默认 `testpaths = ["tests"]`，`asyncio_mode = "auto"`，`pythonpath = ["."]` 以导入 `scripts.tech_radar`。
- 构建后端 `uv_build`，包名 `self-loop`，导入名 `task_center`。
