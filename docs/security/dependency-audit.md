# CI 供应链：Action 固定与依赖漏洞审计（issue #49）

> 相关：[SECURITY.md](../../SECURITY.md)（漏洞报告与部署安全基线）、[secret-scan.md](secret-scan.md)（提交前密钥扫描）、[incident-response.md](incident-response.md)（凭据泄露应急 runbook）。

**目标**：降低 CI 供应链风险——第三方 GitHub Actions 不再跟随可变 tag，Python 依赖有定时/PR 漏洞审计，并且升级与例外都必须走可审核的 PR。

## 1. 第三方 Action 固定到完整 SHA

`.github/workflows/` 中所有第三方 action 都固定到 **40 位完整 commit SHA**，并在行尾注释版本号：

```yaml
- uses: actions/checkout@11d5960a326750d5838078e36cf38b85af677262 # v4.4.0
- uses: astral-sh/setup-uv@d4b2f3b6ecc6e67c4457f6d3e41ec42d3d0fcb86 # v5.4.2
- uses: gitleaks/gitleaks-action@ff98106e4c7b2bc287b24eaf42907196329070c7 # v2.3.9
- uses: actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02 # v4.6.2
```

禁止 `@v4`、`@v5`、`@main` 等可变引用：tag 可被上游重新指向，等于把 CI 代码执行权交给上游的最新提交。当前固定版本（2026-12-31 通过 `git ls-remote` / GitHub API 解析并核对）：

| Action | 版本 | Commit SHA |
| --- | --- | --- |
| `actions/checkout` | `v4.4.0` | `11d5960a326750d5838078e36cf38b85af677262` |
| `astral-sh/setup-uv` | `v5.4.2` | `d4b2f3b6ecc6e67c4457f6d3e41ec42d3d0fcb86` |
| `gitleaks/gitleaks-action` | `v2.3.9` | `ff98106e4c7b2bc287b24eaf42907196329070c7` |
| `actions/upload-artifact` | `v4.6.2` | `ea165f8d65b6e75b540449e92b4886f43607fa02` |

### 1.1 如何升级 SHA（必须走 PR）

1. **解析真实 commit**（不要手写或猜测 SHA）：

   ```sh
   # 方式 A：git ls-remote（带 ^{} 的行是 tag 指向的 commit；只有一行时取该行）
   git ls-remote https://github.com/actions/checkout.git 'refs/tags/v4.4.0' 'refs/tags/v4.4.0^{}'

   # 方式 B：gh api（annotated tag 需要再解一次 tag 对象）
   gh api repos/actions/checkout/git/ref/tags/v4.4.0 --jq .object
   # 若 .object.type == "tag"，再执行：
   gh api repos/actions/checkout/git/tags/<sha> --jq .object.sha
   ```

2. **替换 SHA 并同步行尾注释**：workflow 里的 `@<40位SHA> # vX.Y.Z` 一起改；注释是给人看的版本信息，也是仓库卫生测试的检查项。
3. **阅读 release notes / diff**：重点看权限、inputs 默认值、Node/Docker 运行时变化；大版本升级按“可能破坏 CI”处理。
4. **通过 PR 评审并等 CI 全绿**（`test`、`secret-scan`、`dependency-audit`）后合入；不要直接改 `main`。
5. **不做自动合并**：Dependabot 的 `github-actions` PR 只负责提出升级，仍需人工确认 SHA、版本注释、权限没有扩大。

### 1.2 权限最小化与 checkout 凭据

- 所有 workflow 顶层保持 `permissions: contents: read`；job 不额外申请写权限（不需要 `contents: write` / `pull-requests: write` / `id-token: write`）。
- 不使用 `pull_request_target`，不把 secrets 暴露给 fork PR。
- `actions/checkout` 在不需要凭据的 job（`test`、`secret-scan`、`dependency-audit`）统一加 `persist-credentials: false`，避免 `GITHUB_TOKEN` 留在 `.git/config` 被后续步骤读取。
- `secret-scan` 仍只在 push/PR 之后运行；本地第一道门禁见 [secret-scan.md](secret-scan.md)。

