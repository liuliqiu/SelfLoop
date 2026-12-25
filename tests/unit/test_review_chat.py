"""Issue #29 service-level tests: materials, multi-turn draft, end/confirm, idempotency.

All AI calls use MockProvider / scripted responses; no real provider is called.
"""

from __future__ import annotations

import json
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio

from task_center.ai_gateway import AIGateway
from task_center.ai_provider import MockProvider
from task_center.config import AiConfig
from task_center.errors import ForbiddenError, NotFoundError, ValidationError
from task_center.services import (
    access,
    auth,
    captures,
    links,
    periods,
    planner,
    review_chat,
    review_materials,
    review_philosophy,
    reviews,
)
from task_center.storage.db import Database
from task_center.timeutil import iso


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


def _payload(reply: str, sections: list[dict], **extra) -> str:
    return json.dumps({"reply": reply, "sections": sections, **extra}, ensure_ascii=False)


async def _actors(database):
    admin = await access.ensure_default_admin(database)
    bob_row = await auth.create_user(database, name="bob", password="pw-bob")
    bob = auth.auth_user(await auth.get_user(database, bob_row["id"]))
    return admin, bob


async def _week(database, admin, key: str = "2026-W51") -> dict:
    chain = await periods.ensure_period(database, "week", key, actor=admin)
    if isinstance(chain, dict):
        return chain
    return await periods.get_period_by_key(database, "week", key, actor=admin)  # type: ignore[arg-type]


async def _period(db, admin, kind: str, key: str) -> dict:
    await periods.ensure_period(db, kind, key, actor=admin)
    row = await periods.get_period_by_key(db, kind, key, actor=admin)
    return periods.period_dict(row)  # type: ignore[arg-type]


async def test_week_materials_categories_and_empty_omitted(database) -> None:
    admin, _bob = await _actors(database)
    period = await _period(database, admin, "week", "2026-W51")  # 2026-12-14..20
    # Empty period: no categories at all (no 0 rows).
    empty = await review_materials.collect_materials(
        database, owner_id=admin.id, period=period, config=None
    )
    assert empty["categories"] == []
    assert empty["total"] == 0

    # Add a planner card inside the week + a capture + a supplement.
    await planner.create_entry(
        database,
        entry_date="2026-12-15",
        tag="work",
        start_time="09:00",
        end_time="10:00",
        content="写了接口",
        actor=admin,
    )
    await captures.create_capture(
        database,
        title="灵感",
        body="一个想法",
        occurred_at="2026-12-16T10:00:00+08:00",
        actor=admin,
    )
    materials = await review_materials.collect_materials(
        database,
        owner_id=admin.id,
        period=period,
        config=None,
        extras=[
            {
                "id": "s1",
                "title": "刚想起来",
                "text": "补一条事实",
                "added_at": "2026-12-17T09:00:00+08:00",
            }
        ],
    )
    keys = [cat["key"] for cat in materials["categories"]]
    assert keys == ["cards", "captures", "supplements"]
    assert "files" not in keys and "runs" not in keys and "links" not in keys
    cards_cat = materials["categories"][0]
    item = cards_cat["items"][0]
    assert item["title"] == "写了接口"
    assert item["href"].startswith("/planner?week=2026-W51")
    assert item["source_id"].startswith("card_")
    capture_cat = materials["categories"][1]
    assert capture_cat["items"][0]["source"].startswith("捕获")


async def test_week_links_use_per_click_events_not_last_clicked(database) -> None:
    admin, _bob = await _actors(database)
    today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    from task_center.weekutil import week_label, week_start

    current_key = week_label(week_start(today))
    period = await _period(database, admin, "week", current_key)
    link, _ = await links.ensure_link(
        database, url="https://example.com/a", title="文章A", source="radar", actor=admin
    )
    # No click this week yet -> links category absent.
    materials = await review_materials.collect_materials(
        database, owner_id=admin.id, period=period, config=None
    )
    assert [cat["key"] for cat in materials["categories"]] == []

    # Click event last week (not this week) must not show up.
    tz = ZoneInfo("Asia/Shanghai")
    async with database.write_lock, database.session() as session:
        from task_center.storage.models import LinkClick

        session.add(
            LinkClick(
                id="lc_old",
                owner_id=admin.id,
                link_id=str(link["id"]),
                clicked_at=iso(datetime(2000, 1, 1, 10, 0, tzinfo=tz)) or "",
            )
        )
        await session.commit()
    materials = await review_materials.collect_materials(
        database, owner_id=admin.id, period=period, config=None
    )
    assert [cat["key"] for cat in materials["categories"]] == []

    # A click event this week puts it into materials (single event, not count).
    await links.record_click(database, str(link["id"]))
    materials = await review_materials.collect_materials(
        database, owner_id=admin.id, period=period, config=None
    )
    keys = [cat["key"] for cat in materials["categories"]]
    assert "links" in keys
    link_cat = next(cat for cat in materials["categories"] if cat["key"] == "links")
    assert link_cat["count"] == 1
    assert link_cat["items"][0]["title"] == "文章A"
    assert link_cat["items"][0]["href"] == link["proxy_path"]
    events = await links.list_link_events(database, str(link["id"]), actor=admin)
    assert len(events) == 2


