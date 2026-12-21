"""Shared Markdown rendering for paper-list sources."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

from ..models import FetchResult, SourceMeta
from .base import escape_md, md_link, source_header, truncate


def render_paper_markdown(
    meta: SourceMeta,
    result: FetchResult,
    *,
    fetched_at: datetime,
    raw_paths: Sequence[Path],
) -> str:
    lines = [
        source_header(
            meta,
            fetched_at=fetched_at,
            raw_paths=raw_paths,
            item_count=len(result.items),
            warnings=result.warnings,
        )
    ]
    for index, item in enumerate(result.items, start=1):
        lines.append(f"## {index}. {md_link(item.title, item.url)}")
        lines.append("")
        if item.author:
            lines.append(f"- 作者：{escape_md(item.author)}")
        if item.published_at:
            lines.append(f"- 发表：{item.published_at.date().isoformat()}")
        if item.score is not None:
            label = item.score_label or "分数"
            lines.append(f"- {escape_md(label)}：{item.score:,}")
        if item.extra.get("rank"):
            lines.append(f"- 榜单：#{item.extra['rank']}")
        if item.tags:
            lines.append(f"- 标签：{escape_md('、'.join(item.tags))}")
        pdf_url = str(item.extra.get("pdf_url") or "").strip()
        if pdf_url and pdf_url != item.url:
            lines.append(f"- PDF：{md_link('PDF', pdf_url)}")
        github_repo = str(item.extra.get("github_repo") or "").strip()
        if github_repo:
            lines.append(f"- 代码：{md_link(github_repo, github_repo)}")
        if item.summary:
            lines.append(f"- 摘要：{escape_md(truncate(item.summary, 500))}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"
