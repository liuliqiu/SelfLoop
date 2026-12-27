"""Issue #36: GitHub material source plugin (mocked HTTP only, no network)."""

from __future__ import annotations

import importlib.util
import json
import sys
import uuid
from dataclasses import replace
from datetime import date
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest_asyncio

from plugin_helpers import REPO_PLUGINS_DIR, copy_bundled_plugin, enable_bundled_plugins
from task_center.config import PluginsConfig
from task_center.material_sources import (
    STAGE_COLLAB_OUTPUT,
    STAGE_SELF_OUTPUT,
    MaterialQuery,
    clear_material_sources,
    get_material_sources,
    register_material_source,
)
from task_center.plugin_runtime import PluginRuntime
from task_center.plugins import PluginRegistry
from task_center.services import access, auth, periods, planner, review_materials
from task_center.services.review_material_providers import CardsMaterialProvider
from task_center.storage.db import Database


def _load_github_module() -> Any:
    path = REPO_PLUGINS_DIR / "github" / "plugin.py"
    name = f"test_plugin_github_{uuid.uuid4().hex[:8]}"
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


async def _admin(database, *, username: str = "octocat", emails: list[str] | None = None) -> Any:
    admin = await access.ensure_default_admin(database)
    if username or emails:
        await auth.update_user_profile(
            database,
            admin.id,
            github_username=username,
            git_emails=emails if emails is not None else ["octocat@example.com"],
        )
    return admin


def _query(
    database,
    owner_id: str,
    config=None,
    *,
    start: date = date(2026, 12, 7),
    end: date = date(2026, 12, 13),
) -> MaterialQuery:
    return MaterialQuery(
        owner_id=owner_id,
        period={
            "kind": "week",
            "key": "2026-W50",
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
        },
        start_date=start,
        end_date=end,
        config=config,
        database=database,
    )


class FakeTransport:
    """Route-based fake GitHub GET transport (no network)."""

    def __init__(self, routes: dict[str, Any] | None = None) -> None:
        self.routes = dict(routes or {})
        self.calls: list[tuple[str, dict[str, str]]] = []

    def __call__(self, url: str, headers: dict[str, str], timeout: float) -> Any:
        self.calls.append((url, dict(headers)))
        parsed = urlsplit(url)
        path = parsed.path
        query = parse_qs(parsed.query)
        route = self.routes.get(path)
        if route is None:
            return GH.GitHubResponse(404, b'{"message": "Not Found"}')
        result = route(path, query) if callable(route) else route
        if isinstance(result, tuple):
            status, payload, *rest = result
            extra_headers = rest[0] if rest else {}
            body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
            return GH.GitHubResponse(status, body, dict(extra_headers))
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
    state_reason: str = "",
    **extra: Any,
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "number": number,
        "title": title,
        "body": f"body {number}",
        "state": state,
        "state_reason": state_reason,
        "user": {"login": author},
        "created_at": created_at,
        "updated_at": updated_at,
        "closed_at": closed_at,
        "closed_by": {"login": closed_by} if closed_by else None,
        "assignees": [{"login": login} for login in (assignees or [])],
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


def _items_by_kind(items: list[Any], kind: str) -> list[Any]:
    return [item for item in items if item.metadata.get("kind") == kind]


def test_parse_projects_config_aliases_comments_and_errors() -> None:
    projects, errors = GH.parse_projects_config(
        "# comment\n"
        "liuliqiu/SelfLoop\n"
        "LikeWater = liuliqiu/LikeWater\n"
        "liuliqiu/selfloop\n"
        "bad line\n"
        "NoSlash = nope\n"
        "EmptyAlias = \n"
    )
    assert [(p.repo, p.alias) for p in projects] == [
        ("liuliqiu/SelfLoop", "SelfLoop"),
        ("liuliqiu/LikeWater", "LikeWater"),
    ]
    assert len(errors) == 3


