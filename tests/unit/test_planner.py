from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio

from task_center.errors import NotFoundError, ValidationError
from task_center.services import planner
from task_center.storage.db import Database


@pytest_asyncio.fixture
async def database(config):
    db = await Database.open(config)
    try:
        yield db
    finally:
        await db.close()


def _now() -> datetime:
    return datetime(2026, 12, 4, 12, 0, tzinfo=ZoneInfo("Asia/Shanghai"))


async def test_tag_validation_and_labels() -> None:
    assert planner.validate_tag("work") == "work"
    assert planner.validate_tag("工作") == "work"
    assert planner.validate_tag("life/运动") == "life/运动"
    assert planner.validate_tag("生活/开发") == "life/开发"
    assert planner.validate_tag("工作 / 项目A") == "work/项目A"
    assert planner.tag_label("work/项目A") == "工作/项目A"
    assert planner.tag_label("life") == "生活"
    assert planner.tag_parts("life/运动") == ("life", "运动")
    for bad in ("other", "其他/项目", "work/", "work/a/b", "work/\x01"):
        with pytest.raises(ValidationError):
            planner.validate_tag(bad)


async def test_create_entry_and_week_view(database, config) -> None:
    await planner.create_entry(
        database,
        entry_date="2026-11-30",
        tag="work/项目A",
        start_time="09:00",
        end_time="10:00",
        content="完成 **接口**",
    )
    await planner.create_entry(
        database,
        entry_date="2026-12-01",
        tag="life/运动",
        start_time=None,
        end_time=None,
        content="跑步",
    )
    data = await planner.week_view(database, config, start=date(2026, 11, 30), now=_now())
    assert data["week_label"] == "2026-W49"
    assert data["entry_count"] == 2
    assert len(data["days"]) == 7
    assert data["days"][0]["date"] == "2026-11-30"
    assert data["days"][1]["date"] == "2026-12-01"
    assert data["days"][1]["entries"][0]["tag_display"] == "生活/运动"
    assert data["current_week"] == "2026-W49"
    assert "<strong>接口</strong>" in data["days"][0]["entries"][0]["content_html"]
    assert data["is_current"] is True

    work = await planner.week_view(
        database, config, start=date(2026, 11, 30), tag="work", now=_now()
    )
    assert work["entry_count"] == 1
    exact = await planner.week_view(
        database, config, start=date(2026, 11, 30), tag="work/项目A", now=_now()
    )
    assert exact["entry_count"] == 1
    none = await planner.week_view(
        database, config, start=date(2026, 11, 30), tag="work/不存在", now=_now()
    )
    assert none["entry_count"] == 0


async def test_week_view_tag_chips(database, config) -> None:
    await planner.create_entry(
        database,
        entry_date="2026-11-30",
        tag="work/项目A",
        start_time=None,
        end_time=None,
        content="a",
    )
    await planner.create_entry(
        database,
        entry_date="2026-12-01",
        tag="work/项目A",
        start_time=None,
        end_time=None,
        content="b",
    )
    await planner.create_entry(
        database,
        entry_date="2026-12-02",
        tag="life/运动",
        start_time=None,
        end_time=None,
        content="c",
    )
    data = await planner.week_view(database, config, start=date(2026, 11, 30), now=_now())
    chips = {chip["value"]: chip for chip in data["tag_chips"]}
    assert chips["work"]["count"] == 2
    assert chips["work/项目A"]["count"] == 2
    assert chips["life"]["count"] == 1
    assert chips["life/运动"]["count"] == 1
    assert chips["work"]["active"] is False
    assert chips["work"]["href"].endswith("&tag=work")

    filtered = await planner.week_view(
        database, config, start=date(2026, 11, 30), tag="work/项目A", now=_now()
    )
    chips = {chip["value"]: chip for chip in filtered["tag_chips"]}
    assert filtered["entry_count"] == 2
    assert filtered["tag_label"] == "工作/项目A"
    assert chips["work/项目A"]["active"] is True
    assert chips["work/项目A"]["href"] == "/planner?week=2026-W49"

    missing = await planner.week_view(
        database, config, start=date(2026, 11, 30), tag="life/不存在", now=_now()
    )
    assert missing["entry_count"] == 0
    missing_chip = next(chip for chip in missing["tag_chips"] if chip["value"] == "life/不存在")
    assert missing_chip["count"] == 0
    assert missing_chip["active"] is True


async def test_entry_validation(database) -> None:
    with pytest.raises(ValidationError):
        await planner.create_entry(
            database,
            entry_date="2026-12-04",
            tag="bad",
            start_time=None,
            end_time=None,
            content="x",
        )
    with pytest.raises(ValidationError):
        await planner.create_entry(
            database,
            entry_date="2026-12-04",
            tag="work",
            start_time="09:00",
            end_time=None,
            content="x",
        )
    with pytest.raises(ValidationError):
        await planner.create_entry(
            database,
            entry_date="2026-12-04",
            tag="work",
            start_time="10:00",
            end_time="09:00",
            content="x",
        )
    with pytest.raises(ValidationError):
        await planner.create_entry(
            database,
            entry_date="2026-12-04",
            tag="work",
            start_time=None,
            end_time=None,
            content="   ",
        )


async def test_update_and_delete_entry(database, config) -> None:
    entry = await planner.create_entry(
        database,
        entry_date="2026-12-04",
        tag="work",
        start_time=None,
        end_time=None,
        content="旧内容",
    )
    updated = await planner.update_entry(
        database,
        entry["id"],
        entry_date="2026-12-05",
        tag="life",
        start_time="08:00",
        end_time="09:00",
        content="新内容",
    )
    assert updated["entry_date"] == "2026-12-05"
    assert updated["tag"] == "life"
    assert updated["time_label"] == "08:00–09:00"
    deleted_date = await planner.delete_entry(database, entry["id"])
    assert deleted_date == "2026-12-05"
    with pytest.raises(NotFoundError):
        await planner.get_entry(database, entry["id"])


