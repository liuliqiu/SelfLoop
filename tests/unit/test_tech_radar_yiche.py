from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from scripts.tech_radar import yiche
from scripts.tech_radar.models import FetchResult
from scripts.tech_radar.pipeline import run_source
from scripts.tech_radar.report import build_report, write_reports
from scripts.tech_radar.sources.base import SourceError
from scripts.tech_radar.sources.yiche import YicheSource
from scripts.tech_radar.storage import RadarStore
from scripts.tech_radar.taxonomy import load_taxonomy
from tech_radar_helpers import (
    FakeHttpClient,
    fixture_json,
    make_response,
    make_settings,
    now_for_tests,
    response_json,
)

WEEK = "2026-W46"


def _success_client() -> FakeHttpClient:
    return FakeHttpClient(
        [
            response_json(fixture_json("yiche_months.json")),
            response_json(fixture_json("yiche_brand_rank.json")),
            response_json(fixture_json("yiche_serial_rank.json")),
        ]
    )


def _fetch(client: FakeHttpClient, *, month: str = "latest", now: datetime | None = None):
    settings = make_settings(Path("/tmp/yiche-unused"))
    settings = replace(settings, yiche_month=month)
    return YicheSource().fetch(client, now=now or now_for_tests(), settings=settings)


def test_yiche_signature_matches_frontend_formula() -> None:
    assert yiche.sign_param("secret", "508", '{"a":1}', "123") == "d9da1bf19718d8ce954cdd1099b3e913"


def test_yiche_brand_rows_follows_pagination() -> None:
    page_one = {
        "status": "1",
        "data": {
            "count": 2,
            "list": [
                {"rank": 1, "brandName": "A", "num": "10", "masterId": 1},
            ],
        },
    }
    page_two = {
        "status": "1",
        "data": {
            "count": 2,
            "list": [
                {"rank": 2, "brandName": "B", "num": "20", "masterId": 2},
            ],
        },
    }
    api = yiche.YicheApi(
        FakeHttpClient([response_json(page_one), response_json(page_two)]),
        clock=lambda: 1.0,
    )
    rows, total = api.brand_rows("2026-10", yiche.YicheParams(page_size=1))
    assert total == 2
    assert [row["brandName"] for row in rows] == ["A", "B"]


def test_yiche_source_builds_company_and_brand_items() -> None:
    result = _fetch(_success_client())

    assert len(result.items) == 2
    company, brand = result.items
    assert company.extra["kind"] == "company_rank"
    assert brand.extra["kind"] == "brand_rank"
    assert company.extra["total"] == 3650
    assert brand.extra["total"] == 3650
    assert brand.extra["count"] == 12
    assert company.extra["target_month"] == "2026-10"
    assert company.extra["latest_month"] == "2026-10"
    assert result.complete is True

    companies = {row["name"]: row for row in company.extra["companies"]}
    assert companies["比亚迪集团"]["sales"] == 1450
    assert companies["比亚迪集团"]["share"] == pytest.approx(0.39726)
    children = {row["name"]: row for row in companies["比亚迪集团"]["children"]}
    assert children["王朝"]["sales"] == 600
    assert children["海洋"]["sales"] == 400
    assert children["其他"]["sales"] == 100
    assert children["方程豹"]["sales"] == 200
    assert companies["吉利汽车集团"]["sales"] == 1100
    assert companies["赛力斯集团"]["sales"] == 200
    assert companies["上汽集团"]["sales"] == 50
    assert companies["奇瑞集团"]["sales"] == 40
    assert companies["北汽集团"]["sales"] == 10

    assert company.extra["other"]["sales"] == 100
    assert any("比亚迪未匹配车型" in warning for warning in company.extra["warnings"])
    assert any("未匹配到车企分组" in warning for warning in company.extra["warnings"])


def test_yiche_markdown_contains_both_tables_and_shares() -> None:
    result = _fetch(_success_client())
    markdown = YicheSource().render_markdown(
        result,
        fetched_at=now_for_tests(),
        raw_paths=(),
    )
    assert "## 车企排行" in markdown
    assert "## 子品牌明细" in markdown
    assert "## 品牌排行" in markdown
    assert "39.73%" in markdown
    assert "比亚迪集团" in markdown
    assert "王朝" in markdown
    assert "榜单内合计（非市场总销量）" in markdown
    assert "目标月份：2026-10" in markdown
    assert "发布时间不固定" in markdown


