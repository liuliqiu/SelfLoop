from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import httpx

from auth_helpers import DEFAULT_PASSWORD, DEFAULT_USER, ensure_admin, login
from task_center.api.app import create_app
from task_center.services import auth
from task_center.timeutil import iso, utcnow


async def test_unauthenticated_page_redirects_and_api_401(app, config) -> None:
    await ensure_admin(app)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as bare:
        page = await bare.get("/tasks", follow_redirects=False)
        assert page.status_code == 303
        assert page.headers["location"] == "/login?next=/tasks"
        query = await bare.get("/planner?week=2026-W49", follow_redirects=False)
        assert query.status_code == 303
        assert query.headers["location"] == "/login?next=/planner%3Fweek%3D2026-W49"
        api = await bare.get("/api/v1/tasks")
        assert api.status_code == 401
        assert api.json()["error"]["code"] == "unauthenticated"
        post = await bare.post("/api/v1/links", json={"url": "https://example.com"})
        assert post.status_code == 401
        health = await bare.get("/health")
        assert health.status_code == 200
        assert (await bare.get("/login")).status_code == 200
        assert (await bare.get("/static/app.css")).status_code == 200


async def test_login_success_failure_and_logout(app, config) -> None:
    await ensure_admin(app)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as c:
        login_page = await c.get("/login?next=/tasks")
        assert login_page.status_code == 200
        csrf = c.cookies.get("tc_csrf", "")
        assert csrf
        assert 'name="_csrf"' in login_page.text
        assert 'name="name"' in login_page.text

        missing_csrf = await c.post(
            "/login",
            data={"name": DEFAULT_USER, "password": DEFAULT_PASSWORD},
            follow_redirects=False,
        )
        assert missing_csrf.status_code == 403

        wrong = await c.post(
            "/login",
            data={
                "name": DEFAULT_USER,
                "password": "wrong-password",
                "_csrf": csrf,
                "next": "/tasks",
            },
            follow_redirects=False,
        )
        assert wrong.status_code == 401
        assert "用户名或密码错误" in wrong.text
        assert "tc_session" not in c.cookies

        unknown = await c.post(
            "/login",
            data={"name": "nobody", "password": "whatever", "_csrf": csrf},
            follow_redirects=False,
        )
        assert unknown.status_code == 401
        assert "用户名或密码错误" in unknown.text

        ok = await c.post(
            "/login",
            data={
                "name": DEFAULT_USER,
                "password": DEFAULT_PASSWORD,
                "_csrf": csrf,
                "next": "/tasks",
            },
            follow_redirects=False,
        )
        assert ok.status_code == 303
        assert ok.headers["location"] == "/tasks"
        set_cookie = ok.headers.get("set-cookie", "").lower()
        assert "httponly" in set_cookie
        assert "samesite=lax" in set_cookie
        assert "tc_session=" in set_cookie
        assert "secure" not in set_cookie  # loopback HTTP keeps non-Secure cookie

        tasks = await c.get("/tasks")
        assert tasks.status_code == 200
        assert DEFAULT_USER in tasks.text
        assert "退出登录" in tasks.text
        meta_csrf = c.cookies.get("tc_csrf", "")
        assert f'<meta name="csrf-token" content="{meta_csrf}">' in tasks.text

        # Logout requires CSRF, then clears the session.
        no_csrf_logout = await c.post("/logout", follow_redirects=False)
        assert no_csrf_logout.status_code == 403
        logout = await c.post(
            "/logout",
            data={"_csrf": meta_csrf},
            follow_redirects=False,
        )
        assert logout.status_code == 303
        assert logout.headers["location"] == "/login"
        after = await c.get("/tasks", follow_redirects=False)
        assert after.status_code == 303
        assert after.headers["location"] == "/login?next=/tasks"


