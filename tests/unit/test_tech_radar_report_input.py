from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from scripts.tech_radar.cli import execute_report
from scripts.tech_radar.models import RawItem
from scripts.tech_radar.report import build_report
from scripts.tech_radar.report_input import (
    InputItem,
    ReportInputError,
    load_file_input,
    select_input_mode,
    write_input_file,
)
from scripts.tech_radar.report_types import RunTrace
from scripts.tech_radar.taxonomy import load_taxonomy
from tech_radar_helpers import make_settings

NOW = datetime(2026, 11, 15, 3, 0, tzinfo=UTC)
WEEK = "2026-W46"


def _seed_input(settings, *, title: str = "LLM benchmark") -> Path:
    raw = RawItem(
        source="ai_index",
        external_id="paper-1",
        title=title,
        url="https://example.com/paper",
        summary="transformer benchmark",
        tags=("Foundation Models & LLMs",),
        score=100,
        extra={"period": {"kind": "month", "label": "2026年10月", "start": "2026-10-01"}},
    )
    run = RunTrace(
        run_id="run-file-1",
        source="ai_index",
        status="success",
        started_at=NOW,
        finished_at=NOW,
        item_count=1,
        error="",
        raw_paths=(str(settings.raw_dir / WEEK / "a.json"),),
        markdown_path=str(settings.markdown_dir / WEEK / "a.md"),
    )
    return write_input_file(
        settings=settings,
        week=WEEK,
        run=run,
        items=[
            InputItem(
                item=raw,
                rank=1,
                fetched_at=NOW,
                fetch_category="ai_algorithm",
                confidence=0.8,
                reason="ai_algorithm: llm",
            )
        ],
        taxonomy_sha256="abc",
    )


def test_write_and_load_file_input(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    path = _seed_input(settings)
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["schema_version"] == 1
    assert payload["items"][0]["extra"]["period"]["label"] == "2026年10月"
    assert payload["run"]["raw_paths"][0].startswith("raw/")

    bundle = load_file_input(settings, WEEK)
    assert bundle.mode == "files"
    assert len(bundle.runs) == 1
    assert bundle.runs[0].items[0].item.title == "LLM benchmark"
    assert bundle.runs[0].run.raw_paths[0].endswith("a.json")


def test_build_report_from_files_has_period_and_sections(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    _seed_input(settings)
    taxonomy = load_taxonomy(settings.taxonomy_file)
    trace = build_report(settings, taxonomy, WEEK, input_mode="files", now=NOW)
    assert trace.input_mode == "files"
    assert trace.selected_items
    item = trace.selected_items[0]
    assert item.period_label == "2026年10月"
    assert trace.periods[0].start == "2026-10-01"
    assert trace.sections


def test_select_input_mode_auto_and_errors(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    with pytest.raises(ReportInputError):
        select_input_mode(settings, WEEK, "auto")
    _seed_input(settings)
    assert select_input_mode(settings, WEEK, "auto") == "files"
    assert select_input_mode(settings, WEEK, "files") == "files"
    with pytest.raises(ReportInputError):
        select_input_mode(settings, WEEK, "db")


def test_malformed_input_schema_rejected(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    directory = settings.inputs_dir / WEEK
    directory.mkdir(parents=True)
    (directory / "bad.json").write_text(
        json.dumps({"schema_version": 999, "week": WEEK}),
        encoding="utf-8",
    )
    with pytest.raises(ReportInputError, match="schema_version"):
        load_file_input(settings, WEEK)


def test_execute_report_reads_input_dir_without_writing_it(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    _seed_input(settings)
    input_before = sorted(settings.inputs_dir.rglob("*.json"))
    output_dir = tmp_path / "report-out"
    code = execute_report(
        week_value=WEEK,
        input_dir=settings.home,
        input_mode="files",
        output_dir=output_dir,
        write=True,
        link_proxy=False,
        feedback=False,
    )
    assert code == 0
    assert (output_dir / WEEK / f"radar-{WEEK}.md").is_file()
    assert (output_dir / WEEK / f"radar-{WEEK}" / "AI 算法.md").is_file()
    assert sorted(settings.inputs_dir.rglob("*.json")) == input_before


def test_inputs_records_fetch_type(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    path = _seed_input(settings)
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["run"]["fetch_type"] == "list"
    bundle = load_file_input(settings, WEEK)
    assert bundle.runs[0].run.fetch_type == "list"


def test_inputs_without_fetch_type_falls_back_to_source_metadata(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    path = _seed_input(settings)
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["run"].pop("fetch_type")
    payload["run"]["source"] = "cih_index"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    bundle = load_file_input(settings, WEEK)
    assert bundle.runs[0].run.fetch_type == "content"
