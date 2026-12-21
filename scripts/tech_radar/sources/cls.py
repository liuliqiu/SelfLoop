"""CLS (财联社) homepage hot articles source."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from ..config import Settings
from ..http import HttpClient, HttpStatusError
from ..models import FetchResult, RawItem, SourceMeta
from .base import SourceError, escape_md, md_link, render_table, source_header, strip_html, truncate

URL = "https://www.cls.cn/"
LOOKBACK_DAYS = 7
MAX_ITEMS = 30
NEXT_DATA_RE = re.compile(
    r'<script[^>]*id="__NEXT_DATA__"[^>]*>(.*?)</script>',
    re.DOTALL,
)

META = SourceMeta(
    key="cls",
    label="财联社",
    url=URL,
    method="GET",
    notes="首页热门文章；Next.js SSR；最近 7 天；阅读量",
)


class ClsSource:
    meta = META

    def fetch(
        self,
        client: HttpClient,
        *,
        now: datetime,
        settings: Settings,
    ) -> FetchResult:
        del settings
        try:
            response = client.request(
                "GET",
                URL,
                headers={"Accept": "text/html,application/xhtml+xml"},
            )
        except HttpStatusError as exc:
            status = exc.response.status if exc.response is not None else "?"
            raise SourceError(self.meta.key, f"HTTP {status}") from exc
        items = parse_page(response.text, now=now)
        warnings = ("最近 7 天财联社热门文章为空",) if not items else ()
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
                    str(item.score if item.score is not None else "-"),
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
            + render_table(["#", "标题", "作者", "阅读量", "发布", "摘要"], rows)
        )


def parse_page(content: str, *, now: datetime) -> list[RawItem]:
    payload = _next_data(content)
    props = payload.get("props")
    if not isinstance(props, Mapping):
        raise SourceError(META.key, "财联社页面缺少 props")
    page_props = props.get("pageProps")
    if not isinstance(page_props, Mapping):
        raise SourceError(META.key, "财联社页面缺少 pageProps")
    raw_items = page_props.get("hotArticleData")
    if not isinstance(raw_items, list):
        raise SourceError(META.key, "财联社页面缺少 hotArticleData")

    cutoff = now.astimezone(UTC) - timedelta(days=LOOKBACK_DAYS)
    latest = now.astimezone(UTC) + timedelta(days=1)
    items: list[RawItem] = []
    seen: set[str] = set()
    for raw in raw_items:
        if not isinstance(raw, Mapping):
            continue
        external_id = str(raw.get("id") or "").strip()
        title = str(raw.get("title") or "").strip()
        if not external_id or not title or external_id in seen:
            continue
        published = _published_at(raw.get("ctime"))
        if published is None or published < cutoff or published > latest:
            continue
        seen.add(external_id)
        score = _int_or_none(raw.get("readNum"))
        rank = len(items) + 1
        items.append(
            RawItem(
                source=META.key,
                external_id=external_id,
                title=title,
                url=f"https://www.cls.cn/detail/{external_id}",
                summary=strip_html(str(raw.get("brief") or "")),
                author=str(raw.get("author") or "").strip() or None,
                language="zh",
                tags=("财联社", "财经"),
                score=score,
                score_label="阅读量",
                published_at=published,
                extra={
                    "rank": rank,
                    "score_display": f"阅读量 {score:,}" if score is not None else "-",
                },
            )
        )
        if len(items) >= MAX_ITEMS:
            break
    return items


def _next_data(content: str) -> Mapping[str, Any]:
    match = NEXT_DATA_RE.search(content)
    if match is None:
        raise SourceError(META.key, "页面缺少 __NEXT_DATA__")
    try:
        payload = json.loads(match.group(1))
    except json.JSONDecodeError as exc:
        raise SourceError(META.key, f"__NEXT_DATA__ JSON 解析失败: {exc.msg}") from exc
    if not isinstance(payload, Mapping):
        raise SourceError(META.key, "__NEXT_DATA__ 不是对象")
    return payload


def _published_at(value: object) -> datetime | None:
    timestamp = _int_or_none(value)
    if timestamp is None or timestamp <= 0:
        return None
    try:
        return datetime.fromtimestamp(timestamp, tz=UTC)
    except (OSError, OverflowError, ValueError):
        return None


def _int_or_none(value: object) -> int | None:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None