async def test_open_redirect_next_is_sanitized(app) -> None:
    await ensure_admin(app)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as c:
        page = await c.get("/login?next=https://evil.example/steal")
        assert page.status_code == 200
        csrf = c.cookies.get("tc_csrf", "")
        ok = await c.post(
            "/login",
            data={
                "name": DEFAULT_USER,
                "password": DEFAULT_PASSWORD,
                "_csrf": csrf,
                "next": "https://evil.example/steal",
            },
            follow_redirects=False,
        )
        assert ok.status_code == 303
        assert ok.headers["location"] == "/"

    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as c2:
        protocol_relative = await c2.get("/login?next=//evil.example/x")
        assert protocol_relative.status_code == 200
        csrf = c2.cookies.get("tc_csrf", "")
        ok = await c2.post(
            "/login",
            data={
                "name": DEFAULT_USER,
                "password": DEFAULT_PASSWORD,
                "_csrf": csrf,
                "next": "//evil.example/x",
            },
            follow_redirects=False,
        )
        assert ok.status_code == 303
        assert ok.headers["location"] == "/"


async def test_login_page_hints_bootstrap_when_no_users(app) -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as bare:
        page = await bare.get("/login")
        assert page.status_code == 200
        assert "task-center user create" in page.text
        missing = await bare.get("/tasks", follow_redirects=False)
        assert missing.status_code == 303


async def test_csrf_required_for_session_api_writes_and_accepts_header(app) -> None:
    await ensure_admin(app)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as c:
        await login(c)
        csrf = c.headers["X-CSRF-Token"]
        del c.headers["X-CSRF-Token"]
        missing = await c.post("/api/v1/links", json={"url": "https://example.com/a"})
        assert missing.status_code == 403
        assert missing.json()["error"]["code"] == "csrf_invalid"
        wrong = await c.post(
            "/api/v1/links",
            json={"url": "https://example.com/a"},
            headers={"X-CSRF-Token": "wrong-token"},
        )
        assert wrong.status_code == 403
        assert wrong.json()["error"]["code"] == "csrf_invalid"
        good = await c.post(
            "/api/v1/links",
            json={"url": "https://example.com/a"},
            headers={"X-CSRF-Token": csrf},
        )
        assert good.status_code == 201, good.text
        patch_no_csrf = await c.patch("/api/v1/tasks/t_missing", json={})
        assert patch_no_csrf.status_code == 403
        assert patch_no_csrf.json()["error"]["code"] == "csrf_invalid"
        delete_no_csrf = await c.delete("/api/v1/tasks/t_missing/schedule")
        assert delete_no_csrf.status_code == 403
        assert delete_no_csrf.json()["error"]["code"] == "csrf_invalid"


async def test_csrf_required_for_page_forms_and_accepts_hidden_field(app) -> None:
    await ensure_admin(app)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as c:
        await login(c)
        csrf = c.headers["X-CSRF-Token"]
        del c.headers["X-CSRF-Token"]
        denylist = ["/planner/entries", "/uploads", "/tasks/missing/schedule", "/logout"]
        for path in denylist:
            response = await c.post(path, data={"content": "x"}, follow_redirects=False)
            assert response.status_code == 403, path
            assert "CSRF" in response.text
        planner_page = await c.get("/planner")
        assert planner_page.status_code == 200
        assert f'name="_csrf" value="{csrf}"' in planner_page.text
        created = await c.post(
            "/planner/entries",
            data={
                "_csrf": csrf,
                "entry_date": "2026-12-01",
                "tag_input": "工作",
                "start_time": "09:00",
                "end_time": "10:00",
                "content": "csrf ok",
            },
            follow_redirects=False,
        )
        assert created.status_code == 303, created.text
        # Multipart form with hidden _csrf also passes.
        uploaded = await c.post(
            "/uploads",
            data={"_csrf": csrf},
            files={"file": ("csrf.md", "# CSRF\n", "text/markdown")},
            follow_redirects=False,
        )
        assert uploaded.status_code == 303, uploaded.text
        # JSON body endpoint from the page (planner move) uses header.
        ids = await c.get("/planner?week=2026-W49")
        assert "csrf ok" in ids.text
        import re

        match = re.search(r'data-entry-id="(pe_[0-9a-f]+)"', ids.text)
        assert match is not None
        moved = await c.post(
            f"/planner/entries/{match.group(1)}/move",
            json={"entry_date": "2026-12-02"},
            headers={"X-CSRF-Token": csrf},
        )
        assert moved.status_code == 200, moved.text


