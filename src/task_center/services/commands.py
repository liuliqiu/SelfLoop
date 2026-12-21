"""Command parsing helpers and opt-in ``--help`` introspection."""

from __future__ import annotations

import asyncio
import contextlib
import os
import shlex
import signal
from pathlib import Path
from typing import Any

from task_center.config import Config
from task_center.errors import HelpIntrospectionError
from task_center.parsing import parse_command, parse_help_options

HELP_TIMEOUT_SECONDS = 15.0
HELP_OUTPUT_LIMIT = 128 * 1024


def parse_with_fallback(command: str, cwd: Path, project_root: Path) -> dict[str, Any]:
    """Parse, trying the project root for a missing relative script.

    Imports made from ``~`` commonly reference scripts that are relative to
    the project root (``uv run python scripts/...``).  Only fall back when the
    command has no ``cd`` prefix, the script token is relative, and the
    project-root candidate exists.
    """
    parsed = parse_command(command, cwd)
    if parsed.get("suggested_cwd") or not parsed.get("script") or not parsed.get("script_path"):
        return parsed
    script = str(parsed["script"])
    if Path(script).expanduser().is_absolute():
        return parsed
    if Path(str(parsed["script_path"])).is_file():
        return parsed
    root = project_root.expanduser().resolve()
    if root == cwd.expanduser().resolve():
        return parsed
    fallback = parse_command(command, root)
    if fallback.get("script_path") and Path(str(fallback["script_path"])).is_file():
        fallback["suggested_cwd"] = str(root)
        notes = fallback.setdefault("notes", [])
        if isinstance(notes, list):
            notes.append("脚本相对路径已按项目根目录解析")
        return fallback
    return parsed


async def introspect_help(
    config: Config,
    command: str,
    parsed: dict[str, Any],
    cwd: Path,
) -> dict[str, Any]:
    """Run the command with ``--help`` and re-parse options present in it."""
    if parsed.get("recipe") != "python":
        raise HelpIntrospectionError("仅支持 Python 解释器脚本的 --help 识别")
    if not parsed.get("found"):
        raise HelpIntrospectionError("可执行文件不存在，无法读取 --help")
    script_path = parsed.get("script_path")
    if script_path:
        path = Path(str(script_path)).expanduser().resolve()
        if not path.is_file():
            raise HelpIntrospectionError(f"脚本文件不存在: {path}")
        if not _within_allowed(config, path):
            raise HelpIntrospectionError("脚本不在允许的根目录内，已跳过 --help 识别")
    effective_cwd = Path(str(parsed.get("suggested_cwd") or cwd)).expanduser().resolve()
    if not effective_cwd.is_dir():
        raise HelpIntrospectionError(f"工作目录不存在: {effective_cwd}")
    if not _within_allowed(config, effective_cwd):
        raise HelpIntrospectionError("工作目录不在允许的根目录内，已跳过 --help 识别")
    try:
        tokens = shlex.split(str(parsed.get("command") or command), posix=True)
    except ValueError as exc:
        raise HelpIntrospectionError(f"无法解析命令: {exc}") from exc
    if not tokens:
        raise HelpIntrospectionError("命令为空，无法读取 --help")
    if "--help" in tokens:
        raise HelpIntrospectionError("命令已包含 --help，已跳过 --help 识别")
    if "--" in tokens:
        raise HelpIntrospectionError("命令包含 --，无法安全追加 --help")

    stdout, stderr, returncode = await _run_help(tokens, effective_cwd)
    options = parse_help_options(stdout)
    if not options:
        options = parse_help_options(stderr)
    if not options:
        detail = _tail(stderr) or _tail(stdout)
        suffix = f"：{detail}" if detail else ""
        raise HelpIntrospectionError(f"未能从 --help 输出识别选项（退出码 {returncode}）{suffix}")

    working_command = str(parsed.get("command") or command)
    enriched = parse_command(working_command, effective_cwd, help_options=options)
    enriched["original_command"] = parsed.get("original_command", command)
    enriched["source_command"] = parsed.get("source_command", command)
    if parsed.get("suggested_cwd"):
        enriched["suggested_cwd"] = parsed["suggested_cwd"]
    useful_options = [
        option for option in options.values() if not ({"-h", "--help"} & set(option.option_strings))
    ]
    option_count = len({id(option) for option in useful_options})
    parsed_notes = parsed.get("notes")
    notes = list(parsed_notes) if isinstance(parsed_notes, list) else []
    notes.append(f"已通过 --help 识别 {option_count} 个选项；仅包含命令中出现的选项")
    if not enriched.get("params"):
        notes.append("命令中没有可命名的选项；如需参数，请在命令中加入对应选项后重新解析")
    enriched["notes"] = notes
    if returncode != 0:
        warnings = enriched.setdefault("warnings", [])
        if isinstance(warnings, list):
            warnings.append(f"--help 退出码 {returncode}，但仍读取到了选项")
    return enriched


async def _run_help(tokens: list[str], cwd: Path) -> tuple[str, str, int]:
    env = os.environ.copy()
    env["COLUMNS"] = "100"
    env["NO_COLOR"] = "1"
    env["TERM"] = "dumb"
    try:
        proc = await asyncio.create_subprocess_exec(
            *tokens,
            "--help",
            cwd=str(cwd),
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
    except (OSError, ValueError) as exc:
        raise HelpIntrospectionError(f"无法启动 --help: {exc}") from exc
    assert proc.stdout is not None
    assert proc.stderr is not None
    try:
        stdout, stderr = await asyncio.wait_for(
            _read_both(proc.stdout, proc.stderr, proc),
            timeout=HELP_TIMEOUT_SECONDS,
        )
    except TimeoutError as exc:
        await _kill(proc)
        raise HelpIntrospectionError(f"读取 --help 超时（{HELP_TIMEOUT_SECONDS:g} 秒）") from exc
    except asyncio.CancelledError:
        await _kill(proc)
        raise
    except OSError as exc:
        await _kill(proc)
        raise HelpIntrospectionError(f"读取 --help 失败: {exc}") from exc
    return (
        stdout.decode("utf-8", errors="replace"),
        stderr.decode("utf-8", errors="replace"),
        proc.returncode or 0,
    )


async def _read_both(
    stdout: asyncio.StreamReader,
    stderr: asyncio.StreamReader,
    proc: asyncio.subprocess.Process,
) -> tuple[bytes, bytes]:
    async def read_limited(stream: asyncio.StreamReader) -> bytes:
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = await stream.read(65536)
            if not chunk:
                break
            remaining = HELP_OUTPUT_LIMIT - total
            if remaining > 0:
                kept = chunk[:remaining]
                chunks.append(kept)
                total += len(kept)
        return b"".join(chunks)

    out, err = await asyncio.gather(read_limited(stdout), read_limited(stderr))
    await proc.wait()
    return out, err


async def _kill(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    with contextlib.suppress(OSError):
        os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(OSError):
        await proc.wait()


def _within_allowed(config: Config, path: Path) -> bool:
    try:
        resolved = path.resolve()
    except OSError:
        return False
    return any(_within(resolved, root.expanduser().resolve()) for root in config.allowed_roots)


def _within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _tail(value: str, limit: int = 500) -> str:
    text = " ".join(value.split())
    return text[-limit:] if len(text) > limit else text
