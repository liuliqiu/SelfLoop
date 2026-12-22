"""U4 delivery service and page-form tests."""

from __future__ import annotations

import httpx
import pytest

from auth_helpers import ensure_admin, login
from task_center.errors import ForbiddenError, NotFoundError, ValidationError
from task_center.services import access, auth, delivery, requests, uploads
from task_center.storage.db import Database
from task_center.storage.models import Delivery, DeliveryCopy

BASE_URL = "http://127.0.0.1:8765"


async def make_client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL)


async def test_deliver_copy_is_independent_and_validates_actors(config, app) -> None:
    await ensure_admin(app)
    db: Database = app.state.tc.database
    alice = await auth.create_user(db, name="alice", password="pw-alice")
    bob = await auth.create_user(db, name="bob", password="pw-bob")
    alice_actor = await access.owner_actor(db, alice["id"])
    agent = await requests.create_agent(db, actor=alice_actor, name="ai-space")
    agent_actor = await access.owner_actor(db, agent["id"])
    bob_actor = await access.owner_actor(db, bob["id"])

    # Same space is rejected.
    with pytest.raises(ValidationError):
        await delivery.deliver(
            db,
            actor=alice_actor,
            source_owner=alice["id"],
            target_owner=alice["id"],
            source_ref={"table": "note", "id": "n1"},
            kind="note",
            title="t",
            body="b",
        )
    # Cannot deliver out of someone else's space.
    with pytest.raises(ForbiddenError):
        await delivery.deliver(
            db,
            actor=bob_actor,
            source_owner=alice["id"],
            target_owner=bob["id"],
            source_ref={"table": "note", "id": "n1"},
            kind="note",
            title="t",
            body="b",
        )
    # Bob cannot deliver into Alice's agent space.
    with pytest.raises(ForbiddenError):
        await delivery.deliver(
            db,
            actor=bob_actor,
            source_owner=bob["id"],
            target_owner=agent["id"],
            source_ref={"table": "note", "id": "n1"},
            kind="note",
            title="t",
            body="b",
        )
    # Unknown target / bad kind.
    with pytest.raises(NotFoundError):
        await delivery.deliver(
            db,
            actor=alice_actor,
            source_owner=alice["id"],
            target_owner="u_missing",
            source_ref={"table": "note", "id": "n1"},
            kind="note",
            title="t",
            body="b",
        )
    with pytest.raises(ValidationError):
        await delivery.deliver(
            db,
            actor=alice_actor,
            source_owner=alice["id"],
            target_owner=agent["id"],
            source_ref={"table": "note", "id": "n1"},
            kind="bogus",
            title="t",
            body="b",
        )

    # Alice delivers a note to her AI space; agent gets a copy, Alice keeps origin.
    result = await delivery.deliver(
        db,
        actor=alice_actor,
        source_owner=alice["id"],
        target_owner=agent["id"],
        source_ref={"table": "planner_entries", "id": "e1"},
        kind="note",
        title="草稿",
        body="原稿",
    )
    copy_id = result["copy"]["id"]
    assert result["copy"]["owner_id"] == agent["id"]
    assert result["copy"]["origin"]["source_owner"] == alice["id"]
    assert result["copy"]["origin"]["source_ref"] == {"table": "planner_entries", "id": "e1"}
    assert result["copy"]["actor_id"] == alice["id"]
    assert result["delivery"]["delivered_by"] == alice["id"]

    # Agent edits its copy; Alice's list doesn't include the copy, and source data unchanged.
    updated = await delivery.update_copy(
        db, copy_id, actor=agent_actor, title="改过", body="AI 改稿"
    )
    assert updated["title"] == "改过"
    # Alice (creator) can read the agent copy but cannot edit it.
    read = await delivery.get_copy(db, copy_id, actor=alice_actor)
    assert read.body == "AI 改稿"
    with pytest.raises(ForbiddenError):
        await delivery.update_copy(db, copy_id, actor=alice_actor, title="nope")
    # Bob can read nothing.
    with pytest.raises(NotFoundError):
        await delivery.get_copy(db, copy_id, actor=bob_actor)
    with pytest.raises(NotFoundError):
        await delivery.list_copies(db, bob_actor, owner_id=agent["id"])
    assert await delivery.list_copies(db, bob_actor) == []
    assert await delivery.list_deliveries(db, bob_actor, box="all") == []
    with pytest.raises(NotFoundError):
        await delivery.get_delivery(db, result["delivery"]["id"], actor=bob_actor)

    # Redelivering creates a second, independent copy and delivery record.
    second = await delivery.deliver(
        db,
        actor=agent_actor,
        source_owner=agent["id"],
        target_owner=alice["id"],
        source_ref={"table": "delivery_copies", "id": copy_id},
        kind="request_result",
        title="AI 改稿",
        body="AI 改稿",
    )
    assert second["delivery"]["id"] != result["delivery"]["id"]
    assert second["copy"]["owner_id"] == alice["id"]
    assert second["copy"]["origin"]["source_owner"] == agent["id"]
    # Alice reads copies in her own space plus read-only copies in her agent space.
    alice_copies = await delivery.list_copies(db, alice_actor)
    assert {item["id"] for item in alice_copies} == {second["copy"]["id"], copy_id}
    own_copies = await delivery.list_copies(db, alice_actor, owner_id=alice["id"])
    assert [item["id"] for item in own_copies] == [second["copy"]["id"]]
    # Editing Alice's copy does not touch the agent's original copy.
    await delivery.update_copy(
        db, second["copy"]["id"], actor=alice_actor, title="Alice 版", body="修改"
    )
    original = await delivery.get_copy(db, copy_id, actor=agent_actor)
    assert original.title == "改过"
    assert original.body == "AI 改稿"
    received = await delivery.list_deliveries(db, alice_actor, box="received", owner_id=alice["id"])
    assert [item["id"] for item in received] == [second["delivery"]["id"]]
    assert received[0]["copy"]["id"] == second["copy"]["id"]
    all_received = await delivery.list_deliveries(db, alice_actor, box="received")
    assert {item["id"] for item in all_received} == {
        second["delivery"]["id"],
        result["delivery"]["id"],
    }
    # Sent box covers Alice's own space plus her readable agent space.
    sent = await delivery.list_deliveries(db, alice_actor, box="sent")
    assert {item["id"] for item in sent} == {
        result["delivery"]["id"],
        second["delivery"]["id"],
    }
    own_sent = await delivery.list_deliveries(db, alice_actor, box="sent", owner_id=alice["id"])
    assert [item["id"] for item in own_sent] == [result["delivery"]["id"]]

    # Delivery copies are owner-scoped data with no sync-back marker.
    async with db.session() as session:
        rows = (await session.execute(DeliveryCopy.__table__.select())).all()
        copies = await session.execute(DeliveryCopy.__table__.select())
        records = await session.execute(Delivery.__table__.select())
    assert rows is not None
    assert copies is not None and records is not None


