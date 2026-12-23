"""Thin generic visuals plugin (``/visuals`` JSON -> image) + weekly-visuals plugin."""

from __future__ import annotations

import ast
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import task_center.cli.main as cli
from auth_helpers import authed_client
from plugin_helpers import (
    DEFAULT_PLUGINS,
    REPO_PLUGINS_DIR,
    copy_bundled_plugin,
    enable_bundled_plugins,
)
from task_center.api.app import create_app
from task_center.config import init_project, load_config
from task_center.plugin_runtime import PluginRuntime
from task_center.plugins import STATUS_DISABLED, STATUS_ENABLED, PluginRegistry

SAMPLE = {
    "title": "通用渲染示例",
    "subtitle": "JSON → SVG",
    "cards": [{"label": "完成", "value": "12", "unit": "项"}],
    "bars": [{"label": "计划", "value": 18, "unit": "项"}],
    "rows": [{"label": "来源", "value": "<测试>"}],
    "footer": "SelfLoop visuals",
}


def _enabled_only(config: Any, *plugin_ids: str) -> Any:
    return replace(config, plugins=replace(config.plugins, enabled=tuple(plugin_ids)))


def _disabled(config: Any, *plugin_ids: str) -> Any:
    return replace(config, plugins=replace(config.plugins, disabled=tuple(plugin_ids)))


def _imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                modules.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
            for alias in node.names:
                modules.add(f"{node.module}.{alias.name}")
    return modules


def test_visuals_plugin_is_domain_agnostic_ast_guard() -> None:
    forbidden_prefixes = (
        "task_center.services.planner_metrics",
        "task_center.services.weekly_visuals",
        "task_center.services.visuals_scenes",
        "task_center.services.planner",
        "task_center.services.health",
    )
    plugin_dir = REPO_PLUGINS_DIR / "visuals"
    files = sorted(plugin_dir.glob("*.py"))
    assert files
    for path in files:
        modules = _imported_modules(path)
        for forbidden in forbidden_prefixes:
            assert forbidden not in modules, (path.name, forbidden)
            assert not any(m.startswith(f"{forbidden}.") for m in modules), (path.name, forbidden)
        text = path.read_text(encoding="utf-8")
        for needle in (
            "planner_metrics",
            "weekly_visuals",
            "visuals_scenes",
            "collect_week_series",
            "build_combo_scene",
            "imagekit.ts",
        ):
            if needle == "imagekit.ts":
                # Imagekit invocation belongs to the kernel generic renderer.
                assert needle not in text, path.name
            else:
                assert needle not in text, (path.name, needle)
    # The thin plugin only depends on the kernel generic renderer service.
    combined = "\n".join(path.read_text(encoding="utf-8") for path in files)
    assert "visual_render" in combined


def test_weekly_visuals_plugin_does_not_import_other_plugins() -> None:
    files = sorted((REPO_PLUGINS_DIR / "weekly-visuals").glob("*.py"))
    assert files
    for path in files:
        text = path.read_text(encoding="utf-8")
        assert "task_center_plugin_visuals" not in text
        assert "plugins.visuals" not in text
        modules = _imported_modules(path)
        assert not any(module.startswith("plugins") for module in modules)
    # Weekly services stay in the kernel and are used by the consumer plugin.
    combined = "\n".join(path.read_text(encoding="utf-8") for path in files)
    assert "weekly_visuals" in combined
    assert "visuals_scenes" in combined


