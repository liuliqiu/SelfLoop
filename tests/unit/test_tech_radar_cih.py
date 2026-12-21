from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from scripts.tech_radar.http import HttpResponse
from scripts.tech_radar.pipeline import run_source
from scripts.tech_radar.render_summary import render_summary_markdown, summary_to_dict
from scripts.tech_radar.report import build_report
from scripts.tech_radar.sources.base import SourceError
from scripts.tech_radar.sources.cih_index import (
    ESF_PAGE_URL,
    PAGE_URL,
    CihIndexSource,
    parse_page,
)
from scripts.tech_radar.storage import RadarStore
from scripts.tech_radar.taxonomy import load_taxonomy
from tech_radar_helpers import (
    FakeHttpClient,
    fixture_text,
    make_response,
    make_settings,
    now_for_tests,
)

TZ = ZoneInfo("Asia/Shanghai")
NOW = datetime(2026, 11, 15, 3, 0, tzinfo=UTC)
WEEK = "2026-W46"


def _html(name: str, *, url: str) -> HttpResponse:
    return make_response(
        fixture_text(name).encode("utf-8"),
        url=url,
        content_type="text/html; charset=utf-8",
    )


def test_cih_source_is_content_type() -> None:
    assert CihIndexSource.meta.fetch_type == "content"


def test_cih_parse_new_house() -> None:
    item = parse_page(fixture_text("cih_new_house.html"), kind="newHouse", tz=TZ)

    assert item.source == "cih_index"
    assert item.external_id == "newhouse-2026-10"
    assert item.title == "2026年10月百城新建住宅价格指数"
    assert item.url == f"{PAGE_URL}?month=2026-10"
    assert item.author == "中指研究院"
    assert item.score is None
    assert item.score_label == "月度指数"
    assert item.published_at == datetime(2026, 10, 30, 16, 0, tzinfo=UTC)
    assert item.tags == ("中指云", "百城价格指数", "新建住宅", "房地产")
    assert "17,316" in item.summary
    assert "环比 +0.18%" in item.summary
    assert "同比 +2.02%" in item.summary
    assert "上涨 32 城、下跌 61 城、持平 7 城" in item.summary
    assert item.extra["up_cities"] == 32
    assert item.extra["down_cities"] == 61
    assert item.extra["yoy_pct"] == 2.0209
    assert item.extra["top_city"]["name"] == "宁波"
    assert item.extra["bottom_city"]["name"] == "佛山"
    assert len(item.extra["cities"]) == 2
    assert item.extra["score_display"] == "2026年10月 · 百城均价 17,316 元/平方米（环比 +0.18%）"


def test_cih_parse_second_hand_house() -> None:
    item = parse_page(fixture_text("cih_esf_house.html"), kind="esfHouse", tz=TZ)

    assert item.external_id == "esfhouse-2026-10"
    assert item.title == "2026年10月百城二手住宅价格指数"
    assert item.url == f"{ESF_PAGE_URL}?month=2026-10"
    assert "12,376" in item.summary
    assert "环比 -0.61%" in item.summary
    assert "同比 -6.72%" in item.summary
    assert "上涨 1 城、下跌 99 城、持平 0 城" in item.summary
    assert item.extra["cities"][0]["city"] == "三亚"


def test_cih_fetch_reads_both_pages(tmp_path: Path) -> None:
    client = FakeHttpClient(
        [
            _html("cih_new_house.html", url=PAGE_URL),
            _html("cih_esf_house.html", url=ESF_PAGE_URL),
        ]
    )
    result = CihIndexSource().fetch(client, now=now_for_tests(), settings=make_settings(tmp_path))
    assert len(result.items) == 2
    assert result.warnings == ()
    assert [call[1] for call in client.calls] == [PAGE_URL, ESF_PAGE_URL]


