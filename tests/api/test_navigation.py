"""Navigation merge + file center tabs/upload tests (issues #2, #4)."""

from __future__ import annotations

import re

import httpx

from task_center.services import auth


async def test_sidebar_merged_nav_entries(client: httpx.AsyncClient) -> None:
    page = await client.get("/")
    assert page.status_code == 200
    sidebar = page.text.split('id="app-sidebar"')[1].split("</aside>")[0]
    # Core nav: 概览 / 智能体 / 文件中心 (+ admin 设置); no separate 请求/投递/上传.
    assert 'href="/" data-short="概览"' in sidebar
    assert 'href="/agents" data-short="智能体" title="智能体"' in sidebar
    assert 'href="/artifacts" data-short="文件" title="文件中心"' in sidebar
    assert sidebar.count('href="/agents"') == 1
    assert 'href="/requests"' not in sidebar
    assert 'href="/deliveries"' not in sidebar
    assert 'href="/uploads"' not in sidebar
    assert 'href="/artifacts" data-short="结果"' not in sidebar
    assert "AI 空间" not in sidebar
    assert "结果文件" not in sidebar
    assert "上传 Markdown" not in sidebar
    assert 'href="/settings"' in sidebar


async def test_agent_pages_have_tabs_and_sidebar_active(client: httpx.AsyncClient) -> None:
    checks = {
        "/agents": "agents",
        "/requests": "requests",
        "/deliveries": "deliveries",
    }
    for path, active in checks.items():
        page = await client.get(path)
        assert page.status_code == 200, path
        html = page.text
        sidebar = html.split('id="app-sidebar"')[1].split("</aside>")[0]
        assert re.search(r'class="active"\s+href="/agents"', sidebar), path
        # Shared three tabs.
        assert "agent-tabs" in html
        for tab_href in ("/agents", "/requests", "/deliveries"):
            assert f'href="{tab_href}"' in html
        matches = re.findall(r'class="tab active" data-agent-tab="([^"]+)"', html)
        assert matches == [active], (path, matches)
        assert 'class="tab ' in html


async def test_file_center_pages_have_tabs_and_sidebar_active(client: httpx.AsyncClient) -> None:
    checks = {"/artifacts": "recent", "/uploads": "docs", "/artifacts?tab=browse": "browse"}
    for path, active in checks.items():
        page = await client.get(path)
        assert page.status_code == 200, path
        html = page.text
        sidebar = html.split('id="app-sidebar"')[1].split("</aside>")[0]
        assert re.search(r'class="active"\s+href="/artifacts"', sidebar), path
        assert "file-center-tabs" in html
        matches = re.findall(r'class="tab active" data-file-tab="([^"]+)"', html)
        assert matches == [active], (path, matches)


async def test_periods_error_pages_do_not_500(app, client: httpx.AsyncClient) -> None:
    db = app.state.tc.database
    await auth.create_user(db, name="member-x", password="pw-member-x")
    member = await auth.get_user_by_name(db, "member-x")
    assert member is not None

    for owner in ("u_nonexistent", member.id):
        page = await client.get("/periods", params={"owner_id": owner})
        assert page.status_code in {403, 404}, (owner, page.status_code)
        assert "UndefinedError" not in page.text
        assert page.status_code != 500

    # Quick capture failure path (unauthorized/nonexistent owner) also stays safe.
    failed = await client.post(
        "/periods/captures",
        params={"owner_id": "u_nonexistent"},
        data={"title": "t", "body": "b"},
        follow_redirects=False,
    )
    assert failed.status_code == 404, failed.text
    assert "UndefinedError" not in failed.text

    # Validation failure on own space renders the home page with an error (422).
    invalid = await client.post(
        "/periods/captures",
        data={"title": "", "body": "", "link": ""},
        follow_redirects=False,
    )
    assert invalid.status_code == 422, invalid.text
    assert "UndefinedError" not in invalid.text