def test_visuals_and_weekly_visuals_manifests() -> None:
    registry = PluginRegistry(plugins_dir=REPO_PLUGINS_DIR)
    records = {record.id: record for record in registry.discover(entry_points=[])}
    assert registry.errors() == {}
    visuals = records["visuals"].manifest
    weekly = records["weekly-visuals"].manifest
    assert visuals is not None and weekly is not None
    assert visuals.enabled is False and weekly.enabled is False
    assert records["visuals"].status == STATUS_DISABLED
    assert records["weekly-visuals"].status == STATUS_DISABLED
    assert visuals.requires == ()
    assert weekly.requires == ("visuals",)
    assert visuals.contributions["api_routes"] == [
        "/visuals",
        "/visuals/render",
        "/visuals/image/{path}",
    ]
    assert weekly.contributions["api_routes"] == ["/visuals/weekly", "/visuals/refresh"]
    assert visuals.config_schema["engine"]["type"] == "select"
    assert visuals.config_schema["engine"]["default"] == "svg"
    assert visuals.config_schema["engine"]["options"] == ["svg", "imagekit"]
    assert "imagekit_path" in visuals.config_schema
    assert "output_dir" in visuals.config_schema
    # Both are in the bundled default plugin list.
    assert "visuals" in DEFAULT_PLUGINS and "weekly-visuals" in DEFAULT_PLUGINS
    assert len(DEFAULT_PLUGINS) == 10

    # weekly-visuals enabled without visuals -> dependency error (not loaded).
    only_weekly = PluginRegistry(
        plugins_dir=REPO_PLUGINS_DIR,
        config=replace(_empty_plugins_config(), enabled=("weekly-visuals",)),
    )
    weekly_records = {record.id: record for record in only_weekly.discover(entry_points=[])}
    assert weekly_records["weekly-visuals"].status == "error"
    assert "visuals" in (weekly_records["weekly-visuals"].error or "")

    # Both enabled -> visuals first, weekly-visuals healthy.
    both = PluginRegistry(
        plugins_dir=REPO_PLUGINS_DIR,
        config=replace(_empty_plugins_config(), enabled=("visuals", "weekly-visuals")),
    )
    both_records = {record.id: record for record in both.discover(entry_points=[])}
    assert both_records["visuals"].status == STATUS_ENABLED
    assert both_records["weekly-visuals"].status == STATUS_ENABLED
    ordered_ids = [record.id for record in both.list()]
    assert ordered_ids.index("visuals") < ordered_ids.index("weekly-visuals")


def _empty_plugins_config() -> Any:
    from task_center.config import PluginsConfig

    return PluginsConfig()


async def test_visuals_page_renders_svg_without_node_or_imagekit(
    config: Any, tmp_path: Path
) -> None:
    # Default fixtures point imagekit_path at a missing directory; svg still works.
    only_visuals = _enabled_only(config, "visuals")
    application = create_app(only_visuals)
    try:
        async with (
            application.router.lifespan_context(application),
            authed_client(application) as client,
        ):
            runtime = application.state.plugin_runtime
            assert runtime.is_loaded("visuals") is True
            assert runtime.is_loaded("weekly-visuals") is False
            assert (await client.get("/visuals/weekly")).status_code == 404
            assert (await client.post("/visuals/refresh")).status_code == 404

            page = await client.get("/visuals")
            assert page.status_code == 200
            assert "通用" in page.text
            assert "svg" in page.text
            assert "渲染 JSON 文档" in page.text
            assert "示例 JSON" in page.text
            # weekly link hidden when the consumer plugin is not loaded.
            assert 'href="/visuals/weekly"' not in page.text

            # Sample button prefills the document.
            sample = await client.get("/visuals", params={"sample": 1})
            assert sample.status_code == 200
            assert "SelfLoop 通用可视化" in sample.text

            # POST render form (pasted JSON) returns preview page and cached file.
            rendered = await client.post(
                "/visuals/render",
                data={"document": json.dumps(SAMPLE, ensure_ascii=False), "engine": "svg"},
            )
            assert rendered.status_code == 200, rendered.text
            assert "渲染结果" in rendered.text
            assert "新生成" in rendered.text
            assert "image/svg" not in rendered.text  # html page, not the image
            assert "/visuals/image/generic/" in rendered.text
            svg_files = list(
                (application.state.tc.config.visuals.output_dir / "generic").glob("*.svg")
            )
            assert len(svg_files) == 1
            svg_text = svg_files[0].read_text(encoding="utf-8")
            assert "<svg" in svg_text
            assert "&lt;测试&gt;" in svg_text
            relpath = f"generic/{svg_files[0].name}"

            image = await client.get(f"/visuals/image/{relpath}")
            assert image.status_code == 200
            assert image.headers["content-type"].startswith("image/svg+xml")
            assert image.text == svg_text

            # Same document again -> cache hit shown on page.
            again = await client.post(
                "/visuals/render",
                data={"document": json.dumps(SAMPLE, ensure_ascii=False), "engine": "svg"},
            )
            assert again.status_code == 200
            assert "缓存命中" in again.text

            # Cached files list includes the rendered file.
            assert relpath in (await client.get("/visuals")).text
    finally:
        cli._invalidate_plugin_cli_cache()


