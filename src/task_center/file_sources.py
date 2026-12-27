"""File-center plugin contribution declarations (issue #39).

The kernel owns the file center shell (recent / documents / browse, uploads,
preview, relative URLs and access checks).  Plugins contribute declarative file
sources, structured recent sections and (existing) per-file openers.

This module only defines the public value objects and normalization helpers;
:class:`task_center.plugin_runtime.PluginRuntime` owns registration, loaded
plugin filtering and unload cleanup.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

GROUP_ORDER: dict[str, int] = {
    "result": 10,
    "document": 20,
    "custom": 30,
    "raw": 90,
}
GROUP_TITLES: dict[str, str] = {
    "result": "结果",
    "document": "文档",
    "custom": "其他",
    "raw": "高级",
}
ALLOWED_GROUPS = frozenset(GROUP_ORDER)


class FileCenterContributionError(ValueError):
    """Raised when a plugin contributes an invalid file-center declaration."""


def _clean_identifier(value: Any, label: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise FileCenterContributionError(f"{label} 不能为空")
    if any(ord(char) < 32 for char in text) or "\\" in text or "/" in text:
        raise FileCenterContributionError(f"{label} 包含非法字符")
    return text


def normalize_base_path(value: Any) -> str:
    """Validate a root-relative base path used by a file source view."""

    text = str(value or "").strip()
    if not text:
        return ""
    if any(ord(char) < 32 for char in text) or "\\" in text:
        raise FileCenterContributionError("base_path 包含控制字符或反斜杠")
    if text.startswith("/"):
        raise FileCenterContributionError("base_path 必须是相对路径")
    parts: list[str] = []
    for part in text.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise FileCenterContributionError("base_path 不能包含上级目录")
        if part.startswith("."):
            raise FileCenterContributionError("base_path 不允许隐藏目录")
        parts.append(part)
    return "/".join(parts)


@dataclass(frozen=True)
class FileSourceView:
    id: str
    title: str
    description: str = ""
    group: str = "custom"
    base_path: str = ""
    include_in_recent: bool = False
    show_in_quick: bool = False
    order: int = 100
    icon: str = ""


@dataclass(frozen=True)
class FileSource:
    id: str
    root: str
    views: tuple[FileSourceView, ...]


@dataclass(frozen=True)
class RegisteredFileSource:
    plugin_id: str
    source: FileSource


@dataclass(frozen=True)
class FileCenterSection:
    plugin_id: str
    slot: str
    id: str
    title: str
    order: int
    provider: Callable[..., Any]


def _field(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


def normalize_file_source_view(raw: Any) -> FileSourceView:
    if raw is None:
        raise FileCenterContributionError("FileSourceView 不能为空")
    view_id = _clean_identifier(_field(raw, "id"), "FileSourceView.id")
    title = str(_field(raw, "title") or "").strip()
    if not title:
        raise FileCenterContributionError("FileSourceView.title 不能为空")
    group = str(_field(raw, "group") or "custom").strip().lower()
    if group not in ALLOWED_GROUPS:
        raise FileCenterContributionError(
            f"FileSourceView.group 必须是 {sorted(ALLOWED_GROUPS)} 之一"
        )
    order_raw = _field(raw, "order", 100)
    try:
        order = int(order_raw)
    except (TypeError, ValueError) as exc:
        raise FileCenterContributionError("FileSourceView.order 必须是整数") from exc
    return FileSourceView(
        id=view_id,
        title=title,
        description=str(_field(raw, "description") or "").strip(),
        group=group,
        base_path=normalize_base_path(_field(raw, "base_path")),
        include_in_recent=bool(_field(raw, "include_in_recent", False)),
        show_in_quick=bool(_field(raw, "show_in_quick", False)),
        order=order,
        icon=str(_field(raw, "icon") or "").strip(),
    )


def normalize_file_source(raw: Any) -> FileSource:
    if raw is None:
        raise FileCenterContributionError("FileSource 不能为空")
    source_id = _clean_identifier(_field(raw, "id"), "FileSource.id")
    root = str(_field(raw, "root") or "").strip()
    if not root:
        raise FileCenterContributionError("FileSource.root 不能为空")
    if any(ord(char) < 32 for char in root) or "\\" in root:
        raise FileCenterContributionError("FileSource.root 包含非法字符")
    raw_views = _field(raw, "views")
    if raw_views is None:
        raise FileCenterContributionError("FileSource.views 不能为空")
    if isinstance(raw_views, (str, bytes)) or not isinstance(raw_views, Iterable):
        raise FileCenterContributionError("FileSource.views 必须是列表")
    views = tuple(normalize_file_source_view(item) for item in raw_views)
    if not views:
        raise FileCenterContributionError("FileSource.views 至少需要一个视图")
    seen: set[str] = set()
    for view in views:
        if view.id in seen:
            raise FileCenterContributionError(f"FileSourceView.id 重复: {view.id}")
        seen.add(view.id)
    return FileSource(id=source_id, root=root, views=views)


def normalize_file_center_section(raw: Any) -> dict[str, Any]:
    if raw is None:
        raise FileCenterContributionError("FileCenterSection 不能为空")
    slot = str(_field(raw, "slot") or "recent").strip() or "recent"
    section_id = _clean_identifier(_field(raw, "id"), "FileCenterSection.id")
    title = str(_field(raw, "title") or "").strip()
    if not title:
        raise FileCenterContributionError("FileCenterSection.title 不能为空")
    provider = _field(raw, "provider")
    if not callable(provider):
        raise FileCenterContributionError("FileCenterSection.provider 必须可调用")
    try:
        order = int(_field(raw, "order", 100))
    except (TypeError, ValueError) as exc:
        raise FileCenterContributionError("FileCenterSection.order 必须是整数") from exc
    return {
        "slot": slot,
        "id": section_id,
        "title": title,
        "order": order,
        "provider": provider,
    }
