"""Generic JSON -> image renderer used by the thin ``visuals`` plugin.

The renderer has **zero external dependencies** by default: the built-in
``svg`` engine generates a valid, escaped SVG document with pure Python.
The optional ``imagekit`` engine shells out to the external Node/imagekit tool
when configured (scene-spec pass-through is supported); missing Node/imagekit
produces a clear error without affecting the SVG engine.

This module knows nothing about weekly metrics/Garmin: the weekly data
visualization consumer plugin (``weekly-visuals``) builds its own imagekit
scenes via ``task_center.services.{visuals_scenes,weekly_visuals}``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import shutil
import subprocess
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

from task_center.config import Config, VisualsConfig
from task_center.services.redaction import redact_text
from task_center.timeutil import now_iso

MAX_DOCUMENT_BYTES = 256 * 1024
ENGINES = ("svg", "imagekit")
DEFAULT_ENGINE = "svg"
CACHE_FILENAME = ".cache.json"
GENERIC_DIR = "generic"
RENDER_TIMEOUT_SECONDS = 45.0
MAX_CARDS = 40
MAX_BARS = 60
MAX_ROWS = 80
MAX_TABLE_COLUMNS = 12
MAX_TABLE_ROWS = 200
IMAGE_SUFFIXES = (".png", ".svg", ".jpg", ".jpeg", ".webp")

SVG_WIDTH = 960
SVG_FONT_FAMILY = (
    "'Noto Sans CJK SC', 'Source Han Sans SC', 'PingFang SC', "
    "'Microsoft YaHei', 'WenQuanYi Micro Hei', sans-serif"
)
COLORS = {
    "bg": "#f7f8fa",
    "paper": "#ffffff",
    "border": "#d9dee7",
    "text": "#1f2937",
    "muted": "#6b7280",
    "accent": "#2563eb",
    "accent_soft": "#dbeafe",
    "bar": "#3b82f6",
    "bar_alt": "#10b981",
}


class VisualRenderError(ValueError):
    """Raised for invalid/oversized JSON documents or unsupported engines."""


@dataclass(frozen=True)
class RenderResult:
    engine: str
    input_hash: str = ""
    relpath: str = ""
    cached: bool = False
    error: str = ""

    @property
    def ok(self) -> bool:
        return not self.error

    @property
    def image_url(self) -> str:
        return f"/visuals/image/{self.relpath}" if self.relpath else ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "engine": self.engine,
            "input_hash": self.input_hash,
            "relpath": self.relpath,
            "image_url": self.image_url,
            "cached": self.cached,
            "error": self.error,
        }


def _clean_text(value: Any, *, limit: int = 300) -> str:
    text = "" if value is None else str(value)
    cleaned = "".join(ch if (ch >= " " or ch in "\t\n\r") else " " for ch in text)
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > limit:
        return cleaned[: limit - 1] + "…"
    return cleaned


def _require_text(value: Any, field: str, *, index: int | None = None) -> str:
    if not isinstance(value, str):
        location = f"{field}[{index}]" if index is not None else field
        raise VisualRenderError(f"{location} 必须是字符串")
    return value


def _scalar_text(value: Any, field: str, *, index: int | None = None) -> str:
    location = f"{field}[{index}]" if index is not None else field
    if isinstance(value, bool) or value is None:
        raise VisualRenderError(f"{location} 必须是字符串或数字")
    if isinstance(value, (str, int, float)):
        return _clean_text(value)
    raise VisualRenderError(f"{location} 必须是字符串或数字")


def _number(value: Any, field: str, *, index: int | None = None) -> float:
    location = f"{field}[{index}]" if index is not None else field
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise VisualRenderError(f"{location} 必须是数字")
    number = float(value)
    if not math.isfinite(number):
        raise VisualRenderError(f"{location} 必须是有限数字")
    return number


def validate_generic_document(document: Mapping[str, Any]) -> dict[str, Any]:
    """Validate/normalize the generic document schema (unknown fields ignored)."""

    if not isinstance(document, Mapping):
        raise VisualRenderError("JSON 文档顶层必须是对象")
    normalized: dict[str, Any] = {}
    for key in ("title", "subtitle", "footer"):
        raw = document.get(key)
        if raw is None:
            continue
        normalized[key] = _clean_text(_require_text(raw, key), limit=500 if key == "title" else 300)

    raw_cards = document.get("cards")
    if raw_cards is not None:
        if not isinstance(raw_cards, list):
            raise VisualRenderError("cards 必须是数组")
        if len(raw_cards) > MAX_CARDS:
            raise VisualRenderError(f"cards 数量不能超过 {MAX_CARDS}")
        cards: list[dict[str, str]] = []
        for index, item in enumerate(raw_cards):
            if not isinstance(item, Mapping):
                raise VisualRenderError(f"cards[{index}] 必须是对象")
            if "label" not in item or "value" not in item:
                raise VisualRenderError(f"cards[{index}] 需要 label 和 value")
            card: dict[str, str] = {
                "label": _clean_text(_scalar_text(item["label"], "cards", index=index), limit=80),
                "value": _clean_text(_scalar_text(item["value"], "cards", index=index), limit=80),
            }
            for optional in ("unit", "delta"):
                value = item.get(optional)
                if value is not None:
                    card[optional] = _clean_text(
                        _require_text(value, f"cards[{index}].{optional}"), limit=80
                    )
            cards.append(card)
        normalized["cards"] = cards

    raw_bars = document.get("bars")
    if raw_bars is not None:
        if not isinstance(raw_bars, list):
            raise VisualRenderError("bars 必须是数组")
        if len(raw_bars) > MAX_BARS:
            raise VisualRenderError(f"bars 数量不能超过 {MAX_BARS}")
        bars: list[dict[str, Any]] = []
        for index, item in enumerate(raw_bars):
            if not isinstance(item, Mapping):
                raise VisualRenderError(f"bars[{index}] 必须是对象")
            if "label" not in item or "value" not in item:
                raise VisualRenderError(f"bars[{index}] 需要 label 和 value")
            bar: dict[str, Any] = {
                "label": _clean_text(_scalar_text(item["label"], "bars", index=index), limit=80),
                "value": _number(item["value"], "bars", index=index),
            }
            unit = item.get("unit")
            if unit is not None:
                bar["unit"] = _clean_text(_require_text(unit, f"bars[{index}].unit"), limit=30)
            bars.append(bar)
        normalized["bars"] = bars

    raw_rows = document.get("rows")
    if raw_rows is not None:
        if not isinstance(raw_rows, list):
            raise VisualRenderError("rows 必须是数组")
        if len(raw_rows) > MAX_ROWS:
            raise VisualRenderError(f"rows 数量不能超过 {MAX_ROWS}")
        rows: list[dict[str, str]] = []
        for index, item in enumerate(raw_rows):
            if not isinstance(item, Mapping):
                raise VisualRenderError(f"rows[{index}] 必须是对象")
            if "label" not in item or "value" not in item:
                raise VisualRenderError(f"rows[{index}] 需要 label 和 value")
            row = {
                "label": _clean_text(_scalar_text(item["label"], "rows", index=index), limit=120),
                "value": _clean_text(_scalar_text(item["value"], "rows", index=index), limit=200),
            }
            note = item.get("note")
            if note is not None:
                row["note"] = _clean_text(_require_text(note, f"rows[{index}].note"), limit=120)
            rows.append(row)
        normalized["rows"] = rows

    raw_table = document.get("table")
    if raw_table is not None:
        if not isinstance(raw_table, Mapping):
            raise VisualRenderError("table 必须是对象（columns/rows）")
        columns_raw = raw_table.get("columns")
        rows_raw = raw_table.get("rows")
        if not isinstance(columns_raw, list) or not columns_raw:
            raise VisualRenderError("table.columns 必须是非空字符串数组")
        if len(columns_raw) > MAX_TABLE_COLUMNS:
            raise VisualRenderError(f"table.columns 不能超过 {MAX_TABLE_COLUMNS} 列")
        columns = [
            _clean_text(_require_text(column, "table.columns", index=index), limit=60)
            for index, column in enumerate(columns_raw)
        ]
        if not isinstance(rows_raw, list):
            raise VisualRenderError("table.rows 必须是数组")
        if len(rows_raw) > MAX_TABLE_ROWS:
            raise VisualRenderError(f"table.rows 不能超过 {MAX_TABLE_ROWS} 行")
        table_rows: list[list[str]] = []
        for index, raw_row in enumerate(rows_raw):
            if not isinstance(raw_row, list):
                raise VisualRenderError(f"table.rows[{index}] 必须是数组")
            if len(raw_row) > len(columns):
                raise VisualRenderError(
                    f"table.rows[{index}] 列数（{len(raw_row)}）超过 columns（{len(columns)}）"
                )
            cells = [
                _clean_text(
                    "" if cell is None else _scalar_text(cell, f"table.rows[{index}]", index=col),
                    limit=80,
                )
                for col, cell in enumerate(raw_row)
            ]
            cells.extend([""] * (len(columns) - len(cells)))
            table_rows.append(cells)
        normalized["table"] = {"columns": columns, "rows": table_rows}

    if not normalized or not any(
        normalized.get(key) not in (None, "", [], {})
        for key in ("title", "subtitle", "cards", "bars", "rows", "table", "footer")
    ):
        raise VisualRenderError(
            "JSON 文档为空或缺少可渲染字段（支持 title/subtitle/cards/bars/rows/table/footer）"
        )
    return normalized


def parse_document(raw: str | bytes) -> dict[str, Any]:
    """Safely parse and validate a JSON document with a size limit."""

    if isinstance(raw, bytes):
        if len(raw) > MAX_DOCUMENT_BYTES:
            raise VisualRenderError(f"JSON 文档过大（上限 {MAX_DOCUMENT_BYTES // 1024} KB）")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise VisualRenderError("JSON 文档不是有效的 UTF-8 文本") from exc
    elif isinstance(raw, str):
        if len(raw.encode("utf-8")) > MAX_DOCUMENT_BYTES:
            raise VisualRenderError(f"JSON 文档过大（上限 {MAX_DOCUMENT_BYTES // 1024} KB）")
        text = raw
    else:
        raise VisualRenderError("JSON 文档必须是文本或对象")
    if not text.strip():
        raise VisualRenderError("JSON 文档不能为空")
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise VisualRenderError(
            f"JSON 解析失败：第 {exc.lineno} 行第 {exc.colno} 列 {exc.msg}"
        ) from exc
    except (ValueError, TypeError) as exc:
        raise VisualRenderError(f"JSON 解析失败：{exc}") from exc
    if not isinstance(payload, dict):
        raise VisualRenderError("JSON 文档顶层必须是对象")
    return validate_generic_document(payload)


def canonical_document(document: Mapping[str, Any]) -> dict[str, Any]:
    return validate_generic_document(document)


def document_hash(document: Mapping[str, Any]) -> str:
    canonical = json.dumps(
        canonical_document(document),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def effective_visuals_config(
    config: Config, plugin_config: Mapping[str, Any] | None = None
) -> Config:
    """Merge optional ``[plugins.visuals]`` config over ``[visuals]`` settings.

    Compatibility: missing/empty plugin config keeps the legacy ``[visuals]``
    values unchanged (``engine`` defaults to ``svg``).
    """

    plugin = plugin_config or {}
    current = config.visuals
    raw_engine = str(plugin.get("engine") or current.engine or DEFAULT_ENGINE).strip().lower()
    engine = raw_engine if raw_engine in ENGINES else DEFAULT_ENGINE

    raw_imagekit = str(plugin.get("imagekit_path") or "").strip()
    if raw_imagekit:
        imagekit_path = Path(os.path.expanduser(raw_imagekit)).resolve()
    else:
        imagekit_path = current.imagekit_path

    raw_output = str(plugin.get("output_dir") or "").strip()
    if raw_output:
        candidate = Path(os.path.expanduser(raw_output))
        if not candidate.is_absolute():
            candidate = config.project_root / candidate
        output_dir = candidate.resolve()
    else:
        output_dir = current.output_dir
    return _replace_visuals(
        config,
        VisualsConfig(
            engine=engine,
            imagekit_path=imagekit_path,
            output_dir=output_dir,
        ),
    )


def _replace_visuals(config: Config, visuals: VisualsConfig) -> Config:
    from dataclasses import replace

    return replace(config, visuals=visuals)


def _resolve_output_dir(config: Config | None, output_dir: str | Path | None) -> Path:
    if output_dir is not None:
        return Path(output_dir).expanduser().resolve()
    if config is not None:
        return Path(config.visuals.output_dir).expanduser().resolve()
    return Path("output/visuals").resolve()


def _cache_path(directory: Path) -> Path:
    return directory / CACHE_FILENAME


def _read_cache(directory: Path) -> dict[str, Any]:
    path = _cache_path(directory)
    if not path.is_file():
        return {"version": 1, "renders": {}}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"version": 1, "renders": {}}
    if not isinstance(payload, dict) or not isinstance(payload.get("renders"), dict):
        return {"version": 1, "renders": {}}
    return payload


def _write_cache(directory: Path, payload: dict[str, Any]) -> None:
    path = _cache_path(directory)
    temp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    temp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    temp.replace(path)


def _update_cache(directory: Path, key: str, entry: dict[str, Any]) -> None:
    cache = _read_cache(directory)
    renders = cache.get("renders")
    if not isinstance(renders, dict):
        renders = {}
        cache["renders"] = renders
    renders[key] = entry
    _write_cache(directory, cache)


def _atomic_write_text(path: Path, content: str) -> None:
    temp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        temp.write_text(content, encoding="utf-8")
        temp.replace(path)
    finally:
        if temp.exists():
            temp.unlink(missing_ok=True)


# -- SVG engine ------------------------------------------------------------
def _svg_text(
    x: float,
    y: float,
    value: Any,
    *,
    size: int = 16,
    weight: str = "400",
    fill: str = COLORS["text"],
    anchor: str = "start",
) -> str:
    text = escape(_clean_text(value, limit=200))
    return (
        f'<text x="{x:.0f}" y="{y:.0f}" font-size="{size}" font-weight="{weight}" '
        f'fill="{fill}" text-anchor="{anchor}" font-family="{SVG_FONT_FAMILY}">{text}</text>'
    )


def render_svg_document(document: Mapping[str, Any]) -> str:
    """Render a validated generic document to a standalone SVG string."""

    doc = canonical_document(document)
    margin = 40
    content_width = SVG_WIDTH - margin * 2
    height = margin
    parts: list[str] = []

    title = doc.get("title", "")
    subtitle = doc.get("subtitle", "")
    if title:
        height += 56
    if subtitle:
        height += 30
    cards = doc.get("cards") or []
    bars = doc.get("bars") or []
    rows = doc.get("rows") or []
    table = doc.get("table")
    footer = doc.get("footer", "")
    if cards:
        rows_of_cards = (len(cards) + 2) // 3
        height += rows_of_cards * 108 + 20
    if bars:
        height += 28 + len(bars) * 40 + 20
    if rows:
        height += len(rows) * 34 + 16
    if table:
        height += 32 + (len(table.get("rows") or []) + 1) * 36 + 16
    if footer:
        height += 40
    height += margin

    y = margin
    if title:
        y += 38
        parts.append(_svg_text(margin, y, title, size=30, weight="700"))
    if subtitle:
        y += 28
        parts.append(_svg_text(margin, y, subtitle, size=16, fill=COLORS["muted"]))
    y += 18

    if cards:
        card_w = (content_width - 2 * 16) / 3
        card_h = 88
        for index, card in enumerate(cards):
            col = index % 3
            row = index // 3
            x = margin + col * (card_w + 16)
            card_y = y + row * 108
            parts.append(
                f'<rect x="{x:.0f}" y="{card_y:.0f}" width="{card_w:.0f}" height="{card_h}" '
                f'rx="12" fill="{COLORS["paper"]}" stroke="{COLORS["border"]}"/>'
            )
            parts.append(
                _svg_text(x + 16, card_y + 28, card.get("label", ""), size=13, fill=COLORS["muted"])
            )
            value_text = str(card.get("value", ""))
            if card.get("unit"):
                value_text = f"{value_text} {card['unit']}"
            parts.append(_svg_text(x + 16, card_y + 60, value_text, size=24, weight="700"))
            if card.get("delta"):
                parts.append(
                    _svg_text(
                        x + card_w - 16,
                        card_y + 60,
                        card["delta"],
                        size=13,
                        fill=COLORS["muted"],
                        anchor="end",
                    )
                )
        y += rows_of_cards * 108 + 20

    if bars:
        parts.append(_svg_text(margin, y + 16, "柱状数据", size=16, weight="600"))
        y += 28
        max_abs = max((abs(float(bar["value"])) for bar in bars), default=0.0) or 1.0
        label_width = 150
        track_x = margin + label_width
        track_w = content_width - label_width - 120
        for index, bar in enumerate(bars):
            bar_y = y + index * 40
            parts.append(_svg_text(margin, bar_y + 22, bar["label"], size=14))
            value = float(bar["value"])
            width = max(2.0, track_w * abs(value) / max_abs) if value != 0 else 0.0
            parts.append(
                f'<rect x="{track_x:.0f}" y="{bar_y + 6:.0f}" width="{track_w:.0f}" '
                f'height="22" rx="6" fill="{COLORS["accent_soft"]}"/>'
            )
            if width > 0:
                fill = COLORS["bar"] if value >= 0 else COLORS["bar_alt"]
                parts.append(
                    f'<rect x="{track_x:.0f}" y="{bar_y + 6:.0f}" width="{width:.1f}" '
                    f'height="22" rx="6" fill="{fill}"/>'
                )
            value_text = f"{_format_number(value)} {bar.get('unit', '')}".strip()
            parts.append(_svg_text(track_x + track_w + 12, bar_y + 22, value_text, size=13))
        y += len(bars) * 40 + 20

    if rows:
        for index, row in enumerate(rows):
            row_y = y + index * 34
            parts.append(
                f'<line x1="{margin}" y1="{row_y + 28:.0f}" x2="{margin + content_width}" '
                f'y2="{row_y + 28:.0f}" stroke="{COLORS["border"]}" stroke-width="1"/>'
            )
            parts.append(_svg_text(margin, row_y + 20, row["label"], size=14, fill=COLORS["muted"]))
            value_text = row["value"]
            if row.get("note"):
                value_text = f"{value_text} · {row['note']}"
            parts.append(
                _svg_text(margin + content_width, row_y + 20, value_text, size=14, anchor="end")
            )
        y += len(rows) * 34 + 16

    if table:
        columns: list[str] = table["columns"]
        table_rows: list[list[str]] = table["rows"]
        col_w = content_width / max(1, len(columns))
        header_y = y + 20
        parts.append(
            f'<rect x="{margin}" y="{y:.0f}" width="{content_width}" height="32" '
            f'rx="6" fill="{COLORS["accent_soft"]}"/>'
        )
        for col, column in enumerate(columns):
            parts.append(
                _svg_text(
                    margin + col * col_w + 8,
                    header_y,
                    column,
                    size=13,
                    weight="600",
                    fill=COLORS["accent"],
                )
            )
        y += 32
        for row_index, cells in enumerate(table_rows):
            row_y = y + row_index * 36
            parts.append(
                f'<line x1="{margin}" y1="{row_y + 36:.0f}" x2="{margin + content_width}" '
                f'y2="{row_y + 36:.0f}" stroke="{COLORS["border"]}" stroke-width="1"/>'
            )
            for col, cell in enumerate(cells):
                parts.append(_svg_text(margin + col * col_w + 8, row_y + 23, cell, size=13))
        y += (len(table_rows) + 1) * 36 + 16

    if footer:
        y += 26
        parts.append(_svg_text(margin, y, footer, size=12, fill=COLORS["muted"]))

    body = "\n  ".join(parts)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{SVG_WIDTH}" height="{height}" '
        f'viewBox="0 0 {SVG_WIDTH} {height}" role="img">\n'
        f'  <rect width="{SVG_WIDTH}" height="{height}" fill="{COLORS["bg"]}"/>\n'
        f'  <rect x="16" y="16" width="{SVG_WIDTH - 32}" height="{height - 32}" rx="16" '
        f'fill="{COLORS["paper"]}" stroke="{COLORS["border"]}"/>\n'
        f"  {body}\n"
        "</svg>\n"
    )


def _format_number(value: float) -> str:
    text = f"{value:.2f}".rstrip("0").rstrip(".")
    return text or "0"


# -- imagekit engine (optional) --------------------------------------------
def find_node() -> str | None:
    return shutil.which("node")


def imagekit_problem(config: Config) -> tuple[str | None, str]:
    base = config.visuals.imagekit_path
    if not base.is_dir():
        return None, f"imagekit 目录不存在：{base}"
    entry = base / "bin" / "imagekit.ts"
    if not entry.is_file():
        return None, f"未找到 imagekit 入口：{entry}"
    node = find_node()
    if not node:
        return None, "未找到 node 可执行文件，无法渲染图片（可改用 svg 引擎）。"
    return node, ""


def document_to_imagekit_scene(document: Mapping[str, Any], *, image_id: str) -> dict[str, Any]:
    """Convert a generic document to an imagekit scene spec."""

    doc = canonical_document(document)
    props: dict[str, Any] = {
        "kicker": "VISUAL",
        "title": doc.get("title") or "可视化",
        "subtitle": doc.get("subtitle") or "",
        "footer": doc.get("footer") or "",
        "cards": doc.get("cards") or [],
        "bars": doc.get("bars") or [],
        "rows": doc.get("rows") or [],
        "table": doc.get("table") or {},
    }
    return {
        "schemaVersion": "1",
        "id": image_id,
        "canvas": {"width": 1200, "height": 840, "background": "paper"},
        "theme": {"preset": "ink"},
        "meta": {"title": doc.get("title") or "可视化", "source": "SelfLoop visuals"},
        "composition": {"use": "generic", "props": props},
    }


def _render_imagekit(
    config: Config | None,
    document: Mapping[str, Any],
    *,
    output_dir: Path,
    generic_dir: Path,
    input_hash: str,
) -> RenderResult:
    engine = "imagekit"
    if config is None:
        return RenderResult(engine=engine, input_hash=input_hash, error="缺少 [visuals] 配置")
    node, problem = imagekit_problem(config)
    if problem:
        return RenderResult(engine=engine, input_hash=input_hash, error=problem)
    assert node is not None
    image_id = f"{input_hash[:16]}-imagekit"
    relpath = f"{GENERIC_DIR}/{image_id}.png"
    image_path = output_dir / relpath
    scene_path = generic_dir / f"{image_id}.scene.json"
    try:
        generic_dir.mkdir(parents=True, exist_ok=True)
        scene = document_to_imagekit_scene(document, image_id=image_id)
        scene_path.write_text(
            json.dumps(scene, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    except (OSError, VisualRenderError) as exc:
        return RenderResult(engine=engine, input_hash=input_hash, error=f"无法写入场景 JSON：{exc}")
    entrypoint = config.visuals.imagekit_path / "bin" / "imagekit.ts"
    try:
        completed = subprocess.run(
            [node, str(entrypoint), "render", str(scene_path), "--out", str(generic_dir)],
            cwd=str(config.visuals.imagekit_path),
            capture_output=True,
            timeout=RENDER_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return RenderResult(
            engine=engine,
            input_hash=input_hash,
            error=f"imagekit 渲染超时（>{int(RENDER_TIMEOUT_SECONDS)} 秒）。",
        )
    except FileNotFoundError:
        return RenderResult(
            engine=engine, input_hash=input_hash, error="无法启动 imagekit：node 或入口文件不存在。"
        )
    except OSError as exc:
        return RenderResult(engine=engine, input_hash=input_hash, error=f"无法启动 imagekit：{exc}")
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or b"").decode("utf-8", errors="replace")
        detail = detail.strip()[-800:] or "无输出"
        return RenderResult(
            engine=engine,
            input_hash=input_hash,
            error=redact_text(f"imagekit 渲染失败（退出码 {completed.returncode}）：{detail}"),
        )
    if not image_path.is_file():
        return RenderResult(
            engine=engine, input_hash=input_hash, error="imagekit 已退出，但没有生成 PNG。"
        )
    return RenderResult(engine=engine, input_hash=input_hash, relpath=relpath)


def render_generic(
    document: Mapping[str, Any] | str | bytes,
    engine: str = DEFAULT_ENGINE,
    config: Config | None = None,
    output_dir: str | Path | None = None,
    *,
    force: bool = False,
) -> RenderResult:
    """Render a generic JSON document to a cached SVG/PNG image.

    ``document`` may be a mapping, JSON text or UTF-8 bytes.  Invalid/oversized
    documents, unsupported engines and missing external imagekit return a
    failure :class:`RenderResult` instead of raising.
    """

    requested = (engine or "").strip().lower()
    if not requested:
        requested = (config.visuals.engine if config is not None else "") or DEFAULT_ENGINE
    if requested not in ENGINES:
        return RenderResult(
            engine=requested,
            error=f"不支持的渲染引擎：{requested}（支持 {', '.join(ENGINES)}）",
        )
    try:
        if isinstance(document, Mapping):
            doc = canonical_document(document)
        else:
            doc = parse_document(document)
    except VisualRenderError as exc:
        return RenderResult(engine=requested, error=str(exc))
    input_hash = document_hash(doc)
    out_dir = _resolve_output_dir(config, output_dir)
    generic_dir = out_dir / GENERIC_DIR
    key = f"{input_hash}:{requested}"
    try:
        generic_dir.mkdir(parents=True, exist_ok=True)
        cache = _read_cache(generic_dir)
    except OSError as exc:
        return RenderResult(
            engine=requested, input_hash=input_hash, error=f"无法写入输出目录：{exc}"
        )
    renders = cache.get("renders")
    entry = renders.get(key) if isinstance(renders, dict) else None
    if isinstance(entry, dict):
        cached_relpath = str(entry.get("relpath") or "")
        if (
            not force
            and entry.get("hash") == input_hash
            and cached_relpath
            and (out_dir / cached_relpath).is_file()
        ):
            return RenderResult(
                engine=requested,
                input_hash=input_hash,
                relpath=cached_relpath,
                cached=True,
            )

    try:
        if requested == "svg":
            relpath = f"{GENERIC_DIR}/{input_hash}-svg.svg"
            target = out_dir / relpath
            svg = render_svg_document(doc)
            _atomic_write_text(target, svg)
            result = RenderResult(engine=requested, input_hash=input_hash, relpath=relpath)
        else:
            result = _render_imagekit(
                config,
                doc,
                output_dir=out_dir,
                generic_dir=generic_dir,
                input_hash=input_hash,
            )
        if not result.ok:
            return result
        _update_cache(
            generic_dir,
            key,
            {
                "hash": input_hash,
                "engine": requested,
                "relpath": result.relpath,
                "rendered_at": now_iso(),
                "title": doc.get("title", ""),
            },
        )
        return result
    except (OSError, VisualRenderError) as exc:
        return RenderResult(
            engine=requested,
            input_hash=input_hash,
            error=f"渲染失败：{exc}",
        )


async def render_generic_async(
    document: Mapping[str, Any] | str | bytes,
    engine: str = DEFAULT_ENGINE,
    config: Config | None = None,
    output_dir: str | Path | None = None,
    *,
    force: bool = False,
) -> RenderResult:
    """Async wrapper so FastAPI routes do not block on file/subprocess I/O."""

    return await asyncio.to_thread(
        render_generic,
        document,
        engine,
        config,
        output_dir,
        force=force,
    )


# -- listing / source document helpers -------------------------------------
def list_render_files(
    config: Config | None = None,
    output_dir: str | Path | None = None,
    *,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """List cached image files under the visuals output directory."""

    root = _resolve_output_dir(config, output_dir)
    if not root.is_dir():
        return []
    entries: list[tuple[float, dict[str, Any]]] = []
    try:
        for path in root.rglob("*"):
            if not path.is_file():
                continue
            try:
                relative = path.relative_to(root)
            except ValueError:
                continue
            if any(part.startswith(".") for part in relative.parts):
                continue
            if path.suffix.lower() not in IMAGE_SUFFIXES:
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            entries.append(
                (
                    stat.st_mtime,
                    {
                        "relpath": relative.as_posix(),
                        "name": path.name,
                        "suffix": path.suffix.lower(),
                        "size": stat.st_size,
                        "mtime": datetime.fromtimestamp(stat.st_mtime).isoformat(
                            timespec="seconds"
                        ),
                    },
                )
            )
    except OSError:
        return []
    entries.sort(key=lambda item: item[0], reverse=True)
    return [entry for _mtime, entry in entries[:limit]]


def list_source_documents(data_dir: str | Path) -> list[dict[str, Any]]:
    """List ``<data_dir>/visuals/*.json`` documents selectable on the page."""

    directory = Path(data_dir) / "visuals"
    if not directory.is_dir():
        return []
    documents: list[dict[str, Any]] = []
    try:
        for path in sorted(directory.glob("*.json")):
            if not path.is_file() or path.name.startswith("."):
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            documents.append(
                {
                    "name": path.name,
                    "size": stat.st_size,
                    "mtime": datetime.fromtimestamp(stat.st_mtime).isoformat(timespec="seconds"),
                }
            )
    except OSError:
        return []
    return documents


def read_source_document(data_dir: str | Path, name: str) -> str:
    """Safely read one ``<data_dir>/visuals/<name>.json`` document."""

    clean = (name or "").strip()
    if not clean or clean != Path(clean).name or "/" in clean or "\\" in clean:
        raise VisualRenderError("无效的 JSON 文件名")
    if not clean.lower().endswith(".json"):
        raise VisualRenderError("只能选择 .json 文档")
    directory = (Path(data_dir) / "visuals").resolve()
    candidate = (directory / clean).resolve()
    try:
        candidate.relative_to(directory)
    except ValueError as exc:
        raise VisualRenderError("无效的 JSON 文件名") from exc
    if not candidate.is_file():
        raise VisualRenderError(f"找不到 JSON 文档：{clean}")
    try:
        size = candidate.stat().st_size
    except OSError as exc:
        raise VisualRenderError(f"无法读取 JSON 文档：{exc}") from exc
    if size > MAX_DOCUMENT_BYTES:
        raise VisualRenderError(f"JSON 文档过大（上限 {MAX_DOCUMENT_BYTES // 1024} KB）")
    try:
        return candidate.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise VisualRenderError(f"无法读取 JSON 文档：{exc}") from exc


def sample_document() -> dict[str, Any]:
    return {
        "title": "SelfLoop 通用可视化",
        "subtitle": "任意 JSON 文档 → SVG / PNG 预览",
        "cards": [
            {"label": "本周完成", "value": "12", "unit": "项", "delta": "+3"},
            {"label": "平均耗时", "value": "2.4", "unit": "h"},
            {"label": "专注天数", "value": "5", "unit": "天"},
        ],
        "bars": [
            {"label": "计划", "value": 18, "unit": "项"},
            {"label": "执行", "value": 12, "unit": "项"},
            {"label": "复盘", "value": 9, "unit": "项"},
        ],
        "rows": [
            {"label": "数据来源", "value": "示例 JSON", "note": "可替换为上传或选择文件"},
            {"label": "渲染引擎", "value": "svg（默认，零外部依赖）"},
        ],
        "table": {
            "columns": ["阶段", "数量", "占比"],
            "rows": [["计划", 18, "100%"], ["执行", 12, "67%"]],
        },
        "footer": "来源：SelfLoop visuals · 纯 Python SVG 渲染",
    }


def sample_json() -> str:
    return json.dumps(sample_document(), ensure_ascii=False, indent=2)