async def test_expired_session_rejected(app) -> None:
    await ensure_admin(app)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as c:
        await login(c)
        database = app.state.tc.database
        async with database.write_lock, database.session() as session:
            from sqlalchemy import update

            from task_center.storage.models import Session

            await session.execute(
                update(Session).values(expires_at=iso(utcnow() - timedelta(seconds=1)))
            )
            await session.commit()
        page = await c.get("/tasks", follow_redirects=False)
        assert page.status_code == 303
        assert page.headers["location"] == "/login?next=/tasks"
        api = await c.get("/api/v1/tasks")
        assert api.status_code == 401


async def test_api_token_bearer_auth_and_csrf_exemption(app) -> None:
    await ensure_admin(app)
    database = app.state.tc.database
    admin = await auth.get_user_by_name(database, DEFAULT_USER)
    assert admin is not None
    agent = await auth.create_user(
        database,
        name="agent-1",
        user_type="agent",
        created_by=admin.id,
    )
    record, plaintext = await auth.create_api_token(database, user=agent["name"], name="automation")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as c:
        headers = {"Authorization": f"Bearer {plaintext}"}
        # GET without CSRF works with a bearer token.
        scripts = await c.get("/api/v1/scripts", headers=headers)
        assert scripts.status_code == 200, scripts.text
        # POST works without a CSRF token because it is not cookie-authenticated.
        created = await c.post(
            "/api/v1/links",
            json={"url": "https://example.com/agent", "title": "agent", "source": "test"},
            headers=headers,
        )
        assert created.status_code == 201, created.text
        # Invalid and revoked tokens are rejected with 401.
        invalid = await c.get("/api/v1/scripts", headers={"Authorization": "Bearer tc_invalid"})
        assert invalid.status_code == 401
        invalid_scheme = await c.get("/api/v1/scripts", headers={"Authorization": "Basic abc"})
        assert invalid_scheme.status_code == 401
        await auth.revoke_api_token(database, record["id"])
        revoked = await c.get("/api/v1/scripts", headers=headers)
        assert revoked.status_code == 401
        listed = await auth.list_api_tokens(database, agent["id"])
        assert listed[0]["revoked_at"] is not None
        assert listed[0]["last_used_at"] is not None


async def test_expired_api_token_rejected(config) -> None:
    application = create_app(replace(config))
    async with application.router.lifespan_context(application):
        database = application.state.tc.database
        admin = await auth.create_user(
            database, name="admin", password=DEFAULT_PASSWORD, admin=True
        )
        _record, plaintext = await auth.create_api_token(
            database,
            user=admin["id"],
            name="expired",
            expires_at=iso(utcnow() - timedelta(seconds=10)),
        )
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as c:
            response = await c.get(
                "/api/v1/scripts", headers={"Authorization": f"Bearer {plaintext}"}
            )
            assert response.status_code == 401


async def test_agent_cannot_login_with_password(app) -> None:
    await ensure_admin(app)
    database = app.state.tc.database
    admin = await auth.get_user_by_name(database, DEFAULT_USER)
    assert admin is not None
    await auth.create_user(
        database,
        name="agent-2",
        user_type="agent",
        created_by=admin.id,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as c:
        page = await c.get("/login")
        assert page.status_code == 200
        csrf = c.cookies.get("tc_csrf", "")
        response = await c.post(
            "/login",
            data={"name": "agent-2", "password": "anything", "_csrf": csrf},
            follow_redirects=False,
        )
        assert response.status_code == 401