async def test_long_period_reads_only_confirmed_direct_children(database) -> None:
    admin, _bob = await _actors(database)
    month = await _period(database, admin, "month", "2026-12")
    # Direct child weeks W49, W50, W51 exist; only W50 confirmed.
    w49 = await _period(database, admin, "week", "2026-W49")
    w50 = await _period(database, admin, "week", "2026-W50")
    await _period(database, admin, "week", "2026-W51")
    # Raw child material that must NEVER leak into the month materials.
    await planner.create_entry(
        database,
        entry_date="2026-12-08",
        tag="work",
        start_time=None,
        end_time=None,
        content="W50 原始卡片机密",
        actor=admin,
    )
    r50 = await reviews.get_or_create_review(database, w50["id"], actor=admin)
    await reviews.save_review(
        database,
        r50["id"],
        actor=admin,
        fields={"intent": "W50 意图", "output_text": "W50 确认输出内容"},
    )
    await reviews.confirm_review(database, r50["id"], actor=admin)
    # W49 and W51 remain drafts/unconfirmed.
    r49 = await reviews.get_or_create_review(database, w49["id"], actor=admin)
    await reviews.save_review(
        database, r49["id"], actor=admin, fields={"output_text": "W49 草稿内容"}
    )
    materials = await review_materials.collect_materials(
        database, owner_id=admin.id, period=month, config=None
    )
    assert materials["level"] == "month"
    titles = [item["source_id"] for cat in materials["categories"] for item in cat["items"]]
    assert titles == ["child_week_2026-W50"]
    gap_keys = {gap["key"] for gap in materials["gaps"]}
    # W51 (unconfirmed) listed as gap; W50 excluded; W49 belongs to November.
    assert "2026-W51" in gap_keys
    assert "2026-W50" not in gap_keys
    assert "2026-W49" not in gap_keys
    gap = next(g for g in materials["gaps"] if g["key"] == "2026-W51")
    assert gap["href"] == "/periods/week/2026-W51"
    assert gap["reason"] == "missing_period"
    # Unconfirmed markdown and raw cards never appear.
    blob = json.dumps(materials, ensure_ascii=False)
    assert "W50 原始卡片机密" not in blob
    assert "W49 草稿内容" not in blob
    assert "W50 确认输出内容" in blob