async def test_github_provider_degrades_without_projects_token_or_identity(
    database, config, monkeypatch
) -> None:
    admin = await _admin(database, username="", emails=[])
    transport = FakeTransport()
    monkeypatch.setenv("TASK_CENTER_GITHUB_TOKEN", "test-token")

    provider = GH.GitHubMaterialProvider(config={"projects": ""}, transport=transport)
    items, notes = await provider.collect_with_notes(_query(database, admin.id, config))
    assert items == []
    assert any("未配置关注仓库" in note for note in notes)
    assert transport.calls == []

    provider = GH.GitHubMaterialProvider(config={"projects": "acme/SelfLoop"}, transport=transport)
    monkeypatch.delenv("TASK_CENTER_GITHUB_TOKEN", raising=False)
    items, notes = await provider.collect_with_notes(_query(database, admin.id, config))
    assert items == []
    assert any("TASK_CENTER_GITHUB_TOKEN" in note for note in notes)
    assert all("test-token" not in note for note in notes)
    assert transport.calls == []

    monkeypatch.setenv("TASK_CENTER_GITHUB_TOKEN", "test-token")
    items, notes = await provider.collect_with_notes(_query(database, admin.id, config))
    assert items == []
    assert any("GitHub 身份未配置" in note for note in notes)
    assert transport.calls == []

    # Partial identity: email-only still collects commits and notes the gap.
    await auth.update_user_profile(
        database, admin.id, github_username="", git_emails=["octocat@example.com"]
    )
    partial = FakeTransport(
        {
            "/repos/acme/SelfLoop/commits": [_commit("7" * 40)],
            "/repos/acme/SelfLoop/issues": [],
            "/repos/acme/SelfLoop/pulls": [],
        }
    )
    provider = GH.GitHubMaterialProvider(config={"projects": "acme/SelfLoop"}, transport=partial)
    items, notes = await provider.collect_with_notes(_query(database, admin.id, config))
    assert len(_items_by_kind(items, "commit")) == 1
    assert any("未配置 GitHub 用户名" in note for note in notes)


async def test_github_provider_collects_commits_by_email_or_login_only_in_period(
    database, config, monkeypatch
) -> None:
    admin = await _admin(database, username="OctoCat", emails=["octocat@example.com"])
    monkeypatch.setenv("TASK_CENTER_GITHUB_TOKEN", "secret-token")
    routes = {
        "/repos/acme/SelfLoop/commits": [
            _commit("a" * 40, email="octocat@example.com"),
            _commit("b" * 40, email="other@example.com", login="octocat"),
            _commit("c" * 40, email="other@example.com", login="someone"),
            _commit("d" * 40, email="octocat@example.com", date="2026-12-01T10:00:00Z"),
        ],
        "/repos/acme/SelfLoop/issues": [],
        "/repos/acme/SelfLoop/pulls": [],
    }
    transport = FakeTransport(routes)
    provider = GH.GitHubMaterialProvider(
        config={"projects": "SelfLoop = acme/SelfLoop"}, transport=transport
    )
    items, notes = await provider.collect_with_notes(_query(database, admin.id, config))
    assert notes == []
    commits = _items_by_kind(items, "commit")
    assert {item.metadata["sha"] for item in commits} == {"a" * 40, "b" * 40}
    by_sha = {item.metadata["sha"]: item for item in commits}
    assert by_sha["a" * 40].metadata["matched_by"] == ["email"]
    assert by_sha["b" * 40].metadata["matched_by"] == ["login"]
    for item in commits:
        assert item.source == "GitHub"
        assert item.tags == ("dev", "github")
        assert item.stage == STAGE_SELF_OUTPUT
        assert item.metadata["repo"] == "acme/SelfLoop"
        assert item.metadata["url"].startswith("https://github.com/acme/SelfLoop/commit/")
        assert item.time.startswith("2026-12-08")
    summary = _items_by_kind(items, "summary")[0].metadata["structured"]
    assert summary["project"] == "acme/SelfLoop"
    assert summary["commits"] == 2
    assert summary["issues"] == {"closed_by_me": [], "opened_by_me": 0, "assigned_open": []}
    assert summary["prs"] == {"authored": 0, "merged": 0, "assigned": 0, "reviewed": 0}
    # Token only travels in the Authorization header, never in items/details.
    assert any(
        "Bearer secret-token" in headers.get("Authorization", "") for _, headers in transport.calls
    )
    assert "secret-token" not in json.dumps([item.detail for item in items], ensure_ascii=False)
    # Since/until query range was sent.
    commit_url = next(url for url, _ in transport.calls if "/commits" in url)
    query = parse_qs(urlsplit(commit_url).query)
    assert query["since"][0] == "2026-12-06T16:00:00Z"
    assert query["until"][0] == "2026-12-13T16:00:00Z"


