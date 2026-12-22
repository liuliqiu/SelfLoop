from __future__ import annotations

import io
import json
import zipfile
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from typer.testing import CliRunner

import task_center.cli.main as cli
from task_center.services import health_runs, planner
from task_center.storage.db import Database
from task_center.storage.models import PlannerEntry

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "garmin_runs"


@pytest_asyncio.fixture
async def database(config):
    db = await Database.open(config)
    try:
        yield db
    finally:
        await db.close()


def _run(
    activity_id: str,
    *,
    day: str,
    start_time: str,
    distance: float = 5.0,
    pace_seconds: int = 360,
    gct: float | None = 260.0,
    vertical: float | None = 70.0,
    balance: float | None = 50.0,
) -> dict[str, Any]:
    return {
        "activity_id": activity_id,
        "date": day,
        "start_time": start_time,
        "activity_type": "running",
        "name": None,
        "summary": {
            "distance_km": distance,
            "duration_seconds": distance * pace_seconds,
            "duration_text": "30:00",
            "avg_pace_seconds_per_km": pace_seconds,
            "avg_pace": health_runs.format_pace(float(pace_seconds)),
            "avg_heart_rate": 150,
            "max_heart_rate": 160,
            "avg_cadence_spm": 180,
            "calories": 300,
            "elevation_gain_m": 10,
            "start_time": start_time,
        },
        "dynamics": {
            "gct_balance_percent": balance,
            "gct_balance_left_percent": balance,
            "gct_balance_right_percent": round(100 - balance, 2) if balance is not None else None,
            "gct_time_ms": gct,
            "vertical_oscillation_mm": vertical,
            "vertical_ratio_percent": 8.0 if gct is not None else None,
            "step_length_mm": 800.0 if gct is not None else None,
        },
        "splits": [],
        "splits_basis": None,
        "missing": [],
    }


def test_fixture_source_filters_running_and_paginates() -> None:
    source = health_runs.FixtureRunSource(FIXTURE_DIR)
    activities = health_runs.fetch_activities(source, date(2026, 12, 7), date(2026, 12, 8))
    assert [item["activityId"] for item in activities] == [900001, 900002]
    assert [item["activityType"]["typeKey"] for item in activities] == [
        "running",
        "treadmill_running",
    ]

    page = source.activity_page(date(2026, 12, 7), date(2026, 12, 8), 1, 1)
    assert [item["activityId"] for item in page] == [900002]


def test_fixture_run_fetch_writes_runs_weekly_and_index(tmp_path: Path) -> None:
    source = health_runs.FixtureRunSource(FIXTURE_DIR)
    out = tmp_path / "health"
    index = health_runs.run_fetch(source, date(2026, 12, 7), date(2026, 12, 8), out)

    assert index["mode"] == "fixture"
    assert index["activity_count"] == 2
    assert index["run_count"] == 2
    assert index["errors"] == []

    first_path = out / "runs" / "2026-12-07-900001.json"
    second_path = out / "runs" / "2026-12-08-900002.json"
    assert first_path.is_file()
    assert second_path.is_file()
    first = json.loads(first_path.read_text(encoding="utf-8"))
    second = json.loads(second_path.read_text(encoding="utf-8"))

    assert first["summary"]["distance_km"] == 2.0
    assert first["summary"]["avg_pace"] == "5'00\""
    assert first["summary"]["avg_heart_rate"] == 150
    assert first["summary"]["avg_cadence_spm"] == 180
    assert first["dynamics"] == {
        "gct_balance_percent": 50.0,
        "gct_balance_left_percent": 50.0,
        "gct_balance_right_percent": 50.0,
        "gct_time_ms": 260.0,
        "vertical_oscillation_mm": 70.0,
        "vertical_ratio_percent": 8.0,
        "step_length_mm": 800.0,
    }
    assert first["missing"] == []
    assert first["splits_basis"] == "km"
    assert len(first["splits"]) == 2
    assert all(split["distance_km"] == 1.0 for split in first["splits"])

    assert second["dynamics"]["gct_time_ms"] is None
    assert "gct_time_ms" in second["missing"]
    assert "vertical_oscillation_mm" in second["missing"]
    assert second["splits_basis"] == "km"
    assert len(second["splits"]) == 3
    assert "gct_time_ms" in second["splits"][0]["missing"]

    weekly = json.loads((out / "weekly" / "2026-W50.json").read_text(encoding="utf-8"))
    assert weekly["runs"]["count"] == 2
    assert weekly["runs"]["total_distance_km"] == 5.0
    assert weekly["runs"]["average_weighting"] == "distance"
    assert weekly["runs"]["avg_gct_balance_percent"] == 50.0
    assert weekly["runs"]["avg_gct_time_ms"] == 260.0
    assert weekly["runs"]["gct_time_trend"] is None
    assert [item["activity_id"] for item in weekly["runs"]["activities"]] == [
        "900001",
        "900002",
    ]
    assert (out / "runs" / "index.json").is_file()


