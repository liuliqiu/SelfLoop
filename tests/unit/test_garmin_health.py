from __future__ import annotations

import json
import shutil
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from scripts.health import fetch_garmin, garmin_client
from scripts.health.garmin_client import (
    BODY_BATTERY_WINDOW_DAYS,
    SOCIAL_PROFILE_PATH,
    FixtureSource,
    GarminHealthClient,
    TokenError,
    body_battery_params,
    body_battery_windows,
    category_has_data,
    hrv_path,
    load_token,
    missing_fields,
    normalize_body_battery,
    normalize_hrv,
    normalize_sleep,
    normalize_training_status,
    save_token,
    select_training_entry,
    sleep_params,
    sleep_path,
    training_status_path,
)

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "garmin_health"


def _load(*parts: str) -> Any:
    return json.loads((FIXTURE_DIR.joinpath(*parts)).read_text(encoding="utf-8"))


def test_endpoint_urls_and_params() -> None:
    day = date(2026, 12, 7)
    assert sleep_path("a b@c", day) == ("/wellness-service/wellness/dailySleepData/a%20b%40c")
    assert sleep_params(day) == {"date": "2026-12-07", "nonSleepBufferMinutes": 60}
    assert body_battery_params(day, date(2026, 12, 8)) == {
        "startDate": "2026-12-07",
        "endDate": "2026-12-08",
    }
    assert training_status_path(day) == (
        "/metrics-service/metrics/trainingstatus/aggregated/2026-12-07"
    )
    assert hrv_path(day) == "/hrv-service/hrv/2026-12-07"


def test_body_battery_windows_are_capped_at_seven_days() -> None:
    windows = body_battery_windows(date(2026, 11, 2), date(2026, 12, 6))
    assert BODY_BATTERY_WINDOW_DAYS == 7
    assert windows == [
        (date(2026, 11, 2), date(2026, 11, 8)),
        (date(2026, 11, 9), date(2026, 11, 15)),
        (date(2026, 11, 16), date(2026, 11, 22)),
        (date(2026, 11, 23), date(2026, 11, 29)),
        (date(2026, 11, 30), date(2026, 12, 6)),
    ]
    assert all(
        (window_end - window_start).days < BODY_BATTERY_WINDOW_DAYS
        for window_start, window_end in windows
    )


def test_body_battery_windows_handle_partial_last_window() -> None:
    assert body_battery_windows(date(2026, 11, 2), date(2026, 11, 10)) == [
        (date(2026, 11, 2), date(2026, 11, 8)),
        (date(2026, 11, 9), date(2026, 11, 10)),
    ]
    assert body_battery_windows(date(2026, 11, 2), date(2026, 11, 1)) == []
    with pytest.raises(ValueError):
        body_battery_windows(date(2026, 11, 2), date(2026, 11, 8), window_days=0)


def test_normalize_sleep_with_score() -> None:
    payload = {
        "dailySleepDTO": {
            "sleepTimeSeconds": 27120,
            "deepSleepSeconds": 4440,
            "lightSleepSeconds": 14760,
            "remSleepSeconds": 6180,
            "awakeSleepSeconds": 1740,
            "sleepStartTimestampGMT": 1796570280000,
            "sleepEndTimestampGMT": 1796599200000,
            "sleepStartTimestampLocal": 1796599080000,
            "sleepEndTimestampLocal": 1796628000000,
            "sleepScores": {"overall": {"value": 82}},
        }
    }
    result = normalize_sleep(payload)
    assert result == {
        "total_minutes": 452,
        "score": 82,
        "deep_minutes": 74,
        "light_minutes": 246,
        "rem_minutes": 103,
        "awake_minutes": 29,
        "start": "2026-12-06T23:18:00",
        "end": "2026-12-07T07:20:00",
        "start_utc": "2026-12-06T15:18:00Z",
        "end_utc": "2026-12-06T23:20:00Z",
    }


