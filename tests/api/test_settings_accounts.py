"""Settings center "账号" tab tests (issue #3 chunk 2)."""

from __future__ import annotations

import re

import httpx
from sqlalchemy import select

from auth_helpers import authed_client, ensure_admin, login
from task_center.api.app import create_app
from task_center.services import auth
from task_center.storage.models import ApiToken

BASE_URL = "http://127.0.0.1:8765"


def _make_client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL)


async def _login_client(app, name: str, password: str) -> httpx.AsyncClient:
    client = _make_client(app)
    await login(client, name=name, password=password)
    return client


def _token_from_html(html: str) -> str:
    match = re.search(r"data-token-plaintext>([^<]+)<", html)
    assert match is not None, "new token plaintext not rendered"
    return match.group(1).strip()


async def test_accounts_page_admin_lists_users_and_tabs(app) -> None:
    async with authed_client(app) as client:
        database = app.state.tc.database
        await auth.create_user(database, name="alice", password="pw-alice")
        created = await auth.create_user(
            database, name="ai-helper", user_type="agent", created_by="admin"
        )
        _token, plaintext = await auth.create_api_token(
            database, user=str(created["id"]), name="default"
        )

        page = await client.get("/settings/accounts")
        assert page.status_code == 200
        html = page.text
        # Tabs: accounts active, plugin tabs + contributed period tab remain.
        assert 'class="tab active" href="/settings/accounts"' in html
        assert 'data-settings-tab="账号"' in html
        assert 'href="/settings/plugins"' in html
        assert 'data-settings-tab="插件"' in html
        assert 'href="/settings/periods"' in html
        assert 'data-settings-tab="周期"' in html
        assert 'class="tab active" href="/settings"' not in html
        # Existing accounts (human + agent) and their details.
        assert "admin" in html
        assert "alice" in html
        assert "ai-helper" in html
        assert 'data-account-type="human"' in html
        assert 'data-account-type="agent"' in html
        assert "人类" in html
        assert "智能体" in html
        assert "default" in html
        # Forms present.
        assert 'action="/settings/accounts"' in html
        assert 'action="/settings/accounts/agents"' in html
        assert 'type="password"' in html
        # Plaintext token is never rendered on a normal GET.
        assert plaintext not in html
        assert "data-token-plaintext" not in html

        # Also check that /settings shows the 账号 tab but not active.
        settings_page = await client.get("/settings")
        assert settings_page.status_code == 200
        assert 'href="/settings/accounts"' in settings_page.text
        assert 'data-settings-tab="账号"' in settings_page.text
        assert 'class="tab active" href="/settings/accounts"' not in settings_page.text


