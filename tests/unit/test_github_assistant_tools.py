"""Issue #40: GitHub read-only assistant tools + list_plugins loaded fix.

All GitHub HTTP traffic is mocked through the plugin transport; all model
responses are scripted via mock providers.  No real network / paid AI calls.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
import pytest_asyncio
from typer.testing import CliRunner

import task_center.cli.main as cli
from plugin_helpers import REPO_PLUGINS_DIR, copy_bundled_plugin, enable_bundled_plugins
from task_center.ai_gateway import AIGateway
from task_center.config import AiConfig, PluginsConfig
from task_center.errors import NotFoundError
from task_center.plugin_runtime import PluginRuntime
from task_center.services import access, assistant, auth
from task_center.storage.db import Database
from task_center.tool_registry import get_tool_registry, reset_tool_registry

SECRET_TOKEN = "ghp_super_secret_token_value"
DEFAULT_TZ = "Asia/Shanghai"


class _TzConfig:
    timezone = DEFAULT_TZ


_DEFAULT_APP_CONFIG = _TzConfig()


def _load_github_module() -> Any:
    path = REPO_PLUGINS_DIR / "github" / "plugin.py"
    name = f"test_plugin_github_tools_{uuid.uuid4().hex[:8]}"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


GH = _load_github_module()


@pytest_asyncio.fixture
async def database(config):
    db = await Database.open(config)
    try:
        yield db
    finally:
        await db.close()


@pytest.fixture(autouse=True)
def _clean_tools():
    reset_tool_registry()
    yield
    reset_tool_registry()


async def _admin(database, *, username: str = "octocat", emails: list[str] | None = None) -> Any:
    admin = await access.ensure_default_admin(database)
    await auth.update_user_profile(
        database,
        admin.id,
        github_username=username,
        git_emails=emails if emails is not None else ["octocat@example.com"],
    )
    return admin


class FakeTransport:
    """Route-based fake GitHub GET transport (no network)."""

    def __init__(self, routes: dict[str, Any] | None = None) -> None:
        self.routes = dict(routes or {})
        self.calls: list[tuple[str, dict[str, str]]] = []

    def __call__(self, url: str, headers: dict[str, str], timeout: float) -> Any:
        self.calls.append((url, dict(headers)))
        parsed = urlsplit(url)
        route = self.routes.get(parsed.path)
        if route is None:
            return GH.GitHubResponse(404, b'{"message": "Not Found"}')
        result = route(parsed.path, parse_qs(parsed.query)) if callable(route) else route
        if isinstance(result, tuple):
            status, payload, *rest = result
            body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
            return GH.GitHubResponse(status, body, dict(rest[0] if rest else {}))
        return GH.GitHubResponse(200, json.dumps(result).encode())


def _issue(
    number: int,
    *,
    title: str = "issue",
    state: str = "open",
    author: str = "someone",
    created_at: str = "2026-12-08T10:00:00Z",
    updated_at: str = "2026-12-09T10:00:00Z",
    closed_at: str | None = None,
    closed_by: str | None = None,
    assignees: list[str] | None = None,
    body: str | None = None,
    labels: list[str] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "number": number,
        "title": title,
        "body": body if body is not None else f"body {number}",
        "state": state,
        "user": {"login": author},
        "created_at": created_at,
        "updated_at": updated_at,
        "closed_at": closed_at,
        "closed_by": {"login": closed_by} if closed_by else None,
        "assignees": [{"login": login} for login in (assignees or [])],
        "labels": [{"name": label} for label in (labels or [])],
        "html_url": f"https://github.com/acme/SelfLoop/issues/{number}",
    }
    data.update(extra)
    return data


def _pr(
    number: int,
    *,
    title: str = "pr",
    state: str = "open",
    author: str = "someone",
    created_at: str = "2026-12-08T10:00:00Z",
    updated_at: str = "2026-12-09T10:00:00Z",
    merged: bool = False,
    merged_at: str | None = None,
    merged_by: str | None = None,
    assignees: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "number": number,
        "title": title,
        "state": state,
        "user": {"login": author},
        "created_at": created_at,
        "updated_at": updated_at,
        "merged": merged,
        "merged_at": merged_at,
        "merged_by": {"login": merged_by} if merged_by else None,
        "assignees": [{"login": login} for login in (assignees or [])],
        "html_url": f"https://github.com/acme/SelfLoop/pull/{number}",
    }


def _commit(
    sha: str,
    *,
    email: str = "octocat@example.com",
    login: str | None = None,
    date: str = "2026-12-08T10:00:00Z",
    message: str = "feat: something",
) -> dict[str, Any]:
    return {
        "sha": sha,
        "html_url": f"https://github.com/acme/SelfLoop/commit/{sha}",
        "commit": {
            "message": message,
            "author": {"name": "Octo", "email": email, "date": date},
        },
        "author": {"login": login} if login else None,
    }


def _ctx(
    database,
    actor,
    app_config,
    *,
    date_context: dict[str, Any] | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    context: dict[str, Any] = {
        "db": database,
        "actor": actor,
        "owner_id": owner_id or actor.id,
        "config": app_config,
        "date_context": date_context,
    }
    if hasattr(app_config, "ai"):
        context["ai_config"] = app_config.ai
    return context


def _activity(plugin_config: dict[str, Any], db, admin, **kwargs: Any) -> Any:
    ctx = kwargs.pop("_context", None) or _ctx(
        db,
        admin,
        kwargs.pop("config_obj", None) or _DEFAULT_APP_CONFIG,
        date_context=kwargs.pop("date_context", None),
    )
    return GH.github_activity_tool(config=plugin_config, context=ctx, **kwargs)


def _get_item(plugin_config: dict[str, Any], db, admin, **kwargs: Any) -> Any:
    ctx = kwargs.pop("_context", None) or _ctx(
        db, admin, kwargs.pop("config_obj", None) or _DEFAULT_APP_CONFIG
    )
    return GH.github_get_item_tool(config=plugin_config, context=ctx, **kwargs)


# ---------------------------------------------------------------------------
# 1. list_plugins uses live runtime registry


async def test_list_plugins_uses_runtime_registry_loaded_state(database, config, tmp_path) -> None:
    copy_bundled_plugin(config.project_root, "github")
    copy_bundled_plugin(config.project_root, "assistant")
    # Enable assistant plugin (no entrypoint dependency) and github plugin.
    enable_bundled_plugins(config.project_root, "assistant", "github")
    standalone = replace(
        config,
        plugins=PluginsConfig(enabled=("assistant", "github")),
    )
    runtime = PluginRuntime(standalone, plugins_dir=standalone.project_root / "plugins")
    runtime.load_all()
    try:
        assert runtime.is_loaded("github") or runtime.errors()
        registry = reset_tool_registry()
        await _admin(database)
        result = await registry.execute(
            "list_plugins",
            {},
            context={"plugin_runtime": runtime, "config": standalone},
        )
        assert result.ok
        by_id = {item["id"]: item for item in result.result["plugins"]}
        assert by_id["assistant"]["loaded"] is True
        assert by_id["assistant"]["enabled"] is True
        assert by_id["assistant"]["status"] == "enabled"
        github = by_id.get("github")
        assert github is not None
        assert github["loaded"] is runtime.is_loaded("github")
        assert github["enabled"] is True
        assert "ai_tool:github_activity" in github["provides"]

        # Disable -> loaded state synced in the same live registry.
        runtime.disable_plugin("assistant", persist=False)
        after_disable = await registry.execute(
            "list_plugins",
            {},
            context={"plugin_runtime": runtime, "config": standalone},
        )
        by_id2 = {item["id"]: item for item in after_disable.result["plugins"]}
        assert by_id2["assistant"]["loaded"] is False
        assert by_id2["assistant"]["status"] == "disabled"
        assert by_id2["assistant"]["enabled"] is False

        # Re-enable -> loaded True again.
        runtime.enable_plugin("assistant", persist=False)
        after_enable = await registry.execute(
            "list_plugins",
            {},
            context={"plugin_runtime": runtime, "config": standalone},
        )
        by_id3 = {item["id"]: item for item in after_enable.result["plugins"]}
        assert by_id3["assistant"]["loaded"] is True

        # No server path leaks anywhere in the output.
        serialized = json.dumps(result.result, ensure_ascii=False)
        assert "path" not in serialized
        assert str(standalone.project_root) not in serialized
        assert all("path" not in item for item in result.result["plugins"])
    finally:
        runtime.unload_all()


async def test_list_plugins_falls_back_without_runtime_registry(database, config) -> None:
    registry = reset_tool_registry()
    result = await registry.execute("list_plugins", {}, context={"config": config})
    assert result.ok
    assert isinstance(result.result["plugins"], list)
    assert all("path" not in item for item in result.result["plugins"])
    # Also accepts the legacy ``plugin_registry`` dict shape.
    legacy = await registry.execute(
        "list_plugins",
        {},
        context={
            "plugin_registry": {
                "list": lambda: [
                    {"id": "x", "status": "disabled", "loaded": False, "path": "/secret/x"}
                ]
            }
        },
    )
    assert legacy.ok
    assert legacy.result["plugins"][0]["id"] == "x"
    assert "path" not in legacy.result["plugins"][0]


# ---------------------------------------------------------------------------
# 2. github_activity: dates, filters, pagination, owner isolation, degraded


async def test_github_activity_defaults_to_recent7_from_date_context(
    database, config, monkeypatch
) -> None:
    admin = await _admin(database)
    monkeypatch.setenv("TASK_CENTER_GITHUB_TOKEN", SECRET_TOKEN)
    transport = FakeTransport(
        {
            "/repos/acme/SelfLoop/commits": [_commit("a" * 40)],
            "/repos/acme/SelfLoop/issues": [],
            "/repos/acme/SelfLoop/pulls": [],
        }
    )
    date_context = {
        "recent7_start": "2026-12-07",
        "recent7_end": "2026-12-13",
        "local_date": "2026-12-13",
    }
    result = await _activity(
        {"projects": "SelfLoop = acme/SelfLoop"},
        database,
        admin,
        transport=transport,
        date_context=date_context,
    )
    assert result["available"] is True
    assert result["range"] == {"start_date": "2026-12-07", "end_date": "2026-12-13"}
    assert result["timezone"] == DEFAULT_TZ
    assert result["repos"] == [{"repo": "acme/SelfLoop", "alias": "SelfLoop"}]
    assert result["total"] == 1
    assert result["returned"] == 1
    assert result["has_more"] is False
    item = result["items"][0]
    assert item["kind"] == "commit"
    assert item["sha"] == "a" * 40
    assert item["alias"] == "SelfLoop"
    assert item["matched_by"] == ["email"]
    assert "detail" not in item and "body" not in item
    # Commit query used the local-day window converted to UTC.
    commit_url = next(url for url, _ in transport.calls if "/commits" in url)
    query = parse_qs(urlsplit(commit_url).query)
    assert query["since"][0] == "2026-12-06T16:00:00Z"
    assert query["until"][0] == "2026-12-13T16:00:00Z"
    # Token never appears in the result.
    assert SECRET_TOKEN not in json.dumps(result, ensure_ascii=False)


async def test_github_activity_without_date_context_uses_local_today(
    database, config, monkeypatch
) -> None:
    admin = await _admin(database)
    monkeypatch.setenv("TASK_CENTER_GITHUB_TOKEN", SECRET_TOKEN)
    transport = FakeTransport(
        {
            "/repos/acme/SelfLoop/commits": [],
            "/repos/acme/SelfLoop/issues": [],
            "/repos/acme/SelfLoop/pulls": [],
        }
    )
    from task_center.services.date_range import build_date_context

    expected = build_date_context(DEFAULT_TZ)
    result = await _activity({"projects": "acme/SelfLoop"}, database, admin, transport=transport)
    assert result["range"] == {
        "start_date": expected["recent7_start"],
        "end_date": expected["recent7_end"],
    }


async def test_github_activity_explicit_range_repo_alias_and_kinds(
    database, config, monkeypatch
) -> None:
    admin = await _admin(database)
    monkeypatch.setenv("TASK_CENTER_GITHUB_TOKEN", SECRET_TOKEN)
    routes = {
        "/repos/acme/SelfLoop/commits": [_commit("b" * 40)],
        "/repos/acme/SelfLoop/issues": [
            _issue(20, title="opened", author="octocat", updated_at="2026-12-10T10:00:00Z"),
        ],
        "/repos/acme/SelfLoop/pulls": [
            _pr(
                31,
                title="merged by me",
                author="other",
                state="closed",
                merged=True,
                merged_at="2026-12-10T10:00:00Z",
                merged_by="octocat",
            )
        ],
        "/repos/acme/Other/commits": [_commit("c" * 40)],
        "/repos/acme/Other/issues": [],
        "/repos/acme/Other/pulls": [],
    }
    transport = FakeTransport(routes)
    cfg = {"projects": "SelfLoop = acme/SelfLoop\nOther = acme/Other"}
    result = await _activity(
        cfg,
        database,
        admin,
        transport=transport,
        start_date="2026-12-08",
        end_date="2026-12-12",
    )
    assert result["range"] == {"start_date": "2026-12-08", "end_date": "2026-12-12"}
    assert response_kinds(result) == {"commit", "issue", "pr"}
    assert result["total"] == 4
    assert {repo["alias"] for repo in result["repos"]} == {"SelfLoop", "Other"}

    # Filter by alias and kinds.
    alias_result = await _activity(
        cfg,
        database,
        admin,
        transport=FakeTransport(routes),
        start_date="2026-12-08",
        end_date="2026-12-12",
        repo="SelfLoop",
        kinds=["issue", "pr"],
    )
    assert alias_result["range"]["start_date"] == "2026-12-08"
    assert [repo["alias"] for repo in alias_result["repos"]] == ["SelfLoop"]
    assert response_kinds(alias_result) == {"issue", "pr"}
    by_kind = {item["kind"]: item for item in alias_result["items"]}
    assert by_kind["issue"]["status"] == "open"
    assert by_kind["issue"]["action"] == "opened_by_me"
    assert by_kind["pr"]["status"] == "merged"
    assert by_kind["pr"]["action"] == "merged_by_me"

    # Repo by owner/repo works too.
    owner_repo_result = await _activity(
        cfg,
        database,
        admin,
        transport=FakeTransport(routes),
        start_date="2026-12-08",
        end_date="2026-12-12",
        repo="acme/Other",
        kinds=["commit"],
    )
    assert [repo["repo"] for repo in owner_repo_result["repos"]] == ["acme/Other"]
    assert response_kinds(owner_repo_result) == {"commit"}


def response_kinds(result: dict[str, Any]) -> set[str]:
    return {item["kind"] for item in result["items"]}


async def test_github_activity_pagination_limit_offset_has_more(
    database, config, monkeypatch
) -> None:
    admin = await _admin(database)
    monkeypatch.setenv("TASK_CENTER_GITHUB_TOKEN", SECRET_TOKEN)
    commits = [
        _commit(f"{index:040d}", date=f"2026-12-{index + 1:02d}T10:00:00Z") for index in range(5)
    ]
    routes = {
        "/repos/acme/SelfLoop/commits": commits,
        "/repos/acme/SelfLoop/issues": [],
        "/repos/acme/SelfLoop/pulls": [],
    }
    cfg = {"projects": "acme/SelfLoop"}
    first = await _activity(
        cfg,
        database,
        admin,
        transport=FakeTransport(routes),
        start_date="2026-12-01",
        end_date="2026-12-06",
        limit=2,
        offset=0,
    )
    assert first["total"] == 5
    assert first["returned"] == 2
    assert first["has_more"] is True
    assert first["next_offset"] == 2
    second = await _activity(
        cfg,
        database,
        admin,
        transport=FakeTransport(routes),
        start_date="2026-12-01",
        end_date="2026-12-06",
        limit=2,
        offset=2,
    )
    assert second["returned"] == 2
    assert second["has_more"] is True
    assert second["next_offset"] == 4
    last = await _activity(
        cfg,
        database,
        admin,
        transport=FakeTransport(routes),
        start_date="2026-12-01",
        end_date="2026-12-06",
        limit=2,
        offset=4,
    )
    assert last["returned"] == 1
    assert last["has_more"] is False
    assert last["next_offset"] is None
    # Limit capped at 50; items sorted newest first.
    capped = await _activity(
        cfg,
        database,
        admin,
        transport=FakeTransport(routes),
        start_date="2026-12-01",
        end_date="2026-12-06",
        limit=500,
    )
    assert capped["returned"] == 5
    assert capped["items"][0]["time"] > capped["items"][-1]["time"]


async def test_github_activity_owner_isolation_uses_context_owner(
    database, config, monkeypatch
) -> None:
    admin = await _admin(database, username="octocat", emails=["octocat@example.com"])
    bob_row = await auth.create_user(database, name="bob", password="pw-bob")
    bob = auth.auth_user(await auth.get_user(database, bob_row["id"]))
    await auth.update_user_profile(
        database, bob.id, github_username="otheruser", git_emails=["bob@example.com"]
    )
    monkeypatch.setenv("TASK_CENTER_GITHUB_TOKEN", SECRET_TOKEN)
    routes = {
        "/repos/acme/SelfLoop/commits": [
            _commit("a" * 40, email="octocat@example.com"),
            _commit("b" * 40, email="bob@example.com"),
        ],
        "/repos/acme/SelfLoop/issues": [],
        "/repos/acme/SelfLoop/pulls": [],
    }
    cfg = {"projects": "acme/SelfLoop"}
    # Admin sees only their commit.
    admin_result = await _activity(
        cfg,
        database,
        admin,
        transport=FakeTransport(routes),
        start_date="2026-12-08",
        end_date="2026-12-09",
    )
    assert [item["sha"] for item in admin_result["items"]] == ["a" * 40]
    # Bob sees only theirs.
    bob_result = await _activity(
        cfg,
        database,
        bob,
        transport=FakeTransport(routes),
        start_date="2026-12-08",
        end_date="2026-12-09",
    )
    assert [item["sha"] for item in bob_result["items"]] == ["b" * 40]
    # Bob cannot read admin's identity by spoofing owner_id in context.
    spoofed_ctx = _ctx(database, bob, _DEFAULT_APP_CONFIG, owner_id=admin.id)
    with pytest.raises(NotFoundError):
        await GH.github_activity_tool(
            config=cfg,
            context=spoofed_ctx,
            start_date="2026-12-08",
            end_date="2026-12-09",
            transport=FakeTransport(routes),
        )


async def test_github_activity_degraded_structures(database, config, monkeypatch) -> None:
    admin = await _admin(database, username="", emails=[])
    monkeypatch.setenv("TASK_CENTER_GITHUB_TOKEN", SECRET_TOKEN)
    transport = FakeTransport()

    missing_projects = await _activity({}, database, admin, transport=transport)
    assert missing_projects["available"] is False
    assert any("projects" in note or "关注仓库" in note for note in missing_projects["notes"])

    monkeypatch.delenv("TASK_CENTER_GITHUB_TOKEN", raising=False)
    missing_token = await _activity(
        {"projects": "acme/SelfLoop"}, database, admin, transport=transport
    )
    assert missing_token["available"] is False
    assert any("TASK_CENTER_GITHUB_TOKEN" in note for note in missing_token["notes"])
    assert SECRET_TOKEN not in json.dumps(missing_token, ensure_ascii=False)

    monkeypatch.setenv("TASK_CENTER_GITHUB_TOKEN", SECRET_TOKEN)
    missing_identity = await _activity(
        {"projects": "acme/SelfLoop"}, database, admin, transport=transport
    )
    assert missing_identity["available"] is False
    assert any("身份未配置" in note for note in missing_identity["notes"])
    assert transport.calls == []


async def test_github_activity_single_repo_failure_isolated_in_notes(
    database, config, monkeypatch
) -> None:
    admin = await _admin(database)
    monkeypatch.setenv("TASK_CENTER_GITHUB_TOKEN", SECRET_TOKEN)
    routes = {
        "/repos/acme/Good/commits": [_commit("e" * 40)],
        "/repos/acme/Good/issues": [],
        "/repos/acme/Good/pulls": [],
        "/repos/acme/Bad/commits": (403, {"message": "forbidden"}),
        "/repos/acme/Bad/issues": (403, {"message": "forbidden"}),
        "/repos/acme/Bad/pulls": (403, {"message": "forbidden"}),
    }
    cfg = {"projects": "Good = acme/Good\nBad = acme/Bad"}
    result = await _activity(
        cfg,
        database,
        admin,
        transport=FakeTransport(routes),
        start_date="2026-12-08",
        end_date="2026-12-09",
    )
    assert result["available"] is True
    assert any("acme/Bad" in note and "403" in note for note in result["notes"])
    assert result["total"] == 1
    assert result["items"][0]["repo"] == "acme/Good"
    assert SECRET_TOKEN not in json.dumps(result, ensure_ascii=False)
    assert all(SECRET_TOKEN not in note for note in result["notes"])


# ---------------------------------------------------------------------------
# 3. github_get_item


async def test_github_get_item_success_404_and_invalid_repo(database, config, monkeypatch) -> None:
    admin = await _admin(database)
    monkeypatch.setenv("TASK_CENTER_GITHUB_TOKEN", SECRET_TOKEN)
    body = "line one\n\n  line two   with   spaces " + ("x" * 2000)
    routes = {
        "/repos/acme/SelfLoop/issues/17": _issue(
            17,
            title="in progress",
            state="open",
            author="alice",
            assignees=["octocat"],
            labels=["bug", "p1"],
            body=body,
        ),
        "/repos/acme/SelfLoop/issues/18": {
            **_pr(
                18,
                title="merged pr",
                state="closed",
                author="bob",
                merged=True,
                merged_at="2026-12-10T10:00:00Z",
                merged_by="octocat",
            ),
            "pull_request": {"url": "https://api.github.com/repos/acme/SelfLoop/pulls/18"},
        },
    }
    cfg = {"projects": "SelfLoop = acme/SelfLoop"}
    item = await _get_item(
        cfg,
        database,
        admin,
        repo="SelfLoop",
        number=17,
        transport=FakeTransport(routes),
    )
    assert item["ok"] is True
    assert item["kind"] == "issue"
    assert item["repo"] == "acme/SelfLoop"
    assert item["alias"] == "SelfLoop"
    assert item["number"] == 17
    assert item["status"] == "open"
    assert item["author"] == "alice"
    assert item["assignees"] == ["octocat"]
    assert item["labels"] == ["bug", "p1"]
    assert item["title"] == "in progress"
    assert item["url"] == "https://github.com/acme/SelfLoop/issues/17"
    assert len(item["body_excerpt"]) <= 1000
    assert "\n" not in item["body_excerpt"]
    assert "line one line two" in item["body_excerpt"]
    assert SECRET_TOKEN not in json.dumps(item, ensure_ascii=False)
    assert "Authorization" not in json.dumps(item, ensure_ascii=False)

    pr_item = await _get_item(
        cfg,
        database,
        admin,
        repo="acme/SelfLoop",
        number=18,
        transport=FakeTransport(routes),
    )
    assert pr_item["ok"] is True
    assert pr_item["kind"] == "pr"
    assert pr_item["status"] == "merged"
    assert pr_item["merged_at"].startswith("2026-12-10")

    missing = await _get_item(
        cfg,
        database,
        admin,
        repo="SelfLoop",
        number=404,
        transport=FakeTransport(routes),
    )
    assert missing["ok"] is False
    assert "不存在" in missing["error"] or "无权" in missing["error"]

    invalid_repo = await _get_item(
        cfg,
        database,
        admin,
        repo="Unknown",
        number=17,
        transport=FakeTransport(routes),
    )
    assert invalid_repo["ok"] is False
    assert "仓库" in invalid_repo["error"]


# ---------------------------------------------------------------------------
# 4. Plugin disable/unload revokes tools + runtime contributions + whitelist


async def test_plugin_disable_unload_revokes_ai_tools_and_whitelist(database, config) -> None:
    copy_bundled_plugin(config.project_root, "github")
    standalone = replace(config, plugins=PluginsConfig(enabled=("github",)))
    runtime = PluginRuntime(standalone, plugins_dir=standalone.project_root / "plugins")
    runtime.load_all()
    try:
        assert runtime.is_loaded("github"), runtime.errors()
        registry = get_tool_registry()
        names = registry.names()
        assert "github_activity" in names and "github_get_item" in names
        assert registry.require("github_activity").permission == "read"
        assert registry.require("github_get_item").permission == "read"
        assert {"github_activity", "github_get_item"} <= set(runtime.contributions()["ai_tools"])
        allowed = set(assistant._allowed_read_tools(registry))
        assert {"github_activity", "github_get_item"} <= allowed

        runtime.disable_plugin("github", persist=False)
        assert "github_activity" not in registry.names()
        assert "github_get_item" not in registry.names()
        assert "github_activity" not in runtime.contributions()["ai_tools"]
        assert "github_activity" not in assistant._allowed_read_tools(registry)

        runtime.enable_plugin("github", persist=False)
        assert runtime.is_loaded("github")
        assert "github_activity" in registry.names()
        assert "github_activity" in runtime.contributions()["ai_tools"]

        runtime.unload_plugin("github")
        assert "github_activity" not in registry.names()
        assert "github_activity" not in runtime.contributions()["ai_tools"]
        assert "github_activity" not in assistant._allowed_read_tools(registry)
    finally:
        runtime.unload_all()


# ---------------------------------------------------------------------------
# 5. run_turn with mock provider completes GitHub tool loop


async def _insert_account(
    database, actor: Any, *, username: str = "octocat", emails: list[str] | None = None
) -> None:
    await auth.update_user_profile(
        database,
        actor.id,
        github_username=username,
        git_emails=emails if emails is not None else ["octocat@example.com"],
    )


async def test_run_turn_github_tool_loop_with_mock_provider(database, config, monkeypatch) -> None:
    admin = await access.ensure_default_admin(database)
    await _insert_account(database, admin)
    monkeypatch.setenv("TASK_CENTER_GITHUB_TOKEN", SECRET_TOKEN)
    copy_bundled_plugin(config.project_root, "github")
    standalone = replace(
        config,
        plugins=PluginsConfig(
            enabled=("github",),
            configs={"github": {"projects": "SelfLoop = acme/SelfLoop"}},
        ),
    )
    runtime = PluginRuntime(standalone, plugins_dir=standalone.project_root / "plugins")
    runtime.load_all()
    assert runtime.is_loaded("github"), runtime.errors()
    routes = {
        "/repos/acme/SelfLoop/commits": [
            _commit("a" * 40, message="feat: github assistant activity"),
        ],
        "/repos/acme/SelfLoop/issues": [],
        "/repos/acme/SelfLoop/pulls": [],
    }
    transport = FakeTransport(routes)
    # The runtime loads plugin.py as its own module instance; patch that module.
    loaded_instance = runtime._loaded["github"].instance
    plugin_module = sys.modules[type(loaded_instance).__module__]
    orig_activity = plugin_module.github_activity_tool
    orig_get_item = plugin_module.github_get_item_tool

    async def patched_activity(**kwargs: Any) -> Any:
        kwargs["transport"] = transport
        return await orig_activity(**kwargs)

    async def patched_get_item(**kwargs: Any) -> Any:
        kwargs["transport"] = transport
        return await orig_get_item(**kwargs)

    plugin_module.github_activity_tool = patched_activity
    plugin_module.github_get_item_tool = patched_get_item
    try:

        class RecordingProvider:
            name = "mock"

            def __init__(self, responses: list[Any]) -> None:
                self.responses = list(responses)
                self.requests: list[Any] = []

            async def complete(self, request: Any) -> Any:
                from task_center.ai_provider import AIResponse

                self.requests.append(request)
                return AIResponse(text=self.responses.pop(0), model=request.model, provider="mock")

        provider = RecordingProvider(
            [
                json.dumps(
                    {
                        "tool_calls": [
                            {"name": "github_activity", "arguments": {"limit": 10}},
                            {"name": "create_capture", "arguments": {"title": "should not run"}},
                        ]
                    },
                    ensure_ascii=False,
                ),
                json.dumps({"answer": "（范围：最近 7 天）你在 GitHub 有 1 个 commit。"}),
            ]
        )
        ai_config = AiConfig(
            enabled=True,
            provider="mock",
            model="mock-model",
            budget_usd=10.0,
            rate_limit_per_minute=120,
        )
        gateway = AIGateway(ai_config, db=database, provider_factory=lambda _p: provider)
        fixed_now = datetime(2026, 12, 13, 4, 0, tzinfo=UTC)
        result = await assistant.run_turn(
            database,
            standalone,
            admin,
            "我最近在 GitHub 做了什么？",
            gateway=gateway,
            plugin_runtime=runtime,
            now=fixed_now,
        )
        assert result["ok"], result
        by_name = {tool["name"]: tool for tool in result["tools"]}
        assert by_name["github_activity"]["status"] == "ok"
        assert by_name["github_activity"]["ok"] is True
        # Write tool is rejected and never executed.
        assert by_name["create_capture"]["status"] == "rejected"
        # Second model step saw the tool result (activity title/sha) in its prompt.
        second_prompt = provider.requests[1].user
        assert "github_activity" in second_prompt
        assert "github assistant activity" in second_prompt
        assert "a" * 40 in second_prompt
        # GitHub tool schema was advertised in the first step.
        assert "github_activity" in provider.requests[0].user
        # Token never leaks into stored conversation/tools or prompts.
        serialized = json.dumps(
            {
                "conversation": result["conversation"],
                "tools": result["tools"],
                "requests": [request.user for request in provider.requests],
            },
            ensure_ascii=False,
        )
        assert SECRET_TOKEN not in serialized
    finally:
        plugin_module.github_activity_tool = orig_activity
        plugin_module.github_get_item_tool = orig_get_item
        runtime.unload_all()


# ---------------------------------------------------------------------------
# 6. list_plugins inside run_turn sees runtime loaded state


async def test_run_turn_list_plugins_sees_runtime_loaded(database, config, monkeypatch) -> None:
    admin = await access.ensure_default_admin(database)
    # Keep the stored/UI tool result complete so the test can inspect loaded flags.
    monkeypatch.setattr(assistant, "UI_TOOL_RESULT_CHARS", 20000)
    copy_bundled_plugin(config.project_root, "assistant")
    copy_bundled_plugin(config.project_root, "github")
    enable_bundled_plugins(config.project_root, "assistant", "github")
    standalone = replace(config, plugins=PluginsConfig(enabled=("assistant", "github")))
    runtime = PluginRuntime(standalone, plugins_dir=standalone.project_root / "plugins")
    runtime.load_all()
    try:
        assert runtime.is_loaded("assistant"), runtime.errors()

        class RecordingProvider:
            name = "mock"

            def __init__(self, responses: list[Any]) -> None:
                self.responses = list(responses)
                self.requests: list[Any] = []

            async def complete(self, request: Any) -> Any:
                from task_center.ai_provider import AIResponse

                self.requests.append(request)
                return AIResponse(text=self.responses.pop(0), model=request.model, provider="mock")

        provider = RecordingProvider(
            [
                json.dumps({"tool_calls": [{"name": "list_plugins", "arguments": {}}]}),
                json.dumps({"answer": "assistant 与 github 均已加载。"}, ensure_ascii=False),
            ]
        )
        gateway = AIGateway(
            AiConfig(enabled=True, provider="mock", model="mock-model"),
            db=database,
            provider_factory=lambda _p: provider,
        )
        result = await assistant.run_turn(
            database,
            standalone,
            admin,
            "列一下插件状态",
            gateway=gateway,
            plugin_runtime=runtime,
        )
        assert result["ok"], result
        tool = result["tools"][0]
        assert tool["status"] == "ok"
        plugins = tool["result"]["plugins"]
        by_id = {item["id"]: item for item in plugins}
        assert by_id["assistant"]["loaded"] is True
        assert by_id["github"]["loaded"] is True
        assert all("path" not in item for item in plugins)
        assert str(standalone.project_root) not in json.dumps(tool["result"], ensure_ascii=False)

        # Disabling a plugin is reflected in a subsequent turn.
        runtime.disable_plugin("assistant", persist=False)
        provider2 = RecordingProvider(
            [
                json.dumps({"tool_calls": [{"name": "list_plugins", "arguments": {}}]}),
                json.dumps({"answer": "assistant 已禁用。"}, ensure_ascii=False),
            ]
        )
        gateway2 = AIGateway(
            AiConfig(enabled=True, provider="mock", model="mock-model"),
            db=database,
            provider_factory=lambda _p: provider2,
        )
        result2 = await assistant.run_turn(
            database,
            standalone,
            admin,
            "再列一下插件状态",
            gateway=gateway2,
            plugin_runtime=runtime,
        )
        assert result2["ok"], result2
        by_id2 = {item["id"]: item for item in result2["tools"][0]["result"]["plugins"]}
        assert by_id2["assistant"]["loaded"] is False
    finally:
        runtime.unload_all()


# ---------------------------------------------------------------------------
# 7. CLI `self-loop ai tools` shows/hides plugin tools


def test_cli_ai_tools_shows_github_tools_when_enabled_and_hides_when_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from task_center.config import init_project, load_config

    config_path = init_project(tmp_path)
    copy_bundled_plugin(tmp_path, "github")
    enable_bundled_plugins(tmp_path, "github")
    monkeypatch.setenv("TASK_CENTER_CONFIG", str(config_path))
    monkeypatch.setenv("TASK_CENTER_DATA_DIR", str(tmp_path / "var"))
    monkeypatch.delenv("TASK_CENTER_AI_ENABLED", raising=False)
    # Reset global registry so plugin registration starts clean.
    reset_tool_registry()
    runner = CliRunner()

    enabled = runner.invoke(cli.app, ["ai", "tools", "--json"])
    assert enabled.exit_code == 0, enabled.output
    names = {item["name"] for item in json.loads(enabled.output)}
    assert {"github_activity", "github_get_item"} <= names
    assert "list_plugins" in names

    # Disable plugin -> tools disappear from `ai tools`.
    state_path = tmp_path / "var" / "plugins-state.json"
    state_path.write_text(
        json.dumps({"plugins": {"github": False}, "configs": {}}, ensure_ascii=False),
        encoding="utf-8",
    )
    load_config(config_path)  # confirm config still loads
    reset_tool_registry()
    disabled = runner.invoke(cli.app, ["ai", "tools", "--json"])
    assert disabled.exit_code == 0, disabled.output
    names2 = {item["name"] for item in json.loads(disabled.output)}
    assert "github_activity" not in names2
    assert "github_get_item" not in names2
    assert "list_plugins" in names2
