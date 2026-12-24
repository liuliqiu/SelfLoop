import tomllib
from pathlib import Path

from typer.testing import CliRunner

from task_center import __version__
from task_center.cli import app

ROOT = Path(__file__).resolve().parents[2]


def test_version_command_prints_version() -> None:
    result = CliRunner().invoke(app, ["version"])

    assert result.exit_code == 0
    assert result.stdout.strip() == f"self-loop {__version__}"


def test_help_lists_version() -> None:
    result = CliRunner().invoke(app, ["--help"])

    assert result.exit_code == 0
    assert "version" in result.stdout
    assert "self-loop" in result.stdout


def test_console_scripts_include_self_loop_primary_and_task_center_alias() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    scripts = pyproject["project"]["scripts"]
    assert scripts["self-loop"] == "task_center.cli:app"
    assert scripts["task-center"] == "task_center.cli:app"
