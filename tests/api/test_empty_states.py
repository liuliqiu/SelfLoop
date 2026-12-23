"""Unified empty states and next-step guidance (issue #17)."""

from __future__ import annotations

from pathlib import Path

from auth_helpers import authed_client
from plugin_helpers import DEFAULT_PLUGINS, copy_bundled_plugin
from task_center.api.app import create_app
from task_center.config import (
    Config,
    HealthConfig,
    PluginsConfig,
    VisualsConfig,
)

BASE_URL = "http://127.0.0.1:8765"


def _empty_config(root: Path) -> Config:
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
        artifact_roots=(root / "var" / "radar",),
        artifact_upload_dir=root / "var" / "uploads",
        visuals=VisualsConfig(
            imagekit_path=root / "missing-imagekit",
            output_dir=root / "output" / "visuals",
        ),
        health=HealthConfig(data_dir=root / "var" / "health"),
        plugins=PluginsConfig(),
    )


async def test_empty_states_have_title_message_and_actions_with_all_plugins(
    config: Config,
) -> None:
    application = create_app(config)
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as client,
    ):
        checks: dict[str, tuple[str, ...]] = {
            "/runs": (
                "还没有运行记录",
                "empty-state",
                'href="/scripts/import"',
                'href="/tasks"',
            ),
            "/links": ("还没有链接数据", "empty-state", 'href="/results"'),
            "/agents": (
                "还没有智能体",
                "empty-state",
                'href="#create-agent"',
                'href="/requests"',
            ),
            "/requests": (
                "还没有可请求的智能体",
                "empty-state",
                'href="/agents#create-agent"',
                "还没有发出请求",
            ),
            "/deliveries": (
                "还没有收到副本",
                "empty-state",
                'href="/requests"',
            ),
            "/uploads": ("还没有上传的文件", "empty-state", 'href="#upload-form"'),
            "/artifacts": ("这个目录还没有可查看的文件", "empty-state", 'href="/uploads"'),
            "/visuals": ("还没有缓存的渲染文件", "empty-state", 'href="/visuals?sample=1"'),
            "/capture": ("收件箱为空", "empty-state", 'href="#cap-title"'),
            "/visuals/weekly": ("还没有可用的周数据", "empty-state"),
            "/periods": ("快速捕获", "periods"),
        }
        for path, needles in checks.items():
            page = await client.get(path)
            assert page.status_code == 200, path
            assert "UndefinedError" not in page.text
            for needle in needles:
                assert needle in page.text, (path, needle)

        # Runs filter with no matches gives a distinct actionable empty state.
        filtered = await client.get("/runs", params={"status": "failed"})
        assert filtered.status_code == 200
        assert "没有符合条件的运行" in filtered.text
        assert 'href="/runs"' in filtered.text

        # Missing imagekit error suggests switching to svg or configuring it.
        imagekit = await client.post(
            "/visuals/render",
            data={
                "document": '{"title": "x"}',
                "engine": "imagekit",
            },
        )
        assert imagekit.status_code == 422
        assert "imagekit 目录不存在" in imagekit.text
        assert "svg" in imagekit.text
        assert 'href="/settings/config"' in imagekit.text

        # Weekly visuals failure keeps the data table and points at config.
        assert "imagekit" in (await client.get("/visuals/weekly")).text
        assert 'href="/settings/config"' in (await client.get("/visuals/weekly")).text

        # AI not configured: page hints link admins to /settings/models.
        home = await client.get("/")
        assert home.status_code == 200
        # config profile is unconfigured (empty model) -> hint shown.
        assert "data-ai-config-hint" in home.text
        assert 'href="/settings/models"' in home.text
        periods_home = await client.get("/periods")
        assert "data-ai-config-hint" in periods_home.text
        audit = await client.get("/ai/audit")
        assert audit.status_code == 200
        assert "data-ai-config-hint" in audit.text
        assert 'href="/settings/models"' in audit.text


async def test_empty_home_links_to_welcome_and_settings(tmp_path: Path) -> None:
    config = _empty_config(tmp_path)
    application = create_app(config)
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as client,
    ):
        home = await client.get("/")
        assert home.status_code == 200
        assert "核心服务运行中" in home.text
        assert 'href="/welcome"' in home.text
        assert 'href="/settings/plugins"' in home.text
        assert "data-onboarding-banner" in home.text

        # Flow: home -> welcome -> enable automation -> home becomes dashboard.
        welcome = await client.get("/welcome")
        assert welcome.status_code == 200
        posted = await client.post(
            "/welcome", data={"plugins": ["automation"]}, follow_redirects=False
        )
        assert posted.status_code == 303
        home_after = await client.get("/")
        assert home_after.status_code == 200
        assert "最近运行" in home_after.text
        assert 'href="/scripts/import"' in home_after.text
        assert "data-onboarding-banner" not in home_after.text
        tasks = await client.get("/tasks")
        assert tasks.status_code == 200
        assert "还没有任务" in tasks.text
        assert 'href="/tasks/new"' in tasks.text
        scripts = await client.get("/scripts")
        assert scripts.status_code == 200
        assert "还没有脚本" in scripts.text
        assert "导入脚本" in scripts.text


async def test_empty_states_without_plugins_still_usable(tmp_path: Path) -> None:
    config = _empty_config(tmp_path)
    application = create_app(config)
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as client,
    ):
        # Core pages still render empty states cleanly with zero plugins.
        for path, needle in (
            ("/agents", "还没有智能体"),
            ("/requests", "还没有发出请求"),
            ("/deliveries", "还没有收到副本"),
            ("/uploads", "还没有上传的文件"),
            ("/artifacts", "这个目录还没有可查看的文件"),
        ):
            page = await client.get(path)
            assert page.status_code == 200, path
            assert needle in page.text, (path, needle)
            assert "empty-state" in page.text or "empty" in page.text
            assert "UndefinedError" not in page.text
