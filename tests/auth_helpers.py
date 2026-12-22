"""Shared authentication helpers for API/page tests."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx

from task_center.services import auth

DEFAULT_USER = "admin"
DEFAULT_PASSWORD = "admin-passw0rd"
CSRF_META = re.compile(r'<meta name="csrf-token" content="([^"]*)"')


async def ensure_admin(app, *, name: str = DEFAULT_USER, password: str = DEFAULT_PASSWORD) -> dict:
    database = app.state.tc.database
    if await auth.has_any_user(database):
        existing = await auth.get_user_by_name(database, name)
        if existing is not None:
            return auth.user_dict(existing)
    return await auth.create_user(database, name=name, password=password, admin=True)


async def login(
    client: httpx.AsyncClient,
    *,
    name: str = DEFAULT_USER,
    password: str = DEFAULT_PASSWORD,
    next_target: str | None = None,
) -> str:
    """Log a client in through the real /login form and return the CSRF token."""
    page = await client.get("/login")
    match = CSRF_META.search(page.text)
    csrf = match.group(1) if match else client.cookies.get("tc_csrf", "")
    assert csrf, "login page did not expose a CSRF token"
    data = {"name": name, "password": password, "_csrf": csrf}
    if next_target:
        data["next"] = next_target
    response = await client.post("/login", data=data, follow_redirects=False)
    assert response.status_code == 303, response.text
    client.headers["X-CSRF-Token"] = csrf
    return csrf


@asynccontextmanager
async def authed_client(
    application,
    *,
    base_url: str = "http://127.0.0.1:8765",
) -> AsyncIterator[httpx.AsyncClient]:
    """Open a test client against an app with an admin user logged in."""
    await ensure_admin(application)
    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url=base_url) as http_client:
        await login(http_client)
        yield http_client
