"""Ifeng Finance news stream source."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

from ..config import Settings
from ..http import HttpClient, HttpStatusError
from ..models import FetchResult, RawItem, SourceMeta
from .base import SourceError, md_link, render_table, source_header

URL = "https://finance.ifeng.com/"
LOOKBACK_DAYS = 7
MAX_ITEMS = 30
NEWS_DATA_MARKER = '"newsData"'

META = SourceMeta(
    key="ifeng",
    label="凤凰网",
    url=URL,
    method="GET",
    notes="财经首页资讯流；allData.newsData；最近 7 天；无阅读量",
)


class IfengSource:
    meta = META

    def fetch(
        self,
        client: HttpClient,
        *,
        now: datetime,
        settings: Settings,
    ) -> FetchResult:
        try:
            response = client.request(
                "GET",
                URL,
                headers={"Accept": "text/html,application/xhtml+xml"},
            )
        except HttpStatusError as exc:
            status = exc.response.status if exc.response is not None else "?"
            raise SourceError(self.meta.key, f"HTTP {status}") from exc
        items = parse_page(response.text, now=now, tz=settings.tz)
        warnings = ("最近 7 天凤凰网财经资讯为空",) if not items else ()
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
            rows.append([str(index), md_link(item.title, item.url), published])
        return (
            source_header(
                self.meta,
                fetched_at=fetched_at,
                raw_paths=raw_paths,
                item_count=len(result.items),
                warnings=result.warnings,
            )
            + "\n"
            + render_table(["#", "标题", "发布"], rows)
        )


def parse_page(content: str, *, now: datetime, tz: ZoneInfo) -> list[RawItem]:
    raw_items = _news_data(content)
    cutoff = now.astimezone(UTC) - timedelta(days=LOOKBACK_DAYS)
    latest = now.astimezone(UTC) + timedelta(days=1)
    items: list[RawItem] = []
    seen: set[str] = set()
    for raw in raw_items:
        if not isinstance(raw, Mapping):
            continue
        title = str(raw.get("title") or "").strip()
        url = str(raw.get("url") or "").strip()
        if not title or not url:
            continue
        if "/c/special/" in url:
            continue
        external_id = str(raw.get("base62Id") or "").strip() or url
        if external_id in seen:
            continue
        published = _published_at(raw.get("newsTime"), tz)
        if published is None or published < cutoff or published > latest:
            continue
        seen.add(external_id)
        rank = len(items) + 1
        items.append(
            RawItem(
                source=META.key,
                external_id=external_id,
                title=title,
                url=urljoin(URL, url),
                language="zh",
                tags=("凤凰网", "财经"),
                score=None,
                score_label="资讯流",
                published_at=published,
                extra={
                    "rank": rank,
                    "score_display": f"财经首页第 {rank} 条",
                },
            )
        )
        if len(items) >= MAX_ITEMS:
            break
    return items


def _news_data(content: str) -> list[Any]:
    marker = content.find(NEWS_DATA_MARKER)
    if marker < 0:
        raise SourceError(META.key, "页面缺少 newsData")
    start = content.find("[", marker)
    if start < 0:
        raise SourceError(META.key, "newsData 不是数组")
    try:
        payload, _ = json.JSONDecoder().raw_decode(content, start)
    except json.JSONDecodeError as exc:
        raise SourceError(META.key, f"newsData JSON 解析失败: {exc.msg}") from exc
    if not isinstance(payload, list):
        raise SourceError(META.key, "newsData 不是数组")
    return payload


def _published_at(value: object, tz: ZoneInfo) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            parsed = datetime.strptime(text, fmt).replace(tzinfo=tz)
            return parsed.astimezone(UTC)
        except ValueError:
            continue
    return None
