from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest
import pytest_asyncio

from auth_helpers import ensure_admin, login
from plugin_helpers import copy_bundled_plugin
from task_center.api.app import create_app
from task_center.config import Config, HealthConfig, VisualsConfig
from task_center.jobs import reset_job_handlers


@pytest.fixture(autouse=True)
def _reset_job_handler_registry():
    # Every test starts with the kernel default handlers (plugins registered
    # by an app fixture are revoked on lifespan shutdown).
    reset_job_handlers()
    yield


@pytest.fixture
def config(tmp_path: Path) -> Config:
    root = tmp_path.resolve()
    # Default test config mirrors default startup: all first-party default
    # plugins are enabled (and discovered from <project_root>/plugins).
    for plugin_id in (
        "automation",
        "review",
        "capture",
        "assistant",
        "health-review",
        "garmin",
        "visuals",
        "tech-radar",
    ):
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
    )


@pytest_asyncio.fixture
async def app(config: Config):
    application = create_app(config)
    async with application.router.lifespan_context(application):
        yield application


@pytest_asyncio.fixture
async def client(app):
    await ensure_admin(app)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://127.0.0.1:8765"
    ) as http_client:
        await login(http_client)
        yield http_client


async def wait_for_run(
    client: httpx.AsyncClient,
    run_id: str,
    *,
    timeout: float = 10.0,
) -> dict:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        response = await client.get(f"/api/v1/runs/{run_id}")
        assert response.status_code == 200
        data = response.json()
        if data["status"] in {"success", "failed", "timed_out", "cancelled", "interrupted"}:
            return data
        await asyncio.sleep(0.1)
    raise AssertionError(f"run {run_id} did not finish in {timeout}s")