def test_weekly_merge_keeps_existing_health_fields(tmp_path: Path) -> None:
    weekly_dir = tmp_path / "weekly"
    weekly_dir.mkdir(parents=True)
    path = weekly_dir / "2026-W50.json"
    path.write_text(
        json.dumps({"week": "2026-W50", "sleep": {"avg_total_minutes": 400}}),
        encoding="utf-8",
    )
    payload = {
        "runs": {
            "count": 1,
            "total_distance_km": 5.0,
        }
    }
    health_runs.merge_weekly_runs(tmp_path, {"2026-W50": payload["runs"]})
    merged = json.loads(path.read_text(encoding="utf-8"))
    assert merged["sleep"] == {"avg_total_minutes": 400}
    assert merged["runs"]["count"] == 1


def test_normalize_run_marks_every_missing_dynamic_as_null() -> None:
    activity = {
        "activityId": 7,
        "startTimeLocal": "2026-12-07 18:00:00",
        "activityType": {"typeKey": "running"},
        "distance": 1000.0,
        "duration": 300.0,
        "averageHR": 150,
    }
    messages = {
        "session_mesgs": [
            {
                "start_time": datetime(2026, 12, 7, 10, 0, tzinfo=UTC),
                "total_distance": 1000.0,
                "total_timer_time": 300.0,
            }
        ],
        "record_mesgs": [
            {"timestamp": datetime(2026, 12, 7, 10, 0, tzinfo=UTC), "distance": 0.0},
            {"timestamp": datetime(2026, 12, 7, 10, 5, tzinfo=UTC), "distance": 1000.0},
        ],
    }
    run = health_runs.normalize_run(activity, messages)
    assert run["summary"]["avg_heart_rate"] == 150
    for field in health_runs.DYNAMICS_FIELDS:
        assert run["dynamics"][field] is None
        assert field in run["missing"]
    assert run["splits"][0]["gct_time_ms"] is None


def test_splits_fall_back_to_laps_when_records_have_no_distance() -> None:
    activity = {
        "activityId": 8,
        "startTimeLocal": "2026-12-07 18:00:00",
        "activityType": {"typeKey": "treadmill_running"},
    }
    messages = {
        "session_mesgs": [
            {
                "start_time": datetime(2026, 12, 7, 10, 0, tzinfo=UTC),
                "total_distance": 2000.0,
                "total_timer_time": 600.0,
            }
        ],
        "record_mesgs": [{"timestamp": datetime(2026, 12, 7, 10, 0, tzinfo=UTC)}],
        "lap_mesgs": [
            {
                "total_distance": 1000.0,
                "total_timer_time": 300.0,
                "avg_heart_rate": 150,
                "avg_cadence": 90,
                "avg_stance_time_balance": 50.0,
                "avg_stance_time": 260.0,
                "avg_vertical_oscillation": 70.0,
            },
            {
                "total_distance": 1000.0,
                "total_timer_time": 310.0,
                "avg_heart_rate": 152,
                "avg_cadence": 91,
            },
        ],
    }
    run = health_runs.normalize_run(activity, messages)
    assert run["splits_basis"] == "lap"
    assert len(run["splits"]) == 2
    assert run["splits"][0]["pace"] == "5'00\""
    assert run["splits"][0]["avg_cadence_spm"] == 180
    assert "gct_time_ms" in run["splits"][1]["missing"]


