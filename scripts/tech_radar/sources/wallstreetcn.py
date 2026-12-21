"""Wallstreetcn most-read ranking source."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..config import Settings
from ..http import HttpClient, HttpError, HttpStatusError, json_object
from ..models import FetchResult, RawItem, SourceMeta
from .base import (
    SourceError,
    escape_md,
    md_link,
    render_table,
    source_header,
    strip_html,
    truncate,
)

PAGE_URL = "https://wallstreetcn.com/news/most-read"
API_URL = (
    "https://api-one-wscn.awtmt.com/apiv1/content/information-flow"
    "?channel=most-read&accept=article&cursor=&limit=50&action=upglide"
)

META = SourceMeta(
    key="wallstreetcn",
    label="华尔街见闻",
    url=PAGE_URL,
    method="GET",
    notes="最多阅读榜；公开 JSON API；取前 50 条",
)

CATEGORY_LABELS: dict[str, str] = {
    "global": "全球市场",
    "internal": "国内",
    "us-shares": "美股",
    "shares": "股市",
    "finance": "财经",
    "technology": "科技",
    "enterprise": "企业",
    "tmt-figure": "TMT 人物",
    "tmt-firm": "TMT 公司",
    "ai": "AI",
    "bonds": "债市",
    "commodities": "商品",
    "forex": "外汇",
    "choice": "精选",
    "other-assets": "其他资产",
    "bse": "北交所",
    "energy-storage": "储能",
    "electronic": "电子",
    "consumer": "消费",
    "estate": "地产",
    "car": "汽车",
    "medicine": "医药",
    "new-energy-vehicle": "新能源车",
    "breakfast": "早餐",
    "rsreport": "研报",
    "crawler": "转载",
}


class WallstreetcnSource:
    meta = META

    def fetch(
        self,
        client: HttpClient,
        *,
        now: datetime,
        settings: Settings,
    ) -> FetchResult:
        del now, settings
        headers = {
            "Accept": "application/json",
            "Origin": "https://wallstreetcn.com",
            "Referer": PAGE_URL,
        }
        try:
            response = client.request("GET", API_URL, headers=headers)
        except HttpStatusError as exc:
            status = exc.response.status if exc.response is not None else "?"
            raise SourceError(self.meta.key, f"HTTP {status}") from exc
        try:
            payload = json_object(response)
        except HttpError as exc:
            raise SourceError(self.meta.key, str(exc)) from exc
        code = payload.get("code")
        if code not in (20000, "20000", None):
            message = str(payload.get("message") or code)
            raise SourceError(self.meta.key, f"接口返回错误：{message}")
        items = parse_payload(payload)
        warnings = ("最多阅读榜暂无条目",) if not items else ()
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
            categories = "、".join(item.tags[1:4]) or "-"
            rows.append(
                [
                    str(index),
                    md_link(item.title, item.url),
                    escape_md(item.author or "-"),
                    escape_md(categories),
                    escape_md(truncate(item.summary, 120)),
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
            + render_table(["#", "标题", "作者", "分类", "摘要"], rows)
        )


def parse_payload(payload: Mapping[str, Any]) -> list[RawItem]:
    data = payload.get("data")
    if not isinstance(data, Mapping):
        return []
    raw_items = data.get("items")
    if not isinstance(raw_items, list):
        return []

    items: list[RawItem] = []
    seen: set[str] = set()
    for raw in raw_items:
        if not isinstance(raw, dict):
            continue
        if raw.get("resource_type") not in (None, "article"):
            continue
        resource = raw.get("resource")
        if not isinstance(resource, dict):
            continue
        external_id = str(resource.get("id") or "").strip()
        title = str(resource.get("title") or "").strip()
        if not external_id or not title or external_id in seen:
            continue
        seen.add(external_id)

        rank = len(items) + 1
        category_keys = _category_keys(resource.get("categories"))
        tags = ["华尔街见闻"]
        tags.extend(CATEGORY_LABELS.get(key, key) for key in category_keys)
        is_paid = bool(resource.get("is_paid") or resource.get("vip_type"))
        if is_paid:
            tags.append("付费")
        source_name = str(resource.get("source_name") or "").strip()
        items.append(
            RawItem(
                source=META.key,
                external_id=external_id,
                title=title,
                url=_article_url(resource, external_id),
                summary=strip_html(str(resource.get("content_short") or "")),
                author=_author(resource),
                language="zh",
                tags=tuple(dict.fromkeys(tags)),
                score=None,
                score_label="最多阅读榜",
                published_at=_published_at(resource.get("display_time")),
                extra={
                    "rank": rank,
                    "source_name": source_name,
                    "category_keys": category_keys,
                    "is_paid": is_paid,
                    "score_display": f"最多阅读榜第 {rank} 位",
                },
            )
        )
    return items


def _article_url(resource: Mapping[str, Any], external_id: str) -> str:
    uri = str(resource.get("uri") or "").strip()
    if uri.startswith("https://wallstreetcn.com/") or uri.startswith("http://wallstreetcn.com/"):
        return uri
    return f"https://wallstreetcn.com/articles/{external_id}"


def _author(resource: Mapping[str, Any]) -> str | None:
    author = resource.get("author")
    if isinstance(author, Mapping):
        name = str(author.get("display_name") or "").strip()
        if name:
            return name
    source_name = str(resource.get("source_name") or "").strip()
    return source_name or None


def _category_keys(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    keys: list[str] = []
    for entry in value:
        if not isinstance(entry, Mapping):
            continue
        key = str(entry.get("property_key") or "").strip()
        if key:
            keys.append(key)
    return list(dict.fromkeys(keys))


def _published_at(value: object) -> datetime | None:
    try:
        timestamp = int(str(value))
    except (TypeError, ValueError):
        return None
    if timestamp <= 0:
        return None
    try:
        return datetime.fromtimestamp(timestamp, tz=UTC)
    except (OSError, OverflowError, ValueError):
        return None
