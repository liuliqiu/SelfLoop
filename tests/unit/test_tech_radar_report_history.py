from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from scripts.tech_radar.report_history import (
    classify_novelty,
    load_history,
    previous_weeks,
)
from scripts.tech_radar.report_types import ItemTrace

NOW = datetime(2026, 11, 16, 3, 0, tzinfo=UTC)


def _item(
    *,
    url: str = "https://example.com/a",
    title: str = "LLM benchmark",
    score: int = 100,
    period: str = "",
    sources: list[str] | None = None,
) -> ItemTrace:
    return ItemTrace(
        item_id=1,
        sources=sources or ["ai_index"],
        title=title,
        url=url,
        canonical_url=url,
        summary="transformer benchmark",
        author=None,
        language="en",
        tags=["Foundation Models & LLMs"],
        score=score,
        score_label="热度",
        score_display=str(score),
        published_at=None,
        first_seen_at=NOW,
        last_seen_at=NOW,
        best_rank=1,
        best_score=score,
        seen_count=1,
        fetch_category="ai_algorithm",
        report_category="ai_algorithm",
        confidence=0.8,
        reason="llm",
        source_markdown_paths=[],
        raw_paths=[],
        rank_score=0.6,
        period_label=period,
    )


def _write_history(
    root: Path,
    week: str,
    items: list[dict[str, object]],
    *,
    prefix: str = "tech-radar",
) -> None:
    directory = root / week
    directory.mkdir(parents=True)
    payload = {"week": week, "items": items}
    (directory / f"{prefix}-{week}.process.json").write_text(
        json.dumps(payload, ensure_ascii=False),
        encoding="utf-8",
    )


def test_previous_weeks() -> None:
    assert previous_weeks("2026-W47", 2) == ["2026-W45", "2026-W46"]


def test_load_history_reads_selected_items(tmp_path: Path) -> None:
    _write_history(
        tmp_path,
        "2026-W46",
        [
            {
                "url": "https://example.com/a",
                "title": "LLM benchmark",
                "sources": ["ai_index"],
                "report_category": "ai_algorithm",
                "summary": "transformer benchmark",
                "rank_score": 0.6,
                "score": 100,
                "tags": ["Foundation Models & LLMs"],
                "decision": "selected",
            },
            {
                "url": "https://example.com/skip",
                "title": "skipped",
                "decision": "excluded",
            },
        ],
    )
    history = load_history([tmp_path], "2026-W47", weeks=1)
    assert history.weeks == ["2026-W46"]
    assert "https://example.com/a" in history.entries
    assert "https://example.com/skip" not in history.entries


def test_load_history_reads_new_radar_process_json(tmp_path: Path) -> None:
    _write_history(
        tmp_path,
        "2026-W46",
        [
            {
                "url": "https://example.com/a",
                "title": "LLM benchmark",
                "sources": ["ai_index"],
                "report_category": "ai_algorithm",
                "summary": "transformer benchmark",
                "rank_score": 0.6,
                "score": 100,
                "tags": ["Foundation Models & LLMs"],
                "decision": "selected",
            }
        ],
        prefix="radar",
    )
    history = load_history([tmp_path], "2026-W47", weeks=1)
    assert "https://example.com/a" in history.entries


def test_novelty_new_repeat_progress_and_period(tmp_path: Path) -> None:
    history = load_history([], "2026-W47", weeks=0)
    assert classify_novelty(_item(), history)[0] == "new"

    _write_history(
        tmp_path,
        "2026-W46",
        [
            {
                "url": "https://example.com/a",
                "title": "LLM benchmark",
                "sources": ["ai_index"],
                "report_category": "ai_algorithm",
                "summary": "transformer benchmark",
                "rank_score": 0.6,
                "score": 100,
                "tags": ["Foundation Models & LLMs"],
                "period_label": "2026年9月",
                "decision": "selected",
            }
        ],
    )
    history = load_history([tmp_path], "2026-W47", weeks=1)
    assert classify_novelty(_item(), history)[0] == "repeat"
    assert classify_novelty(_item(score=150), history)[0] == "progress"
    assert classify_novelty(_item(period="2026年10月"), history)[0] == "new"


def test_history_from_summary_fallback_by_title(tmp_path: Path) -> None:
    week = "2026-W46"
    directory = tmp_path / week
    directory.mkdir()
    payload = {
        "categories": [
            {
                "key": "ai_algorithm",
                "items": [
                    {
                        "url": "http://127.0.0.1:8765/l/l_test",
                        "title": "LLM benchmark",
                        "sources": ["ai_index"],
                        "summary": "transformer benchmark",
                        "rank_score": 0.6,
                        "score": 100,
                        "tags": ["Foundation Models & LLMs"],
                    }
                ],
            }
        ]
    }
    (directory / f"tech-radar-{week}.json").write_text(
        json.dumps(payload, ensure_ascii=False),
        encoding="utf-8",
    )
    history = load_history([tmp_path], "2026-W47", weeks=1)
    assert history.by_title
    assert classify_novelty(_item(), history)[0] == "repeat"