def test_yiche_item_only_render_keeps_one_section() -> None:
    result = _fetch(_success_client())
    brand = next(item for item in result.items if item.extra["kind"] == "brand_rank")
    markdown = YicheSource().render_markdown(
        FetchResult(items=(brand,), warnings=result.warnings),
        fetched_at=now_for_tests(),
        raw_paths=(),
    )
    assert "## 品牌排行" in markdown
    assert "## 车企排行" not in markdown


def test_yiche_serial_failure_returns_brand_only() -> None:
    client = FakeHttpClient(
        [
            response_json(fixture_json("yiche_months.json")),
            response_json(fixture_json("yiche_brand_rank.json")),
            make_response(
                b'{"status":"0","message":"serial down"}',
                content_type="application/json",
            ),
        ]
    )
    result = _fetch(client)
    assert len(result.items) == 1
    assert result.items[0].extra["kind"] == "brand_rank"
    assert result.complete is False
    assert any("车企子品牌拆分不可用" in warning for warning in result.warnings)


def test_yiche_brand_api_failure_raises_source_error() -> None:
    client = FakeHttpClient(
        [
            response_json(fixture_json("yiche_months.json")),
            make_response(
                b'{"status":"0","message":"brand down"}',
                content_type="application/json",
            ),
        ]
    )
    with pytest.raises(SourceError, match="brand down"):
        _fetch(client)


def test_yiche_rejects_old_latest_month() -> None:
    client = FakeHttpClient([response_json({"status": "1", "data": {"month": ["2026-09-01"]}})])
    with pytest.raises(SourceError, match=r"目标月份 2026-10"):
        _fetch(client)


def test_yiche_target_month_uses_local_timezone() -> None:
    client = FakeHttpClient([response_json({"status": "1", "data": {"month": ["2026-10-01"]}})])
    with pytest.raises(SourceError, match=r"目标月份 2026-11"):
        _fetch(client, now=datetime(2026, 12, 6, 23, 0, tzinfo=UTC))


def test_yiche_explicit_month_skips_month_api() -> None:
    client = FakeHttpClient(
        [
            response_json(fixture_json("yiche_brand_rank.json")),
            response_json(fixture_json("yiche_serial_rank.json")),
        ]
    )
    result = _fetch(client, month="2026-09")
    assert len(result.items) == 2
    assert "get_year_month_rank_time" not in client.calls[0][1]
    assert "get_brand_sale_ranking" in client.calls[0][1]


def test_yiche_pipeline_archives_content_run(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    taxonomy = load_taxonomy(settings.taxonomy_file)
    summary = run_source(
        "yiche",
        settings=settings,
        taxonomy=taxonomy,
        client=_success_client(),
        now=now_for_tests(),
    )
    assert summary.item_count == 2
    assert summary.status == "success"
    assert summary.complete is True
    assert summary.markdown_path is not None
    assert summary.markdown_path.exists()
    assert len(summary.raw_paths) == 3
    with RadarStore(settings.database_path) as store:
        runs = store.runs_for_week(WEEK)
        items = store.items_for_run(summary.run_id)
    assert runs[0]["status"] == "success"
    assert len(items) == 2
    assert {item["extra"]["kind"] for item in items} == {"company_rank", "brand_rank"}


def test_yiche_pipeline_marks_partial_as_incomplete(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    taxonomy = load_taxonomy(settings.taxonomy_file)
    client = FakeHttpClient(
        [
            response_json(fixture_json("yiche_months.json")),
            response_json(fixture_json("yiche_brand_rank.json")),
            make_response(
                b'{"status":"0","message":"serial down"}',
                content_type="application/json",
            ),
        ]
    )
    summary = run_source(
        "yiche",
        settings=settings,
        taxonomy=taxonomy,
        client=client,
        now=now_for_tests(),
    )
    assert summary.status == "partial"
    assert summary.complete is False


def test_yiche_items_reach_report_without_url_dedupe(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    taxonomy = load_taxonomy(settings.taxonomy_file)
    summary = run_source(
        "yiche",
        settings=settings,
        taxonomy=taxonomy,
        client=_success_client(),
        now=now_for_tests(),
    )
    assert summary.item_count == 2

    trace = build_report(settings, taxonomy, WEEK, now=now_for_tests())
    yiche_items = [item for item in trace.items if item.sources == ["yiche"]]
    assert len(yiche_items) == 2
    assert {item.fetch_type for item in yiche_items} == {"content"}
    paths = write_reports(trace)
    finance = (paths["category_dir"] / "财经.md").read_text(encoding="utf-8")
    assert "新能源车企销量与市场份额" in finance
    assert "新能源品牌销量排行" in finance
    assert finance.count("/artifacts/view?path=") >= 2