async def test_create_human_account_success_and_validation(app) -> None:
    async with authed_client(app) as client:
        database = app.state.tc.database

        # Create member.
        res = await client.post(
            "/settings/accounts",
            data={"name": "bob", "password": "pw-bob", "role": "member"},
            follow_redirects=False,
        )
        assert res.status_code == 303
        assert res.headers["location"].startswith("/settings/accounts?notice=")
        page = await client.get(res.headers["location"])
        assert "已创建人类账号 bob" in page.text
        bob = await auth.get_user_by_name(database, "bob")
        assert bob is not None and bob.role == "member" and bob.type == "human"
        # New human account can log in with the chosen password.
        bob_client = await _login_client(app, "bob", "pw-bob")
        try:
            assert (await bob_client.get("/settings/accounts")).status_code == 403
        finally:
            await bob_client.aclose()

        # Create admin explicitly.
        res = await client.post(
            "/settings/accounts",
            data={"name": "carol", "password": "pw-carol", "role": "admin"},
            follow_redirects=False,
        )
        assert res.status_code == 303
        assert "notice=" in res.headers["location"]
        carol = await auth.get_user_by_name(database, "carol")
        assert carol is not None and carol.role == "admin"

        # Duplicate username -> error, no new row.
        before = len(await auth.list_users(database))
        dup = await client.post(
            "/settings/accounts",
            data={"name": "bob", "password": "pw", "role": "member"},
            follow_redirects=False,
        )
        assert dup.status_code == 303
        assert "error=" in dup.headers["location"]
        dup_page = await client.get(dup.headers["location"])
        assert "alert error" in dup_page.text
        assert "用户名已存在" in dup_page.text
        assert len(await auth.list_users(database)) == before

        # Empty password -> error, not created.
        empty_pw = await client.post(
            "/settings/accounts",
            data={"name": "nopass", "password": "", "role": "member"},
            follow_redirects=False,
        )
        assert empty_pw.status_code == 303
        assert "error=" in empty_pw.headers["location"]
        assert await auth.get_user_by_name(database, "nopass") is None

        # Empty name -> error.
        empty_name = await client.post(
            "/settings/accounts",
            data={"name": "  ", "password": "pw", "role": "member"},
            follow_redirects=False,
        )
        assert empty_name.status_code == 303
        assert "error=" in empty_name.headers["location"]
        assert len(await auth.list_users(database)) == before

        # Invalid role -> error, not created.
        bad_role = await client.post(
            "/settings/accounts",
            data={"name": "evil", "password": "pw", "role": "superuser"},
            follow_redirects=False,
        )
        assert bad_role.status_code == 303
        assert "error=" in bad_role.headers["location"]
        bad_page = await client.get(bad_role.headers["location"])
        assert "角色无效" in bad_page.text
        assert await auth.get_user_by_name(database, "evil") is None
        assert len(await auth.list_users(database)) == before


async def test_create_agent_with_optional_token_and_single_show(app) -> None:
    async with authed_client(app) as client:
        database = app.state.tc.database
        admin = await auth.get_user_by_name(database, "admin")
        assert admin is not None

        # Agent with token: plaintext rendered once in POST response, stored hashed.
        res = await client.post(
            "/settings/accounts/agents",
            data={"name": "ai-token", "created_by": admin.id, "token_name": "default"},
            follow_redirects=False,
        )
        assert res.status_code == 200
        html = res.text
        plaintext = _token_from_html(html)
        assert plaintext.startswith("tc_")
        assert html.count(plaintext) == 1
        assert "仅显示一次" in html
        agent = await auth.get_user_by_name(database, "ai-token")
        assert agent is not None and agent.type == "agent" and agent.role == "agent"
        assert agent.created_by == admin.id
        # DB only stores the hash, never plaintext.
        async with database.session() as session:
            tokens = (
                (await session.execute(select(ApiToken).where(ApiToken.user_id == agent.id)))
                .scalars()
                .all()
            )
        assert len(tokens) == 1
        assert tokens[0].name == "default"
        assert tokens[0].token_hash != plaintext
        assert len(tokens[0].token_hash) == 64
        assert plaintext not in tokens[0].token_hash
        assert plaintext not in str(tokens[0].token_hash)

        # Subsequent GET no longer shows the plaintext.
        page = await client.get("/settings/accounts")
        assert page.status_code == 200
        assert plaintext not in page.text

        # New token works as Bearer for the agent's own API.
        anon = _make_client(app)
        try:
            headers = {"Authorization": f"Bearer {plaintext}"}
            me_agents = await anon.get("/api/v1/agents", headers=headers)
            assert me_agents.status_code == 200
            items = me_agents.json()["items"]
            assert [item["name"] for item in items] == ["ai-token"]
        finally:
            await anon.aclose()

        # Agent without token_name creates no token.
        res2 = await client.post(
            "/settings/accounts/agents",
            data={"name": "ai-notoken", "created_by": admin.id, "token_name": ""},
            follow_redirects=False,
        )
        assert res2.status_code == 303
        assert "notice=" in res2.headers["location"]
        agent2 = await auth.get_user_by_name(database, "ai-notoken")
        assert agent2 is not None and agent2.type == "agent"
        assert await auth.list_api_tokens(database, agent2.id) == []

        # Validation: missing creator, non-human creator, duplicate, empty name.
        before_users = len(await auth.list_users(database))
        before_tokens = len(await auth.list_api_tokens(database, agent.id))
        missing_creator = await client.post(
            "/settings/accounts/agents",
            data={"name": "ai-orphan", "created_by": "", "token_name": ""},
        )
        assert missing_creator.status_code == 200
        assert "alert error" in missing_creator.text
        assert await auth.get_user_by_name(database, "ai-orphan") is None

        non_human = await client.post(
            "/settings/accounts/agents",
            data={"name": "ai-nonhuman", "created_by": agent.id, "token_name": ""},
        )
        assert non_human.status_code == 200
        assert "创建者必须是人类账号" in non_human.text
        assert await auth.get_user_by_name(database, "ai-nonhuman") is None

        duplicate = await client.post(
            "/settings/accounts/agents",
            data={"name": "ai-token", "created_by": admin.id, "token_name": "x"},
        )
        assert duplicate.status_code == 200
        assert "用户名已存在" in duplicate.text
        assert len(await auth.list_api_tokens(database, agent.id)) == before_tokens

        empty_name = await client.post(
            "/settings/accounts/agents",
            data={"name": "", "created_by": admin.id, "token_name": ""},
        )
        assert empty_name.status_code == 200
        assert "alert error" in empty_name.text
        assert len(await auth.list_users(database)) == before_users


