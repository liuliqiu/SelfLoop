"""Sidebar navigation preferences and command-palette item building (#15/#16).

Navigation state is global (admin preference) stored under the optional
``nav`` key of ``<data_dir>/plugins-state.json``::

    {"plugins": {...}, "configs": {...}, "nav": {"hidden": ["/periods"], "order": ["/agents", "/"]}}

Hiding a navigation entry only removes it from the sidebar (and from the
command palette); the page, plugin routes, API, CLI and settings tab keep
working.  Core ``/settings`` is fixed and always rendered for admins.
"""

from __future__ import annotations

from typing import Any

from task_center.config import read_nav_preferences

PERIOD_PAGES = {"periods", "periods_calendar", "periods_catchup", "planner", "summaries"}

CORE_NAV_ITEMS: tuple[dict[str, Any], ...] = (
    {
        "href": "/",
        "title": "概览",
        "short": "概览",
        "pages": ("dashboard",),
        "group": "核心",
    },
    {
        "href": "/agents",
        "title": "智能体",
        "short": "智能体",
        "pages": ("agents", "requests", "deliveries", "capture"),
        "group": "核心",
    },
    {
        "href": "/artifacts",
        "title": "文件中心",
        "short": "文件",
        "pages": ("artifacts", "uploads"),
        "group": "核心",
    },
)

SETTINGS_NAV_ITEM: dict[str, Any] = {
    "href": "/settings",
    "title": "设置",
    "short": "设置",
    "pages": ("settings",),
    "group": "核心",
    "fixed": True,
}

SETTINGS_TAB_ITEMS: tuple[dict[str, Any], ...] = (
    {"href": "/settings", "title": "设置", "keywords": "settings 设置中心"},
    {"href": "/settings/plugins", "title": "插件管理", "keywords": "plugins 插件 启停"},
    {"href": "/settings/accounts", "title": "账号管理", "keywords": "accounts 账号 token 用户"},
    {"href": "/settings/config", "title": "插件配置", "keywords": "config 配置 设置"},
    {"href": "/settings/models", "title": "模型配置", "keywords": "models 模型 ai 预算"},
    {"href": "/settings/nav", "title": "导航管理", "keywords": "nav 导航 侧边栏 排序"},
)


def _data_dir(state: Any) -> Any:
    config = getattr(state, "config", None)
    return getattr(config, "data_dir", None) if config is not None else None


def nav_preferences(state: Any) -> dict[str, list[str]]:
    """Read navigation preferences (empty lists mean show all by default)."""

    data_dir = _data_dir(state)
    if data_dir is None:
        return {"hidden": [], "order": []}
    try:
        return read_nav_preferences(data_dir)
    except Exception:  # pragma: no cover - defensive
        return {"hidden": [], "order": []}


def _plugin_display_name(state: Any, plugin_id: str | None) -> str:
    if not plugin_id:
        return "插件"
    runtime = getattr(state, "plugin_runtime", None)
    if runtime is not None:
        try:
            record = runtime.get(plugin_id)
            if record is not None and record.manifest is not None:
                return str(record.manifest.name or plugin_id)
        except Exception:  # pragma: no cover - defensive
            pass
    return str(plugin_id)


def _raw_plugin_entries(state: Any) -> list[dict[str, Any]]:
    runtime = getattr(state, "plugin_runtime", None)
    if runtime is None:
        return []
    try:
        entries: list[dict[str, Any]] = runtime.ui_slot_entries("nav")
    except Exception:  # pragma: no cover - defensive
        return []
    return entries


def _sort_by_preferences(
    items: list[dict[str, Any]], prefs: dict[str, list[str]]
) -> list[dict[str, Any]]:
    order = prefs.get("order") or []
    order_index = {href: index for index, href in enumerate(order)}
    indexed = list(enumerate(items))
    indexed.sort(
        key=lambda pair: (
            (0, order_index[pair[1].get("key", "")])
            if pair[1].get("key", "") in order_index
            else (1, pair[0])
        )
    )
    return [item for _index, item in indexed]