async def test_github_provider_matches_issues_created_assigned_closed_and_events(
    database, config, monkeypatch
) -> None:
    admin = await _admin(database)
    monkeypatch.setenv("TASK_CENTER_GITHUB_TOKEN", "token")
    issues_payload = [
        # closed by me in period (created before period)
        _issue(
            18,
            title="close me",
            state="closed",
            author="someone",
            created_at="2026-12-01T10:00:00Z",
            closed_at="2026-12-09T10:00:00Z",
            closed_by="octocat",
        ),
        # assigned to me + open
        _issue(
            19,
            title="assigned to me",
            state="open",
            author="someone",
            updated_at="2026-12-10T10:00:00Z",
            assignees=["octocat"],
        ),
        # created by me
        _issue(
            20,
            title="opened by me",
            state="open",
            author="octocat",
            updated_at="2026-12-11T10:00:00Z",
        ),
        # closed by me detected via issue events (closed_by missing)
        _issue(
            21,
            title="closed via event",
            state="closed",
            author="someone",
            created_at="2026-12-02T10:00:00Z",
            closed_at="2026-12-11T10:00:00Z",
            closed_by=None,
        ),
        # PR-looking issue endpoint row is ignored
        _issue(99, title="PR disguised", pull_request={"url": "x"}),
        # not mine
        _issue(22, title="not mine", author="someone", updated_at="2026-12-12T10:00:00Z"),
    ]
    events_payload = {
        "/repos/acme/SelfLoop/issues/21/events": [
            {
                "event": "closed",
                "actor": {"login": "octocat"},
                "created_at": "2026-12-11T10:00:00Z",
            }
        ]
    }
    routes = {
        "/repos/acme/SelfLoop/commits": [],
        "/repos/acme/SelfLoop/issues": issues_payload,
        "/repos/acme/SelfLoop/pulls": [],
        **events_payload,
    }
    provider = GH.GitHubMaterialProvider(
        config={"projects": "acme/SelfLoop"}, transport=FakeTransport(routes)
    )
    items, notes = await provider.collect_with_notes(_query(database, admin.id, config))
    assert notes == []
    issue_items = {item.metadata["number"]: item for item in _items_by_kind(items, "issue")}
    assert set(issue_items) == {18, 19, 20, 21}
    assert issue_items[18].metadata["status"] == "closed"
    assert issue_items[18].metadata["matched_by"] == ["closed_by_me"]
    assert issue_items[19].metadata["matched_by"] == ["assigned_to_me"]
    assert issue_items[19].stage == STAGE_COLLAB_OUTPUT
    assert issue_items[20].metadata["matched_by"] == ["opened_by_me"]
    assert issue_items[20].stage == STAGE_SELF_OUTPUT
    assert issue_items[21].metadata["matched_by"] == ["closed_by_me"]
    assert issue_items[21].metadata["status"] == "closed"
    assert "状态: closed" in issue_items[18].summary
    assert "状态: open" in issue_items[19].detail
    for item in issue_items.values():
        assert item.source == "GitHub"
        assert item.tags == ("dev", "github")
        assert item.metadata["repo"] == "acme/SelfLoop"
        assert item.metadata["url"].startswith("https://github.com/")
        assert "references" in item.metadata
    summary = _items_by_kind(items, "summary")[0].metadata["structured"]
    assert summary["issues"] == {
        "closed_by_me": ["#18", "#21"],
        "opened_by_me": 1,
        "assigned_open": ["#19"],
    }