async def test_visuals_render_upload_json_api_and_errors(config: Any) -> None:
    application = create_app(_enabled_only(config, "visuals"))
    try:
        async with (
            application.router.lifespan_context(application),
            authed_client(application) as client,
        ):
            # Uploaded .json file via multipart form.
            uploaded = await client.post(
                "/visuals/render",
                data={"engine": "svg"},
                files={
                    "file": (
                        "doc.json",
                        json.dumps({"title": "上传文档"}, ensure_ascii=False),
                        "application/json",
                    )
                },
            )
            assert uploaded.status_code == 200, uploaded.text
            assert "上传文档" in uploaded.text or "新生成" in uploaded.text

            # JSON API mode returns RenderResult payload.
            api = await client.post(
                "/visuals/render",
                json={"document": {"title": "API 文档"}, "engine": "svg"},
            )
            assert api.status_code == 200, api.text
            payload = api.json()
            assert payload["ok"] is True
            assert payload["engine"] == "svg"
            assert payload["image_url"].startswith("/visuals/image/generic/")
            assert (await client.get(payload["image_url"])).status_code == 200

            # ?format=json with form data.
            form_api = await client.post(
                "/visuals/render?format=json",
                data={"document": '{"title": "表单 API"}', "engine": "svg"},
            )
            assert form_api.status_code == 200
            assert form_api.json()["ok"] is True

            # Invalid JSON -> clear error (422), not 500.
            bad = await client.post(
                "/visuals/render", data={"document": "{broken", "engine": "svg"}
            )
            assert bad.status_code == 422
            assert "JSON 解析失败" in bad.text
            assert "UndefinedError" not in bad.text

            bad_api = await client.post(
                "/visuals/render",
                json={"document": {"cards": "nope"}, "engine": "svg"},
            )
            assert bad_api.status_code == 422
            assert bad_api.json()["ok"] is False
            assert "cards 必须是数组" in bad_api.json()["error"]

            # Missing document.
            missing = await client.post("/visuals/render", data={"engine": "svg"})
            assert missing.status_code == 422
            assert "请粘贴 JSON 文档" in missing.text

            # Unsupported engine.
            bad_engine = await client.post(
                "/visuals/render",
                json={"document": {"title": "x"}, "engine": "canvas"},
            )
            assert bad_engine.status_code == 422
            assert "不支持的渲染引擎" in bad_engine.json()["error"]

            # Malformed JSON body -> clear error, no 500.
            bad_raw = await client.post(
                "/visuals/render",
                content=b"{not-json",
                headers={"content-type": "application/json"},
            )
            assert bad_raw.status_code == 422
            assert bad_raw.json()["ok"] is False

            # Imagekit requested but missing -> clear error page, not 500.
            imagekit = await client.post(
                "/visuals/render",
                data={"document": json.dumps(SAMPLE), "engine": "imagekit"},
            )
            assert imagekit.status_code == 422
            assert "imagekit 目录不存在" in imagekit.text

            # Selecting a source document under <data_dir>/visuals/.
            source_dir = application.state.tc.config.data_dir / "visuals"
            source_dir.mkdir(parents=True, exist_ok=True)
            (source_dir / "week.json").write_text(
                json.dumps({"title": "源文档标题"}, ensure_ascii=False), encoding="utf-8"
            )
            listed = await client.get("/visuals")
            assert "week.json" in listed.text
            from_source = await client.post(
                "/visuals/render",
                data={"source": "week.json", "engine": "svg"},
            )
            assert from_source.status_code == 200, from_source.text
            assert "源文档标题" in from_source.text
            selected = await client.get("/visuals", params={"doc": "week.json"})
            assert selected.status_code == 200
            assert "源文档标题" in selected.text
            bad_doc = await client.get("/visuals", params={"doc": "../../etc/passwd"})
            assert bad_doc.status_code == 200
            assert "无效的 JSON 文件名" in bad_doc.text
    finally:
        cli._invalidate_plugin_cli_cache()


async def test_visuals_image_route_path_safety_and_types(config: Any) -> None:
    application = create_app(_enabled_only(config, "visuals"))
    try:
        async with (
            application.router.lifespan_context(application),
            authed_client(application) as client,
        ):
            root: Path = application.state.tc.config.visuals.output_dir
            (root / "generic").mkdir(parents=True, exist_ok=True)
            (root / "generic" / "ok.svg").write_text("<svg/>", encoding="utf-8")
            (root / "2026-W49").mkdir(parents=True, exist_ok=True)
            (root / "2026-W49" / "legacy.png").write_bytes(b"\x89PNG\r\n")
            (root / "generic" / "note.txt").write_text("x", encoding="utf-8")
            (root / ".cache.json").write_text("{}", encoding="utf-8")
            outside = root.parent / "outside.svg"
            outside.write_text("<svg/>", encoding="utf-8")

            svg = await client.get("/visuals/image/generic/ok.svg")
            assert svg.status_code == 200
            assert svg.headers["content-type"].startswith("image/svg+xml")
            legacy = await client.get("/visuals/image/2026-W49/legacy.png")
            assert legacy.status_code == 200
            assert legacy.headers["content-type"] == "image/png"

            for path in (
                "/visuals/image/generic/note.txt",
                "/visuals/image/generic/missing.svg",
                "/visuals/image/.cache.json",
                "/visuals/image/..%2Foutside.svg",
                "/visuals/image/generic/..%2F..%2Foutside.svg",
            ):
                response = await client.get(path)
                assert response.status_code == 404, (path, response.status_code)
    finally:
        cli._invalidate_plugin_cli_cache()


