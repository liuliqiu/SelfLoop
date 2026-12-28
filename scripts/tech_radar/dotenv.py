"""Minimal .env loading for the standalone tech radar CLI."""

from __future__ import annotations

import os
from collections.abc import Sequence
from pathlib import Path

DEFAULT_PREFIXES: tuple[str, ...] = ("TECH_RADAR_", "TASK_CENTER_", "SELF_LOOP_", "YICHE_")
_REPO_ROOT = Path(__file__).resolve().parents[2]


def dotenv_values(
    paths: Sequence[Path],
    *,
    prefixes: Sequence[str] = DEFAULT_PREFIXES,
) -> dict[str, str]:
    """Read allowed KEY=VALUE entries; earlier files take precedence."""

    values: dict[str, str] = {}
    for path in paths:
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        for raw_line in text.splitlines():
            parsed = _parse_line(raw_line, prefixes)
            if parsed is None:
                continue
            key, value = parsed
            values.setdefault(key, value)
    return values


def load_dotenv(paths: Sequence[Path] | None = None) -> dict[str, str]:
    """Load .env values into os.environ without overriding real env vars."""

    values = dotenv_values(default_paths() if paths is None else paths)
    for key, value in values.items():
        os.environ.setdefault(key, value)
    return values


def default_paths() -> tuple[Path, ...]:
    cwd = Path.cwd() / ".env"
    root = _REPO_ROOT / ".env"
    if cwd == root:
        return (cwd,)
    return (cwd, root)


def _parse_line(
    raw_line: str,
    prefixes: Sequence[str],
) -> tuple[str, str] | None:
    line = raw_line.lstrip("\ufeff").strip()
    if not line or line.startswith("#"):
        return None
    if line.startswith("export "):
        line = line[7:].lstrip()
    key, separator, value = line.partition("=")
    if not separator:
        return None
    key = key.strip()
    if not key or not key.startswith(tuple(prefixes)):
        return None
    value = value.strip()
    if value and value[0] in "\"'":
        quoted = _quoted_value(value)
        value = _unquote(quoted, value[0]) if quoted is not None else _strip_inline_comment(value)
    else:
        value = _strip_inline_comment(value)
    return key, value


def _quoted_value(value: str) -> str | None:
    quote = value[0]
    escaped = False
    for index, character in enumerate(value[1:], start=1):
        if quote == '"' and character == "\\" and not escaped:
            escaped = True
            continue
        if character == quote and not escaped:
            return value[1:index]
        escaped = False
    return None


def _strip_inline_comment(value: str) -> str:
    for marker in (" #", "\t#"):
        index = value.find(marker)
        if index >= 0:
            return value[:index].strip()
    return value


def _unquote(value: str, quote: str) -> str:
    if quote == "'":
        return value
    return (
        value.replace("\\n", "\n")
        .replace("\\r", "\r")
        .replace("\\t", "\t")
        .replace('\\"', '"')
        .replace("\\\\", "\\")
    )
