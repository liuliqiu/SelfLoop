"""Shared safe Markdown rendering."""

from __future__ import annotations

from markdown_it import MarkdownIt

_MARKDOWN = MarkdownIt("commonmark", {"html": False, "linkify": False})
_MARKDOWN.enable("table")
_MARKDOWN.disable("image")


def render_markdown(text: str) -> str:
    """Render user Markdown with raw HTML escaped and images disabled."""
    return str(_MARKDOWN.render(text))
