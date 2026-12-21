"""Sync radar result files from a remote server over SSH/rsync."""

from __future__ import annotations

import argparse
import os
import re
import shlex
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, TextIO

from .config import ConfigError, load_config_data, repo_root
from .dotenv import load_dotenv
from .proxy import DEFAULT_SSH_OPTIONS

SUBDIRS = ("output", "markdown", "raw", "inputs")
# DEFAULT_REMOTE_HOME = "~/tech-radar/data"
DEFAULT_REMOTE_HOME = "~/code/task_center/var/radar/"
DEFAULT_LOCAL_HOME = "var/radar-server"
DEFAULT_TIMEOUT_SECONDS = 300.0

_SSH_TARGET_RE = re.compile(
    r"^[A-Za-z0-9._][A-Za-z0-9._-]*"
    r"(?:@[A-Za-z0-9._][A-Za-z0-9._-]*)?$"
)
_REMOTE_HOME_RE = re.compile(r"^[A-Za-z0-9._~/-]+$")
_SSH_COMMAND_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
_FILES_RE = re.compile(
    r"^Number of (?:regular )?files transferred:\s*([\d,]+)\s*$",
    re.MULTILINE,
)
_TOTAL_RE = re.compile(r"^Total file size:\s*([\d,]+) bytes\s*$", re.MULTILINE)


class SyncError(ValueError):
    """Raised when sync configuration or execution fails."""


@dataclass(frozen=True, slots=True)
class SyncSettings:
    config_path: Path | None
    base_dir: Path
    ssh_target: str
    remote_home: str
    local_home: Path
    include: tuple[str, ...]
    ssh_command: str
    ssh_options: tuple[str, ...]
    timeout_seconds: float


@dataclass(frozen=True, slots=True)
class RsyncStats:
    files: int | None
    total_bytes: int | None


class Runner(Protocol):
    def __call__(
        self, argv: Sequence[str], *, timeout: float
    ) -> subprocess.CompletedProcess[str]: ...


def load_sync_settings(
    config_path: str | Path | None = None,
    *,
    ssh_target: str | None = None,
    remote_home: str | None = None,
    local_home: str | Path | None = None,
    include: Sequence[str] | None = None,
) -> SyncSettings:
    data, candidate = load_config_data(config_path)
    base = candidate.parent if candidate is not None else repo_root()
    sync_section = _section(data, "sync")
    proxy_section = _section(data, "proxy")

    target = ssh_target
    if target is None:
        target = os.environ.get("TECH_RADAR_SYNC_TARGET")
    if target is None:
        target = _optional_str(sync_section.get("ssh_target"), "sync.ssh_target")
    if not target:
        target = _optional_str(proxy_section.get("ssh_target"), "proxy.ssh_target")
    target = _validate_ssh_target(target)

    remote = remote_home
    if remote is None:
        remote = os.environ.get("TECH_RADAR_SYNC_REMOTE_HOME")
    if remote is None:
        remote = (
            _optional_str(sync_section.get("remote_home"), "sync.remote_home")
            or DEFAULT_REMOTE_HOME
        )
    remote = _validate_remote_home(remote)

    if local_home is not None:
        local_path = _resolve_cli_path(local_home)
    else:
        local_value = os.environ.get("TECH_RADAR_SYNC_LOCAL_HOME")
        if local_value is None:
            local_value = (
                _optional_str(sync_section.get("local_home"), "sync.local_home")
                or DEFAULT_LOCAL_HOME
            )
        local_path = _resolve_path(base, local_value)

    if include is not None:
        include_values = list(include)
    else:
        env_include = os.environ.get("TECH_RADAR_SYNC_INCLUDE")
        if env_include is not None:
            include_values = [part.strip() for part in env_include.split(",") if part.strip()]
        elif sync_section.get("include") is None:
            include_values = list(SUBDIRS)
        else:
            include_values = _string_list(sync_section["include"], "sync.include")
    selected = _validate_include(include_values)

    ssh_command = (
        _optional_str(sync_section.get("ssh_command"), "sync.ssh_command")
        or _optional_str(proxy_section.get("ssh_command"), "proxy.ssh_command")
        or "ssh"
    )
    ssh_command = _validate_ssh_command(ssh_command)
    ssh_option_values = (
        _ssh_options(sync_section.get("ssh_options"), "sync.ssh_options")
        or _ssh_options(proxy_section.get("ssh_options"), "proxy.ssh_options")
        or list(DEFAULT_SSH_OPTIONS)
    )
    ssh_options = _validate_ssh_options(ssh_option_values)

    timeout_value = os.environ.get("TECH_RADAR_SYNC_TIMEOUT")
    if timeout_value is None:
        timeout_value = str(sync_section.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS))
    try:
        timeout_seconds = float(timeout_value)
    except ValueError as exc:
        raise SyncError("sync.timeout_seconds 必须是数字") from exc
    if timeout_seconds <= 0:
        raise SyncError("sync.timeout_seconds 必须大于 0")

    return SyncSettings(
        config_path=candidate,
        base_dir=base,
        ssh_target=target,
        remote_home=remote,
        local_home=local_path,
        include=selected,
        ssh_command=ssh_command,
        ssh_options=ssh_options,
        timeout_seconds=timeout_seconds,
    )


