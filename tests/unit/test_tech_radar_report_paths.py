from __future__ import annotations

from scripts.tech_radar.report_paths import (
    category_filename,
    category_filenames,
    report_stem,
    short_category_label,
)


def test_report_stem_uses_radar_prefix() -> None:
    assert report_stem("2026-W47") == "radar-2026-W47"


def test_category_filename_strips_report_suffix() -> None:
    assert short_category_label("AI 算法方面最新进展") == "AI 算法"
    assert category_filename("AI 算法方面最新进展", "ai_algorithm") == "AI 算法.md"
    assert category_filename("AI Agent 方面最新进展", "ai_agent") == "AI Agent.md"
    assert category_filename("财经", "finance") == "财经.md"


def test_category_filename_is_filesystem_safe_and_unique() -> None:
    assert category_filename("A/B: C?", "cat") == "A-B- C-.md"
    names = category_filenames(
        [
            ("one", "同一分类方面最新进展"),
            ("two", "同一分类方面最新进展"),
            ("three", "同一分类"),
        ]
    )
    assert len(set(names.values())) == 3
    assert names["one"] == "同一分类.md"
    assert names["two"] == "同一分类-two.md"
    assert names["three"] == "同一分类-three.md"
