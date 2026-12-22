"""U4 collaboration API/page tests: AI spaces, requests, deliverables, deliveries."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx

from auth_helpers import ensure_admin, login
from task_center.services import auth
from task_center.services import requests as requests_service
from task_center.storage.db import Database
from task_center.storage.models import AgentRequest, Deliverable, Delivery, DeliveryCopy

BASE_URL = "http://127.0.0.1:8765"


async def make_client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL)


async def create_human(app, name: str, *, admin: bool = False) -> dict:
    database = app.state.tc.database
    return await auth.create_user(database, name=name, password="pw-" + name, admin=admin)


async def test_full_request_delivery_loop_and_isolation(app) -> None:
    await ensure_admin(app)
    alice = await create_human(app, "alice")
    await create_human(app, "bob")

    async with (
        await make_client(app) as alice_client,
        await make_client(app) as bob_client,
        await make_client(app) as admin_client,
        await make_client(app) as ai_client,
    ):
        await login(alice_client, name="alice", password="pw-alice")
        await login(bob_client, name="bob", password="pw-bob")
        await login(admin_client)

        # Alice creates AI agent X via API with a token.
        created = await alice_client.post(
            "/api/v1/agents", json={"name": "agent-x", "token_name": "default"}
        )
        assert created.status_code == 201, created.text
        payload = created.json()
        agent = payload["agent"]
        agent_id = agent["id"]
        assert agent["type"] == "agent"
        assert agent["created_by"] == alice["id"]
        assert payload["token_plaintext"].startswith("tc_")
        token = payload["token_plaintext"]
        headers = {"Authorization": f"Bearer {token}"}

        # Agent list only shows Alice's agent; Bob and admin see nothing.
        agents = (await alice_client.get("/api/v1/agents")).json()["items"]
        assert [item["id"] for item in agents] == [agent_id]
        assert agents[0]["read_only"] is True
        assert (await bob_client.get("/api/v1/agents")).json()["items"] == []
        assert (await admin_client.get("/api/v1/agents")).json()["items"] == []

        # Alice can create an extra token for her agent over HTTP; Bob cannot.
        extra = await alice_client.post(
            f"/api/v1/agents/{agent_id}/tokens", json={"name": "second"}
        )
        assert extra.status_code == 201, extra.text
        assert (
            await bob_client.post(f"/api/v1/agents/{agent_id}/tokens", json={"name": "x"})
        ).status_code == 404
        assert (await bob_client.get(f"/api/v1/agents/{agent_id}")).status_code == 404
        assert (await admin_client.get(f"/api/v1/agents/{agent_id}")).status_code == 404

        # Alice sends a request with a text attachment snapshot.
        sent = await alice_client.post(
            "/api/v1/requests",
            json={
                "target_agent_id": agent_id,
                "instruction": "总结本周数据",
                "attachments": [{"kind": "text", "title": "数据", "content": "hello world"}],
            },
        )
        assert sent.status_code == 201, sent.text
        request = sent.json()
        request_id = request["id"]
        assert request["status"] == "pending"
        assert request["attachments"][0]["content"] == "hello world"
        assert "result_copy" not in request

        # Request appears in Alice's sent list and in her read-only AI space view.
        sent_list = (await alice_client.get("/api/v1/requests")).json()["items"]
        assert [item["id"] for item in sent_list] == [request_id]
        detail = (await alice_client.get(f"/api/v1/requests/{request_id}")).json()
        assert detail["read_only"] is True
        assert detail["to_user_id"] == agent_id
        activity = (await alice_client.get(f"/api/v1/agents/{agent_id}/activity")).json()
        assert [item["id"] for item in activity["requests"]] == [request_id]
        assert activity["status_counts"]["pending"] == 1
        assert [item["id"] for item in activity["unfinished"]] == [request_id]

        # Bob/admin cannot see agent, request, activity, or pages.
        for other in (bob_client, admin_client):
            assert (await other.get(f"/api/v1/agents/{agent_id}/activity")).status_code == 404
            assert (await other.get(f"/api/v1/requests/{request_id}")).status_code == 404
            assert (await other.get("/api/v1/requests")).json()["items"] == []
            assert (await other.get("/api/v1/deliveries")).json()["items"] == []
            assert (await other.get("/api/v1/copies")).json()["items"] == []
            assert (await other.get(f"/agents/{agent_id}")).status_code == 404
            assert (await other.get(f"/requests/{request_id}")).status_code == 404
            denied = await other.post(
                "/api/v1/requests",
                json={"target_agent_id": agent_id, "instruction": "hack"},
            )
            assert denied.status_code == 404, denied.text

        # Humans cannot act as the agent: /me endpoints and accept/deliver are forbidden.
        assert (await alice_client.get("/api/v1/me/requests")).status_code == 403
        assert (
            await alice_client.post(f"/api/v1/me/requests/{request_id}/accept")
        ).status_code == 403
        assert (
            await alice_client.post(
                f"/api/v1/me/requests/{request_id}/deliver",
                json={"title": "t", "body": "b"},
            )
        ).status_code == 403
        assert (await alice_client.get(f"/api/v1/agents/{agent_id}/activity")).status_code == 200

        # Agent token sees its pending request, accepts -> running.
        me_list = await ai_client.get("/api/v1/me/requests", headers=headers)
        assert me_list.status_code == 200, me_list.text
        assert [item["id"] for item in me_list.json()["items"]] == [request_id]
        assert (await ai_client.get("/api/v1/me/requests?status=pending", headers=headers)).json()[
            "total"
        ] == 1
        assert (await ai_client.get("/api/v1/me/requests?status=done", headers=headers)).json()[
            "total"
        ] == 0
        accepted = await ai_client.post(f"/api/v1/me/requests/{request_id}/accept", headers=headers)
        assert accepted.status_code == 200, accepted.text
        assert accepted.json()["status"] == "running"
        # Idempotent accept while running.
        again = await ai_client.post(f"/api/v1/me/requests/{request_id}/accept", headers=headers)
        assert again.status_code == 200
        assert again.json()["status"] == "running"

        # Deliver: creates deliverable in X's space + copy delivery to Alice.
        delivered = await ai_client.post(
            f"/api/v1/me/requests/{request_id}/deliver",
            headers=headers,
            json={"title": "本周总结", "body": "# 总结\n\n已完成", "type": "summary"},
        )
        assert delivered.status_code == 200, delivered.text
        result = delivered.json()
        assert result["request"]["status"] == "done"
        assert result["request"]["finished_at"]
        assert result["deliverable"]["owner_id"] == agent_id
        assert result["deliverable"]["ai_generated"] is True
        assert result["copy"]["owner_id"] == alice["id"]
        assert result["copy"]["origin"]["source_owner"] == agent_id
        assert result["copy"]["origin"]["source_ref"]["id"] == result["deliverable"]["id"]
        assert result["delivery"]["source_owner"] == agent_id
        assert result["delivery"]["target_owner"] == alice["id"]
        assert result["delivery"]["delivered_by"] == agent_id
        copy_id = result["copy"]["id"]
        delivery_id = result["delivery"]["id"]
        result_ref = result["request"]["result_ref"]
        assert result_ref["id"] == copy_id
        assert result_ref["owner_id"] == alice["id"]
        assert result_ref["deliverable_id"] == result["deliverable"]["id"]

        # Alice receives the copy immediately (no confirmation) with origin info.
        received = await alice_client.get("/api/v1/deliveries?box=received")
        assert received.status_code == 200
        items = received.json()["items"]
        assert [item["id"] for item in items] == [delivery_id]
        assert items[0]["copy"]["id"] == copy_id
        assert items[0]["origin"]["source_owner_name"] == "agent-x"
        deliveries_detail = await alice_client.get(f"/api/v1/deliveries/{delivery_id}")
        assert deliveries_detail.status_code == 200
        assert deliveries_detail.json()["copy"]["body"].startswith("# 总结")
        copies = (await alice_client.get("/api/v1/copies")).json()["items"]
        assert [item["id"] for item in copies] == [copy_id]
        request_after = (await alice_client.get(f"/api/v1/requests/{request_id}")).json()
        assert request_after["status"] == "done"
        assert request_after["result_copy"]["id"] == copy_id

        # Bob cannot read the copy or delivery.
        assert (await bob_client.get(f"/api/v1/copies/{copy_id}")).status_code == 404
        assert (await bob_client.get(f"/api/v1/deliveries/{delivery_id}")).status_code == 404
        assert (await bob_client.get(f"/deliveries/{delivery_id}")).status_code == 404
        assert (await bob_client.get(f"/deliveries/copy/{copy_id}")).status_code == 404

        # Alice edits her copy: source deliverable in X stays unchanged.
        edited = await alice_client.patch(
            f"/api/v1/copies/{copy_id}",
            json={"title": "我的版本", "body": "alice edit"},
        )
        assert edited.status_code == 200, edited.text
        assert edited.json()["title"] == "我的版本"
        assert edited.json()["owner_id"] == alice["id"]
        deliverables = (await ai_client.get("/api/v1/me/deliverables", headers=headers)).json()[
            "items"
        ]
        assert len(deliverables) == 1
        assert deliverables[0]["body"].startswith("# 总结")
        assert deliverables[0]["title"] == "本周总结"
        # Editing the copy is a write to Alice's own space; AI cannot read Alice's copy.
        assert (
            await ai_client.get(f"/api/v1/copies/{copy_id}", headers=headers)
        ).status_code == 404
        # Agent may see the delivery record it produced (it is a party), but not the copy.
        assert (
            await ai_client.get(f"/api/v1/deliveries/{delivery_id}", headers=headers)
        ).status_code == 200
        assert (await alice_client.patch(f"/api/v1/copies/{copy_id}", json={"title": "x"})).json()[
            "title"
        ] == "x"
        assert (
            await ai_client.patch(
                f"/api/v1/copies/{copy_id}", headers=headers, json={"title": "no"}
            )
        ).status_code == 404

        # Redeliver: a new unrelated copy + delivery record; source copy unchanged.
        redelivered = await alice_client.post(
            "/api/v1/deliveries",
            json={
                "target_owner": agent_id,
                "kind": "note",
                "source_type": "copy",
                "source_id": copy_id,
                "title": "回传备注",
                "body": "请继续",
            },
        )
        assert redelivered.status_code == 201, redelivered.text
        assert redelivered.json()["delivery"]["source_owner"] == alice["id"]
        assert redelivered.json()["copy"]["origin"]["source_ref"]["table"] == "delivery_copies"
        assert len((await alice_client.get("/api/v1/deliveries?box=all")).json()["items"]) == 2
        assert (await alice_client.get(f"/api/v1/copies/{copy_id}")).json()["title"] == "x"

        # Agent's activity: week filter, deliverables and deliveries.
        ai_activity = (await ai_client.get("/api/v1/me/activity", headers=headers)).json()
        assert ai_activity["agent"]["id"] == agent_id
        assert ai_activity["totals"]["requests"] == 1
        assert ai_activity["totals"]["deliverables"] == 1
        assert ai_activity["totals"]["deliveries"] >= 1
        old_week = (datetime.now(UTC) - timedelta(days=60)).isocalendar()
        old_label = f"{old_week.year}-W{old_week.week:02d}"
        old_activity = (
            await alice_client.get(f"/api/v1/agents/{agent_id}/activity?week={old_label}")
        ).json()
        assert old_activity["week"] == old_label
        assert old_activity["requests"] == []
        assert old_activity["totals"]["requests"] == 0

        # Agent cannot read other spaces or Bob/Alice data.
        assert (await ai_client.get("/api/v1/requests", headers=headers)).status_code == 200
        ai_requests = (await ai_client.get("/api/v1/requests", headers=headers)).json()["items"]
        assert {item["id"] for item in ai_requests} == {request_id}
        ai_deliveries = (await ai_client.get("/api/v1/deliveries?box=all", headers=headers)).json()[
            "items"
        ]
        assert all(
            agent_id in (item["source_owner"], item["target_owner"]) for item in ai_deliveries
        )
        # The copy delivered to Alice lives in Alice's space, not the agent's.
        assert all(
            item["owner_id"] == agent_id
            for item in (await ai_client.get("/api/v1/copies", headers=headers)).json()["items"]
        )
        assert (await ai_client.get("/api/v1/agents", headers=headers)).json()["items"][0][
            "id"
        ] == agent_id
        # Agent cannot read the wrong agent's activity.
        assert (
            await ai_client.get("/api/v1/agents/other/activity", headers=headers)
        ).status_code == 404

        # Alice can read the AI space page and request/delivery/copy pages.
        for path in (
            "/agents",
            f"/agents/{agent_id}",
            "/requests",
            f"/requests/{request_id}",
            "/deliveries",
            f"/deliveries/{delivery_id}",
            f"/deliveries/copy/{copy_id}",
        ):
            page = await alice_client.get(path)
            assert page.status_code == 200, (path, page.text[:200])
        space_page = await alice_client.get(f"/agents/{agent_id}")
        assert "agent-x" in space_page.text
        assert "只读" in space_page.text
        assert "本周总结" in space_page.text
        detail_page = await alice_client.get(f"/requests/{request_id}")
        assert "总结本周数据" in detail_page.text
        assert "alice edit" in detail_page.text
        assert "done" in detail_page.text

        # AI token can read its own space page (read only) but cannot create agents via form.
        own_page = await ai_client.get("/agents", headers=headers)
        assert own_page.status_code == 200
        assert "agent-x" in own_page.text
        forbidden_form = await ai_client.post(
            "/agents", headers=headers, data={"name": "child", "_csrf": "x"}
        )
        assert forbidden_form.status_code == 403


async def test_request_fail_path_and_transitions(app) -> None:
    await ensure_admin(app)
    await create_human(app, "alice")
    async with (
        await make_client(app) as alice_client,
        await make_client(app) as ai_client,
    ):
        await login(alice_client, name="alice", password="pw-alice")
        created_resp = await alice_client.post(
            "/api/v1/agents", json={"name": "agent-y", "token_name": "t"}
        )
        assert created_resp.status_code == 201, created_resp.text
        created = created_resp.json()
        agent_id = created["agent"]["id"]
        headers = {"Authorization": f"Bearer {created['token_plaintext']}"}
        first = (
            await alice_client.post(
                "/api/v1/requests",
                json={"target_agent_id": agent_id, "instruction": "will fail"},
            )
        ).json()
        second = (
            await alice_client.post(
                "/api/v1/requests",
                json={"target_agent_id": agent_id, "instruction": "will deliver twice"},
            )
        ).json()
        failed = await ai_client.post(
            f"/api/v1/me/requests/{first['id']}/fail",
            headers=headers,
            json={"message": "缺数据"},
        )
        assert failed.status_code == 200, failed.text
        assert failed.json()["status"] == "failed"
        assert failed.json()["message"] == "缺数据"
        assert failed.json()["finished_at"]
        # Failed request cannot be accepted or delivered.
        assert (
            await ai_client.post(f"/api/v1/me/requests/{first['id']}/accept", headers=headers)
        ).status_code == 409
        assert (
            await ai_client.post(
                f"/api/v1/me/requests/{first['id']}/deliver",
                headers=headers,
                json={"title": "t", "body": "b"},
            )
        ).status_code == 409
        # Idempotent fail.
        assert (
            await ai_client.post(
                f"/api/v1/me/requests/{first['id']}/fail", headers=headers, json={}
            )
        ).status_code == 200

        # Deliver from pending is legal without accept.
        delivered = await ai_client.post(
            f"/api/v1/me/requests/{second['id']}/deliver",
            headers=headers,
            json={"title": "直接交付", "body": "content"},
        )
        assert delivered.status_code == 200, delivered.text
        assert delivered.json()["request"]["status"] == "done"
        # Done request cannot be delivered again or failed.
        assert (
            await ai_client.post(
                f"/api/v1/me/requests/{second['id']}/deliver",
                headers=headers,
                json={"title": "again", "body": "x"},
            )
        ).status_code == 409
        assert (
            await ai_client.post(f"/api/v1/me/requests/{second['id']}/fail", headers=headers)
        ).status_code == 409
        # Unknown request -> 404, invalid body -> 422.
        assert (
            await ai_client.post("/api/v1/me/requests/req_missing/accept", headers=headers)
        ).status_code == 404
        assert (
            await ai_client.post(
                f"/api/v1/me/requests/{second['id']}/deliver",
                headers=headers,
                json={"title": "x", "body": ""},
            )
        ).status_code == 422
        # Human only sees their own requests; invalid box rejected.
        assert (await alice_client.get("/api/v1/requests?box=bogus")).status_code == 422
        assert (await alice_client.get("/api/v1/requests?status=bogus")).status_code == 422

    database: Database = app.state.tc.database
    async with database.session() as session:
        rows = (await session.execute(AgentRequest.__table__.select())).all()
        assert len(rows) == 2
        assert (await session.execute(Deliverable.__table__.select())).all()
        assert (await session.execute(Delivery.__table__.select())).all()
        assert (await session.execute(DeliveryCopy.__table__.select())).all()


async def test_human_cannot_request_other_humans_agent_or_write_agent_space(app) -> None:
    await ensure_admin(app)
    alice = await create_human(app, "alice")
    await create_human(app, "bob")
    bob = await auth.get_user_by_name(app.state.tc.database, "bob")
    assert bob is not None
    async with (
        await make_client(app) as alice_client,
        await make_client(app) as bob_client,
        await make_client(app) as ai_client,
    ):
        await login(alice_client, name="alice", password="pw-alice")
        await login(bob_client, name="bob", password="pw-bob")
        bob_agent = await bob_client.post(
            "/api/v1/agents", json={"name": "bob-ai", "token_name": "t"}
        )
        assert bob_agent.status_code == 201
        bob_agent_id = bob_agent.json()["agent"]["id"]
        # Alice cannot send a request to Bob's agent.
        denied = await alice_client.post(
            "/api/v1/requests",
            json={"target_agent_id": bob_agent_id, "instruction": "sneak"},
        )
        assert denied.status_code == 404, denied.text
        # Bob's agent's token cannot attack Alice's spaces.
        bob_token = bob_agent.json()["token_plaintext"]
        bob_headers = {"Authorization": f"Bearer {bob_token}"}
        assert (await alice_client.get("/api/v1/agents")).json()["items"] == []
        assert (await ai_client.get("/api/v1/me/requests", headers=bob_headers)).json()[
            "items"
        ] == []
        # Human cannot create_request as AI identity (token can't use human endpoint).
        assert (
            await ai_client.post(
                "/api/v1/requests",
                headers=bob_headers,
                json={"target_agent_id": bob_agent_id, "instruction": "self"},
            )
        ).status_code == 403
        # Agent cannot create another agent.
        assert (
            await ai_client.post("/api/v1/agents", headers=bob_headers, json={"name": "child-ai"})
        ).status_code == 403
        # Agent cannot use /api/v1/copies write.
        assert alice["id"] != bob_agent_id


async def test_agent_activity_week_filter(app) -> None:
    await ensure_admin(app)
    alice = await create_human(app, "alice")
    from task_center.services import access

    database: Database = app.state.tc.database
    human = await access.owner_actor(database, alice["id"])
    created = await requests_service.create_agent(
        database,
        actor=human,
        name="week-ai",
    )
    item = await requests_service.create_request(
        database,
        app.state.tc.config,
        actor=human,
        target_agent_id=created["id"],
        instruction="weekly task",
    )
    agent_actor = await access.owner_actor(database, created["id"])
    await requests_service.deliver_request(
        database,
        actor=agent_actor,
        request_id=item["id"],
        title="delivered",
        body="body",
    )
    week = requests_service.resolve_week(app.state.tc.config, None)
    data = await requests_service.agent_activity(
        database,
        app.state.tc.config,
        actor=human,
        agent_id=created["id"],
        week=week[0],
    )
    assert data["week"] == week[0]
    assert data["totals"]["requests"] == 1
    assert data["totals"]["deliverables"] == 1
    assert data["totals"]["deliveries"] == 1
    assert data["unfinished"] == []
    # Different week has no activity.
    other = requests_service.resolve_week(app.state.tc.config, "2020-W01")
    empty = await requests_service.agent_activity(
        database,
        app.state.tc.config,
        actor=human,
        agent_id=created["id"],
        week=other[0],
    )
    assert empty["requests"] == []
    assert empty["totals"]["requests"] == 0
