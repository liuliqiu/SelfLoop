"""Safe server-side renderers for the reader plugin (Markdown + HTML).

* Markdown: ``markdown-it-py`` with raw HTML disabled, images disabled and a
  protocol whitelist for links (``http``/``https``/``mailto`` only).  Rendered
  output is split into deterministic top-level blocks (heading path + block
  index + source text => stable block ID within one document version).
* HTML: a small whitelist sanitizer built on :class:`html.parser.HTMLParser`.
  Scripts, event attributes, forms/controls, embeds (iframe/object/embed),
  styles and external resources are removed; surviving nodes are serialized and
  split into blocks whose HTML can be rendered inside a sandboxed ``srcdoc``
  iframe (``sandbox=""`` without ``allow-scripts``).

The original document is never modified; all helpers are pure functions.
"""

from __future__ import annotations

import hashlib
import html
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any

from markdown_it import MarkdownIt

_SAFE_LINK_PREFIXES = ("http://", "https://", "mailto:")
_BLOCK_TAGS = {
    "address",
    "article",
    "aside",
    "blockquote",
    "div",
    "dl",
    "fieldset",
    "figcaption",
    "figure",
    "footer",
    "form",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "header",
    "hr",
    "li",
    "main",
    "nav",
    "ol",
    "p",
    "pre",
    "section",
    "table",
    "ul",
}
_HEADING_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
_ALLOWED_TAGS = {
    "a",
    "abbr",
    "article",
    "aside",
    "b",
    "blockquote",
    "br",
    "caption",
    "cite",
    "code",
    "dd",
    "del",
    "details",
    "div",
    "dl",
    "dt",
    "em",
    "figcaption",
    "figure",
    "footer",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "header",
    "hr",
    "i",
    "ins",
    "kbd",
    "li",
    "main",
    "mark",
    "nav",
    "ol",
    "p",
    "pre",
    "q",
    "s",
    "samp",
    "section",
    "small",
    "span",
    "strong",
    "sub",
    "summary",
    "sup",
    "table",
    "tbody",
    "td",
    "tfoot",
    "th",
    "thead",
    "tr",
    "u",
    "ul",
    "var",
}
_VOID_TAGS = {"br", "hr"}
_TRANSPARENT_TAGS = {"html", "body"}
_CONTAINER_TAGS = {
    "article",
    "aside",
    "div",
    "figcaption",
    "figure",
    "footer",
    "header",
    "main",
    "nav",
    "section",
}
_DROP_CONTENT_TAGS = {
    "script",
    "style",
    "noscript",
    "template",
    "head",
    "title",
    "iframe",
    "frameset",
    "object",
    "applet",
    "svg",
    "math",
    "canvas",
    "video",
    "audio",
    "picture",
    "button",
    "select",
    "textarea",
}
_IGNORED_TAGS = {
    "link",
    "meta",
    "base",
    "img",
    "input",
    "source",
    "track",
    "param",
    "embed",
    "frame",
    "form",
    "fieldset",
    "label",
    "option",
    "optgroup",
    "portal",
    "marquee",
}
_ALLOWED_ATTRS = {
    "a": {"title"},
    "td": {"colspan", "rowspan", "title"},
    "th": {"colspan", "rowspan", "scope", "title"},
    "table": {"title"},
    "abbr": {"title"},
    "q": {"title"},
}
_SAFE_ATTR_VALUE_RE = re.compile(r"^[A-Za-z0-9 _.:-]{1,80}$")
_CONTROL_RE = re.compile(r"[\x00-\x20\x7f]+")


def _stable_id(prefix: str, *parts: str) -> str:
    digest = hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()
    return f"{prefix}-{digest[:16]}"


def _plain_text(fragment: str) -> str:
    text = re.sub(r"<[^>]+>", " ", fragment)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def _safe_href(raw: str) -> str | None:
    cleaned = _CONTROL_RE.sub("", raw or "").strip()
    if not cleaned:
        return None
    lowered = cleaned.lower()
    if not lowered.startswith(_SAFE_LINK_PREFIXES):
        return None
    if any(ord(ch) < 32 for ch in cleaned):
        return None
    return cleaned


# -- Markdown ---------------------------------------------------------


def _markdown_engine() -> MarkdownIt:
    md = MarkdownIt("commonmark", {"html": False, "linkify": False})
    md.enable("table")
    md.disable("image")

    def _validate(url: str) -> bool:
        return _safe_href(url) is not None

    md.validateLink = _validate  # type: ignore[method-assign]
    renderer = md.renderer
    original = renderer.renderToken

    def _link_open(tokens: Any, idx: int, options: Any, env: Any) -> str:
        token = tokens[idx]
        token.attrSet("rel", "noopener noreferrer nofollow")
        token.attrSet("target", "_blank")
        return str(original(tokens, idx, options, env))

    renderer.rules["link_open"] = _link_open  # type: ignore[assignment]
    return md


