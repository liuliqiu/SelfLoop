"""Reader plugin renderers: safe Markdown + whitelist HTML sanitizer."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

REPO_PLUGINS_DIR = Path(__file__).resolve().parents[2] / "plugins"


def _load_renderers() -> Any:
    path = REPO_PLUGINS_DIR / "reader" / "renderers.py"
    spec = importlib.util.spec_from_file_location("test_reader_renderers_mod", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


R = _load_renderers()


def test_markdown_renders_headings_tables_code_links_lists_quotes() -> None:
    text = (
        "# Title\n\n"
        "Paragraph with **bold** and [ok](https://example.com).\n\n"
        "| a | b |\n|---|---|\n| 1 | 2 |\n\n"
        "```python\nprint(1)\n```\n\n"
        "> quote\n\n"
        "- one\n- two\n"
    )
    result = R.render_markdown_blocks(text, version_hash="h1")
    html = result["sanitized_html"]
    assert "<h1>Title</h1>" in html
    assert "<table>" in html and "<td>1</td>" in html
    assert 'class="language-python"' in html
    assert 'href="https://example.com"' in html
    assert 'rel="noopener noreferrer nofollow"' in html
    assert "<blockquote>" in html
    assert "<li>one</li>" in html
    assert result["kind"] == "markdown"
    assert result["blocks"]


def test_markdown_escapes_raw_html_and_blocks_unsafe_links() -> None:
    text = (
        "<script>alert(1)</script>\n\n"
        "[bad](javascript:alert(1)) [data](data:text/html,<script>1</script>) "
        "[ok](https://example.com)\n\n"
        "![img](https://evil.example/x.png)\n"
    )
    result = R.render_markdown_blocks(text)
    html = result["sanitized_html"]
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;" in html
    assert 'href="javascript:' not in html
    assert 'href="data:' not in html
    assert "<img" not in html
    assert 'src="https://evil.example' not in html
    assert 'href="https://example.com"' in html


def test_markdown_block_ids_stable_and_version_independent() -> None:
    text = "# Title\n\nfirst paragraph\n\nsecond paragraph\n"
    first = R.render_markdown_blocks(text, version_hash="v1")
    second = R.render_markdown_blocks(text, version_hash="v2")
    ids_first = [block["id"] for block in first["blocks"]]
    ids_second = [block["id"] for block in second["blocks"]]
    assert ids_first == ids_second
    changed = R.render_markdown_blocks("# Title\n\nchanged paragraph\n")
    assert [b["id"] for b in changed["blocks"]][1] != ids_first[1]
    heading_block = first["blocks"][0]
    assert heading_block["heading_path"] == ["Title"]
    assert heading_block["quote"] == "Title"


def test_html_sanitizer_removes_scripts_events_forms_embeds_and_bad_urls() -> None:
    source = (
        "<html><head><style>body{display:none}</style><script>alert(1)</script></head>"
        "<body>"
        "<h1>Heading</h1>"
        '<p onclick="evil()">Safe text '
        '<a href="javascript:alert(1)">bad</a> '
        '<a href="https://ok.example">good</a></p>'
        "<script>alert(2)</script>"
        '<iframe src="https://evil.example"></iframe>'
        '<object data="x"></object>'
        '<embed src="x.swf">'
        '<form action="/x"><input name="a"></form>'
        '<img src="https://evil.example/x.png">'
        '<link rel="stylesheet" href="https://evil.example/x.css">'
        '<div style="color:red" onmouseover="x()">styled</div>'
        "</body></html>"
    )
    result = R.sanitize_html_blocks(source)
    html = result["sanitized_html"]
    assert "script" not in html.lower()
    assert "alert(1)" not in html
    assert "onclick" not in html.lower()
    assert "onmouseover" not in html.lower()
    assert "<form" not in html.lower()
    assert "<input" not in html.lower()
    assert "<iframe" not in html.lower()
    assert "<object" not in html.lower()
    assert "<embed" not in html.lower()
    assert "javascript:" not in html.lower()
    assert "https://evil.example" not in html
    assert "style=" not in html.lower()
    assert "<link" not in html.lower()
    assert "<img" not in html.lower()
    assert "Heading" in html
    assert 'href="https://ok.example"' in html
    assert 'rel="noopener noreferrer nofollow"' in html
    assert 'target="_blank"' in html


def test_html_sanitizer_blocks_all_unsafe_url_schemes() -> None:
    for scheme in ("javascript:", "data:text/html,x", "vbscript:msgbox", "file:///etc/passwd"):
        result = R.sanitize_html_blocks(f'<p><a href="{scheme}">x</a></p>')
        assert "<a " not in result["sanitized_html"].lower(), scheme
        assert scheme not in result["sanitized_html"].lower(), scheme


def test_html_blocks_use_sandbox_safe_srcdoc_without_scripts_or_styles() -> None:
    result = R.sanitize_html_blocks("<body><h1>Title</h1><p>Body text</p><script>1</script></body>")
    blocks = result["blocks"]
    assert blocks
    for block in blocks:
        srcdoc = block["srcdoc"]
        assert srcdoc.startswith("<!doctype html>")
        assert "Content-Security-Policy" in srcdoc
        assert "default-src 'none'" in srcdoc
        assert "script-src" not in srcdoc
        assert "<script" not in srcdoc.lower()
        # No inline <style> or style attributes from uploaded content.
        assert "<style" not in srcdoc.lower()
        assert "style=" not in srcdoc.lower()
    assert any(block["type"] == "heading" and block["heading"] == "Title" for block in blocks)
    assert any(block["dom_path"].startswith("h1[") for block in blocks)


def test_html_block_ids_are_stable_for_same_source() -> None:
    source = "<body><h1>T</h1><p>one</p><p>two</p></body>"
    first = R.sanitize_html_blocks(source)
    second = R.sanitize_html_blocks(source)
    assert [b["id"] for b in first["blocks"]] == [b["id"] for b in second["blocks"]]
    changed = R.sanitize_html_blocks("<body><h1>T</h1><p>one changed</p><p>two</p></body>")
    assert [b["id"] for b in changed["blocks"]][1] != [b["id"] for b in first["blocks"]][1]


def test_html_table_css_is_not_inlined_into_uploaded_content() -> None:
    result = R.sanitize_html_blocks(
        "<body><table><tr><td onclick='x'>cell</td></tr></table></body>"
    )
    assert "<table>" in result["sanitized_html"]
    assert "onclick" not in result["sanitized_html"]
    assert all("style=" not in block["srcdoc"].lower() for block in result["blocks"])


def test_pdf_block_id_is_deterministic() -> None:
    assert R.pdf_block_id(2, "  Hello   world ") == R.pdf_block_id(2, "Hello world")
    assert R.pdf_block_id(2, "Hello") != R.pdf_block_id(3, "Hello")