def test_parse_fit_bytes_accepts_zip() -> None:
    raw = (FIXTURE_DIR / "fit" / "900001.fit").read_bytes()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("900001_ACTIVITY.fit", raw)
    messages = health_runs.parse_fit_bytes(buffer.getvalue())
    assert messages["session_mesgs"][0]["total_distance"] == 2000.0


def test_trend_reports_down_when_values_fall() -> None:
    runs = [
        _run("1", day="2026-12-07", start_time="2026-12-07T08:00:00", gct=270.0),
        _run("2", day="2026-12-09", start_time="2026-12-09T08:00:00", gct=265.0),
        _run("3", day="2026-12-11", start_time="2026-12-11T08:00:00", gct=260.0),
    ]
    weekly = health_runs.build_weekly_runs(runs)["2026-W50"]
    assert weekly["gct_time_trend"] == "down"
    assert weekly["gct_time_trend_per_run_ms"] == -5.0


def test_weekly_runs_use_distance_weighted_averages() -> None:
    runs = [
        _run("1", day="2026-12-07", start_time="2026-12-07T08:00:00", distance=10.0, gct=270.0),
        _run("2", day="2026-12-09", start_time="2026-12-09T08:00:00", distance=2.0, gct=250.0),
    ]
    runs[0]["dynamics"]["gct_balance_percent"] = 50.0
    runs[0]["dynamics"]["gct_balance_left_percent"] = 50.0
    runs[0]["dynamics"]["gct_balance_right_percent"] = 50.0
    runs[1]["dynamics"]["gct_balance_percent"] = 51.0
    runs[1]["dynamics"]["gct_balance_left_percent"] = 51.0
    runs[1]["dynamics"]["gct_balance_right_percent"] = 49.0

    weekly = health_runs.build_weekly_runs(runs)["2026-W50"]
    assert weekly["average_weighting"] == "distance"
    assert weekly["avg_gct_time_ms"] == 266.7
    assert weekly["avg_gct_balance_percent"] == 50.17
    assert weekly["avg_gct_balance_deviation_percent"] == 0.33


def test_weekly_runs_fall_back_to_count_weighting_without_distance() -> None:
    runs = [
        _run("1", day="2026-12-07", start_time="2026-12-07T08:00:00", gct=270.0),
        _run("2", day="2026-12-09", start_time="2026-12-09T08:00:00", gct=250.0),
    ]
    runs[0]["summary"]["distance_km"] = None
    weekly = health_runs.build_weekly_runs(runs)["2026-W50"]
    assert weekly["average_weighting"] == "count"
    assert weekly["avg_gct_time_ms"] == 260.0


def test_replace_run_block_preserves_owner_text() -> None:
    content = "热身\n<!-- garmin:run -->\nold\n<!-- /garmin:run -->\n拉伸"
    block = health_runs.render_run_block(
        [_run("1", day="2026-12-07", start_time="2026-12-07T08:00:00")]
    )
    replaced = health_runs.replace_run_block(content, block)
    assert "热身" in replaced
    assert "拉伸" in replaced
    assert "old" not in replaced
    assert replaced.count("<!-- garmin:run -->") == 1
    assert "跑步 5.00 km" in replaced

    appended = health_runs.replace_run_block("计划 10km", block)
    assert appended == f"计划 10km\n\n{block}"


def test_two_runs_same_day_share_one_block() -> None:
    runs = [
        _run("1", day="2026-12-07", start_time="2026-12-07T08:00:00"),
        _run("2", day="2026-12-07", start_time="2026-12-07T18:00:00", balance=50.6),
    ]
    block = health_runs.render_run_block(runs)
    assert block.count("<!-- garmin:run -->") == 1
    assert "08:00 跑步 5.00 km" in block
    assert "18:00 跑步 5.00 km" in block


