from __future__ import annotations

import asyncio
import shlex
import sys
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from auth_helpers import authed_client
from task_center.api.app import create_app
from task_center.services import commands, results


async def wait_for_run(client: httpx.AsyncClient, run_id: str, *, timeout: float = 10.0) -> dict:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        response = await client.get(f"/api/v1/runs/{run_id}")
        assert response.status_code == 200
        data = response.json()
        if data["status"] in {"success", "failed", "timed_out", "cancelled", "interrupted"}:
            return data
        await asyncio.sleep(0.1)
    raise AssertionError(f"run {run_id} did not finish in {timeout}s")


async def create_script(
    client: httpx.AsyncClient, name: str, code: str, *, timeout: int = 30
) -> dict:
    command = f'{sys.executable} -c "{code}"'
    parsed = (await client.post("/api/v1/commands/parse", json={"command": command})).json()
    response = await client.post(
        "/api/v1/scripts",
        json={
            "name": name,
            "description": "test",
            "executable": parsed["executable"],
            "argv_template": parsed["argv_template"],
            "params": parsed["params"],
            "cwd": str(Path.home()),
            "timeout_seconds": timeout,
            "source_command": command,
            "warnings": parsed["warnings"],
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


async def test_health_without_token(app) -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765"
    ) as bare:
        response = await bare.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


async def test_api_requires_login(app) -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765"
    ) as bare:
        response = await bare.get("/api/v1/scripts")
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthenticated"


async def test_import_run_and_view(client: httpx.AsyncClient) -> None:
    script = await create_script(client, "hello", "print('api hello')")
    page = await client.get("/scripts/import")
    assert page.status_code == 200
    assert 'name="tc-token"' not in page.text

    response = await client.post(
        f"/api/v1/scripts/{script['id']}/runs",
        json={"params": {}, "confirm_dangerous": False},
    )
    assert response.status_code == 202, response.text
    run = response.json()
    final = await wait_for_run(client, run["id"])
    assert final["status"] == "success"
    assert final["exit_code"] == 0
    assert "执行成功" in final["summary_text"]

    logs = await client.get(f"/api/v1/runs/{run['id']}/logs?stream=stdout")
    assert logs.status_code == 200
    assert "api hello" in logs.text

    detail_page = await client.get(f"/runs/{run['id']}")
    assert detail_page.status_code == 200
    assert "执行摘要" in detail_page.text


async def test_task_preview_and_run(client: httpx.AsyncClient) -> None:
    script = await create_script(client, "task script", "print('task run')")
    response = await client.post(
        "/api/v1/tasks",
        json={
            "name": "my task",
            "description": "saved",
            "script_id": script["id"],
            "params": {},
        },
    )
    assert response.status_code == 201, response.text
    task = response.json()
    assert task["valid"] is True

    preview = await client.post(f"/api/v1/scripts/{script['id']}/preview", json={"params": {}})
    assert preview.status_code == 200
    assert preview.json()["ok"] is True
    assert (
        "python" in preview.json()["command_preview"]
        or "Python" in preview.json()["command_preview"]
    )

    page = await client.get(f"/tasks/{task['id']}")
    assert page.status_code == 200
    run_page = await client.get(f"/tasks/{task['id']}/run")
    assert run_page.status_code == 200
    assert "run-data" in run_page.text

    response = await client.post(
        f"/api/v1/tasks/{task['id']}/runs",
        json={"params": {}, "confirm_dangerous": False},
    )
    assert response.status_code == 202, response.text
    final = await wait_for_run(client, response.json()["id"])
    assert final["status"] == "success"
    assert final["task_name"] == "my task"


async def test_fs_roots_and_path_traversal(client: httpx.AsyncClient, config) -> None:
    roots = await client.get("/api/v1/fs/roots")
    assert roots.status_code == 200
    assert roots.json()["roots"]

    outside = await client.get("/api/v1/fs/list", params={"path": "/etc"})
    assert outside.status_code == 403
    assert outside.json()["error"]["code"] == "path_not_allowed"

    listing = await client.get("/api/v1/fs/list", params={"path": str(config.project_root)})
    assert listing.status_code == 200
    assert listing.json()["path"] == str(config.project_root)


async def test_timeout(client: httpx.AsyncClient) -> None:
    script = await create_script(client, "slow", "import time; time.sleep(10)", timeout=1)
    response = await client.post(
        f"/api/v1/scripts/{script['id']}/runs",
        json={"params": {}, "confirm_dangerous": False},
    )
    assert response.status_code == 202, response.text
    final = await wait_for_run(client, response.json()["id"], timeout=15)
    assert final["status"] == "timed_out"
    assert final["error_type"] == "timeout"


async def test_unknown_param_rejected(client: httpx.AsyncClient) -> None:
    script = await create_script(client, "param script", "print('x')")
    response = await client.post(
        f"/api/v1/scripts/{script['id']}/runs",
        json={"params": {"p_unknown": "x"}},
    )
    assert response.status_code == 422


async def test_cancel_running(client: httpx.AsyncClient) -> None:
    script = await create_script(client, "cancel me", "import time; time.sleep(10)", timeout=30)
    response = await client.post(
        f"/api/v1/scripts/{script['id']}/runs",
        json={"params": {}, "confirm_dangerous": False},
    )
    run = response.json()
    for _ in range(50):
        current = (await client.get(f"/api/v1/runs/{run['id']}")).json()
        if current["status"] == "running":
            break
        await asyncio.sleep(0.1)
    else:
        raise AssertionError("run did not start")
    cancel = await client.post(f"/api/v1/runs/{run['id']}/cancel")
    assert cancel.status_code == 200
    final = await wait_for_run(client, run["id"], timeout=10)
    assert final["status"] in {"cancelled", "failed"}