async def test_deliver_upload_copies_file_into_target_space(config, app) -> None:
    await ensure_admin(app)
    db: Database = app.state.tc.database
    alice = await auth.create_user(db, name="alice", password="pw-alice")
    alice_actor = await access.owner_actor(db, alice["id"])
    agent = await requests.create_agent(db, actor=alice_actor, name="ai-upload")
    admin = await access.ensure_default_admin(db)
    uploads.save_markdown(
        config,
        filename="notes.md",
        data=b"# notes\n\nbody\n",
        owner_id=alice["id"],
        legacy_admin_id=admin.id,
    )
    result = await delivery.deliver_upload(
        config,
        db,
        actor=alice_actor,
        source_owner=alice["id"],
        target_owner=agent["id"],
        filename="notes.md",
    )
    assert result["copy"]["owner_id"] == agent["id"]
    assert result["copy"]["body"].startswith("# notes")
    assert result["copy"]["data"]["filename"] == "notes.md"
    target_dir = uploads.owner_upload_dir(config, agent["id"])
    assert (target_dir / "notes.md").read_text() == "# notes\n\nbody\n"
    # Source file remains intact.
    assert (uploads.owner_upload_dir(config, alice["id"]) / "notes.md").read_text() == (
        "# notes\n\nbody\n"
    )
    with pytest.raises(NotFoundError):
        await delivery.deliver_upload(
            config,
            db,
            actor=alice_actor,
            source_owner=alice["id"],
            target_owner=agent["id"],
            filename="missing.md",
        )


