from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from scripts.tech_radar.config import AiSettings
from scripts.tech_radar.http import HttpResponse
from scripts.tech_radar.pipeline import run_source
from scripts.tech_radar.storage import RadarStore
from scripts.tech_radar.taxonomy import load_taxonomy
from tech_radar_helpers import FakeHttpClient, fixture_text, make_response, make_settings

NOW = datetime(2026, 11, 15, 3, 0, tzinfo=UTC)
WEEK = "2026-W46"


def test_pipeline_writes_raw_markdown_and_db(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    taxonomy = load_taxonomy(settings.taxonomy_file)
    client = FakeHttpClient(
        [make_response(fixture_text("github_trending.html").encode(), content_type="text/html")]
    )
    summary = run_source(
        "github_trending",
        settings=settings,
        taxonomy=taxonomy,
        client=client,
        now=NOW,
    )
    assert summary.status == "success"
    assert summary.item_count == 2
    assert summary.raw_paths
    assert summary.markdown_path is not None
    assert summary.raw_paths[0].exists()
    assert summary.markdown_path.exists()
    with RadarStore(settings.database_path) as store:
        runs = store.runs_for_week(WEEK)
    assert len(runs) == 1
    assert runs[0]["status"] == "success"
    assert runs[0]["raw_paths"]


def test_pipeline_403_is_auditable(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    taxonomy = load_taxonomy(settings.taxonomy_file)
    response = HttpResponse(
        url="https://github.com/trending?since=weekly",
        status=403,
        headers={"content-type": "text/html"},
        body=b"<html>Just a moment...</html>",
    )
    client = FakeHttpClient([response])
    summary = run_source(
        "github_trending",
        settings=settings,
        taxonomy=taxonomy,
        client=client,
        now=NOW,
    )
    assert summary.status == "failed"
    assert summary.raw_paths[0].read_bytes() == b"<html>Just a moment...</html>"
    assert summary.markdown_path is not None
    assert "抓取失败" in summary.markdown_path.read_text(encoding="utf-8")


class FakeSummarizer:
    model = "fake-model"
    prompt_version = "test-v1"

    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[str] = []

    def summarize(self, *, title: str, content: str, source_label: str) -> str:
        self.calls.append(title)
        if self.fail:
            raise RuntimeError("model down")
        assert source_label == "中指云"
        assert "城市指数" in content
        return f"AI 摘要：{title}"


def _cih_client() -> FakeHttpClient:
    return FakeHttpClient(
        [
            make_response(
                fixture_text("cih_new_house.html").encode(),
                url="https://www.cih-index.com/data/index/newHouse.html",
                content_type="text/html",
            ),
            make_response(
                fixture_text("cih_esf_house.html").encode(),
                url="https://www.cih-index.com/data/index/esfHouse.html",
                content_type="text/html",
            ),
        ]
    )


def test_pipeline_summarizes_content_source_items(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    taxonomy = load_taxonomy(settings.taxonomy_file)
    summarizer = FakeSummarizer()
    summary = run_source(
        "cih_index",
        settings=settings,
        taxonomy=taxonomy,
        client=_cih_client(),
        now=NOW,
        summarizer=summarizer,
    )

    assert summary.status == "success"
    assert len(summarizer.calls) == 2
    with RadarStore(settings.database_path) as store:
        items = store.items_for_run(summary.run_id)
    assert len(items) == 2
    assert all(item["extra"]["ai_summary_status"] == "ok" for item in items)
    assert all(item["extra"]["ai_summary"].startswith("AI 摘要：") for item in items)
    assert all(item["extra"]["ai_summary_model"] == "fake-model" for item in items)


def test_pipeline_does_not_summarize_list_source(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    taxonomy = load_taxonomy(settings.taxonomy_file)
    summarizer = FakeSummarizer()
    client = FakeHttpClient(
        [make_response(fixture_text("github_trending.html").encode(), content_type="text/html")]
    )
    summary = run_source(
        "github_trending",
        settings=settings,
        taxonomy=taxonomy,
        client=client,
        now=NOW,
        summarizer=summarizer,
    )
    assert summary.status == "success"
    assert summarizer.calls == []


def test_pipeline_ai_failure_falls_back_to_partial(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    taxonomy = load_taxonomy(settings.taxonomy_file)
    summary = run_source(
        "cih_index",
        settings=settings,
        taxonomy=taxonomy,
        client=_cih_client(),
        now=NOW,
        summarizer=FakeSummarizer(fail=True),
    )

    assert summary.status == "partial"
    assert summary.markdown_path is not None
    assert summary.markdown_path.exists()
    with RadarStore(settings.database_path) as store:
        items = store.items_for_run(summary.run_id)
    assert all(item["extra"]["ai_summary_status"] == "failed" for item in items)
    assert all("ai_summary_error" in item["extra"] for item in items)


def test_pipeline_missing_ai_key_marks_partial(tmp_path: Path) -> None:
    settings = replace(
        make_settings(tmp_path),
        ai=AiSettings(
            enabled=True,
            model="fake-model",
            api_key_env="TECH_RADAR_TEST_MISSING_KEY",
        ),
    )
    taxonomy = load_taxonomy(settings.taxonomy_file)
    summary = run_source(
        "cih_index",
        settings=settings,
        taxonomy=taxonomy,
        client=_cih_client(),
        now=NOW,
    )
    assert summary.status == "partial"
    with RadarStore(settings.database_path) as store:
        items = store.items_for_run(summary.run_id)
    assert all(item["extra"]["ai_summary_status"] == "failed" for item in items)
    assert all("TECH_RADAR_TEST_MISSING_KEY" in item["extra"]["ai_summary_error"] for item in items)
