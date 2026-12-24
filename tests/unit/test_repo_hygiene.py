"""P5B repository hygiene guards: CI, open-source docs, gitignore and samples.

These tests read repository files only (no network, no real credentials) and
tolerate running from an archive/checkout without ``.git`` metadata.
"""

from __future__ import annotations

import json
import re
import shutil
import tomllib
from pathlib import Path

import yaml

from task_center.config import load_config

ROOT = Path(__file__).resolve().parents[2]
CI_PATH = ROOT / ".github" / "workflows" / "ci.yml"
IGNORE_PATH = ROOT / ".gitignore"
README_PATH = ROOT / "README.md"


def _read(path: Path) -> str:
    assert path.is_file(), f"missing file: {path}"
    return path.read_text(encoding="utf-8")


def test_ci_workflow_exists_and_runs_expected_commands() -> None:
    text = _read(CI_PATH)
    workflow = yaml.safe_load(text)
    assert isinstance(workflow, dict)
    assert "on" in workflow or True in workflow
    jobs = workflow.get("jobs")
    assert isinstance(jobs, dict) and jobs
    steps = [step for job in jobs.values() for step in job.get("steps", [])]
    joined = "\n".join(
        str(step.get("uses", "")) + "\n" + str(step.get("run", "")) for step in steps
    )
    assert "actions/checkout" in joined
    assert "astral-sh/setup-uv" in joined
    for command in (
        "uv sync --all-groups",
        "uv run ruff check .",
        "uv run ruff format --check .",
        "uv run mypy src scripts",
        "uv run pytest -q",
    ):
        assert command in joined, command
    # Python versions must match requires-python (>=3.11).
    pyproject = tomllib.loads(_read(ROOT / "pyproject.toml"))
    requires = pyproject["project"]["requires-python"]
    assert "3.11" in requires
    matrix_versions = [
        str(v)
        for job in jobs.values()
        for v in job.get("strategy", {}).get("matrix", {}).get("python-version", [])
    ]
    assert "3.11" in matrix_versions


def test_open_source_docs_exist_and_are_linked_from_readme() -> None:
    readme = _read(README_PATH)
    for name in ("CONTRIBUTING.md", "PRIVACY.md", "SECURITY.md"):
        content = _read(ROOT / name)
        assert len(content) > 400, name
        assert f"]({name})" in readme or f"({name})" in readme, name
    contributing = _read(ROOT / "CONTRIBUTING.md")
    assert "docs/plugins.md" in contributing
    assert "plugins/template/" in contributing
    assert "owner" in contributing
    assert "ADR" in contributing
    privacy = _read(ROOT / "PRIVACY.md")
    assert "ai_invocations" in privacy
    assert "TASK_CENTER_DATA_DIR" in privacy
    security = _read(ROOT / "SECURITY.md")
    assert "CSRF" in security
    assert "HTTPS" in security
    assert "prompt" in security.lower()


def test_readme_quickstart_mentions_install_and_smoke() -> None:
    readme = _read(README_PATH)
    for needle in (
        "git clone",
        "uv sync --all-groups",
        "self-loop init",
        "self-loop user create",
        "self-loop serve",
        "self-loop --help",
        "task-center.toml",
        "docs/plugins.md",
        "plugins/template/",
        "CONTRIBUTING.md",
        "PRIVACY.md",
        "SECURITY.md",
        "examples/README.md",
        "TASK_CENTER_DATA_DIR",
        "/health",
        "/login",
    ):
        assert needle in readme, needle
    assert re.search(r"\b\d{3,4} tests\b", readme), "README should state the test count"
    assert "## 快速开始" in readme
    assert "## 测试" in readme or "运行测试" in readme