def test_normalize_sleep_real_fixture_has_null_score() -> None:
    result = normalize_sleep(_load("sleep", "2026-12-07.json"))
    assert result["total_minutes"] == 482
    assert result["score"] is None
    assert result["deep_minutes"] == 60
    assert result["light_minutes"] == 300
    assert result["rem_minutes"] == 90
    assert result["awake_minutes"] == 32
    assert missing_fields("sleep", result) == ["sleep_score"]
    assert category_has_data("sleep", result)


def test_normalize_sleep_missing_fields_stay_null() -> None:
    result = normalize_sleep(_load("sleep", "2026-12-08.json"))
    assert result["total_minutes"] == 400
    assert result["light_minutes"] == 240
    assert result["awake_minutes"] == 20
    assert result["score"] is None
    assert result["deep_minutes"] is None
    assert result["rem_minutes"] is None
    assert result["start"] is None
    assert result["end"] is None
    assert result["start_utc"] == "2026-12-07T15:05:00Z"
    assert result["end_utc"] == "2026-12-07T23:00:00Z"


def test_normalize_sleep_handles_bad_payload() -> None:
    result = normalize_sleep(None)
    assert all(value is None for value in result.values())
    assert not category_has_data("sleep", result)


def test_sleep_deep_zero_is_zero_not_missing() -> None:
    zero = normalize_sleep({"dailySleepDTO": {"deepSleepSeconds": 0}})
    missing = normalize_sleep({"dailySleepDTO": {}})
    explicit_null = normalize_sleep({"dailySleepDTO": {"deepSleepSeconds": None}})
    assert zero["deep_minutes"] == 0
    assert missing["deep_minutes"] is None
    assert explicit_null["deep_minutes"] is None


def test_normalize_body_battery_from_values_array() -> None:
    payload = _load("body_battery.json")
    first = normalize_body_battery(payload, date(2026, 12, 7))
    second = normalize_body_battery(payload, date(2026, 12, 8))
    third = normalize_body_battery(payload, date(2026, 12, 9))
    assert first == {"max": 55, "min": 10, "charged": 60, "drained": 48}
    assert second == {"max": 88, "min": 14, "charged": 70, "drained": 75}
    assert third == {"max": None, "min": None, "charged": None, "drained": None}
    assert not category_has_data("body_battery", third)


def test_normalize_body_battery_accepts_direct_high_low_fields() -> None:
    payload = [
        {
            "date": "2026-12-07",
            "charged": 1,
            "drained": 2,
            "bodyBatteryHighestValue": 75,
            "bodyBatteryLowestValue": 22,
            "bodyBatteryValuesArray": [],
        }
    ]
    result = normalize_body_battery(payload, date(2026, 12, 7))
    assert result == {"max": 75, "min": 22, "charged": 1, "drained": 2}


def test_normalize_body_battery_accepts_reading_dicts() -> None:
    payload = [
        {
            "date": "2026-12-07",
            "bodyBatteryValuesArray": [
                {"bodyBatteryLevel": 12},
                {"bodyBatteryLevel": 55},
            ],
        }
    ]
    result = normalize_body_battery(payload, date(2026, 12, 7))
    assert result["max"] == 55
    assert result["min"] == 12
    assert result["charged"] is None
    assert result["drained"] is None


def test_select_training_entry_prefers_primary_device() -> None:
    entry = select_training_entry(_load("training_status", "2026-12-07.json"))
    assert entry["deviceId"] == 1001
    assert entry["weeklyTrainingLoad"] == 500


def test_select_training_entry_uses_largest_device_id_without_primary() -> None:
    entry = select_training_entry(_load("training_status", "2026-12-08.json"))
    assert entry["deviceId"] == 1002
    assert entry["weeklyTrainingLoad"] == 520


def test_select_training_entry_parses_string_device_keys() -> None:
    payload = {
        "latestTrainingStatusData": {
            "1001": {"weeklyTrainingLoad": 100},
            "1002": {"weeklyTrainingLoad": 200},
        }
    }
    entry = select_training_entry(payload)
    assert entry["deviceId"] == "1002"
    assert entry["weeklyTrainingLoad"] == 200