def test_cih_fetch_keeps_one_item_when_other_page_is_invalid(tmp_path: Path) -> None:
    client = FakeHttpClient(
        [
            _html("cih_new_house.html", url=PAGE_URL),
            make_response(b"<html>changed</html>", url=ESF_PAGE_URL, content_type="text/html"),
        ]
    )
    result = CihIndexSource().fetch(client, now=now_for_tests(), settings=make_settings(tmp_path))
    assert len(result.items) == 1
    assert result.items[0].extra["kind"] == "newHouse"
    assert any("二手住宅解析失败" in warning for warning in result.warnings)


def test_cih_fetch_fails_when_both_pages_fail(tmp_path: Path) -> None:
    client = FakeHttpClient(
        [
            make_response(b"<html>changed</html>", url=PAGE_URL, content_type="text/html"),
            make_response(b"<html>changed</html>", url=ESF_PAGE_URL, content_type="text/html"),
        ]
    )
    with pytest.raises(SourceError, match="解析失败"):
        CihIndexSource().fetch(client, now=now_for_tests(), settings=make_settings(tmp_path))


def test_cih_parse_rejects_missing_state() -> None:
    with pytest.raises(ValueError, match="INITIAL_STATE"):
        parse_page("<html>changed</html>", kind="newHouse", tz=TZ)


def test_cih_markdown_contains_summary_and_city_table(tmp_path: Path) -> None:
    client = FakeHttpClient(
        [
            _html("cih_new_house.html", url=PAGE_URL),
            _html("cih_esf_house.html", url=ESF_PAGE_URL),
        ]
    )
    result = CihIndexSource().fetch(client, now=now_for_tests(), settings=make_settings(tmp_path))
    markdown = CihIndexSource().render_markdown(
        result,
        fetched_at=now_for_tests(),
        raw_paths=(),
    )
    assert "2026年10月百城新建住宅价格指数" in markdown
    assert "2026年10月百城二手住宅价格指数" in markdown
    assert "### 城市指数" in markdown
    assert "| 三亚 | 23,476 | +0.11% | -1.16% | 18,000 |" in markdown
    assert "环比涨幅最大：宁波 +0.65%" in markdown


def test_cih_pipeline_and_weekly_report_scope(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    taxonomy = load_taxonomy(settings.taxonomy_file)
    client = FakeHttpClient(
        [
            _html("cih_new_house.html", url=PAGE_URL),
            _html("cih_esf_house.html", url=ESF_PAGE_URL),
        ]
    )
    summary = run_source(
        "cih_index",
        settings=settings,
        taxonomy=taxonomy,
        client=client,
        now=NOW,
    )
    assert summary.status == "success"
    assert summary.item_count == 2
    assert len(summary.raw_paths) == 2
    assert summary.markdown_path is not None
    assert "城市指数" in summary.markdown_path.read_text(encoding="utf-8")

    with RadarStore(settings.database_path) as store:
        assert len(store.runs_for_week(WEEK)) == 1
        assert len(store.weekly_items(WEEK)) == 2

    trace = build_report(settings, taxonomy, WEEK, now=NOW)
    cih_items = [item for item in trace.items if item.sources == ["cih_index"]]
    assert len(cih_items) == 2
    assert {item.report_category for item in cih_items} == {"finance"}
    summary_md = render_summary_markdown(trace)
    assert "| 中指云 | success | 2 |" in summary_md
    assert "数据周期：2026年10月" in summary_md
    assert any(period.label == "2026年10月" for period in trace.periods)
    summary_payload = summary_to_dict(trace)
    summary_sources = {entry["source"]: entry for entry in summary_payload["sources"]}
    assert summary_sources["cih_index"]["fetch_type"] == "content"
    assert summary_sources["cih_index"]["latest"]["item_count"] == 2
    assert summary_payload["periods"][0]["label"] == "2026年10月"
    assert summary_payload["periods"][0]["start"] == "2026-10-01"

    next_trace = build_report(settings, taxonomy, "2026-W47", now=NOW)
    assert not any(item.sources == ["cih_index"] for item in next_trace.items)
    assert "| 中指云 |" not in render_summary_markdown(next_trace)
    assert all(entry["source"] != "cih_index" for entry in summary_to_dict(next_trace)["sources"])
