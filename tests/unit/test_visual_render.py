"""Generic JSON -> image renderer tests (issue #9)."""

from __future__ import annotations

import base64
import json
import stat
from dataclasses import replace
from pathlib import Path
from xml.etree import ElementTree

import pytest

from task_center.config import Config, VisualsConfig
from task_center.services import visual_render

PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/p9sAAAAASUVORK5CYII="
)

SAMPLE_DOC = {
    "title": "测试 <标题> & 图表",
    "subtitle": "通用 JSON 渲染",
    "cards": [
        {"label": "完成", "value": "12", "unit": "项", "delta": "+3"},
        {"label": "耗时", "value": 2.5, "unit": "h"},
    ],
    "bars": [
        {"label": "计划", "value": 18, "unit": "项"},
        {"label": "执行", "value": 12, "unit": "项"},
    ],
    "rows": [{"label": "来源", "value": "示例", "note": "备注"}],
    "table": {"columns": ["阶段", "数量"], "rows": [["计划", 18], ["执行", 12]]},
    "footer": "SelfLoop visuals",
}


def _config(tmp_path: Path, *, imagekit: Path | None = None, engine: str = "svg") -> Config:
    root = tmp_path.resolve()
    return Config(
        project_root=root,
        config_path=None,
        data_dir=root / "var",
        database_path=root / "var" / "task-center.db",
        logs_dir=root / "var" / "logs",
        visuals=VisualsConfig(
            imagekit_path=imagekit or (root / "missing-imagekit"),
            output_dir=root / "output" / "visuals",
            engine=engine,
        ),
    )