## 2. Dependabot 配置与 PR 处理

`.github/dependabot.yml` 覆盖两类生态（均为每周一 03:00 UTC，`open-pull-requests-limit: 5`）：

| 生态 | 覆盖内容 | 分组 |
| --- | --- | --- |
| `github-actions` | `.github/workflows/*.yml` 中的 action 引用 | `minor`/`patch` 合并一组；`major` 单独一组 |
| `uv` | `uv.lock`（运行时依赖 + dev 依赖组） | `minor`/`patch` 合并一组；`major` 单独一组 |

**不启用自动合并**（本 issue 明确不做），尤其大版本必须人工评审。处理 Dependabot PR 的流程：

1. **看版本跨度与 changelog**：`major` 分组单独评审；确认是否有 breaking change、是否属于本 issue 范围（不改大版本、不改发布流程）。
2. **等 CI 全绿**：`test`（3.11/3.13 的 ruff/format/mypy/pytest）、`secret-scan`、`dependency-audit` 必须通过；`uv.lock` 变更必须随 PR 一起提交。
3. **`github-actions` PR**：确认仍是 40 位 SHA + 行尾 `# vX.Y.Z` 注释，确认没有新增不必要的权限、`pull_request_target` 或未固定 action；必要时本地 `git diff` 检查 `.github/workflows/`。
4. **`uv` PR**：确认 `pyproject.toml` 约束仍符合预期（例如 `garth>=0.5,<0.6` 不被意外放宽）；涉及大版本的 PR 不要直接合并，先记录原因，或拆分为只升安全补丁版本。
5. **不要直接自动合并有 breaking change 的 PR**；若 PR 引入新的 high/critical 漏洞或破坏测试，关闭/保持打开并说明原因，等上游修复或手工改最小安全范围。
6. 合并后在本地复核：`uv sync --all-groups`、`uv run ruff check .`、`uv run ruff format --check .`、`uv run mypy src scripts`、`uv run pytest -q`。

## 3. 依赖漏洞审计（`uv.lock` + OSV）

### 3.1 本地运行

审计脚本是纯标准库的 `scripts/security/dependency_audit.py`，直接查询公开 OSV API（等价于对 `uv.lock` 跑 OSV-Scanner / `pip-audit`，不需要额外安装未固定版本的工具）：

```bash
# 生成可读 Markdown 报告；high/critical 且未被例外覆盖时退出码非 0
uv run python scripts/security/dependency_audit.py \
  --lockfile uv.lock \
  --exceptions .github/dependency-audit-exceptions.json \
  --out dependency-audit-report.md \
  --audit-level high

# 用预取的 OSV 结果离线复现（CI/评审/测试可用）
uv run python scripts/security/dependency_audit.py --input /tmp/osv-results.json --out /tmp/report.md
```

脚本行为：

1. 解析 `uv.lock` 中所有 registry（PyPI）包；跳过本地 editable 项目 `task-center`。
2. 调用 `https://api.osv.dev/v1/querybatch` 查询每个锁定版本，再拉取命中的漏洞详情。
3. 严重级别优先取 OSV `database_specific.severity`；缺失时按 `severity[].score` 的 CVSS v3 向量计算基础分（`critical`/`high`/`moderate`/`low`）；仍无法判定时按 `unknown` 处理，**按 high 级别保守失败**（fail closed）。
4. 生成 Markdown 报告：摘要表（各严重级别 active/excepted 计数）、发现列表（包、版本、advisory、级别、状态、链接）、已应用例外、过期例外、错误信息。
5. 默认阈值 `high`：**active 的 high/critical 漏洞导致退出码 1**；low/moderate 只列出供分诊，不阻塞。配置/网络/例外文件错误导致退出码 2（fail closed）。
6. `--out` 写文件；CI 同时把报告打到日志并作为 artifact 上传（保留 30 天）。

### 3.2 CI 与定时任务

`.github/workflows/dependency-audit.yml` 在 `push`（main）、`pull_request`、每周一 03:15 UTC 的 `schedule` 以及 `workflow_dispatch` 运行：

