# 本地密钥扫描与提交前门禁（issue #46）

> 相关：[SECURITY.md](../../SECURITY.md)（漏洞报告与部署基线）、[docs/security/incident-response.md](incident-response.md)（凭据泄露应急 runbook）、[AGENTS.md](../../AGENTS.md) §13（文档/归档与敏感信息规范）。

**目标**：把密钥与原始运行产物的拦截前移到 **commit 之前**，只放行经过审核的精确合成 fixture；CI 的 `secret-scan` 任务继续保留作为 push / pull_request 之后的兜底，但**不能把 CI 当第一道防线**（CI 在 push 之后才跑，key 已经进入远端历史）。

## 1. 安装（每个新克隆一次）

前置：本机有 `gitleaks`（已验证 8.28.0；建议用 >= 8.19 的官方发布二进制或 `go install`，不要依赖 pip）。CI 的 gitleaks-action 仍单独运行。

```bash
# 1) 确认 gitleaks 可用（安装方式任选：发布页二进制、brew、go install 等）
gitleaks version

# 2) 安装仓库自带的本地 git hook（不需要 pip / pre-commit / 网络）
git config core.hooksPath .githooks

# 3) 确认 hook 生效
git config --get core.hooksPath    # 应输出 .githooks
```

- `.githooks/pre-commit` 调用 `scripts/security/precommit_scan.py --staged`，只依赖 `git`、`gitleaks` 与 Python 标准库；本机没有 `.venv` 时回退到 `python3`。
- 如果团队已有 `pre-commit` 框架，也可用兼容配置 `.pre-commit-config.yaml` 执行同一个脚本（`pre-commit install`）；两种方式二选一即可，本地 hook 不依赖网络。
- hook 未安装时仍可手动运行下方命令，但不会在 commit 时自动拦截。

## 2. 命令

```bash
# 自动：安装 hook 后，每次 git commit 前自动检查「暂存改动」

# 手动：扫描 staged diff（与 hook 完全一致）
python3 scripts/security/precommit_scan.py --staged

# 手动：扫描当前工作树
python3 scripts/security/precommit_scan.py --tree

# 手动：扫描完整 Git 历史（需要完整 clone / fetch-depth: 0）
python3 scripts/security/precommit_scan.py --history

# 等价的原生 gitleaks 命令（--redact 确保不打印完整密钥）
gitleaks git  --config .gitleaks.toml --redact --no-banner .
gitleaks dir  --config .gitleaks.toml --redact --no-banner .
gitleaks git --staged --config .gitleaks.toml --redact --no-banner .
```

检查内容：

1. **拒绝 `docs/selfdev/` 下的原始运行产物**：只允许顶层 `docs/selfdev/YYYY-MM-DD.md`；`session.json`、`trace.jsonl`、`task.yaml`、`result.json` 以及任何子目录/其他扩展名在暂存时直接拒绝（`git add -f` 也绕不过，因为检查的是已暂存路径）。
2. **对暂存改动运行 gitleaks**（`.gitleaks.toml`）：发现问题时退出非零并列出**规则 id、文件、行号与指纹**，配合 `--redact` 不回显完整密钥。

## 3. 当前白名单（精确、可审核）

`.gitleaks.toml` 只保留默认规则与精确的合成 fixture 例外，**不再按目录放行**（没有 `tests/.*`、`examples/.*`、`samples/.*`，也没有整文件放行 `scripts/tech_radar/yiche.py`）：

| 位置 | 规则/范围 | 原因 |
| --- | --- | --- |
| `tests/unit/test_context_builder.py` 第 76 / 81 行 | 路径正则 + `regexTarget = "line"` + 精确字面量，`condition = "AND"` | 密钥脱敏测试的合成假值；同一文件其他行或其他文件的同样值仍会被发现 |
| `scripts/tech_radar/yiche.py` 第 26 行 | 行内 `# gitleaks:allow: public yiche web constant` | 公开前端签名默认常量，只允许这一处例外；文件内其他行仍会被扫描 |
| `tests/fixtures/cassettes/sample.json` 第 7 行 | 路径正则 + `regexTarget = "line"` + 精确 cassette 哈希字面量，`condition = "AND"` | 历史 cassette 缓存键哈希（非凭据）；只放行这一行，其他行/文件仍会被扫描 |
| `.gitleaksignore` 中的历史指纹 | 完整 fingerprint（commit + 路径 + 规则 + 行） | 已从当前树移除的旧合成 fixture 命中；逐条带原因注释，审核后才会新增 |

当前树（`gitleaks dir`）与完整历史（`gitleaks git`）扫描均应为 **0 命中**；CI 的 `secret-scan` 任务继续在每个 push / pull_request 上运行。

## 4. 加白流程（只在确认是合成 fixture 后）

1. **先判断是不是真实凭据**：如果可能是真实 key/token（哪怕只是看起来像），**不要加白**。按 [incident-response.md](incident-response.md) 先轮换/吊销、再清理；不要只删文件或改 commit。
2. **优先消除**：测试尽量使用明显的占位符（`sk-example-...`、`<your-token>`、`Bearer <token>`）或动态拼接，不引入新的高熵字面量。
3. **确需保留合成 fixture 时，按精度从高到低选择**：
   - 行内例外：在确切的 fixture 行尾加注释 `# gitleaks:allow: <原因>`（仅覆盖该行）。
   - `.gitleaks.toml` 精确例外：使用 `[[allowlists]]`，`condition = "AND"`，`paths` 精确到单个文件（`^tests/unit/test_xxx\.py$`），`regexTarget = "line"`，`regexes` 精确匹配该行字面量；**禁止**放行整个目录、禁止用宽泛前缀/环境正则。
   - 历史/无法行内标注的合成 fixture：从 gitleaks JSON 报告取完整 `Fingerprint`，在 `.gitleaksignore` 增加一行并在紧邻注释写原因与审核结论。
4. **同一提交内更新说明**：在 `.gitleaks.toml` / `.gitleaksignore` 注释里写清楚「为什么是合成值」；在新测试或 review 中注明。不要为了通过扫描关闭规则、删除扫描或放宽目录白名单。

## 5. 失败后的处理

- **真实密钥命中**：停止提交；按 incident-response.md 先轮换/吊销。若从未提交，删除工作区值并重新暂存；若已进入本地历史或远端，按 runbook 清理与复盘。
- **合成 fixture 命中**：按第 4 节加精确例外，重新运行 `python3 scripts/security/precommit_scan.py --staged` 后再提交。
- **`docs/selfdev/` 被拒**：把原始产物移到仓库外或忽略目录（如 `var/selfdev-archive/`），只保留整理脱敏后的 `YYYY-MM-DD.md`；用 `git restore --staged <path>` 取消暂存。
- **`gitleaks` 未找到 / 运行失败**：先安装 gitleaks 并确认 `gitleaks version`；hook 会以非零退出并阻止提交。不要用 `git commit --no-verify` 绕过本地拦截。
- **CI 失败但本地通过**：确认本地配置/版本一致（`gitleaks version`、`--config .gitleaks.toml`），以及是否只跑了 staged diff 而 CI 跑全历史；补齐本地检查后仍以「先轮换、后清理」为原则处理真实命中。

## 6. 不做的事

- 不把 CI 当第一道防线，不在 push 之后才依赖扫描发现真实密钥。
- 不重新放开整目录 allowlist，不把真实 key 写入测试、issue、提交信息或文档。
- 不在本 issue 改变已泄露 key 的轮换/吊销 runbook，也不以重写历史代替轮换。
