from typer.testing import CliRunner

from task_center import __version__
from task_center.cli import app


def test_version_command_prints_version() -> None:
    result = CliRunner().invoke(app, ["version"])

    assert result.exit_code == 0
    assert result.stdout.strip() == f"task-center {__version__}"


def test_help_lists_version() -> None:
    result = CliRunner().invoke(app, ["--help"])

    assert result.exit_code == 0
    assert "version" in result.stdout
