from __future__ import annotations

import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest
from scripts.tech_radar.sync import (
    RsyncStats,
    SyncError,
    SyncSettings,
    build_rsync_argv,
    load_sync_settings,
    main,
    parse_rsync_stats,
    sync_all,
)
from tech_radar_helpers import REPO_ROOT


def _clear_sync_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "TECH_RADAR_CONFIG",
        "TECH_RADAR_SYNC_TARGET",
        "TECH_RADAR_SYNC_REMOTE_HOME",
        "TECH_RADAR_SYNC_LOCAL_HOME",
        "TECH_RADAR_SYNC_INCLUDE",
        "TECH_RADAR_SYNC_TIMEOUT",
        "TECH_RADAR_SSH_TARGET",
    ):
        monkeypatch.delenv(name, raising=False)


def _write_config(tmp_path: Path, text: str) -> Path:
    config = tmp_path / "tech-radar.toml"
    config.write_text(text, encoding="utf-8")
    return config


class FakeRunner:
    def __init__(self, results: Sequence[object]) -> None:
        self.results = list(results)
        self.calls: list[tuple[list[str], float]] = []

    def __call__(self, argv: Sequence[str], *, timeout: float) -> subprocess.CompletedProcess[str]:
        self.calls.append((list(argv), timeout))
        result = self.results.pop(0)
        if isinstance(result, BaseException):
            raise result
        assert isinstance(result, subprocess.CompletedProcess)
        return result


def _completed(
    argv: Sequence[str],
    *,
    stdout: str = "",
    stderr: str = "",
    returncode: int = 0,
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=list(argv),
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
    )


def _stats(files: int = 4, size: int = 2048) -> str:
    return f"Number of regular files transferred: {files}\nTotal file size: {size} bytes\n"


def test_load_settings_uses_proxy_ssh_and_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_sync_env(monkeypatch)
    config = _write_config(
        tmp_path,
        """
[proxy]
ssh_target = "omar@example.com"
ssh_command = "ssh"
ssh_options = ["-o", "BatchMode=yes"]

[sync]
remote_home = "~/tech-radar/data"
""",
    )
    settings = load_sync_settings(config)
    assert settings.ssh_target == "omar@example.com"
    assert settings.remote_home == "~/tech-radar/data"
    assert settings.local_home == (tmp_path / "var" / "radar-server").resolve()
    assert settings.include == ("output", "markdown", "raw", "inputs")
    assert settings.ssh_command == "ssh"
    assert settings.ssh_options == ("-o", "BatchMode=yes")
    assert settings.timeout_seconds == 300.0


def test_settings_cli_and_env_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_sync_env(monkeypatch)
    config = _write_config(
        tmp_path,
        """
[proxy]
ssh_target = "proxy@example.com"
ssh_options = ["-o", "BatchMode=yes"]
""",
    )
    monkeypatch.setenv("TECH_RADAR_SYNC_TARGET", "env@example.com")
    monkeypatch.setenv("TECH_RADAR_SYNC_REMOTE_HOME", "~/env-data")
    monkeypatch.setenv("TECH_RADAR_SYNC_LOCAL_HOME", "env-local")
    monkeypatch.setenv("TECH_RADAR_SYNC_TIMEOUT", "12")
    settings = load_sync_settings(
        config,
        ssh_target="cli@example.com",
        remote_home="~/cli-data",
        local_home=tmp_path / "cli-local",
        include=["raw", "output"],
    )
    assert settings.ssh_target == "cli@example.com"
    assert settings.remote_home == "~/cli-data"
    assert settings.local_home == (tmp_path / "cli-local").resolve()
    assert settings.include == ("output", "raw")
    assert settings.timeout_seconds == 12.0