def test_normalize_training_status_real_structure() -> None:
    result = normalize_training_status(_load("training_status", "2026-12-07.json"))
    assert result == {
        "weekly_load": 500,
        "load_tunnel_min": 280,
        "load_tunnel_max": 640,
        "load_level_trend": 3,
        "fitness_trend": 1,
        "training_status_code": 2,
        "feedback_phrase": None,
        "load_band": "in_range",
        "vo2_max": 45.5,
        "fitness_age": 30,
    }


def test_normalize_training_status_largest_device_and_feedback() -> None:
    result = normalize_training_status(_load("training_status", "2026-12-08.json"))
    assert result["weekly_load"] == 520
    assert result["load_tunnel_min"] == 290
    assert result["load_tunnel_max"] == 640
    assert result["training_status_code"] == 2
    assert result["feedback_phrase"] is None
    assert result["load_band"] == "in_range"
    assert result["vo2_max"] == 46.0
    assert result["fitness_age"] == 29


def test_normalize_training_status_preserves_feedback_phrase() -> None:
    payload = {
        "latestTrainingStatusData": {
            "1": {
                "trainingStatus": 3,
                "trainingStatusFeedbackPhrase": "MAINTAINING_1",
                "weeklyTrainingLoad": 100,
                "loadTunnelMin": 50,
                "loadTunnelMax": 90,
            }
        }
    }
    result = normalize_training_status(payload)
    assert result["training_status_code"] == 3
    assert result["feedback_phrase"] == "MAINTAINING_1"
    assert result["load_band"] == "above"


def test_normalize_training_status_load_bands() -> None:
    def payload(load: int, low: int, high: int) -> dict[str, Any]:
        return {
            "latestTrainingStatusData": {
                "1": {
                    "weeklyTrainingLoad": load,
                    "loadTunnelMin": low,
                    "loadTunnelMax": high,
                }
            }
        }

    assert normalize_training_status(payload(10, 20, 30))["load_band"] == "below"
    assert normalize_training_status(payload(25, 20, 30))["load_band"] == "in_range"
    assert normalize_training_status(payload(40, 20, 30))["load_band"] == "above"
    assert normalize_training_status(payload(40, 20, 30))["load_tunnel_max"] == 30


def test_normalize_training_status_empty_payload() -> None:
    result = normalize_training_status({})
    assert all(value is None for value in result.values())
    assert not category_has_data("training_status", result)


def test_normalize_hrv_nested_and_feedback_fallback() -> None:
    first = normalize_hrv(
        {
            "hrvData": {
                "hrvSummary": {
                    "lastNightAvg": 43,
                    "weeklyAvg": 45,
                    "status": "BALANCED",
                    "feedbackPhrase": "HRV_BALANCED_1",
                }
            }
        }
    )
    second = normalize_hrv(
        {
            "hrvData": {
                "lastNightAvg": None,
                "weeklyAvg": 44,
                "status": None,
                "feedbackPhrase": "HRV_UNBALANCED_2",
            }
        }
    )
    assert first == {"night_avg": 43, "weekly_avg": 45, "status": "BALANCED"}
    assert second == {"night_avg": None, "weekly_avg": 44, "status": "HRV Unbalanced"}


def test_normalize_hrv_null_response_is_empty() -> None:
    result = normalize_hrv(_load("hrv", "2026-12-07.json"))
    assert result == {"night_avg": None, "weekly_avg": None, "status": None}
    assert not category_has_data("hrv", result)


def test_fixture_source_reads_profile_and_range(tmp_path: Path) -> None:
    source = FixtureSource(FIXTURE_DIR)
    assert source.display_name == "fixture-user"
    assert source.mode == "fixture"
    assert len(source.body_battery(date(2026, 12, 7), date(2026, 12, 8))) == 2


def test_fixture_source_filters_combined_body_battery_by_window() -> None:
    source = FixtureSource(FIXTURE_DIR)
    entries = source.body_battery(date(2026, 12, 8), date(2026, 12, 8))
    assert [entry["date"] for entry in entries] == ["2026-12-08"]