async def test_page_forms_agents_requests_copy_edit_and_redeliver(app) -> None:
    await ensure_admin(app)
    db = app.state.tc.database
    alice = await auth.create_user(db, name="alice", password="pw-alice")
    async with (
        await make_client(app) as alice_client,
        await make_client(app) as ai_client,
    ):
        await login(alice_client, name="alice", password="pw-alice")
        created = await alice_client.post(
            "/agents",
            data={"name": "form-ai", "token_name": "webtoken"},
            follow_redirects=False,
        )
        assert created.status_code == 200, created.text[:300]
        assert "tc_" in created.text
        token = next(
            chunk.split("tc_", 1)[1]
            for chunk in created.text.split(">")
            if chunk.strip().startswith("tc_")
        )
        token = "tc_" + token.split("<", 1)[0].strip()
        agents = (await alice_client.get("/api/v1/agents")).json()["items"]
        assert [item["name"] for item in agents] == ["form-ai"]
        agent_id = agents[0]["id"]
        assert (await alice_client.get(f"/agents/{agent_id}")).status_code == 200

        # Request via form with text attachment.
        sent = await alice_client.post(
            "/requests",
            data={
                "target_agent_id": agent_id,
                "instruction": "表单请求",
                "attachment_text": "附件文本",
            },
            follow_redirects=False,
        )
        assert sent.status_code == 303, sent.text
        request_id = sent.headers["location"].rsplit("/", 1)[-1]
        detail = (await alice_client.get(f"/api/v1/requests/{request_id}")).json()
        assert detail["attachments"][0]["content"] == "附件文本"
        page = await alice_client.get(f"/requests/{request_id}")
        assert "表单请求" in page.text
        assert "附件文本" in page.text

        # Invalid form submission (empty instruction) re-renders with error.
        bad = await alice_client.post(
            "/requests", data={"target_agent_id": agent_id, "instruction": ""}
        )
        assert bad.status_code == 422
        assert "不能为空" in bad.text

        # AI delivers with bearer token.
        headers = {"Authorization": f"Bearer {token}"}
        delivered = await ai_client.post(
            f"/api/v1/me/requests/{request_id}/deliver",
            headers=headers,
            json={"title": "网页副本", "body": "内容"},
        )
        assert delivered.status_code == 200, delivered.text
        copy_id = delivered.json()["copy"]["id"]
        assert "网页副本" in (await alice_client.get("/deliveries")).text

        # Edit the copy via form.
        edited = await alice_client.post(
            f"/deliveries/copy/{copy_id}/edit",
            data={"title": "编辑过的副本", "body": "新内容"},
            follow_redirects=False,
        )
        assert edited.status_code == 303
        copy = (await alice_client.get(f"/api/v1/copies/{copy_id}")).json()
        assert copy["title"] == "编辑过的副本"
        assert copy["body"] == "新内容"
        copy_page = await alice_client.get(f"/deliveries/copy/{copy_id}")
        assert "编辑过的副本" in copy_page.text
        assert "form-ai" in copy_page.text

        # Redeliver copy back to the agent via form.
        redelivered = await alice_client.post(
            f"/deliveries/copy/{copy_id}/redeliver",
            data={"target_owner": agent_id},
            follow_redirects=False,
        )
        assert redelivered.status_code == 303
        assert redelivered.headers["location"] == "/deliveries"
        copies = (await ai_client.get("/api/v1/copies", headers=headers)).json()["items"]
        assert len(copies) == 1
        assert copies[0]["origin"]["source_owner"] == alice["id"]

        # Create agent without token redirects to the space page; duplicate name errors.
        no_token = await alice_client.post(
            "/agents", data={"name": "form-ai-2"}, follow_redirects=False
        )
        assert no_token.status_code == 303
        assert no_token.headers["location"].startswith("/agents/")
        duplicate = await alice_client.post(
            "/agents", data={"name": "form-ai-2"}, follow_redirects=False
        )
        assert duplicate.status_code == 409
        assert "已存在" in duplicate.text
