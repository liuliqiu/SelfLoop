"""Hugging Face Daily Papers source."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path

from ..config import Settings
from ..http import HttpClient, HttpError
from ..models import FetchResult, RawItem, SourceMeta
from .base import SourceError, strip_html
from .paper_common import render_paper_markdown

API_URL = "https://huggingface.co/api/daily_papers"
PAGE_SIZE = 50

META = SourceMeta(
    key="huggingface_papers",
    label="Hugging Face Papers",
    url="https://huggingface.co/papers",
    method="GET",
    notes="最近一期 Daily Papers，按社区点赞展示",
)


class HuggingFacePapersSource:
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
            response = client.request(
                "GET",
                f"{API_URL}?limit={PAGE_SIZE}",
                headers={"Accept": "application/json"},
            )
        except HttpError as exc:
            status = exc.response.status if exc.response is not None else "?"
            raise SourceError(self.meta.key, f"HTTP {status}") from exc
        try:
            payload = json.loads(response.text)
        except json.JSONDecodeError as exc:
            raise SourceError(self.meta.key, f"响应不是有效 JSON：{exc}") from exc
        if not isinstance(payload, list):
            raise SourceError(self.meta.key, "响应 JSON 不是数组")
        items = parse_payload(payload)
        warnings = ("Daily Papers 当前没有条目",) if not items else ()
        return FetchResult(items=tuple(items), warnings=warnings)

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


def parse_payload(payload: Sequence[object]) -> list[RawItem]:
    items: list[RawItem] = []
    for rank, raw in enumerate(payload, start=1):
        if not isinstance(raw, dict):
            continue
        paper = raw.get("paper")
        if not isinstance(paper, dict):
            continue
        paper_id = str(paper.get("id") or "").strip()
        title = str(paper.get("title") or raw.get("title") or "").strip()
        if not paper_id or not title:
            continue
        authors = _author_names(paper.get("authors"))
        author_text = ", ".join(authors[:3])
        if len(authors) > 3:
            author_text += " 等"
        summary = strip_html(str(raw.get("summary") or paper.get("summary") or ""))
        organization = _entity_name(raw.get("organization"))
        submitted_by = _entity_name(raw.get("submittedBy"))
        upvotes = _int_or_none(paper.get("upvotes"))
        items.append(
            RawItem(
                source=META.key,
                external_id=paper_id,
                title=title,
                url=f"https://huggingface.co/papers/{paper_id}",
                summary=summary,
                author=author_text or None,
                tags=("huggingface_papers",),
                score=upvotes,
                score_label="点赞",
                published_at=_parse_datetime(paper.get("publishedAt") or raw.get("publishedAt")),
                extra={
                    "rank": rank,
                    "arxiv_id": paper_id,
                    "pdf_url": f"https://arxiv.org/pdf/{paper_id}",
                    "github_repo": str(paper.get("githubRepo") or "").strip() or None,
                    "github_stars": _int_or_none(paper.get("githubStars")),
                    "project_page": str(paper.get("projectPage") or "").strip() or None,
                    "comments": _int_or_none(raw.get("numComments")),
                    "organization": organization,
                    "submitted_by": submitted_by,
                    "daily_date": _date_text(raw.get("publishedAt")),
                },
            )
        )
    return items


def _author_names(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    names: list[str] = []
    for author in value:
        if isinstance(author, str):
            name = author.strip()
        elif isinstance(author, Mapping):
            name = str(author.get("name") or "").strip()
        else:
            name = ""
        if name:
            names.append(name)
    return names


def _entity_name(value: object) -> str | None:
    if not isinstance(value, Mapping):
        return None
    name = str(value.get("fullname") or value.get("name") or "").strip()
    return name or None


def _parse_datetime(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return datetime.fromisoformat(value.strip().replace("Z", "+00:00")).astimezone(UTC)
    except ValueError:
        return None


def _date_text(value: object) -> str | None:
    parsed = _parse_datetime(value)
    return parsed.date().isoformat() if parsed is not None else None


def _int_or_none(value: object) -> int | None:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None
