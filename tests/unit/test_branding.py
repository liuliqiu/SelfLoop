"""Issue #8: user-visible SelfLoop branding, config compatibility and CLI aliases."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

import task_center.cli.main as cli
from task_center.config import (
    CONFIG_CANDIDATE_NAMES,
    DEFAULT_CONFIG_NAME,
    LEGACY_CONFIG_NAMES,
    init_project,
    load_config,
)

ROOT = Path(__file__).resolve().parents[2]
TEMPLATES = ROOT / "src" / "task_center" / "web" / "templates"


def test_default_config_name_is_self_loop_with_legacy_fallback() -> None:
    assert DEFAULT_CONFIG_NAME == "self-loop.toml"
    assert LEGACY_CONFIG_NAMES == ("task-center.toml",)
    assert CONFIG_CANDIDATE_NAMES == ("self-loop.toml", "task-center.toml")


def test_init_project_generates_self_loop_toml(tmp_path: Path) -> None:
    path = init_project(tmp_path)
    assert path.name == "self-loop.toml"
    assert path.exists()
    assert not (tmp_path / "task-center.toml").exists()
    text = path.read_text(encoding="utf-8")
    assert "self-loop init" in text


def test_load_config_prefers_self_loop_toml_over_legacy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "self-loop.toml").write_text("[server]\nport = 9001\n", encoding="utf-8")
    (tmp_path / "task-center.toml").write_text("[server]\nport = 9002\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("SELF_LOOP_CONFIG", raising=False)
    monkeypatch.delenv("TASK_CENTER_CONFIG", raising=False)
    config = load_config()
    assert config.config_path == (tmp_path / "self-loop.toml").resolve()
    assert config.port == 9001


def test_load_config_reads_legacy_task_center_toml_without_overwriting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    legacy = tmp_path / "task-center.toml"
    legacy.write_text("[server]\nport = 9002\n", encoding="utf-8")
    original = legacy.read_text(encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("SELF_LOOP_CONFIG", raising=False)
    monkeypatch.delenv("TASK_CENTER_CONFIG", raising=False)
    config = load_config()
    assert config.config_path == legacy.resolve()
    assert config.port == 9002
    assert legacy.read_text(encoding="utf-8") == original
    # Explicit legacy path still works.
    explicit = load_config(legacy)
    assert explicit.port == 9002


def test_explicit_path_beats_self_loop_and_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    explicit = tmp_path / "custom.toml"
    explicit.write_text("[server]\nport = 9003\n", encoding="utf-8")
    (tmp_path / "self-loop.toml").write_text("[server]\nport = 9001\n", encoding="utf-8")
    other = tmp_path / "env.toml"
    other.write_text("[server]\nport = 9004\n", encoding="utf-8")
    monkeypatch.setenv("SELF_LOOP_CONFIG", str(other))
    config = load_config(explicit)
    assert config.config_path == explicit.resolve()
    assert config.port == 9003


def test_self_loop_config_env_takes_precedence_over_task_center_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    new_path = tmp_path / "new.toml"
    new_path.write_text("[server]\nport = 9101\n", encoding="utf-8")
    old_path = tmp_path / "old.toml"
    old_path.write_text("[server]\nport = 9102\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TASK_CENTER_CONFIG", str(old_path))
    monkeypatch.setenv("SELF_LOOP_CONFIG", str(new_path))
    assert load_config().port == 9101

    # Legacy env var alone keeps working.
    monkeypatch.delenv("SELF_LOOP_CONFIG")
    assert load_config().port == 9102


def test_self_loop_env_alias_preferred_with_task_center_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "self-loop.toml"
    path.write_text("", encoding="utf-8")
    monkeypatch.setenv("TASK_CENTER_HOST", "127.0.0.1")
    monkeypatch.setenv("TASK_CENTER_PORT", "9103")
    monkeypatch.setenv("SELF_LOOP_PORT", "9104")
    config = load_config(path)
    assert config.port == 9104
    monkeypatch.delenv("SELF_LOOP_PORT")
    assert load_config(path).port == 9103

    monkeypatch.setenv("TASK_CENTER_DATA_DIR", "old-data")
    monkeypatch.setenv("SELF_LOOP_DATA_DIR", "new-data")
    assert load_config(path).data_dir == (tmp_path / "new-data").resolve()


def test_cli_help_init_and_version_use_self_loop_branding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = CliRunner()
    for args in (["--help"], ["serve", "--help"], ["init", "--help"], ["doctor", "--help"]):
        result = runner.invoke(cli.app, args)
        assert result.exit_code == 0, result.output
        assert "self-loop" in result.output

    monkeypatch.chdir(tmp_path)
    init_result = runner.invoke(cli.app, ["init"])
    assert init_result.exit_code == 0, init_result.output
    assert (tmp_path / "self-loop.toml").exists()
    assert "self-loop user create" in init_result.output
    assert "self-loop serve" in init_result.output
    assert "已初始化配置" in init_result.output


def test_template_titles_and_brand_are_self_loop() -> None:
    base = (TEMPLATES / "base.html").read_text(encoding="utf-8")
    assert "<title>{% block title %}SelfLoop{% endblock %}</title>" in base
    assert '<span class="brand-text">SelfLoop<small>v{{ app_version }}</small></span>' in base
    for name in ("login.html", "error.html", "settings.html"):
        text = (TEMPLATES / name).read_text(encoding="utf-8")
        assert "SelfLoop" in text
        assert "Task Center" not in text

    leftovers: list[str] = []
    for template in TEMPLATES.glob("*.html"):
        text = template.read_text(encoding="utf-8")
        if "Task Center" in text:
            leftovers.append(template.name)
    assert leftovers == []


def test_app_title_and_health_contract(config) -> None:
    from task_center.api.app import create_app

    application = create_app(config)
    assert application.title == "SelfLoop"