def render_markdown_blocks(text: str, *, version_hash: str = "") -> dict[str, Any]:
    """Render Markdown into safe HTML + deterministic top-level blocks."""

    md = _markdown_engine()
    tokens = md.parse(text or "")
    blocks: list[dict[str, Any]] = []
    heading_stack: list[tuple[int, str]] = []
    index = 0
    i = 0
    while i < len(tokens):
        token = tokens[i]
        group: list[Any]
        if token.nesting == 1 and token.level == 0:
            j = i + 1
            while j < len(tokens):
                candidate = tokens[j]
                if candidate.level == 0 and candidate.nesting == -1:
                    break
                j += 1
            group = tokens[i : j + 1]
            i = j + 1
        else:
            group = [token]
            i += 1
        fragment = md.renderer.render(group, md.options, {})
        first = token
        block_type = "paragraph"
        heading_level = 0
        if first.type == "heading_open":
            block_type = "heading"
            heading_level = int(first.tag[1])
            # heading text lives in the following inline token
            heading_text = ""
            if len(group) > 1 and group[1].type == "inline":
                heading_text = _plain_text(md.renderer.render([group[1]], md.options, {}))
            heading_stack = [(lvl, title) for lvl, title in heading_stack if lvl < heading_level]
            heading_stack.append((heading_level, heading_text))
        elif first.type in {"fence", "code_block"}:
            block_type = "code"
        elif first.type == "table_open":
            block_type = "table"
        elif first.type in {"blockquote_open"}:
            block_type = "blockquote"
        elif first.type in {"bullet_list_open", "ordered_list_open"}:
            block_type = "list"
        elif first.type == "html_block":
            # Raw HTML is escaped by markdown-it (html=False); treat as paragraph.
            block_type = "paragraph"
        heading_path = [title for _lvl, title in heading_stack if title]
        plain = _plain_text(fragment)
        block_id = _stable_id(
            "md",
            " > ".join(heading_path),
            str(index),
            plain,
        )
        blocks.append(
            {
                "id": block_id,
                "index": index,
                "type": block_type,
                "heading": heading_path[-1] if heading_path else "",
                "heading_path": heading_path,
                "quote": plain,
                "quote_excerpt": plain[:240],
                "html": fragment,
                "srcdoc": "",
            }
        )
        index += 1
    rendered_html = "".join(block["html"] for block in blocks)
    return {
        "kind": "markdown",
        "version_hash": version_hash,
        "blocks": blocks,
        "sanitized_html": rendered_html,
    }


# -- HTML sanitizer ---------------------------------------------------


@dataclass
class _Node:
    tag: str
    attrs: dict[str, str] = field(default_factory=dict)
    children: list[_Node | str] = field(default_factory=list)