async def test_failure_summary_and_edit_form(client: httpx.AsyncClient, config) -> None:
    script = await create_script(
        client, "failing", "import sys; print('boom', file=sys.stderr); sys.exit(3)"
    )
    response = await client.post(
        f"/api/v1/scripts/{script['id']}/runs",
        json={"params": {}, "confirm_dangerous": False},
    )
    final = await wait_for_run(client, response.json()["id"])
    assert final["status"] == "failed"
    assert final["exit_code"] == 3
    assert final["error_type"] == "nonzero_exit"
    assert final["summary"]["error_excerpt"] == "boom"

    param_id = script["params"][0]["id"]
    form = {
        "name": "failing edited",
        "description": "edited",
        "cwd": str(Path.home()),
        "timeout_seconds": "45",
        f"param__{param_id}__key": "arg1",
        f"param__{param_id}__label": "代码",
        f"param__{param_id}__type": "text",
        f"param__{param_id}__default": "print('edited')",
        f"param__{param_id}__path_kind": "any",
        f"param__{param_id}__choices": "",
        f"param__{param_id}__description": "",
        f"param__{param_id}__required": "on",
        f"param__{param_id}__must_exist": "on",
    }
    edit_page = await client.get(f"/scripts/{script['id']}/edit")
    assert 'name="token"' not in edit_page.text
    updated = await client.post(f"/scripts/{script['id']}/edit", data=form, follow_redirects=False)
    assert updated.status_code == 303, updated.text
    detail = (await client.get(f"/api/v1/scripts/{script['id']}")).json()
    assert detail["name"] == "failing edited"
    assert detail["timeout_seconds"] == 45


async def test_run_form_embeds_initial_params(client: httpx.AsyncClient) -> None:
    import html
    import json

    script = await create_script(client, "embed params", "print('embed')")
    page = await client.get(f"/scripts/{script['id']}/run")
    assert page.status_code == 200
    match = __import__("re").search(r'data-json="([^"]*)"', page.text)
    assert match is not None
    data = json.loads(html.unescape(match.group(1)))
    assert data["mode"] == "run"
    assert data["script"]["id"] == script["id"]
    assert data["initial_params"]


async def test_save_as_task_in_one_call(client: httpx.AsyncClient) -> None:
    script = await create_script(client, "one call", "print('one call')")
    response = await client.post(
        f"/api/v1/scripts/{script['id']}/runs",
        json={
            "params": {},
            "save_as_task": {"name": "one call task", "description": "saved"},
            "confirm_dangerous": False,
        },
    )
    assert response.status_code == 202, response.text
    run = response.json()
    assert run["task_name"] == "one call task"
    final = await wait_for_run(client, run["id"])
    assert final["status"] == "success"
    tasks = (await client.get("/api/v1/tasks")).json()["items"]
    assert any(task["name"] == "one call task" for task in tasks)


async def test_cd_prefix_and_python_script_import(client: httpx.AsyncClient, config) -> None:
    scripts_dir = config.project_root / "scripts"
    scripts_dir.mkdir()
    script_file = scripts_dir / "merge.py"
    script_file.write_text("import sys\nprint('ARGS', sys.argv[1:])\n")
    a_path = config.project_root / "a path"
    b_path = config.project_root / "b path"
    command = (
        f'cd {scripts_dir} && {sys.executable} {script_file.name} --a "{a_path}" --b "{b_path}"'
    )
    parsed_response = await client.post("/api/v1/commands/parse", json={"command": command})
    assert parsed_response.status_code == 200, parsed_response.text
    parsed = parsed_response.json()
    assert parsed["suggested_cwd"] == str(scripts_dir.resolve())
    assert parsed["recipe"] == "python"
    assert parsed["command"].startswith(sys.executable)
    assert all(param["default"] != script_file.name for param in parsed["params"])
    assert [param["default"] for param in parsed["params"]] == [str(a_path), str(b_path)]

    created = await client.post(
        "/api/v1/scripts",
        json={
            "name": "cd python script",
            "description": "",
            "executable": parsed["executable"],
            "argv_template": parsed["argv_template"],
            "params": parsed["params"],
            "cwd": parsed["suggested_cwd"],
            "timeout_seconds": 30,
            "source_command": command,
            "warnings": parsed["warnings"],
        },
    )
    assert created.status_code == 201, created.text
    script = created.json()
    run = await client.post(
        f"/api/v1/scripts/{script['id']}/runs",
        json={"params": {}, "confirm_dangerous": False},
    )
    assert run.status_code == 202, run.text
    final = await wait_for_run(client, run.json()["id"])
    assert final["status"] == "success"
    assert "ARGS" in (await client.get(f"/api/v1/runs/{run.json()['id']}/logs?stream=stdout")).text


