"""Ownership isolation tests for automation core (scripts/tasks/runs/schedules)."""

from __future__ import annotations

import asyncio
import sys
from datetime import UTC, datetime
from pathlib import Path

import httpx

from auth_helpers import DEFAULT_USER, ensure_admin, login
from task_center.executor.manager import ExecutorManager
from task_center.scheduler.manager import SchedulerManager
from task_center.services import access, auth
from task_center.storage.db import Database
from task_center.storage.models import Run, TaskSchedule

BASE_URL = "http://127.0.0.1:8765"


async def make_client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL)


async def create_human(app, name: str, *, admin: bool = False) -> dict:
    database = app.state.tc.database
    return await auth.create_user(database, name=name, password="pw-" + name, admin=admin)


async def create_agent(app, name: str, created_by: str) -> tuple[dict, str]:
    database = app.state.tc.database
    agent = await auth.create_user(database, name=name, user_type="agent", created_by=created_by)
    _record, plaintext = await auth.create_api_token(database, user=agent["id"], name="t")
    return agent, plaintext


async def create_script(client: httpx.AsyncClient, *, headers=None, name="s") -> dict:
    parsed_resp = await client.post(
        "/api/v1/commands/parse",
        json={"command": f'{sys.executable} -c "print(1)"'},
        headers=headers,
    )
    assert parsed_resp.status_code == 200, parsed_resp.text
    parsed = parsed_resp.json()
    response = await client.post(
        "/api/v1/scripts",
        headers=headers,
        json={
            "name": name,
            "description": "iso",
            "executable": parsed["executable"],
            "argv_template": parsed["argv_template"],
            "params": parsed["params"],
            "cwd": str(Path.home()),
            "timeout_seconds": 30,
            "source_command": "x",
            "warnings": parsed["warnings"],
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


async def create_task_api(client: httpx.AsyncClient, script_id: str, name: str, *, headers=None):
    response = await client.post(
        "/api/v1/tasks",
        headers=headers,
        json={"name": name, "description": "", "script_id": script_id, "params": {}},
    )
    assert response.status_code == 201, response.text
    return response.json()


async def test_users_isolated_scripts_tasks_runs_and_schedules(app) -> None:
    await ensure_admin(app)
    alice = await create_human(app, "alice")
    bob = await create_human(app, "bob")
    admin = await auth.get_user_by_name(app.state.tc.database, DEFAULT_USER)
    assert admin is not None

    async with await make_client(app) as alice_client, await make_client(app) as bob_client:
        await login(alice_client, name="alice", password="pw-alice")
        await login(bob_client, name="bob", password="pw-bob")

        a_script = await create_script(alice_client, name="a-script")
        a_task = await create_task_api(alice_client, a_script["id"], "a-task")
        a_run = (
            await alice_client.post(f"/api/v1/scripts/{a_script['id']}/runs", json={"params": {}})
        ).json()
        a_schedule = await alice_client.put(
            f"/api/v1/tasks/{a_task['id']}/schedule",
            json={"cron": "0 7 * * *", "enabled": True, "allow_dangerous": False},
        )
        assert a_schedule.status_code == 200
        await asyncio.sleep(0.3)

        # Bob sees nothing of Alice's, either via API or pages.
        assert (await bob_client.get("/api/v1/scripts")).json()["items"] == []
        assert (await bob_client.get("/api/v1/tasks")).json()["items"] == []
        assert (await bob_client.get("/api/v1/runs")).json()["items"] == []
        assert (await bob_client.get("/api/v1/scripts")).status_code == 200

        for method, path, payload in (
            ("get", f"/api/v1/scripts/{a_script['id']}", None),
            ("patch", f"/api/v1/scripts/{a_script['id']}", {"name": "hack"}),
            ("post", f"/api/v1/scripts/{a_script['id']}/archive", None),
            ("post", f"/api/v1/scripts/{a_script['id']}/duplicate", None),
            ("get", f"/api/v1/scripts/{a_script['id']}/param-history", None),
            ("post", f"/api/v1/scripts/{a_script['id']}/preview", {"params": {}}),
            ("post", f"/api/v1/scripts/{a_script['id']}/runs", {"params": {}}),
            ("get", f"/api/v1/tasks/{a_task['id']}", None),
            ("patch", f"/api/v1/tasks/{a_task['id']}", {"name": "hack"}),
            ("post", f"/api/v1/tasks/{a_task['id']}/archive", None),
            ("post", f"/api/v1/tasks/{a_task['id']}/duplicate", None),
            ("get", f"/api/v1/tasks/{a_task['id']}/schedule", None),
            (
                "put",
                f"/api/v1/tasks/{a_task['id']}/schedule",
                {"cron": "0 8 * * *", "enabled": True, "allow_dangerous": False},
            ),
            ("delete", f"/api/v1/tasks/{a_task['id']}/schedule", None),
            ("post", f"/api/v1/tasks/{a_task['id']}/runs", {"params": {}}),
            ("get", f"/api/v1/runs/{a_run['id']}", None),
            ("post", f"/api/v1/runs/{a_run['id']}/cancel", {}),
            ("post", f"/api/v1/runs/{a_run['id']}/rerun", {"confirm_dangerous": False}),
            ("delete", f"/api/v1/runs/{a_run['id']}", None),
            ("get", f"/api/v1/runs/{a_run['id']}/logs", None),
        ):
            kwargs = {"json": payload} if payload is not None else {}
            response = await getattr(bob_client, method)(path, **kwargs)
            assert response.status_code == 404, (method, path, response.text)

        for path in (
            f"/scripts/{a_script['id']}",
            f"/scripts/{a_script['id']}/edit",
            f"/scripts/{a_script['id']}/run",
            f"/tasks/{a_task['id']}",
            f"/tasks/{a_task['id']}/edit",
            f"/tasks/{a_task['id']}/run",
            f"/runs/{a_run['id']}",
            f"/runs/{a_run['id']}/rerun",
        ):
            response = await bob_client.get(path)
            assert response.status_code == 404, (path, response.text)
        for page in ("/scripts", "/tasks", "/runs", "/"):
            response = await bob_client.get(page)
            assert response.status_code == 200, page
            assert "a-script" not in response.text
            assert "a-task" not in response.text

        # Admin (default user) is not a superuser either.
        async with await make_client(app) as admin_client:
            await login(admin_client)
            assert (await admin_client.get("/api/v1/scripts")).json()["items"] == []
            assert (await admin_client.get(f"/api/v1/scripts/{a_script['id']}")).status_code == 404

        # Alice still sees her own space with expected owner/actor fields.
        scripts_page = await alice_client.get("/api/v1/scripts")
        items = scripts_page.json()["items"]
        assert [item["id"] for item in items] == [a_script["id"]]
        assert items[0]["owner_id"] == alice["id"]
        assert items[0]["actor_id"] == alice["id"]
        tasks_page = await alice_client.get("/api/v1/tasks")
        assert tasks_page.json()["items"][0]["owner_id"] == alice["id"]
        runs_page = await alice_client.get("/api/v1/runs")
        assert runs_page.json()["items"][0]["owner_id"] == alice["id"]
        assert bob["id"] != alice["id"]


async def test_agent_space_readonly_for_creator_and_hidden_from_others(app) -> None:
    await ensure_admin(app)
    alice = await create_human(app, "alice")
    await create_human(app, "bob")
    agent, token = await create_agent(app, "alice-ai", alice["id"])

    async with (
        await make_client(app) as alice_client,
        await make_client(app) as bob_client,
        await make_client(app) as ai_client,
        await make_client(app) as admin_client,
    ):
        await login(alice_client, name="alice", password="pw-alice")
        await login(bob_client, name="bob", password="pw-bob")
        await login(admin_client)

        ai_headers = {"Authorization": f"Bearer {token}"}
        ai_script = await create_script(ai_client, headers=ai_headers, name="ai-script")
        assert ai_script["owner_id"] == agent["id"]
        assert ai_script["actor_id"] == agent["id"]
        ai_task = await create_task_api(ai_client, ai_script["id"], "ai-task", headers=ai_headers)
        ai_run = (
            await ai_client.post(
                f"/api/v1/scripts/{ai_script['id']}/runs",
                json={"params": {}},
                headers=ai_headers,
            )
        ).json()
        await ai_client.put(
            f"/api/v1/tasks/{ai_task['id']}/schedule",
            json={"cron": "0 7 * * *", "enabled": True, "allow_dangerous": False},
            headers=ai_headers,
        )
        for _ in range(50):
            detail = await ai_client.get(f"/api/v1/runs/{ai_run['id']}", headers=ai_headers)
            if detail.json()["status"] in {"success", "failed", "cancelled"}:
                break
            await asyncio.sleep(0.1)

        # Creator can read lists/details (own + created agent space).
        scripts = (await alice_client.get("/api/v1/scripts")).json()["items"]
        assert {item["id"] for item in scripts} == {ai_script["id"]}
        tasks = (await alice_client.get("/api/v1/tasks")).json()["items"]
        assert {item["id"] for item in tasks} == {ai_task["id"]}
        runs = (await alice_client.get("/api/v1/runs")).json()["items"]
        assert {item["id"] for item in runs} == {ai_run["id"]}
        assert (await alice_client.get(f"/api/v1/scripts/{ai_script['id']}")).status_code == 200
        assert (await alice_client.get(f"/api/v1/tasks/{ai_task['id']}")).status_code == 200
        assert (await alice_client.get(f"/api/v1/runs/{ai_run['id']}")).status_code == 200
        assert (await alice_client.get(f"/scripts/{ai_script['id']}")).status_code == 200
        assert (
            await alice_client.get(f"/api/v1/scripts/{ai_script['id']}/param-history")
        ).status_code == 200
        assert (
            await alice_client.get(f"/api/v1/tasks/{ai_task['id']}/schedule")
        ).status_code == 200
        assert (await alice_client.get(f"/runs/{ai_run['id']}")).status_code == 200
        assert (await alice_client.get("/scripts")).status_code == 200
        assert "ai-script" in (await alice_client.get("/scripts")).text
        assert "ai-task" in (await alice_client.get("/tasks")).text
        assert (await alice_client.get(f"/api/v1/runs/{ai_run['id']}/logs")).status_code == 200

        # Writing to the agent space is forbidden (403) for the creator.
        for method, path, payload in (
            ("patch", f"/api/v1/scripts/{ai_script['id']}", {"name": "nope"}),
            ("post", f"/api/v1/scripts/{ai_script['id']}/archive", None),
            ("post", f"/api/v1/scripts/{ai_script['id']}/duplicate", None),
            ("post", f"/api/v1/scripts/{ai_script['id']}/runs", {"params": {}}),
            ("patch", f"/api/v1/tasks/{ai_task['id']}", {"name": "nope"}),
            ("post", f"/api/v1/tasks/{ai_task['id']}/archive", None),
            ("post", f"/api/v1/tasks/{ai_task['id']}/duplicate", None),
            (
                "put",
                f"/api/v1/tasks/{ai_task['id']}/schedule",
                {"cron": "0 8 * * *", "enabled": True, "allow_dangerous": False},
            ),
            ("delete", f"/api/v1/tasks/{ai_task['id']}/schedule", None),
            ("post", f"/api/v1/tasks/{ai_task['id']}/runs", {"params": {}}),
            ("post", f"/api/v1/runs/{ai_run['id']}/cancel", {}),
            ("post", f"/api/v1/runs/{ai_run['id']}/rerun", {"confirm_dangerous": False}),
            ("delete", f"/api/v1/runs/{ai_run['id']}", None),
        ):
            kwargs = {"json": payload} if payload is not None else {}
            response = await getattr(alice_client, method)(path, **kwargs)
            assert response.status_code == 403, (method, path, response.text)

        for method, path in (
            ("get", f"/scripts/{ai_script['id']}/edit"),
            ("get", f"/scripts/{ai_script['id']}/run"),
            ("get", f"/tasks/{ai_task['id']}/edit"),
            ("get", f"/tasks/{ai_task['id']}/run"),
            ("get", f"/runs/{ai_run['id']}/rerun"),
        ):
            response = await getattr(alice_client, method)(path)
            assert response.status_code == 403, (path, response.text)

        # Bob and admin cannot see Alice's agent space at all.
        for other in (bob_client, admin_client):
            assert (await other.get("/api/v1/scripts")).json()["items"] == []
            assert (await other.get("/api/v1/tasks")).json()["items"] == []
            assert (await other.get("/api/v1/runs")).json()["items"] == []
            assert (await other.get(f"/api/v1/scripts/{ai_script['id']}")).status_code == 404
            assert (await other.get(f"/api/v1/tasks/{ai_task['id']}")).status_code == 404
            assert (await other.get(f"/api/v1/runs/{ai_run['id']}")).status_code == 404
            assert (await other.get(f"/scripts/{ai_script['id']}")).status_code == 404
            assert (await other.get(f"/runs/{ai_run['id']}")).status_code == 404
            assert "ai-script" not in (await other.get("/scripts")).text

        # Agent token only sees its own space.
        ai_scripts = (await ai_client.get("/api/v1/scripts", headers=ai_headers)).json()["items"]
        assert [item["id"] for item in ai_scripts] == [ai_script["id"]]


async def test_agent_cannot_read_human_space(app) -> None:
    await ensure_admin(app)
    alice = await create_human(app, "alice")
    _agent, token = await create_agent(app, "alice-ai", alice["id"])
    async with await make_client(app) as alice_client, await make_client(app) as ai_client:
        await login(alice_client, name="alice", password="pw-alice")
        human_script = await create_script(alice_client, name="human-script")
        human_task = await create_task_api(alice_client, human_script["id"], "human-task")
        human_run = (
            await alice_client.post(
                f"/api/v1/scripts/{human_script['id']}/runs", json={"params": {}}
            )
        ).json()
        headers = {"Authorization": f"Bearer {token}"}
        assert (await ai_client.get("/api/v1/scripts", headers=headers)).json()["items"] == []
        assert (await ai_client.get("/api/v1/tasks", headers=headers)).json()["items"] == []
        assert (await ai_client.get("/api/v1/runs", headers=headers)).json()["items"] == []
        assert (
            await ai_client.get(f"/api/v1/scripts/{human_script['id']}", headers=headers)
        ).status_code == 404
        assert (
            await ai_client.get(f"/api/v1/tasks/{human_task['id']}", headers=headers)
        ).status_code == 404
        assert (
            await ai_client.get(f"/api/v1/runs/{human_run['id']}", headers=headers)
        ).status_code == 404
        assert (
            await ai_client.post(
                f"/api/v1/scripts/{human_script['id']}/runs",
                json={"params": {}},
                headers=headers,
            )
        ).status_code == 404


async def test_human_pages_and_search_do_not_leak_other_spaces(app) -> None:
    await ensure_admin(app)
    await create_human(app, "alice")
    await create_human(app, "bob")
    async with await make_client(app) as alice_client, await make_client(app) as bob_client:
        await login(alice_client, name="alice", password="pw-alice")
        await login(bob_client, name="bob", password="pw-bob")
        for name in ("secret-one", "secret-two"):
            await create_script(alice_client, name=name)
        result = await bob_client.get("/api/v1/scripts?q=secret")
        assert result.status_code == 200
        assert result.json()["items"] == []
        page = await bob_client.get("/scripts?q=secret")
        assert page.status_code == 200
        assert "secret-one" not in page.text
        dashboard = await bob_client.get("/")
        assert dashboard.status_code == 200
        assert "secret-one" not in dashboard.text
        scripts_list = await alice_client.get("/api/v1/scripts?q=secret")
        assert len(scripts_list.json()["items"]) == 2


async def test_param_history_and_dashboard_scoped(app) -> None:
    await ensure_admin(app)
    alice = await create_human(app, "alice")
    await create_human(app, "bob")
    async with await make_client(app) as alice_client, await make_client(app) as bob_client:
        await login(alice_client, name="alice", password="pw-alice")
        await login(bob_client, name="bob", password="pw-bob")
        script = await create_script(alice_client, name="history-script")
        await alice_client.post(f"/api/v1/scripts/{script['id']}/runs", json={"params": {}})
        await asyncio.sleep(0.3)
        history = await alice_client.get(f"/api/v1/scripts/{script['id']}/param-history")
        assert history.status_code == 200
        other_history = await bob_client.get(f"/api/v1/scripts/{script['id']}/param-history")
        assert other_history.status_code == 404
        dashboard = await bob_client.get("/")
        assert dashboard.status_code == 200
        assert "history-script" not in dashboard.text
        api_runs = await bob_client.get("/api/v1/runs")
        assert api_runs.json()["total"] == 0
        # Roles exist for both humans.
        database = app.state.tc.database
        stored = await auth.get_user_by_name(database, "alice")
        assert stored is not None and stored.id == alice["id"]


async def test_scheduler_creates_run_for_agent_space_owner(app) -> None:
    await ensure_admin(app)
    queue: list[str] = []

    class FakeExecutor:
        def wake(self) -> None:
            return None

        def request_cancel(self, run_id: str) -> bool:
            return False

    database: Database = app.state.tc.database
    alice = await create_human(app, "alice")
    agent, _token = await create_agent(app, "ai-sched", alice["id"])
    from task_center.services import runs, schedules, scripts, tasks

    actor = await access.owner_actor(database, agent["id"])
    script = await scripts.create_script(
        database,
        name="agent-scheduled",
        description="",
        executable="echo",
        argv_template=[{"kind": "literal", "value": "hi"}],
        params=[],
        cwd=str(app.state.tc.config.project_root),
        timeout_seconds=60,
        source_command="",
        warnings=[],
        project_root=app.state.tc.config.project_root,
        actor=actor,
    )
    task = await tasks.create_task(
        database,
        app.state.tc.config,
        name="agent task",
        description="",
        script_id=script.id,
        params={},
        actor=actor,
    )
    base = datetime(2026, 11, 15, 6, 59, 30, tzinfo=UTC)
    await schedules.upsert_schedule(
        database,
        app.state.tc.config,
        task["id"],
        cron="* * * * *",
        enabled=True,
        allow_dangerous=False,
        now=base,
        actor=actor,
    )
    manager = SchedulerManager(database, app.state.tc.config, FakeExecutor())  # type: ignore[arg-type]
    result = await manager.tick(now=datetime(2026, 11, 15, 7, 0, 5, tzinfo=UTC))
    assert result.fired == 1
    page = await runs.list_runs(database, task_id=task["id"], actor=actor)
    assert page["total"] == 1
    run = page["items"][0]
    assert run["owner_id"] == agent["id"]
    assert run["actor_id"] == agent["id"]
    assert run["requested_from"] == "schedule"
    assert queue == []
    async with database.session() as session:
        stored = await session.get(Run, run["id"])
        assert stored is not None
        assert stored.owner_id == agent["id"]
        schedule = await session.get(TaskSchedule, task["id"])
        assert schedule is not None
        assert schedule.owner_id == agent["id"]
    # The executor manager still reads run definitions by owner-agnostic system path.
    executor = ExecutorManager(database, app.state.tc.config)
    from task_center.services import runs as runs_service

    loaded = await runs_service.get_run(database, run["id"], system=True)
    assert loaded.owner_id == agent["id"]
    assert executor is not None