def build_rsync_argv(
    settings: SyncSettings,
    subdir: str,
    *,
    dry_run: bool = False,
    verbose: bool = False,
) -> list[str]:
    if subdir not in SUBDIRS:
        raise SyncError(f"未知同步目录: {subdir}")
    remote_source = f"{settings.ssh_target}:{settings.remote_home}/{subdir}/"
    local_dest = f"{settings.local_home / subdir}/"
    argv = [
        "rsync",
        "-az",
        "--partial",
        "--stats",
        "-e",
        shlex.join([settings.ssh_command, *settings.ssh_options]),
    ]
    if dry_run:
        argv.append("-n")
    if verbose:
        argv.append("-v")
    argv.extend([remote_source, local_dest])
    return argv


def parse_rsync_stats(text: str) -> RsyncStats:
    files_match = _FILES_RE.search(text)
    total_match = _TOTAL_RE.search(text)
    files = _parse_int(files_match.group(1)) if files_match else None
    total = _parse_int(total_match.group(1)) if total_match else None
    return RsyncStats(files=files, total_bytes=total)


def sync_all(
    settings: SyncSettings,
    *,
    dry_run: bool = False,
    verbose: bool = False,
    runner: Runner | None = None,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    stdout = out or sys.stdout
    stderr = err or sys.stderr
    execute = runner or _run_rsync
    if settings.local_home == repo_root():
        raise SyncError("本地目录不能是仓库根目录")
    if not dry_run:
        _ensure_dir(settings.local_home)

    for name in settings.include:
        if not dry_run:
            _ensure_dir(settings.local_home / name)
        argv = build_rsync_argv(settings, name, dry_run=dry_run, verbose=verbose)
        if verbose:
            print(f"$ {shlex.join(argv)}", file=stdout)
        try:
            result = execute(argv, timeout=settings.timeout_seconds)
        except subprocess.TimeoutExpired:
            print(
                f"error: 同步 {name} 超时（{settings.timeout_seconds:g}s）",
                file=stderr,
            )
            return 1
        except FileNotFoundError:
            raise SyncError("未找到 rsync 命令，请先安装 rsync") from None
        except OSError as exc:
            raise SyncError(f"无法执行 rsync: {exc}") from exc
        if result.returncode != 0:
            if name == "inputs" and _missing_remote(result.stderr):
                print(
                    "warning: 远端没有 inputs/；请先在服务器运行 export_inputs.py",
                    file=stderr,
                )
                continue
            print(
                f"error: 同步 {name} 失败（rsync 退出码 {result.returncode}）",
                file=stderr,
            )
            if result.stderr.strip():
                print(result.stderr.rstrip(), file=stderr)
            return 1
        stats = parse_rsync_stats(result.stdout)
        prefix = "[dry-run] " if dry_run else ""
        print(f"{prefix}{name}: {_format_stats(stats)}", file=stdout)

    prefix = "[dry-run] " if dry_run else ""
    print(f"{prefix}同步完成 -> {settings.local_home}", file=stdout)
    print("未同步 radar.db（本地数据库保持不变）", file=stdout)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sync_radar",
        description="从服务器同步技术雷达 output/markdown/raw 结果文件",
    )
    parser.add_argument("--config", help="tech-radar.toml 路径")
    parser.add_argument("--remote", help="SSH 目标，如 user@host")
    parser.add_argument("--remote-home", help="远端数据目录，如 ~/tech-radar/data")
    parser.add_argument("--local-home", help="本地目标目录，默认 var/radar-server")
    parser.add_argument(
        "--include",
        action="append",
        choices=SUBDIRS,
        help="只同步指定目录，可重复；默认 output/markdown/raw",
    )
    parser.add_argument("--dry-run", action="store_true", help="只显示计划，不写入本地")
    parser.add_argument("-v", "--verbose", action="store_true", help="打印 rsync 命令")
    return parser