async def test_parse_uv_run_suggests_project_root(client: httpx.AsyncClient, config) -> None:
    script = config.project_root / "scripts" / "fetch" / "fetch_all.py"
    script.parent.mkdir(parents=True)
    script.write_text("print('ok')\n")
    home = config.project_root / "home"
    home.mkdir()

    response = await client.post(
        "/api/v1/commands/parse",
        json={"command": "uv run python scripts/fetch/fetch_all.py", "cwd": str(home)},
    )
    assert response.status_code == 200, response.text
    parsed = response.json()
    assert parsed["recipe"] == "python"
    assert parsed["executable"] == "uv"
    assert parsed["script"] == "scripts/fetch/fetch_all.py"
    assert parsed["script_path"] == str(script.resolve())
    assert parsed["suggested_cwd"] == str(config.project_root.resolve())
    assert parsed["params"] == []
    assert any("项目根目录" in note for note in parsed["notes"])


async def test_parse_help_names_present_options(client: httpx.AsyncClient, config) -> None:
    script = config.project_root / "scripts" / "demo_cli.py"
    script.parent.mkdir(parents=True)
    script.write_text(
        "import argparse\n"
        "parser = argparse.ArgumentParser()\n"
        "parser.add_argument('--source', choices=['a', 'b'], help='source')\n"
        "parser.add_argument('--timeout', type=float, help='timeout')\n"
        "parser.add_argument('-v', '--verbose', action='store_true', help='verbose')\n"
        "parser.parse_args()\n"
    )
    command = shlex.join([sys.executable, str(script), "--source", "a", "--timeout", "5", "-v"])

    response = await client.post(
        "/api/v1/commands/parse",
        json={
            "command": command,
            "cwd": str(config.project_root),
            "introspect": True,
        },
    )
    assert response.status_code == 200, response.text
    parsed = response.json()
    params = {param["key"]: param for param in parsed["params"]}
    assert set(params) == {"source", "timeout"}
    assert params["source"]["type"] == "select"
    assert params["source"]["choices"] == ["a", "b"]
    assert params["source"]["default"] == "a"
    assert params["timeout"]["type"] == "number"
    assert params["timeout"]["default"] == 5
    assert any(item.get("value") == "-v" for item in parsed["argv_template"])
    assert any("--help" in note for note in parsed["notes"])
    assert not any("读取 --help 失败" in warning for warning in parsed["warnings"])


async def test_parse_help_failure_is_warning(client: httpx.AsyncClient, config) -> None:
    script = config.project_root / "scripts" / "no_help.py"
    script.parent.mkdir(parents=True)
    script.write_text("print('hello')\n")
    command = shlex.join([sys.executable, str(script)])

    response = await client.post(
        "/api/v1/commands/parse",
        json={
            "command": command,
            "cwd": str(config.project_root),
            "introspect": True,
        },
    )
    assert response.status_code == 200, response.text
    parsed = response.json()
    assert parsed["params"] == []
    assert any("--help" in warning for warning in parsed["warnings"])


async def test_parse_help_skips_non_python(
    client: httpx.AsyncClient,
) -> None:
    response = await client.post(
        "/api/v1/commands/parse",
        json={"command": "echo hi", "introspect": True},
    )
    assert response.status_code == 200, response.text
    parsed = response.json()
    assert any("仅支持 Python" in warning for warning in parsed["warnings"])


