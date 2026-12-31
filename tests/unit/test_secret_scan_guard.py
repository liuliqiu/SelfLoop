"""Issue #46: local pre-commit secret scan, allowlist tightening and selfdev path guard."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml
from scripts.security import precommit_scan

ROOT = Path(__file__).resolve().parents[2]


def _synthetic_key() -> str:
    # Built at runtime so this test file itself never contains a secret-shaped literal.
    return "sk-" + "abcdef1234567890" * 2


def _run(
    cmd: list[str], cwd: Path, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    merged = os.environ.copy()
    if env:
        merged.update(env)
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        env=merged,
        capture_output=True,
        text=True,
        check=False,
    )


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return _run(["git", *args], repo)


def _init_hooked_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "scripts" / "security").mkdir(parents=True)
    (repo / "tests" / "unit").mkdir(parents=True)
    (repo / "docs" / "selfdev").mkdir(parents=True)
    (repo / "scripts" / "tech_radar").mkdir(parents=True)
    shutil.copytree(ROOT / ".githooks", repo / ".githooks")
    shutil.copy(ROOT / "scripts" / "security" / "precommit_scan.py", repo / "scripts" / "security")
    # Package marker so the repo's python import path can still resolve scripts.* helpers.
    (repo / "scripts" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "scripts" / "security" / "__init__.py").write_text("", encoding="utf-8")
    for name in (".gitleaks.toml", ".gitleaksignore", ".gitignore"):
        shutil.copy(ROOT / name, repo / name)
    shutil.copy(ROOT / "tests" / "unit" / "test_context_builder.py", repo / "tests" / "unit")
    shutil.copy(ROOT / "scripts" / "tech_radar" / "yiche.py", repo / "scripts" / "tech_radar")
    assert _git(repo, "init", "-q").returncode == 0
    assert _git(repo, "config", "user.email", "test@example.invalid").returncode == 0
    assert _git(repo, "config", "user.name", "test").returncode == 0
    assert _git(repo, "config", "core.hooksPath", ".githooks").returncode == 0
    return repo


def _commit_env() -> dict[str, str]:
    return {"PYTHON": sys.executable}


def test_invalid_selfdev_paths_only_allow_daily_summary() -> None:
    allowed = [
        "docs/selfdev/2026-12-30.md",
        "docs/selfdev/2027-01-01.md",
        "docs/other.md",
        "tests/fixtures/selfdev/session.json",
    ]
    rejected = [
        "docs/selfdev/2026-12-30/session.json",
        "docs/selfdev/2026-12-30/trace.jsonl",
        "docs/selfdev/2026-12-30/task.yaml",
        "docs/selfdev/2026-12-30/result.json",
        "docs/selfdev/nested/2026-12-30.md",
        "docs/selfdev/2026-12-30-extra.md",
        "docs/selfdev/README.md",
        "docs/selfdev/session.json",
    ]
    assert precommit_scan.invalid_selfdev_paths(allowed) == []
    assert precommit_scan.invalid_selfdev_paths(rejected) == rejected


def test_hook_script_exists_executable_and_documented() -> None:
    hook = ROOT / ".githooks" / "pre-commit"
    assert hook.is_file()
    assert os.access(hook, os.X_OK)
    text = hook.read_text(encoding="utf-8")
    assert "scripts/security/precommit_scan.py" in text
    assert "core.hooksPath" in text
    docs = (ROOT / "docs" / "security" / "secret-scan.md").read_text(encoding="utf-8")
    assert "git config core.hooksPath .githooks" in docs
    assert "precommit_scan.py --staged" in docs
    assert "gitleaks:allow" in docs
    assert ".gitleaksignore" in docs
    assert "incident-response.md" in docs
    agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert "git config core.hooksPath .githooks" in agents
    assert "docs/security/secret-scan.md" in agents
    assert "不能把它当第一道防线" in agents or "不是第一道防线" in agents


def test_pre_commit_config_runs_same_script() -> None:
    parsed = yaml.safe_load((ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
    hooks = [hook for repo in parsed["repos"] for hook in repo["hooks"]]
    assert any("precommit_scan.py --staged" in hook["entry"] for hook in hooks)


def test_gitleaks_config_has_no_directory_allowlist() -> None:
    config = tomllib.loads((ROOT / ".gitleaks.toml").read_text(encoding="utf-8"))
    assert config["extend"]["useDefault"] is True
    legacy = config.get("allowlist")
    if isinstance(legacy, dict):
        paths = legacy.get("paths") or []
        assert not any(
            marker in str(path)
            for path in paths
            for marker in ("tests/.*", "examples/.*", "samples/.*", "yiche.py")
        )
    allowlists = config.get("allowlists") or []
    for entry in allowlists:
        paths = entry.get("paths") or []
        for path in paths:
            assert not str(path).endswith(".*"), path
            assert "yiche" not in str(path), path
        assert entry.get("condition") == "AND", entry
    # Public yiche constant is an inline single-line exception, not a whole-file allowlist.
    yiche = (ROOT / "scripts" / "tech_radar" / "yiche.py").read_text(encoding="utf-8")
    lines = [line for line in yiche.splitlines() if line.startswith("DEFAULT_PC_SECRET = ")]
    assert len(lines) == 1
    assert "gitleaks:allow" in lines[0]
    for entry in allowlists:
        for path in entry.get("paths") or []:
            assert "yiche" not in str(path), path


def test_ci_keeps_secret_scan_on_push_and_pr() -> None:
    ci_text = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    workflow = yaml.safe_load(ci_text)
    triggers = workflow.get("on") or workflow.get(True)
    assert isinstance(triggers, dict)
    assert "push" in triggers
    assert "pull_request" in triggers
    assert "secret-scan" in workflow["jobs"]


def test_selfdev_raw_artifacts_rejected_even_with_git_add_force(tmp_path: Path) -> None:
    repo = _init_hooked_repo(tmp_path)
    for name in ("session.json", "trace.jsonl", "task.yaml", "result.json"):
        path = repo / "docs" / "selfdev" / "2026-12-30" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"synthetic": true}\n', encoding="utf-8")
        assert _git(repo, "add", "-f", str(path.relative_to(repo))).returncode == 0
    result = _run(["git", "commit", "-m", "should fail"], repo, env=_commit_env())
    assert result.returncode == 1
    output = result.stdout + result.stderr
    assert "docs/selfdev/" in output
    for name in ("session.json", "trace.jsonl", "task.yaml", "result.json"):
        assert name in output
    # Path policy fails before gitleaks, so no commit happened.
    assert _git(repo, "rev-parse", "--verify", "HEAD").returncode != 0


def test_allowed_selfdev_daily_summary_is_not_blocked_by_path_policy(tmp_path: Path) -> None:
    repo = _init_hooked_repo(tmp_path)
    summary = repo / "docs" / "selfdev" / "2026-12-30.md"
    summary.write_text("# 2026-12-30\n", encoding="utf-8")
    assert _git(repo, "add", "docs/selfdev/2026-12-30.md").returncode == 0
    assert precommit_scan.staged_paths(repo) == ["docs/selfdev/2026-12-30.md"]
    assert precommit_scan.invalid_selfdev_paths(precommit_scan.staged_paths(repo)) == []


@pytest.mark.skipif(shutil.which("gitleaks") is None, reason="gitleaks binary not installed")
def test_hook_blocks_staged_synthetic_secret_without_echoing_it(tmp_path: Path) -> None:
    repo = _init_hooked_repo(tmp_path)
    assert _git(repo, "add", "-A").returncode == 0
    init = _run(["git", "commit", "-m", "init"], repo, env=_commit_env())
    assert init.returncode == 0, init.stdout + init.stderr
    assert _git(repo, "log", "--oneline", "-1").stdout.strip().startswith("")

    key = _synthetic_key()
    leaked = repo / "tests" / "unit" / "test_new_unregistered.py"
    leaked.write_text(f'api_key = "{key}"\n', encoding="utf-8")
    assert _git(repo, "add", "tests/unit/test_new_unregistered.py").returncode == 0
    result = _run(["git", "commit", "-m", "should fail"], repo, env=_commit_env())
    output = result.stdout + result.stderr
    assert result.returncode == 1
    assert "generic-api-key" in output
    assert "tests/unit/test_new_unregistered.py" in output
    assert key not in output
    assert _git(repo, "rev-list", "--count", "HEAD").stdout.strip() == "1"


@pytest.mark.skipif(shutil.which("gitleaks") is None, reason="gitleaks binary not installed")
def test_registered_fixtures_and_yiche_constant_not_false_positive(tmp_path: Path) -> None:
    repo = _init_hooked_repo(tmp_path)
    assert _git(repo, "add", "-A").returncode == 0
    init = _run(["git", "commit", "-m", "init"], repo, env=_commit_env())
    assert init.returncode == 0, init.stdout + init.stderr
    assert _git(repo, "rev-list", "--count", "HEAD").stdout.strip() == "1"

    # Existing registered synthetic lines and public yiche constant are already committed.
    # Adding a new key inside yiche.py must still be caught (no whole-file allowlist).
    yiche = repo / "scripts" / "tech_radar" / "yiche.py"
    yiche.write_text(
        yiche.read_text(encoding="utf-8") + f'\n# api_key = "{_synthetic_key()}"\n',
        encoding="utf-8",
    )
    assert _git(repo, "add", "scripts/tech_radar/yiche.py").returncode == 0
    result = _run(["git", "commit", "-m", "should fail"], repo, env=_commit_env())
    output = result.stdout + result.stderr
    assert result.returncode == 1
    assert "scripts/tech_radar/yiche.py" in output
    assert "generic-api-key" in output
    assert _synthetic_key() not in output
