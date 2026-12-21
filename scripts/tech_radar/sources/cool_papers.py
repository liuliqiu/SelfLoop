"""Cool Papers arXiv cs.AI list source."""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from ..config import Settings
from ..http import HttpClient, HttpError
from ..models import FetchResult, RawItem, SourceMeta
from .base import SourceError, strip_html
from .paper_common import render_paper_markdown

URL = "https://papers.cool/arxiv/cs.AI"

META = SourceMeta(
    key="cool_papers",
    label="Cool Papers",
    url=URL,
    method="GET",
    notes="arXiv cs.AI 当前列表，HTML 解析",
)

_PANEL_RE = re.compile(r'<div id="(?P<id>[^"]+)" class="panel paper"[^>]*>')
_AUTHORS_RE = re.compile(r'<a class="author[^"]*"[^>]*>(.*?)</a>', re.DOTALL)
_SUBJECT_RE = re.compile(
    r'<a class="subject-\d+" href="(?P<href>[^"]+)"[^>]*>(?P<label>.*?)</a>',
    re.DOTALL,
)
_DATE_RE = re.compile(r'<span class="date-data">(.*?)</span>', re.DOTALL)


class CoolPapersSource:
    meta = META

    def fetch(
        self,
        client: HttpClient,
        *,
        now: datetime,
        settings: Settings,
    ) -> FetchResult:
        del now, settings
        try:
            response = client.request("GET", self.meta.url, headers={"Accept": "text/html"})
        except HttpError as exc:
            status = exc.response.status if exc.response is not None else "?"
            raise SourceError(self.meta.key, f"HTTP {status}") from exc
        items = parse_html(response.text)
        if not items:
            raise SourceError(self.meta.key, "页面中没有找到论文，HTML 结构可能已变化")
        return FetchResult(items=tuple(items))

    def render_markdown(
        self,
        result: FetchResult,
        *,
        fetched_at: datetime,
        raw_paths: Sequence[Path],
    ) -> str:
        return render_paper_markdown(
            self.meta,
            result,
            fetched_at=fetched_at,
            raw_paths=raw_paths,
        )


def parse_html(content: str) -> list[RawItem]:
    panels = list(_PANEL_RE.finditer(content))
    items: list[RawItem] = []
    for index, panel in enumerate(panels, start=1):
        end = panels[index].start() if index < len(panels) else len(content)
        block = content[panel.start() : end]
        paper_id = panel.group("id").strip()
        if not paper_id:
            continue
        title_match = re.search(
            rf'<a id="title-{re.escape(paper_id)}"[^>]*>(.*?)</a>',
            block,
            re.DOTALL,
        )
        if title_match is None:
            continue
        title = strip_html(title_match.group(1))
        if not title:
            continue
        authors = [strip_html(match) for match in _AUTHORS_RE.findall(block)]
        authors = [author for author in authors if author]
        author_text = ", ".join(authors[:3])
        if len(authors) > 3:
            author_text += " 等"
        summary_match = re.search(
            rf'<p id="summary-{re.escape(paper_id)}"[^>]*>(.*?)</p>',
            block,
            re.DOTALL,
        )
        summary = strip_html(summary_match.group(1)) if summary_match is not None else ""
        date_match = _DATE_RE.search(block)
        published_at = _parse_date(date_match.group(1)) if date_match is not None else None
        subjects = [
            (href.rsplit("/", 1)[-1], strip_html(label))
            for href, label in _SUBJECT_RE.findall(block)
            if href and label
        ]
        subject_codes = [code for code, _ in subjects if code]
        pdf_match = re.search(
            rf'id="pdf-{re.escape(paper_id)}"[^>]*data="([^"]+)"',
            block,
        )
        tags = tuple(dict.fromkeys(["cool_papers", *subject_codes]))
        items.append(
            RawItem(
                source=META.key,
                external_id=paper_id,
                title=title,
                url=f"https://arxiv.org/abs/{paper_id}",
                summary=summary,
                author=author_text or None,
                tags=tags,
                published_at=published_at,
                extra={
                    "rank": index,
                    "arxiv_id": paper_id,
                    "pdf_url": pdf_match.group(1) if pdf_match is not None else None,
                    "subjects": [label for _, label in subjects],
                    "subject_codes": subject_codes,
                },
            )
        )
    return items


def _parse_date(value: str) -> datetime | None:
    text = strip_html(value)
    if not text:
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%d %H:%M:%S UTC").replace(tzinfo=UTC)
    except ValueError:
        return None