async def test_reset_password_invalidates_old_password_and_sessions(app) -> None:
    async with authed_client(app) as client:
        database = app.state.tc.database
        res = await client.post(
            "/settings/accounts",
            data={"name": "dave", "password": "old-pw", "role": "member"},
            follow_redirects=False,
        )
        assert res.status_code == 303
        dave = await auth.get_user_by_name(database, "dave")
        assert dave is not None

        dave_client = await _login_client(app, "dave", "old-pw")
        try:
            assert (await dave_client.get("/")).status_code == 200

            # Admin resets dave's password.
            reset = await client.post(
                f"/settings/accounts/{dave.id}/password",
                data={"new_password": "new-pw"},
                follow_redirects=False,
            )
            assert reset.status_code == 303
            assert "notice=" in reset.headers["location"]
            assert "已重置 dave 的密码" in (await client.get(reset.headers["location"])).text

            # Old session invalid.
            stale = await dave_client.get("/", follow_redirects=False)
            assert stale.status_code == 303
            assert stale.headers["location"].startswith("/login?next=")
        finally:
            await dave_client.aclose()

        # Old password rejected, new password works.
        old_client = _make_client(app)
        try:
            page = await old_client.get("/login")
            csrf = old_client.cookies.get("tc_csrf", "")
            assert csrf and page.status_code == 200
            bad = await old_client.post(
                "/login",
                data={"name": "dave", "password": "old-pw", "_csrf": csrf},
                follow_redirects=False,
            )
            assert bad.status_code == 401
        finally:
            await old_client.aclose()
        new_client = await _login_client(app, "dave", "new-pw")
        try:
            assert (await new_client.get("/")).status_code == 200
        finally:
            await new_client.aclose()

        # Empty new password -> error, old stays.
        empty = await client.post(
            f"/settings/accounts/{dave.id}/password",
            data={"new_password": ""},
            follow_redirects=False,
        )
        assert empty.status_code == 303
        assert "error=" in empty.headers["location"]

        # Agent password reset is refused.
        admin_row = await auth.get_user_by_name(database, "admin")
        assert admin_row is not None
        agent_res = await client.post(
            "/settings/accounts/agents",
            data={"name": "ai-pw", "created_by": admin_row.id},
            follow_redirects=False,
        )
        assert agent_res.status_code == 303
        agent = await auth.get_user_by_name(database, "ai-pw")
        assert agent is not None
        refuse = await client.post(
            f"/settings/accounts/{agent.id}/password",
            data={"new_password": "whatever"},
            follow_redirects=False,
        )
        assert refuse.status_code == 303
        assert "error=" in refuse.headers["location"]
        refuse_page = await client.get(refuse.headers["location"])
        assert "只有人类账号可以设置密码" in refuse_page.text

        # Unknown user -> 404, not 500.
        missing = await client.post(
            "/settings/accounts/u_doesnotexist/password",
            data={"new_password": "x"},
            follow_redirects=False,
        )
        assert missing.status_code == 404


