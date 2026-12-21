from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from scripts.tech_radar.classify import Classifier
from scripts.tech_radar.models import ClassifiedItem, RawItem
from scripts.tech_radar.report_export import export_inputs
from scripts.tech_radar.storage import RadarStore
from scripts.tech_radar.taxonomy import load_taxonomy
from tech_radar_helpers import make_settings

NOW = datetime(2026, 11, 15, 3, 0, tzinfo=UTC)
WEEK = "2026-W46"


def _seed(settings) -> None:
    taxonomy = load_taxonomy(settings.taxonomy_file)
    classifier = Classifier(taxonomy)
    item = RawItem(
        source="github_trending",
        external_id="repo",
        title="Rust compiler",
        url="https://example.com/rust",
        summary="compiler",
    )
    with RadarStore(settings.database_path) as store:
        store.start_run(
            run_id="run-export",
            source="github_trending",
            started_at=NOW,
            week=WEEK,
            taxonomy_sha256=taxonomy.sha256,
        )
        store.save_items(
            run_id="run-export",
            source="github_trending",
            week=WEEK,
            fetched_at=NOW,
            items=(ClassifiedItem(item=item, classification=classifier.classify(item)),),
        )
        raw = settings.raw_dir / WEEK / "x.html"
        raw.parent.mkdir(parents=True, exist_ok=True)
        raw.write_text("raw", encoding="utf-8")
        store.finish_run(
            run_id="run-export",
            finished_at=NOW,
            status="success",
            item_count=1,
            error="",
            raw_paths=(raw,),
            markdown_path=None,
        )


def test_export_inputs_from_db(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    _seed(settings)
    paths = export_inputs(home=settings.home, config_path=None)
    assert len(paths) == 1
    assert paths[0].name == "run-export.json"
    assert paths[0].is_file()
    again = export_inputs(home=settings.home, config_path=None)
    assert again == paths


def test_export_inputs_no_overwrite(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    _seed(settings)
    first = export_inputs(home=settings.home, config_path=None)
    first[0].write_text("{}", encoding="utf-8")
    skipped = export_inputs(home=settings.home, config_path=None, overwrite=False)
    assert skipped == []
    assert first[0].read_text(encoding="utf-8") == "{}"


def test_export_inputs_week_filter(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    _seed(settings)
    assert export_inputs(home=settings.home, config_path=None, weeks=["2026-W47"]) == []
    assert export_inputs(home=settings.home, config_path=None, weeks=[WEEK])
