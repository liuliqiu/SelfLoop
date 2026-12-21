"""Source protocol and shared parsing/Markdown helpers."""

from __future__ import annotations

import html
import re
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Protocol
from zoneinfo import ZoneInfo

from ..config import Settings
from ..http import HttpClient
from ..models import FetchResult, RawItem, SourceMeta


class SourceError(RuntimeError):
    """Raised when one source cannot be fetched or parsed."""

    def __init__(self, source: str, message: str) -> None:
        super().__init__(f"{source}: {message}")
        self.source = source
        self.message = message


class Source(Protocol):
    meta: SourceMeta

    def fetch(
        self,
        client: HttpClient,
        *,
        now: datetime,
        settings: Settings,
    ) -> FetchResult:
        """Fetch and parse this source."""
        ...

    def render_markdown(
        self,
        result: FetchResult,
        *,
        fetched_at: datetime,
        raw_paths: Sequence[Path],
    ) -> str:
        """Render parsed items as a normalized Markdown source document."""
        ...


_SCRIPT_RE = re.compile(r"<(script|style)\b.*?</\1>", re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"\s+")


def strip_html(value: str) -> str:
    text = _SCRIPT_RE.sub(" ", value)
    text = _TAG_RE.sub(" ", text)
    return _SPACE_RE.sub(" ", html.unescape(text)).strip()


def collapse(value: str) -> str:
    return _SPACE_RE.sub(" ", value).strip()


def truncate(value: str, limit: int) -> str:
    text = collapse(value)
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def escape_md(value: str) -> str:
    return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("|", "\\|")


def md_link(title: str, url: str) -> str:
    safe_title = escape_md(title).replace("[", "\\[").replace("]", "\\]")
    safe_url = url.replace(">", "%3E").replace("<", "%3E")
    return f"[{safe_title}](<{safe_url}>)"


def source_header(
    meta: SourceMeta,
    *,
    fetched_at: datetime,
    raw_paths: Sequence[Path],
    item_count: int,
    warnings: Sequence[str] = (),
) -> str:
    lines = [
        f"# {meta.label} 抓取文档",
        "",
        f"- 来源：{meta.url}",
        f"- 抓取时间：{fetched_at.isoformat(timespec='seconds')}",
        f"- 条目数：{item_count}",
        "- 原始文件：",
    ]
    for path in raw_paths:
        lines.append(f"  - `{path}`")
    if not raw_paths:
        lines.append("  - 无")
    for warning in warnings:
        lines.append(f"- 警告：{warning}")
    lines.append("")
    return "\n".join(lines)


def table_cell(value: str) -> str:
    """Escape table separators without double-escaping an existing ``\\|``."""
    value = value.replace("\\|", "|")
    return value.replace("|", "\\|").replace("\n", " ")


def render_table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    lines = [
        "| " + " | ".join(table_cell(header) for header in headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
    ]
    for row in rows:
        lines.append("| " + " | ".join(table_cell(cell) for cell in row) + " |")
    return "\n".join(lines) + "\n"


def score_display(item: RawItem) -> str:
    if item.score is None:
        return item.score_label or "-"
    if item.score_label:
        return f"{item.score_label} {item.score:,}"
    return f"{item.score:,}"


def relative_to(path: Path, base: Path) -> str:
    try:
        return str(path.resolve().relative_to(base.resolve()))
    except ValueError:
        return str(path)


def timezone_label(tz: ZoneInfo) -> str:
    return str(tz)