async def test_reset_own_password_redirects_to_login(app) -> None:
    async with authed_client(app) as client:
        database = app.state.tc.database
        admin = await auth.get_user_by_name(database, "admin")
        assert admin is not None
        reset = await client.post(
            f"/settings/accounts/{admin.id}/password",
            data={"new_password": "brand-new-admin-pw"},
            follow_redirects=False,
        )
        assert reset.status_code == 303
        assert reset.headers["location"] == "/login?next=/settings/accounts"
        # Current session cleared: old cookie no longer accesses settings.
        after = await client.get("/settings/accounts", follow_redirects=False)
        assert after.status_code == 303
        assert after.headers["location"].startswith("/login?next=")
    # Fresh login with new password works.
    relog = await _login_client(app, "admin", "brand-new-admin-pw")
    try:
        assert (await relog.get("/settings/accounts")).status_code == 200
    finally:
        await relog.aclose()


async def test_create_and_revoke_token_via_settings(app) -> None:
    async with authed_client(app) as client:
        database = app.state.tc.database
        await auth.create_user(database, name="erin", password="pw-erin")
        erin = await auth.get_user_by_name(database, "erin")
        assert erin is not None

        created = await client.post(
            f"/settings/accounts/{erin.id}/tokens",
            data={"name": "laptop"},
            follow_redirects=False,
        )
        assert created.status_code == 200
        html = created.text
        plaintext = _token_from_html(html)
        assert html.count(plaintext) == 1
        tokens = await auth.list_api_tokens(database, erin.id)
        assert len(tokens) == 1
        token = tokens[0]
        assert token["name"] == "laptop"
        assert token["active"] is True

        # Subsequent GET does not show plaintext; row + revoke button visible.
        page = await client.get("/settings/accounts")
        assert plaintext not in page.text
        assert f'data-token-id="{token["id"]}"' in page.text
        assert f'action="/settings/accounts/tokens/{token["id"]}/revoke"' in page.text
        assert plaintext not in str(tokens)

        # Plaintext works as Bearer on /api/v1/*.
        anon = _make_client(app)
        try:
            headers = {"Authorization": f"Bearer {plaintext}"}
            assert (await anon.get("/api/v1/agents", headers=headers)).status_code == 200
        finally:
            await anon.aclose()

        # Empty token name -> error, no token created.
        bad = await client.post(
            f"/settings/accounts/{erin.id}/tokens",
            data={"name": "  "},
            follow_redirects=False,
        )
        assert bad.status_code == 200
        assert "alert error" in bad.text
        assert len(await auth.list_api_tokens(database, erin.id)) == 1

        # Revoke -> redirect with notice; Bearer rejected afterwards.
        revoked = await client.post(
            f"/settings/accounts/tokens/{token['id']}/revoke", follow_redirects=False
        )
        assert revoked.status_code == 303
        assert "notice=" in revoked.headers["location"]
        after_page = await client.get(revoked.headers["location"])
        assert "已撤销 token laptop" in after_page.text
        assert 'data-token-status="revoked"' in after_page.text
        assert f'action="/settings/accounts/tokens/{token["id"]}/revoke"' not in after_page.text
        assert "已撤销" in after_page.text
        anon2 = _make_client(app)
        try:
            headers = {"Authorization": f"Bearer {plaintext}"}
            resp = await anon2.get("/api/v1/agents", headers=headers)
            assert resp.status_code in {401, 403}
        finally:
            await anon2.aclose()

        # Revoking an already revoked token is idempotent (still 303).
        again = await client.post(
            f"/settings/accounts/tokens/{token['id']}/revoke", follow_redirects=False
        )
        assert again.status_code == 303

        # Unknown token / unknown user -> 404, not 500.
        missing_token = await client.post(
            "/settings/accounts/tokens/tok_missing/revoke", follow_redirects=False
        )
        assert missing_token.status_code == 404
        missing_user = await client.post(
            "/settings/accounts/u_missing/tokens",
            data={"name": "x"},
            follow_redirects=False,
        )
        assert missing_user.status_code == 404