async def test_github_provider_matches_prs_author_assigned_review_merged(
    database, config, monkeypatch
) -> None:
    admin = await _admin(database)
    monkeypatch.setenv("TASK_CENTER_GITHUB_TOKEN", "token")
    pulls_payload = [
        _pr(
            30,
            title="authored",
            author="octocat",
            created_at="2026-12-08T10:00:00Z",
            updated_at="2026-12-09T10:00:00Z",
        ),
        _pr(
            31,
            title="merged by me",
            author="other",
            created_at="2026-11-01T10:00:00Z",
            updated_at="2026-12-10T10:00:00Z",
            state="closed",
            merged=True,
            merged_at="2026-12-10T10:00:00Z",
            merged_by="octocat",
        ),
        _pr(
            32,
            title="assigned",
            author="other",
            updated_at="2026-12-11T10:00:00Z",
            assignees=["octocat"],
        ),
        _pr(
            33,
            title="reviewed",
            author="other",
            updated_at="2026-12-12T10:00:00Z",
            state="closed",
        ),
        _pr(34, title="not mine", author="other", updated_at="2026-12-12T12:00:00Z"),
    ]
    routes = {
        "/repos/acme/SelfLoop/commits": [],
        "/repos/acme/SelfLoop/issues": [],
        "/repos/acme/SelfLoop/pulls": pulls_payload,
        "/repos/acme/SelfLoop/pulls/33/reviews": [
            {
                "user": {"login": "octocat"},
                "state": "APPROVED",
                "submitted_at": "2026-12-12T09:00:00Z",
            }
        ],
        "/repos/acme/SelfLoop/pulls/34/reviews": [
            {
                "user": {"login": "octocat"},
                "state": "APPROVED",
                "submitted_at": "2026-11-01T09:00:00Z",
            }
        ],
    }
    provider = GH.GitHubMaterialProvider(
        config={"projects": "acme/SelfLoop"}, transport=FakeTransport(routes)
    )
    items, notes = await provider.collect_with_notes(_query(database, admin.id, config))
    assert notes == []
    pr_items = {item.metadata["number"]: item for item in _items_by_kind(items, "pr")}
    assert set(pr_items) == {30, 31, 32, 33}
    assert pr_items[30].metadata["matched_by"] == ["authored"]
    assert pr_items[30].metadata["status"] == "open"
    assert pr_items[30].stage == STAGE_SELF_OUTPUT
    assert pr_items[31].metadata["matched_by"] == ["merged_by_me"]
    assert pr_items[31].metadata["status"] == "merged"
    assert pr_items[31].stage == STAGE_SELF_OUTPUT
    assert pr_items[32].metadata["matched_by"] == ["assigned_to_me"]
    assert pr_items[32].stage == STAGE_COLLAB_OUTPUT
    assert pr_items[33].metadata["matched_by"] == ["reviewed_by_me"]
    assert pr_items[33].metadata["status"] == "closed"
    assert pr_items[33].stage == STAGE_COLLAB_OUTPUT
    summary = _items_by_kind(items, "summary")[0].metadata["structured"]
    assert summary["prs"] == {"authored": 1, "merged": 1, "assigned": 1, "reviewed": 1}


async def test_github_provider_isolates_repo_api_failures_into_notes(
    database, config, monkeypatch
) -> None:
    admin = await _admin(database)
    monkeypatch.setenv("TASK_CENTER_GITHUB_TOKEN", "secret-token")
    routes = {
        "/repos/acme/Good/commits": [_commit("e" * 40)],
        "/repos/acme/Good/issues": [],
        "/repos/acme/Good/pulls": [],
        "/repos/acme/Bad/commits": (403, {"message": "forbidden"}),
        "/repos/acme/Bad/issues": (403, {"message": "forbidden"}),
        "/repos/acme/Bad/pulls": (403, {"message": "forbidden"}),
    }
    provider = GH.GitHubMaterialProvider(
        config={"projects": "Good = acme/Good\nBad = acme/Bad"},
        transport=FakeTransport(routes),
    )
    items, notes = await provider.collect_with_notes(_query(database, admin.id, config))
    assert any("acme/Bad" in note and "403" in note for note in notes)
    assert all("secret-token" not in note for note in notes)
    assert len(_items_by_kind(items, "commit")) == 1
    summaries = _items_by_kind(items, "summary")
    assert [item.metadata["repo"] for item in summaries] == ["acme/Good"]