class _Sanitizer(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _Node(tag="root")
        self.stack: list[_Node] = [self.root]
        self.skip_tag: str | None = None
        self.skip_depth = 0

    def _parent(self) -> _Node:
        return self.stack[-1]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        name = tag.lower()
        if self.skip_tag is not None:
            if name == self.skip_tag:
                self.skip_depth += 1
            return
        if name in _DROP_CONTENT_TAGS:
            self.skip_tag = name
            self.skip_depth = 1
            return
        if name in _IGNORED_TAGS or name not in _ALLOWED_TAGS:
            return
        if name in _TRANSPARENT_TAGS:
            # Flatten html/body wrappers: children attach to current parent.
            return
        cleaned: dict[str, str] = {}
        if name == "a":
            href = ""
            for key, value in attrs:
                if key.lower() == "href" and value:
                    candidate = _safe_href(value)
                    if candidate:
                        href = candidate
                        break
            if href:
                cleaned["href"] = href
                cleaned["rel"] = "noopener noreferrer nofollow"
                cleaned["target"] = "_blank"
            else:
                # Drop unsafe anchors entirely, keep their text content.
                node = _Node(tag="span")
                self._parent().children.append(node)
                self.stack.append(node)
                return
        for key, value in attrs:
            lname = key.lower()
            if lname.startswith("on") or lname == "style" or lname in {"src", "srcdoc", "href"}:
                if name == "a" and lname == "href":
                    continue
                continue
            allowed = _ALLOWED_ATTRS.get(name, set())
            if lname not in allowed:
                continue
            if value is None:
                continue
            if lname in {"colspan", "rowspan"}:
                if not value.strip().isdigit():
                    continue
                clean_value = value.strip()
            elif lname == "scope":
                if value.strip().lower() not in {"row", "col", "rowgroup", "colgroup"}:
                    continue
                clean_value = value.strip().lower()
            else:
                if not _SAFE_ATTR_VALUE_RE.fullmatch(value.strip()):
                    continue
                clean_value = value.strip()
            cleaned[lname] = clean_value
        node = _Node(tag=name, attrs=cleaned)
        self._parent().children.append(node)
        if name not in _VOID_TAGS:
            self.stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        name = tag.lower()
        if self.skip_tag == name:
            self.skip_tag = None
            self.skip_depth = 0
        elif name not in _VOID_TAGS and self.stack and self.stack[-1].tag == name:
            self.stack.pop()

    def handle_endtag(self, tag: str) -> None:
        name = tag.lower()
        if self.skip_tag is not None:
            if name == self.skip_tag:
                self.skip_depth -= 1
                if self.skip_depth <= 0:
                    self.skip_tag = None
                    self.skip_depth = 0
            return
        if name in _TRANSPARENT_TAGS or name in _IGNORED_TAGS or name in _VOID_TAGS:
            return
        for idx in range(len(self.stack) - 1, 0, -1):
            if self.stack[idx].tag == name:
                del self.stack[idx:]
                return

    def handle_data(self, data: str) -> None:
        if self.skip_tag is not None:
            return
        if data:
            self._parent().children.append(data)


def _escape_text(value: str) -> str:
    return html.escape(value, quote=False)


def _escape_attr(value: str) -> str:
    return html.escape(value, quote=True)


def _serialize_node(node: _Node | str) -> str:
    if isinstance(node, str):
        return _escape_text(node)
    if node.tag in {"root"}:
        return "".join(_serialize_node(child) for child in node.children)
    attrs = "".join(f' {key}="{_escape_attr(value)}"' for key, value in node.attrs.items())
    if node.tag in _VOID_TAGS:
        return f"<{node.tag}{attrs}>"
    inner = "".join(_serialize_node(child) for child in node.children)
    return f"<{node.tag}{attrs}>{inner}</{node.tag}>"


def _collect_text(node: _Node) -> str:
    parts: list[str] = []
    for child in node.children:
        if isinstance(child, str):
            parts.append(child)
        else:
            parts.append(_collect_text(child))
    return " ".join(part for part in parts if part.strip())


def _normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _embed_srcdoc(fragment: str) -> str:
    """Wrap sanitized HTML for a sandboxed iframe (no scripts, no styles)."""

    meta = (
        '<meta http-equiv="Content-Security-Policy" '
        "content=\"default-src 'none'; style-src 'none'; img-src 'none'; "
        "media-src 'none'; font-src 'none'; connect-src 'none'; form-action 'none'\">"
    )
    return (
        '<!doctype html><html><head><meta charset="utf-8">'
        f"{meta}</head><body>{fragment}</body></html>"
    )


def _estimate_height(fragment: str) -> int:
    text = _plain_text(fragment)
    lines = max(1, (len(text) + 59) // 60)
    if "<table" in fragment.lower():
        lines += 3
    if "<pre" in fragment.lower():
        lines += 2
    return max(64, min(640, 20 + lines * 24))


def sanitize_html_blocks(source: str, *, version_hash: str = "") -> dict[str, Any]:
    """Whitelist-sanitize HTML and split it into deterministic blocks."""

    parser = _Sanitizer()
    try:
        parser.feed(source or "")
        parser.close()
    except Exception:
        # Malformed input: keep whatever parsed safely so far.
        pass
    root = parser.root
    sanitized_html = _serialize_node(root)
    blocks: list[dict[str, Any]] = []
    heading_stack: list[tuple[int, str]] = []
    counters: dict[str, int] = {}

    def next_path(parent_path: str, tag: str) -> str:
        counters[tag] = counters.get(tag, 0) + 1
        segment = f"{tag}[{counters[tag]}]"
        return f"{parent_path}/{segment}" if parent_path else segment

    def update_heading(tag: str, text: str) -> None:
        level = int(tag[1])
        nonlocal heading_stack
        heading_stack = [(lvl, title) for lvl, title in heading_stack if lvl < level]
        heading_stack.append((level, text))

    pending_inline: list[_Node | str] = []

    def flush_inline(dom_path: str) -> None:
        if not pending_inline:
            return
        text = _normalize_text(" ".join(_collect_text_node(child) for child in pending_inline))
        if text:
            fragment = "".join(_serialize_node(child) for child in pending_inline)
            wrapper = f"<p>{fragment}</p>"
            heading_path = [title for _lvl, title in heading_stack if title]
            block_id = _stable_id(
                "html", dom_path, " > ".join(heading_path), str(len(blocks)), text
            )
            blocks.append(
                {
                    "id": block_id,
                    "index": len(blocks),
                    "type": "paragraph",
                    "heading": heading_path[-1] if heading_path else "",
                    "heading_path": heading_path,
                    "dom_path": dom_path,
                    "quote": text,
                    "quote_excerpt": text[:240],
                    "html": wrapper,
                    "srcdoc": _embed_srcdoc(wrapper),
                    "height": _estimate_height(wrapper),
                }
            )
        pending_inline.clear()

    def walk(node: _Node, parent_path: str) -> None:
        for child in node.children:
            if isinstance(child, str):
                if child.strip():
                    # Track inline text under a synthetic path.
                    pending_inline.append(child)
                continue
            tag = child.tag
            path = next_path(parent_path, tag)
            if tag in _CONTAINER_TAGS:
                flush_inline(parent_path or "root")
                walk(child, path)
                flush_inline(parent_path or "root")
                continue
            if tag in _HEADING_TAGS:
                flush_inline(parent_path or "root")
                text = _normalize_text(_collect_text(child))
                update_heading(tag, text)
                heading_path = [title for _lvl, title in heading_stack if title]
                block_id = _stable_id(
                    "html", path, " > ".join(heading_path), str(len(blocks)), text
                )
                fragment = _serialize_node(child)
                blocks.append(
                    {
                        "id": block_id,
                        "index": len(blocks),
                        "type": "heading",
                        "heading": heading_path[-1] if heading_path else "",
                        "heading_path": heading_path,
                        "dom_path": path,
                        "quote": text,
                        "quote_excerpt": text[:240],
                        "html": fragment,
                        "srcdoc": _embed_srcdoc(fragment),
                        "height": _estimate_height(fragment),
                    }
                )
                continue
            if tag in {"table", "pre", "blockquote", "ul", "ol", "dl"}:
                flush_inline(parent_path or "root")
                text = _normalize_text(_collect_text(child))
                heading_path = [title for _lvl, title in heading_stack if title]
                block_type = {
                    "table": "table",
                    "pre": "code",
                    "blockquote": "blockquote",
                    "ul": "list",
                    "ol": "list",
                    "dl": "list",
                }.get(tag, tag)
                block_id = _stable_id(
                    "html", path, " > ".join(heading_path), str(len(blocks)), text
                )
                fragment = _serialize_node(child)
                blocks.append(
                    {
                        "id": block_id,
                        "index": len(blocks),
                        "type": block_type,
                        "heading": heading_path[-1] if heading_path else "",
                        "heading_path": heading_path,
                        "dom_path": path,
                        "quote": text,
                        "quote_excerpt": text[:240],
                        "html": fragment,
                        "srcdoc": _embed_srcdoc(fragment),
                        "height": _estimate_height(fragment),
                    }
                )
                continue
            if tag == "li":
                flush_inline(parent_path or "root")
                text = _normalize_text(_collect_text(child))
                heading_path = [title for _lvl, title in heading_stack if title]
                block_id = _stable_id(
                    "html", path, " > ".join(heading_path), str(len(blocks)), text
                )
                fragment = _serialize_node(child)
                blocks.append(
                    {
                        "id": block_id,
                        "index": len(blocks),
                        "type": "list",
                        "heading": heading_path[-1] if heading_path else "",
                        "heading_path": heading_path,
                        "dom_path": path,
                        "quote": text,
                        "quote_excerpt": text[:240],
                        "html": fragment,
                        "srcdoc": _embed_srcdoc(fragment),
                        "height": _estimate_height(fragment),
                    }
                )
                continue
            if tag == "p":
                flush_inline(parent_path or "root")
                text = _normalize_text(_collect_text(child))
                heading_path = [title for _lvl, title in heading_stack if title]
                block_id = _stable_id(
                    "html", path, " > ".join(heading_path), str(len(blocks)), text
                )
                fragment = _serialize_node(child)
                blocks.append(
                    {
                        "id": block_id,
                        "index": len(blocks),
                        "type": "paragraph",
                        "heading": heading_path[-1] if heading_path else "",
                        "heading_path": heading_path,
                        "dom_path": path,
                        "quote": text,
                        "quote_excerpt": text[:240],
                        "html": fragment,
                        "srcdoc": _embed_srcdoc(fragment),
                        "height": _estimate_height(fragment),
                    }
                )
                continue
            if tag == "hr":
                flush_inline(parent_path or "root")
                continue
            # Inline element (span/a/strong/em/br/code/...)
            pending_inline.append(child)
        flush_inline(parent_path or "root")

    walk(root, "")
    flush_inline("root")
    return {
        "kind": "html",
        "version_hash": version_hash,
        "blocks": blocks,
        "sanitized_html": sanitized_html,
    }


def _collect_text_node(node: _Node | str) -> str:
    if isinstance(node, str):
        return node
    return _collect_text(node)


def find_block(blocks: list[dict[str, Any]], block_id: str) -> dict[str, Any] | None:
    for block in blocks:
        if block.get("id") == block_id:
            return block
    return None


def pdf_block_id(page: int, quote: str) -> str:
    normalized = _normalize_text(quote)
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    return f"pdf-{page}-{digest[:16]}"
