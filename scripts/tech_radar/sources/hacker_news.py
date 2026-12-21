"""Hacker News weekly top stories via the Algolia API."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from ..config import Settings
from ..http import HttpClient, HttpStatusError, json_object
from ..models import FetchResult, RawItem, SourceMeta
from ..timeutil import week_key, week_range
from .base import SourceError, escape_md, md_link, render_table, source_header, strip_html

API_URL = "https://hn.algolia.com/api/v1/search"
HITS_PER_PAGE = 50
MIN_POINTS = 20

META = SourceMeta(
    key="hacker_news",
    label="Hacker News",
    url=API_URL,
    method="GET",
    notes="本周 story，按 points 排序",
)


class HackerNewsSource:
    meta = META

    def fetch(
        self,
        client: HttpClient,
        *,
        now: datetime,
        settings: Settings,
    ) -> FetchResult:
        start, _ = week_range(week_key(now, settings.tz), settings.tz)
        params = {
            "tags": "story",
            "numericFilters": f"created_at_i>{int(start.timestamp())},points>{MIN_POINTS}",
            "hitsPerPage": str(HITS_PER_PAGE),
            "page": "0",
        }
        url = f"{API_URL}?{urlencode(params)}"
        try:
            response = client.request("GET", url, headers={"Accept": "application/json"})
        except HttpStatusError as exc:
            status = exc.response.status if exc.response is not None else "?"
            raise SourceError(self.meta.key, f"HTTP {status}") from exc
        payload = json_object(response)
        items = parse_payload(payload)
        warnings = ("本周暂无达到阈值的 HN story",) if not items else ()
        return FetchResult(items=tuple(items), warnings=warnings)

    def render_markdown(
        self,
        result: FetchResult,
        *,
        fetched_at: datetime,
        raw_paths: Sequence[Path],
    ) -> str:
        rows: list[list[str]] = []
        for index, item in enumerate(result.items, start=1):
            extra = item.extra
            rows.append(
                [
                    str(index),
                    md_link(item.title, item.url),
                    str(item.score if item.score is not None else "-"),
                    str(extra.get("comments") if extra.get("comments") is not None else "-"),
                    escape_md(item.author or "-"),
                ]
            )
        return (
            source_header(
                self.meta,
                fetched_at=fetched_at,
                raw_paths=raw_paths,
                item_count=len(result.items),
                warnings=result.warnings,
            )
            + "\n"
            + render_table(["#", "标题", "points", "comments", "作者"], rows)
        )


def parse_payload(payload: Mapping[str, Any]) -> list[RawItem]:
    hits = payload.get("hits")
    if not isinstance(hits, list):
        return []
    items: list[RawItem] = []
    for raw in hits:
        if not isinstance(raw, dict):
            continue
        object_id = str(raw.get("objectID") or "").strip()
        title = str(raw.get("title") or "").strip()
        if not object_id or not title:
            continue
        points = _int_or_none(raw.get("points"))
        comments = _int_or_none(raw.get("num_comments"))
        author = str(raw.get("author") or "").strip() or None
        created = _int_or_none(raw.get("created_at_i"))
        published = (
            datetime.fromtimestamp(created, tz=UTC) if created is not None and created > 0 else None
        )
        url = str(raw.get("url") or f"https://news.ycombinator.com/item?id={object_id}")
        summary = strip_html(str(raw.get("story_text") or ""))
        items.append(
            RawItem(
                source=META.key,
                external_id=object_id,
                title=title,
                url=url,
                summary=summary,
                author=author,
                tags=("hacker news", "story"),
                score=points,
                score_label="points",
                published_at=published,
                extra={
                    "comments": comments,
                    "hn_url": f"https://news.ycombinator.com/item?id={object_id}",
                    "score_display": f"{points:,} points" if points is not None else "-",
                },
            )
        )
    items.sort(
        key=lambda item: (
            item.score if item.score is not None else 0,
            item.published_at.timestamp() if item.published_at else 0,
        ),
        reverse=True,
    )
    return items[:HITS_PER_PAGE]


def _int_or_none(value: object) -> int | None:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None