def test_gitignore_covers_runtime_secrets_and_caches() -> None:
    lines = {
        line.strip()
        for line in _read(IGNORE_PATH).splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    for pattern in (
        "var/",
        "output/",
        ".env",
        ".env.*",
        "!.env.example",
        "self-loop.toml",
        "self-loop.local.toml",
        "task-center.toml",
        "task-center.local.toml",
        "tech-radar.local.toml",
        ".venv/",
        "__pycache__/",
        ".pytest_cache/",
        ".mypy_cache/",
        ".ruff_cache/",
        "*.db",
        "*.sqlite",
        ".config/garmin/",
        "garmin-token*",
        "*.pem",
        "*.key",
    ):
        assert pattern in lines, pattern


def test_examples_are_fictional_and_loadable(tmp_path: Path) -> None:
    examples = ROOT / "examples"
    for name in (
        "README.md",
        "self-loop.example.toml",
        "plugins.toml",
        "captures.json",
        "review.json",
    ):
        assert (examples / name).is_file(), name
    examples_readme = _read(examples / "README.md")
    assert "虚构" in examples_readme

    for json_name in ("captures.json", "review.json"):
        payload = json.loads(_read(examples / json_name))
        assert isinstance(payload, dict)
        serialized = json.dumps(payload)
        assert "example.invalid" in serialized or json_name == "review.json"
    captures = json.loads(_read(examples / "captures.json"))["captures"]
    assert captures and all(item["meta"]["example"] is True for item in captures)
    for item in captures:
        link = item.get("link")
        assert not link or "example.invalid" in link

    toml_text = _read(examples / "self-loop.example.toml")
    parsed = tomllib.loads(toml_text)
    assert parsed["server"]["host"] == "127.0.0.1"
    assert parsed["ai"]["provider"] == "mock"
    # The sample config itself must load cleanly in an isolated directory.
    target = tmp_path / "self-loop.toml"
    target.write_text(toml_text, encoding="utf-8")
    config = load_config(target)
    assert config.host == "127.0.0.1"
    assert config.ai.provider == "mock"

    plugins = tomllib.loads(_read(examples / "plugins.toml"))
    assert "plugins" in plugins


def _iter_repo_files() -> list[Path]:
    excluded_dirs = {
        ".git",
        ".venv",
        "var",
        "output",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".uv-cache",
        "node_modules",
    }
    files: list[Path] = []
    for path in ROOT.rglob("*"):
        if not path.is_file():
            continue
        relative = path.relative_to(ROOT)
        if any(part in excluded_dirs for part in relative.parts):
            continue
        files.append(relative)
    return files


def test_no_tracked_secrets_or_runtime_data() -> None:
    forbidden_suffixes = (".db", ".sqlite", ".sqlite3", ".pem", ".key", ".p12", ".pfx")
    forbidden_names = {
        ".env",
        "garmin-token",
        "self-loop.local.toml",
        "task-center.local.toml",
        "tech-radar.local.toml",
    }
    # Build secret-ish patterns dynamically so this test file does not match itself.
    secret_patterns = [
        re.compile("sk" + r"-[A-Za-z0-9]{20,}"),
        re.compile("ghp" + r"_[A-Za-z0-9]{20,}"),
        re.compile("AKIA" + r"[0-9A-Z]{16}"),
        re.compile("-----BEGIN " + r"[A-Z ]*PRIVATE KEY-----"),
    ]
    offenders: list[str] = []
    for relative in _iter_repo_files():
        name = relative.name
        if name in forbidden_names or name.endswith(forbidden_suffixes):
            offenders.append(str(relative))
            continue
        if "var" in relative.parts or "output" in relative.parts:
            offenders.append(str(relative))
            continue
        try:
            text = relative.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for pattern in secret_patterns:
            if pattern.search(text):
                offenders.append(f"{relative}: secret-like pattern")
    assert not offenders, offenders


def test_plugins_template_ready_to_copy(tmp_path: Path) -> None:
    template = ROOT / "plugins" / "template"
    manifest = tomllib.loads(_read(template / "plugin.toml"))
    plugin = manifest["plugin"]
    assert plugin["id"] == "template"
    assert plugin["enabled"] is False
    assert plugin["api_version"] == "1"
    assert (template / "plugin.py").is_file()

    # Copying the template directory yields a directly usable new plugin.
    copied = tmp_path / "plugins" / "my-plugin"
    copied.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(template, copied)
    copied_manifest = tomllib.loads((copied / "plugin.toml").read_text(encoding="utf-8"))
    assert copied_manifest["plugin"]["entrypoint"] == "plugin.py:Plugin"
    assert (copied / "plugin.py").read_text(encoding="utf-8").strip()
