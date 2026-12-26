"""Issue #36: settings "基本信息" profile fields (GitHub username / Git emails)."""

from __future__ import annotations

import httpx

from auth_helpers import authed_client, ensure_admin, login
from task_center.api.app import create_app
from task_center.services import auth

BASE_URL = "http://127.0.0.1:8765"


def _make_client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL)


async def test_accounts_page_renders_basic_info_section(app) -> None:
    async with authed_client(app) as client:
        database = app.state.tc.database
        alice = await auth.create_user(database, name="alice", password="pw-alice")
        await auth.update_user_profile(
            database,
            alice["id"],
            github_username="octocat",
            git_emails="octocat@example.com\nother@example.com",
        )
        page = await client.get("/settings/accounts")
        assert page.status_code == 200
        html = page.text
        assert 'id="basic-info"' in html
        assert "基本信息" in html
        assert f'action="/settings/accounts/{alice["id"]}/profile"' in html
        assert 'name="github_username"' in html
        assert 'name="git_emails"' in html
        assert 'value="octocat"' in html
        assert "octocat@example.com" in html
        assert "other@example.com" in html
        assert 'readonly aria-readonly="true"' in html
        assert html.count('name="_csrf"') >= 4


async def test_profile_update_save_validation_and_isolation(app) -> None:
    async with authed_client(app) as client:
        database = app.state.tc.database
        alice = await auth.create_user(database, name="alice", password="pw-alice")
        bob = await auth.create_user(database, name="bob", password="pw-bob")

        saved = await client.post(
            f"/settings/accounts/{alice['id']}/profile",
            data={
                "github_username": "@OctoCat",
                "git_emails": "Alice@Example.com, alice@users.noreply.github.com\n"
                "ALICE@example.com",
            },
            follow_redirects=False,
        )
        assert saved.status_code == 303
        assert "notice=" in saved.headers["location"]
        page = await client.get(saved.headers["location"])
        assert "已保存 alice 的基本信息" in page.text
        profile = await auth.get_user_profile(database, alice["id"])
        assert profile is not None
        assert profile["github_username"] == "OctoCat"
        assert profile["git_emails"] == [
            "alice@example.com",
            "alice@users.noreply.github.com",
        ]
        # Other accounts are untouched (owner-level isolation).
        bob_profile = await auth.get_user_profile(database, bob["id"])
        assert bob_profile is not None
        assert bob_profile["github_username"] == ""
        assert bob_profile["git_emails"] == []

        # Invalid GitHub username -> error, previous values preserved.
        for bad_username in ("-bad", "bad-", "bad--name", "bad name", "a" * 40, "bad!"):
            bad = await client.post(
                f"/settings/accounts/{alice['id']}/profile",
                data={"github_username": bad_username, "git_emails": "alice@example.com"},
                follow_redirects=False,
            )
            assert bad.status_code == 303
            assert "error=" in bad.headers["location"]
            error_page = await client.get(bad.headers["location"])
            assert "GitHub 用户名格式无效" in error_page.text
        profile_after = await auth.get_user_profile(database, alice["id"])
        assert profile_after is not None
        assert profile_after["github_username"] == "OctoCat"
        assert profile_after["git_emails"] == [
            "alice@example.com",
            "alice@users.noreply.github.com",
        ]

        # Invalid emails -> error, previous values preserved.
        for bad_email in ("not-an-email", "a@b", "a..b@example.com", "a@example.com\nbad"):
            bad = await client.post(
                f"/settings/accounts/{alice['id']}/profile",
                data={"github_username": "octocat", "git_emails": bad_email},
                follow_redirects=False,
            )
            assert bad.status_code == 303
            assert "error=" in bad.headers["location"]
            error_page = await client.get(bad.headers["location"])
            assert "Git 提交邮箱" in error_page.text
        profile_after = await auth.get_user_profile(database, alice["id"])
        assert profile_after is not None
        assert profile_after["github_username"] == "OctoCat"

        # Clearing both fields is allowed.
        cleared = await client.post(
            f"/settings/accounts/{bob['id']}/profile",
            data={"github_username": "", "git_emails": ""},
            follow_redirects=False,
        )
        assert cleared.status_code == 303
        assert "notice=" in cleared.headers["location"]

        # Unknown account -> 404.
        missing = await client.post(
            "/settings/accounts/u_missing/profile",
            data={"github_username": "octocat", "git_emails": ""},
            follow_redirects=False,
        )
        assert missing.status_code == 404


async def test_profile_update_admin_only_csrf_and_login(config) -> None:
    application = create_app(config)
    try:
        async with application.router.lifespan_context(application):
            await ensure_admin(application)
            database = application.state.tc.database
            member = await auth.create_user(database, name="member1", password="pw-member1")
            assert member is not None

            anon = _make_client(application)
            try:
                get_resp = await anon.get("/settings/accounts", follow_redirects=False)
                assert get_resp.status_code in {302, 303}
                assert get_resp.headers["location"].startswith("/login?next=")
                post_resp = await anon.post(
                    f"/settings/accounts/{member['id']}/profile",
                    data={"github_username": "octocat", "git_emails": "a@example.com"},
                    follow_redirects=False,
                )
                assert post_resp.status_code in {303, 401}
            finally:
                await anon.aclose()

            admin = _make_client(application)
            await login(admin)
            try:
                saved_csrf = admin.headers.pop("X-CSRF-Token")
                missing_csrf = await admin.post(
                    f"/settings/accounts/{member['id']}/profile",
                    data={"github_username": "octocat", "git_emails": "a@example.com"},
                )
                assert missing_csrf.status_code == 403
                admin.headers["X-CSRF-Token"] = saved_csrf
            finally:
                await admin.aclose()

            member_client = _make_client(application)
            try:
                await login(member_client, name="member1", password="pw-member1")
                assert (await member_client.get("/settings/accounts")).status_code == 403
                forbidden = await member_client.post(
                    f"/settings/accounts/{member['id']}/profile",
                    data={"github_username": "octocat", "git_emails": "a@example.com"},
                    follow_redirects=False,
                )
                assert forbidden.status_code == 403
                profile = await auth.get_user_profile(database, member["id"])
                assert profile is not None
                assert profile["github_username"] == ""
            finally:
                await member_client.aclose()
    finally:
        pass
