"""Product Hunt public Atom feed source."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

from ..config import Settings
from ..http import HttpClient, HttpStatusError
from ..models import FetchResult, RawItem, SourceMeta
from .base import SourceError, escape_md, md_link, render_table, source_header, strip_html, truncate

DEFAULT_FEED = "https://www.producthunt.com/feed"
LOOKBACK_DAYS = 14
MAX_ITEMS = 50
NS = {"atom": "http://www.w3.org/2005/Atom"}

META = SourceMeta(
    key="product_hunt",
    label="Product Hunt",
    url=DEFAULT_FEED,
    method="GET",
    notes="公开 Atom feed；无投票数，按 feed 顺序",
)


class ProductHuntSource:
    meta = META

    def fetch(
        self,
        client: HttpClient,
        *,
        now: datetime,
        settings: Settings,
    ) -> FetchResult:
        url = settings.product_hunt_feed or DEFAULT_FEED
        try:
            response = client.request(
                "GET",
                url,
                headers={"Accept": "application/atom+xml,application/xml;q=0.9,*/*;q=0.8"},
            )
        except HttpStatusError as exc:
            status = exc.response.status if exc.response is not None else "?"
            raise SourceError(self.meta.key, f"HTTP {status}") from exc
        items = parse_feed(response.text, now=now)
        warnings = ("最近 14 天 feed 中没有产品条目",) if not items else ()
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
            published = item.published_at.date().isoformat() if item.published_at else "-"
            rows.append(
                [
                    str(index),
                    md_link(item.title, item.url),
                    escape_md(item.author or "-"),
                    published,
                    escape_md(truncate(item.summary, 160)),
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
            + render_table(["#", "产品", "作者", "发布", "tagline"], rows)
        )


def parse_feed(content: str, *, now: datetime) -> list[RawItem]:
    try:
        root = ET.fromstring(content)
    except ET.ParseError as exc:
        raise SourceError(META.key, f"Atom XML 解析失败: {exc}") from exc
    cutoff = now.astimezone(UTC) - timedelta(days=LOOKBACK_DAYS)
    items: list[RawItem] = []
    for entry in root.findall("atom:entry", NS):
        title = _text(entry, "atom:title")
        if not title:
            continue
        link = ""
        for link_element in entry.findall("atom:link", NS):
            if link_element.get("rel", "alternate") == "alternate":
                link = link_element.get("href", "")
                break
        if not link:
            continue
        published_text = _text(entry, "atom:published") or _text(entry, "atom:updated")
        published = _parse_datetime(published_text)
        if published is None or published < cutoff:
            continue
        if published > now.astimezone(UTC) + timedelta(days=1):
            continue
        entry_id = _text(entry, "atom:id")
        match = re.search(r"Post/(\d+)", entry_id)
        external_id = match.group(1) if match else link
        content_text = strip_html(_text(entry, "atom:content"))
        author = ""
        author_element = entry.find("atom:author", NS)
        if author_element is not None:
            author = author_element.findtext("atom:name", default="", namespaces=NS).strip()
        items.append(
            RawItem(
                source=META.key,
                external_id=external_id,
                title=title,
                url=link,
                summary=content_text,
                author=author or None,
                tags=("product hunt", "product"),
                score_label="Feed 排名",
                published_at=published,
                extra={
                    "feed_rank": len(items) + 1,
                    "score_display": f"Feed 排名 #{len(items) + 1}",
                },
            )
        )
        if len(items) >= MAX_ITEMS:
            break
    return items


def _text(entry: ET.Element, path: str) -> str:
    return (entry.findtext(path, default="", namespaces=NS) or "").strip()


def _parse_datetime(value: str) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)
