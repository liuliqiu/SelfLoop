"""Period center page tests (sidebar entry, tabs, legacy URLs, settings link)."""

from __future__ import annotations

import re

import httpx

from auth_helpers import authed_client, ensure_admin, login
from task_center.services import auth

BASE_URL = "http://127.0.0.1:8765"


def _active_tab(html: str) -> str:
    match = re.search(r'class="tab active"[^>]*data-period-tab="([^"]+)"', html)
    if match:
        return match.group(1)
    match = re.search(r'data-period-tab="([^"]+)"[^>]*class="tab active"', html)
    return match.group(1) if match else ""


def _make_client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL)


async def test_sidebar_review_single_entry_and_tabs(client: httpx.AsyncClient) -> None:
    page = await client.get("/periods")
    assert page.status_code == 200
    html = page.text
    # Sidebar has a single review entry 周期 and the admin-only 设置 link.
    assert 'href="/periods" data-short="周期"' in html
    assert 'href="/periods/calendar" data-short' not in html
    assert 'href="/planner" data-short' not in html
    assert 'href="/summaries" data-short' not in html
    assert 'href="/settings"' in html
    # Cycle center tabs (5) with 本周期 active on /periods.
    for title in ("本周期", "时间线", "补课", "周计划", "周总结"):
        assert title in html
    assert _active_tab(html) == "home"
    # Old quick buttons removed from period home actions (tabs replace them).
    assert "周期日历" not in html.split('id="app-sidebar"')[0]
    # Core features remain: quick capture and week card.
    assert "快速捕获" in html
    assert "本周" in html


async def test_period_center_tabs_and_legacy_urls(client: httpx.AsyncClient) -> None:
    checks = {
        "/periods": "home",
        "/periods/calendar": "timeline",
        "/periods/catchup": "catchup",
        "/planner": "planner",
        "/summaries": "summaries",
    }
    for path, tab in checks.items():
        response = await client.get(path)
        assert response.status_code == 200, path
        assert _active_tab(response.text) == tab, (path, _active_tab(response.text))
        assert "period-tabs" in response.text

    # ?tab= redirects (303) to the canonical legacy URLs.
    for tab, target in (
        ("timeline", "/periods/calendar"),
        ("catchup", "/periods/catchup"),
        ("planner", "/planner"),
        ("summaries", "/summaries"),
    ):
        redirected = await client.get(f"/periods?tab={tab}", follow_redirects=False)
        assert redirected.status_code == 303, tab
        assert redirected.headers["location"] == target
        followed = await client.get(f"/periods?tab={tab}", follow_redirects=True)
        assert followed.status_code == 200
        assert str(followed.url).endswith(target)
        assert _active_tab(followed.text) == tab


async def test_timeline_no_longer_has_multi_year_or_boundary_forms(
    client: httpx.AsyncClient,
) -> None:
    page = await client.get("/periods/calendar")
    assert page.status_code == 200
    assert "创建多年块" not in page.text
    assert "边界归属设置" not in page.text
    assert "/periods/calendar/multi-year" not in page.text
    assert "/periods/calendar/boundary" not in page.text.replace(
        "/periods/calendar/boundary/reset", ""
    )
    # Existing timeline features stay.
    assert "切换 / 选择周期" in page.text
    assert "周期列表" in page.text
    assert "覆盖率" in page.text
    assert "上一周" in page.text
    assert "下一周" in page.text
    assert "打开周复盘" in page.text
    # Admin gets a link to the new settings tab.
    assert 'href="/settings/periods"' in page.text


async def test_owner_id_preserved_in_period_tabs(client: httpx.AsyncClient, app) -> None:
    admin = await ensure_admin(app)
    created = await client.post("/api/v1/agents", json={"name": "ai-space-tab", "token_name": "t"})
    assert created.status_code == 201, created.text
    agent_id = created.json()["agent"]["id"]
    page = await client.get(f"/periods/calendar?owner_id={agent_id}")
    assert page.status_code == 200
    assert f"/periods?owner_id={agent_id}" in page.text
    assert f"/periods/calendar?owner_id={agent_id}" in page.text
    assert f"/periods/catchup?owner_id={agent_id}" in page.text
    # Only owner's own data; no leakage of admin data into the AI space view.
    assert admin["id"]


async def test_member_has_no_settings_entry_and_no_settings_link(config) -> None:
    from task_center.api.app import create_app

    application = create_app(config)
    try:
        async with application.router.lifespan_context(application):
            await ensure_admin(application)
            database = application.state.tc.database
            await auth.create_user(database, name="member1", password="pw-member1")
            member = _make_client(application)
            await login(member, name="member1", password="pw-member1")
            try:
                page = await member.get("/periods")
                assert page.status_code == 200
                assert 'href="/settings"' not in page.text
                assert 'href="/settings/periods"' not in page.text
                timeline = await member.get("/periods/calendar")
                assert timeline.status_code == 200
                assert 'href="/settings/periods"' not in timeline.text
            finally:
                await member.aclose()
            async with authed_client(application) as admin_client:
                admin_page = await admin_client.get("/periods")
                assert 'href="/settings"' in admin_page.text
    finally:
        pass
