from __future__ import annotations

from task_center.markdown import render_markdown


def test_render_markdown_escapes_raw_html() -> None:
    html = render_markdown("<script>alert(1)</script>\n\n**ok**")
    assert "<script>" not in html
    assert "&lt;script&gt;" in html
    assert "<strong>ok</strong>" in html


def test_render_markdown_enables_tables() -> None:
    html = render_markdown("| a | b |\n| - | - |\n| 1 | 2 |")
    assert "<table>" in html
    assert "<td>1</td>" in html


def test_render_markdown_disables_images_and_linkify() -> None:
    image_html = render_markdown("![x](https://example.com/x.png)")
    assert "<img" not in image_html
    assert "src=" not in image_html
    link_html = render_markdown("https://example.com")
    assert "<a " not in link_html


def test_render_markdown_keeps_code_blocks() -> None:
    html = render_markdown("```python\nprint('<x>')\n```")
    assert "<pre>" in html
    assert "&lt;x&gt;" in html
