"""Issue #38: AI material summary, material_digest.v1, revision and stale markers."""

from __future__ import annotations

import asyncio
import json

import pytest
import pytest_asyncio

from task_center.ai_gateway import AIGateway
from task_center.ai_provider import MockProvider
from task_center.config import AiConfig
from task_center.material_sources import clear_material_sources, register_material_source
from task_center.prompt_registry import get_prompt
from task_center.services import (
    access,
    captures,
    periods,
    planner,
    review_chat,
    review_materials,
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


@pytest.fixture(autouse=True)
def _register_material_sources():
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


@pytest_asyncio.fixture
async def database(config):
    db = await Database.open(config)
    try:
        yield db
    finally:
        await db.close()


def _ai_config() -> AiConfig:
    return AiConfig(
        enabled=True,
        provider="mock",
        model="mock-model",
        budget_usd=10.0,
        rate_limit_per_minute=120,
    )


def _gateway(db, provider: MockProvider) -> AIGateway:
    return AIGateway(_ai_config(), db=db, provider_factory=lambda _profile: provider)


def _payload(reply: str, sections: list[dict] | None = None, **extra) -> str:
    return json.dumps({"reply": reply, "sections": sections or [], **extra}, ensure_ascii=False)


async def _admin(database):
    return await access.ensure_default_admin(database)


async def _period(db, admin, kind: str, key: str) -> dict:
    await periods.ensure_period(db, kind, key, actor=admin)
    row = await periods.get_period_by_key(db, kind, key, actor=admin)
    return periods.period_dict(row)  # type: ignore[arg-type]


async def test_rule_fallback_summary_is_minimal_without_titles_or_questions(database) -> None:
    admin = await _admin(database)
    period = await _period(database, admin, "week", "2026-W52")
    await planner.create_entry(
        database,
        entry_date="2026-12-22",
        tag="work",
        start_time=None,
        end_time=None,
        content="不应出现在fallback摘要里的卡片标题",
        actor=admin,
    )
    await captures.create_capture(
        database,
        title="不应出现的未关联捕获标题",
        body="正文",
        occurred_at="2026-12-22T10:00:00+08:00",
        actor=admin,
    )
    started = await review_chat.start_or_resume(
        database, period["id"], gateway=None, config=None, actor=admin
    )
    message = started["state"]["messages"][0]
    content = message["content"]
    assert message["kind"] == "material_summary"
    assert message["generated_by"] == "rule"
    assert message["model"] == ""
    assert message["prompt"] == "rule"
    assert message["based_on_revision"] == started["state"]["material_revision"]
    assert message["is_stale"] is False
    assert "材料汇总" in content
    assert "周计划卡片 1 条" in content
    assert "未关联材料" in content
    # No card/unlinked titles and no questions in the fallback summary.
    assert "卡片标题" not in content
    assert "捕获标题" not in content
    assert "？" not in content and "?" not in content
    assert "本周期意图" not in content
    # Questions still live in the gap set, not the material summary.
    gap_questions = " ".join(gap["question"] for gap in started["state"]["draft"]["gaps"])
    assert "本周期意图" in gap_questions
    # Draft and gap set carry version markers too.
    draft = started["state"]["draft"]
    assert draft["kind"] == "draft_update"
    assert draft["generated_by"] == "rule"
    assert draft["based_on_revision"] == started["state"]["material_revision"]
    assert draft["is_stale"] is False
    assert draft["gaps_meta"]["kind"] == "gap_set"
    assert draft["gaps_meta"]["based_on_revision"] == started["state"]["material_revision"]
    assert draft["gaps_meta"]["is_stale"] is False


async def test_ai_first_material_summary_is_ai_only_sanitized_and_uses_digest(database) -> None:
    admin = await _admin(database)
    period = await _period(database, admin, "week", "2026-W52")
    card = await planner.create_entry(
        database,
        entry_date="2026-12-22",
        tag="work",
        start_time="09:00",
        end_time="10:00",
        content="完成接口联调",
        actor=admin,
    )
    await captures.create_capture(
        database,
        title="接口参考文章",
        body="读取了文档",
        occurred_at="2026-12-22T11:00:00+08:00",
        meta={"card_id": card["id"]},
        actor=admin,
    )
    raw_ai_reply = (
        "本周材料汇总：\n"
        "- 主线是接口联调与验收 card_abcdef123456，参考 https://example.com/a。\n"
        "- 本周计划里写了下周继续优化？\n"
        "- 已确认进展：接口联调完成并做了测试。"
    )
    provider = MockProvider([_payload(raw_ai_reply)])
    gateway = _gateway(database, provider)
    started = await review_chat.start_or_resume(
        database, period["id"], gateway=gateway, config=None, actor=admin
    )
    message = started["state"]["messages"][0]
    content = message["content"]
    assert content.startswith("本周材料汇总：")
    # AI available => first message is completely AI-generated; no rule text prepended.
    assert "周计划卡片 1 条" not in content
    assert "未关联材料" not in content
    # Sanitized: no source ID / URL / question line.
    assert "card_abcdef123456" not in content
    assert "https://example.com" not in content
    assert "？" not in content and "?" not in content
    assert "接口联调完成并做了测试" in content
    assert message["kind"] == "material_summary"
    assert message["generated_by"] == "ai"
    assert message["model"] == "mock-model"
    assert message["prompt"] == "review.chat@v2"
    assert message["based_on_revision"] == started["state"]["material_revision"]
    assert message["is_stale"] is False
    # The AI prompt receives the structured digest instead of flat raw material text.
    call = provider.calls[0]
    assert "material_digest.v1" in call.user
    assert '"linked_materials"' in call.user
    assert '"unlinked"' in call.user
    assert "[来源 card_" not in call.user
    # Prompt v2 carries the summary constraints from issue #38.
    prompt = get_prompt("review.chat")
    assert prompt is not None and prompt.version >= 2
    system = prompt.system
    for phrase in (
        "4–5 条要点",
        "200–400",
        "禁止逐条抄写卡片标题",
        "URL",
        "计划/安排不能写成已经完成的结果",
        "不要在汇总里重复或提出缺口问题",
        "material_digest.v1",
    ):
        assert phrase in system, phrase


def test_material_digest_structure_truncation_data_points_context_coverage() -> None:
    long_summary = "很长的材料摘要" * 40 + " https://example.com/hidden card_abcdef123"
    linked = {
        "source_id": "cap_1",
        "title": "关联捕获",
        "source": "捕获 · manual",
        "summary": long_summary,
        "tags": ["capture"],
        "stage": "external_input",
        "time": "2026-12-22T10:00:00",
        "href": "/capture#capture-1",
        "related_card_ids": ["card_1"],
    }
    unlinked = {
        "source_id": "run_1",
        "title": "运行A",
        "source": "运行 · success",
        "summary": "运行结果摘要",
        "tags": ["run"],
        "stage": "self_output",
        "time": "2026-12-22T09:00:00",
    }
    card = {
        "source_id": "card_1",
        "title": "完成接口",
        "time": "2026-12-22 09:00",
        "metadata": {"entry_date": "2026-12-22"},
        "tags": ["work", "plan"],
        "stage": "self_output",
        "summary": "卡片摘要",
        "materials": [linked],
    }
    materials = {
        "total": 7,
        "period": {
            "kind": "week",
            "key": "2026-W52",
            "start": "2026-12-21",
            "end": "2026-12-27",
        },
        "cards": [card],
        "unlinked": [unlinked],
        "categories": [
            {"key": "cards", "items": [card]},
            {"key": "captures", "items": [linked]},
            {
                "key": "runs",
                "items": [
                    {**unlinked, "source": "运行 · success"},
                    {"source_id": "run_2", "source": "运行 · failed", "tags": ["run"]},
                ],
            },
            {
                "key": "health",
                "items": [
                    {
                        "source_id": "health_sleep",
                        "title": "睡眠",
                        "summary": "平均睡眠 7h00",
                        "tags": ["health", "sleep"],
                        "stage": "external_input",
                    }
                ],
            },
            {
                "key": "metrics",
                "items": [
                    {
                        "source_id": "metrics_week",
                        "title": "本周数据",
                        "summary": "跑步 5km",
                        "metadata": {"metrics": {"run_km": 5.0, "work_days": 4, "flag": True}},
                        "tags": ["metrics"],
                        "stage": "self_output",
                    }
                ],
            },
            {
                "key": "context",
                "items": [
                    {
                        "source_id": "ctx_intent",
                        "title": "本周期意图",
                        "summary": "完成复盘材料数据源",
                        "tags": ["context", "intent", "next_focus"],
                        "stage": "self_output",
                    }
                ],
            },
            {"key": "files", "items": []},
        ],
        "gaps": [],
    }
    revision = {
        "id": "mrev_test",
        "created_at": "2026-12-26T10:00:00Z",
    }
    digest = review_materials.build_material_digest(materials, revision=revision)
    assert digest["schema"] == "material_digest.v1"
    assert digest["period"] == {
        "kind": "week",
        "key": "2026-W52",
        "start": "2026-12-21",
        "end": "2026-12-27",
    }
    assert digest["meta"]["revision_id"] == "mrev_test"
    assert digest["meta"]["source_count"] == 7
    assert digest["meta"]["generated_at"] == "2026-12-26T10:00:00Z"
    assert len(digest["cards"]) == 1
    digest_card = digest["cards"][0]
    assert digest_card["card_id"] == "card_1"
    assert digest_card["date"] == "2026-12-22"
    assert digest_card["tags"] == ["work", "plan"]
    item = digest_card["linked_materials"][0]
    assert item["source_id"] == "cap_1"
    assert item["summary"].endswith("…")
    assert len(item["summary"]) <= review_materials.DIGEST_SUMMARY_LIMIT
    assert "card_abcdef123" not in item["summary"]
    assert "https://example.com" not in item["summary"]
    assert digest["unlinked"][0]["title"] == "运行A"
    assert digest["data_points"]["runs"]["count"] == 2
    assert digest["data_points"]["runs"]["success"] == 1
    assert "成功 1 次" in digest["data_points"]["runs"]["summary"]
    assert digest["data_points"]["health"]["status"] == "已采集"
    assert "平均睡眠 7h00" in digest["data_points"]["health"]["summary"]
    assert digest["data_points"]["metrics"] == {"run_km": 5.0, "work_days": 4}
    assert digest["context"]["current_intent"] == "完成复盘材料数据源"
    assert digest["context"]["previous_next_focus"] == "完成复盘材料数据源"
    coverage = digest["coverage"]
    assert coverage["cards"] == 1
    assert coverage["runs"] == 2
    assert coverage["linked"] == 1
    assert coverage["unlinked"] == 1
    assert coverage["health"] == 1
    # Missing health/metrics are explicit in the digest.
    empty_digest = review_materials.build_material_digest(
        {"total": 0, "categories": [], "cards": [], "unlinked": [], "gaps": []}
    )
    assert empty_digest["data_points"]["health"]["status"] == "未采集"
    assert empty_digest["context"] == {
        "current_intent": None,
        "previous_next_focus": None,
    }
    assert empty_digest["coverage"]["files"] == 0


async def test_material_markers_revision_diff_and_stale_outputs(database) -> None:
    admin = await _admin(database)
    period = await _period(database, admin, "week", "2026-W52")
    card = await planner.create_entry(
        database,
        entry_date="2026-12-22",
        tag="work",
        start_time="09:00",
        end_time="10:00",
        content="完成接口",
        actor=admin,
    )
    provider = MockProvider(
        [
            _payload(
                "本周材料汇总：主线是接口。",
                [{"title": "进展与成果", "content": "完成接口", "sources": []}],
                gaps=[{"question": "缺少运行记录？", "sources": []}],
            ),
            _payload(
                "已根据新材料更新草稿。",
                [{"title": "进展与成果", "content": "完成接口并补测试", "sources": []}],
            ),
            _payload(
                "已更新草稿。",
                [{"title": "进展与成果", "content": "完成接口并补测试，卡片已更新", "sources": []}],
            ),
        ]
    )
    gateway = _gateway(database, provider)
    started = await review_chat.start_or_resume(
        database, period["id"], gateway=gateway, config=None, actor=admin
    )
    state = started["state"]
    first_revision = state["material_revision"]
    assert first_revision.startswith("mrev_")
    assert state["material_revisions"][-1]["id"] == first_revision
    assert state["material_revisions"][-1]["source_count"] == 1
    assert state["material_revisions"][-1]["material_diff"]["added"]["count"] == 1
    # Material items carry all version markers.
    materials = started["materials"]
    card_item = materials["cards"][0]
    for key in (
        "stage",
        "tags",
        "source",
        "source_id",
        "time",
        "content_hash",
        "snapshot_revision",
    ):
        assert key in card_item, key
    assert card_item["content_hash"]
    assert card_item["snapshot_revision"] == first_revision
    original_summary = state["messages"][0]["content"]

    # Unchanged materials reuse the same revision (no new history entry).
    await review_chat.send_message(
        database, period["id"], "补充一句事实", gateway=gateway, config=None, actor=admin
    )
    process = await review_process.get_process_for_period(
        database, period["id"], actor=admin, owner_id=admin.id
    )
    assert process is not None
    state = process["state"]
    assert len(state["material_revisions"]) == 1
    assert state["material_revision"] == first_revision

    # Material change via supplement => new revision with diff and stale old outputs.
    supp = await review_chat.add_supplement(
        database,
        period["id"],
        title="补充材料",
        text="新事实",
        config=None,
        gateway=gateway,
        actor=admin,
    )
    assert supp["material_revision_changed"] is True
    state = supp["state"]
    second_revision = state["material_revision"]
    assert second_revision != first_revision
    assert len(state["material_revisions"]) == 2
    second = state["material_revisions"][-1]
    assert second["source_count"] == 2
    assert second["material_diff"]["added"]["count"] == 1
    assert second["material_diff"]["added"]["items"][0]["title"] == "补充材料"
    assert second["material_diff"]["added"]["sources"] == ["对话补充"]
    assert state["messages"][0]["is_stale"] is True
    assert state["messages"][0]["content"] == original_summary
    assert state["draft"]["is_stale"] is True
    assert state["draft"]["gaps_meta"]["is_stale"] is True

    # Read-only view derives stale notice when material changed again outside the process.
    await planner.update_entry(
        database,
        str(card["id"]),
        entry_date="2026-12-22",
        tag="work",
        start_time="09:00",
        end_time="10:00",
        content="完成接口 v2",
        actor=admin,
    )
    view = await review_chat.build_review_view(
        database,
        period=period,
        owner_id=admin.id,
        config=None,
        can_write=True,
        gateway=gateway,
        actor=admin,
    )
    assert view["material_stale"] is True
    assert view["outputs_stale"] is True
    assert view["material_diff"]["changed"]["count"] == 1
    assert view["messages"][0]["is_stale"] is True
    # GET must not persist a new revision.
    process = await review_process.get_process_for_period(
        database, period["id"], actor=admin, owner_id=admin.id
    )
    assert process is not None
    assert process["state"]["material_revision"] == second_revision
    assert len(process["state"]["material_revisions"]) == 2

    # Next AI turn persists the changed-material revision; old summary stays stale.
    result = await review_chat.send_message(
        database,
        period["id"],
        "卡片内容已更新",
        gateway=gateway,
        config=None,
        actor=admin,
    )
    state = result["state"]
    third_revision = state["material_revision"]
    assert third_revision not in (first_revision, second_revision)
    third = state["material_revisions"][-1]
    assert third["material_diff"]["changed"]["count"] == 1
    assert third["material_diff"]["changed"]["items"][0]["source_id"] == f"card_{card['id']}"
    assert state["messages"][0]["is_stale"] is True
    latest_message = state["messages"][-1]
    assert latest_message["kind"] == "draft_update"
    assert latest_message["generated_by"] == "ai"
    assert latest_message["based_on_revision"] == third_revision
    assert latest_message["is_stale"] is False
    assert state["draft"]["based_on_revision"] == third_revision
    assert state["draft"]["is_stale"] is False
    assert state["draft"]["gaps_meta"]["based_on_revision"] == third_revision
    assert state["draft"]["gaps_meta"]["is_stale"] is False
    assert len(state["draft_history"]) >= 2
    previous_draft = state["draft_history"][-1]["draft"]
    assert previous_draft["based_on_revision"] == first_revision
    assert previous_draft["is_stale"] is True

    # Removing a material records removed diff details and source.
    await planner.delete_entry(database, str(card["id"]), actor=admin)
    removed_result = await review_chat.send_message(
        database,
        period["id"],
        "卡片删掉了",
        gateway=gateway,
        config=None,
        actor=admin,
    )
    fourth = removed_result["state"]["material_revisions"][-1]
    assert fourth["material_diff"]["removed"]["count"] == 1
    assert fourth["material_diff"]["removed"]["items"][0]["source_id"] == f"card_{card['id']}"
    assert fourth["source_count"] == 1


async def test_regenerate_only_replaces_material_summary_and_keeps_history(database) -> None:
    admin = await _admin(database)
    period = await _period(database, admin, "week", "2026-W52")
    card = await planner.create_entry(
        database,
        entry_date="2026-12-22",
        tag="work",
        start_time=None,
        end_time=None,
        content="完成接口",
        actor=admin,
    )
    # Start with rules (simulating the old migrated W52 summary) and add normal chat history.
    started = await review_chat.start_or_resume(
        database, period["id"], gateway=None, config=None, actor=admin
    )
    state = started["state"]
    old_summary = state["messages"][0]["content"]
    assert state["messages"][0]["generated_by"] == "rule"
    await review_chat.send_message(
        database, period["id"], "我实际也补了测试", gateway=None, config=None, actor=admin
    )
    process = await review_process.get_process_for_period(
        database, period["id"], actor=admin, owner_id=admin.id
    )
    assert process is not None
    state_before = process["state"]
    normal_before = [
        (msg["role"], msg["content"])
        for msg in state_before["messages"]
        if not (msg["role"] == "assistant" and msg.get("kind") == "material_summary")
    ]
    draft_before = json.loads(json.dumps(state_before["draft"]))
    assert len(normal_before) == 2  # user statement + rule assistant reply

    # External material change shows stale notice before regeneration.
    await planner.update_entry(
        database,
        str(card["id"]),
        entry_date="2026-12-22",
        tag="work",
        start_time=None,
        end_time=None,
        content="完成接口并补测试",
        actor=admin,
    )
    view = await review_chat.build_review_view(
        database, period=period, owner_id=admin.id, config=None, can_write=True, actor=admin
    )
    assert view["material_stale"] is True
    assert view["outputs_stale"] is True

    provider = MockProvider(
        [
            _payload(
                "本周材料汇总：\n"
                "- 主线是接口与测试 card_abc，参考 https://example.com/x。\n"
                "- 计划里写了继续优化，本轮已确认接口完成。\n"
                "- 还缺少运行记录。"
            ),
            _payload("本周材料汇总：\n- 第二次重新汇总结果。"),
        ]
    )
    gateway = _gateway(database, provider)
    result = await review_chat.regenerate_material_summary(
        database, period["id"], gateway=gateway, config=None, actor=admin
    )
    assert result["generated_by"] == "ai"
    assert result["fallback"] is False
    assert result["archived"] == 1
    new_message = result["message"]
    assert new_message["kind"] == "material_summary"
    assert new_message["generated_by"] == "ai"
    assert new_message["model"] == "mock-model"
    assert new_message["prompt"] == "review.chat@v2"
    assert new_message["based_on_revision"] == result["material_revision"]["id"]
    assert new_message["is_stale"] is False
    assert "card_abc" not in new_message["content"]
    assert "https://example.com" not in new_message["content"]
    assert "本周材料汇总：" in new_message["content"]
    state_after = result["state"]
    # Old summary archived in history (not deleted).
    assert state_after["material_summary_history"][-1]["content"] == old_summary
    assert state_after["material_summary_history"][-1]["archived_reason"] == "regenerated"
    # Only the material_summary message was replaced; normal chat history preserved.
    messages = state_after["messages"]
    summary_messages = [msg for msg in messages if msg.get("kind") == "material_summary"]
    assert len(summary_messages) == 1
    assert messages[0] is not None and messages[0]["content"] == new_message["content"]
    normal_after = [
        (msg["role"], msg["content"])
        for msg in messages
        if not (msg["role"] == "assistant" and msg.get("kind") == "material_summary")
    ]
    assert normal_after == normal_before
    # Draft and gaps are not overwritten by summary regeneration.
    assert state_after["draft"]["sections"] == draft_before["sections"]
    assert state_after["draft"]["gaps"] == draft_before["gaps"]
    # Regeneration prompt is triggered by the special marker and excludes the old summary.
    call = provider.calls[0]
    assert "(重新汇总材料)" in call.user
    assert old_summary not in call.user
    # Material revision persisted during regeneration; new summary is not stale.
    assert result["material_revision"]["material_diff"]["changed"]["count"] == 1
    view_after = await review_chat.build_review_view(
        database, period=period, owner_id=admin.id, config=None, can_write=True, actor=admin
    )
    assert view_after["material_stale"] is False
    assert view_after["messages"][0]["content"] == new_message["content"]
    assert view_after["messages"][0]["is_stale"] is False

    # Regenerating again with unchanged materials reuses the revision.
    revisions_before = len(state_after["material_revisions"])
    second = await review_chat.regenerate_material_summary(
        database, period["id"], gateway=gateway, config=None, actor=admin
    )
    assert len(second["state"]["material_revisions"]) == revisions_before
    assert second["state"]["messages"][0]["content"].endswith("第二次重新汇总结果。")
    assert len(second["state"]["material_summary_history"]) == 2
    assert second["archived"] == 1

    # AI unavailable fallback uses the minimal rule summary and still preserves history.
    fallback = await review_chat.regenerate_material_summary(
        database, period["id"], gateway=None, config=None, actor=admin
    )
    assert fallback["generated_by"] == "rule"
    assert fallback["fallback"] is True
    assert "材料汇总" in fallback["summary"]
    assert "？" not in fallback["summary"]
    assert fallback["state"]["messages"][0]["kind"] == "material_summary"
    normal_after_fallback = [
        (msg["role"], msg["content"])
        for msg in fallback["state"]["messages"]
        if not (msg["role"] == "assistant" and msg.get("kind") == "material_summary")
    ]
    assert normal_after_fallback == normal_before


async def test_regenerate_dry_run_and_legacy_state_compat(database) -> None:
    admin = await _admin(database)
    period = await _period(database, admin, "week", "2026-W52")
    await planner.create_entry(
        database,
        entry_date="2026-12-22",
        tag="work",
        start_time=None,
        end_time=None,
        content="完成接口",
        actor=admin,
    )
    started = await review_chat.start_or_resume(
        database, period["id"], gateway=None, config=None, actor=admin
    )
    # Simulate legacy state persisted before #38 (no revision/output markers).
    state = dict(started["state"])
    for key in (
        "material_revisions",
        "material_revision",
        "draft_history",
        "material_summary_history",
    ):
        state.pop(key, None)
    state["messages"] = [
        {
            "role": "assistant",
            "content": "本周材料汇总：旧规则迁移消息。",
            "created_at": "2026-12-25T00:00:00Z",
            "ai_generated": {"legacy_migrated": True},
            "source_ids": [],
        },
        {"role": "user", "content": "旧对话", "created_at": "2026-12-25T00:01:00Z"},
    ]
    state["draft"] = {
        "sections": [
            {"title": "目标回顾", "content": "旧目标", "sources": []},
            {"title": "其他", "content": "", "sources": []},
        ],
        "gaps": [],
        "next_steps": [],
        "strengthen": [],
        "statements": [],
        "updated_at": "2026-12-25T00:00:00Z",
    }
    process = await review_process.get_process_for_period(
        database, period["id"], actor=admin, owner_id=admin.id
    )
    assert process is not None
    await review_process.save_process_state(
        database, str(process["id"]), state, actor=admin, owner_id=admin.id
    )
    dry = await review_chat.regenerate_material_summary(
        database,
        period["id"],
        gateway=None,
        config=None,
        actor=admin,
        dry_run=True,
    )
    assert dry["dry_run"] is True
    assert dry["source_count"] == 1
    assert dry["current_summary"]["content"] == "本周材料汇总：旧规则迁移消息。"
    assert dry["material_changed"] is True
    # Dry-run performs no write / no revision creation.
    process_after = await review_process.get_process_for_period(
        database, period["id"], actor=admin, owner_id=admin.id
    )
    assert process_after is not None
    assert "material_revisions" not in process_after["state"]
    # Regeneration replaces the legacy summary while keeping old conversation/draft.
    regenerated = await review_chat.regenerate_material_summary(
        database, period["id"], gateway=None, config=None, actor=admin
    )
    final_state = regenerated["state"]
    assert final_state["messages"][0]["content"] == (
        "本周材料汇总：共 1 条材料（周计划卡片 1 条）。"
        "周计划卡片 1 张，已关联 0 条材料，未关联材料 0 条。"
    )
    assert any(msg.get("content") == "旧对话" for msg in final_state["messages"])
    assert final_state["draft"]["sections"][0]["content"] == "旧目标"
    assert final_state["material_summary_history"][0]["content"] == "本周材料汇总：旧规则迁移消息。"


async def test_regenerate_blocked_when_static_summary_exists(database) -> None:
    admin = await _admin(database)
    period = await _period(database, admin, "week", "2026-W52")
    started = await review_chat.start_or_resume(
        database, period["id"], gateway=None, config=None, actor=admin
    )
    await review_chat.append_to_draft(
        database, period["id"], content="完成", section_title="进展与成果", actor=admin
    )
    await review_chat.save_process_as_summary(database, period["id"], actor=admin)
    assert started["started"] is True
    with pytest.raises(Exception) as excinfo:
        await review_chat.regenerate_material_summary(
            database, period["id"], gateway=None, config=None, actor=admin
        )
    assert getattr(excinfo.value, "code", "") == "summary_exists"
    assert (
        await reviews.get_review_for_period(database, period["id"], actor=admin, owner_id=admin.id)
        is not None
    )


async def test_review_cli_regenerate_summary_dry_run_and_apply(
    database, config, monkeypatch
) -> None:
    from typer.testing import CliRunner

    import task_center.cli.main as cli

    admin = await _admin(database)
    period = await _period(database, admin, "week", "2026-W52")
    await planner.create_entry(
        database,
        entry_date="2026-12-22",
        tag="work",
        start_time=None,
        end_time=None,
        content="完成接口",
        actor=admin,
    )
    started = await review_chat.start_or_resume(
        database, period["id"], gateway=None, config=None, actor=admin
    )
    old_summary = started["state"]["messages"][0]["content"]
    await review_chat.send_message(
        database, period["id"], "保留这段对话", gateway=None, config=None, actor=admin
    )
    monkeypatch.setattr(cli, "load_config", lambda: config)
    cli._invalidate_plugin_cli_cache()
    runner = CliRunner()
    dry = await asyncio.to_thread(
        runner.invoke,
        cli.app,
        ["review", "regenerate-summary", "--week", "2026-W52", "--dry-run"],
    )
    assert dry.exit_code == 0, dry.output
    assert "dry-run" in dry.output
    assert "source_count=1" in dry.output
    assert "summary_generated_by=rule" in dry.output
    process = await review_process.get_process_for_period(
        database, period["id"], actor=admin, owner_id=admin.id
    )
    assert process is not None
    assert process["state"]["messages"][0]["content"] == old_summary
    applied = await asyncio.to_thread(
        runner.invoke,
        cli.app,
        ["review", "regenerate-summary", "--week", "2026-W52"],
    )
    assert applied.exit_code == 0, applied.output
    assert "generated_by=rule" in applied.output
    assert "archived=1" in applied.output
    process = await review_process.get_process_for_period(
        database, period["id"], actor=admin, owner_id=admin.id
    )
    assert process is not None
    state = process["state"]
    assert state["material_summary_history"][-1]["content"] == old_summary
    assert any(m.get("content") == "保留这段对话" for m in state["messages"])
    cli._invalidate_plugin_cli_cache()