async def test_accounts_dialogs_and_no_inline_scripts(app) -> None:
    async with authed_client(app) as client:
        database = app.state.tc.database
        alice = await auth.create_user(database, name="alice", password="pw-alice")
        page = await client.get("/settings/accounts")
        assert page.status_code == 200
        html = page.text

        # Default page is the account list; creation forms live in dialogs.
        assert '<section class="panel" id="accounts">' in html
        assert "账号列表" in html
        assert 'data-account-id="' in html
        assert html.index('id="accounts"') < html.index('id="create-human-dialog"')

        # Top-level action buttons open dialogs via aria attributes.
        assert 'data-dialog-open="create-human-dialog"' in html
        assert 'aria-haspopup="dialog"' in html
        assert 'aria-controls="create-human-dialog"' in html
        assert 'data-dialog-open="create-agent-dialog"' in html
        assert 'aria-controls="create-agent-dialog"' in html

        # Three dialog kinds exist as native <dialog> with forms + CSRF.
        for dialog_id in (
            "create-human-dialog",
            "create-agent-dialog",
            f"reset-password-dialog-{alice['id']}",
        ):
            assert f'<dialog id="{dialog_id}"' in html
            assert "</dialog>" in html
        assert 'action="/settings/accounts"' in html
        assert 'action="/settings/accounts/agents"' in html
        assert f'action="/settings/accounts/{alice["id"]}/password"' in html
        # Inline row password form is gone; button opens the reset dialog.
        assert f'data-dialog-open="reset-password-dialog-{alice["id"]}"' in html
        assert 'class="filter-bar password-form"' not in html

        # Every form in dialogs carries CSRF hidden input.
        assert html.count('name="_csrf"') >= 5

        # Static JS is referenced and no inline scripts/handlers are used.
        assert '<script src="/static/accounts.js" defer></script>' in html
        assert "<script>" not in html
        assert "onclick=" not in html
        assert "onchange=" not in html
        assert "onsubmit=" not in html

        # Static file is actually served.
        js = await client.get("/static/accounts.js")
        assert js.status_code == 200
        assert "data-close-dialog" in js.text


async def test_accounts_dialog_error_reopens_target_dialog(app) -> None:
    async with authed_client(app) as client:
        database = app.state.tc.database
        alice = await auth.create_user(database, name="alice", password="pw-alice")
        admin = await auth.get_user_by_name(database, "admin")
        assert admin is not None

        dup = await client.post(
            "/settings/accounts",
            data={"name": "alice", "password": "pw", "role": "member"},
            follow_redirects=False,
        )
        assert dup.status_code == 303
        assert "dialog=create-human" in dup.headers["location"]
        dup_page = await client.get(dup.headers["location"])
        assert 'id="create-human-dialog"' in dup_page.text
        assert 'data-open-on-load="true"' in dup_page.text
        assert "用户名已存在" in dup_page.text

        agent_err = await client.post(
            "/settings/accounts/agents",
            data={"name": "", "created_by": alice["id"], "token_name": ""},
        )
        assert agent_err.status_code == 200
        assert 'id="create-agent-dialog"' in agent_err.text
        assert 'data-open-on-load="true"' in agent_err.text

        pw_err = await client.post(
            f"/settings/accounts/{alice['id']}/password",
            data={"new_password": ""},
            follow_redirects=False,
        )
        assert pw_err.status_code == 303
        assert "dialog=reset-password" in pw_err.headers["location"]
        assert f"reset={alice['id']}" in pw_err.headers["location"]
        pw_page = await client.get(pw_err.headers["location"])
        assert f'data-dialog-open="reset-password-dialog-{alice["id"]}"' in pw_page.text
        assert 'data-open-on-load="true"' in pw_page.text