def test_fixture_source_supports_per_day_body_battery(tmp_path: Path) -> None:
    fixture = tmp_path / "fixture"
    (fixture / "body_battery").mkdir(parents=True)
    (fixture / "body_battery" / "2026-12-07.json").write_text(
        '[{"date": "2026-12-07", "charged": 1, "drained": 2}]',
        encoding="utf-8",
    )
    source = FixtureSource(fixture)
    result = source.body_battery(date(2026, 12, 6), date(2026, 12, 8))
    assert result == [{"date": "2026-12-07", "charged": 1, "drained": 2}]


def test_run_fetch_chunks_body_battery_and_isolates_chunk_failure(tmp_path: Path) -> None:
    class ChunkedSource:
        mode = "live"

        def sleep(self, day: date) -> Any:
            return None

        def body_battery(self, start: date, end: date) -> Any:
            if start == date(2026, 11, 9):
                raise RuntimeError("HTTP 400")
            return [
                {
                    "date": day.isoformat(),
                    "charged": 10,
                    "drained": 5,
                    "bodyBatteryValuesArray": [[0, 50]],
                }
                for day in fetch_garmin._days(start, end)
            ]

        def training_status(self, day: date) -> Any:
            return None

        def hrv(self, day: date) -> Any:
            return None

    out = tmp_path / "health"
    index = fetch_garmin.run_fetch(
        ChunkedSource(),
        date(2026, 11, 2),
        date(2026, 11, 16),
        out,
        save_raw=True,
    )
    days = {entry["date"]: entry for entry in index["days"]}
    assert days["2026-11-02"]["failed"] == {}
    assert days["2026-11-09"]["failed"] == {"body_battery": "HTTP 400"}
    assert days["2026-11-15"]["failed"] == {"body_battery": "HTTP 400"}
    assert days["2026-11-16"]["failed"] == {}

    first = json.loads((out / "daily" / "2026-11-02.json").read_text(encoding="utf-8"))
    failed = json.loads((out / "daily" / "2026-11-09.json").read_text(encoding="utf-8"))
    last = json.loads((out / "daily" / "2026-11-16.json").read_text(encoding="utf-8"))
    assert first["body_battery"] == {"max": 50, "min": 50, "charged": 10, "drained": 5}
    assert failed["body_battery"] is None
    assert failed["errors"]["body_battery"] == "HTTP 400"
    assert last["body_battery"]["max"] == 50

    raw_body = out / "raw" / "body_battery"
    assert (raw_body / "2026-11-02_2026-11-08.json").exists()
    assert not (raw_body / "2026-11-09_2026-11-15.json").exists()
    assert (raw_body / "2026-11-16_2026-11-16.json").exists()
    assert index["totals"]["categories_failed"] == 7


def test_run_fetch_writes_daily_weekly_and_index(tmp_path: Path) -> None:
    out = tmp_path / "health"
    index = fetch_garmin.run_fetch(
        FixtureSource(FIXTURE_DIR),
        date(2026, 12, 7),
        date(2026, 12, 8),
        out,
    )

    assert index["mode"] == "fixture"
    assert index["dates"] == ["2026-12-07", "2026-12-08"]
    assert index["weekly"] == ["weekly/2026-W50.json"]
    assert index["totals"] == {
        "days": 2,
        "categories_ok": 6,
        "categories_failed": 0,
    }
    assert all(day["ok"] for day in index["days"])
    assert index["days"][0]["missing"] == ["sleep_score", "hrv"]
    assert index["days"][1]["missing"] == ["sleep_score", "hrv"]

    first = json.loads((out / "daily" / "2026-12-07.json").read_text(encoding="utf-8"))
    assert first["sleep"]["score"] is None
    assert first["body_battery"]["max"] == 55
    assert first["training_status"]["weekly_load"] == 500
    assert first["training_status"]["training_status_code"] == 2
    assert first["training_status"]["load_band"] == "in_range"
    assert first["hrv"] is None
    assert first["missing"] == ["sleep_score", "hrv"]
    assert first["errors"] == {}

    second = json.loads((out / "daily" / "2026-12-08.json").read_text(encoding="utf-8"))
    assert second["sleep"]["score"] is None
    assert second["training_status"]["weekly_load"] == 520
    assert second["training_status"]["vo2_max"] == 46.0
    assert second["training_status"]["fitness_age"] == 29
    assert second["hrv"] is None

    weekly = json.loads((out / "weekly" / "2026-W50.json").read_text(encoding="utf-8"))
    assert weekly["week"] == "2026-W50"
    assert weekly["from"] == "2026-12-07"
    assert weekly["to"] == "2026-12-08"
    assert weekly["covered_days"] == 2
    assert weekly["days_with_data"] == 2
    assert weekly["missing"] == ["sleep_score", "hrv"]
    assert weekly["sleep"] == {
        "avg_total_minutes": 441.0,
        "total_minutes": 882,
        "avg_start": "23:18:00",
        "avg_end": "07:20:00",
        "avg_deep_minutes": 60.0,
        "avg_light_minutes": 270.0,
        "avg_rem_minutes": 90.0,
        "avg_score": None,
    }
    assert weekly["body_battery"] == {
        "avg_max": 71.5,
        "avg_min": 12.0,
        "week_min": 10,
        "charged_total": 130,
        "drained_total": 123,
    }
    assert weekly["training_status"] == {
        "weekly_load_total": 1020,
        "weekly_load_avg": 510.0,
        "load_tunnel_min": 290,
        "load_tunnel_max": 640,
        "vo2_max_latest": 46.0,
        "fitness_age_latest": 29,
    }
    assert weekly["hrv"] == {"avg_night": None}

    persisted = json.loads((out / "index.json").read_text(encoding="utf-8"))
    assert persisted == index
    assert not (out / "raw").exists()