def test_settings_env_include_is_canonical(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_sync_env(monkeypatch)
    config = _write_config(tmp_path, '[proxy]\nssh_target = "omar@example.com"\n')
    monkeypatch.setenv("TECH_RADAR_SYNC_INCLUDE", "raw, output")
    settings = load_sync_settings(config)
    assert settings.include == ("output", "raw")


@pytest.mark.parametrize(
    "include",
    [["db"], [], ["output", "output"]],
)
def test_settings_rejects_invalid_include(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, include: list[str]
) -> None:
    _clear_sync_env(monkeypatch)
    config = _write_config(tmp_path, '[proxy]\nssh_target = "omar@example.com"\n')
    if include == ["output", "output"]:
        settings = load_sync_settings(config, include=include)
        assert settings.include == ("output",)
        return
    with pytest.raises(SyncError):
        load_sync_settings(config, include=include)


@pytest.mark.parametrize("remote", ["~/data;rm", "~/a/../b", "", "/tmp/\x00x"])
def test_settings_rejects_unsafe_remote_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, remote: str
) -> None:
    _clear_sync_env(monkeypatch)
    config = _write_config(tmp_path, '[proxy]\nssh_target = "omar@example.com"\n')
    with pytest.raises(SyncError):
        load_sync_settings(config, remote_home=remote)


@pytest.mark.parametrize("target", ["host:path", "-oProxyCommand", "user@host name"])
def test_settings_rejects_unsafe_ssh_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    _clear_sync_env(monkeypatch)
    config = _write_config(tmp_path, "")
    with pytest.raises(SyncError):
        load_sync_settings(config, ssh_target=target)


def test_settings_requires_ssh_target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_sync_env(monkeypatch)
    config = _write_config(tmp_path, "")
    with pytest.raises(SyncError):
        load_sync_settings(config)


def test_settings_rejects_bad_ssh_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_sync_env(monkeypatch)
    config = _write_config(
        tmp_path,
        """
[proxy]
ssh_target = "omar@example.com"

[sync]
ssh_command = "ssh -v"
""",
    )
    with pytest.raises(SyncError):
        load_sync_settings(config)


def test_build_rsync_argv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_sync_env(monkeypatch)
    settings = SyncSettings(
        config_path=None,
        base_dir=tmp_path,
        ssh_target="omar@example.com",
        remote_home="~/tech-radar/data",
        local_home=tmp_path / "local",
        include=("output", "markdown", "raw"),
        ssh_command="ssh",
        ssh_options=("-o", "BatchMode=yes"),
        timeout_seconds=300.0,
    )
    argv = build_rsync_argv(settings, "output", dry_run=True, verbose=True)
    assert argv[0] == "rsync"
    assert "-az" in argv
    assert "--partial" in argv
    assert "--stats" in argv
    assert "-n" in argv
    assert "-v" in argv
    assert argv[-2] == "omar@example.com:~/tech-radar/data/output/"
    assert argv[-1] == f"{tmp_path / 'local' / 'output'}/"
    assert "BatchMode=yes" in argv[argv.index("-e") + 1]


def test_parse_rsync_stats_supports_old_and_new_output() -> None:
    assert parse_rsync_stats(_stats(12, 4096)) == RsyncStats(files=12, total_bytes=4096)
    old = "Number of files transferred: 3\nTotal file size: 1,024 bytes\n"
    assert parse_rsync_stats(old) == RsyncStats(files=3, total_bytes=1024)
    assert parse_rsync_stats("no stats") == RsyncStats(files=None, total_bytes=None)


def _settings(
    tmp_path: Path,
    include: tuple[str, ...] = ("output", "markdown", "raw"),
) -> SyncSettings:
    return SyncSettings(
        config_path=None,
        base_dir=tmp_path,
        ssh_target="omar@example.com",
        remote_home="~/tech-radar/data",
        local_home=tmp_path / "sync",
        include=include,
        ssh_command="ssh",
        ssh_options=("-o", "BatchMode=yes"),
        timeout_seconds=300.0,
    )


