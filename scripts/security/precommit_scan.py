"""Local security gate for commits (issue #46).

Two checks run for ``--staged`` (the default):
1. Reject raw run artifacts staged under ``docs/selfdev/``; only
   ``docs/selfdev/YYYY-MM-DD.md`` summaries are allowed, even with ``git add -f``.
2. Run ``gitleaks git --staged`` with ``.gitleaks.toml`` and a redacted report;
   findings print rule id, file and line without echoing the full secret.

``--tree`` scans the current working tree and ``--history`` scans full git
history (both are manual commands; CI keeps its own gitleaks job).

Standard library only; requires ``gitleaks`` in PATH. See
``docs/security/secret-scan.md`` for install, allowlist and failure handling.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

SELFDEV_PREFIX = "docs/selfdev/"
SELFDEV_SUMMARY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\.md$")
GIT_TIMEOUT_SECONDS = 120.0
SCAN_TIMEOUT_SECONDS = 600.0


class ScanError(RuntimeError):
    """Raised when the scan cannot run or git/report output is unusable."""


def repo_root(repo: Path | None = None) -> Path:
    cwd = repo if repo is not None else Path.cwd()
    result = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=False,
        timeout=GIT_TIMEOUT_SECONDS,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        raise ScanError(f"不在 Git 仓库中（git rev-parse --show-toplevel 失败）: {detail}")
    return Path(result.stdout.strip())


def resolve_repo(repo: Path | None = None) -> Path:
    """Resolve the repo path, preferring the nearest directory with .gitleaks.toml."""
    start = (repo if repo is not None else Path.cwd()).resolve()
    if (start / ".gitleaks.toml").is_file():
        return start
    for candidate in start.parents:
        if (candidate / ".gitleaks.toml").is_file():
            return candidate
    return repo_root(start)


def staged_paths(root: Path) -> list[str]:
    result = subprocess.run(
        ["git", "diff", "--cached", "--name-only", "-z", "--diff-filter=ACMR"],
        cwd=str(root),
        capture_output=True,
        text=True,
        check=False,
        timeout=GIT_TIMEOUT_SECONDS,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        raise ScanError(f"无法读取暂存文件列表: {detail}")
    return [entry for entry in result.stdout.split("\0") if entry]


def invalid_selfdev_paths(paths: list[str]) -> list[str]:
    invalid: list[str] = []
    for path in paths:
        if not path.startswith(SELFDEV_PREFIX):
            continue
        relative = path[len(SELFDEV_PREFIX) :]
        if "/" in relative or not SELFDEV_SUMMARY_RE.match(relative):
            invalid.append(path)
    return invalid


def find_gitleaks() -> str:
    binary = shutil.which("gitleaks")
    if binary is None:
        raise ScanError(
            "未找到 gitleaks。请先安装 gitleaks（建议 >= 8.19，8.28 已验证）并确保在 PATH 中；"
            "安装方式见 docs/security/secret-scan.md。"
        )
    return binary


def _gitleaks_command(mode: str, binary: str, config: Path, report: Path) -> list[str]:
    common = [
        "--config",
        str(config),
        "--redact",
        "--no-banner",
        "--report-format",
        "json",
        "--report-path",
        str(report),
    ]
    if mode == "staged":
        return [binary, "git", "--staged", *common, "."]
    if mode == "tree":
        return [binary, "dir", *common, "."]
    return [binary, "git", *common, "."]


def _load_findings(report: Path) -> list[dict[str, Any]]:
    if not report.is_file():
        return []
    raw = report.read_text(encoding="utf-8").strip()
    if not raw:
        return []
    data: Any = json.loads(raw)
    if not isinstance(data, list):
        raise ScanError("gitleaks 报告格式异常（期望 JSON 数组）")
    findings: list[dict[str, Any]] = []
    for item in data:
        if isinstance(item, dict):
            findings.append(item)
    return findings


def _format_finding(item: dict[str, Any]) -> str:
    file_name = str(item.get("File") or "<unknown>")
    line = item.get("StartLine") or "?"
    rule = str(item.get("RuleID") or "<unknown>")
    commit = str(item.get("Commit") or "").strip()
    fingerprint = str(item.get("Fingerprint") or "").strip()
    location = f"{file_name}:{line}"
    if commit:
        location = f"{commit[:7]}:{location}"
    extra = f" fingerprint={fingerprint}" if fingerprint else ""
    return f"  - {location} rule={rule}{extra}"


def _run_gitleaks(mode: str, root: Path, config: Path) -> list[dict[str, Any]]:
    if not config.is_file():
        raise ScanError(f"缺少 gitleaks 配置: {config}")
    binary = find_gitleaks()
    with tempfile.TemporaryDirectory(prefix="selfloop-gitleaks-") as temp_dir:
        report = Path(temp_dir) / "report.json"
        command = _gitleaks_command(mode, binary, config, report)
        try:
            result = subprocess.run(
                command,
                cwd=str(root),
                capture_output=True,
                text=True,
                check=False,
                timeout=SCAN_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired as exc:
            raise ScanError(f"gitleaks 运行超时（{SCAN_TIMEOUT_SECONDS:.0f}s）") from exc
        if result.returncode == 0:
            return []
        if result.returncode == 1:
            try:
                return _load_findings(report)
            except (OSError, json.JSONDecodeError, ScanError) as exc:
                detail = result.stderr.strip() or result.stdout.strip()
                raise ScanError(f"gitleaks 报告解析失败: {exc}; {detail}") from exc
        detail = result.stderr.strip() or result.stdout.strip()
        raise ScanError(f"gitleaks 运行失败（exit {result.returncode}）: {detail}")


def run_check(mode: str, repo: Path | None = None) -> int:
    try:
        root = resolve_repo(repo)
        if mode == "staged":
            bad = invalid_selfdev_paths(staged_paths(root))
            if bad:
                print(
                    "提交被拒绝：docs/selfdev/ 只允许脱敏后的 YYYY-MM-DD.md 汇总，"
                    "禁止原始运行产物（session.json/trace.jsonl/task.yaml/result.json 等）：",
                    file=sys.stderr,
                )
                for path in bad:
                    print(f"  - {path}", file=sys.stderr)
                print(
                    "处理：git restore --staged <path> 并移到仓库外或 var/；"
                    "说明见 AGENTS.md §13 与 docs/security/secret-scan.md。",
                    file=sys.stderr,
                )
                return 1
        findings = _run_gitleaks(mode, root, root / ".gitleaks.toml")
    except ScanError as exc:
        print(f"安全检查失败：{exc}", file=sys.stderr)
        return 2

    if not findings:
        target = {"staged": "暂存改动", "tree": "当前工作树", "history": "完整 Git 历史"}[mode]
        print(f"安全检查通过：{target}未发现疑似密钥（配置 .gitleaks.toml）。")
        return 0

    target = {"staged": "暂存改动", "tree": "当前工作树", "history": "完整 Git 历史"}[mode]
    print(
        f"提交/扫描被拒绝：{target}中发现 {len(findings)} 处疑似密钥（已脱敏，不显示完整值）：",
        file=sys.stderr,
    )
    for item in findings:
        print(_format_finding(item), file=sys.stderr)
    print(
        "处理：移除疑似密钥并重新暂存；若确认为合成 fixture，按 docs/security/secret-scan.md "
        "添加精确例外（gitleaks:allow、路径+行 allowlist 或 .gitleaksignore 指纹），"
        "不要放行整个目录，也不要把真实密钥写入测试或 issue。",
        file=sys.stderr,
    )
    return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="运行本地安全门禁：拒绝 docs/selfdev 原始产物并用 gitleaks 扫描暂存改动。"
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--staged", action="store_true", help="扫描暂存改动（默认，pre-commit 使用）"
    )
    group.add_argument("--tree", action="store_true", help="扫描当前工作树")
    group.add_argument("--history", action="store_true", help="扫描完整 Git 历史")
    parser.add_argument("--repo", help="Git 仓库路径（默认当前目录）")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    mode = "tree" if args.tree else "history" if args.history else "staged"
    repo = Path(args.repo) if args.repo else None
    return run_check(mode, repo)


if __name__ == "__main__":
    raise SystemExit(main())