def test_run_fetch_saves_raw_responses(tmp_path: Path) -> None:
    out = tmp_path / "health"
    fetch_garmin.run_fetch(
        FixtureSource(FIXTURE_DIR),
        date(2026, 12, 7),
        date(2026, 12, 7),
        out,
        save_raw=True,
    )
    assert (out / "raw" / "body_battery" / "2026-12-07_2026-12-07.json").exists()
    assert (out / "raw" / "2026-12-07" / "sleep.json").exists()
    assert (out / "raw" / "2026-12-07" / "training_status.json").exists()
    assert (out / "raw" / "2026-12-07" / "hrv.json").exists()


def test_one_missing_fixture_category_does_not_stop_others(tmp_path: Path) -> None:
    fixture = tmp_path / "fixture"
    shutil.copytree(FIXTURE_DIR, fixture)
    (fixture / "training_status" / "2026-12-08.json").unlink()

    out = tmp_path / "health"
    index = fetch_garmin.run_fetch(
        FixtureSource(fixture),
        date(2026, 12, 7),
        date(2026, 12, 8),
        out,
    )

    second = index["days"][1]
    assert second["ok"] is False
    assert second["fetched"] == ["sleep", "body_battery"]
    assert second["missing"] == ["sleep_score", "hrv"]
    assert second["reason"] == "部分类别失败"
    assert second["failed"]["training_status"].startswith("fixture file not found")
    daily = json.loads((out / "daily" / "2026-12-08.json").read_text(encoding="utf-8"))
    assert daily["training_status"] is None
    assert daily["sleep"]["total_minutes"] == 400
    assert daily["hrv"] is None
    assert index["totals"]["categories_failed"] == 1


def test_all_empty_day_is_not_ok(tmp_path: Path) -> None:
    class EmptySource:
        mode = "live"

        def sleep(self, day: date) -> Any:
            return None

        def body_battery(self, start: date, end: date) -> Any:
            return []

        def training_status(self, day: date) -> Any:
            return None

        def hrv(self, day: date) -> Any:
            return None

    out = tmp_path / "health"
    index = fetch_garmin.run_fetch(EmptySource(), date(2026, 12, 7), date(2026, 12, 7), out)
    day = index["days"][0]
    assert day["ok"] is False
    assert day["fetched"] == []
    assert day["missing"] == ["sleep", "body_battery", "training_status", "hrv"]
    assert day["reason"] == "接口有响应但数值为空"
    assert index["totals"]["categories_ok"] == 0
    daily = json.loads((out / "daily" / "2026-12-07.json").read_text(encoding="utf-8"))
    assert daily["sleep"] is None
    assert daily["body_battery"] is None
    assert daily["training_status"] is None
    assert daily["hrv"] is None


