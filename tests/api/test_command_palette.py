"""Command palette API + markup/JS checks (issue #16)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx

from auth_helpers import ensure_admin, login
from task_center.api.app import create_app
from task_center.services import auth

BASE_URL = "http://127.0.0.1:8765"
REPO_ROOT = Path(__file__).resolve().parents[2]
JS_PATH = REPO_ROOT / "src" / "task_center" / "web" / "static" / "command_palette.js"


def _client(app: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL)


async def _admin_login(app: Any, client: httpx.AsyncClient) -> str:
    page = await client.get("/login")
    assert page.status_code == 200
    import re

    match = re.search(r'<meta name="csrf-token" content="([^"]*)"', page.text)
    assert match is not None
    csrf = match.group(1)
    response = await client.post(
        "/login",
        data={"name": "admin", "password": "admin-passw0rd", "_csrf": csrf},
        follow_redirects=False,
    )
    assert response.status_code == 303
    client.headers["X-CSRF-Token"] = csrf
    return csrf


async def test_nav_api_requires_login(config) -> None:
    application = create_app(config)
    async with application.router.lifespan_context(application):
        await ensure_admin(application)
        anon = _client(application)
        try:
            response = await anon.get("/api/v1/nav")
            assert response.status_code == 401
            payload = response.json()
            assert payload["error"]["code"] == "unauthenticated"
        finally:
            await anon.aclose()


async def test_nav_api_admin_items_structure_and_groups(
    client: httpx.AsyncClient,
) -> None:
    response = await client.get("/api/v1/nav")
    assert response.status_code == 200
    payload = response.json()
    assert isinstance(payload.get("items"), list)
    items = payload["items"]
    assert items
    for item in items:
        for key in ("title", "href", "group", "keywords", "kind"):
            assert key in item, item
            assert isinstance(item[key], str)
        assert item["href"].startswith("/")
        assert item["title"]
    by_href = {item["href"]: item for item in items}
    # Stable ordering / no duplicate hrefs.
    hrefs = [item["href"] for item in items]
    assert len(hrefs) == len(set(hrefs))
    groups = {item["group"] for item in items}
    assert {"核心", "插件", "设置"} <= groups
    # Core pages.
    for href, title in (
        ("/", "概览"),
        ("/agents", "智能体"),
        ("/requests", "请求"),
        ("/deliveries", "投递"),
        ("/artifacts", "文件中心"),
        ("/uploads", "上传文档"),
    ):
        assert href in by_href, href
        assert by_href[href]["title"] == title
        assert by_href[href]["group"] == "核心"
    # Enabled plugin nav entries.
    for href in (
        "/periods",
        "/automation",
        "/assistant",
        "/results",
        "/links",
        "/visuals",
    ):
        assert href in by_href, href
        assert by_href[href]["kind"] == "plugin_page"
    # issue #28: capture inbox is a tab under 智能体, not a standalone nav item.
    assert "/capture" not in by_href
    # issue #27: automation is a single nav entry with in-page tabs.
    for href in ("/scripts", "/tasks", "/runs"):
        assert href not in by_href, href
    # Plugin list + settings links.
    review_settings = by_href.get("/settings/plugins/review")
    assert review_settings is not None
    assert review_settings["group"] == "插件"
    assert "review" in review_settings["keywords"]
    garmin_settings = by_href.get("/settings/plugins/garmin")
    assert garmin_settings is not None
    assert "已启用" in garmin_settings["keywords"]
    assert "garmin" in garmin_settings["keywords"]
    # Settings tabs.
    settings_hrefs = {item["href"] for item in items if item["group"] == "设置"}
    for href in (
        "/settings",
        "/settings/plugins",
        "/settings/accounts",
        "/settings/config",
        "/settings/models",
        "/settings/nav",
        "/settings/periods",
    ):
        assert href in settings_hrefs, href
    # Keyword search support for settings tab.
    assert "导航" in by_href["/settings/nav"]["keywords"]


async def test_nav_api_filters_hidden_nav_items(client: httpx.AsyncClient) -> None:
    # Hide core 智能体 and plugin 周期 through the settings tab form.
    saved = await client.post(
        "/settings/nav",
        data={
            "visible:/agents": "0",
            "visible:/periods": "0",
            "visible:/": "1",
            "visible:/artifacts": "1",
            "order:/": "1",
            "order:/artifacts": "2",
        },
        follow_redirects=False,
    )
    assert saved.status_code == 303
    items = (await client.get("/api/v1/nav")).json()["items"]
    hrefs = {item["href"] for item in items}
    assert "/agents" not in hrefs
    assert "/periods" not in hrefs
    # Related non-hidden pages remain.
    assert "/" in hrefs
    assert "/artifacts" in hrefs
    # Plugin pages like /capture are not nav entries (issue #28).
    assert "/capture" not in hrefs
    # Settings management link is never hidden.
    assert "/settings/plugins/review" in hrefs
    assert "/settings/nav" in hrefs

    # Un-hiding restores them.
    restored = await client.post(
        "/settings/nav",
        data={"visible:/agents": "1", "visible:/periods": "1"},
        follow_redirects=False,
    )
    assert restored.status_code == 303
    hrefs_after = {item["href"] for item in (await client.get("/api/v1/nav")).json()["items"]}
    assert "/agents" in hrefs_after
    assert "/periods" in hrefs_after


async def test_nav_api_member_has_no_admin_settings(client: httpx.AsyncClient, app) -> None:
    database = app.state.tc.database
    await auth.create_user(database, name="member-palette", password="pw-member-palette")
    member = _client(app)
    await login(member, name="member-palette", password="pw-member-palette")
    try:
        response = await member.get("/api/v1/nav")
        assert response.status_code == 200
        items = response.json()["items"]
        hrefs = {item["href"] for item in items}
        assert "/" in hrefs
        assert "/agents" in hrefs
        assert "/periods" in hrefs
        groups = {item["group"] for item in items}
        assert "设置" not in groups
        assert all(not href.startswith("/settings") for href in hrefs)
        assert all(item["kind"] != "settings" for item in items)
        assert "/settings/plugins/review" not in hrefs
    finally:
        await member.aclose()


async def test_nav_api_disabled_plugin_entries_disappear(client: httpx.AsyncClient) -> None:
    assert (
        await client.post("/settings/plugins/review/disable", follow_redirects=False)
    ).status_code == 303
    items = (await client.get("/api/v1/nav")).json()["items"]
    hrefs = {item["href"] for item in items}
    assert "/periods" not in hrefs
    assert "/settings/periods" not in hrefs
    # Plugin settings link still discoverable (disabled plugin) for admin.
    assert "/settings/plugins/review" in hrefs


async def test_base_html_contains_command_palette_markup(client: httpx.AsyncClient) -> None:
    page = await client.get("/")
    assert page.status_code == 200
    html = page.text
    assert '<script src="/static/command_palette.js" defer></script>' in html
    assert 'src="/static/app.js"' in html
    assert 'id="command-palette"' in html
    assert "data-command-palette" in html
    assert 'role="dialog"' in html
    assert 'aria-modal="true"' in html
    assert 'id="command-palette-input"' in html
    assert 'role="combobox"' in html
    assert 'aria-controls="command-palette-list"' in html
    assert 'id="command-palette-list"' in html
    assert 'role="listbox"' in html
    assert 'aria-label="命令面板"' in html
    assert "Ctrl" in html and "K" in html
    assert "/static/app.css" in html


async def test_login_and_anonymous_pages_skip_command_palette(config) -> None:
    application = create_app(config)
    async with application.router.lifespan_context(application):
        anon = _client(application)
        try:
            login_page = await anon.get("/login")
            assert login_page.status_code == 200
            assert "command_palette.js" not in login_page.text
            assert 'id="command-palette"' not in login_page.text
        finally:
            await anon.aclose()


async def test_command_palette_js_file_structure() -> None:
    assert JS_PATH.is_file()
    source = JS_PATH.read_text(encoding="utf-8")
    for needle in (
        'addEventListener("keydown"',
        "event.ctrlKey",
        "event.metaKey",
        'key === "k"',
        "event.preventDefault()",
        '"escape"',
        '"arrowdown"',
        '"arrowup"',
        '"enter"',
        "window.location.href",
        "/api/v1/nav",
        "command-palette",
        ".focus()",
        "toLowerCase()",
        "indexOf(",
        "aria-selected",
        'role", "option"',
    ):
        assert needle in source, needle
    # Vanilla JS: no external dependencies / imports / Node build tooling.
    assert "import " not in source
    assert "require(" not in source
    assert "npm" not in source.lower()
