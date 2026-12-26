"""Issue #33: plugin-registered material sources, card association and summaries."""

from __future__ import annotations

import json

import pytest
import pytest_asyncio

from plugin_helpers import REPO_PLUGINS_DIR
from task_center.material_sources import (
    STAGE_EXTERNAL_INPUT,
    STAGE_SELF_OUTPUT,
    clear_material_sources,
    get_material_sources,
    register_material_source,
)
from task_center.plugin_runtime import PluginRuntime
from task_center.services import (
    access,
    captures,
    periods,
    planner,
    review_chat,
    review_materials,
    review_philosophy,
    review_process,
    reviews,
)
from task_center.services.review_material_providers import (
    CapturesMaterialProvider,
    CardsMaterialProvider,
    FilesMaterialProvider,
    GarminHealthMaterialProvider,
    LinksMaterialProvider,
    PeriodContextMaterialProvider,
    RunsMaterialProvider,
    SupplementsMaterialProvider,
    WeekMetricsMaterialProvider,
)
from task_center.storage.db import Database


@pytest_asyncio.fixture
async def database(config):
    db = await Database.open(config)
    try:
        yield db
    finally:
        await db.close()


@pytest.fixture(autouse=True)
def _register_builtin_material_sources():
    clear_material_sources()
    for provider in (
        CardsMaterialProvider(),
        CapturesMaterialProvider(),
        FilesMaterialProvider(),
        RunsMaterialProvider(),
        LinksMaterialProvider(),
        SupplementsMaterialProvider(),
        PeriodContextMaterialProvider(),
        GarminHealthMaterialProvider(),
        WeekMetricsMaterialProvider(),
    ):
        register_material_source(provider)
    yield
    clear_material_sources()


async def _admin(database):
    return await access.ensure_default_admin(database)


async def _period(db, admin, kind: str, key: str) -> dict:
    await periods.ensure_period(db, kind, key, actor=admin)
    row = await periods.get_period_by_key(db, kind, key, actor=admin)
    return periods.period_dict(row)  # type: ignore[arg-type]


def test_plugins_register_and_unregister_material_sources(config) -> None:
    clear_material_sources()
    runtime = PluginRuntime(config, plugins_dir=REPO_PLUGINS_DIR)
    runtime.load_all()
    try:
        ids = {provider.spec.id for provider in get_material_sources()}
        assert {
            "cards",
            "captures",
            "files",
            "runs",
            "links",
            "health",
            "context",
            "supplements",
            "metrics",
        } <= ids
        specs = {provider.spec.id: provider.spec for provider in get_material_sources()}
        assert specs["health"].description
        assert "health" in specs["health"].tags
        assert specs["health"].stage == STAGE_EXTERNAL_INPUT
        assert specs["cards"].stage == STAGE_SELF_OUTPUT
        assert specs["context"].stage == STAGE_SELF_OUTPUT
        # Source metadata mentions tags/stage in the contribution view.
        contributions = runtime.contributions()
        assert "cards" in contributions["material_sources"]
        assert "health" in contributions["material_sources"]
    finally:
        runtime.unload_all()
    assert get_material_sources() == []