async def test_parse_help_timeout_is_warning(
    client: httpx.AsyncClient, config, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = config.project_root / "scripts" / "slow_help.py"
    script.parent.mkdir(parents=True)
    script.write_text("import time\ntime.sleep(5)\n")
    command = shlex.join([sys.executable, str(script)])
    monkeypatch.setattr(commands, "HELP_TIMEOUT_SECONDS", 0.2)

    response = await client.post(
        "/api/v1/commands/parse",
        json={
            "command": command,
            "cwd": str(config.project_root),
            "introspect": True,
        },
    )
    assert response.status_code == 200, response.text
    parsed = response.json()
    assert any("超时" in warning for warning in parsed["warnings"])


async def test_parse_help_with_relative_cd_prefix(client: httpx.AsyncClient, config) -> None:
    scripts_dir = config.project_root / "scripts"
    scripts_dir.mkdir()
    script = scripts_dir / "demo_cli.py"
    script.write_text(
        "import argparse\n"
        "parser = argparse.ArgumentParser()\n"
        "parser.add_argument('--timeout', type=float, help='timeout')\n"
        "parser.parse_args()\n"
    )
    command = f"cd scripts && {shlex.join([sys.executable, script.name, '--timeout', '5'])}"

    response = await client.post(
        "/api/v1/commands/parse",
        json={
            "command": command,
            "cwd": str(config.project_root),
            "introspect": True,
        },
    )
    assert response.status_code == 200, response.text
    parsed = response.json()
    assert parsed["suggested_cwd"] == str(scripts_dir.resolve())
    assert parsed["original_command"] == command
    assert parsed["command"].startswith(sys.executable)
    params = {param["key"]: param for param in parsed["params"]}
    assert params["timeout"]["type"] == "number"
    assert params["timeout"]["default"] == 5


async def test_task_schedule_crud_and_pages(client: httpx.AsyncClient) -> None:
    script = await create_script(client, "scheduled script", "print('scheduled')")
    created = await client.post(
        "/api/v1/tasks",
        json={
            "name": "scheduled task",
            "description": "",
            "script_id": script["id"],
            "params": {},
        },
    )
    assert created.status_code == 201, created.text
    task = created.json()

    empty = await client.get(f"/api/v1/tasks/{task['id']}/schedule")
    assert empty.status_code == 200
    assert empty.json()["schedule"] is None

    saved = await client.put(
        f"/api/v1/tasks/{task['id']}/schedule",
        json={
            "cron": "0 7 * * *",
            "enabled": True,
            "allow_dangerous": False,
            "success_policy": "pause_until_next_month",
        },
    )
    assert saved.status_code == 200, saved.text
    schedule = saved.json()
    assert schedule["cron"] == "0 7 * * *"
    assert schedule["enabled"] is True
    assert schedule["next_run_at"]
    assert schedule["timezone"] == "Asia/Shanghai"
    assert schedule["success_policy"] == "pause_until_next_month"
    assert schedule["last_success_at"] is None

    kept = await client.put(
        f"/api/v1/tasks/{task['id']}/schedule",
        json={"cron": "0 7 * * *", "enabled": True, "allow_dangerous": False},
    )
    assert kept.status_code == 200
    assert kept.json()["success_policy"] == "pause_until_next_month"

    detail = await client.get(f"/tasks/{task['id']}")
    assert detail.status_code == 200
    assert "0 7 * * *" in detail.text
    assert "下一次运行" in detail.text
    assert "暂停到次月第一次触发" in detail.text

    tasks_page = await client.get("/tasks")
    assert tasks_page.status_code == 200
    assert "0 7 * * *" in tasks_page.text
    assert "下次" in tasks_page.text

    deleted = await client.delete(f"/api/v1/tasks/{task['id']}/schedule")
    assert deleted.status_code == 200
    assert (await client.get(f"/api/v1/tasks/{task['id']}/schedule")).json()["schedule"] is None


async def test_task_schedule_rejects_invalid_cron(client: httpx.AsyncClient) -> None:
    script = await create_script(client, "invalid cron script", "print('x')")
    task = (
        await client.post(
            "/api/v1/tasks",
            json={
                "name": "invalid cron task",
                "description": "",
                "script_id": script["id"],
                "params": {},
            },
        )
    ).json()
    response = await client.put(
        f"/api/v1/tasks/{task['id']}/schedule",
        json={"cron": "0 7 * *", "enabled": True, "allow_dangerous": False},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_schedule"


async def test_task_schedule_rejects_invalid_success_policy(
    client: httpx.AsyncClient,
) -> None:
    script = await create_script(client, "invalid policy script", "print('x')")
    task = (
        await client.post(
            "/api/v1/tasks",
            json={
                "name": "invalid policy task",
                "description": "",
                "script_id": script["id"],
                "params": {},
            },
        )
    ).json()
    response = await client.put(
        f"/api/v1/tasks/{task['id']}/schedule",
        json={
            "cron": "0 7 * * *",
            "enabled": True,
            "allow_dangerous": False,
            "success_policy": "unknown",
        },
    )
    assert response.status_code == 422


async def test_task_schedule_rejects_dangerous_without_ack(
    client: httpx.AsyncClient, config
) -> None:
    script = await client.post(
        "/api/v1/scripts",
        json={
            "name": "danger script",
            "description": "",
            "executable": "rm",
            "argv_template": [
                {"kind": "literal", "value": "-f"},
                {"kind": "literal", "value": "x"},
            ],
            "params": [],
            "cwd": str(config.project_root),
            "timeout_seconds": 30,
            "source_command": "",
            "warnings": [],
        },
    )
    assert script.status_code == 201, script.text
    task = (
        await client.post(
            "/api/v1/tasks",
            json={
                "name": "danger task",
                "description": "",
                "script_id": script.json()["id"],
                "params": {},
            },
        )
    ).json()
    response = await client.put(
        f"/api/v1/tasks/{task['id']}/schedule",
        json={"cron": "0 7 * * *", "enabled": True, "allow_dangerous": False},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "dangerous_confirmation_required"


async def test_task_schedule_rejects_archived_task(client: httpx.AsyncClient) -> None:
    script = await create_script(client, "archived schedule", "print('x')")
    task = (
        await client.post(
            "/api/v1/tasks",
            json={
                "name": "archived schedule task",
                "description": "",
                "script_id": script["id"],
                "params": {},
            },
        )
    ).json()
    archived = await client.post(f"/api/v1/tasks/{task['id']}/archive")
    assert archived.status_code == 200
    response = await client.put(
        f"/api/v1/tasks/{task['id']}/schedule",
        json={"cron": "0 7 * * *", "enabled": True, "allow_dangerous": False},
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "task_archived"


async def test_task_schedule_form_submit_and_delete(client: httpx.AsyncClient) -> None:
    script = await create_script(client, "schedule form script", "print('form')")
    task = (
        await client.post(
            "/api/v1/tasks",
            json={
                "name": "schedule form task",
                "description": "",
                "script_id": script["id"],
                "params": {},
            },
        )
    ).json()
    page = await client.get(f"/tasks/{task['id']}")
    assert 'name="tc-token"' not in page.text

    saved = await client.post(
        f"/tasks/{task['id']}/schedule",
        data={
            "cron": "*/15 * * * *",
            "enabled": "on",
            "success_policy": "pause_until_next_month",
        },
        follow_redirects=False,
    )
    assert saved.status_code == 303, saved.text
    detail = await client.get(f"/tasks/{task['id']}")
    assert "*/15 * * * *" in detail.text
    assert "下一次运行" in detail.text
    schedule = (await client.get(f"/api/v1/tasks/{task['id']}/schedule")).json()["schedule"]
    assert schedule["success_policy"] == "pause_until_next_month"

    deleted = await client.post(
        f"/tasks/{task['id']}/schedule/delete",
        follow_redirects=False,
    )
    assert deleted.status_code == 303, deleted.text
    assert (await client.get(f"/api/v1/tasks/{task['id']}/schedule")).json()["schedule"] is None


async def test_origin_allows_loopback_forwarded_port(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/api/v1/commands/parse",
        json={"command": "echo hi"},
        headers={"Origin": "http://127.0.0.1:3080"},
    )
    assert response.status_code == 200, response.text


async def test_origin_rejects_foreign_origin(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/api/v1/commands/parse",
        json={"command": "echo hi"},
        headers={"Origin": "http://evil.example"},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "origin_invalid"


async def test_origin_allows_same_lan_host(config) -> None:
    application = create_app(replace(config, host="0.0.0.0"))
    async with (
        application.router.lifespan_context(application),
        authed_client(application, base_url="http://192.168.1.10:8765") as lan,
    ):
        response = await lan.post(
            "/api/v1/commands/parse",
            json={"command": "echo hi"},
            headers={"Origin": "http://192.168.1.10:8765"},
        )
        assert response.status_code == 200, response.text


async def test_origin_allows_forwarded_host_with_wildcard_bind(config) -> None:
    """A wildcard bind must accept the host the browser actually used."""
    application = create_app(replace(config, host="0.0.0.0"))
    async with (
        application.router.lifespan_context(application),
        authed_client(application, base_url="http://0.0.0.0:8765") as bound,
    ):
        response = await bound.post(
            "/api/v1/commands/parse",
            json={"command": "echo hi"},
            headers={
                "Host": "192.168.1.10:8765",
                "Origin": "http://192.168.1.10:8765",
            },
        )
        assert response.status_code == 200, response.text


async def test_origin_allows_forwarded_hostname(config) -> None:
    application = create_app(replace(config, host="0.0.0.0"))
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as proxied,
    ):
        response = await proxied.post(
            "/api/v1/commands/parse",
            json={"command": "echo hi"},
            headers={
                "Host": "radar.example.com",
                "Origin": "https://radar.example.com",
            },
        )
        assert response.status_code == 200, response.text


async def test_origin_rejects_mismatched_port(config) -> None:
    application = create_app(replace(config, host="0.0.0.0"))
    async with (
        application.router.lifespan_context(application),
        authed_client(application, base_url="http://0.0.0.0:8765") as bound,
    ):
        response = await bound.post(
            "/api/v1/commands/parse",
            json={"command": "echo hi"},
            headers={
                "Host": "192.168.1.10:8765",
                "Origin": "http://192.168.1.10:9999",
            },
        )
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "origin_invalid"


async def test_origin_allows_browser_same_origin_behind_proxy(config) -> None:
    """Sec-Fetch-Site stays correct even when a proxy rewrites Host."""
    application = create_app(replace(config, host="0.0.0.0"))
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as proxied,
    ):
        response = await proxied.post(
            "/api/v1/commands/parse",
            json={"command": "echo hi"},
            headers={
                "Host": "127.0.0.1:8765",
                "Origin": "http://203.0.113.10:8324",
                "Sec-Fetch-Site": "same-origin",
            },
        )
        assert response.status_code == 200, response.text


async def test_origin_rejects_cross_site_browser_request(config) -> None:
    application = create_app(replace(config, host="0.0.0.0"))
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as proxied,
    ):
        response = await proxied.post(
            "/api/v1/commands/parse",
            json={"command": "echo hi"},
            headers={
                "Host": "127.0.0.1:8765",
                "Origin": "http://203.0.113.10:8324",
                "Sec-Fetch-Site": "cross-site",
            },
        )
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "origin_invalid"


async def test_origin_allows_x_forwarded_host(config) -> None:
    application = create_app(replace(config, host="0.0.0.0"))
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as proxied,
    ):
        response = await proxied.post(
            "/api/v1/commands/parse",
            json={"command": "echo hi"},
            headers={
                "Host": "127.0.0.1:8765",
                "X-Forwarded-Host": "radar.example.com",
                "Origin": "https://radar.example.com",
            },
        )
        assert response.status_code == 200, response.text


async def test_origin_rejects_mismatched_x_forwarded_host(config) -> None:
    application = create_app(replace(config, host="0.0.0.0"))
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as proxied,
    ):
        response = await proxied.post(
            "/api/v1/commands/parse",
            json={"command": "echo hi"},
            headers={
                "Host": "127.0.0.1:8765",
                "X-Forwarded-Host": "radar.example.com",
                "Origin": "https://evil.example",
            },
        )
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "origin_invalid"