async def test_multiturn_same_draft_and_material_supplement(database) -> None:
    admin, _bob = await _actors(database)
    period = await _period(database, admin, "week", "2026-W51")
    await planner.create_entry(
        database,
        entry_date="2026-12-15",
        tag="work",
        start_time="09:00",
        end_time="10:00",
        content="完成接口",
        actor=admin,
    )
    sections = [
        {"title": "意图", "content": "交付接口", "sources": []},
        {"title": "输入", "content": "完成接口 [card_x]", "sources": []},
    ]
    provider = MockProvider(
        [
            _payload("先给草稿", sections),
            _payload(
                "已根据纠正更新",
                [
                    {"title": "意图", "content": "交付接口并补测试", "sources": []},
                    {"title": "输入", "content": "完成接口", "sources": []},
                    {"title": "输出", "content": "输出说明", "sources": []},
                ],
                next_steps=["补测试用例"],
                strengthen=["下周期提前拆任务"],
                gaps=[{"question": "缺少运行结果，有本周运行吗？", "sources": []}],
            ),
        ]
    )
    gateway = _gateway(database, provider)
    started = await review_chat.start_or_resume(
        database, period["id"], gateway=gateway, config=None, actor=admin
    )
    assert started["started"] is True
    state = started["state"]
    assert [s["title"] for s in state["draft"]["sections"]] == list(
        review_philosophy.DEFAULT_PHILOSOPHY
    )
    assert len(provider.calls) == 1
    # Second turn: user corrects AI; AI must receive materials + current draft + history.
    result = await review_chat.send_message(
        database,
        period["id"],
        "不是这样，我做了接口也补了测试",
        gateway=gateway,
        config=None,
        actor=admin,
    )
    assert len(provider.calls) == 2
    call = provider.calls[-1]
    assert "当前复盘草稿" in call.user
    assert "交付接口" in call.user  # existing draft context
    assert "完成接口" in call.user  # current materials context
    assert "先给草稿" in call.user  # conversation history
    draft = result["state"]["draft"]
    assert draft["sections"][0]["content"] == "交付接口并补测试"
    assert "补测试用例" in draft["next_steps"]
    assert "下周期提前拆任务" in draft["strengthen"]
    assert draft["gaps"][0]["question"] == "缺少运行结果，有本周运行吗？"
    # Explicit user statement preserved, and never silently rewritten by a later turn.
    assert any("我做了接口也补了测试" in s for s in draft["statements"])
    markdown = result["review"]["markdown"]
    assert "## 意图" in markdown and "交付接口并补测试" in markdown
    assert "## 下一步" in markdown and "补测试用例" in markdown
    # Same review id / single draft state.
    review = await reviews.get_review_for_period(
        database, period["id"], actor=admin, owner_id=admin.id
    )
    assert review["id"] == started["review"]["id"]
    assert len((review["ai_meta"] or {})["review_chat"]["messages"]) >= 3

    # Supplement material enters materials + AI context immediately (no AI call).
    calls_before = len(provider.calls)
    supp = await review_chat.add_supplement(
        database,
        period["id"],
        title="补充项目",
        text="另外读了文档",
        config=None,
        gateway=gateway,
        actor=admin,
    )
    assert len(provider.calls) == calls_before
    assert supp["supplement"]["title"] == "补充项目"
    view = await review_chat.build_review_view(
        database,
        period=period,
        owner_id=admin.id,
        config=None,
        can_write=True,
        gateway=gateway,
        actor=admin,
    )
    cat_keys = [cat["key"] for cat in view["materials"]["categories"]]
    assert "supplements" in cat_keys
    assert "补充项目" in view["draft_markdown"]


async def test_custom_philosophy_titles_and_boundary(database, config) -> None:
    admin, _bob = await _actors(database)
    period = await _period(database, admin, "week", "2026-W51")
    # Saving settings affects only the NEXT new review.
    provider = MockProvider(
        [
            _payload(
                "默认草稿",
                [
                    {"title": title, "content": f"{title}内容", "sources": []}
                    for title in review_philosophy.DEFAULT_PHILOSOPHY
                ],
            ),
            _payload(
                "自定义草稿",
                [{"title": "成果", "content": "自定义内容", "sources": []}],
            ),
        ]
    )
    gateway = _gateway(database, provider)
    await review_chat.start_or_resume(
        database, period["id"], gateway=gateway, config=config, actor=admin
    )
    saved = review_philosophy.save_philosophy(
        config, [{"title": "回顾"}, {"title": "成果"}, {"title": "下一步"}]
    )
    assert [item["title"] for item in saved] == ["回顾", "成果", "下一步"]
    # Current in-progress review keeps its original philosophy; save inserts no message.
    review = await reviews.get_review_for_period(
        database, period["id"], actor=admin, owner_id=admin.id
    )
    messages_before = list(review["ai_meta"]["review_chat"]["messages"])
    state_before = review["ai_meta"]["review_chat"]["draft"]["sections"]
    assert [s["title"] for s in state_before] == list(review_philosophy.DEFAULT_PHILOSOPHY)
    assert len(messages_before) == 1
    # Next week's review uses the new philosophy, and custom titles in AI output
    # flow into draft + Markdown even if AI returns an unknown title.
    other = await _period(database, admin, "week", "2026-W52")
    started = await review_chat.start_or_resume(
        database, other["id"], gateway=gateway, config=config, actor=admin
    )
    assert [s["title"] for s in started["state"]["draft"]["sections"]] == [
        "回顾",
        "成果",
        "下一步",
    ]
    assert "自定义内容" in started["review"]["markdown"]
    assert "## 回顾" in started["review"]["markdown"]


