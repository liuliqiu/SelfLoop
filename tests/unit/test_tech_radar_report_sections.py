from __future__ import annotations

from datetime import UTC, datetime

from scripts.tech_radar.report import _build_sections
from scripts.tech_radar.report_types import CategoryTrace, ItemTrace

NOW = datetime(2026, 11, 16, 3, 0, tzinfo=UTC)


def _item(index: int) -> ItemTrace:
    return ItemTrace(
        item_id=index,
        sources=["ai_index"],
        title=f"item {index}",
        url=f"https://example.com/{index}",
        canonical_url=f"https://example.com/{index}",
        summary="",
        author=None,
        language="en",
        tags=[],
        score=None,
        score_label="",
        score_display="-",
        published_at=None,
        first_seen_at=NOW,
        last_seen_at=NOW,
        best_rank=index,
        best_score=None,
        seen_count=1,
        fetch_category="ai_agent",
        report_category="ai_agent",
        confidence=1.0,
        reason="",
        source_markdown_paths=[],
        raw_paths=[],
        rank_score=1.0 / (index + 1),
    )


def _category() -> CategoryTrace:
    return CategoryTrace(
        key="ai_agent",
        label="AI Agent",
        description="",
        priority=100,
        threshold=3.0,
        candidate_count=25,
        selected_count=25,
    )


def test_sections_split_by_count() -> None:
    sections = _build_sections([_category()], [_item(index) for index in range(25)], 10)
    assert [section.label for section in sections] == [
        "AI Agent（1/3）",
        "AI Agent（2/3）",
        "AI Agent（3/3）",
    ]
    assert [len(section.items) for section in sections] == [10, 10, 5]


def test_sections_zero_means_no_split() -> None:
    sections = _build_sections([_category()], [_item(index) for index in range(25)], 0)
    assert len(sections) == 1
    assert len(sections[0].items) == 25


def test_empty_category_gets_one_empty_section() -> None:
    sections = _build_sections([_category()], [], 10)
    assert len(sections) == 1
    assert sections[0].items == []