async def test_github_provider_paginates_via_link_header_and_isolates_transport_errors(
    database, config, monkeypatch
) -> None:
    admin = await _admin(database)
    monkeypatch.setenv("TASK_CENTER_GITHUB_TOKEN", "token")
    page_calls: list[str] = []

    def commits_route(path: str, query: dict[str, list[str]]) -> Any:
        page_calls.append(query.get("page", ["1"])[0])
        if len(page_calls) == 1:
            return (
                200,
                [_commit("f" * 40)],
                {
                    "Link": "<https://api.github.com/repos/acme/SelfLoop/commits?page=2>; "
                    'rel="next", <https://api.github.com/repos/acme/SelfLoop/commits?page=2>; '
                    'rel="last"'
                },
            )
        return (200, [_commit("9" * 40)], {})

    routes = {
        "/repos/acme/SelfLoop/commits": commits_route,
        "/repos/acme/SelfLoop/issues": [],
        "/repos/acme/SelfLoop/pulls": [],
    }
    provider = GH.GitHubMaterialProvider(
        config={"projects": "acme/SelfLoop"}, transport=FakeTransport(routes)
    )
    items, notes = await provider.collect_with_notes(_query(database, admin.id, config))
    assert notes == []
    assert {item.metadata["sha"] for item in _items_by_kind(items, "commit")} == {
        "f" * 40,
        "9" * 40,
    }
    assert len(page_calls) == 2

    def failing_transport(url: str, headers: dict[str, str], timeout: float) -> Any:
        raise TimeoutError("timed out")

    provider = GH.GitHubMaterialProvider(
        config={"projects": "acme/SelfLoop"}, transport=failing_transport
    )
    items, notes = await provider.collect_with_notes(_query(database, admin.id, config))
    assert items == []
    assert any("acme/SelfLoop" in note and "读取失败" in note for note in notes)
    assert all("token" not in note for note in notes)


async def test_github_card_reference_linking_and_real_status(database, config, monkeypatch) -> None:
    admin = await _admin(database)
    monkeypatch.setenv("TASK_CENTER_GITHUB_TOKEN", "token")
    routes = {
        "/repos/acme/SelfLoop/commits": [],
        "/repos/acme/SelfLoop/issues": [
            _issue(
                17,
                title="in progress",
                state="open",
                author="someone",
                updated_at="2026-12-09T10:00:00Z",
                assignees=["octocat"],
            ),
            _issue(
                18,
                title="closed one",
                state="closed",
                author="someone",
                created_at="2026-12-01T10:00:00Z",
                closed_at="2026-12-09T10:00:00Z",
                closed_by="octocat",
            ),
            _issue(
                19,
                title="closed two",
                state="closed",
                author="someone",
                created_at="2026-12-01T10:00:00Z",
                closed_at="2026-12-10T10:00:00Z",
                closed_by="octocat",
            ),
            _issue(
                20,
                title="closed three",
                state="closed",
                author="someone",
                created_at="2026-12-01T10:00:00Z",
                closed_at="2026-12-11T10:00:00Z",
                closed_by="octocat",
            ),
        ],
        "/repos/acme/SelfLoop/pulls": [],
    }
    clear_material_sources()
    provider = GH.GitHubMaterialProvider(
        config={"projects": "LikeWater = acme/SelfLoop"}, transport=FakeTransport(routes)
    )
    register_material_source(CardsMaterialProvider())
    register_material_source(provider)
    try:
        await periods.ensure_period(database, "week", "2026-W50", actor=admin)
        period_row = await periods.get_period_by_key(database, "week", "2026-W50", actor=admin)
        period = periods.period_dict(period_row)  # type: ignore[arg-type]
        await planner.create_entry(
            database,
            entry_date="2026-12-09",
            tag="work",
            start_time=None,
            end_time=None,
            content="完成 #18/#19/#20，继续 #17，别碰 #170",
            actor=admin,
        )
        await planner.create_entry(
            database,
            entry_date="2026-12-10",
            tag="work",
            start_time=None,
            end_time=None,
            content="LikeWater #17 跟进",
            actor=admin,
        )
        materials = await review_materials.collect_materials(
            database, owner_id=admin.id, period=period, config=config, actor=admin
        )
    finally:
        clear_material_sources()

    assert materials["gaps"] == []
    cards = {card["title"]: card for card in materials["cards"]}
    first = cards["完成 #18/#19/#20，继续 #17，别碰 #170"]
    linked = {
        item["metadata"]["number"]: item
        for item in first["materials"]
        if "number" in item["metadata"]
    }
    assert set(linked) == {17, 18, 19, 20}
    assert all(item["linked_by"] == "reference" for item in linked.values())
    assert linked[18]["metadata"]["status"] == "closed"
    assert "状态: closed" in linked[18]["summary"]
    assert linked[17]["stage"] == STAGE_COLLAB_OUTPUT
    second = cards["LikeWater #17 跟进"]
    second_numbers = [
        item["metadata"]["number"] for item in second["materials"] if "number" in item["metadata"]
    ]
    assert second_numbers == [17]
    # #170 is not matched to #17.
    assert all(item["metadata"].get("number") != 170 for item in first["materials"])