async def test_view_switch_no_ai_and_markdown_only_end(database) -> None:
    admin, _bob = await _actors(database)
    period = await _period(database, admin, "week", "2026-W51")
    provider = MockProvider(
        [
            _payload(
                "草稿",
                [
                    {"title": "意图", "content": "目标", "sources": ["card_1"]},
                    {"title": "下一步", "content": "- 写周报", "sources": []},
                ],
            )
        ]
    )
    gateway = _gateway(database, provider)
    await review_chat.start_or_resume(
        database, period["id"], gateway=gateway, config=None, actor=admin
    )
    calls = len(provider.calls)
    # Card and Markdown views come from the same state, no AI call on render.
    card_view = await review_chat.build_review_view(
        database,
        period=period,
        owner_id=admin.id,
        config=None,
        can_write=False,
        gateway=gateway,
        actor=admin,
    )
    md_view = await review_chat.build_review_view(
        database,
        period=period,
        owner_id=admin.id,
        config=None,
        can_write=False,
        gateway=gateway,
        actor=admin,
    )
    assert len(provider.calls) == calls
    assert card_view["draft_markdown"] == md_view["draft_markdown"]
    assert "## 意图" in card_view["draft_markdown"]
    assert card_view["draft"]["sections"] == md_view["draft"]["sections"]

    # End review keeps the exact same Markdown (no view switch in final state).
    ended = await review_chat.end_review(
        database, period["id"], config=None, gateway=gateway, actor=admin
    )
    assert ended["markdown"] == card_view["draft_markdown"]
    assert ended["state"]["ended"] is True
    # Continue returns to draft still using the same Markdown.
    continued = await review_chat.continue_review(database, period["id"], actor=admin)
    assert continued["state"]["ended"] is False
    # End again then confirm: review.markdown is the authoritative single result.
    await review_chat.end_review(database, period["id"], config=None, gateway=gateway, actor=admin)
    confirmed = await review_chat.confirm_review_with_candidates(
        database, period["id"], selected_keys=[], actor=admin
    )
    assert confirmed["review"]["status"] == "confirmed"
    assert confirmed["review"]["markdown"] == card_view["draft_markdown"]
    assert len(provider.calls) == calls


async def test_confirm_candidates_idempotent_source_and_strengthen(database) -> None:
    admin, _bob = await _actors(database)
    period = await _period(database, admin, "week", "2026-W51")  # next week W52
    provider = MockProvider(
        [
            _payload(
                "草稿",
                [
                    {"title": "意图", "content": "意图", "sources": []},
                    {"title": "下一步", "content": "- 写周报\n- 补测试", "sources": []},
                ],
                next_steps=["写周报", "补测试"],
                strengthen=["下周期提前规划"],
                gaps=[{"question": "缺运行记录？", "sources": []}],
            )
        ]
    )
    gateway = _gateway(database, provider)
    await review_chat.start_or_resume(
        database, period["id"], gateway=gateway, config=None, actor=admin
    )
    # Gap marked next_cycle is preserved into candidates.
    state = (
        await reviews.get_review_for_period(database, period["id"], actor=admin, owner_id=admin.id)
    )["ai_meta"]["review_chat"]
    assert state["draft"]["gaps"]
    resolved = await review_chat.resolve_gap(
        database, period["id"], index=0, action="next_cycle", actor=admin
    )
    assert "缺运行记录？" in resolved["draft"]["strengthen"]
    ended = await review_chat.end_review(
        database, period["id"], config=None, gateway=gateway, actor=admin
    )
    candidates = ended["state"]["next_candidates"]
    kinds = {c["kind"] for c in candidates}
    assert "strengthen" in kinds and "next" in kinds
    next_keys = [
        c["key"] for c in candidates if c["kind"] == "next" and c["text"] in ("写周报", "补测试")
    ]
    assert len(next_keys) == 2

    # Confirm selecting only one next-step candidate (+ the strengthen item).
    selected = next_keys[:1] + [c["key"] for c in candidates if c["kind"] == "strengthen"]
    first = await review_chat.confirm_review_with_candidates(
        database, period["id"], selected_keys=selected, actor=admin
    )
    assert first["review"]["status"] == "confirmed"
    created = first["created_entries"]
    assert [entry["text"] for entry in created] == ["写周报", "缺运行记录？"]
    entries = await planner.list_entries_between(
        database,
        owner_id=admin.id,
        start_date=date(2026, 12, 21),
        end_date=date(2026, 12, 27),
    )
    assert len(entries) == 2
    for entry in entries:
        source = entry["source"]
        assert source["type"] == "review"
        assert source["review_id"] == first["review"]["id"]
        assert source["review_kind"] == "week"
        assert source["review_key"] == "2026-W51"
        assert source["section"] == "下一步"
        assert source["candidate_key"]
    # Card is editable (date/tag/content) via normal planner service.
    moved = await planner.update_entry(
        database,
        entries[0]["id"],
        entry_date="2026-12-23",
        tag="life",
        start_time=None,
        end_time=None,
        content="修改后的下一步",
        actor=admin,
    )
    assert moved["tag"] == "life" and moved["content"] == "修改后的下一步"

    # Repeated confirm does not duplicate cards.
    again = await review_chat.confirm_review_with_candidates(
        database, period["id"], selected_keys=selected, actor=admin
    )
    assert again["created_entries"] == []
    entries_after = await planner.list_entries_between(
        database,
        owner_id=admin.id,
        start_date=date(2026, 12, 21),
        end_date=date(2026, 12, 27),
    )
    assert len(entries_after) == 2

    # Even if a card is moved out of next week, idempotent lookup by source keeps it unique.
    other = await review_chat.confirm_review_with_candidates(
        database, period["id"], selected_keys=next_keys, actor=admin
    )
    assert other["created_entries"] == []
    all_entries = [
        entry
        for entry in await planner.list_entries_between(
            database,
            owner_id=admin.id,
            start_date=date(2026, 12, 14),
            end_date=date(2027, 1, 10),
        )
    ]
    assert len(all_entries) == 2