def test_live_source_failure_is_isolated(tmp_path: Path) -> None:
    class FakeSource:
        mode = "live"

        def sleep(self, day: date) -> Any:
            raise RuntimeError("token expired")

        def body_battery(self, start: date, end: date) -> Any:
            return _load("body_battery.json")

        def training_status(self, day: date) -> Any:
            return _load("training_status", f"{day.isoformat()}.json")

        def hrv(self, day: date) -> Any:
            return _load("hrv", f"{day.isoformat()}.json")

    index = fetch_garmin.run_fetch(
        FakeSource(), date(2026, 12, 7), date(2026, 12, 7), tmp_path / "health"
    )
    day = index["days"][0]
    assert day["failed"] == {"sleep": "token expired"}
    assert day["fetched"] == ["body_battery", "training_status"]
    assert day["missing"] == ["hrv"]
    assert day["reason"] == "部分类别失败"


def test_display_name_failure_only_affects_sleep(tmp_path: Path) -> None:
    class FakeGarthClient:
        def connectapi(self, path: str, **kwargs: Any) -> Any:
            if path == SOCIAL_PROFILE_PATH:
                raise RuntimeError("profile endpoint down")
            if path.startswith("/hrv-service/"):
                return _load("hrv", "2026-12-07.json")
            if path.startswith("/metrics-service/"):
                return _load("training_status", "2026-12-07.json")
            if path.startswith("/wellness-service/wellness/bodyBattery/"):
                return _load("body_battery.json")
            raise AssertionError(f"unexpected path: {path}")

    source = GarminHealthClient(client=FakeGarthClient())
    index = fetch_garmin.run_fetch(
        source, date(2026, 12, 7), date(2026, 12, 7), tmp_path / "health"
    )
    day = index["days"][0]
    assert day["fetched"] == ["body_battery", "training_status"]
    assert day["missing"] == ["hrv"]
    assert "displayName" in day["failed"]["sleep"]
    daily = json.loads(
        (tmp_path / "health" / "daily" / "2026-12-07.json").read_text(encoding="utf-8")
    )
    assert daily["sleep"] is None
    assert daily["body_battery"]["charged"] == 60
    assert daily["training_status"]["weekly_load"] == 500