def test_github_reference_matching_is_boundary_aware_and_ambiguous_numbers() -> None:
    assert review_materials._reference_matches("#18/#19/#20", "#18") is True
    assert review_materials._reference_matches("别碰 #170", "#17") is False
    assert review_materials._reference_matches("LikeWater#17", "#17") is False
    assert review_materials._reference_matches("LikeWater#17", "LikeWater#17") is True
    assert review_materials._reference_matches("LikeWater #17 跟进", "LikeWater #17") is True
    project = GH.GitHubProject(repo="acme/SelfLoop", alias="LikeWater")
    assert "#17" in GH._reference_tokens(project, 17, {17: {"acme/selfloop"}})
    # Same number exists in two repos: plain #17 is omitted to stay trustworthy.
    ambiguous = GH._reference_tokens(project, 17, {17: {"acme/selfloop", "acme/other"}})
    assert "#17" not in ambiguous
    assert "LikeWater#17" in ambiguous
    assert "acme/SelfLoop#17" in ambiguous


def test_github_plugin_manifest_default_disabled_and_configured() -> None:
    registry = PluginRegistry(plugins_dir=REPO_PLUGINS_DIR)
    records = {record.id: record for record in registry.discover(entry_points=[])}
    assert registry.errors() == {}
    record = records["github"]
    assert record.manifest is not None
    assert record.manifest.enabled is False
    assert record.status == "disabled"
    assert record.manifest.provides == (
        "material_source:github",
        "ai_tool:github_activity",
        "ai_tool:github_get_item",
    )
    assert record.manifest.contributions["material_sources"] == ["github"]
    assert record.manifest.contributions["ai_tools"] == ["github_activity", "github_get_item"]
    assert record.manifest.capabilities.get("ai") is True
    schema = record.manifest.config_schema
    assert "projects" in schema and "token_env" in schema
    assert schema["token_env"]["default"] == "TASK_CENTER_GITHUB_TOKEN"


def test_github_plugin_registers_and_disables_material_source(config) -> None:
    copy_bundled_plugin(config.project_root, "github")
    enable_bundled_plugins(config.project_root, "github")
    standalone = replace(config, plugins=PluginsConfig(enabled=("github",)))
    clear_material_sources()
    runtime = PluginRuntime(standalone, plugins_dir=config.project_root / "plugins")
    try:
        runtime.load_all()
        assert runtime.is_loaded("github"), runtime.errors()
        ids = {provider.spec.id for provider in get_material_sources()}
        assert "github" in ids
        specs = {provider.spec.id: provider.spec for provider in get_material_sources()}
        assert specs["github"].tags == ("dev", "github")
        assert specs["github"].stage == STAGE_SELF_OUTPUT
        assert "github" in runtime.contributions()["material_sources"]

        runtime.disable_plugin("github", persist=False)
        assert runtime.is_loaded("github") is False
        assert "github" not in {provider.spec.id for provider in get_material_sources()}
    finally:
        runtime.unload_all()
        clear_material_sources()