def _entry_key(item: dict[str, Any]) -> str:
    href = str(item.get("href") or "").strip()
    if href:
        return href
    title = str(item.get("title") or "").strip()
    plugin_id = str(item.get("plugin_id") or "").strip()
    return f"plugin:{plugin_id}:{title}"


def _default_entries(state: Any) -> list[dict[str, Any]]:
    """Core (non-fixed) + plugin nav entries in default sidebar order."""

    items: list[dict[str, Any]] = []
    for core in CORE_NAV_ITEMS:
        items.append(
            {
                "key": core["href"],
                "href": core["href"],
                "title": core["title"],
                "short": core["short"],
                "pages": tuple(core.get("pages", ())),
                "group": core["group"],
                "kind": "core",
                "plugin_id": None,
            }
        )
    for entry in _raw_plugin_entries(state):
        href = str(entry.get("href") or "").strip()
        title = str(entry.get("title") or "").strip() or _plugin_display_name(
            state, entry.get("plugin_id")
        )
        plugin_id = entry.get("plugin_id")
        items.append(
            {
                "key": href or _entry_key(entry),
                "href": href,
                "title": title,
                "short": title,
                "group": _plugin_display_name(state, plugin_id),
                "kind": "plugin",
                "plugin_id": plugin_id,
                "entry": dict(entry),
            }
        )
    return items


def _is_active(item: dict[str, Any], page: str | None) -> bool:
    if not page:
        return False
    pages = item.get("pages") or ()
    if pages:
        return page in pages
    href = str(item.get("href") or "")
    if href and href == "/" + page:
        return True
    return bool(href == "/periods" and page in PERIOD_PAGES)


def effective_nav(state: Any, actor: Any, page: str | None) -> dict[str, Any]:
    """Compute sidebar entries and filtered plugin nav entries for a page."""

    prefs = nav_preferences(state)
    hidden = set(prefs.get("hidden") or [])
    entries = _default_entries(state)
    ordered = _sort_by_preferences(entries, prefs)
    visible = [item for item in ordered if item.get("key") not in hidden and item["href"]]
    sidebar: list[dict[str, Any]] = [
        {
            "href": item["href"],
            "title": item["title"],
            "short": item["short"],
            "active": _is_active(item, page),
        }
        for item in visible
    ]
    plugin_filtered: list[dict[str, Any]] = []
    for item in visible:
        if item["kind"] != "plugin":
            continue
        entry = dict(item["entry"])
        entry["href"] = item["href"]
        entry["title"] = item["title"]
        plugin_filtered.append(entry)
    if actor is not None and getattr(actor, "is_admin", False):
        sidebar.append(
            {
                "href": SETTINGS_NAV_ITEM["href"],
                "title": SETTINGS_NAV_ITEM["title"],
                "short": SETTINGS_NAV_ITEM["short"],
                "active": _is_active(SETTINGS_NAV_ITEM, page),
            }
        )
    return {
        "sidebar_nav": sidebar,
        "plugin_nav_entries": plugin_filtered,
        "nav_preferences": prefs,
    }


def nav_management_items(state: Any) -> list[dict[str, Any]]:
    """All configurable nav entries (including hidden ones) for settings UI."""

    prefs = nav_preferences(state)
    hidden = set(prefs.get("hidden") or [])
    ordered = _sort_by_preferences(_default_entries(state), prefs)
    rows: list[dict[str, Any]] = []
    for item in ordered:
        rows.append(
            {
                "key": item["key"],
                "href": item["href"],
                "title": item["title"],
                "group": item["group"],
                "plugin_id": item["plugin_id"],
                "kind": item["kind"],
                "hidden": item["key"] in hidden,
                "fixed": False,
            }
        )
    rows.append(
        {
            "key": SETTINGS_NAV_ITEM["href"],
            "href": SETTINGS_NAV_ITEM["href"],
            "title": SETTINGS_NAV_ITEM["title"],
            "group": SETTINGS_NAV_ITEM["group"],
            "plugin_id": None,
            "kind": "core",
            "hidden": False,
            "fixed": True,
        }
    )
    return rows