async def test_week_materials_groups_cards_auto_association_and_manual_override(
    database,
) -> None:
    admin = await _admin(database)
    period = await _period(database, admin, "week", "2026-W51")
    card = await planner.create_entry(
        database,
        entry_date="2026-12-15",
        tag="work",
        start_time="09:00",
        end_time="10:00",
        content="完成接口",
        actor=admin,
    )
    await captures.create_capture(
        database,
        title="完成接口测试",
        body="补了接口测试",
        occurred_at="2026-12-15T11:00:00+08:00",
        actor=admin,
    )
    await captures.create_capture(
        database,
        title="周末买菜",
        body="生活记录",
        occurred_at="2026-12-16T11:00:00+08:00",
        actor=admin,
    )
    materials = await review_materials.collect_materials(
        database, owner_id=admin.id, period=period, config=None, actor=admin
    )
    # Provider descriptions + tags/stages are part of the material data.
    cards_cat = next(cat for cat in materials["categories"] if cat["key"] == "cards")
    assert cards_cat["description"]
    card_item = cards_cat["items"][0]
    assert card_item["stage"] == STAGE_SELF_OUTPUT
    assert card_item["stage_label"] == "我的输出"
    assert "work" in card_item["tags"]
    assert card_item["material_count"] == 1
    assert card_item["materials"][0]["title"] == "完成接口测试"
    assert card_item["materials"][0]["linked_by"] == "auto"
    # Unlinked material stays outside the card and is grouped by its tag/type.
    unlinked_titles = {item["title"] for item in materials["unlinked"]}
    assert "周末买菜" in unlinked_titles
    group_keys = {group["key"] for group in materials["groups"]}
    assert "work" in group_keys
    assert "capture" in group_keys or "other" in group_keys
    assert "周计划卡片" in materials["summary_text"]
    assert "未关联" in materials["summary_text"]

    # User can override association (link an unlinked item to a card).
    manual_id = next(
        item["source_id"] for item in materials["unlinked"] if item["title"] == "周末买菜"
    )
    started = await review_chat.start_or_resume(
        database, period["id"], gateway=None, config=None, actor=admin
    )
    assert started["started"] is True
    await review_chat.set_material_link(
        database,
        period["id"],
        material_source_id=manual_id,
        card_source_id=f"card_{card['id']}",
        actor=admin,
    )
    after = await review_materials.collect_materials(
        database,
        owner_id=admin.id,
        period=period,
        config=None,
        actor=admin,
        overrides={manual_id: f"card_{card['id']}"},
    )
    card_after = after["cards"][0]
    assert card_after["material_count"] == 2
    assert any(item["linked_by"] == "manual" for item in card_after["materials"])
    # Unlink again via override "" keeps the item unlinked.
    unlinked_after = await review_materials.collect_materials(
        database,
        owner_id=admin.id,
        period=period,
        config=None,
        actor=admin,
        overrides={manual_id: ""},
    )
    assert any(item["title"] == "周末买菜" for item in unlinked_after["unlinked"])


