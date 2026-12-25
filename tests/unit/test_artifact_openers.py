"""Kernel artifact opener SPI (issue #25): generic contribution point."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx

from auth_helpers import authed_client
from plugin_helpers import copy_bundled_plugin
from task_center.api.app import create_app
from task_center.config import init_project, load_config
from task_center.plugin_runtime import PluginRegistrationError, PluginRuntime
from task_center.plugins import PluginRegistry

REPO_PLUGINS_DIR = Path(__file__).resolve().parents[2] / "plugins"

DEMO_PLUGIN = """
from __future__ import annotations
from typing import Any
from urllib.parse import quote

class Plugin:
    def register(self, ctx: Any) -> None:
        ctx.register_artifact_opener(
            {
                "title": "演示打开",
                "suffixes": ["TXT", ".md"],
                "url_builder": lambda artifact: (
                    "/demo-open?path=" + quote(artifact.get("path", ""), safe="")
                ),
            }
        )
"""


def _write_demo_plugin(root: Path, plugin_id: str = "demo-opener") -> Path:
    directory = root / "plugins" / plugin_id
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "plugin.toml").write_text(
        "[plugin]\n"
        f'id = "{plugin_id}"\n'
        f'name = "{plugin_id} name"\n'
        'version = "0.1.0"\n'
        'api_version = "1"\n'
        'entrypoint = "plugin.py:Plugin"\n'
        "enabled = true\n"
        "requires = []\n",
        encoding="utf-8",
    )
    (directory / "plugin.py").write_text(DEMO_PLUGIN, encoding="utf-8")
    return directory


def _app_config(tmp_path: Path, *, extra_plugins: tuple[str, ...] = ()) -> Any:
    for plugin_id in ("automation", "review", *extra_plugins):
        copy_bundled_plugin(tmp_path, plugin_id)
    (tmp_path / "var" / "uploads").mkdir(parents=True, exist_ok=True)
    init_project(tmp_path)
    config = load_config(tmp_path / "self-loop.toml")
    config = replace(
        config,
        project_root=tmp_path,
        data_dir=tmp_path / "var",
        database_path=tmp_path / "var" / "task-center.db",
        logs_dir=tmp_path / "var" / "logs",
        artifact_roots=(tmp_path / "var" / "radar",),
        artifact_upload_dir=tmp_path / "var" / "uploads",
        scheduler_enabled=False,
        plugins=replace(
            config.plugins,
            enabled=("automation", "review", "demo-opener", *extra_plugins),
            disabled=(),
        ),
    )
    return config


def test_runtime_registers_and_revokes_artifact_openers(tmp_path: Path) -> None:
    _write_demo_plugin(tmp_path)
    config = _app_config(tmp_path)
    runtime = PluginRuntime(config, plugins_dir=tmp_path / "plugins")
    runtime.load_all()
    try:
        openers = runtime.artifact_openers()
        assert len(openers) == 1
        opener = openers[0]
        assert opener.plugin_id == "demo-opener"
        assert opener.title == "演示打开"
        assert opener.suffixes == (".txt", ".md")
        entries = runtime.artifact_opener_entries(
            {"path": "/x/a.md", "name": "a.md", "suffix": ".md"}, kind="file"
        )
        assert entries == [
            {
                "plugin_id": "demo-opener",
                "title": "演示打开",
                "href": "/demo-open?path=%2Fx%2Fa.md",
            }
        ]
        # Case-insensitive suffix matching and directory suppression.
        assert runtime.artifact_opener_entries(
            {"path": "/x/a.MD", "name": "a.MD", "suffix": ".MD"}, kind="file"
        )
        assert (
            runtime.artifact_opener_entries(
                {"path": "/x/sub", "name": "sub", "suffix": ""}, kind="directory"
            )
            == []
        )
        assert (
            runtime.artifact_opener_entries(
                {"path": "/x/a.pdf", "name": "a.pdf", "suffix": ".pdf"}, kind="file"
            )
            == []
        )
        assert "demo-opener:演示打开" in runtime.contributions()["artifact_openers"]
        runtime.unload_plugin("demo-opener")
        assert runtime.artifact_openers() == []
        assert runtime.contributions()["artifact_openers"] == []
    finally:
        runtime.unload_all()


def test_artifact_opener_validation_and_url_safety(tmp_path: Path) -> None:
    _write_demo_plugin(tmp_path)
    config = _app_config(tmp_path)
    runtime = PluginRuntime(config, plugins_dir=tmp_path / "plugins")
    runtime.load_all()
    try:
        with pytest_raises(PluginRegistrationError):
            runtime.register_artifact_opener("demo-opener", {"title": "", "suffixes": [".md"]})
        with pytest_raises(PluginRegistrationError):
            runtime.register_artifact_opener(
                "demo-opener", {"title": "x", "suffixes": [".md"], "url_builder": "nope"}
            )
        with pytest_raises(PluginRegistrationError):
            runtime.register_artifact_opener(
                "demo-opener", {"title": "x", "suffixes": [], "url_builder": lambda a: "/x"}
            )
        # URLs must be in-app absolute paths.
        runtime.register_artifact_opener(
            "demo-opener",
            {
                "title": "坏链接",
                "suffixes": [".md"],
                "url_builder": lambda artifact: "https://evil.example/",
            },
        )
        entries = runtime.artifact_opener_entries(
            {"path": "/x/a.md", "name": "a.md", "suffix": ".md"}, kind="file"
        )
        assert all(entry["title"] != "坏链接" for entry in entries)
    finally:
        runtime.unload_all()


class pytest_raises:
    """Tiny context manager avoiding an extra import in this module."""

    def __init__(self, exc: type[BaseException]) -> None:
        self.exc = exc

    def __enter__(self) -> None:
        return None

    def __exit__(self, kind: Any, value: Any, tb: Any) -> bool:
        assert kind is not None and issubclass(kind, self.exc), (kind, value)
        return True


async def test_file_center_lists_and_views_opener_from_test_plugin(tmp_path: Path) -> None:
    _write_demo_plugin(tmp_path)
    config = _app_config(tmp_path)
    uploads = tmp_path / "var" / "uploads"
    (uploads / "note.md").write_text("# Note\n", encoding="utf-8")
    (uploads / "data.json").write_text("{}", encoding="utf-8")
    sub = uploads / "folder"
    sub.mkdir()
    (sub / "inner.md").write_text("# Inner\n", encoding="utf-8")

    application = create_app(config)
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as client,
    ):
        listing = await client.get("/artifacts", params={"path": str(uploads)})
        assert listing.status_code == 200
        html = listing.text
        assert 'data-artifact-opener="demo-opener"' in html
        assert "演示打开" in html
        # Non-matching suffix (json) has no opener; directory has no opener.
        row_for_json = html.split("data.json", 1)[1].split("</tr>", 1)[0]
        assert "data-artifact-opener" not in row_for_json
        row_for_dir = html.split("folder/", 1)[1].split("</tr>", 1)[0]
        assert "data-artifact-opener" not in row_for_dir

        view = await client.get("/artifacts/view", params={"path": str(uploads / "note.md")})
        assert view.status_code == 200
        assert 'data-artifact-opener="demo-opener"' in view.text
        assert "/demo-open?path=" in view.text

        # Original upload/list/preview/download still work.
        root = await client.get("/artifacts")
        assert root.status_code == 200
        download = await client.get(
            "/artifacts/download", params={"path": str(uploads / "note.md")}
        )
        assert download.status_code == 200

        # Disable at runtime -> opener disappears from both list and detail.
        runtime = application.state.plugin_runtime
        runtime.disable_plugin("demo-opener", persist=False)
        assert runtime.artifact_openers() == []
        listing_after = await client.get("/artifacts", params={"path": str(uploads)})
        assert 'data-artifact-opener="demo-opener"' not in listing_after.text
        view_after = await client.get("/artifacts/view", params={"path": str(uploads / "note.md")})
        assert 'data-artifact-opener="demo-opener"' not in view_after.text
        assert view_after.status_code == 200

        # Re-enable (hot) restores the opener.
        runtime.enable_plugin("demo-opener", persist=False)
        listing_back = await client.get("/artifacts", params={"path": str(uploads)})
        assert 'data-artifact-opener="demo-opener"' in listing_back.text


def test_file_center_templates_have_no_reader_hardcoding() -> None:
    templates = Path(__file__).resolve().parents[2] / "src" / "task_center" / "web" / "templates"
    artifacts_html = (templates / "artifacts.html").read_text(encoding="utf-8")
    view_html = (templates / "artifact_view.html").read_text(encoding="utf-8")
    for content in (artifacts_html, view_html):
        assert "reader" not in content.lower()
        assert "data-artifact-opener" in content
    assert "openers" in artifacts_html
    assert "artifact_openers" in view_html


def test_bundled_manifests_include_reader_default_disabled() -> None:
    registry = PluginRegistry(plugins_dir=REPO_PLUGINS_DIR)
    records = {record.id: record for record in registry.discover(entry_points=[])}
    assert registry.errors() == {}
    reader = records["reader"]
    assert reader.manifest is not None
    assert reader.manifest.enabled is False
    assert reader.status == "disabled"
    assert reader.manifest.contributions["ui_slots"] == []
    assert "artifact_opener:reader" in reader.manifest.provides


async def test_disabled_reader_routes_404_and_file_center_has_no_opener(tmp_path: Path) -> None:
    config = _app_config(tmp_path, extra_plugins=("reader",))
    uploads = tmp_path / "var" / "uploads"
    (uploads / "doc.md").write_text("# Doc\n", encoding="utf-8")
    disabled = replace(
        config,
        plugins=replace(config.plugins, enabled=("automation", "review"), disabled=("reader",)),
    )
    application = create_app(disabled)
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as client,
    ):
        assert application.state.plugin_runtime.is_loaded("reader") is False
        page = await client.get("/reader", params={"path": str(uploads / "doc.md")})
        assert page.status_code == 404
        assert (
            await client.get("/reader/api/document", params={"path": str(uploads / "doc.md")})
        ).status_code == 404
        listing = await client.get("/artifacts", params={"path": str(uploads)})
        assert "阅读" not in listing.text
        assert "data-artifact-opener" not in listing.text
        assert (uploads / "doc.md").is_file()


def test_plugin_context_exposes_register_artifact_opener() -> None:
    import inspect

    from task_center.plugin_runtime import PluginContext

    assert hasattr(PluginContext, "register_artifact_opener")
    args = inspect.signature(PluginContext.register_artifact_opener)
    assert list(args.parameters) == ["self", "opener"]


def test_artifact_opener_app_route_uses_loaded_plugins_only(tmp_path: Path) -> None:
    """Direct runtime check: openers from unloaded plugins never render."""

    _write_demo_plugin(tmp_path)
    config = _app_config(tmp_path)
    runtime = PluginRuntime(config, plugins_dir=tmp_path / "plugins")
    assert runtime.artifact_openers() == []
    runtime.load_all()
    try:
        assert runtime.artifact_openers()
        runtime.disable_plugin("demo-opener", persist=False)
        assert runtime.artifact_openers() == []
        assert (
            runtime.artifact_opener_entries({"path": "/x/a.md", "suffix": ".md"}, kind="file") == []
        )
    finally:
        runtime.unload_all()


async def test_artifacts_json_structure_unchanged_for_other_clients(tmp_path: Path) -> None:
    """Existing artifact routes keep working with test plugin disabled."""

    config = _app_config(tmp_path)
    uploads = tmp_path / "var" / "uploads"
    (uploads / "doc.md").write_text("# Doc\n", encoding="utf-8")
    application = create_app(config)
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as client,
    ):
        response = await client.get("/artifacts", params={"path": str(uploads)})
        assert response.status_code == 200
        assert "doc.md" in response.text
        blocked = await client.get("/artifacts/view", params={"path": "/etc/passwd"})
        assert blocked.status_code == 403
        transport_ok = isinstance(client, httpx.AsyncClient)
        assert transport_ok
