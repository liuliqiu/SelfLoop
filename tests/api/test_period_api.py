from __future__ import annotations

import httpx

from auth_helpers import ensure_admin, login
from task_center.services import auth

BASE_URL = "http://127.0.0.1:8765"


async def make_client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL)


async def create_human(app, name: str, *, admin: bool = False) -> dict:
    database = app.state.tc.database
    return await auth.create_user(database, name=name, password="pw-" + name, admin=admin)


async def test_period_domain_api_end_to_end(app) -> None:
    await ensure_admin(app)
    await create_human(app, "alice")
    await create_human(app, "bob")
    async with (
        await make_client(app) as alice,
        await make_client(app) as bob,
        await make_client(app) as ai,
    ):
        await login(alice, name="alice", password="pw-alice")
        await login(bob, name="bob", password="pw-bob")
        # Unauthenticated clients are rejected.
        async with await make_client(app) as anon:
            assert (await anon.get("/api/v1/periods")).status_code == 401
            assert (
                await anon.post("/api/v1/periods", json={"kind": "week", "key": "2026-W51"})
            ).status_code == 401

        # Ensure period (idempotent), list, get and close.
        created = await alice.post(
            "/api/v1/periods",
            json={"kind": "week", "key": "2026-W51"},
            headers={"X-CSRF-Token": alice.headers.get("X-CSRF-Token", "")},
        )
        assert created.status_code == 200, created.text
        week = created.json()
        again = await alice.post("/api/v1/periods", json={"kind": "week", "key": "2026-W51"})
        assert again.json()["id"] == week["id"]
        month = (
            await alice.post("/api/v1/periods", json={"kind": "month", "key": "2026-12"})
        ).json()

        listed = (await alice.get("/api/v1/periods?kind=week")).json()
        assert listed["total"] == 1
        detail = (await alice.get(f"/api/v1/periods/{week['id']}")).json()
        assert [crumb["key"] for crumb in detail["breadcrumb"]] == ["2026-W51", "2026-12"]

        # Bob cannot read Alice's period.
        assert (await bob.get(f"/api/v1/periods/{week['id']}")).status_code == 404
        assert (await bob.get("/api/v1/periods?kind=week")).json()["total"] == 0

        # Misconfigured client CSRF is rejected for session-authenticated writes.
        no_csrf = await make_client(app)
        await login(no_csrf, name="alice", password="pw-alice")
        no_csrf.headers.pop("X-CSRF-Token", None)
        assert (
            await no_csrf.post("/api/v1/periods", json={"kind": "year", "key": "2026"})
        ).status_code == 403
        await no_csrf.aclose()

        # Start dynamic process, then save it as a static summary in one step.
        csrf = alice.headers.get("X-CSRF-Token", "")
        assert csrf
        started = await alice.post(
            f"/api/v1/periods/{week['id']}/review", headers={"X-CSRF-Token": csrf}
        )
        assert started.status_code == 201, started.text
        assert started.json()["process"]["id"]
        assert started.json()["summary"] is None
        saved = await alice.post(
            f"/api/v1/periods/{week['id']}/review/save",
            json={"selected_keys": []},
            headers={"X-CSRF-Token": csrf},
        )
        assert saved.status_code == 200, saved.text
        review = saved.json()["summary"]
        assert review["has_summary"] is True
        assert "status" not in review

        edited = await alice.patch(
            f"/api/v1/reviews/{review['id']}",
            json={"markdown": "# 本周总结\n\n本周输出", "note": "微调"},
            headers={"X-CSRF-Token": csrf},
        )
        assert edited.status_code == 200, edited.text
        assert "本周输出" in edited.json()["markdown"]
        revisions = (await alice.get(f"/api/v1/reviews/{review['id']}/revisions")).json()
        assert revisions["total"] == 1
        assert revisions["items"][0]["markdown"] == review["markdown"]

        capture = await alice.post(
            "/api/v1/captures",
            json={"title": "捕获", "body": "正文", "source": "manual"},
            headers={"X-CSRF-Token": csrf},
        )
        assert capture.status_code == 201, capture.text
        capture_id = capture.json()["id"]
        inbox = (await alice.get("/api/v1/captures/inbox")).json()
        assert inbox["total"] == 1
        evidence = await alice.post(
            f"/api/v1/reviews/{review['id']}/evidence",
            json={"role": "input", "source_type": "capture", "capture_id": capture_id},
            headers={"X-CSRF-Token": csrf},
        )
        assert evidence.status_code == 201, evidence.text
        assert evidence.json()["text_snapshot"] == "捕获\n\n正文"
        listed_evidence = (await alice.get(f"/api/v1/reviews/{review['id']}/evidence")).json()
        assert listed_evidence["total"] == 1

        # Plan item CRUD/status.
        item = await alice.post(
            "/api/v1/plan-items",
            json={"title": "计划项", "period_id": week["id"]},
            headers={"X-CSRF-Token": csrf},
        )
        assert item.status_code == 201, item.text
        item_id = item.json()["id"]
        done = await alice.patch(
            f"/api/v1/plan-items/{item_id}",
            json={"status": "done"},
            headers={"X-CSRF-Token": csrf},
        )
        assert done.json()["status"] == "done"
        assert (await alice.get("/api/v1/plan-items")).json()["total"] == 1

        # Boundary decisions: set, list, delete, reset.
        decision = await alice.post(
            "/api/v1/boundary-decisions",
            json={"child_kind": "week", "child_key": "2026-W49", "decision": "next"},
            headers={"X-CSRF-Token": csrf},
        )
        assert decision.status_code == 200, decision.text
        assert decision.json()["parent_key"] == "2026-12"
        decisions = (await alice.get("/api/v1/boundary-decisions")).json()
        assert decisions["total"] == 1
        deleted = await alice.delete(
            f"/api/v1/boundary-decisions/{decision.json()['id']}",
            headers={"X-CSRF-Token": csrf},
        )
        assert deleted.json()["deleted"] is True
        reset = await alice.post(
            "/api/v1/boundary-decisions/reset",
            json={"child_kind": "week", "child_key": "2026-W49", "decision": "next"},
            headers={"X-CSRF-Token": csrf},
        )
        assert reset.json()["reset"] is False

        # Rollup plan/regenerate.
        plan = (await alice.get(f"/api/v1/rollups/{month['id']}")).json()
        assert plan["coverage"]["summarized"] == 1
        assert plan["coverage"]["denominator"] == 1
        regenerated = await alice.post(
            f"/api/v1/rollups/{month['id']}/regenerate",
            headers={"X-CSRF-Token": csrf},
        )
        assert regenerated.status_code == 200, regenerated.text
        assert regenerated.json()["generated"] is True
        assert regenerated.json()["review"] is None
        assert "本周输出" in str(regenerated.json()["process"]["state"]["draft"])

        # Close period.
        closed = await alice.post(
            f"/api/v1/periods/{week['id']}/close", headers={"X-CSRF-Token": csrf}
        )
        assert closed.json()["status"] == "closed"

        # Bob cannot access Alice's review/capture/plan item/rollup.
        assert (await bob.get(f"/api/v1/reviews/{review['id']}")).status_code == 404
        assert (await bob.get(f"/api/v1/captures/{capture_id}")).status_code == 404
        assert (await bob.get(f"/api/v1/plan-items/{item_id}")).status_code == 404
        assert (await bob.get(f"/api/v1/rollups/{month['id']}")).status_code == 404
        assert (
            await bob.patch(
                f"/api/v1/reviews/{review['id']}",
                json={"markdown": "hack"},
                headers={"X-CSRF-Token": bob.headers.get("X-CSRF-Token", "")},
            )
        ).status_code == 404

        # AI agent space: creator has read-only view, writes are 403.
        agent_created = await alice.post(
            "/api/v1/agents", json={"name": "ai-period", "token_name": "t"}
        )
        assert agent_created.status_code == 201, agent_created.text
        agent_id = agent_created.json()["agent"]["id"]
        token = agent_created.json()["token_plaintext"]
        ai.headers["Authorization"] = f"Bearer {token}"
        ai_period = await ai.post("/api/v1/periods", json={"kind": "week", "key": "2026-W51"})
        assert ai_period.status_code == 200, ai_period.text

        # Alice can view the AI space period but cannot write it.
        view = await alice.get(f"/api/v1/periods/{ai_period.json()['id']}?owner_id={agent_id}")
        assert view.status_code == 200, view.text
        denied = await alice.post(
            "/api/v1/periods",
            json={"kind": "week", "key": "2026-W52"},
            params={"owner_id": agent_id},
            headers={"X-CSRF-Token": csrf},
        )
        assert denied.status_code == 403, denied.text
        assert denied.json()["error"]["code"] == "space_read_only"
        # Bob cannot view the AI space at all.
        assert (
            await bob.get(f"/api/v1/periods/{ai_period.json()['id']}?owner_id={agent_id}")
        ).status_code == 404

        # Legacy adapter endpoint (dry run).
        adapted = await alice.post(
            "/api/v1/periods/adapt-legacy",
            json={"apply": False},
            headers={"X-CSRF-Token": csrf},
        )
        assert adapted.status_code == 200, adapted.text
        assert adapted.json()["dry_run"] is True