async def test_garmin_health_material_is_human_readable_external_input(database, config) -> None:
    config.health.weekly_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "week": "2026-W51",
        "sleep": {
            "avg_total_minutes": 420.0,
            "avg_deep_minutes": 60.0,
            "avg_rem_minutes": 90.0,
        },
        "body_battery": {"avg_max": 80.0, "avg_min": 20.0, "week_min": 10.0},
        "training_status": {
            "weekly_load_total": 500.0,
            "load_tunnel_min": 300.0,
            "load_tunnel_max": 700.0,
            "vo2_max_latest": 45.0,
            "fitness_age_latest": 30.0,
        },
        "hrv": {"avg": 52.0},
        "missing": ["sleep_score"],
        "runs": {
            "count": 2,
            "total_distance_km": 12.5,
            "avg_gct_balance_percent": 50.0,
            "avg_gct_balance_left_percent": 50.0,
            "avg_gct_balance_right_percent": 50.0,
            "avg_gct_time_ms": 250.0,
            "avg_vertical_oscillation_mm": 60.0,
            "avg_step_length_mm": 800.0,
            "avg_vertical_ratio_percent": 8.0,
        },
    }
    (config.health.weekly_dir / "2026-W51.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )
    admin = await _admin(database)
    period = await _period(database, admin, "week", "2026-W51")
    materials = await review_materials.collect_materials(
        database, owner_id=admin.id, period=period, config=config, actor=admin
    )
    health = next(cat for cat in materials["categories"] if cat["key"] == "health")
    assert health["description"]
    titles = [item["title"] for item in health["items"]]
    assert titles == ["睡眠", "身体电量与训练状态", "跑步与运动"]
    sleep = health["items"][0]
    assert sleep["stage"] == STAGE_EXTERNAL_INPUT
    assert "平均睡眠 7h00" in sleep["summary"]
    assert "avg_total_minutes" not in sleep["summary"]
    assert "体力" not in sleep["summary"]
    run_item = health["items"][2]
    assert "跑步 2 次" in run_item["summary"]
    assert "12.5" in run_item["summary"]
    assert all("health" in item["tags"] or "sport" in item["tags"] for item in health["items"])


async def test_material_summary_first_ai_message_reflection_and_intent_gaps(
    database,
) -> None:
    admin = await _admin(database)
    period = await _period(database, admin, "week", "2026-W51")
    await planner.create_entry(
        database,
        entry_date="2026-12-15",
        tag="work",
        start_time=None,
        end_time=None,
        content="完成接口",
        actor=admin,
    )
    started = await review_chat.start_or_resume(
        database, period["id"], gateway=None, config=None, actor=admin
    )
    state = started["state"]
    first = state["messages"][0]
    assert first["role"] == "assistant"
    assert "材料汇总" in first["content"]
    sections = {section["title"]: section for section in state["draft"]["sections"]}
    assert list(sections) == [*review_philosophy.DEFAULT_PHILOSOPHY, "其他"]
    # AI/rule writes data-grounded observations into 反思与收获.
    assert "周计划卡片" in sections["反思与收获"]["content"]
    assert "[card_" not in sections["进展与成果"]["content"]
    questions = " ".join(gap["question"] for gap in state["draft"]["gaps"])
    assert "本周期意图" in questions
    assert "下一周期" in questions


async def test_next_period_focus_becomes_next_week_context_material(database) -> None:
    admin = await _admin(database)
    w50 = await _period(database, admin, "week", "2026-W50")
    w51 = await _period(database, admin, "week", "2026-W51")
    await review_chat.start_or_resume(database, w50["id"], gateway=None, config=None, actor=admin)
    await review_chat.append_to_draft(
        database,
        w50["id"],
        section_title="下周期重点",
        content="- 完成复盘材料数据源\n- 补齐下周计划",
        actor=admin,
    )
    saved = await review_chat.save_process_as_summary(
        database, w50["id"], selected_keys=[], actor=admin
    )
    meta = saved["summary"]["ai_meta"]
    assert meta["next_period_focus"] == ["完成复盘材料数据源", "补齐下周计划"]
    assert meta["provenance"] is not None

    materials = await review_materials.collect_materials(
        database, owner_id=admin.id, period=w51, config=None, actor=admin
    )
    context = next(cat for cat in materials["categories"] if cat["key"] == "context")
    assert any("本周期意图" in item["title"] for item in context["items"])
    intent = next(item for item in context["items"] if "本周期意图" in item["title"])
    assert "完成复盘材料数据源" in intent["summary"]
    assert intent["stage"] == STAGE_SELF_OUTPUT
    # Rule fallback summary stays minimal (counts + overview only, no questions/titles).
    assert "周期上下文" in materials["summary_text"]
    assert "本周期意图" not in materials["summary_text"]
    digest = review_materials.build_material_digest(materials, period=w51)
    assert "完成复盘材料数据源" in str(digest["context"]["current_intent"])


async def test_extra_section_hidden_when_empty_and_provenance_not_in_markdown(
    database,
) -> None:
    admin = await _admin(database)
    period = await _period(database, admin, "week", "2026-W51")
    draft = {
        "sections": [
            {"title": "目标回顾", "content": "目标", "sources": ["card_123"]},
            {"title": "进展与成果", "content": "完成 [cap_456]", "sources": ["cap_456"]},
            {"title": "反思与收获", "content": "从数据看变化", "sources": []},
            {"title": "下周期重点", "content": "- 下一步", "sources": []},
            {"title": "其他", "content": "", "sources": []},
        ]
    }
    markdown = review_chat.render_draft_markdown(draft)
    assert "## 其他" not in markdown
    assert "card_123" not in markdown and "cap_456" not in markdown
    assert "来源：" not in markdown
    draft["sections"][-1]["content"] = "一条暂未归类的重要事件"
    markdown_with_extra = review_chat.render_draft_markdown(draft)
    assert "## 其他" in markdown_with_extra
    assert "一条暂未归类的重要事件" in markdown_with_extra

    # Saved summary keeps provenance only in structured metadata, not Markdown.
    started = await review_chat.start_or_resume(
        database, period["id"], gateway=None, config=None, actor=admin
    )
    state = started["state"]
    state["draft"] = draft
    process = started["process"]
    await review_process.save_process_state(
        database, str(process["id"]), state, actor=admin, owner_id=admin.id
    )
    saved = await review_chat.save_process_as_summary(
        database, period["id"], selected_keys=[], actor=admin
    )
    assert "card_123" not in saved["markdown"]
    assert "cap_456" not in saved["markdown"]
    provenance = saved["summary"]["ai_meta"]["provenance"]
    assert any("card_123" in entry["sources"] for entry in provenance)


async def test_long_period_reads_raw_materials_only_on_demand(database) -> None:
    admin = await _admin(database)
    month = await _period(database, admin, "month", "2026-12")
    w51 = await _period(database, admin, "week", "2026-W51")
    await planner.create_entry(
        database,
        entry_date="2026-12-15",
        tag="work",
        start_time=None,
        end_time=None,
        content="W51 原始卡片机密",
        actor=admin,
    )
    await reviews.save_summary(database, w51["id"], "## 进展与成果\n\nW51 已保存总结", actor=admin)
    default = await review_materials.collect_materials(
        database, owner_id=admin.id, period=month, config=None, actor=admin
    )
    default_ids = [cat["key"] for cat in default["categories"]]
    assert default_ids == ["children"]
    assert "W51 原始卡片机密" not in json.dumps(default, ensure_ascii=False)
    on_demand = await review_materials.collect_materials(
        database,
        owner_id=admin.id,
        period=month,
        config=None,
        actor=admin,
        include_raw=True,
    )
    raw_keys = [cat["key"] for cat in on_demand["categories"] if cat.get("raw")]
    assert "cards" in raw_keys
    assert "W51 原始卡片机密" in json.dumps(on_demand, ensure_ascii=False)
    assert any("核对原始材料" in note for note in on_demand["notes"])


async def test_legacy_six_section_process_migrates_to_four_sections(database) -> None:
    admin = await _admin(database)
    period = await _period(database, admin, "week", "2026-W52")
    started = await review_chat.start_or_resume(
        database, period["id"], gateway=None, config=None, actor=admin
    )
    state = dict(started["state"])
    state["philosophy"] = [
        {"id": "intent", "title": "意图"},
        {"id": "input", "title": "输入"},
        {"id": "output", "title": "输出"},
        {"id": "done", "title": "做成了什么"},
        {"id": "change", "title": "自身改变"},
        {"id": "next_steps", "title": "下一步"},
    ]
    state["draft"] = {
        "sections": [
            {"title": "意图", "content": "旧意图", "sources": ["card_1"]},
            {"title": "输入", "content": "旧输入", "sources": ["cap_1"]},
            {"title": "输出", "content": "旧输出", "sources": ["file_1"]},
            {"title": "做成了什么", "content": "旧成果", "sources": ["card_2"]},
            {"title": "自身改变", "content": "旧反思", "sources": []},
            {"title": "下一步", "content": "- 旧下一步", "sources": []},
            {"title": "下周期加强", "content": "- 旧加强", "sources": []},
        ],
        "gaps": [],
        "next_steps": ["旧下一步"],
        "strengthen": ["旧加强"],
        "statements": [],
        "updated_at": "2026-12-25T00:00:00Z",
    }
    state["messages"] = [
        {
            "role": "assistant",
            "content": "旧的泛泛回复",
            "created_at": "2026-12-25T00:00:00Z",
            "ai_generated": {},
        }
    ]
    await review_process.save_process_state(
        database, str(started["process"]["id"]), state, actor=admin, owner_id=admin.id
    )

    # Read-only view shows migrated four sections + 其他 and summary first message.
    view = await review_chat.build_review_view(
        database,
        period=period,
        owner_id=admin.id,
        config=None,
        can_write=False,
        actor=admin,
    )
    assert view["view_state"] == "draft"
    sections = {section["title"]: section for section in view["draft"]["sections"]}
    assert list(sections) == [*review_philosophy.DEFAULT_PHILOSOPHY, "其他"]
    assert "旧意图" in sections["目标回顾"]["content"]
    assert "旧输入" in sections["进展与成果"]["content"]
    assert "旧输出" in sections["进展与成果"]["content"]
    assert "旧成果" in sections["进展与成果"]["content"]
    assert "旧反思" in sections["反思与收获"]["content"]
    assert "旧下一步" in sections["下周期重点"]["content"]
    assert "旧加强" in sections["下周期重点"]["content"]
    assert set(sections["进展与成果"]["sources"]) == {"cap_1", "file_1", "card_2"}
    assert "材料汇总" in view["messages"][0]["content"]
    assert any(msg["content"] == "旧的泛泛回复" for msg in view["messages"])

    # Resuming/writing persists the migrated state (legacy_migrated marker).
    resumed = await review_chat.start_or_resume(
        database, period["id"], gateway=None, config=None, actor=admin
    )
    saved_state = await review_process.get_process_for_period(
        database, period["id"], actor=admin, owner_id=admin.id
    )
    assert saved_state is not None
    assert saved_state["state"].get("legacy_migrated")
    assert [s["title"] for s in resumed["state"]["draft"]["sections"]] == [
        *review_philosophy.DEFAULT_PHILOSOPHY,
        "其他",
    ]