1. `actions/checkout`（固定 SHA + `persist-credentials: false`）。
2. `python3 scripts/security/dependency_audit.py --lockfile uv.lock --exceptions .github/dependency-audit-exceptions.json --out dependency-audit-report.md --audit-level high`。
3. `if: always()` 用固定 SHA 的 `actions/upload-artifact` 上传 `dependency-audit-report.md`（`if-no-files-found: ignore`），失败时也能在 Actions run 页面下载报告。

PR 上审计可选失败，但定时（每周）与 main push 是强制门禁；报告始终可从 Actions artifact 与日志查看。

## 4. 例外（临时、限时、可审核）

例外文件是仓库自有 allowlist：`.github/dependency-audit-exceptions.json`，默认空数组。**不允许静默全局豁免**（不写 ignore-all、不关闭 job、不跳过审计）。

每条例外必须包含：

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `id` | 是 | advisory 编号（如 `GHSA-xxxx-xxxx-xxxx`，也匹配 aliases / CVE） |
| `reason` | 是 | 为什么暂时不能升级/修复；不能为空 |
| `expires` | 是 | 到期日 `YYYY-MM-DD`（UTC）；到期后自动失效 |
| `package` | 否 | 限定包名（建议填写，缩小范围） |
| `approved_by` | 否 | 审批人/PR 链接；建议与评审记录一起填写 |

示例：

```json
{
  "exceptions": [
    {
      "id": "GHSA-xxxx-xxxx-xxxx",
      "package": "example-package",
      "reason": "上游修复版本与 garth<0.6 冲突，跟踪 issue #123，等待上游发布兼容补丁",
      "expires": "2027-01-31",
      "approved_by": "PR #124 review"
    }
  ]
}
```

规则：

- **例外必须单独开 PR** 修改 `.github/dependency-audit-exceptions.json`，并在 PR 描述/评审中说明原因、影响范围、到期日与替代缓解措施；由维护者（owner）审批后合入。
- 例外只作用于匹配的 advisory（可再按 `package` 限定），不影响其他漏洞。
- 到期日必须是合法 `YYYY-MM-DD`；**过期例外不再生效**，仍存在的漏洞会重新导致审计失败，报告在“Expired exceptions”列出过期条目。续期需要新的到期日并重新评审（不能在旧 PR 里静默改日期）。
- 文件损坏、缺 `id`/`reason`/`expires`、日期格式错误都会让审计直接失败并列出原因。
- 不允许为了通过审计而删除审计 job、降低 `--audit-level`、关闭 fail-closed 逻辑或添加“忽略所有”的配置。

## 5. 发现依赖漏洞后的分诊

1. **确认可利用性**：看 OSV/GHSA 的描述、受影响版本范围、CVSS 向量与是否影响 SelfLoop 的实际用法（默认本地回环、单用户/小团队；插件为非沙箱受信任代码）。仍不确定时按高风险处理。
2. **先确认是否已修复**：检查 `uv.lock` 当前锁定版本、`pyproject.toml` 约束与上游最新补丁版本；能升级就打补丁升级 PR。
3. **最小修复优先**：在 `pyproject.toml` 收窄/提升版本约束并 `uv lock` 更新 `uv.lock`，运行 `uv sync --all-groups` 与本地验证（ruff/format/mypy/pytest）。若修复版本跨大版本，遵循“不改依赖大版本”的范围：先记录，评估替代方案或等待兼容版本。
4. **临时例外仅作缓冲**：若暂时无法升级，按第 4 节添加限时例外（原因 + 到期日 + 审批），并在 issue/PR 跟踪；到期前必须修复或续期。
5. **验证**：本地或 CI 重新运行 `scripts/security/dependency_audit.py`，确认目标漏洞不再出现在 active findings，报告结果贴到 PR。
6. **需要写文档时**：在 PR/issue 记录处理结论（升级版本、例外审批或接受风险的理由），不要把真实凭据/内部地址写进报告或文档。
