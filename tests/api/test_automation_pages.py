"""Automation unified entry + in-page tabs (issue #27)."""

from __future__ import annotations

import asyncio
import re
import sys
from pathlib import Path

import httpx

from auth_helpers import ensure_admin, login
from plugin_helpers import DEFAULT_PLUGINS, copy_bundled_plugin
from task_center.api.app import create_app
from task_center.config import (
    Config,
    HealthConfig,
    PluginsConfig,
    VisualsConfig,
)
from task_center.services import auth

BASE_URL = "http://127.0.0.1:8765"


def _sidebar(html: str) -> str:
    return html.split('id="app-sidebar"')[1].split("</aside>")[0]


def _active_tab(html: str) -> str:
    matches = re.findall(r'class="tab active" data-automation-tab="([^"]+)"', html)
    assert len(matches) == 1, matches
    return matches[0]


async def _create_script(
    client: httpx.AsyncClient,
    name: str,
    *,
    description: str = "",
    code: str = "print('ok')",
) -> dict:
    command = f'{sys.executable} -c "{code}"'
    parsed = (await client.post("/api/v1/commands/parse", json={"command": command})).json()
    response = await client.post(
        "/api/v1/scripts",
        json={
            "name": name,
            "description": description,
            "executable": parsed["executable"],
            "argv_template": parsed["argv_template"],
            "params": parsed["params"],
            "cwd": str(Path.home()),
            "timeout_seconds": 30,
            "source_command": command,
            "warnings": parsed["warnings"],
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _create_task(
    client: httpx.AsyncClient, script_id: str, name: str, *, description: str = ""
) -> dict:
    response = await client.post(
        "/api/v1/tasks",
        json={
            "name": name,
            "description": description,
            "script_id": script_id,
            "params": {},
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _run_script(client: httpx.AsyncClient, script_id: str) -> dict:
    response = await client.post(
        f"/api/v1/scripts/{script_id}/runs", json={"params": {}, "confirm_dangerous": False}
    )
    assert response.status_code == 202, response.text
    run_id = response.json()["id"]
    for _ in range(100):
        current = (await client.get(f"/api/v1/runs/{run_id}")).json()
        if current["status"] in {"success", "failed", "timed_out", "cancelled", "interrupted"}:
            return current
        await asyncio.sleep(0.05)
    raise AssertionError("run did not finish")


async def test_sidebar_has_single_automation_entry(client: httpx.AsyncClient) -> None:
    page = await client.get("/")
    assert page.status_code == 200
    sidebar = _sidebar(page.text)
    assert 'href="/automation"' in sidebar
    assert 'title="自动化"' in sidebar
    for href in ("/scripts", "/tasks", "/runs"):
        assert f'href="{href}"' not in sidebar, href
    assert sidebar.count('href="/automation"') == 1
    # /automation highlights the sidebar entry.
    auto = await client.get("/automation")
    assert re.search(r'class="active"\s+href="/automation"', _sidebar(auto.text))


async def test_automation_tabs_default_switch_and_invalid_fallback(
    client: httpx.AsyncClient,
) -> None:
    default = await client.get("/automation")
    assert default.status_code == 200
    assert "automation-tabs" in default.text
    assert _active_tab(default.text) == "scripts"
    for tab in ("scripts", "tasks", "runs"):
        assert f'data-automation-tab="{tab}"' in default.text

    tasks_page = await client.get("/automation?tab=tasks")
    assert tasks_page.status_code == 200
    assert _active_tab(tasks_page.text) == "tasks"

    runs_page = await client.get("/automation?tab=runs")
    assert runs_page.status_code == 200
    assert _active_tab(runs_page.text) == "runs"

    invalid = await client.get("/automation?tab=bogus")
    assert invalid.status_code == 200
    assert "UndefinedError" not in invalid.text
    assert _active_tab(invalid.text) == "scripts"


async def test_legacy_urls_render_unified_shell_with_active_tab(
    client: httpx.AsyncClient,
) -> None:
    for path, tab in (("/scripts", "scripts"), ("/tasks", "tasks"), ("/runs", "runs")):
        page = await client.get(path)
        assert page.status_code == 200, path
        assert "automation-tabs" in page.text, path
        assert _active_tab(page.text) == tab, path
        assert "UndefinedError" not in page.text


async def test_top_actions_follow_active_tab(client: httpx.AsyncClient) -> None:
    scripts_page = await client.get("/automation?tab=scripts")
    assert 'href="/scripts/import"' in scripts_page.text
    assert "导入脚本" in scripts_page.text
    assert 'href="/tasks/new"' not in scripts_page.text

    tasks_page = await client.get("/automation?tab=tasks")
    assert 'href="/tasks/new"' in tasks_page.text
    assert "新建任务" in tasks_page.text
    assert "导入脚本" not in tasks_page.text.split('class="top-actions"')[1].split("</div>")[0]

    runs_page = await client.get("/automation?tab=runs")
    top_actions = runs_page.text.split('class="top-actions"')[1].split("</div>")[0]
    assert "导入脚本" not in top_actions
    assert "新建任务" not in top_actions


async def test_scripts_tab_search_combines_with_archive_filter(
    client: httpx.AsyncClient,
) -> None:
    await _create_script(client, "alpha-tool", description="first thing")
    archived = await _create_script(client, "beta-archived", description="alpha in desc")
    assert (await client.post(f"/api/v1/scripts/{archived['id']}/archive")).status_code == 200
    await _create_script(client, "gamma-tool", description="other")

    by_desc = await client.get("/automation?tab=scripts&q=alpha")
    assert by_desc.status_code == 200
    assert "alpha-tool" in by_desc.text
    assert "beta-archived" not in by_desc.text  # archived hidden by default
    assert "gamma-tool" not in by_desc.text

    with_archived = await client.get(
        "/automation",
        params={"tab": "scripts", "q": "alpha", "include_archived": "true"},
    )
    assert "alpha-tool" in with_archived.text
    assert "beta-archived" in with_archived.text
    assert "gamma-tool" not in with_archived.text

    # Clearing search returns the full (unarchived) list.
    cleared = await client.get("/automation?tab=scripts")
    assert "alpha-tool" in cleared.text
    assert "gamma-tool" in cleared.text
    assert "beta-archived" not in cleared.text


async def test_tasks_tab_search_matches_name_description_and_script_name(
    client: httpx.AsyncClient,
) -> None:
    script = await _create_script(client, "deploy-script")
    other_script = await _create_script(client, "unrelated")
    await _create_task(client, script["id"], "nightly-deploy", description="daily job")
    await _create_task(client, other_script["id"], "cleanup", description="has DEPLOY hint")
    await _create_task(client, other_script["id"], "misc", description="nothing")

    by_name = await client.get("/automation?tab=tasks&q=nightly")
    assert "nightly-deploy" in by_name.text
    assert "cleanup" not in by_name.text

    by_script = await client.get("/automation?tab=tasks&q=deploy-script")
    assert "nightly-deploy" in by_script.text
    assert "cleanup" not in by_script.text
    assert "misc" not in by_script.text

    by_desc = await client.get("/automation?tab=tasks&q=DEPLOY")
    assert "nightly-deploy" in by_desc.text
    assert "cleanup" in by_desc.text
    assert "misc" not in by_desc.text


async def test_runs_tab_search_matches_script_task_and_summary(
    client: httpx.AsyncClient,
) -> None:
    script = await _create_script(client, "run-search-script", code="print('unique-marker')")
    task = await _create_task(client, script["id"], "run-search-task")
    run = await _run_script(client, script["id"])
    assert run["summary_text"]

    task_run = (
        await client.post(
            f"/api/v1/tasks/{task['id']}/runs", json={"params": {}, "confirm_dangerous": False}
        )
    ).json()
    for _ in range(100):
        done = (await client.get(f"/api/v1/runs/{task_run['id']}")).json()
        if done["status"] in {"success", "failed", "timed_out", "cancelled", "interrupted"}:
            break
        await asyncio.sleep(0.05)

    by_script = await client.get("/automation?tab=runs&q=run-search-script")
    assert by_script.status_code == 200
    assert run["id"] in by_script.text
    assert task_run["id"] in by_script.text

    by_task = await client.get("/automation?tab=runs&q=run-search-task")
    assert task_run["id"] in by_task.text
    assert f'/runs/{run["id"]}"' not in by_task.text

    by_summary = await client.get("/automation", params={"tab": "runs", "q": "退出码 0"})
    assert run["id"] in by_summary.text
    assert task_run["id"] in by_summary.text

    none = await client.get("/automation?tab=runs&q=definitely-absent-value")
    assert none.status_code == 200
    assert "没有符合条件的运行" in none.text
    assert run["id"] not in none.text


async def test_runs_tab_supports_filters_and_links_from_rows(
    client: httpx.AsyncClient,
) -> None:
    script = await _create_script(client, "linked-script")
    task = await _create_task(client, script["id"], "linked-task")
    run = await _run_script(client, script["id"])
    task_run = (
        await client.post(
            f"/api/v1/tasks/{task['id']}/runs", json={"params": {}, "confirm_dangerous": False}
        )
    ).json()
    for _ in range(100):
        done = (await client.get(f"/api/v1/runs/{task_run['id']}")).json()
        if done["status"] in {"success", "failed", "timed_out", "cancelled", "interrupted"}:
            break
        await asyncio.sleep(0.05)

    # Task row links to runs tab filtered by task_id, showing last status/time.
    tasks_page = await client.get("/automation?tab=tasks")
    assert f'href="/automation?tab=runs&task_id={task["id"]}"' in tasks_page.text
    assert "成功" in tasks_page.text
    assert "尚未运行" not in tasks_page.text

    by_task = await client.get(f"/automation?tab=runs&task_id={task['id']}")
    assert task_run["id"] in by_task.text
    assert f'/runs/{run["id"]}"' not in by_task.text

    # Script row links to runs tab filtered by script_id.
    scripts_page = await client.get("/automation?tab=scripts")
    assert f'href="/automation?tab=runs&script_id={script["id"]}"' in scripts_page.text
    by_script = await client.get(f"/automation?tab=runs&script_id={script['id']}")
    assert run["id"] in by_script.text
    assert task_run["id"] in by_script.text

    by_status = await client.get("/automation?tab=runs&status=failed")
    assert run["id"] not in by_status.text
    assert "没有符合条件的运行" in by_status.text


async def test_task_row_shows_failed_badge_and_not_run_state(
    client: httpx.AsyncClient, app
) -> None:
    script = await _create_script(client, "fail-script", code="import sys; sys.exit(3)")
    failed_task = await _create_task(client, script["id"], "failing-task")
    idle_task = await _create_task(client, script["id"], "idle-task")
    response = await client.post(
        f"/api/v1/tasks/{failed_task['id']}/runs",
        json={"params": {}, "confirm_dangerous": False},
    )
    assert response.status_code == 202, response.text
    run_id = response.json()["id"]
    for _ in range(200):
        current = (await client.get(f"/api/v1/runs/{run_id}")).json()
        if current["status"] in {"success", "failed", "timed_out", "cancelled", "interrupted"}:
            break
        await asyncio.sleep(0.05)
    assert current["status"] == "failed"

    tasks_page = await client.get("/automation?tab=tasks")
    assert tasks_page.status_code == 200
    row_failed = tasks_page.text.split("failing-task")[1].split("</tr>")[0]
    assert "status-failed" in row_failed
    assert "失败" in row_failed
    row_idle = tasks_page.text.split("idle-task")[1].split("</tr>")[0]
    assert "尚未运行" in row_idle

    # API output also carries the latest status (additive, owner-scoped).
    items = (await client.get("/api/v1/tasks")).json()["items"]
    by_id = {item["id"]: item for item in items}
    assert by_id[failed_task["id"]]["last_run_status"] == "failed"
    assert by_id[failed_task["id"]]["last_run_at"]
    assert by_id[idle_task["id"]]["last_run_status"] is None
    assert by_id[idle_task["id"]]["last_run_at"] is None


async def test_empty_states_distinguish_filtered_and_unfiltered(
    client: httpx.AsyncClient,
) -> None:
    scripts = await client.get("/automation?tab=scripts&q=missing")
    assert "没有符合条件的脚本" in scripts.text
    assert "查看全部脚本" in scripts.text
    assert 'href="/scripts/import"' in scripts.text

    tasks = await client.get("/automation?tab=tasks&q=missing")
    assert "没有符合条件的任务" in tasks.text
    assert "查看全部任务" in tasks.text
    assert 'href="/tasks/new"' in tasks.text

    runs = await client.get("/automation?tab=runs&q=missing")
    assert "没有符合条件的运行" in runs.text
    assert "查看全部运行" in runs.text

    # Fresh (unfiltered) tabs show the onboarding empty states.
    plain_scripts = await client.get("/automation?tab=scripts")
    assert "还没有脚本" in plain_scripts.text
    plain_tasks = await client.get("/automation?tab=tasks")
    assert "还没有任务" in plain_tasks.text
    plain_runs = await client.get("/automation?tab=runs")
    assert "还没有运行记录" in plain_runs.text


async def test_tab_links_drop_other_tab_filters_and_pagination_keeps_them(
    client: httpx.AsyncClient,
) -> None:
    script = await _create_script(client, "paging-script")
    task = await _create_task(client, script["id"], "paging-task")
    for _ in range(3):
        await _run_script(client, script["id"])

    runs_page = await client.get(
        "/automation", params={"tab": "runs", "status": "success", "task_id": task["id"]}
    )
    html = runs_page.text
    # Tab links from runs keep q only, never runs-only filters.
    tab_hrefs = re.findall(r'data-automation-tab="([^"]+)"\s+href="([^"]+)"', html)
    by_tab = {name: href for name, href in tab_hrefs}
    assert "status=" not in by_tab["scripts"]
    assert "task_id=" not in by_tab["scripts"]
    assert "tab=tasks" in by_tab["tasks"]
    assert "status=success" in by_tab["runs"]
    assert "task_id=" in by_tab["runs"]

    # Tasks include_archived is not carried into the runs tab link.
    tasks_page = await client.get(
        "/automation", params={"tab": "tasks", "include_archived": "true", "q": "paging"}
    )
    task_tabs = dict(re.findall(r'data-automation-tab="([^"]+)"\s+href="([^"]+)"', tasks_page.text))
    assert "include_archived" in task_tabs["scripts"]
    assert "include_archived" in task_tabs["tasks"]
    assert "include_archived" not in task_tabs["runs"]
    assert "q=paging" in task_tabs["runs"]

    page = await client.get(
        "/automation",
        params={"tab": "runs", "script_id": script["id"], "status": "success", "q": "paging"},
    )
    assert page.status_code == 200
    # With <=50 runs no pager is shown, but filters stay in the form.
    assert 'name="script_id" value="' + script["id"] + '"' in page.text
    assert 'name="status"' in page.text
    assert 'value="paging"' in page.text
    assert 'name="tab" value="runs"' in page.text
    assert 'action="/automation"' in page.text


async def test_runs_pagination_links_keep_tab_and_filters(client: httpx.AsyncClient, app) -> None:
    script = await _create_script(client, "many-runs-script")
    from task_center.services import runs as runs_service
    from task_center.storage.models import Run

    database = app.state.tc.database
    admin = await auth.get_user_by_name(database, "admin")
    assert admin is not None
    actor = auth.auth_user(admin)

    async with database.write_lock, database.session() as session:
        for index in range(55):
            session.add(
                Run(
                    id=f"r_page{index:02d}",
                    owner_id=actor.id,
                    actor_id=actor.id,
                    script_id=script["id"],
                    task_id=None,
                    script_version=1,
                    script_name=script["name"],
                    task_name=None,
                    params={},
                    definition={},
                    argv=[],
                    command_preview="x",
                    cwd=str(Path.home()),
                    status="success",
                    created_at=f"2026-12-01T00:00:{index:02d}+00:00",
                    requested_from="web",
                )
            )
        await session.commit()
    page = await client.get(
        "/automation",
        params={"tab": "runs", "script_id": script["id"], "status": "success"},
    )
    assert page.status_code == 200
    next_href = re.search(r'class="btn small" href="([^"]+)">下一页', page.text)
    assert next_href is not None
    href = next_href.group(1).replace("&amp;", "&")
    assert "tab=runs" in href
    assert "script_id=" in href
    assert "status=success" in href
    assert "offset=50" in href
    second = await client.get(href)
    assert second.status_code == 200
    prev_href = re.search(r'class="btn small" href="([^"]+)">上一页', second.text)
    assert prev_href is not None
    prev = prev_href.group(1).replace("&amp;", "&")
    assert "tab=runs" in prev
    assert "script_id=" in prev
    assert "status=success" in prev
    listed = await runs_service.list_runs(
        database, script_id=script["id"], status="success", actor=actor, limit=50
    )
    assert listed["total"] == 55


async def test_owner_isolation_on_unified_tabs_search_and_lists(app) -> None:
    await ensure_admin(app)
    database = app.state.tc.database
    await auth.create_user(database, name="alice-auto", password="pw-alice-auto")
    await auth.create_user(database, name="bob-auto", password="pw-bob-auto")
    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=BASE_URL
        ) as alice_client,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL) as bob_client,
    ):
        await login(alice_client, name="alice-auto", password="pw-alice-auto")
        await login(bob_client, name="bob-auto", password="pw-bob-auto")
        script = await _create_script(
            alice_client, "alice-secret-script", description="secret desc"
        )
        task = await _create_task(alice_client, script["id"], "alice-secret-task")
        run = await _run_script(alice_client, script["id"])

        for query in ("", "secret", "alice"):
            for tab, needle in (
                ("scripts", "alice-secret-script"),
                ("tasks", "alice-secret-task"),
                ("runs", run["id"]),
            ):
                page = await bob_client.get("/automation", params={"tab": tab, "q": query})
                assert page.status_code == 200, (tab, query)
                assert needle not in page.text, (tab, query, needle)
                assert "UndefinedError" not in page.text

        # SQL-ish search input is parameterized and leaks nothing.
        injection = await bob_client.get(
            "/automation", params={"tab": "scripts", "q": "' OR 1=1 --"}
        )
        assert injection.status_code == 200
        assert "alice-secret-script" not in injection.text

        # Alice sees her own items through each tab.
        for tab, needle in (
            ("scripts", "alice-secret-script"),
            ("tasks", "alice-secret-task"),
            ("runs", run["id"]),
        ):
            page = await alice_client.get("/automation", params={"tab": tab, "q": "secret"})
            assert page.status_code == 200, tab
            assert needle in page.text, (tab, needle)
        assert task["id"]


async def test_disabled_and_unloaded_plugin_hides_automation_entry(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    for plugin_id in DEFAULT_PLUGINS:
        copy_bundled_plugin(root, plugin_id)
    config = Config(
        project_root=root,
        config_path=None,
        data_dir=root / "var",
        database_path=root / "var" / "task-center.db",
        logs_dir=root / "var" / "logs",
        allowed_roots=(root, Path.home().resolve()),
        max_parallel=2,
        max_queue=50,
        default_timeout=60,
        open_browser=False,
        scheduler_enabled=False,
        artifact_roots=(root / "var" / "radar",),
        artifact_upload_dir=root / "var" / "uploads",
        visuals=VisualsConfig(
            imagekit_path=root / "missing-imagekit",
            output_dir=root / "output" / "visuals",
        ),
        health=HealthConfig(data_dir=root / "var" / "health"),
        plugins=PluginsConfig(),
    )
    application = create_app(config)
    async with application.router.lifespan_context(application):
        await ensure_admin(application)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=application), base_url=BASE_URL
        ) as client:
            await login(client)
            # Disabled by default: automation page/API absent and nav hidden.
            assert (await client.get("/automation", follow_redirects=False)).status_code == 404
            assert (await client.get("/scripts", follow_redirects=False)).status_code == 404
            sidebar = _sidebar((await client.get("/")).text)
            assert 'href="/automation"' not in sidebar
            assert (await client.get("/api/v1/scripts")).status_code == 404

            enabled = await client.post(
                "/settings/plugins/automation/enable", follow_redirects=False
            )
            assert enabled.status_code == 303
            assert (await client.get("/automation")).status_code == 200
            sidebar_on = _sidebar((await client.get("/")).text)
            assert 'href="/automation"' in sidebar_on
            for href in ("/scripts", "/tasks", "/runs"):
                assert f'href="{href}"' not in sidebar_on, href

            disabled = await client.post(
                "/settings/plugins/automation/disable", follow_redirects=False
            )
            assert disabled.status_code == 303
            assert (await client.get("/automation", follow_redirects=False)).status_code == 404
            sidebar_off = _sidebar((await client.get("/")).text)
            assert 'href="/automation"' not in sidebar_off
