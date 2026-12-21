from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from task_center.services import results

NOW = datetime(2026, 11, 22, 12, 0, tzinfo=ZoneInfo("Asia/Shanghai"))


def make_week(config, week: str) -> Path:
    path = config.project_root / "var" / "radar" / "output" / week
    path.mkdir(parents=True)
    return path


def test_current_week() -> None:
    class FakeConfig:
        timezone = "Asia/Shanghai"

    assert results.current_week(FakeConfig(), now=NOW) == "2026-W47"  # type: ignore[arg-type]


def test_latest_folder_cards(config) -> None:
    folder = make_week(config, "2026-W47") / "radar-2026-W47"
    folder.mkdir()
    (folder / "AI Agent.md").write_text(
        "# AI Agent · 2026-W47\n\n"
        "> 周报周期：2026-11-16 — 2026-11-23\n"
        "> 生成：2026-11-21\n\n正文\n",
        encoding="utf-8",
    )
    data = results.latest_result(config, now=NOW)
    assert data["current_week"] == "2026-W47"
    result = data["result"]
    assert result is not None
    assert result["week"] == "2026-W47"
    assert result["is_current"] is True
    assert result["kind"] == "folder"
    file = result["files"][0]
    assert file["title"] == "AI Agent · 2026-W47"
    assert "周报周期" in file["meta"]
    assert file["path"].endswith("AI Agent.md")


def test_latest_falls_back_to_older_week(config) -> None:
    current = make_week(config, "2026-W47") / "radar-2026-W47"
    current.mkdir()
    older = make_week(config, "2026-W46") / "radar-2026-W46"
    older.mkdir()
    (older / "财经.md").write_text("# 财经\n\n> 数据周期：2026年10月\n", encoding="utf-8")
    data = results.latest_result(config, now=NOW)
    assert data["result"]["week"] == "2026-W46"
    assert data["result"]["is_current"] is False
    assert data["result"]["files"][0]["title"] == "财经"


def test_latest_summary_fallback(config) -> None:
    week = make_week(config, "2026-W45")
    (week / "radar-2026-W45.md").write_text("# 雷达周报 · 2026-W45\n\n> 周期\n", encoding="utf-8")
    data = results.latest_result(config, now=NOW)
    assert data["result"]["week"] == "2026-W45"
    assert data["result"]["kind"] == "summary"
    assert data["result"]["folder"] is None
    assert len(data["result"]["files"]) == 1


def test_future_weeks_are_ignored(config) -> None:
    future = make_week(config, "2026-W48") / "radar-2026-W48"
    future.mkdir()
    (future / "AI.md").write_text("# AI\n", encoding="utf-8")
    data = results.latest_result(config, now=NOW)
    assert data["result"] is None


def test_no_output_returns_empty(config) -> None:
    data = results.latest_result(config, now=NOW)
    assert data["current_week"] == "2026-W47"
    assert data["result"] is None