async def test_weekly_visuals_requires_visuals_and_is_isolated(config: Any) -> None:
    # weekly-visuals enabled but visuals disabled -> dependency error/not loaded;
    # core and other plugins still work.
    only_weekly = _enabled_only(config, "weekly-visuals")
    application = create_app(only_weekly)
    try:
        async with (
            application.router.lifespan_context(application),
            authed_client(application) as client,
        ):
            runtime = application.state.plugin_runtime
            assert runtime.is_loaded("weekly-visuals") is False
            assert runtime.is_loaded("visuals") is False
            record = runtime.get("weekly-visuals")
            assert record is not None and record.status in {"error", "disabled"}
            for path in ("/visuals", "/visuals/weekly"):
                assert (await client.get(path)).status_code == 404, path
            assert (await client.post("/visuals/refresh")).status_code == 404
            assert (await client.get("/artifacts")).status_code == 200
            assert (await client.get("/tasks")).status_code == 404
    finally:
        cli._invalidate_plugin_cli_cache()

    # visuals enabled, weekly-visuals disabled -> generic page works, weekly 404.
    no_weekly = _disabled(config, "weekly-visuals")
    application = create_app(no_weekly)
    try:
        async with (
            application.router.lifespan_context(application),
            authed_client(application) as client,
        ):
            runtime = application.state.plugin_runtime
            assert runtime.is_loaded("visuals") is True
            assert runtime.is_loaded("weekly-visuals") is False
            rendered = await client.post(
                "/visuals/render",
                json={"document": {"title": "仍可用"}, "engine": "svg"},
            )
            assert rendered.status_code == 200
            assert (await client.get("/visuals/weekly")).status_code == 404
            assert (await client.post("/visuals/refresh")).status_code == 404
            page = await client.get("/visuals")
            assert page.status_code == 200
            assert 'href="/visuals/weekly"' not in page.text
    finally:
        cli._invalidate_plugin_cli_cache()


async def test_weekly_visuals_with_visuals_both_work(config: Any) -> None:
    application = create_app(config)
    try:
        async with (
            application.router.lifespan_context(application),
            authed_client(application) as client,
        ):
            runtime = application.state.plugin_runtime
            assert runtime.is_loaded("visuals") is True
            assert runtime.is_loaded("weekly-visuals") is True
            generic = await client.get("/visuals")
            assert generic.status_code == 200
            assert 'href="/visuals/weekly"' in generic.text
            weekly = await client.get("/visuals/weekly")
            assert weekly.status_code == 200
            assert "周数据可视化" in weekly.text
            # Legacy refresh route redirects to the new weekly URL.
            refreshed = await client.post(
                "/visuals/refresh",
                data={"weeks": "5", "end": "2026-W49"},
                follow_redirects=False,
            )
            assert refreshed.status_code == 303
            assert refreshed.headers["location"].startswith("/visuals/weekly?")
    finally:
        cli._invalidate_plugin_cli_cache()


def test_weekly_visuals_runtime_load_order_and_hot_state(tmp_path: Path) -> None:
    for plugin_id in DEFAULT_PLUGINS:
        copy_bundled_plugin(tmp_path, plugin_id)
    enable_bundled_plugins(tmp_path, "visuals", "weekly-visuals")
    config_path = init_project(tmp_path)
    config = replace(load_config(config_path), project_root=tmp_path)
    runtime = PluginRuntime(config)
    runtime.load_all()
    try:
        assert runtime.is_loaded("visuals"), runtime.errors()
        assert runtime.is_loaded("weekly-visuals"), runtime.errors()
        assert runtime.get("visuals").status == STATUS_ENABLED
        assert runtime.get("weekly-visuals").status == STATUS_ENABLED
    finally:
        runtime.unload_all()

    # Disabling the dependency also disables/unloads the dependent.
    runtime2 = PluginRuntime(config)
    runtime2.load_all()
    try:
        assert runtime2.is_loaded("weekly-visuals")
        affected = runtime2.disable_plugin("visuals", persist=False)
        assert "weekly-visuals" in affected
        assert runtime2.is_loaded("visuals") is False
        assert runtime2.is_loaded("weekly-visuals") is False
    finally:
        runtime2.unload_all()
