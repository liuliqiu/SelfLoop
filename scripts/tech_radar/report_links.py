"""Resolve display links and summaries for report items."""

from __future__ import annotations

from collections.abc import Mapping
from urllib.parse import urlencode

from .report_types import ItemTrace


def content_artifact_path(item: ItemTrace) -> str | None:
    """Return the source Markdown path that backs a content item."""

    if item.fetch_type != "content":
        return None
    for path in item.source_markdown_paths:
        if path:
            return path
    return None


def uses_content_artifact(item: ItemTrace) -> bool:
    return content_artifact_path(item) is not None


def artifact_view_url(path: str) -> str:
    """Build a Task Center artifact view URL for one local Markdown file."""

    return "/artifacts/view?" + urlencode({"path": path})


def item_link(item: ItemTrace, link_urls: Mapping[str, str] | None) -> str:
    path = content_artifact_path(item)
    if path is not None:
        return artifact_view_url(path)
    return (link_urls or {}).get(item.url, item.url)


def display_summary(item: ItemTrace) -> str:
    return item.ai_summary or item.summary
