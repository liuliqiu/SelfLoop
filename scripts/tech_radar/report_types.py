"""Report trace data structures shared by aggregators and renderers."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import Settings
from .taxonomy import Taxonomy


@dataclass(slots=True)
class RunTrace:
    run_id: str
    source: str
    status: str
    started_at: datetime
    finished_at: datetime | None
    item_count: int
    error: str
    raw_paths: tuple[str, ...]
    markdown_path: str | None
    fetch_type: str = ""


@dataclass(slots=True)
class ItemTrace:
    item_id: int
    sources: list[str]
    title: str
    url: str
    canonical_url: str
    summary: str
    author: str | None
    language: str | None
    tags: list[str]
    score: int | None
    score_label: str
    score_display: str
    published_at: datetime | None
    first_seen_at: datetime
    last_seen_at: datetime
    best_rank: int
    best_score: int | None
    seen_count: int
    fetch_category: str
    report_category: str
    confidence: float
    reason: str
    source_markdown_paths: list[str]
    raw_paths: list[str]
    rank_score: float = 0.0
    decision: str = "candidate"
    decision_reason: str = ""
    item_key: str = ""
    period_label: str = ""
    period_kind: str = ""
    period_start: str = ""
    period_end: str = ""
    novelty: str = "new"
    novelty_reason: str = ""
    last_shown_week: str | None = None
    feedback_boost: float = 1.0
    feedback_reason: str = ""
    fetch_type: str = "list"
    ai_summary: str = ""
    ai_summary_status: str = ""
    ai_summary_model: str = ""
    ai_summary_input_chars: int = 0
    content_key: str = ""


@dataclass(slots=True)
class DedupeTrace:
    key: str
    kept_item_id: int
    discarded_item_ids: list[int]
    sources: list[str]


@dataclass(slots=True)
class CategoryTrace:
    key: str
    label: str
    description: str
    priority: int
    threshold: float
    candidate_count: int
    selected_count: int
    source_counts: dict[str, int] = field(default_factory=dict)
    new_count: int = 0
    progress_count: int = 0
    repeat_count: int = 0
    suppressed_count: int = 0
    section_count: int = 1


@dataclass(slots=True)
class SectionTrace:
    parent_key: str
    parent_label: str
    key: str
    label: str
    index: int
    total: int
    items: list[ItemTrace] = field(default_factory=list)


@dataclass(slots=True)
class PeriodTrace:
    kind: str
    label: str
    start: str | None = None
    end: str | None = None
    sources: list[str] = field(default_factory=list)


@dataclass(slots=True)
class HistoryEntry:
    week: str
    category: str
    sources: list[str]
    title: str
    url: str
    canonical_url: str
    summary_hash: str
    rank_score: float
    score: int | None
    period_label: str = ""
    tags: list[str] = field(default_factory=list)


@dataclass(slots=True)
class HistoryTrace:
    weeks: list[str] = field(default_factory=list)
    entries: dict[str, HistoryEntry] = field(default_factory=dict)
    by_title: dict[str, HistoryEntry] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


@dataclass(slots=True)
class CategoryFeedback:
    key: str
    label: str
    clicks: int
    selected: int
    ctr: float
    boost: float = 1.0


@dataclass(slots=True)
class FeedbackTrace:
    available: bool = False
    weeks: list[str] = field(default_factory=list)
    total_clicks: int = 0
    categories: list[CategoryFeedback] = field(default_factory=list)
    top_items: list[dict[str, Any]] = field(default_factory=list)
    unmatched: list[dict[str, Any]] = field(default_factory=list)
    error: str = ""


@dataclass(slots=True)
class ReportTrace:
    week: str
    start: datetime
    end: datetime
    generated_at: datetime
    timezone: str
    settings: Settings
    taxonomy: Taxonomy
    runs: list[RunTrace]
    flow: dict[str, int]
    items: list[ItemTrace]
    dedupe: list[DedupeTrace]
    categories: list[CategoryTrace]
    selected_items: list[ItemTrace]
    limitations: list[str]
    explain: bool = False
    per_category: int = 0
    per_source: int = 0
    summary_md_path: Path | None = None
    summary_json_path: Path | None = None
    process_md_path: Path | None = None
    process_json_path: Path | None = None
    category_dir: Path | None = None
    category_md_paths: dict[str, Path] = field(default_factory=dict)
    input_mode: str = "db"
    input_dir: Path | None = None
    history_dir: Path | None = None
    output_dir: Path | None = None
    input_files: list[Path] = field(default_factory=list)
    input_warnings: list[str] = field(default_factory=list)
    sections: list[SectionTrace] = field(default_factory=list)
    periods: list[PeriodTrace] = field(default_factory=list)
    history: HistoryTrace | None = None
    feedback: FeedbackTrace | None = None
    recommendations: list[str] = field(default_factory=list)
