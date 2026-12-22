from __future__ import annotations

import pytest
import pytest_asyncio

from task_center.errors import NotFoundError, ValidationError
from task_center.services import access, auth, captures, periods
from task_center.storage.db import Database


@pytest_asyncio.fixture
async def database(config):
    db = await Database.open(config)
    try:
        yield db
    finally:
        await db.close()


async def _actors(database):
    admin = await access.ensure_default_admin(database)
    bob_row = await auth.create_user(database, name="bob", password="pw-bob")
    bob = auth.auth_user(await auth.get_user(database, bob_row["id"]))
    return admin, bob


async def test_capture_crud_inbox_filters_and_owner_isolation(database) -> None:
    admin, bob = await _actors(database)
    first = await captures.create_capture(
        database, title="想法", body="记录一下", source="manual", actor=admin
    )
    assert first["status"] == "inbox"
    link_cap = await captures.create_capture(
        database,
        source="link",
        link="https://example.com",
        title="链接",
        occurred_at="2026-12-15T10:00:00+00:00",
        actor=admin,
    )

    inbox = await captures.inbox(database, actor=admin)
    assert {item["id"] for item in inbox} == {first["id"], link_cap["id"]}
    only_links = await captures.inbox(database, actor=admin, source="link")
    assert [item["id"] for item in only_links] == [link_cap["id"]]

    updated = await captures.update_capture(
        database, first["id"], body="整理后的正文", status="archived", actor=admin
    )
    assert updated["body"] == "整理后的正文"
    assert updated["status"] == "archived"
    assert [item["id"] for item in await captures.inbox(database, actor=admin)] == [link_cap["id"]]

    period = await periods.ensure_period(database, "week", "2026-W51", actor=admin)
    linked = await captures.link_capture(
        database, link_cap["id"], period_id=period["id"], actor=admin
    )
    assert linked["status"] == "linked"
    assert linked["meta"]["period_id"] == period["id"]

    # Bob cannot see or mutate admin's captures.
    assert await captures.list_captures(database, actor=bob) == []
    with pytest.raises(NotFoundError):
        await captures.get_capture(database, first["id"], actor=bob)
    with pytest.raises(NotFoundError):
        await captures.update_capture(database, first["id"], body="hack", actor=bob)
    with pytest.raises(NotFoundError):
        await captures.link_capture(database, link_cap["id"], period_id=period["id"], actor=bob)

    await captures.delete_capture(database, first["id"], actor=admin)
    with pytest.raises(NotFoundError):
        await captures.get_capture(database, first["id"], actor=admin)
    with pytest.raises(ValidationError):
        await captures.create_capture(database, actor=admin)
    with pytest.raises(ValidationError):
        await captures.create_capture(database, title="x", source="bogus", actor=admin)


async def test_plan_item_crud_status_and_period_link(database) -> None:
    admin, bob = await _actors(database)
    period = await periods.ensure_period(database, "week", "2026-W51", actor=admin)
    capture = await captures.create_capture(database, title="来源捕获", actor=admin)

    item = await captures.create_plan_item(
        database,
        title="完成接口",
        detail="细节",
        period_id=period["id"],
        source_capture_id=capture["id"],
        actor=admin,
    )
    assert item["status"] == "open"
    assert item["period_id"] == period["id"]
    assert item["source_capture_id"] == capture["id"]

    done = await captures.update_plan_item(database, item["id"], status="done", actor=admin)
    assert done["status"] == "done"
    partial = await captures.update_plan_item(database, item["id"], status="partial", actor=admin)
    assert partial["status"] == "partial"
    dropped = await captures.update_plan_item(database, item["id"], status="dropped", actor=admin)
    assert dropped["status"] == "dropped"

    detached = await captures.update_plan_item(database, item["id"], clear_period=True, actor=admin)
    assert detached["period_id"] is None
    by_status = await captures.list_plan_items(database, actor=admin, status="dropped")
    assert [row["id"] for row in by_status] == [item["id"]]

    with pytest.raises(ValidationError):
        await captures.create_plan_item(database, title="", actor=admin)
    with pytest.raises(ValidationError):
        await captures.update_plan_item(database, item["id"], status="nope", actor=admin)
    with pytest.raises(NotFoundError):
        await captures.get_plan_item(database, item["id"], actor=bob)
    with pytest.raises(NotFoundError):
        await captures.create_plan_item(database, title="x", period_id=period["id"], actor=bob)

    await captures.delete_plan_item(database, item["id"], actor=admin)
    with pytest.raises(NotFoundError):
        await captures.get_plan_item(database, item["id"], actor=admin)
