# Contributing to SelfLoop

SelfLoop（包名/CLI 仍为 `self-loop` / `task_center` 以保持兼容）是一个本地优先、插件化的周期复盘与自动化中心。欢迎 issue、文档、插件与核心改进。

## 开发环境

要求 Python 3.11+ 与 [uv](https://docs.astral.sh/uv/) 0.11+（macOS/Linux）。

```bash
git clone https://github.com/liuliqiu/LikeWater.git
cd LikeWater
uv sync --all-groups        # 安装运行时 + dev 依赖（含 pytest/ruff/mypy/httpx）
uv run self-loop --help
uv run self-loop version
```

不需要 Node 构建（前端为 Jinja2 + 原生 JS/CSS，无打包步骤）。

### 运行测试与静态检查

```bash
uv sync --all-groups
uv run ruff check .
uv run ruff format --check .
uv run mypy src scripts
uv run pytest -q
```

- 测试包含 API 集成、单元测试与架构守卫（`tests/unit/test_architecture_guards.py`、`tests/unit/test_personal_plugins.py`、`tests/unit/test_repo_hygiene.py`）。
- 新增依赖需同步更新 `pyproject.toml` 与 `uv.lock`，并说明许可证兼容性（MIT 兼容；GPL/AGPL 类需先讨论）。
- 个人/集成依赖（`garmin-fit-sdk`、`garth`）放在 `[project.optional-dependencies]` 的 `garmin`/`personal`/`all` 中，不进入核心依赖；`dev` group 仍包含它们以便测试个人插件。

### 启动本地服务

```bash
uv run self-loop init
uv run self-loop user create admin --password '换成你的强密码'
uv run self-loop serve --no-open --port 8876
# http://127.0.0.1:8876/health -> 200；/login -> 200
```

使用临时数据目录做冒烟（不污染仓库）：

```bash
TASK_CENTER_DATA_DIR=/tmp/selfloop-data TASK_CENTER_HOST=127.0.0.1 TASK_CENTER_PORT=8877 \
  uv run self-loop serve --no-open
```

## 插件开发

插件运行时、清单字段、贡献点与生命周期见 [docs/plugins.md](docs/plugins.md)（事实来源）。

- 最小可复制模板：[plugins/template/](plugins/template/)（默认禁用，演示 JobHandler / ReviewSectionProvider / CLI）。
- 完整示例：[plugins/example/](plugins/example/)（默认禁用，演示 API/UI/Event）。
- 流程：`cp -r plugins/template plugins/<my-plugin>` → 修改 `plugin.toml` 的 `id`（kebab-case）/`entrypoint` → `uv run self-loop plugin enable <my-plugin>` → `self-loop plugin info <my-plugin>` / `self-loop doctor`。
- 进程内插件是**受信任代码**，不宣称沙箱；`capabilities` 仅用于展示/审计。不要把不受信任的代码放进 `plugins/`，也不要在 Web 端提供任意插件安装。

## 架构约束

设计事实来源：`docs/adr/ADR-001` ~ `ADR-007`、`docs/glossary.md`、`docs/plugins.md`。提交前请确认：

1. **ADR 优先**：行为/契约变更先改 `docs/` 或新增 ADR；`docs/01`–`docs/21` 为旧设计，冲突时以新 ADR 为准。`docs/selfdev/` 仅保留脱敏后的每日 `YYYY-MM-DD.md` 汇总；原始运行记录不入库。
2. **owner 隔离**：所有业务数据按 owner（local/agent 空间）过滤；任何查询、写操作、API、页面都不得绕开 owner 过滤；跨 owner 访问必须拒绝。新增数据表/服务需带 owner 字段并补充隔离测试（`tests/api/test_isolation_api.py`）。
3. **认证与写保护**：页面/`/api/v1` 默认需要登录；写请求需要 session+CSRF 或 Bearer API token；`/health` 保持匿名。
4. **插件化与依赖方向**：
   - 内核（`src/task_center/`）只定义 SPI/贡献点，不得直接 import 个人模块或插件代码；
   - 个人/集成功能（`garmin`、`visuals`、`tech-radar`、`health-review` 等）放在 `plugins/`，通过贡献点接入；
   - 插件之间通过事件/贡献点/公开服务交互，不互相 import；
   - 核心 app/CLI 不得直接暴露个人路由（由 `test_personal_plugins.py` 守卫）。
5. **不把个人数据/密钥入库**：见 [PRIVACY.md](PRIVACY.md) 与 `.gitignore`；测试用合成 fixture，禁止真实 token、健康数据、个人路径。
6. **安全边界**：见 [SECURITY.md](SECURITY.md)。

## 提交与 PR 规范

- 提交信息使用 Conventional Commits 风格（`feat:`, `fix:`, `docs:`, `test:`, `refactor:`, `chore:`），说明变更动机与范围；关联 issue 用 `#<n>`。
- PR 应聚焦单一主题，描述：改了什么、为什么、如何验证（命令与结果）；包含 UI 变更时附截图或说明（不要含真实个人数据）。
- 合入前需通过：`uv run ruff check .`、`uv run ruff format --check .`、`uv run mypy src scripts`、`uv run pytest -q`（CI 在 Python 3.11 与 3.13 上运行）。
- 本地提交前安全门禁：新克隆执行一次 `git config core.hooksPath .githooks`（需 `gitleaks` 在 PATH），staged 合成密钥与 `docs/selfdev/` 原始运行产物会被拒绝；命令、精确白名单与加白/失败处理见 [docs/security/secret-scan.md](docs/security/secret-scan.md)。
- CI 供应链：新增或升级 `.github/workflows/` 的第三方 action 必须固定到 40 位 commit SHA 并在行尾写 `# vX.Y.Z`（禁止 `@vN`/`@main`），然后通过 PR 评审；依赖审计用 `uv run python scripts/security/dependency_audit.py --out dependency-audit-report.md --audit-level high`（high/critical 失败；限时例外需在 `.github/dependency-audit-exceptions.json` 填原因与到期日并经 PR 审批）。SHA 升级流程、Dependabot PR 处理与漏洞分诊见 [docs/security/dependency-audit.md](docs/security/dependency-audit.md)。
- 新功能/修复需带测试；架构/契约变更需更新文档或 ADR；不要提交 `var/`、`.env`、本地 db/密钥，或 `docs/selfdev/` 下的 JSON/YAML/JSONL/日志运行产物；仅可提交脱敏后的 `docs/selfdev/YYYY-MM-DD.md` 汇总。
- 提交贡献即同意以 MIT 许可证发布（见 [LICENSE](LICENSE)）。