def _fake_harness(tmp_path: Path) -> Path:
    script = tmp_path / "fake-imagekit"
    script.write_text(
        f"""#!/usr/bin/env python3
import base64, json, sys
from pathlib import Path
args = sys.argv[1:]
scene = Path(args[args.index("render") + 1])
out = Path(args[args.index("--out") + 1])
image_id = json.loads(scene.read_text(encoding="utf-8"))["id"]
(out / f"{{image_id}}.png").write_bytes(base64.b64decode("{base64.b64encode(PNG_1X1).decode()}"))
""",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


def _imagekit_dir(tmp_path: Path) -> Path:
    imagekit = tmp_path / "imagekit"
    (imagekit / "bin").mkdir(parents=True)
    (imagekit / "bin" / "imagekit.ts").write_text("fake", encoding="utf-8")
    return imagekit


def test_svg_engine_renders_valid_escaped_svg_without_node(tmp_path: Path) -> None:
    config = _config(tmp_path)
    result = visual_render.render_generic(SAMPLE_DOC, "svg", config=config)
    assert result.ok, result.error
    assert result.engine == "svg"
    assert result.relpath.endswith("-svg.svg")
    assert result.image_url == f"/visuals/image/{result.relpath}"
    target = config.visuals.output_dir / result.relpath
    assert target.is_file()
    content = target.read_text(encoding="utf-8")
    root = ElementTree.fromstring(content)
    assert root.tag.endswith("svg")
    # XML escaped title and Chinese labels are present.
    assert "&lt;标题&gt; &amp; 图表" in content
    assert "测试" in content
    assert "Noto Sans CJK SC" in content
    assert "<标题>" not in content
    assert "阶段" in content and "SelfLoop visuals" in content


def test_svg_engine_caches_by_hash_and_force_regenerates(tmp_path: Path) -> None:
    config = _config(tmp_path)
    first = visual_render.render_generic(SAMPLE_DOC, "svg", config=config)
    assert first.ok and not first.cached
    target = config.visuals.output_dir / first.relpath
    original = target.read_text(encoding="utf-8")
    # Corrupt-free cache hit: same input returns cached=True and does not rewrite.
    target.write_text(original + "<!-- marker -->", encoding="utf-8")
    second = visual_render.render_generic(SAMPLE_DOC, "svg", config=config)
    assert second.ok and second.cached
    assert second.relpath == first.relpath
    assert target.read_text(encoding="utf-8").endswith("<!-- marker -->")
    # force=True regenerates (overwrites) but keeps the deterministic path.
    forced = visual_render.render_generic(SAMPLE_DOC, "svg", config=config, force=True)
    assert forced.ok and not forced.cached
    assert forced.relpath == first.relpath
    assert "<!-- marker -->" not in target.read_text(encoding="utf-8")
    # Different input yields a different hash/path and is not cached.
    changed = {**SAMPLE_DOC, "title": "另一个标题"}
    other = visual_render.render_generic(changed, "svg", config=config)
    assert other.ok and not other.cached
    assert other.input_hash != first.input_hash
    assert other.relpath != first.relpath
    # Different engine generates a separate cached artifact.
    svg_only = visual_render.render_generic(SAMPLE_DOC, "svg", config=config, force=True)
    assert svg_only.input_hash == first.input_hash


def test_svg_engine_minimal_and_sample_documents(tmp_path: Path) -> None:
    config = _config(tmp_path)
    minimal = visual_render.render_generic({"title": "只有标题"}, config=config)
    assert minimal.ok, minimal.error
    sample = visual_render.render_generic(visual_render.sample_json(), "svg", config=config)
    assert sample.ok, sample.error
    ElementTree.fromstring((config.visuals.output_dir / sample.relpath).read_text("utf-8"))


@pytest.mark.parametrize(
    ("raw", "needle"),
    [
        ("", "不能为空"),
        ("{not json", "JSON 解析失败"),
        ("[1, 2, 3]", "顶层必须是对象"),
        ('{"title": 12}', "title 必须是字符串"),
        ('{"cards": "x"}', "cards 必须是数组"),
        ('{"cards": [{"label": "x"}]}', "需要 label 和 value"),
        ('{"cards": [{"label": "x", "value": true}]}', "字符串或数字"),
        ('{"bars": [{"label": "x", "value": "NaN"}]}', "必须是数字"),
        ('{"bars": [{"label": "x", "value": 1e999}]}', "有限数字"),
        ('{"rows": [{"label": "x"}]}', "需要 label 和 value"),
        ('{"table": {"columns": [], "rows": []}}', "非空字符串数组"),
        ('{"table": {"columns": ["a"], "rows": [[1, 2]]}}', "列数"),
        ("{}", "缺少可渲染字段"),
    ],
)
def test_invalid_documents_return_clear_errors(tmp_path: Path, raw: str, needle: str) -> None:
    config = _config(tmp_path)
    result = visual_render.render_generic(raw, "svg", config=config)
    assert not result.ok
    assert needle in result.error
    assert not result.relpath


def test_oversized_document_and_unsupported_engine(tmp_path: Path) -> None:
    config = _config(tmp_path)
    big = json.dumps({"title": "x" * (visual_render.MAX_DOCUMENT_BYTES + 10)})
    result = visual_render.render_generic(big, "svg", config=config)
    assert not result.ok
    assert "过大" in result.error
    engine_result = visual_render.render_generic({"title": "x"}, "canvas", config=config)
    assert not engine_result.ok
    assert "不支持的渲染引擎" in engine_result.error
    bytes_result = visual_render.render_generic(b"\xff\xfe", "svg", config=config)
    assert not bytes_result.ok
    assert "UTF-8" in bytes_result.error


def test_imagekit_engine_missing_reports_error_but_svg_still_works(tmp_path: Path) -> None:
    config = _config(tmp_path)
    result = visual_render.render_generic(SAMPLE_DOC, "imagekit", config=config)
    assert not result.ok
    assert "imagekit 目录不存在" in result.error
    # SVG engine is unaffected by the missing external tool.
    svg = visual_render.render_generic(SAMPLE_DOC, "svg", config=config)
    assert svg.ok, svg.error


def test_imagekit_engine_renders_via_harness_and_caches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _fake_harness(tmp_path)
    monkeypatch.setattr(visual_render, "find_node", lambda: str(harness))
    config = _config(tmp_path, imagekit=_imagekit_dir(tmp_path))
    first = visual_render.render_generic(SAMPLE_DOC, "imagekit", config=config)
    assert first.ok, first.error
    assert first.relpath.endswith("-imagekit.png")
    png = config.visuals.output_dir / first.relpath
    assert png.read_bytes() == PNG_1X1
    scene_files = list((config.visuals.output_dir / "generic").glob("*.scene.json"))
    assert scene_files
    scene = json.loads(scene_files[0].read_text(encoding="utf-8"))
    assert scene["composition"]["use"] == "generic"
    second = visual_render.render_generic(SAMPLE_DOC, "imagekit", config=config)
    assert second.ok and second.cached
    assert second.relpath == first.relpath


def test_default_engine_comes_from_config_and_effective_plugin_config(tmp_path: Path) -> None:
    config = _config(tmp_path, engine="svg")
    by_config = visual_render.render_generic(SAMPLE_DOC, "", config=config)
    assert by_config.ok and by_config.engine == "svg"
    merged = visual_render.effective_visuals_config(
        config, {"engine": "imagekit", "output_dir": str(tmp_path / "custom")}
    )
    assert merged.visuals.engine == "imagekit"
    assert merged.visuals.output_dir == (tmp_path / "custom").resolve()
    # Empty/legacy plugin config keeps [visuals] values unchanged.
    legacy = visual_render.effective_visuals_config(config, {})
    assert legacy.visuals.engine == "svg"
    assert legacy.visuals.output_dir == config.visuals.output_dir


def test_list_render_files_and_source_documents(tmp_path: Path) -> None:
    config = _config(tmp_path)
    result = visual_render.render_generic(SAMPLE_DOC, "svg", config=config)
    assert result.ok
    renders = visual_render.list_render_files(config)
    assert [item["relpath"] for item in renders] == [result.relpath]
    # Source documents live under <data_dir>/visuals/*.json.
    source_dir = config.data_dir / "visuals"
    source_dir.mkdir(parents=True, exist_ok=True)
    (source_dir / "demo.json").write_text(json.dumps(SAMPLE_DOC), encoding="utf-8")
    (source_dir / "note.txt").write_text("ignored", encoding="utf-8")
    (source_dir / "broken.json").write_text("{", encoding="utf-8")
    listed = visual_render.list_source_documents(config.data_dir)
    assert [item["name"] for item in listed] == ["broken.json", "demo.json"]
    assert (
        json.loads(visual_render.read_source_document(config.data_dir, "demo.json")) == SAMPLE_DOC
    )
    with pytest.raises(visual_render.VisualRenderError):
        visual_render.read_source_document(config.data_dir, "../demo.json")
    with pytest.raises(visual_render.VisualRenderError):
        visual_render.read_source_document(config.data_dir, "missing.json")
    with pytest.raises(visual_render.VisualRenderError):
        visual_render.read_source_document(config.data_dir, "note.txt")


def test_effective_config_preserves_legacy_visuals_config() -> None:
    visuals = VisualsConfig(imagekit_path=Path("/x"), output_dir=Path("/y"))
    assert visuals.engine == "svg"
    assert replace(visuals, engine="imagekit").engine == "imagekit"