def build_palette_items(state: Any, actor: Any) -> list[dict[str, Any]]:
    """Build ``/api/v1/nav`` command palette items for the current user."""

    prefs = nav_preferences(state)
    hidden = set(prefs.get("hidden") or [])
    is_admin = bool(actor is not None and getattr(actor, "is_admin", False))
    items: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(
        title: str,
        href: str,
        group: str,
        keywords: str = "",
        kind: str = "page",
        *,
        filter_hidden: bool = True,
    ) -> None:
        if not title or not href:
            return
        if filter_hidden and href in hidden:
            return
        if href in seen:
            return
        seen.add(href)
        items.append(
            {
                "title": title,
                "href": href,
                "group": group,
                "keywords": keywords,
                "kind": kind,
            }
        )

    # 1. Core pages.
    add("概览", "/", "核心", "dashboard home overview 首页 仪表盘", "page")
    add("智能体", "/agents", "核心", "agents ai spaces 智能体 空间", "page")
    add("请求", "/requests", "核心", "requests 请求 指令", "page")
    add("投递", "/deliveries", "核心", "deliveries copies 投递 副本", "page")
    add("文件中心", "/artifacts", "核心", "artifacts files 文件 结果", "page")
    add("上传文档", "/uploads", "核心", "uploads 上传 markdown", "page")

    # 2. Enabled plugin nav entries (filtered by nav preferences).
    for entry in effective_nav(state, None, None)["plugin_nav_entries"]:
        href = str(entry.get("href") or "").strip()
        title = str(entry.get("title") or "").strip() or href
        plugin_id = str(entry.get("plugin_id") or "")
        plugin_name = _plugin_display_name(state, plugin_id)
        add(
            title,
            href,
            "插件",
            f"{plugin_id} {plugin_name} plugin 插件".strip(),
            "plugin_page",
        )

    # 3. Discovered plugins (admin only: links to plugin settings pages).
    runtime = getattr(state, "plugin_runtime", None)
    if is_admin and runtime is not None:
        try:
            records = runtime.list()
            cli_commands = runtime.cli_commands()
        except Exception:  # pragma: no cover - defensive
            records = []
            cli_commands = {}
        commands_by_plugin: dict[str, list[str]] = {}
        for name, entry in cli_commands.items():
            plugin_id = str(entry.get("plugin_id") or "")
            commands_by_plugin.setdefault(plugin_id, []).append(name)
        for record in records:
            manifest = record.manifest
            plugin_name = (
                str(manifest.name) if manifest is not None and manifest.name else str(record.id)
            )
            description = str(manifest.description) if manifest is not None else ""
            commands = " ".join(sorted(commands_by_plugin.get(record.id, [])))
            keywords = " ".join(
                part
                for part in (
                    record.id,
                    description,
                    commands,
                    "plugin 插件",
                    "已启用" if record.enabled else "已禁用",
                )
                if part
            )
            add(
                plugin_name,
                f"/settings/plugins/{record.id}",
                "插件",
                keywords,
                "plugin",
                filter_hidden=False,
            )

    # 4. Settings tabs (admin only).
    if is_admin:
        for tab in SETTINGS_TAB_ITEMS:
            add(
                tab["title"],
                tab["href"],
                "设置",
                f"{tab['keywords']} settings 设置",
                "settings",
                filter_hidden=False,
            )
        for entry in _settings_section_entries(state):
            href = str(entry.get("href") or "").strip()
            title = str(entry.get("title") or "").strip()
            plugin_id = str(entry.get("plugin_id") or "")
            plugin_name = _plugin_display_name(state, plugin_id)
            add(
                title,
                href,
                "设置",
                f"settings 设置 {plugin_id} {plugin_name}",
                "settings",
                filter_hidden=False,
            )

    return items


def _settings_section_entries(state: Any) -> list[dict[str, Any]]:
    runtime = getattr(state, "plugin_runtime", None)
    if runtime is None:
        return []
    try:
        entries: list[dict[str, Any]] = runtime.ui_slot_entries("settings_section")
    except Exception:  # pragma: no cover - defensive
        return []
    return entries