async def test_accounts_access_control_and_csrf(config) -> None:
    application = create_app(config)
    try:
        async with application.router.lifespan_context(application):
            await ensure_admin(application)
            database = application.state.tc.database
            await auth.create_user(database, name="member2", password="pw-member2")
            member = await auth.get_user_by_name(database, "member2")
            assert member is not None
            agent_row = await auth.create_user(
                database, name="agent2", user_type="agent", created_by="admin"
            )

            anon = _make_client(application)
            try:
                for path in ("/settings/accounts", "/settings/accounts/agents"):
                    response = await anon.get(path, follow_redirects=False)
                    assert response.status_code in {302, 303}
                    assert response.headers["location"].startswith("/login?next=")
                post = await anon.post(
                    "/settings/accounts",
                    data={"name": "x", "password": "y", "role": "member"},
                    follow_redirects=False,
                )
                assert post.status_code in {303, 401}
            finally:
                await anon.aclose()

            # CSRF missing on admin session -> 403.
            admin = _make_client(application)
            await login(admin)
            try:
                saved_csrf = admin.headers.pop("X-CSRF-Token")
                for path, payload in (
                    ("/settings/accounts", {"name": "x", "password": "y", "role": "member"}),
                    ("/settings/accounts/agents", {"name": "x", "created_by": "admin"}),
                    (f"/settings/accounts/{member.id}/tokens", {"name": "t"}),
                    (
                        f"/settings/accounts/{member.id}/password",
                        {"new_password": "np"},
                    ),
                    ("/settings/accounts/tokens/tok_x/revoke", {}),
                ):
                    missing = await admin.post(path, data=payload)
                    assert missing.status_code == 403, path
                admin.headers["X-CSRF-Token"] = saved_csrf
            finally:
                await admin.aclose()

            # Member is forbidden for GET and POST.
            member_client = _make_client(application)
            try:
                await login(member_client, name="member2", password="pw-member2")
                assert (await member_client.get("/settings/accounts")).status_code == 403
                assert (
                    await member_client.post(
                        "/settings/accounts",
                        data={"name": "nope", "password": "pw", "role": "member"},
                        follow_redirects=False,
                    )
                ).status_code == 403
                assert (
                    await member_client.post(
                        "/settings/accounts/agents",
                        data={"name": "nope-agent", "created_by": "admin"},
                        follow_redirects=False,
                    )
                ).status_code == 403
                assert (
                    await member_client.post(
                        f"/settings/accounts/{member.id}/tokens",
                        data={"name": "t"},
                        follow_redirects=False,
                    )
                ).status_code == 403
                assert (
                    await member_client.post(
                        f"/settings/accounts/{member.id}/password",
                        data={"new_password": "np"},
                        follow_redirects=False,
                    )
                ).status_code == 403
                assert (
                    await member_client.post(
                        "/settings/accounts/tokens/tok_x/revoke", follow_redirects=False
                    )
                ).status_code == 403
            finally:
                await member_client.aclose()
            # Agent bearer token cannot access accounts settings (403).
            _rec, agent_plain = await auth.create_api_token(
                database, user=str(agent_row["id"]), name="bearer"
            )
            agent_client = _make_client(application)
            try:
                headers = {"Authorization": f"Bearer {agent_plain}"}
                assert (
                    await agent_client.get("/settings/accounts", headers=headers)
                ).status_code == 403
                assert (
                    await agent_client.post(
                        "/settings/accounts",
                        headers=headers,
                        data={"name": "nope", "password": "pw", "role": "member"},
                    )
                ).status_code == 403
            finally:
                await agent_client.aclose()
    finally:
        pass