def test_sync_all_success_creates_dirs_and_summary(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = _settings(tmp_path)
    runner = FakeRunner(
        [
            _completed(["rsync"], stdout=_stats(4, 2048)),
            _completed(["rsync"], stdout=_stats(2, 1024)),
            _completed(["rsync"], stdout=_stats(1, 512)),
        ]
    )
    code = sync_all(settings, runner=runner)
    assert code == 0
    assert len(runner.calls) == 3
    assert (settings.local_home / "output").is_dir()
    assert (settings.local_home / "markdown").is_dir()
    assert (settings.local_home / "raw").is_dir()
    output = capsys.readouterr().out
    assert "output: 4 个文件, 2.0 KiB" in output
    assert "同步完成" in output
    assert "未同步 radar.db" in output
    for argv, _ in runner.calls:
        assert not any("radar.db" in part for part in argv)


def test_sync_all_tolerates_missing_inputs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = _settings(tmp_path, include=("output", "markdown", "raw", "inputs"))
    runner = FakeRunner(
        [
            _completed(["rsync"], stdout=_stats()),
            _completed(["rsync"], stdout=_stats()),
            _completed(["rsync"], stdout=_stats()),
            _completed(
                ["rsync"],
                returncode=23,
                stderr=(
                    'rsync: change_dir "/home/alice/tech-radar/data/inputs" failed: '
                    "No such file or directory (2)"
                ),
            ),
        ]
    )
    assert sync_all(settings, runner=runner) == 0
    assert len(runner.calls) == 4
    assert "远端没有 inputs" in capsys.readouterr().err


def test_sync_all_failure_stops_and_reports(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = _settings(tmp_path)
    runner = FakeRunner(
        [
            _completed(["rsync"], returncode=23, stderr="permission denied"),
            _completed(["rsync"]),
        ]
    )
    code = sync_all(settings, runner=runner)
    assert code == 1
    assert len(runner.calls) == 1
    err = capsys.readouterr().err
    assert "同步 output 失败" in err
    assert "permission denied" in err


def test_sync_all_timeout(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    settings = _settings(tmp_path)
    runner = FakeRunner([subprocess.TimeoutExpired(cmd="rsync", timeout=300)])
    assert sync_all(settings, runner=runner) == 1
    assert "超时" in capsys.readouterr().err


def test_sync_all_missing_rsync_raises_sync_error(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    runner = FakeRunner([FileNotFoundError("rsync")])
    with pytest.raises(SyncError, match="rsync"):
        sync_all(settings, runner=runner)


def test_sync_all_dry_run_does_not_create_local_dirs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = _settings(tmp_path, include=("output",))
    runner = FakeRunner([_completed(["rsync"], stdout=_stats())])
    assert sync_all(settings, runner=runner, dry_run=True) == 0
    assert not settings.local_home.exists()
    assert "[dry-run]" in capsys.readouterr().out


def test_sync_all_rejects_symlink_destination(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    settings.local_home.mkdir()
    target = tmp_path / "outside"
    target.mkdir()
    (settings.local_home / "output").symlink_to(target)
    runner = FakeRunner([_completed(["rsync"])])
    with pytest.raises(SyncError, match="符号链接"):
        sync_all(settings, runner=runner)
    assert len(runner.calls) == 0


def test_sync_all_rejects_repo_root(tmp_path: Path) -> None:
    settings = SyncSettings(
        config_path=None,
        base_dir=REPO_ROOT,
        ssh_target="omar@example.com",
        remote_home="~/tech-radar/data",
        local_home=REPO_ROOT,
        include=("output",),
        ssh_command="ssh",
        ssh_options=(),
        timeout_seconds=300.0,
    )
    with pytest.raises(SyncError, match="仓库根目录"):
        sync_all(settings, runner=FakeRunner([]))


def test_main_dry_run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _clear_sync_env(monkeypatch)
    config = _write_config(
        tmp_path,
        """
[proxy]
ssh_target = "omar@example.com"

[sync]
local_home = "synced"
""",
    )
    runner = FakeRunner([_completed(["rsync"], stdout=_stats())])
    code = main(["--config", str(config), "--include", "output", "--dry-run"], runner=runner)
    assert code == 0
    assert len(runner.calls) == 1
    assert str(tmp_path / "synced" / "output") + "/" == runner.calls[0][0][-1]


def test_main_missing_target_returns_config_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _clear_sync_env(monkeypatch)
    config = _write_config(tmp_path, "")
    code = main(["--config", str(config)], runner=FakeRunner([]))
    assert code == 2
    assert "未配置同步 SSH 目标" in capsys.readouterr().err


def test_sync_script_help() -> None:
    result = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "sync_radar.py"), "--help"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    assert "同步" in result.stdout