async def test_time_range_allows_midnight_end(database) -> None:
    entry = await planner.create_entry(
        database,
        entry_date="2026-12-04",
        tag="work",
        start_time="23:30",
        end_time="24:00",
        content="深夜",
    )
    assert entry["time_label"] == "23:30–24:00"
    with pytest.raises(ValidationError):
        await planner.create_entry(
            database,
            entry_date="2026-12-04",
            tag="work",
            start_time="24:00",
            end_time="24:00",
            content="非法开始",
        )
    with pytest.raises(ValidationError):
        await planner.create_entry(
            database,
            entry_date="2026-12-04",
            tag="work",
            start_time="24:00",
            end_time="23:00",
            content="非法开始",
        )


async def test_move_entry_preserves_other_fields(database) -> None:
    entry = await planner.create_entry(
        database,
        entry_date="2026-12-04",
        tag="work/项目A",
        start_time="09:00",
        end_time="10:00",
        content="移动内容",
    )
    moved = await planner.move_entry(database, entry["id"], entry_date="2026-12-02")
    assert moved["entry_date"] == "2026-12-02"
    assert moved["tag"] == "work/项目A"
    assert moved["tag_display"] == "工作/项目A"
    assert moved["time_label"] == "09:00–10:00"
    assert moved["content"] == "移动内容"
    with pytest.raises(ValidationError):
        await planner.move_entry(database, entry["id"], entry_date="2026-12-99")
    with pytest.raises(NotFoundError):
        await planner.move_entry(database, "pe_missing", entry_date="2026-12-02")


async def test_tag_options(database) -> None:
    await planner.create_entry(
        database,
        entry_date="2026-12-01",
        tag="work/项目A",
        start_time=None,
        end_time=None,
        content="a",
    )
    await planner.create_entry(
        database,
        entry_date="2026-12-02",
        tag="work",
        start_time=None,
        end_time=None,
        content="b",
    )
    await planner.create_entry(
        database,
        entry_date="2026-12-03",
        tag="life/运动",
        start_time=None,
        end_time=None,
        content="c",
    )
    options = await planner.tag_options(database)
    work = next(item for item in options["tops"] if item["value"] == "work")
    assert work["count"] == 2
    assert work["subtags"][0]["value"] == "work/项目A"
    assert {item["value"] for item in options["subtags"]} == {"work/项目A", "life/运动"}


def test_demote_headings_skips_fences() -> None:
    text = "# One\n\n```\n# not a heading\n```\n\n## Two"
    result = planner.demote_headings(text, 2)
    assert "### One" in result
    assert "# not a heading" in result
    assert "#### Two" in result


def test_weekly_content_strips_only_garmin_run_marker_lines() -> None:
    from task_center.storage.models import PlannerEntry

    card = PlannerEntry(
        id="pe_run",
        owner_id="u_test",
        actor_id="u_test",
        entry_date="2026-12-10",
        tag="life/运动",
        start_time=None,
        end_time=None,
        content=(
            "540跑5公里\n\n"
            "<!-- garmin:run -->\n"
            "跑步 5.37 km · 配速 6'15\" · 心率 171\n"
            "触地平衡 50.5%（左 50.5 / 右 49.5）\n"
            "<!-- /garmin:run -->\n\n"
            "<!-- keep me -->\n"
            "主人自己的注释保留"
        ),
        created_at="x",
        updated_at="x",
    )
    original = card.content
    content = planner.build_weekly_content(
        "2026-W50 周总结", date(2026, 12, 7), date(2026, 12, 13), [card]
    )
    assert "<!-- garmin:run -->" not in content
    assert "<!-- /garmin:run -->" not in content
    assert "540跑5公里" in content
    assert "跑步 5.37 km · 配速 6'15\" · 心率 171" in content
    assert "触地平衡 50.5%（左 50.5 / 右 49.5）" in content
    assert "<!-- keep me -->" in content
    assert "主人自己的注释保留" in content
    assert card.content == original

    cleaned, removed = planner.strip_garmin_run_marker_lines(original)
    assert removed == 2
    assert "<!-- garmin:run -->" not in cleaned
    assert "<!-- keep me -->" in cleaned


def test_weekly_content_groups_by_tag_and_demotes() -> None:
    from task_center.storage.models import PlannerEntry

    entries = [
        PlannerEntry(
            id="pe_1",
            owner_id="u_test",
            actor_id="u_test",
            entry_date="2026-12-01",
            tag="work/项目A",
            start_time="09:00",
            end_time="10:00",
            content="# 标题\n\n完成",
            created_at="x",
            updated_at="x",
        ),
        PlannerEntry(
            id="pe_2",
            owner_id="u_test",
            actor_id="u_test",
            entry_date="2026-12-02",
            tag="life",
            start_time=None,
            end_time=None,
            content="跑步",
            created_at="x",
            updated_at="x",
        ),
    ]
    content = planner.build_weekly_content(
        "2026-W49 周总结", date(2026, 11, 30), date(2026, 12, 6), entries
    )
    assert content.startswith("# 2026-W49 周总结")
    assert "## 工作" in content
    assert "### 项目A" in content
    assert "## 生活" in content
    assert "##### 标题" in content
    assert "09:00–10:00" in content