async def test_upload_allows_matching_origin_with_wildcard_bind(config) -> None:
    application = create_app(replace(config, host="0.0.0.0"))
    async with (
        application.router.lifespan_context(application),
        authed_client(application, base_url="http://0.0.0.0:8765") as bound,
    ):
        response = await bound.post(
            "/uploads",
            files={"file": ("remote.md", "# Remote\n", "text/markdown")},
            headers={
                "Host": "192.168.1.10:8765",
                "Origin": "http://192.168.1.10:8765",
            },
            follow_redirects=False,
        )
        assert response.status_code == 303, response.text
        assert (config.artifact_upload_dir / "remote.md").is_file()  # type: ignore[operator]


async def test_null_origin_rejected_for_mutating_request(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/api/v1/commands/parse",
        json={"command": "echo hi"},
        headers={"Origin": "null"},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "origin_invalid"


async def test_null_origin_allows_safe_request(client: httpx.AsyncClient) -> None:
    response = await client.get(
        "/api/v1/scripts",
        headers={"Origin": "null"},
    )
    assert response.status_code == 200


async def test_referrer_policy_keeps_same_origin_form_origin(
    client: httpx.AsyncClient,
) -> None:
    """WebKit nulls Origin on no-referrer form POSTs; same-origin avoids it."""
    response = await client.get("/uploads")
    assert response.status_code == 200
    assert response.headers["referrer-policy"] == "same-origin"


async def test_task_schedule_form_with_null_origin(
    client: httpx.AsyncClient,
) -> None:
    script = await create_script(client, "null origin script", "print('null')")
    task = (
        await client.post(
            "/api/v1/tasks",
            json={
                "name": "null origin task",
                "description": "",
                "script_id": script["id"],
                "params": {},
            },
        )
    ).json()
    page = await client.get(f"/tasks/{task['id']}")
    assert 'name="tc-token"' not in page.text
    response = await client.post(
        f"/tasks/{task['id']}/schedule",
        data={"cron": "0 7 * * *", "enabled": "on"},
        headers={"Origin": "null"},
        follow_redirects=False,
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "origin_invalid"
    schedule = (await client.get(f"/api/v1/tasks/{task['id']}/schedule")).json()["schedule"]
    assert schedule is None


async def test_link_api_and_proxy_redirect(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/api/v1/links",
        json={
            "url": "https://example.com/article?id=1#part",
            "title": "Example",
            "source": "tech-radar/2026-W46",
        },
    )
    assert response.status_code == 201, response.text
    link = response.json()
    assert link["proxy_path"].startswith("/l/l_")
    assert link["proxy_url"].startswith("http://127.0.0.1:8765/l/")
    assert link["click_count"] == 0
    assert link["deduplicated"] is False

    duplicate = await client.post(
        "/api/v1/links",
        json={
            "url": "https://example.com/article?id=1#part",
            "title": "Example",
            "source": "tech-radar/2026-W46",
        },
    )
    assert duplicate.status_code == 200
    assert duplicate.json()["id"] == link["id"]
    assert duplicate.json()["deduplicated"] is True

    redirected = await client.get(link["proxy_path"], follow_redirects=False)
    assert redirected.status_code == 302
    assert redirected.headers["location"] == "https://example.com/article?id=1#part"

    listed = await client.get("/api/v1/links")
    assert listed.status_code == 200
    item = listed.json()["items"][0]
    assert item["id"] == link["id"]
    assert item["click_count"] == 1
    assert item["first_clicked_at"]
    assert item["last_clicked_at"]

    page = await client.get("/links")
    assert page.status_code == 200
    assert "Example" in page.text
    assert "tech-radar/2026-W46" in page.text


async def test_link_api_rejects_invalid_url(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/api/v1/links",
        json={"url": "javascript:alert(1)", "title": "", "source": ""},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_link"


async def test_link_proxy_missing_returns_404(client: httpx.AsyncClient) -> None:
    response = await client.get("/l/l_missing", follow_redirects=False)
    assert response.status_code == 404


async def test_artifacts_browse_and_render(client: httpx.AsyncClient, config) -> None:
    root = config.project_root / "var" / "tech-radar"
    output = root / "output" / "2026-W46"
    output.mkdir(parents=True)
    report = output / "tech-radar-2026-W46.md"
    report.write_text(
        "# Weekly\n\n"
        "| a | b |\n|---|---|\n| 1 | 2 |\n\n"
        "[article](http://127.0.0.1:8765/l/l_abc)\n\n"
        "<script>alert(1)</script>\n"
    )
    (root / "radar.db").write_text("not previewable")
    (root / "outside.md").symlink_to("/etc/hosts")

    index = await client.get("/artifacts")
    assert index.status_code == 200
    assert "tech-radar" in index.text
    assert "radar.db" not in index.text

    listing = await client.get("/artifacts", params={"path": str(output)})
    assert listing.status_code == 200
    assert report.name in listing.text

    view = await client.get("/artifacts/view", params={"path": str(report)})
    assert view.status_code == 200
    assert "<table>" in view.text
    assert 'href="http://127.0.0.1:8765/l/l_abc"' in view.text
    assert "&lt;script&gt;" in view.text
    assert "<script>alert(1)</script>" not in view.text

    blocked = await client.get("/artifacts/view", params={"path": "/etc/passwd"})
    assert blocked.status_code == 403
    symlink = root / "outside.md"
    blocked_link = await client.get("/artifacts/view", params={"path": str(symlink)})
    assert blocked_link.status_code == 403


async def test_artifacts_json_is_pretty(client: httpx.AsyncClient, config) -> None:
    root = config.project_root / "var" / "tech-radar" / "output" / "2026-W46"
    root.mkdir(parents=True)
    path = root / "tech-radar-2026-W46.json"
    path.write_text('{"week":"2026-W46","items":[{"url":"https://example.com"}]}')
    page = await client.get("/artifacts/view", params={"path": str(path)})
    assert page.status_code == 200
    import html

    content = html.unescape(page.text)
    assert '"week": "2026-W46"' in content
    assert '"url": "https://example.com"' in content


async def test_pages_no_longer_embed_token(config) -> None:
    application = create_app(config)
    async with application.router.lifespan_context(application):
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as bare:
            redirect = await bare.get("/scripts/import", follow_redirects=False)
            assert redirect.status_code == 303
            assert redirect.headers["location"].startswith("/login?next=")
        async with authed_client(application) as logged_in:
            page = await logged_in.get("/scripts/import")
            assert page.status_code == 200
            assert "tc-token" not in page.text


async def test_artifacts_truncates_and_rejects_binary(config) -> None:
    root = config.project_root / "var" / "tech-radar"
    root.mkdir(parents=True, exist_ok=True)
    text = root / "big.txt"
    text.write_text("x" * 2048)
    binary = root / "radar.db"
    binary.write_text("db")
    application = create_app(replace(config, artifact_max_bytes=1024))
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as small,
    ):
        page = await small.get("/artifacts/view", params={"path": str(text)})
        assert page.status_code == 200
        assert "超过预览上限" in page.text
        rejected = await small.get("/artifacts/view", params={"path": str(binary)})
        assert rejected.status_code == 422


async def test_login_required_instead_of_safe_mode_allowlist(config) -> None:
    application = create_app(replace(config, safe_mode=True))
    async with application.router.lifespan_context(application):
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8765"
        ) as anonymous:
            for path in ("/", "/tasks", "/scripts", "/planner", "/results", "/uploads"):
                response = await anonymous.get(path, follow_redirects=False)
                assert response.status_code == 303, path
                assert response.headers["location"] == f"/login?next={path}"
            health = await anonymous.get("/health")
            assert health.status_code == 200
            login_page = await anonymous.get("/login")
            assert login_page.status_code == 200
            assert "登录" in login_page.text
            for path in ("/api/v1/tasks", "/api/v1/scripts", "/api/v1/runs", "/api/v1/links"):
                response = await anonymous.get(path)
                assert response.status_code == 401, path
                assert response.json()["error"]["code"] == "unauthenticated"

        async with authed_client(application) as logged_in:
            for path in (
                "/",
                "/tasks",
                "/scripts",
                "/runs",
                "/links",
                "/results",
                "/planner",
                "/summaries",
                "/uploads",
                "/artifacts",
                "/visuals",
                "/health",
                "/api/v1/links",
                "/api/v1/tasks",
                "/api/v1/scripts",
                "/api/v1/runs",
            ):
                response = await logged_in.get(path)
                assert response.status_code == 200, path
            created = await logged_in.post(
                "/api/v1/links",
                json={"url": "https://example.com/authed", "title": "authed", "source": "test"},
            )
            assert created.status_code == 201, created.text
            redirected = await logged_in.get(created.json()["proxy_path"], follow_redirects=False)
            assert redirected.status_code == 302
            page = await logged_in.get("/results")
            assert "最新结果" in page.text
            assert "文件中心" in page.text
            assert "上传 Markdown" not in page.text
            assert "周期" in page.text
            assert 'data-short="周期"' in page.text
            assert 'data-short="自动化"' in page.text


async def test_full_mode_exposes_management_pages(client: httpx.AsyncClient) -> None:
    assert (await client.get("/")).status_code == 200
    assert (await client.get("/tasks")).status_code == 200
    assert (await client.get("/scripts")).status_code == 200
    page = await client.get("/")
    assert "任务" in page.text
    assert "最新结果" in page.text


async def test_results_page_shows_latest_week_files(client: httpx.AsyncClient, config) -> None:
    week = results.current_week(config)
    folder = config.project_root / "var" / "radar" / "output" / week / f"radar-{week}"
    folder.mkdir(parents=True)
    (folder / "AI 算法.md").write_text(
        f"# AI 算法 · {week}\n\n> 周报周期：本周\n> 生成：现在\n\n正文\n",
        encoding="utf-8",
    )
    page = await client.get("/results")
    assert page.status_code == 200
    assert "AI 算法" in page.text
    assert "周报周期" in page.text
    assert "/artifacts/view?root=" in page.text
    assert str(config.project_root) not in page.text


async def test_upload_markdown_page_and_artifact_root(client: httpx.AsyncClient, config) -> None:
    response = await client.post(
        "/uploads",
        files={"file": ("note.md", "# Note\n\n> metadata\n\nbody\n", "text/markdown")},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"].startswith("/uploads?uploaded=note.md")
    saved = config.artifact_upload_dir / "note.md"  # type: ignore[operator]
    assert saved.is_file()
    assert saved.read_text() == "# Note\n\n> metadata\n\nbody\n"

    page = await client.get("/uploads")
    assert page.status_code == 200
    assert "note" in page.text
    artifacts = await client.get("/artifacts")
    assert artifacts.status_code == 200
    assert "uploads" in artifacts.text
    view = await client.get("/artifacts/view", params={"path": str(saved)})
    assert view.status_code == 200
    assert "<h1>Note</h1>" in view.text


async def test_upload_rejects_unsupported_file(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/uploads",
        files={"file": ("malware.exe", b"MZ fake", "application/octet-stream")},
    )
    assert response.status_code == 422
    assert "只支持文档格式" in response.text

    legacy_txt = await client.post(
        "/uploads",
        files={"file": ("note.txt", "plain text", "text/plain")},
        follow_redirects=False,
    )
    assert legacy_txt.status_code == 303


async def test_file_center_tabs_and_document_uploads(client: httpx.AsyncClient, config) -> None:
    artifacts_page = await client.get("/artifacts")
    assert artifacts_page.status_code == 200
    assert "文件中心" in artifacts_page.text
    assert 'class="tab active" data-file-tab="recent"' in artifacts_page.text
    assert 'data-file-tab="docs"' in artifacts_page.text
    assert 'data-file-tab="browse"' in artifacts_page.text
    uploads_page = await client.get("/uploads")
    assert uploads_page.status_code == 200
    assert 'class="tab active" data-file-tab="docs"' in uploads_page.text
    assert 'data-file-tab="recent"' in uploads_page.text
    assert 'data-file-tab="browse"' in uploads_page.text
    # Sidebar only has one 文件中心 entry; no separate 上传 Markdown or 结果文件.
    for html in (artifacts_page.text, uploads_page.text):
        sidebar = html.split('id="app-sidebar"')[1].split("</aside>")[0]
        assert 'href="/artifacts" data-short="文件" title="文件中心"' in sidebar
        assert 'href="/uploads" data-short' not in sidebar
        assert "上传 Markdown" not in sidebar
        assert "结果文件" not in sidebar

    # .txt upload succeeds, shown on /uploads and /artifacts with upload source badge.
    txt_saved = await client.post(
        "/uploads",
        files={"file": ("notes.txt", "hello document", "text/plain")},
        follow_redirects=False,
    )
    assert txt_saved.status_code == 303
    txt_path = config.artifact_upload_dir / "notes.txt"  # type: ignore[operator]
    assert txt_path.is_file()
    uploads_list = await client.get("/uploads")
    assert "notes" in uploads_list.text
    txt_view = await client.get("/artifacts/view", params={"path": str(txt_path)})
    assert txt_view.status_code == 200
    assert "hello document" in txt_view.text

    # Binary document (fake pdf/docx bytes) is stored and downloadable, no server parsing.
    pdf_bytes = b"%PDF-1.4\n\x00\x01fake pdf bytes\n%%EOF"
    pdf_saved = await client.post(
        "/uploads",
        files={"file": ("report.pdf", pdf_bytes, "application/pdf")},
        follow_redirects=False,
    )
    assert pdf_saved.status_code == 303
    pdf_path = config.artifact_upload_dir / "report.pdf"  # type: ignore[operator]
    assert pdf_path.is_file()
    pdf_view = await client.get("/artifacts/view", params={"path": str(pdf_path)})
    assert pdf_view.status_code == 200
    assert "二进制文档仅保存与下载" in pdf_view.text
    download = await client.get("/artifacts/download", params={"path": str(pdf_path)})
    assert download.status_code == 200
    assert download.content == pdf_bytes

    docx_saved = await client.post(
        "/uploads",
        files={"file": ("brief.docx", b"PK\x03\x04fake-docx", "application/octet-stream")},
        follow_redirects=False,
    )
    assert docx_saved.status_code == 303
    assert (config.artifact_upload_dir / "brief.docx").is_file()  # type: ignore[operator]

    # Upload root in file center marks uploads distinctly from artifact-root files.
    root_listing = await client.get("/artifacts", params={"path": str(config.artifact_upload_dir)})
    assert root_listing.status_code == 200
    assert "report.pdf" in root_listing.text
    assert "上传" in root_listing.text

    # .md still renders as markdown preview.
    md_saved = await client.post(
        "/uploads",
        files={"file": ("doc.md", "# Doc\n\nbody\n", "text/markdown")},
        follow_redirects=False,
    )
    assert md_saved.status_code == 303
    md_view = await client.get(
        "/artifacts/view", params={"path": str(config.artifact_upload_dir / "doc.md")}
    )
    assert md_view.status_code == 200
    assert "<h1>Doc</h1>" in md_view.text
    # Owner isolation / realpath checks still reject outside paths.
    blocked = await client.get("/artifacts/download", params={"path": "/etc/passwd"})
    assert blocked.status_code == 403


async def test_markdown_upload_requires_login_and_csrf(config) -> None:
    application = create_app(replace(config, safe_mode=True))
    async with application.router.lifespan_context(application):
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8765"
        ) as anonymous:
            denied = await anonymous.post(
                "/uploads",
                files={"file": ("anon.md", "# Anon\n", "text/markdown")},
                follow_redirects=False,
            )
            assert denied.status_code == 303
            assert denied.headers["location"].startswith("/login?next=")
            assert not (config.artifact_upload_dir / "anon.md").exists()  # type: ignore[operator]
        async with authed_client(application) as logged_in:
            missing_csrf = await logged_in.post(
                "/uploads",
                files={"file": ("nocsrf.md", "# No\n", "text/markdown")},
                headers={"X-CSRF-Token": ""},
                follow_redirects=False,
            )
            assert missing_csrf.status_code == 403
            assert not (config.artifact_upload_dir / "nocsrf.md").exists()  # type: ignore[operator]
            response = await logged_in.post(
                "/uploads",
                files={"file": ("safe.md", "# Safe\n", "text/markdown")},
                follow_redirects=False,
            )
            assert response.status_code == 303
            assert (config.artifact_upload_dir / "safe.md").is_file()  # type: ignore[operator]
            assert (await logged_in.get("/uploads")).status_code == 200
            assert (await logged_in.get("/artifacts")).status_code == 200
            assert (await logged_in.get("/links")).status_code == 200


async def test_scheduler_starts_with_retired_safe_mode(
    config, monkeypatch: pytest.MonkeyPatch
) -> None:
    import task_center.api.app as app_module

    started: list[bool] = []

    class FakeScheduler:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def start(self) -> None:
            started.append(True)

        async def stop(self) -> None:
            pass

        async def handle_run_finished(self, run_id: str) -> None:
            pass

    monkeypatch.setattr(app_module, "SchedulerManager", FakeScheduler)
    application = create_app(replace(config, safe_mode=True, scheduler_enabled=True))
    async with application.router.lifespan_context(application):
        assert started == [True]
    assert started == [True]
