"""Issue #44: turn classification, scoped patch edits, field protection, retries."""

from __future__ import annotations

import copy
import json

import pytest_asyncio

from task_center.ai_gateway import AIGateway
from task_center.ai_provider import MockProvider
from task_center.config import AiConfig
from task_center.material_sources import clear_material_sources, register_material_source
from task_center.services import (
    access,
    periods,
    planner,
    review_chat,
    review_process,
    reviews,
)
from task_center.services.review_material_providers import (
    CardsMaterialProvider,
    PeriodContextMaterialProvider,
    SupplementsMaterialProvider,
)
from task_center.storage.db import Database


@pytest_asyncio.fixture(autouse=True)
async def _sources():
    clear_material_sources()
    for provider in (
        CardsMaterialProvider(),
        PeriodContextMaterialProvider(),
        SupplementsMaterialProvider(),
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


def _gateway(db, provider: MockProvider) -> AIGateway:
    return AIGateway(
        AiConfig(enabled=True, provider="mock", model="mock-model", budget_usd=10.0),
        db=db,
        provider_factory=lambda _profile: provider,
    )


def _payload(reply: str, patches: list[dict] | None = None, **extra) -> str:
    data: dict[str, object] = {"reply": reply}
    if patches is not None:
        data["patches"] = patches
    data.update(extra)
    return json.dumps(data, ensure_ascii=False)


async def _period(db, admin, key: str = "2026-W52") -> dict:
    await periods.ensure_period(db, "week", key, actor=admin)
    row = await periods.get_period_by_key(db, "week", key, actor=admin)
    return periods.period_dict(row)  # type: ignore[arg-type]


def _state_with_draft() -> dict:
    return {
        "philosophy": [
            {"id": "goals", "title": "目标回顾"},
            {"id": "progress", "title": "进展与成果"},
            {"id": "reflection", "title": "反思与收获"},
            {"id": "next_focus", "title": "下周期重点"},
        ],
        "messages": [
            {"role": "assistant", "content": "本周材料汇总：旧汇总。", "kind": "material_summary"}
        ],
        "gaps_normalized": {"version": 2},
        "draft": {
            "sections": [
                {"title": "目标回顾", "content": "我原来的目标。", "sources": ["card_a"]},
                {
                    "title": "进展与成果",
                    "content": "我完成了接口 [card_a]。",
                    "sources": ["card_a"],
                },
                {"title": "反思与收获", "content": "我原来的反思。", "sources": []},
                {"title": "下周期重点", "content": "我下周继续。", "sources": []},
                {"title": "其他", "content": "", "sources": []},
            ],
            "gaps": [
                {
                    "kind": "decision",
                    "question": "下周先做什么？",
                    "reason": "",
                    "priority": 2,
                    "sources": [],
                    "resolution": "",
                }
            ],
            "next_steps": ["写周报"],
            "strengthen": ["提前拆分任务"],
            "statements": ["我做了接口联调"],
            "updated_at": "2026-12-27T00:00:00Z",
        },
    }


def test_classify_turn_kinds_and_targets() -> None:
    state = _state_with_draft()
    edit = review_chat.classify_turn(
        state, "只改目标回顾和下周期重点两段，更简洁清晰、用我的视角、其他不变"
    )
    assert edit["kind"] == "edit"
    assert edit["target_titles"] == ["目标回顾", "下周期重点"]
    assert edit["editable_titles"] == ["目标回顾", "下周期重点"]

    delete = review_chat.classify_turn(state, "删掉反思与收获里的用户明确说法片段")
    assert delete["kind"] == "delete_span"
    assert delete["target_titles"] == ["反思与收获"]

    answer = review_chat.classify_turn(
        state, "关于缺口：本周期最想推进复盘 AI 改造，判定标准是范围保护。"
    )
    assert answer["kind"] == "answer"

    full_edit = review_chat.classify_turn(state, "帮我重写一下，更自然一些")
    assert full_edit["kind"] == "edit"
    assert full_edit["target_titles"] == []
    assert full_edit["editable_titles"] == [
        "目标回顾",
        "进展与成果",
        "反思与收获",
        "下周期重点",
        "其他",
    ]

    ordinary = review_chat.classify_turn(state, "今天天气不错")
    assert ordinary["kind"] == "ordinary"


async def test_scoped_edit_preserves_fields_and_retries_unauthorized_patch(database) -> None:
    admin = await access.ensure_default_admin(database)
    period = await _period(database, admin)
    await planner.create_entry(
        database,
        entry_date="2026-12-22",
        tag="work",
        start_time=None,
        end_time=None,
        content="完成接口",
        actor=admin,
    )
    provider = MockProvider(
        [
            _payload(
                "本周材料汇总：完成了接口联调与测试。",
                sections=[
                    {"title": title, "content": f"{title}旧内容", "sources": []}
                    for title in ("目标回顾", "进展与成果", "反思与收获", "下周期重点")
                ],
                gaps=[
                    {
                        "kind": "decision",
                        "question": "下周先做什么？",
                        "reason": "",
                        "priority": 2,
                        "sources": [],
                        "resolution": "",
                    }
                ],
                next_steps=["写周报"],
                strengthen=["提前拆分任务"],
            ),
            # First edit response tries to modify an unauthorized section + gaps/fields.
            _payload(
                "已修改",
                patches=[
                    {"title": "目标回顾", "content": "我这周聚焦范围保护。"},
                    {"title": "反思与收获", "content": "我顺手改了反思。"},
                    {"title": "下周期重点", "content": "我下周跑通测评基线。"},
                ],
                gaps=[{"question": "要不要加一个新缺口？", "sources": []}],
                next_steps=["新候选"],
                strengthen=["新加强"],
            ),
            # Retry obeys editable_titles only.
            _payload(
                "已只修改目标回顾与下周期重点。",
                patches=[
                    {"title": "目标回顾", "content": "我这周聚焦范围保护。"},
                    {"title": "下周期重点", "content": "我下周跑通测评基线。"},
                ],
            ),
        ]
    )
    gateway = _gateway(database, provider)
    started = await review_chat.start_or_resume(
        database, period["id"], gateway=gateway, config=None, actor=admin
    )
    # Replace initial draft with a rich baseline to check byte-level preservation.
    state = copy.deepcopy(started["state"])
    baseline = _state_with_draft()
    state.update(baseline)
    process = started["process"]
    await review_process.save_process_state(
        database, str(process["id"]), state, actor=admin, owner_id=admin.id
    )
    before = copy.deepcopy(state["draft"])
    result = await review_chat.send_message(
        database,
        period["id"],
        "只改目标回顾和下周期重点两段，更简洁清晰、用我的视角、其他保持不变",
        gateway=gateway,
        config=None,
        actor=admin,
    )
    assert result["turn_kind"] == "edit"
    assert result["editable_titles"] == ["目标回顾", "下周期重点"]
    # Unauthorized patch dropped and retried once with validation errors in prompt.
    assert len(provider.calls) == 3
    retry_prompt = provider.calls[-1].user
    assert "越权修改段落" in retry_prompt
    assert "editable_titles" in retry_prompt
    assert "目标回顾、下周期重点" in retry_prompt
    draft = result["state"]["draft"]
    after_map = {s["title"]: s for s in draft["sections"]}
    before_map = {s["title"]: s for s in before["sections"]}
    assert after_map["目标回顾"]["content"] == "我这周聚焦范围保护。"
    assert after_map["下周期重点"]["content"] == "我下周跑通测评基线。"
    # Untouched sections (including sources) are byte-for-byte identical.
    for title in ("进展与成果", "反思与收获", "其他"):
        assert json.dumps(after_map[title], ensure_ascii=False, sort_keys=True) == json.dumps(
            before_map[title], ensure_ascii=False, sort_keys=True
        )
    # Protected fields preserved field-by-field.
    for field in ("sources", "gaps", "next_steps", "strengthen", "statements"):
        if field == "sources":
            assert json.dumps(
                [s.get("sources") for s in draft["sections"]], ensure_ascii=False
            ) == json.dumps([s.get("sources") for s in before["sections"]], ensure_ascii=False)
        else:
            assert json.dumps(draft.get(field), ensure_ascii=False, sort_keys=True) == json.dumps(
                before.get(field), ensure_ascii=False, sort_keys=True
            ), field
    # Edit instruction never enters statements, sections, or markdown.
    message = "只改目标回顾和下周期重点两段，更简洁清晰、用我的视角、其他保持不变"
    assert not any(message in item for item in draft["statements"])
    assert message not in result["working_markdown"]
    assert "用户明确说法" not in result["working_markdown"]
    # Conversation history keeps the edit instruction for audit.
    user_messages = [m for m in result["state"]["messages"] if m.get("role") == "user"]
    assert user_messages[-1]["content"] == message
    assert user_messages[-1]["turn_kind"] == "edit"
    assert user_messages[-1]["target_titles"] == ["目标回顾", "下周期重点"]


async def test_retry_still_invalid_preserves_previous_draft_byte_for_byte(database) -> None:
    admin = await access.ensure_default_admin(database)
    period = await _period(database, admin)
    provider = MockProvider(
        [
            _payload(
                "本周材料汇总：完成接口联调。",
                sections=[
                    {"title": title, "content": f"{title}旧内容", "sources": []}
                    for title in ("目标回顾", "进展与成果", "反思与收获", "下周期重点")
                ],
            ),
            # First attempt leaks meta talk into a protected/unauthorized section.
            _payload(
                "已更新",
                patches=[
                    {
                        "title": "目标回顾",
                        "content": "你补充的判定标准（原话）：未授权段落零改动。",
                    },
                    {"title": "反思与收获", "content": "我顺手改了反思。"},
                ],
            ),
            # Retry is still invalid (meta talk / out-of-scope).
            _payload(
                "又改了",
                patches=[
                    {"title": "目标回顾", "content": "用户明确说法：未授权段落零改动。"},
                    {"title": "反思与收获", "content": "我还是改了反思。"},
                ],
            ),
        ]
    )
    gateway = _gateway(database, provider)
    started = await review_chat.start_or_resume(
        database, period["id"], gateway=gateway, config=None, actor=admin
    )
    state = copy.deepcopy(started["state"])
    baseline = _state_with_draft()
    state.update(baseline)
    await review_process.save_process_state(
        database, str(started["process"]["id"]), state, actor=admin, owner_id=admin.id
    )
    before = copy.deepcopy(state["draft"])
    result = await review_chat.send_message(
        database,
        period["id"],
        "只改目标回顾，更简洁自然，其他保持不变",
        gateway=gateway,
        config=None,
        actor=admin,
    )
    assert result["fallback"] is True
    assert result["status"] == "fallback"
    assert result["generated_by"] == "rule"
    assert result["validation_errors"]
    assert "保留上一版" in result["reply"]
    assert len(provider.calls) == 3
    draft = result["state"]["draft"]
    assert json.dumps(draft["sections"], ensure_ascii=False, sort_keys=True) == json.dumps(
        before["sections"], ensure_ascii=False, sort_keys=True
    )
    for field in ("gaps", "next_steps", "strengthen", "statements"):
        assert json.dumps(draft.get(field), ensure_ascii=False, sort_keys=True) == json.dumps(
            before.get(field), ensure_ascii=False, sort_keys=True
        )
    # No dirty data written to messages/content.
    blob = result["working_markdown"] + "\n" + result["reply"]
    assert "用户明确说法" not in blob
    assert "你补充的" not in blob
    assert "原话" not in blob
    # Draft history still archives the previous state for audit.
    assert result["state"].get("draft_history")
    # No static summary was written.
    assert (
        await reviews.get_review_for_period(database, period["id"], actor=admin, owner_id=admin.id)
        is None
    )


async def test_ai_unavailable_preserves_previous_draft_without_wiping(database) -> None:
    admin = await access.ensure_default_admin(database)
    period = await _period(database, admin)
    started = await review_chat.start_or_resume(
        database, period["id"], gateway=None, config=None, actor=admin
    )
    state = copy.deepcopy(started["state"])
    state.update(_state_with_draft())
    await review_process.save_process_state(
        database, str(started["process"]["id"]), state, actor=admin, owner_id=admin.id
    )
    before = copy.deepcopy(state["draft"])
    result = await review_chat.send_message(
        database,
        period["id"],
        "我实际也补了接口测试",
        gateway=None,
        config=None,
        actor=admin,
    )
    assert result["fallback"] is True
    assert result["turn_kind"] == "answer"
    draft = result["state"]["draft"]
    assert json.dumps(draft["sections"], ensure_ascii=False, sort_keys=True) == json.dumps(
        before["sections"], ensure_ascii=False, sort_keys=True
    )
    # Factual answer enters structured statements only, not rendered into prose.
    assert "我实际也补了接口测试" in draft["statements"]
    assert "我实际也补了接口测试" not in result["working_markdown"]


async def test_statements_not_rendered_and_next_focus_not_auto_appended(database) -> None:
    admin = await access.ensure_default_admin(database)
    period = await _period(database, admin)
    provider = MockProvider(
        [
            _payload(
                "本周材料汇总：完成接口联调。",
                sections=[
                    {"title": "目标回顾", "content": "我推进复盘改造。", "sources": []},
                    {"title": "进展与成果", "content": "我完成接口联调。", "sources": []},
                    {"title": "反思与收获", "content": "我观察到产出集中。", "sources": []},
                    {
                        "title": "下周期重点",
                        "content": "- 我下周聚焦复盘质量。",
                        "sources": [],
                    },
                ],
                next_steps=["写周报", "补测试"],
                strengthen=["提前拆分任务"],
            )
        ]
    )
    gateway = _gateway(database, provider)
    started = await review_chat.start_or_resume(
        database, period["id"], gateway=gateway, config=None, actor=admin
    )
    draft = started["state"]["draft"]
    next_focus = next(s for s in draft["sections"] if s["title"] == "下周期重点")
    assert next_focus["content"] == "- 我下周聚焦复盘质量。"
    assert "写周报" not in next_focus["content"]
    assert "提前拆分任务" not in next_focus["content"]
    assert draft["next_steps"] == ["写周报", "补测试"]
    assert draft["strengthen"] == ["提前拆分任务"]

    # A later factual answer that contains "用户明确说法" isn't auto-rendered either.
    result = await review_chat.send_message(
        database,
        period["id"],
        "我实际补了测试，也调整了任务拆分",
        gateway=gateway,
        config=None,
        actor=admin,
    )
    markdown = result["working_markdown"]
    assert "用户明确说法" not in markdown
    assert "- 用户明确说法" not in markdown
    assert "我实际补了测试，也调整了任务拆分" in result["state"]["draft"]["statements"]
    assert "我实际补了测试，也调整了任务拆分" not in markdown
