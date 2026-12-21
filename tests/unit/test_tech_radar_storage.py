from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from scripts.tech_radar.models import Classification, ClassifiedItem, RawItem
from scripts.tech_radar.storage import RadarStore
from tech_radar_helpers import make_settings


def item(source: str, external_id: str, title: str, url: str) -> ClassifiedItem:
    raw = RawItem(
        source=source,
        external_id=external_id,
        title=title,
        url=url,
        summary="summary",
    )
    return ClassifiedItem(
        item=raw,
        classification=Classification(category="other_tech", confidence=0.5, reason="test"),
    )


def test_store_deduplicates_items_and_accumulates_observations(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    now = datetime(2026, 11, 15, tzinfo=UTC)
    payload = [item("github_trending", "repo", "Rust compiler", "https://github.com/a/b")]
    with RadarStore(settings.database_path) as store:
        for run_index in (1, 2):
            run_id = f"run{run_index}"
            store.start_run(
                run_id=run_id,
                source="github_trending",
                started_at=now,
                week="2026-W46",
                taxonomy_sha256="sha",
            )
            store.save_items(
                run_id=run_id,
                source="github_trending",
                week="2026-W46",
                fetched_at=now,
                items=payload,
            )
            store.finish_run(
                run_id=run_id,
                finished_at=now,
                status="success",
                item_count=1,
                error="",
                raw_paths=(tmp_path / "raw.html",),
                markdown_path=tmp_path / "doc.md",
            )
        counts = store.counts()
        rows = store.weekly_items("2026-W46")
        runs = store.runs_for_week("2026-W46")
    assert counts == {"items": 1, "observations": 2, "runs": 2}
    assert len(rows) == 1
    assert rows[0]["seen_count"] == 2
    assert rows[0]["best_rank"] == 1
    assert len(runs) == 2
    assert runs[0]["raw_paths"] == [str(tmp_path / "raw.html")]
