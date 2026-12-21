"""Shared data models for the tech radar tool."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

FetchType = Literal["list", "content"]

SOURCE_KEYS: tuple[str, ...] = (
    "github_trending",
    "ai_index",
    "cool_papers",
    "modelscope_papers",
    "huggingface_papers",
    "juejin",
    "hacker_news",
    "product_hunt",
    "zhihu",
    "wallstreetcn",
    "cls",
    "ifeng",
    "cih_index",
    "yiche",
)

MONTHLY_SOURCE_KEYS: tuple[str, ...] = ("cih_index", "yiche")
DAILY_SOURCE_KEYS: tuple[str, ...] = tuple(
    key for key in SOURCE_KEYS if key not in MONTHLY_SOURCE_KEYS
)

SOURCE_LABELS: dict[str, str] = {
    "github_trending": "GitHub Trending",
    "ai_index": "AI Index",
    "cool_papers": "Cool Papers",
    "modelscope_papers": "ModelScope Papers",
    "huggingface_papers": "Hugging Face Papers",
    "juejin": "稀土掘金",
    "hacker_news": "Hacker News",
    "product_hunt": "Product Hunt",
    "zhihu": "知乎热榜",
    "wallstreetcn": "华尔街见闻",
    "cls": "财联社",
    "ifeng": "凤凰网",
    "cih_index": "中指云",
    "yiche": "易车销量榜",
}

SOURCE_ORDER: dict[str, int] = {key: index for index, key in enumerate(SOURCE_KEYS)}


@dataclass(frozen=True, slots=True)
class SourceMeta:
    """Static metadata for one source."""

    key: str
    label: str
    url: str
    method: str
    notes: str = ""
    fetch_type: FetchType = "list"


@dataclass(frozen=True, slots=True)
class RawItem:
    """A normalized item parsed from a source response."""

    source: str
    external_id: str
    title: str
    url: str
    summary: str = ""
    author: str | None = None
    language: str | None = None
    tags: tuple[str, ...] = ()
    score: int | None = None
    score_label: str = ""
    published_at: datetime | None = None
    extra: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class FetchResult:
    """Items plus non-fatal warnings from a source fetch."""

    items: tuple[RawItem, ...]
    warnings: tuple[str, ...] = ()
    complete: bool = True


@dataclass(frozen=True, slots=True)
class Classification:
    """Classification assigned to one item."""

    category: str
    confidence: float
    reason: str


@dataclass(frozen=True, slots=True)
class ClassifiedItem:
    """A raw item together with its classification."""

    item: RawItem
    classification: Classification


@dataclass(frozen=True, slots=True)
class RunSummary:
    """Result of one source fetch run."""

    run_id: str
    source: str
    status: str
    item_count: int
    error: str
    raw_paths: tuple[Path, ...]
    markdown_path: Path | None
    started_at: datetime
    finished_at: datetime
    complete: bool = True