def test_run_fetch_rejects_reversed_range(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        fetch_garmin.run_fetch(
            FixtureSource(FIXTURE_DIR),
            date(2026, 12, 8),
            date(2026, 12, 7),
            tmp_path,
        )


def test_resolve_range_defaults_to_last_seven_days() -> None:
    start, end = fetch_garmin._resolve_range(None, None)
    assert (end - start).days == 6


def test_resolve_range_rejects_invalid_and_reversed() -> None:
    with pytest.raises(ValueError):
        fetch_garmin._resolve_range("2026-13-01", None)
    with pytest.raises(ValueError):
        fetch_garmin._resolve_range("2026-12-08", "2026-12-07")


def test_resolve_week_converts_to_monday_and_sunday() -> None:
    start, end = fetch_garmin._resolve_week("2026-W50")
    assert start == date(2026, 12, 7)
    assert end == date(2026, 12, 13)


def test_resolve_week_rejects_invalid_values() -> None:
    with pytest.raises(ValueError):
        fetch_garmin._resolve_week("2026-W99")
    with pytest.raises(ValueError):
        fetch_garmin._resolve_week("2026-50")
    with pytest.raises(ValueError):
        fetch_garmin._resolve_week("week50")


def test_cli_fixture_mode_needs_no_token_or_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fail_create(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("fixture mode must not create a garth client")

    monkeypatch.setattr(garmin_client, "create_garth_client", fail_create)
    monkeypatch.delenv(garmin_client.TOKEN_ENV, raising=False)

    code = fetch_garmin.main(
        [
            "--fixture",
            str(FIXTURE_DIR),
            "--from",
            "2026-12-07",
            "--to",
            "2026-12-08",
            "--out",
            str(tmp_path / "health"),
        ]
    )
    assert code == 0
    assert (tmp_path / "health" / "index.json").exists()
    output = capsys.readouterr()
    assert "Garmin 健康数据" in output.out
    assert "成功 6 项" in output.out
    assert "周聚合" in output.out


def test_cli_week_runs_only_that_iso_week(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeSource:
        mode = "fixture"

        def sleep(self, day: date) -> Any:
            return _load("sleep", "2026-12-07.json")

        def body_battery(self, start: date, end: date) -> Any:
            return _load("body_battery.json")

        def training_status(self, day: date) -> Any:
            return _load("training_status", "2026-12-07.json")

        def hrv(self, day: date) -> Any:
            return None

    fixture = tmp_path / "fixture"
    fixture.mkdir()
    monkeypatch.setattr(fetch_garmin, "FixtureSource", lambda root: FakeSource())

    out = tmp_path / "health"
    code = fetch_garmin.main(
        [
            "--fixture",
            str(fixture),
            "--week",
            "2026-W50",
            "--out",
            str(out),
        ]
    )
    assert code == 0
    assert (out / "daily" / "2026-12-07.json").exists()
    assert (out / "daily" / "2026-12-13.json").exists()
    assert not (out / "daily" / "2026-12-14.json").exists()
    weekly = json.loads((out / "weekly" / "2026-W50.json").read_text(encoding="utf-8"))
    assert weekly["from"] == "2026-12-07"
    assert weekly["to"] == "2026-12-13"
    assert weekly["covered_days"] == 7


def test_cli_rejects_week_with_from_or_to() -> None:
    with pytest.raises(SystemExit) as exc:
        fetch_garmin.main(["--week", "2026-W50", "--from", "2026-12-07"])
    assert exc.value.code == 2


def test_cli_rejects_login_with_fixture() -> None:
    with pytest.raises(SystemExit) as exc:
        fetch_garmin.main(["--login", "--fixture", str(FIXTURE_DIR)])
    assert exc.value.code == 2


def test_cli_returns_nonzero_when_nothing_fetched(tmp_path: Path) -> None:
    empty = tmp_path / "empty-fixture"
    empty.mkdir()
    code = fetch_garmin.main(
        [
            "--fixture",
            str(empty),
            "--from",
            "2026-12-07",
            "--to",
            "2026-12-08",
            "--out",
            str(tmp_path / "health"),
        ]
    )
    assert code == 1


def test_load_token_prefers_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    token_file = tmp_path / "token"
    token_file.write_text("file-token\n", encoding="utf-8")
    monkeypatch.setattr(garmin_client, "default_token_path", lambda: token_file)
    monkeypatch.setenv(garmin_client.TOKEN_ENV, "env-token")
    assert load_token() == "env-token"


def test_load_token_reads_file_and_reports_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    token_file = tmp_path / "token"
    token_file.write_text("file-token\n", encoding="utf-8")
    monkeypatch.setattr(garmin_client, "default_token_path", lambda: token_file)
    monkeypatch.delenv(garmin_client.TOKEN_ENV, raising=False)
    assert load_token() == "file-token"

    missing = tmp_path / "missing"
    monkeypatch.setattr(garmin_client, "default_token_path", lambda: missing)
    with pytest.raises(TokenError):
        load_token()


def test_save_token_is_owner_only(tmp_path: Path) -> None:
    target = tmp_path / "config" / "garmin" / "token"
    saved = save_token("secret-token", target)
    assert saved == target
    assert target.read_text(encoding="utf-8") == "secret-token\n"
    assert target.stat().st_mode & 0o777 == 0o600


def test_from_token_rejects_invalid_token() -> None:
    with pytest.raises(TokenError):
        GarminHealthClient.from_token("not-base64")


def test_format_error_removes_urls() -> None:
    message = garmin_client.format_error(
        RuntimeError("request failed: https://connectapi.garmin.com/x?displayName=bob")
    )
    assert "bob" not in message
    assert "<url>" in message


def test_client_repr_does_not_expose_token() -> None:
    client = GarminHealthClient(client=object(), token="secret-token")
    assert "secret-token" not in repr(client)