async def test_permissions_owner_isolation_readonly_and_ai_space(database) -> None:
    admin, bob = await _actors(database)
    period = await _period(database, admin, "week", "2026-W51")
    # Bob cannot start/send/confirm admin's review.
    with pytest.raises(NotFoundError):
        await review_chat.start_or_resume(
            database, period["id"], gateway=None, config=None, actor=bob
        )
    # Create an AI space owned by admin? Simulate a read-only agent space via a
    # human-created agent account and a review owned by the agent.
    database_admin = await access.ensure_default_admin(database)
    agent = await auth.create_user(
        database, name="agent-r", user_type="agent", created_by=database_admin.id
    )
    agent_actor = auth.auth_user(await auth.get_user(database, agent["id"]))
    agent_period = await _period(database, agent_actor, "week", "2026-W51")
    agent_review = await reviews.get_or_create_review(
        database, agent_period["id"], actor=agent_actor
    )
    await reviews.save_review(
        database, agent_review["id"], actor=agent_actor, fields={"output_text": "AI 空间旧内容"}
    )
    # Human creator can read but not write into the AI space review.
    await review_chat.build_review_view(
        database,
        period=agent_period,
        owner_id=agent_actor.id,
        config=None,
        can_write=False,
        actor=database_admin,
    )
    with pytest.raises(ForbiddenError):
        await review_chat.start_or_resume(
            database,
            agent_period["id"],
            gateway=None,
            config=None,
            actor=database_admin,
            owner_id=agent_actor.id,
        )
    with pytest.raises(ForbiddenError):
        await review_chat.send_message(
            database,
            agent_period["id"],
            "越权写入",
            gateway=None,
            config=None,
            actor=database_admin,
            owner_id=agent_actor.id,
        )


async def test_legacy_confirmed_review_markdown_readable(database) -> None:
    admin, _bob = await _actors(database)
    period = await _period(database, admin, "week", "2026-W48")
    review = await reviews.get_or_create_review(database, period["id"], actor=admin)
    await reviews.save_review(
        database,
        review["id"],
        actor=admin,
        fields={
            "intent": "旧意图",
            "input_summary": "旧输入",
            "output_text": "旧输出内容",
            "change_did": "旧做了",
            "change_self": "旧反思",
            "next_steps": "旧下一步",
        },
    )
    confirmed = await reviews.confirm_review(database, review["id"], actor=admin)
    assert confirmed["markdown"] == ""
    md = review_chat.effective_review_markdown(confirmed)
    assert "## 意图" in md and "旧输出内容" in md and "## 下一步" in md
    view = await review_chat.build_review_view(
        database,
        period=period,
        owner_id=admin.id,
        config=None,
        can_write=False,
        actor=admin,
    )
    assert "旧输出内容" in view["draft_markdown"]


async def test_rule_fallback_and_empty_message_validation(database) -> None:
    admin, _bob = await _actors(database)
    period = await _period(database, admin, "week", "2026-W50")
    # No AI gateway: deterministic rule draft still produces the philosophy sections.
    started = await review_chat.start_or_resume(
        database, period["id"], gateway=None, config=None, actor=admin
    )
    assert [s["title"] for s in started["state"]["draft"]["sections"]] == list(
        review_philosophy.DEFAULT_PHILOSOPHY
    )
    assert started["state"]["draft"]["gaps"]
    with pytest.raises(ValidationError):
        await review_chat.send_message(
            database, period["id"], "   ", gateway=None, config=None, actor=admin
        )