def main(argv: Sequence[str] | None = None, *, runner: Runner | None = None) -> int:
    load_dotenv()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        settings = load_sync_settings(
            args.config,
            ssh_target=args.remote,
            remote_home=args.remote_home,
            local_home=args.local_home,
            include=args.include,
        )
        return sync_all(
            settings,
            dry_run=bool(args.dry_run),
            verbose=bool(args.verbose),
            runner=runner,
        )
    except (ConfigError, SyncError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


def _run_rsync(argv: Sequence[str], *, timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(argv),
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )


def _section(data: dict[str, object], name: str) -> dict[str, object]:
    section = data.get(name, {})
    if not isinstance(section, dict):
        raise SyncError(f"[{name}] 必须是表")
    return section


def _optional_str(value: object, name: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise SyncError(f"{name} 必须是字符串")
    return value.strip()


def _string_list(value: object, name: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise SyncError(f"{name} 必须是字符串数组")
    return [item for item in value if isinstance(item, str)]


def _ssh_options(value: object, name: str) -> list[str]:
    if value is None:
        return []
    return _string_list(value, name)


def _validate_ssh_target(value: str) -> str:
    if not value:
        raise SyncError(
            "未配置同步 SSH 目标；请设置 [sync].ssh_target、[proxy].ssh_target "
            "或 TECH_RADAR_SYNC_TARGET"
        )
    if not _SSH_TARGET_RE.fullmatch(value):
        raise SyncError(f"SSH 目标格式不正确: {value!r}")
    return value


def _validate_remote_home(value: str) -> str:
    value = value.strip().rstrip("/")
    if not value:
        raise SyncError("sync.remote_home 不能为空")
    if not _REMOTE_HOME_RE.fullmatch(value):
        raise SyncError(f"sync.remote_home 包含不安全字符: {value!r}")
    if any(part == ".." for part in value.split("/")):
        raise SyncError(f"sync.remote_home 不能包含 ..: {value!r}")
    return value


def _validate_include(values: Sequence[str]) -> tuple[str, ...]:
    if not values:
        raise SyncError("同步目录不能为空")
    unknown = sorted({item for item in values if item not in SUBDIRS})
    if unknown:
        raise SyncError(f"未知同步目录: {', '.join(unknown)}")
    selected = set(values)
    return tuple(name for name in SUBDIRS if name in selected)


def _validate_ssh_command(value: str) -> str:
    if not value or not _SSH_COMMAND_RE.fullmatch(value):
        raise SyncError(f"sync.ssh_command 格式不正确: {value!r}")
    return value


def _validate_ssh_options(values: Sequence[str]) -> tuple[str, ...]:
    for value in values:
        if any(char in value for char in ("\x00", "\n", "\r")):
            raise SyncError(f"sync.ssh_options 包含控制字符: {value!r}")
    return tuple(values)


def _resolve_path(base: Path, value: str) -> Path:
    path = Path(os.path.expanduser(value))
    if not path.is_absolute():
        path = base / path
    return path.resolve()


def _resolve_cli_path(value: str | Path) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    return path.resolve()


def _ensure_dir(path: Path) -> None:
    if path.is_symlink():
        raise SyncError(f"拒绝写入符号链接目录: {path}")
    if path.exists():
        if not path.is_dir():
            raise SyncError(f"不是目录: {path}")
        return
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise SyncError(f"无法创建目录 {path}: {exc}") from exc
    if path.is_symlink():
        raise SyncError(f"拒绝写入符号链接目录: {path}")


def _missing_remote(stderr: str) -> bool:
    lowered = stderr.lower()
    return "no such file or directory" in lowered or "does not exist" in lowered


def _parse_int(value: str) -> int:
    return int(value.replace(",", ""))


def _format_stats(stats: RsyncStats) -> str:
    parts: list[str] = []
    if stats.files is not None:
        parts.append(f"{stats.files} 个文件")
    if stats.total_bytes is not None:
        parts.append(_human_bytes(stats.total_bytes))
    return ", ".join(parts) if parts else "完成"


def _human_bytes(value: int) -> str:
    size = float(value)
    if size < 1024:
        return f"{value} B"
    for unit in ("KiB", "MiB", "GiB", "TiB"):
        size /= 1024
        if size < 1024 or unit == "TiB":
            return f"{size:.1f} {unit}"
    return f"{size:.1f} TiB"
