"""Kernel file-center aggregation: sources, recent sections and browsing.

Plugin contributions are registered through ``PluginContext`` and exposed by
``PluginRuntime``.  This module consumes those contributions without importing
any concrete plugin.  All access still goes through
:mod:`task_center.services.artifacts` (allowed roots, relative paths, realpath
containment, symlink checks and size limits).
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from task_center.config import Config
from task_center.file_sources import (
    GROUP_ORDER,
    GROUP_TITLES,
    FileSource,
    FileSourceView,
)
from task_center.services import artifacts, uploads

LOGGER = logging.getLogger(__name__)

MAX_SEARCH_ENTRIES = 500
MAX_RECENT_FILES = 8
MAX_SCAN_PER_SOURCE = 400
_COUNT_CACHE_TTL_SECONDS = 10.0
_COUNT_CACHE: dict[str, tuple[float, int]] = {}


@dataclass
class FileCenterContext:
    """Context passed to plugin-contributed section providers."""

    config: Config
    database: Any
    actor: Any
    owner_ids: list[str]
    upload_roots: tuple[Path, ...]


def _within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _join_rel(*parts: str) -> str:
    return "/".join(part.strip("/") for part in parts if part and part.strip("/"))


def _allowed_artifact_roots(config: Config) -> tuple[Path, ...]:
    return tuple(root.expanduser().resolve() for root in config.artifact_roots)


def _resolve_source_root(config: Config, raw_root: str) -> Path | None:
    path = Path(raw_root).expanduser()
    if not path.is_absolute():
        path = config.project_root / path
    try:
        resolved = path.resolve(strict=False)
    except OSError:
        return None
    allowed = _allowed_artifact_roots(config)
    if resolved not in allowed:
        return None
    return resolved


def _count_visible_files(root: Path, base_path: str) -> int:
    cache_key = f"{root}|{base_path}"
    now = time.monotonic()
    cached = _COUNT_CACHE.get(cache_key)
    if cached is not None and now - cached[0] < _COUNT_CACHE_TTL_SECONDS:
        return cached[1]
    target = root / base_path if base_path else root
    if not target.is_dir():
        _COUNT_CACHE[cache_key] = (now, 0)
        return 0
    count = 0
    stack = [target]
    while stack:
        directory = stack.pop()
        try:
            items = list(directory.iterdir())
        except OSError:
            continue
        for item in items:
            if item.name.startswith("."):
                continue
            try:
                resolved = item.resolve(strict=False)
            except OSError:
                continue
            if not _within(resolved, root):
                continue
            if item.is_dir():
                if not item.is_symlink():
                    stack.append(item)
                continue
            if item.is_file() and item.suffix.lower() in artifacts.PREVIEW_SUFFIXES:
                count += 1
    _COUNT_CACHE[cache_key] = (now, count)
    return count


def _source_entry(
    *,
    plugin_id: str,
    source: FileSource,
    view: FileSourceView,
    root: Path,
) -> dict[str, Any]:
    root_id = artifacts.root_id_for(root)
    key = f"{plugin_id}:{source.id}:{view.id}"
    return {
        "id": key,
        "plugin_id": plugin_id,
        "source_id": source.id,
        "view_id": view.id,
        "title": view.title,
        "description": view.description,
        "group": view.group,
        "group_title": GROUP_TITLES.get(view.group, "其他"),
        "base_path": view.base_path,
        "include_in_recent": view.include_in_recent,
        "show_in_quick": view.show_in_quick,
        "order": view.order,
        "icon": view.icon,
        "root": str(root),
        "root_name": root.name or str(root),
        "root_id": root_id,
        "href": artifacts.artifact_url("browse", root_id, view.base_path),
        "count": _count_visible_files(root, view.base_path),
        "is_plugin_source": True,
    }


def _generic_root_entry(root: Path) -> dict[str, Any]:
    root_id = artifacts.root_id_for(root)
    return {
        "id": f"root:{root_id}",
        "plugin_id": "kernel",
        "source_id": "local",
        "view_id": root_id,
        "title": root.name or "本地文件",
        "description": "本地文件目录",
        "group": "custom",
        "group_title": GROUP_TITLES["custom"],
        "base_path": "",
        "include_in_recent": False,
        "show_in_quick": True,
        "order": 100,
        "icon": "folder",
        "root": str(root),
        "root_name": root.name or str(root),
        "root_id": root_id,
        "href": artifacts.artifact_url("browse", root_id, ""),
        "count": _count_visible_files(root, ""),
        "is_plugin_source": False,
    }


def resolve_sources(config: Config, runtime: Any) -> tuple[list[dict[str, Any]], list[str]]:
    """Resolve registered plugin file sources + generic fallback roots."""

    warnings: list[str] = []
    sources: list[dict[str, Any]] = []
    covered: set[Path] = set()
    registrations = []
    if runtime is not None and hasattr(runtime, "file_sources"):
        try:
            registrations = list(runtime.file_sources())
        except Exception:  # pragma: no cover - defensive against bad plugin state
            registrations = []
    for registration in registrations:
        source = registration.source
        root = _resolve_source_root(config, source.root)
        if root is None:
            warnings.append(
                f"跳过文件源 {registration.plugin_id}:{source.id}："
                "root 不在允许的 artifacts.roots 内"
            )
            continue
        covered.add(root)
        if not root.is_dir():
            continue
        for view in source.views:
            if view.base_path and not (root / view.base_path).is_dir():
                # Keep the source visible even when its base directory is not
                # present yet (empty state / future output).
                pass
            sources.append(
                _source_entry(
                    plugin_id=registration.plugin_id,
                    source=source,
                    view=view,
                    root=root,
                )
            )
    for root in _allowed_artifact_roots(config):
        if root in covered or not root.is_dir():
            continue
        sources.append(_generic_root_entry(root))
    sources.sort(
        key=lambda item: (
            GROUP_ORDER.get(str(item.get("group")), 30),
            int(item.get("order") or 100),
            str(item.get("title") or "").casefold(),
            str(item.get("plugin_id") or ""),
        )
    )
    return sources, warnings


def source_groups(sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    groups: list[dict[str, Any]] = []
    for key in sorted(GROUP_ORDER, key=lambda value: GROUP_ORDER[value]):
        items = [item for item in sources if item.get("group") == key]
        if not items:
            continue
        groups.append({"key": key, "title": GROUP_TITLES.get(key, key), "sources": items})
    return groups


def active_source_for_path(
    sources: list[dict[str, Any]], root_id: str | None, path: str
) -> dict[str, Any] | None:
    if not root_id:
        return None
    matches: list[dict[str, Any]] = []
    for source in sources:
        if source.get("root_id") != root_id:
            continue
        base = str(source.get("base_path") or "")
        if not base or path == base or path.startswith(base + "/"):
            matches.append(source)
    if not matches:
        return None
    return max(matches, key=lambda item: len(str(item.get("base_path") or "")))


def _browse_url(root_id: str, relative: str) -> str:
    return artifacts.artifact_url("browse", root_id, relative)


def _decorate_entry(entry: dict[str, Any], root_id: str, *, base_path: str = "") -> dict[str, Any]:
    decorated = dict(entry)
    relative = str(entry.get("relative") or "")
    decorated["root_id"] = root_id
    decorated["browse_href"] = _browse_url(root_id, relative)
    decorated["view_href"] = artifacts.artifact_url("view", root_id, relative)
    decorated["download_href"] = artifacts.artifact_url("download", root_id, relative)
    if base_path and relative.startswith(base_path + "/"):
        decorated["display_path"] = relative[len(base_path) + 1 :]
    elif base_path and relative == base_path:
        decorated["display_path"] = ""
    else:
        decorated["display_path"] = relative
    return decorated


def _entry_type_group(entry: Mapping[str, Any]) -> str:
    suffix = str(entry.get("suffix") or "").lower()
    if suffix in {".md", ".markdown"}:
        return "markdown"
    if suffix in {".pdf", ".docx", ".xlsx", ".pptx"}:
        return "doc"
    if suffix in {".json", ".html", ".htm", ".csv", ".txt", ".xml", ".log"}:
        return "data"
    return "other"


def _matches_entry(entry: Mapping[str, Any], *, type_filter: str, time_filter: str) -> bool:
    if entry.get("kind") == "directory":
        return type_filter == "all" and time_filter == "all"
    if type_filter != "all" and _entry_type_group(entry) != type_filter:
        return False
    if time_filter != "all":
        raw_mtime = str(entry.get("mtime") or "")
        try:
            stamp = datetime.fromisoformat(raw_mtime.replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=UTC)
        except ValueError:
            return False
        now = datetime.now(UTC)
        days = 7 if time_filter == "7" else 30
        if now - stamp > timedelta(days=days):
            return False
    return True


def _sort_key_mtime(item: Mapping[str, Any]) -> str:
    return str(item.get("mtime") or "")


def _sort_key_name(item: Mapping[str, Any]) -> str:
    return str(item.get("name") or "").casefold()


def _sort_key_type(item: Mapping[str, Any]) -> tuple[str, str, str]:
    return (
        str(item.get("kind") or ""),
        str(item.get("suffix") or ""),
        str(item.get("name") or "").casefold(),
    )


def _sort_entries(entries: list[dict[str, Any]], sort: str, *, search: bool = False) -> None:
    key_fn: Callable[[Mapping[str, Any]], Any]
    if sort == "updated-desc":
        key_fn = _sort_key_mtime
        reverse = True
    elif sort == "updated-asc":
        key_fn = _sort_key_mtime
        reverse = False
    elif sort == "name-desc":
        key_fn = _sort_key_name
        reverse = True
    elif sort == "type":
        key_fn = _sort_key_type
        reverse = False
    else:
        key_fn = _sort_key_name
        reverse = False
    dirs = [item for item in entries if not search and item.get("kind") == "directory"]
    files = [item for item in entries if search or item.get("kind") != "directory"]
    dirs.sort(key=key_fn, reverse=reverse)
    files.sort(key=key_fn, reverse=reverse)
    entries[:] = dirs + files


def _search_entries(
    config: Config,
    root_id: str,
    base_path: str | None,
    upload_roots: tuple[Path, ...] | None,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    stack: list[str] = [base_path or ""]
    seen_dirs = 0
    while stack and len(results) < MAX_SEARCH_ENTRIES and seen_dirs < 120:
        relative = stack.pop()
        seen_dirs += 1
        try:
            data = artifacts.list_directory(
                config,
                relative or None,
                root_id=root_id,
                upload_roots=upload_roots,
            )
        except Exception:
            continue
        for entry in data.get("entries") or []:
            if entry.get("kind") == "directory":
                stack.append(str(entry.get("relative") or ""))
            elif entry.get("kind") == "file":
                results.append(entry)
                if len(results) >= MAX_SEARCH_ENTRIES:
                    break
    return results


def build_browse_view(
    config: Config,
    *,
    runtime: Any,
    root_id: str | None,
    path: str | None,
    query: str = "",
    type_filter: str = "all",
    time_filter: str = "all",
    sort: str = "updated-desc",
    upload_roots: tuple[Path, ...] | None = None,
) -> dict[str, Any]:
    """Build the generic file-browser view model for a root_id + relative path."""

    sources, warnings = resolve_sources(config, runtime)
    path_value = str(path or "").strip("/")
    if root_id is None:
        if sources:
            first = sources[0]
            root_id = str(first.get("root_id") or "")
            if not path_value:
                path_value = str(first.get("base_path") or "")
        else:
            return {
                "sources": [],
                "source_groups": [],
                "active_source": None,
                "root_id": "",
                "root_name": "",
                "relative": "",
                "path": "",
                "breadcrumbs": [],
                "parent_href": None,
                "entries": [],
                "warnings": warnings,
                "query": "",
                "filters": {
                    "type": type_filter,
                    "time": time_filter,
                    "sort": sort,
                },
                "is_search": False,
                "legacy": False,
            }
    active = active_source_for_path(sources, root_id, path_value)
    if not path_value and active is not None:
        path_value = str(active.get("base_path") or "")
        if not path_value:
            # A source with a root-level base path still starts at the root.
            path_value = ""
    base_path = str(active.get("base_path") or "") if active else ""
    result = artifacts.list_directory(
        config,
        path_value or None,
        root_id=root_id,
        upload_roots=upload_roots,
    )
    effective_relative = str(result.get("relative") or "")
    search = query.strip()
    if search:
        raw_entries = _search_entries(
            config,
            root_id,
            base_path or (effective_relative or None),
            upload_roots,
        )
        decorated = [
            _decorate_entry(entry, root_id, base_path=base_path)
            for entry in raw_entries
            if _matches_entry(entry, type_filter=type_filter, time_filter=time_filter)
            and (
                search.casefold() in str(entry.get("name") or "").casefold()
                or search.casefold() in str(entry.get("relative") or "").casefold()
            )
        ]
        _sort_entries(decorated, sort, search=True)
    else:
        raw_entries = list(result.get("entries") or [])
        if type_filter == "all" and time_filter == "all":
            decorated = [
                _decorate_entry(entry, root_id, base_path=base_path) for entry in raw_entries
            ]
        else:
            decorated = [
                _decorate_entry(entry, root_id, base_path=base_path)
                for entry in raw_entries
                if _matches_entry(entry, type_filter=type_filter, time_filter=time_filter)
            ]
        # Plugin sources keep the generic directory-first + chosen sort order.
        _sort_entries(decorated, sort)

    # Breadcrumbs: plugin sources start at their display base path; generic
    # roots / legacy absolute paths start at the physical root.
    crumbs: list[dict[str, str]] = []
    if active is not None:
        base = base_path
        crumbs.append(
            {
                "title": str(active.get("title") or active.get("root_name") or "根目录"),
                "href": _browse_url(root_id, base),
            }
        )
        tail = ""
        if effective_relative and effective_relative != base:
            if base and effective_relative.startswith(base + "/"):
                tail = effective_relative[len(base) + 1 :]
            elif not base:
                tail = effective_relative
        accumulated = base
        for part in [chunk for chunk in tail.split("/") if chunk]:
            accumulated = _join_rel(accumulated, part)
            crumbs.append({"title": part, "href": _browse_url(root_id, accumulated)})
    else:
        crumbs.append(
            {
                "title": str(result.get("root_name") or "根目录"),
                "href": _browse_url(root_id, ""),
            }
        )
        accumulated = ""
        for part in [chunk for chunk in effective_relative.split("/") if chunk]:
            accumulated = _join_rel(accumulated, part)
            crumbs.append({"title": part, "href": _browse_url(root_id, accumulated)})

    parent_href: str | None = None
    if active is not None:
        if effective_relative and effective_relative != base_path:
            if base_path and effective_relative.startswith(base_path + "/"):
                inner = effective_relative[len(base_path) + 1 :]
            else:
                inner = effective_relative
            parts = inner.split("/")
            parts.pop()
            parent_rel = _join_rel(base_path, *parts) if parts else base_path
            parent_href = _browse_url(root_id, parent_rel)
    else:
        parent = result.get("parent")
        if parent is not None:
            parent_href = _browse_url(root_id, str(parent))

    return {
        "sources": sources,
        "source_groups": source_groups(sources),
        "active_source": active,
        "root_id": root_id,
        "root_name": result.get("root_name") or "",
        "relative": effective_relative,
        "path": effective_relative,
        "breadcrumbs": crumbs,
        "parent_href": parent_href,
        "entries": decorated,
        "warnings": [*warnings, *[str(item) for item in result.get("warnings") or []]],
        "query": search,
        "filters": {
            "type": type_filter,
            "time": time_filter,
            "sort": sort,
        },
        "is_search": bool(search),
        "legacy": False,
    }


def build_legacy_browse_view(
    config: Config,
    *,
    runtime: Any,
    raw_path: str,
    query: str = "",
    type_filter: str = "all",
    time_filter: str = "all",
    sort: str = "updated-desc",
    upload_roots: tuple[Path, ...] | None = None,
) -> dict[str, Any]:
    """Compatibility browser view for legacy absolute ``/artifacts?path=...``."""

    sources, warnings = resolve_sources(config, runtime)
    result = artifacts.list_directory(config, raw_path, upload_roots=upload_roots)
    root_id = str(result["root_id"])
    relative = str(result.get("relative") or "")
    raw_entries = list(result.get("entries") or [])
    if query.strip():
        # Legacy absolute paths are still validated by the artifact service;
        # filter the loaded directory rather than crawling arbitrary paths.
        filtered = [
            entry
            for entry in raw_entries
            if query.strip().casefold() in str(entry.get("name") or "").casefold()
            and _matches_entry(entry, type_filter=type_filter, time_filter=time_filter)
        ]
    elif type_filter == "all" and time_filter == "all":
        filtered = raw_entries
    else:
        filtered = [
            entry
            for entry in raw_entries
            if _matches_entry(entry, type_filter=type_filter, time_filter=time_filter)
        ]
    entries = [_decorate_entry(entry, root_id, base_path="") for entry in filtered]
    _sort_entries(entries, sort)
    crumbs: list[dict[str, str]] = [
        {
            "title": str(result.get("root_name") or "根目录"),
            "href": _browse_url(root_id, ""),
        }
    ]
    accumulated = ""
    for part in [chunk for chunk in relative.split("/") if chunk]:
        accumulated = _join_rel(accumulated, part)
        crumbs.append({"title": part, "href": _browse_url(root_id, accumulated)})
    parent = result.get("parent")
    parent_href = _browse_url(root_id, str(parent)) if parent is not None else None
    return {
        "sources": sources,
        "source_groups": source_groups(sources),
        "active_source": active_source_for_path(sources, root_id, relative),
        "root_id": root_id,
        "root_name": result.get("root_name") or "",
        "relative": relative,
        "path": relative,
        "breadcrumbs": crumbs,
        "parent_href": parent_href,
        "entries": entries,
        "warnings": [*warnings, *[str(item) for item in result.get("warnings") or []]],
        "query": query.strip(),
        "filters": {"type": type_filter, "time": time_filter, "sort": sort},
        "is_search": False,
        "legacy": True,
    }


def _safe_internal_href(value: Any) -> str | None:
    href = str(value or "").strip()
    if not href.startswith("/") or href.startswith("//") or "\\" in href:
        return None
    if any(ord(char) < 32 for char in href):
        return None
    return href


def _convert_section_entry(
    config: Config, item: Mapping[str, Any], warnings: list[str], label: str
) -> dict[str, Any] | None:
    title = str(item.get("title") or "").strip()
    if not title:
        return None
    entry: dict[str, Any] = {
        "title": title,
        "summary": str(item.get("summary") or "").strip(),
        "meta": str(item.get("meta") or "").strip(),
        "mtime": item.get("mtime"),
        "size": item.get("size"),
        "size_text": item.get("size_text"),
    }
    artifact_path = item.get("artifact_path")
    action = str(item.get("action") or "view")
    if artifact_path:
        ref = artifacts.reference_for_path(config, str(artifact_path))
        if ref is None:
            warnings.append(f"{label} 区块引用了允许根之外的文件，已忽略")
            return None
        entry["href"] = artifacts.artifact_url(action, ref["root_id"], ref["relative"])
    else:
        href = _safe_internal_href(item.get("href"))
        if href is None:
            return None
        entry["href"] = href
    return entry


def _normalize_section(
    config: Config, raw: Any, *, fallback_title: str, warnings: list[str]
) -> dict[str, Any] | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        warnings.append(f"{fallback_title} 区块返回格式无效，已忽略")
        return None
    title = str(raw.get("title") or fallback_title).strip() or fallback_title
    entries: list[dict[str, Any]] = []
    for item in raw.get("entries") or []:
        if not isinstance(item, Mapping):
            continue
        converted = _convert_section_entry(config, item, warnings, title)
        if converted is not None:
            entries.append(converted)
    actions: list[dict[str, str]] = []
    for item in raw.get("actions") or []:
        if not isinstance(item, Mapping):
            continue
        action_title = str(item.get("title") or "").strip()
        if not action_title:
            continue
        artifact_path = item.get("artifact_path")
        action_href: str | None
        if artifact_path:
            ref = artifacts.reference_for_path(config, str(artifact_path))
            if ref is None:
                warnings.append(f"{title} 区块引用了允许根之外的目录，已忽略")
                continue
            action_href = artifacts.artifact_url(
                str(item.get("action") or "browse"), ref["root_id"], ref["relative"]
            )
        else:
            action_href = _safe_internal_href(item.get("href"))
            if action_href is None:
                continue
        actions.append({"title": action_title, "href": action_href})
    badges = [str(item) for item in (raw.get("badges") or []) if str(item).strip()]
    return {
        "title": title,
        "subtitle": str(raw.get("subtitle") or "").strip(),
        "warning": str(raw.get("warning") or "").strip(),
        "badges": badges,
        "entries": entries,
        "actions": actions,
    }


def _recent_source_files(
    config: Config,
    source: Mapping[str, Any],
    *,
    upload_roots: tuple[Path, ...] | None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    base_path = str(source.get("base_path") or "")
    collected: list[dict[str, Any]] = []
    stack: list[str] = [base_path]
    scanned = 0
    while stack and len(collected) < MAX_SCAN_PER_SOURCE and scanned < 80:
        relative = stack.pop()
        scanned += 1
        try:
            data = artifacts.list_directory(
                config,
                relative or None,
                root_id=str(source.get("root_id") or ""),
                upload_roots=upload_roots,
            )
        except Exception:
            continue
        for entry in data.get("entries") or []:
            if entry.get("kind") == "directory":
                stack.append(str(entry.get("relative") or ""))
            elif entry.get("kind") == "file":
                relative_path = str(entry.get("relative") or "")
                display_path = relative_path
                if base_path and relative_path.startswith(base_path + "/"):
                    display_path = relative_path[len(base_path) + 1 :]
                root_id = str(source.get("root_id") or "")
                collected.append(
                    {
                        "title": str(entry.get("name") or ""),
                        "name": str(entry.get("name") or ""),
                        "root_id": root_id,
                        "relative": relative_path,
                        "source_label": str(source.get("title") or ""),
                        "display_path": display_path,
                        "mtime": str(entry.get("mtime") or ""),
                        "size": entry.get("size"),
                        "suffix": entry.get("suffix") or "",
                        "is_markdown": (entry.get("suffix") or "").lower() in {".md", ".markdown"},
                        "href": artifacts.artifact_url("view", root_id, relative_path),
                        "kind": "file",
                    }
                )
                if len(collected) >= MAX_SCAN_PER_SOURCE:
                    break
    collected.sort(key=lambda item: item["mtime"], reverse=True)
    return collected[:limit]


async def recent_view(
    config: Config,
    runtime: Any,
    *,
    database: Any,
    actor: Any,
    owner_ids: list[str],
    legacy_admin_id: str,
    upload_roots: tuple[Path, ...],
) -> dict[str, Any]:
    """Build the default recent/overview tab (sections + recent files)."""

    sources, warnings = resolve_sources(config, runtime)
    quick_cards: list[dict[str, Any]] = []
    docs_count = 0
    try:
        docs_items = await asyncio.to_thread(
            uploads.list_uploads,
            config,
            owner_ids=[actor.id] if actor is not None else owner_ids,
            legacy_admin_id=legacy_admin_id,
        )
        docs_count = len(docs_items)
    except Exception:  # pragma: no cover - defensive
        docs_items = []
    for source in sources:
        if not source.get("show_in_quick"):
            continue
        quick_cards.append(
            {
                "title": source.get("title"),
                "description": source.get("description"),
                "count": source.get("count", 0),
                "href": source.get("href"),
                "group": source.get("group"),
                "icon": source.get("icon"),
                "is_plugin": source.get("is_plugin_source"),
            }
        )

    sections: list[dict[str, Any]] = []
    section_entries = []
    if runtime is not None and hasattr(runtime, "file_center_sections"):
        try:
            section_entries = list(runtime.file_center_sections("recent"))
        except Exception:  # pragma: no cover - defensive
            section_entries = []
    context = FileCenterContext(
        config=config,
        database=database,
        actor=actor,
        owner_ids=list(owner_ids),
        upload_roots=upload_roots,
    )
    for registered in section_entries:
        try:
            produced = registered.provider(context)
            if inspect.isawaitable(produced):
                produced = await produced
        except Exception as exc:  # pragma: no cover - failure isolation
            LOGGER.warning("file center 区块 %s 生成失败: %s", registered.id, exc)
            warnings.append(f"区块「{registered.title}」暂时不可用")
            continue
        normalized = _normalize_section(
            config,
            produced,
            fallback_title=registered.title,
            warnings=warnings,
        )
        if normalized is not None:
            normalized["id"] = f"{registered.plugin_id}:{registered.id}"
            normalized["plugin_id"] = registered.plugin_id
            sections.append(normalized)

    recent_files: list[dict[str, Any]] = []
    for item in docs_items:
        href = item.get("view_href") if item.get("is_markdown") else item.get("download_href")
        recent_files.append(
            {
                "title": str(item.get("name") or item.get("title") or ""),
                "name": str(item.get("name") or item.get("title") or ""),
                "root_id": str(item.get("root_id") or ""),
                "relative": str(item.get("relative") or ""),
                "source_label": "我的文档",
                "display_path": str(item.get("relative") or item.get("name") or ""),
                "mtime": str(item.get("mtime") or ""),
                "size": item.get("size"),
                "suffix": item.get("suffix") or "",
                "is_markdown": bool(item.get("is_markdown")),
                "href": str(href or ""),
                "kind": "file",
            }
        )
    for source in sources:
        if not source.get("include_in_recent"):
            continue
        recent_files.extend(
            _recent_source_files(config, source, upload_roots=upload_roots, limit=12)
        )
    recent_files.sort(key=lambda item: item["mtime"], reverse=True)
    recent_files = recent_files[:MAX_RECENT_FILES]
    if runtime is not None and hasattr(runtime, "artifact_opener_entries"):
        for item in recent_files:
            try:
                item["openers"] = runtime.artifact_opener_entries(item, kind="file")
            except Exception:  # pragma: no cover - defensive against bad openers
                item["openers"] = []

    groups = source_groups(sources)
    return {
        "sections": sections,
        "recent_files": recent_files,
        "quick_cards": quick_cards,
        "docs_count": docs_count,
        "sources": sources,
        "source_groups": groups,
        "warnings": warnings,
    }


def preview_neighbors(
    config: Config,
    artifact: Mapping[str, Any],
    *,
    upload_roots: tuple[Path, ...] | None = None,
) -> dict[str, Any]:
    """Compute previous/next file URLs within the same directory."""

    root_id = str(artifact.get("root_id") or "")
    relative = str(artifact.get("relative") or "")
    parent = artifact.get("parent")
    parent_path = str(parent or "")
    if not root_id or not relative:
        return {"prev": None, "next": None, "copy_url": ""}
    copy_url = artifacts.artifact_url("view", root_id, relative)
    try:
        data = artifacts.list_directory(
            config,
            parent_path or None,
            root_id=root_id,
            upload_roots=upload_roots,
        )
    except Exception:
        return {"prev": None, "next": None, "copy_url": copy_url}
    files = [entry for entry in data.get("entries") or [] if entry.get("kind") == "file"]
    index = next(
        (i for i, entry in enumerate(files) if str(entry.get("relative") or "") == relative),
        -1,
    )
    prev_item = files[index - 1] if index > 0 else None
    next_item = files[index + 1] if 0 <= index < len(files) - 1 else None

    def _neighbor(entry: Mapping[str, Any] | None) -> dict[str, str] | None:
        if entry is None:
            return None
        return {
            "name": str(entry.get("name") or ""),
            "href": artifacts.artifact_url("view", root_id, str(entry.get("relative") or "")),
        }

    return {"prev": _neighbor(prev_item), "next": _neighbor(next_item), "copy_url": copy_url}


def recent_quick_extra_upload_href() -> str:
    return "/uploads"