async def test_plan_and_apply_card_updates_preserve_owner_text(database: Database, config) -> None:
    start = date(2026, 12, 7)
    existing = await planner.create_entry(
        database,
        entry_date=start.isoformat(),
        tag=health_runs.RUN_TAG,
        start_time="07:30",
        end_time="08:30",
        content="今天跑步状态不错",
    )
    runs = [
        _run("1", day=start.isoformat(), start_time="2026-12-07T08:00:00"),
        _run("2", day="2026-12-08", start_time="2026-12-08T08:00:00"),
    ]

    entries = await health_runs.load_card_entries(database, health_runs.run_days(runs))
    plans = health_runs.plan_card_updates(runs, entries)
    assert [(plan["date"], plan["action"]) for plan in plans] == [
        ("2026-12-07", "update"),
        ("2026-12-08", "create"),
    ]
    applied = await health_runs.apply_card_updates(database, plans)
    assert applied[0]["entry_id"] == existing["id"]

    entries = await health_runs.load_card_entries(database, health_runs.run_days(runs))
    by_day = {entry.entry_date: entry for entry in entries}
    updated = by_day["2026-12-07"]
    assert updated.content.startswith("今天跑步状态不错\n\n<!-- garmin:run -->")
    assert updated.start_time == "07:30"
    assert updated.end_time == "08:30"
    assert updated.tag == health_runs.RUN_TAG
    assert "跑步 5.00 km" in updated.content
    assert by_day["2026-12-08"].tag == health_runs.RUN_TAG

    again = health_runs.plan_card_updates(runs, entries)
    assert all(plan["action"] == "unchanged" for plan in again)


def test_plan_prefers_card_with_machine_marker() -> None:
    day = "2026-12-07"
    first = PlannerEntry(
        id="pe_first",
        owner_id="u_test",
        actor_id="u_test",
        entry_date=day,
        tag=health_runs.RUN_TAG,
        start_time=None,
        end_time=None,
        content="跑步记录",
        created_at="2026-12-07T00:00:00Z",
        updated_at="2026-12-07T00:00:00Z",
    )
    marked = PlannerEntry(
        id="pe_marked",
        owner_id="u_test",
        actor_id="u_test",
        entry_date=day,
        tag=health_runs.RUN_TAG,
        start_time=None,
        end_time=None,
        content="晨跑\n<!-- garmin:run -->\nold\n<!-- /garmin:run -->",
        created_at="2026-12-07T01:00:00Z",
        updated_at="2026-12-07T01:00:00Z",
    )
    run = _run("1", day=day, start_time="2026-12-07T08:00:00")
    plans = health_runs.plan_card_updates([run], [first, marked])
    assert plans[0]["entry_id"] == "pe_marked"


def test_cli_dry_run_does_not_create_database(
    config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "load_config", lambda: config)
    out = tmp_path / "health"
    result = CliRunner().invoke(
        cli.app,
        [
            "health",
            "runs",
            "--fixture",
            str(FIXTURE_DIR),
            "--from",
            "2026-12-07",
            "--to",
            "2026-12-08",
            "--out",
            str(out),
            "--dry-run",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "[dry-run]" in result.output
    assert "触地平衡" in result.output
    assert not config.database_path.exists()
    assert (out / "runs" / "2026-12-07-900001.json").is_file()


def test_cli_no_cards_skips_card_planning(
    config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "load_config", lambda: config)
    result = CliRunner().invoke(
        cli.app,
        [
            "health",
            "runs",
            "--fixture",
            str(FIXTURE_DIR),
            "--from",
            "2026-12-07",
            "--to",
            "2026-12-08",
            "--out",
            str(tmp_path / "health"),
            "--no-cards",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "已跳过" in result.output
    assert not config.database_path.exists()
