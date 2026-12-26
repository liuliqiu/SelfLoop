"""Issue #28: 收件箱 as the 4th tab of the 智能体 group (no standalone nav).

Covers:
* four-tab order/links/highlight on /agents, /requests, /deliveries, /capture;
* 收件箱 tab only rendered when the capture plugin is loaded;
* capture disable/enable hides/restores the tab while keeping /capture 404/200;
* legacy inbox flows (create/edit/link/evidence/archive/filters/owner_id/AI
  classify suggestion with mock gateway only) keep working unchanged.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import httpx

from auth_helpers import authed_client
from plugin_helpers import DEFAULT_PLUGINS, copy_bundled_plugin
from task_center.ai_gateway import AIGateway
from task_center.ai_provider import MockProvider
from task_center.api.app import create_app
from task_center.config import (
    AiConfig,
    Config,
    HealthConfig,
    PluginsConfig,
    VisualsConfig,
)
from task_center.services import access, periods, reviews

BASE_URL = "http://127.0.0.1:8765"


def _client(app: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL)


def _fresh_config(root: Path, *, plugins: PluginsConfig | None = None) -> Config:
    root = root.resolve()
    for plugin_id in DEFAULT_PLUGINS:
        copy_bundled_plugin(root, plugin_id)
    return Config(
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
        artifact_roots=(root / "var" / "radar", root / "var" / "tech-radar"),
        artifact_upload_dir=root / "var" / "uploads",
        visuals=VisualsConfig(
            imagekit_path=root / "missing-imagekit",
            output_dir=root / "output" / "visuals",
        ),
        health=HealthConfig(data_dir=root / "var" / "health"),
        plugins=plugins or PluginsConfig(),
    )


def _tabs(html: str) -> list[tuple[str, str]]:
    """Return ``[(data-agent-tab, href), ...]`` in rendered order."""

    block = html.split('<nav class="tabs agent-tabs"')[1].split("</nav>")[0]
    return re.findall(r'data-agent-tab="([^"]+)"\s+href="([^"]+)"', block)


def _active_tabs(html: str) -> list[str]:
    return re.findall(r'class="tab active" data-agent-tab="([^"]+)"', html)


def _sidebar(html: str) -> str:
    return html.split('id="app-sidebar"')[1].split("</aside>")[0]


async def test_four_agent_tabs_order_links_highlight_and_sidebar(client: httpx.AsyncClient) -> None:
    checks = {
        "/agents": "agents",
        "/requests": "requests",
        "/deliveries": "deliveries",
        "/capture": "capture",
    }
    expected = [
        ("agents", "/agents"),
        ("requests", "/requests"),
        ("deliveries", "/deliveries"),
        ("capture", "/capture"),
    ]
    for path, active in checks.items():
        page = await client.get(path)
        assert page.status_code == 200, path
        html = page.text
        assert "agent-tabs" in html
        assert _tabs(html) == expected, path
        assert _active_tabs(html) == [active], path
        sidebar = _sidebar(html)
        # Single 智能体 sidebar entry, active on all four pages; no capture nav.
        assert re.search(r'class="active"\s+href="/agents"', sidebar), path
        assert sidebar.count('href="/agents"') == 1
        assert 'href="/capture"' not in sidebar
        assert "收件箱" not in sidebar


async def test_inbox_page_keeps_filters_and_owner_id_params(client: httpx.AsyncClient, app) -> None:
    created = await client.post("/api/v1/agents", json={"name": "ai-inbox", "token_name": "t"})
    assert created.status_code == 201, created.text
    agent_id = created.json()["agent"]["id"]

    filtered = await client.get(
        "/capture", params={"owner_id": agent_id, "status": "inbox", "source": "link"}
    )
    assert filtered.status_code == 200
    html = filtered.text
    assert _active_tabs(html) == ["capture"]
    assert f'name="owner_id" value="{agent_id}"' in html
    assert f'href="/capture?owner_id={agent_id}"' in html
    assert '<option value="inbox" selected>' in html
    assert '<option value="link" selected>' in html
    assert "只读空间" in html

    # Own-space inbox keeps the owner_id-less create action and filters.
    own = await client.get("/capture")
    assert own.status_code == 200
    assert 'action="/capture"' in own.text
    assert f'action="/capture?owner_id={agent_id}"' not in own.text


async def test_capture_disable_hides_tab_and_reenable_restores(
    client: httpx.AsyncClient, app
) -> None:
    assert _tabs((await client.get("/capture")).text)[-1] == ("capture", "/capture")

    disabled = await client.post("/settings/plugins/capture/disable", follow_redirects=False)
    assert disabled.status_code == 303
    assert app.state.plugin_runtime.is_loaded("capture") is False

    # Inbox route keeps its existing unavailable behavior.
    assert (await client.get("/capture")).status_code == 404
    # First three tabs and pages still work without the capture tab.
    for path, active in (
        ("/agents", "agents"),
        ("/requests", "requests"),
        ("/deliveries", "deliveries"),
    ):
        page = await client.get(path)
        assert page.status_code == 200, path
        html = page.text
        assert _tabs(html) == [
            ("agents", "/agents"),
            ("requests", "/requests"),
            ("deliveries", "/deliveries"),
        ], path
        assert _active_tabs(html) == [active], path
        assert 'href="/capture"' not in _sidebar(html)

    enabled = await client.post("/settings/plugins/capture/enable", follow_redirects=False)
    assert enabled.status_code == 303
    assert app.state.plugin_runtime.is_loaded("capture") is True
    restored = await client.get("/capture")
    assert restored.status_code == 200
    assert _tabs(restored.text)[-1] == ("capture", "/capture")
    assert _active_tabs(restored.text) == ["capture"]
    assert _tabs((await client.get("/agents")).text)[-1] == ("capture", "/capture")


async def test_tab_hidden_when_capture_never_enabled(tmp_path: Path) -> None:
    config = _fresh_config(tmp_path, plugins=PluginsConfig(enabled=("review",)))
    application = create_app(config)
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as client,
    ):
        assert application.state.plugin_runtime.is_loaded("capture") is False
        assert (await client.get("/capture")).status_code == 404
        agents = await client.get("/agents")
        assert agents.status_code == 200
        assert _tabs(agents.text) == [
            ("agents", "/agents"),
            ("requests", "/requests"),
            ("deliveries", "/deliveries"),
        ]
        assert "agent-tabs" in agents.text


async def test_capture_plugin_manifests_no_nav_artifact() -> None:
    from plugin_helpers import REPO_PLUGINS_DIR
    from task_center.plugins import PluginRegistry

    registry = PluginRegistry(plugins_dir=REPO_PLUGINS_DIR)
    registry.discover(entry_points=[])
    manifest = registry.manifests()["capture"]
    assert "nav:capture" not in manifest.provides
    assert "job_handler:capture.poll" in manifest.provides
    contributions = manifest.contributions
    assert isinstance(contributions, dict)
    assert "nav" not in (contributions.get("ui_slots") or [])


async def test_inbox_flow_regression_with_mock_ai(client: httpx.AsyncClient, app: Any) -> None:
    state = app.state.tc
    admin = await access.ensure_default_admin(state.database)
    period = await periods.ensure_period(state.database, "week", "2026-W51", actor=admin)
    review = await reviews.save_summary(
        state.database, period["id"], "## 输出\n收件箱复盘内容", actor=admin
    )

    # Create (with period link) via the inbox form, keeping the 303 redirect.
    created = await client.post(
        "/capture",
        data={
            "title": "收件箱条目",
            "link": "https://example.com/a",
            "body": "正文",
            "source": "",
            "period_id": period["id"],
        },
        follow_redirects=False,
    )
    assert created.status_code == 303
    assert created.headers["location"] == "/capture"
    page = await client.get("/capture")
    assert page.status_code == 200
    assert "收件箱条目" in page.text
    assert "agent-tabs" in page.text
    assert _active_tabs(page.text) == ["capture"]
    match = re.search(r'action="/capture/(cap_[^/"]+)/edit', page.text)
    assert match is not None, page.text
    capture_id = match.group(1)

    # Edit.
    edited = await client.post(
        f"/capture/{capture_id}/edit",
        data={"title": "已编辑", "link": "", "body": "新正文"},
        follow_redirects=False,
    )
    assert edited.status_code == 303
    assert edited.headers["location"] == "/capture"
    assert "已编辑" in (await client.get("/capture")).text

    # Link to period (already linked then re-link is idempotent).
    linked = await client.post(
        f"/capture/{capture_id}/link",
        data={"period_id": period["id"]},
        follow_redirects=False,
    )
    assert linked.status_code == 303
    assert linked.headers["location"] == "/capture"

    # Convert to evidence.
    evidence = await client.post(
        f"/capture/{capture_id}/evidence",
        data={"review_id": review["id"], "role": "input"},
        follow_redirects=False,
    )
    assert evidence.status_code == 303
    assert evidence.headers["location"] == "/capture"
    rows = await reviews.list_evidence(state.database, review["id"], actor=admin)
    assert len(rows) == 1
    assert rows[0]["capture_id"] == capture_id

    # AI classify uses the injected mock gateway only (never a paid provider).
    # Add a fresh unlinked capture so the inbox is non-empty for classification.
    extra = await client.post(
        "/capture",
        data={"title": "待分类", "body": "待分类内容", "link": "", "source": ""},
        follow_redirects=False,
    )
    assert extra.status_code == 303
    payload = json.dumps({"kind": "link", "tags": ["tech"], "summary": "摘要"}, ensure_ascii=False)
    provider = MockProvider([payload])
    state.ai_gateway = AIGateway(
        AiConfig(
            enabled=True,
            provider="mock",
            model="mock-model",
            budget_usd=10.0,
            rate_limit_per_minute=120,
        ),
        db=state.database,
        provider_factory=lambda profile: provider,
    )
    classified = await client.post("/capture/ai/classify", follow_redirects=False)
    assert classified.status_code == 303
    location = classified.headers["location"]
    assert location.startswith("/capture?notice=")
    notice_page = await client.get(location)
    assert "data-ai-notice" in notice_page.text
    assert "已生成 1 条捕获整理建议" in notice_page.text
    assert "待分类" in notice_page.text
    assert "data-ai-capture-suggestions" in notice_page.text
    assert "AI 生成" in notice_page.text

    # Archive.
    archived = await client.post(f"/capture/{capture_id}/archive", follow_redirects=False)
    assert archived.status_code == 303
    assert archived.headers["location"] == "/capture"
    archived_page = await client.get("/capture", params={"status": "archived"})
    assert archived_page.status_code == 200
    assert "已编辑" in archived_page.text

    # Unauthorized/nonexistent owner still fails cleanly with 404.
    failed = await client.get("/capture", params={"owner_id": "u_nonexistent"})
    assert failed.status_code in {403, 404}
    assert "UndefinedError" not in failed.text


async def test_inbox_post_paths_unchanged_when_capture_disabled(client: httpx.AsyncClient) -> None:
    disabled = await client.post("/settings/plugins/capture/disable", follow_redirects=False)
    assert disabled.status_code == 303
    for path in (
        "/capture",
        "/capture/cap_missing/edit",
        "/capture/cap_missing/archive",
        "/capture/cap_missing/link",
        "/capture/ai/classify",
    ):
        response = await client.post(path, data={"title": "x"}, follow_redirects=False)
        assert response.status_code == 404, path


async def test_disabled_capture_in_fresh_app_agent_pages_ok(tmp_path: Path) -> None:
    config = _fresh_config(tmp_path, plugins=PluginsConfig(enabled=tuple(DEFAULT_PLUGINS)))
    application = create_app(config)
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as client,
    ):
        runtime = application.state.plugin_runtime
        assert runtime.is_loaded("capture") is True
        # Unload at runtime (simulates uninstall) -> tab gone, /capture 404.
        runtime.unload_plugin("capture")
        assert runtime.is_loaded("capture") is False
        assert (await client.get("/capture")).status_code == 404
        agents = await client.get("/agents")
        assert agents.status_code == 200
        assert [tab for tab, _href in _tabs(agents.text)] == ["agents", "requests", "deliveries"]
        # Other plugin nav (review / automation / assistant) stays intact.
        nav = {entry["href"] for entry in runtime.ui_slot_entries("nav")}
        assert "/periods" in nav
        assert "/assistant" in nav
        sidebar = _sidebar((await client.get("/")).text)
        assert 'href="/agents" data-short="智能体"' in sidebar
        assert 'href="/capture"' not in sidebar
