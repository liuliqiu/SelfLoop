"""Issue #26: date context, read-only card/summary/file tools, overview, no 600 cut.

All model responses are scripted via MockProvider / fake providers.  No real AI
provider is called.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, date, datetime
from typing import Any

import pytest
import pytest_asyncio

from task_center.ai_gateway import AIGateway
from task_center.config import AiConfig
from task_center.services import (
    access,
    ai_tool_audit,
    assistant,
    auth,
    captures,
    delivery,
    planner,
    planner_summaries,
    requests,
)
from task_center.services.date_range import (
    build_date_context,
    format_date_context,
    parse_date_range,
)
from task_center.storage.db import Database
from task_center.storage.models import AgentRequest, Run, Script
from task_center.tool_registry import (
    PERMISSION_READ,
    PERMISSION_WRITE,
    reset_tool_registry,
)


@pytest_asyncio.fixture
async def database(config):
    db = await Database.open(config)
    try:
        yield db
    finally:
        await db.close()


@pytest_asyncio.fixture
async def actors(database):
    admin = await access.ensure_default_admin(database)
    bob_row = await auth.create_user(database, name="bob", password="pw-bob")
    bob = auth.auth_user(await auth.get_user(database, bob_row["id"]))
    return admin, bob


@pytest.fixture(autouse=True)
def _clean_registry():
    reset_tool_registry()
    yield
    reset_tool_registry()


def _ctx(database, actor, config, *, owner_id=None):
    return {
        "db": database,
        "actor": actor,
        "owner_id": owner_id or actor.id,
        "config": config,
        "ai_config": config.ai,
    }


def _ai_config(**overrides: Any) -> AiConfig:
    values: dict[str, Any] = {
        "enabled": True,
        "provider": "mock",
        "model": "mock-model",
        "budget_usd": 10.0,
        "rate_limit_per_minute": 120,
    }
    values.update(overrides)
    return AiConfig(**values)


def _json(data: dict[str, Any]) -> str:
    return json.dumps(data, ensure_ascii=False)


class RecordingProvider:
    name = "mock"

    def __init__(self, responses: list[Any]) -> None:
        self._responses = list(responses)
        self.requests: list[Any] = []

    async def complete(self, request: Any) -> Any:
        from task_center.ai_provider import AIResponse

        self.requests.append(request)
        text = self._responses.pop(0)
        return AIResponse(text=text, model=request.model, provider="mock")


def _gateway(db, responses: list[Any]):
    provider = RecordingProvider(responses)
    gateway = AIGateway(_ai_config(), db=db, provider_factory=lambda _profile: provider)
    return gateway, provider


async def _insert_run(database, owner_id: str, *, run_id: str, created_at: str) -> None:
    script_id = f"s_{run_id}"
    async with database.write_lock, database.session() as session:
        session.add(
            Script(
                id=script_id,
                owner_id=owner_id,
                actor_id=owner_id,
                name=f"demo-{run_id}",
                description="",
                executable="python",
                argv_template=[],
                params=[],
                cwd="/tmp",
                timeout_seconds=60,
                version=1,
                source_command="",
                warnings=[],
                created_at="2026-01-01T00:00:00+00:00",
                updated_at="2026-01-01T00:00:00+00:00",
            )
        )
        await session.flush()
        session.add(
            Run(
                id=run_id,
                owner_id=owner_id,
                actor_id=owner_id,
                script_id=script_id,
                script_version=1,
                script_name="demo",
                params={"secret_param": "do-not-leak"},
                definition={},
                argv=["python", "secret_arg"],
                command_preview="python secret_arg",
                cwd="/tmp",
                status="success",
                created_at=created_at,
                summary_text="run summary text",
            )
        )
        await session.commit()


async def _insert_request(database, admin, target_id: str, *, req_id: str, created_at: str):
    async with database.write_lock, database.session() as session:
        session.add(
            AgentRequest(
                id=req_id,
                from_user_id=admin.id,
                to_user_id=target_id,
                actor_id=admin.id,
                instruction="please do something",
                attachments=[],
                status="pending",
                result_ref=None,
                message="",
                created_at=created_at,
                updated_at=created_at,
                finished_at=None,
            )
        )
        await session.commit()


# ---------------------------------------------------------------------------
# 1. Date context


def test_date_context_local_vs_utc_cross_day() -> None:
    # 2026-12-20 16:30 UTC == 2026-12-21 00:30 Asia/Shanghai (Monday).
    moment = datetime(2026, 12, 20, 16, 30, tzinfo=UTC)
    ctx = build_date_context("Asia/Shanghai", now=moment)
    assert ctx["local_date"] == "2026-12-21"
    assert ctx["utc_date"] == "2026-12-20"
    assert ctx["weekday"] == "周一"
    assert ctx["iso_week"] == "2026-W52"
    assert ctx["week_start"] == "2026-12-21"
    assert ctx["week_end"] == "2026-12-27"
    assert ctx["recent7_start"] == "2026-12-15"
    assert ctx["recent7_end"] == "2026-12-21"
    assert ctx["timezone"] == "Asia/Shanghai"
    assert "2026-12-21T00:30:00+08:00" in ctx["now_local"]
    text = format_date_context(ctx)
    assert "2026-12-21 周一" in text
    assert "2026-W52" in text
    assert "2026-12-15 ~ 2026-12-21" in text
    assert "2026-12-20" in text  # UTC date noted


def test_date_context_uses_configured_timezone() -> None:
    moment = datetime(2026, 12, 20, 23, 30, tzinfo=UTC)  # still Dec 20 in UTC
    utc_ctx = build_date_context("UTC", now=moment)
    assert utc_ctx["local_date"] == "2026-12-20"
    assert utc_ctx["weekday"] == "周日"
    assert utc_ctx["week_start"] == "2026-12-14"
    assert utc_ctx["week_end"] == "2026-12-20"
    assert utc_ctx["recent7_start"] == "2026-12-14"
    assert utc_ctx["recent7_end"] == "2026-12-20"
    shanghai = build_date_context("Asia/Shanghai", now=moment)
    assert shanghai["local_date"] == "2026-12-21"
    assert shanghai["iso_week"] == "2026-W52"
    assert shanghai["week_start"] == "2026-12-21"


async def test_run_turn_prompt_contains_fixed_date_context(database, config, actors) -> None:
    admin, _bob = actors
    fixed = datetime(2026, 12, 20, 16, 30, tzinfo=UTC)
    gateway, provider = _gateway(
        database,
        [
            _json({"tool_calls": [{"name": "list_periods", "arguments": {}}]}),
            _json({"answer": "（范围：2026-12-15 ~ 2026-12-21）本周活动"}),
        ],
    )
    result = await assistant.run_turn(
        database, config, admin, "我最近一周做了些什么？", gateway=gateway, now=fixed
    )
    assert result["ok"]
    assert len(provider.requests) == 2
    first_user = provider.requests[0].user
    second_user = provider.requests[1].user
    for prompt in (first_user, second_user):
        assert "日期上下文" in prompt
        assert "2026-12-21 周一" in prompt
        assert "2026-W52" in prompt
        assert "2026-12-21 ~ 2026-12-27" in prompt
        assert "2026-12-15 ~ 2026-12-21" in prompt
        assert "Asia/Shanghai" in prompt
    # Context is fixed within the same turn (identical date block on both steps).
    assert first_user.split("## 工具与步数")[0] == second_user.split("## 工具与步数")[0]
    # Relative time rules live in the system prompt.
    system = provider.requests[0].system
    assert "本周 / 上周" in system
    assert "最近一周 / 过去一周" in system
    assert "起止日期" in system
    assert "get_activity_overview" in system


# ---------------------------------------------------------------------------
# 2. Date filtering


async def test_date_range_parsing_errors() -> None:
    assert parse_date_range("2026-12-01", "2026-12-01") == (date(2026, 12, 1), date(2026, 12, 1))
    from task_center.errors import ValidationError

    with pytest.raises(ValidationError) as invalid:
        parse_date_range("2026-13-40", None)
    assert invalid.value.code == "invalid_date"
    with pytest.raises(ValidationError) as inverted:
        parse_date_range("2026-12-10", "2026-12-01")
    assert inverted.value.code == "invalid_date_range"


async def test_captures_date_filter_boundary_timezone_and_errors(database, actors, config) -> None:
    admin, _bob = actors
    registry = reset_tool_registry()
    ctx = _ctx(database, admin, config)
    # 2026-12-20 16:30 UTC == 2026-12-21 00:30 Asia/Shanghai (local Dec 21).
    await captures.create_capture(
        database, title="late-night", occurred_at="2026-12-20T16:30:00+00:00", actor=admin
    )
    await captures.create_capture(
        database, title="morning", occurred_at="2026-12-21T03:00:00+00:00", actor=admin
    )
    await captures.create_capture(
        database, title="prev-day", occurred_at="2026-12-19T15:59:59+00:00", actor=admin
    )

    # Inclusive local-date range; only Dec 21 local captures.
    result = await registry.execute(
        "get_captures",
        {"start_date": "2026-12-21", "end_date": "2026-12-21"},
        context=ctx,
    )
    assert result.ok
    assert sorted(item["title"] for item in result.result["items"]) == ["late-night", "morning"]
    assert result.result["total"] == 2
    assert result.result["returned"] == 2
    assert result.result["has_more"] is False
    assert {item["date"] for item in result.result["items"]} == {"2026-12-21"}
    # Same UTC timestamps in UTC timezone: Dec 20 local boundary.
    utc_config = config.__class__(**{**config.__dict__, "timezone": "UTC"})
    utc_result = await registry.execute(
        "get_captures",
        {"start_date": "2026-12-20", "end_date": "2026-12-20"},
        context=_ctx(database, admin, utc_config),
    )
    assert utc_result.ok
    assert [item["title"] for item in utc_result.result["items"]] == ["late-night"]

    # Invalid date and inverted range -> structured invalid_args.
    bad = await registry.execute("get_captures", {"start_date": "2026/12/21"}, context=ctx)
    assert not bad.ok and bad.status == "invalid_args"
    assert "invalid_date" in bad.error
    inverted = await registry.execute(
        "get_captures", {"start_date": "2026-12-22", "end_date": "2026-12-21"}, context=ctx
    )
    assert not inverted.ok and inverted.status == "invalid_args"
    assert "invalid_date_range" in inverted.error
    # A legal range is accepted by the schema (no additionalProperties rejection).
    legal = await registry.execute(
        "get_captures", {"start_date": "2026-12-01", "end_date": "2026-12-31"}, context=ctx
    )
    assert legal.ok


async def test_runs_date_filter_and_pagination(database, actors, config) -> None:
    admin, _bob = actors
    registry = reset_tool_registry()
    ctx = _ctx(database, admin, config)
    # Local Dec 21 for Asia/Shanghai (UTC Dec 20 evening).
    await _insert_run(database, admin.id, run_id="r_in", created_at="2026-12-20T17:00:00+00:00")
    await _insert_run(database, admin.id, run_id="r_out", created_at="2026-12-20T15:00:00+00:00")
    result = await registry.execute(
        "get_recent_runs",
        {"start_date": "2026-12-21", "end_date": "2026-12-21", "limit": 1},
        context=ctx,
    )
    assert result.ok
    assert [item["id"] for item in result.result["items"]] == ["r_in"]
    assert result.result["total"] == 1
    assert "params" not in result.result["items"][0]
    assert "argv" not in result.result["items"][0]
    no_range = await registry.execute("get_recent_runs", {"limit": 10}, context=ctx)
    assert no_range.result["total"] == 2
    bad = await registry.execute(
        "get_recent_runs", {"start_date": "2026-12-31", "end_date": "2026-12-01"}, context=ctx
    )
    assert not bad.ok and bad.status == "invalid_args"


async def test_cards_list_detail_filter_pagination_and_isolation(database, actors, config) -> None:
    admin, bob = actors
    registry = reset_tool_registry()
    ctx = _ctx(database, admin, config)
    long_content = "长卡片正文-" + ("甲乙丙丁" * 40)
    first = await planner.create_entry(
        database,
        entry_date="2026-12-21",
        tag="work/项目A",
        start_time="09:00",
        end_time="10:00",
        content=long_content,
        actor=admin,
    )
    second = await planner.create_entry(
        database,
        entry_date="2026-12-22",
        tag="life/运动",
        start_time=None,
        end_time=None,
        content="跑步五公里",
        actor=admin,
    )
    await planner.create_entry(
        database,
        entry_date="2026-12-10",
        tag="work",
        start_time=None,
        end_time=None,
        content="范围外",
        actor=admin,
    )
    await planner.create_entry(
        database,
        entry_date="2026-12-21",
        tag="work",
        start_time=None,
        end_time=None,
        content="bob 的卡片",
        actor=bob,
    )

    listed = await registry.execute(
        "list_cards",
        {"start_date": "2026-12-21", "end_date": "2026-12-22", "limit": 1, "offset": 0},
        context=ctx,
    )
    assert listed.ok
    assert listed.result["total"] == 2
    assert listed.result["returned"] == 1
    assert listed.result["has_more"] is True
    assert listed.result["next_offset"] == 1
    assert listed.result["items"][0]["id"] == second["id"]
    assert "content" not in listed.result["items"][0]
    page2 = await registry.execute(
        "list_cards",
        {"start_date": "2026-12-21", "end_date": "2026-12-22", "limit": 1, "offset": 1},
        context=ctx,
    )
    assert page2.result["items"][0]["id"] == first["id"]
    assert page2.result["has_more"] is False

    tagged = await registry.execute(
        "list_cards",
        {"start_date": "2026-12-21", "end_date": "2026-12-22", "tag": "work"},
        context=ctx,
    )
    assert [item["id"] for item in tagged.result["items"]] == [first["id"]]
    super_tag = await registry.execute(
        "list_cards",
        {"start_date": "2026-12-21", "end_date": "2026-12-22", "tag": "work/项目A"},
        context=ctx,
    )
    assert super_tag.result["total"] == 1
    empty_tag = await registry.execute(
        "list_cards",
        {"start_date": "2026-12-21", "end_date": "2026-12-22", "tag": "life/不存在"},
        context=ctx,
    )
    assert empty_tag.result["total"] == 0

    # Detail returns full content in slices with explicit continuation.
    first_part = await registry.execute(
        "get_card", {"card_id": first["id"], "limit": 100}, context=ctx
    )
    assert first_part.ok
    assert first_part.result["returned_chars"] == 100
    assert first_part.result["has_more"] is True
    assert first_part.result["next_offset"] == 100
    rest = await registry.execute(
        "get_card",
        {"card_id": first["id"], "offset": first_part.result["next_offset"], "limit": 5000},
        context=ctx,
    )
    assert first_part.result["content"] + rest.result["content"] == long_content
    assert rest.result["has_more"] is False
    assert rest.result["route"].startswith("/planner?week=")

    # Bob cannot read admin's card by forged id.
    forged = await registry.execute(
        "get_card", {"card_id": first["id"]}, context=_ctx(database, bob, config)
    )
    assert not forged.ok and forged.status == "error"
    assert "NotFound" in forged.error
    missing = await registry.execute("get_card", {"card_id": "pe_missing"}, context=ctx)
    assert not missing.ok


async def test_summaries_overlap_list_detail_parent_child_and_isolation(
    database, actors, config
) -> None:
    admin, bob = actors
    registry = reset_tool_registry()
    ctx = _ctx(database, admin, config)
    # Weekly summaries (rules generation, no AI).
    for day in ("2026-12-07", "2026-12-14"):
        await planner.create_entry(
            database,
            entry_date=day,
            tag="work",
            start_time=None,
            end_time=None,
            content=f"任务 {day}",
            actor=admin,
        )
    week1 = await planner_summaries.generate_weekly_summary(
        database, config, date(2026, 12, 7), actor=admin
    )
    week2 = await planner_summaries.generate_weekly_summary(
        database, config, date(2026, 12, 14), actor=admin
    )
    parent = await planner_summaries.create_parent_summary(
        database,
        config,
        str(week2["id"]),
        start_id=str(week1["id"]),
        end_id=str(week2["id"]),
        actor=admin,
    )

    # Dec 16 falls inside week2 only.
    listed = await registry.execute(
        "list_summaries",
        {"start_date": "2026-12-16", "end_date": "2026-12-16"},
        context=ctx,
    )
    assert listed.ok
    ids = [item["id"] for item in listed.result["items"]]
    assert str(week2["id"]) in ids
    assert str(week1["id"]) not in ids  # 2026-12-07..13 does not touch Dec 16
    for item in listed.result["items"]:
        assert "content" not in item
    # Overlap boundary: range ending on week1's start includes week1.
    boundary = await registry.execute(
        "list_summaries",
        {"start_date": "2026-12-13", "end_date": "2026-12-13"},
        context=ctx,
    )
    boundary_ids = [item["id"] for item in boundary.result["items"]]
    assert str(week1["id"]) in boundary_ids
    assert str(week2["id"]) not in boundary_ids
    # Parent overlaps range covering both weeks.
    wide = await registry.execute(
        "list_summaries",
        {"start_date": "2026-12-01", "end_date": "2026-12-31", "limit": 1, "offset": 0},
        context=ctx,
    )
    assert wide.result["total"] >= 3
    assert wide.result["has_more"] is True

    child_detail = await registry.execute(
        "get_summary", {"summary_id": str(week1["id"]), "limit": 50}, context=ctx
    )
    assert child_detail.ok
    assert child_detail.result["parent"]["id"] == str(parent["id"])
    assert child_detail.result["has_more"] is True
    rest = await registry.execute(
        "get_summary",
        {
            "summary_id": str(week1["id"]),
            "offset": child_detail.result["next_offset"],
            "limit": 20000,
        },
        context=ctx,
    )
    assert (child_detail.result["content"] + rest.result["content"]) == week1["content"]

    parent_detail = await registry.execute(
        "get_summary", {"summary_id": str(parent["id"])}, context=ctx
    )
    assert parent_detail.ok
    assert parent_detail.result["parent"] is None
    assert {child["id"] for child in parent_detail.result["children"]} == {
        str(week1["id"]),
        str(week2["id"]),
    }
    assert parent["content"] == parent_detail.result["content"]

    # Cross-owner forged summary id cannot be read by Bob.
    forged = await registry.execute(
        "get_summary", {"summary_id": str(week1["id"])}, context=_ctx(database, bob, config)
    )
    assert not forged.ok and forged.status == "error"


async def test_files_list_filter_read_and_owner_isolation(database, actors, config) -> None:
    admin, bob = actors
    registry = reset_tool_registry()
    admin_ctx = _ctx(database, admin, config)
    bob_ctx = _ctx(database, bob, config)

    radar = config.artifact_roots[0]
    radar.mkdir(parents=True, exist_ok=True)
    admin_doc = radar / "report.md"
    admin_doc.write_text("# 标题\n\n正文内容 HEX", encoding="utf-8")
    os.utime(admin_doc, (1766300000, 1766300000))  # 2025-12-21 UTC (inside range)
    admin_txt = radar / "notes.txt"
    admin_txt.write_text("note text", encoding="utf-8")
    os.utime(admin_txt, (1766400000, 1766400000))  # 2025-12-22 UTC
    (radar / "skip.bin").write_bytes(b"\x00\x01")
    secret = config.project_root / "secret.md"
    secret.write_text("top secret", encoding="utf-8")

    bob_dir = config.data_dir / "spaces" / bob.id / "uploads"
    bob_dir.mkdir(parents=True, exist_ok=True)
    bob_doc = bob_dir / "bob.md"
    bob_doc.write_text("bob private", encoding="utf-8")

    listed = await registry.execute("list_files", {"limit": 10}, context=admin_ctx)
    assert listed.ok
    names = {item["name"] for item in listed.result["items"]}
    assert {"report.md", "notes.txt"} <= names
    assert "skip.bin" not in names
    assert "bob.md" not in names
    assert listed.result["total"] == len(listed.result["items"])
    assert listed.result["returned"] == len(listed.result["items"])
    assert listed.result["has_more"] is False

    by_suffix = await registry.execute(
        "list_files", {"suffix": "md", "limit": 10}, context=admin_ctx
    )
    assert [item["name"] for item in by_suffix.result["items"]] == ["report.md"]
    searched = await registry.execute(
        "list_files", {"search": "notes", "limit": 10}, context=admin_ctx
    )
    assert [item["name"] for item in searched.result["items"]] == ["notes.txt"]
    # mtime date filter (UTC/local dates; times chosen at 2025-12-21 afternoon UTC).
    dated = await registry.execute(
        "list_files",
        {"start_date": "2025-12-21", "end_date": "2025-12-21", "limit": 10},
        context=admin_ctx,
    )
    assert [item["name"] for item in dated.result["items"]] == ["report.md"]
    paged = await registry.execute("list_files", {"limit": 1, "offset": 0}, context=admin_ctx)
    assert paged.result["returned"] == 1
    assert paged.result["has_more"] is True
    assert paged.result["next_offset"] == 1

    read = await registry.execute(
        "read_file", {"path": str(admin_doc), "offset": 0, "limit": 5}, context=admin_ctx
    )
    assert read.ok
    assert read.result["content"] == "# 标题\n"
    assert read.result["has_more"] is True
    assert read.result["next_offset"] == 5
    continuation = await registry.execute(
        "read_file",
        {"path": str(admin_doc), "offset": read.result["next_offset"], "limit": 1000},
        context=admin_ctx,
    )
    assert read.result["content"] + continuation.result["content"] == "# 标题\n\n正文内容 HEX"
    assert continuation.result["has_more"] is False

    # Outside allowed roots rejected.
    outside = await registry.execute("read_file", {"path": str(secret)}, context=admin_ctx)
    assert not outside.ok and outside.status == "error"
    bob_read = await registry.execute("read_file", {"path": str(bob_doc)}, context=bob_ctx)
    assert bob_read.ok and bob_read.result["content"] == "bob private"
    # Binary/unsupported body types yield a clear structured error.
    pdf = radar / "doc.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    binary = await registry.execute("read_file", {"path": str(pdf)}, context=admin_ctx)
    assert not binary.ok and binary.status == "invalid_args"


async def test_date_filter_on_requests_and_deliveries(database, actors, config) -> None:
    admin, _bob = actors
    registry = reset_tool_registry()
    ctx = _ctx(database, admin, config)
    agent = await requests.create_agent(database, actor=admin, name="ai-space")
    await _insert_request(
        database, admin, agent["id"], req_id="req_in", created_at="2026-12-20T17:00:00+00:00"
    )
    await _insert_request(
        database, admin, agent["id"], req_id="req_out", created_at="2026-12-10T17:00:00+00:00"
    )
    listed = await registry.execute(
        "list_requests",
        {"start_date": "2026-12-21", "end_date": "2026-12-21"},
        context=ctx,
    )
    assert listed.ok
    assert [item["id"] for item in listed.result["items"]] == ["req_in"]
    assert listed.result["total"] == 1
    bad = await registry.execute("list_requests", {"start_date": "bad"}, context=ctx)
    assert not bad.ok and bad.status == "invalid_args"

    result = await delivery.deliver(
        database,
        actor=admin,
        source_owner=admin.id,
        target_owner=agent["id"],
        source_ref={"table": "note", "id": "n1"},
        kind="note",
        title="delivered note",
        body="body",
    )
    assert result["delivery"]["id"]
    deliveries = await registry.execute("list_deliveries", {"limit": 5}, context=ctx)
    assert deliveries.ok
    assert deliveries.result["total"] >= 1
    assert "copies_total" in deliveries.result
    none = await registry.execute(
        "list_deliveries",
        {"start_date": "2020-01-01", "end_date": "2020-01-02"},
        context=ctx,
    )
    assert none.result["total"] == 0


# ---------------------------------------------------------------------------
# 3. Activity overview


async def test_activity_overview_counts_limits_and_no_bodies(database, actors, config) -> None:
    admin, _bob = actors
    registry = reset_tool_registry()
    ctx = _ctx(database, admin, config)
    # 7 cards on 2026-12-21 to exercise the max-5 cap.
    for index in range(7):
        await planner.create_entry(
            database,
            entry_date="2026-12-21",
            tag="work",
            start_time=None,
            end_time=None,
            content=f"卡片 {index} " + "内容" * 80,
            actor=admin,
        )
    await planner.create_entry(
        database,
        entry_date="2026-12-10",
        tag="work",
        start_time=None,
        end_time=None,
        content="范围外卡片",
        actor=admin,
    )
    for index in range(3):
        await captures.create_capture(
            database,
            title=f"cap {index}",
            body=("开头可摘要" + "正文" * 100 + "SECRET_TAIL"),
            occurred_at="2026-12-21T03:00:00+00:00",
            actor=admin,
        )
    await _insert_run(
        database, admin.id, run_id="r_overview", created_at="2026-12-20T17:00:00+00:00"
    )

    # Direct tool test with fixed turn date context to avoid wall-clock dependency.
    from task_center.services.date_range import build_date_context

    fixed_ctx = dict(ctx)
    fixed_ctx["date_context"] = build_date_context(
        config.timezone, now=datetime(2026, 12, 21, 2, 0, tzinfo=UTC)
    )
    overview = await registry.execute(
        "get_activity_overview",
        {"start_date": "2026-12-21", "end_date": "2026-12-21"},
        context=fixed_ctx,
    )
    assert overview.ok
    data = overview.result
    assert data["timezone"] == "Asia/Shanghai"
    assert data["start_date"] == "2026-12-21"
    assert data["end_date"] == "2026-12-21"
    assert set(data["totals"]) == {
        "cards",
        "summaries",
        "captures",
        "runs",
        "requests",
        "deliveries",
        "files",
    }
    cards = data["categories"]["cards"]
    assert cards["total"] == 7
    assert cards["returned"] == 5
    assert cards["has_more"] is True
    assert cards["remaining"] == 2
    assert len(cards["items"]) == 5
    assert cards["list_tool"] == "list_cards"
    for item in cards["items"]:
        assert set(item) >= {"id", "date", "summary", "route", "path"}
        assert len(item["summary"]) <= 130
    for item in data["categories"]["captures"]["items"]:
        assert len(item["summary"]) <= 130
    serialized = json.dumps(data, ensure_ascii=False)
    assert "SECRET_TAIL" not in serialized  # full body not included
    assert len(serialized) < 12000
    assert "do-not-leak" not in json.dumps(data, ensure_ascii=False)
    assert "secret_arg" not in json.dumps(data, ensure_ascii=False)
    assert data["totals"]["captures"] == 3
    assert data["totals"]["runs"] == 1
    assert data["categories"]["runs"]["items"][0]["id"] == "r_overview"

    # Range defaults to the last 7 natural days of the turn's date context.
    default_range = await registry.execute("get_activity_overview", {}, context=fixed_ctx)
    assert default_range.ok
    assert default_range.result["start_date"] == "2026-12-15"
    assert default_range.result["end_date"] == "2026-12-21"
    assert default_range.result["totals"]["cards"] == 7  # Dec 10 card excluded

    inverted = await registry.execute(
        "get_activity_overview",
        {"start_date": "2026-12-22", "end_date": "2026-12-21"},
        context=fixed_ctx,
    )
    assert not inverted.ok and inverted.status == "invalid_args"


# ---------------------------------------------------------------------------
# 4. No 600 char truncated/preview in model input


async def test_no_600_char_preview_envelope_in_next_model_input(database, config, actors) -> None:
    admin, _bob = actors
    registry = reset_tool_registry()

    # A large list result (> 12000 chars) returns a complete structured envelope.
    async def big_tool(_context: dict[str, Any] | None = None) -> dict[str, Any]:
        return {
            "items": [{"id": f"item-{index}", "text": "x" * 200} for index in range(80)],
            "total": 80,
            "returned": 80,
            "has_more": False,
        }

    registry.register_tool(
        "big_read",
        "big result read tool",
        {"type": "object", "properties": {}, "additionalProperties": False},
        big_tool,
        permission=PERMISSION_READ,
        source="kernel",
    )

    class SmallToolProvider:
        name = "mock"

        def __init__(self) -> None:
            self._responses = [
                _json({"tool_calls": [{"name": "big_read", "arguments": {}}]}),
                _json({"answer": "done"}),
            ]
            self.requests: list[Any] = []

        async def complete(self, request: Any) -> Any:
            from task_center.ai_provider import AIResponse

            self.requests.append(request)
            return AIResponse(text=self._responses.pop(0), model=request.model, provider="mock")

    provider = SmallToolProvider()
    gateway = AIGateway(_ai_config(), db=database, provider_factory=lambda _p: provider)
    result = await assistant.run_turn(database, config, admin, "大结果", gateway=gateway)
    assert result["ok"]
    second_prompt = provider.requests[1].user
    assert '"truncated": true' not in second_prompt
    assert '"truncated":true' not in second_prompt
    assert "oversized_result" in second_prompt
    assert "result_keys" in second_prompt
    assert "items" in second_prompt
    # Stored/UI tool record keeps a display summary only.
    stored_tool = result["tools"][0]
    assert stored_tool["name"] == "big_read"
    assert stored_tool["status"] == "ok"

    # Long list from a real tool stays structural (< budget) with has_more.
    for index in range(12):
        await captures.create_capture(database, title=f"cap-{index}", body="b" * 100, actor=admin)
    provider2 = SmallToolProvider()
    provider2._responses = [
        _json({"tool_calls": [{"name": "get_captures", "arguments": {"limit": 5}}]}),
        _json({"answer": "done"}),
    ]
    gateway2 = AIGateway(_ai_config(), db=database, provider_factory=lambda _p: provider2)
    result2 = await assistant.run_turn(database, config, admin, "捕获列表", gateway=gateway2)
    assert result2["ok"]
    second2 = provider2.requests[1].user
    assert '"truncated": true' not in second2
    assert "has_more" in second2
    assert '"total": 12' in second2 or '"total":12' in second2
    assert '"returned": 5' in second2 or '"returned":5' in second2

    # _model_tool_result: small payload untouched, huge payload structured.
    small = {"items": [1, 2], "total": 2}
    assert assistant._model_tool_result(small) == small
    huge = {"items": ["y" * 500] * 40}
    envelope = assistant._model_tool_result(huge)
    assert envelope["oversized_result"] is True
    assert envelope["message"]
    assert envelope["result_keys"] == ["items"]


# ---------------------------------------------------------------------------
# 5. Plugin read tools enter the assistant loop


async def test_plugin_read_tool_allowed_and_write_tool_rejected(database, config, actors) -> None:
    admin, _bob = actors
    registry = reset_tool_registry()
    seen_context: list[dict[str, Any]] = []

    async def plugin_read(_context: dict[str, Any] | None = None) -> dict[str, Any]:
        context = _context or {}
        seen_context.append(context)
        return {"plugin": "ai-demo", "owner_id": context.get("owner_id"), "value": 42}

    async def plugin_write(**kwargs: Any) -> dict[str, Any]:
        return {"should": "never run"}

    registry.register_tool(
        "demo.read",
        "plugin read tool",
        {"type": "object", "properties": {}, "additionalProperties": False},
        plugin_read,
        permission=PERMISSION_READ,
        source="plugin:ai-demo",
        overwrite=True,
    )
    registry.register_tool(
        "demo.write",
        "plugin write tool",
        {"type": "object", "properties": {}, "additionalProperties": False},
        plugin_write,
        permission=PERMISSION_WRITE,
        source="plugin:ai-demo",
        overwrite=True,
    )
    allowed = assistant._allowed_read_tools(registry)
    assert "demo.read" in allowed
    assert "demo.write" not in allowed
    assert "create_capture" not in allowed
    assert "get_activity_overview" in allowed

    gateway, provider = _gateway(
        database,
        [
            _json(
                {
                    "tool_calls": [
                        {"name": "demo.read", "arguments": {}},
                        {"name": "demo.write", "arguments": {}},
                    ]
                }
            ),
            _json({"answer": "插件只读工具已执行"}),
        ],
    )
    result = await assistant.run_turn(database, config, admin, "调用插件工具", gateway=gateway)
    assert result["ok"]
    by_name = {tool["name"]: tool for tool in result["tools"]}
    assert by_name["demo.read"]["status"] == "ok"
    assert by_name["demo.read"]["ok"] is True
    assert by_name["demo.write"]["status"] == "rejected"
    assert by_name["demo.write"]["ok"] is False
    # Tool receives current owner context, and the second step saw the result.
    assert seen_context and seen_context[0]["owner_id"] == admin.id
    assert "demo.read" in provider.requests[1].user
    assert "42" in provider.requests[1].user
    # Per-tool audit rows recorded for both calls (owner scoped).
    rows = await ai_tool_audit.list_tool_invocations(database, actor=admin, owner_id=admin.id)
    assert {(row["tool"], row["status"]) for row in rows} >= {
        ("demo.read", "ok"),
        ("demo.write", "rejected"),
    }
