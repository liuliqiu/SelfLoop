"""Real plugin runtime: loading, lifecycle, contribution points, migrations.

This module executes trusted in-process Python plugin code discovered by
:class:`task_center.plugins.PluginRegistry`.  There is **no sandbox**: plugins
are trusted code.  Every plugin failure (bad module, failed ``register(ctx)``,
failed migration recording, failed subscriber) is isolated and recorded so it
never prevents other plugins or the kernel service from starting.

Lifecycle contract
------------------

A plugin entrypoint resolves to one of:

* a module exposing ``register(ctx)`` (module-level function) and optional
  ``unload()`` / ``shutdown()``;
* a class ``Plugin`` instantiated with no arguments exposing ``register(ctx)``
  and optional ``unload()`` / ``shutdown()``;
* a plain instance exposing the same methods;
* a callable ``register(ctx)``.

``PluginContext`` exposes contribution APIs: job handlers, review section
providers, CLI commands, API routers/routes, UI slots, event subscriptions and
migration declarations.  All contributions are owned by the plugin id and are
revoked when the plugin is disabled/unloaded.
"""

from __future__ import annotations

import asyncio
import builtins
import contextlib
import importlib
import importlib.metadata
import importlib.util
import inspect
import logging
import sys
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from task_center import jobs, material_sources, review_sections
from task_center.config import Config, read_plugin_configs, read_plugin_state
from task_center.file_sources import (
    FileCenterContributionError,
    FileCenterSection,
    RegisteredFileSource,
    normalize_file_center_section,
    normalize_file_source,
)
from task_center.plugins import (
    ENTRY_POINT_GROUP,
    STATUS_DISABLED,
    STATUS_ENABLED,
    STATUS_ERROR,
    PluginManifest,
    PluginRecord,
    PluginRegistry,
    is_plugin_enabled,
    parse_requirement,
    set_plugin_enabled,
    set_plugins_enabled,
)
from task_center.services.events import EventBus, get_event_bus

LOGGER = logging.getLogger(__name__)

UI_SLOT_NAV = "nav"


class PluginLoadError(RuntimeError):
    """Raised when plugin code cannot be imported or initialized."""


class PluginRegistrationError(RuntimeError):
    """Raised when a plugin registers a conflicting contribution."""


class PluginNotFoundError(KeyError):
    """Raised when a plugin id is not present in the discovery registry."""


class PluginActionError(RuntimeError):
    """Raised when an enable/disable action cannot be satisfied."""


@dataclass
class MigrationDeclaration:
    plugin_id: str
    version: str
    note: str = ""


@dataclass
class ArtifactOpener:
    """Plugin-contributed action shown for matching files in the file center.

    ``suffixes`` are normalized lowercase with a leading dot.  ``url_builder``
    receives the artifact mapping (entry or read metadata) and returns an
    in-app URL (starting with ``/``).  ``plugin_id`` is injected by the
    runtime so plugins cannot spoof ownership.
    """

    plugin_id: str
    title: str
    suffixes: tuple[str, ...]
    url_builder: Callable[[Mapping[str, Any]], str]

    def matches(self, suffix: str) -> bool:
        return suffix.lower() in self.suffixes

    def to_dict(self, artifact: Mapping[str, Any]) -> dict[str, str]:
        href = str(self.url_builder(dict(artifact)) or "").strip()
        if not href.startswith("/") or href.startswith("//") or "\\" in href:
            raise ValueError("artifact opener URL 必须以 / 开头")
        if any(ord(char) < 32 for char in href):
            raise ValueError("artifact opener URL 不能包含控制字符")
        return {"plugin_id": self.plugin_id, "title": self.title, "href": href}


class MigrationRegistry:
    """Per-plugin migration declaration helper exposed on ``PluginContext``."""

    def __init__(self, runtime: PluginRuntime, plugin_id: str) -> None:
        self._runtime = runtime
        self._plugin_id = plugin_id

    def register(self, version: str, note: str = "") -> None:
        self._runtime.declare_migration(self._plugin_id, version, note)

    def declared(self) -> list[MigrationDeclaration]:
        return list(self._runtime.declared_migrations(self._plugin_id))


@dataclass
class LoadedPlugin:
    """Bookkeeping for one loaded plugin and its revocable contributions."""

    plugin_id: str
    manifest: PluginManifest
    instance: Any = None
    cleanup: list[Callable[[], None]] = field(default_factory=list)
    cli_commands: list[str] = field(default_factory=list)
    ai_tools: list[str] = field(default_factory=list)
    prompts: list[str] = field(default_factory=list)
    migrations: list[MigrationDeclaration] = field(default_factory=list)


class PluginContext:
    """Context handed to ``register(ctx)`` of every enabled plugin."""

    def __init__(self, runtime: PluginRuntime, manifest: PluginManifest) -> None:
        self._runtime = runtime
        self.plugin_id = manifest.id
        self.manifest = manifest
        self.registry = runtime.registry
        self.app_config = runtime.config
        self.config: dict[str, Any] = dict(runtime.config.plugins.configs.get(manifest.id, {}))
        self.event_bus: EventBus = get_event_bus()
        self.migrations = MigrationRegistry(runtime, manifest.id)

    @property
    def db(self) -> Any:
        return self._runtime.database

    @property
    def database(self) -> Any:
        return self._runtime.database

    # -- contributions -------------------------------------------------
    def register_job_handler(self, handler_id: str, handler: Any) -> None:
        self._runtime.register_job_handler(self.plugin_id, handler_id, handler)

    def register_review_section_provider(self, provider: Any) -> None:
        self._runtime.register_review_provider(self.plugin_id, provider)

    def register_material_source(self, provider: Any) -> None:
        self._runtime.register_material_source(self.plugin_id, provider)

    def register_ai_tool(self, tool: Any) -> None:
        self._runtime.register_ai_tool(self.plugin_id, tool)

    def register_prompt(self, prompt: Any) -> None:
        self._runtime.register_prompt(self.plugin_id, prompt)

    def register_cli_command(
        self,
        name: str,
        callback: Any = None,
        help: Any = "",
    ) -> None:
        # Accept (name, callback, help="..."), (name, callback) and the
        # positional (name, help, callback) style.
        if isinstance(callback, str) and callable(help):
            callback, help = help, callback
        if callback is None or not callable(callback):
            raise PluginRegistrationError("CLI 命令回调必须可调用")
        help_text = help if isinstance(help, str) else ""
        self._runtime.register_cli_command(self.plugin_id, name, help_text, callback)

    def register_api_router(self, router: Any, prefix: str | None = None) -> None:
        self._runtime.register_api_router(self.plugin_id, router, prefix=prefix)

    def register_api_route(
        self,
        path: str,
        endpoint: Callable[..., Any],
        *,
        methods: Iterable[str] = ("GET",),
        name: str | None = None,
    ) -> None:
        self._runtime.register_api_route(self.plugin_id, path, endpoint, methods=methods, name=name)

    def register_ui_slot(self, slot: str, entry: Mapping[str, Any] | str) -> None:
        self._runtime.register_ui_slot(self.plugin_id, slot, entry)

    def register_artifact_opener(self, opener: Mapping[str, Any] | Any) -> None:
        """Contribute a per-file action for the file center (generic opener SPI)."""

        self._runtime.register_artifact_opener(self.plugin_id, opener)

    def register_file_source(self, source: Mapping[str, Any] | Any) -> None:
        """Contribute a purpose-grouped file source to the file center (issue #39)."""

        self._runtime.register_file_source(self.plugin_id, source)

    def register_file_center_section(self, section: Mapping[str, Any] | Any) -> None:
        """Contribute a structured section for a file-center surface (issue #39)."""

        self._runtime.register_file_center_section(self.plugin_id, section)

    def subscribe_event(self, event: str, callback: Callable[[dict[str, Any]], Any]) -> Any:
        return self._runtime.subscribe_event(self.plugin_id, event, callback)

    def emit_event(self, event: str, payload: Mapping[str, Any] | None = None) -> int:
        return self._runtime.emit_event(event, payload)

    def register_migration(self, version: str, note: str = "") -> None:
        self.migrations.register(version, note)


class PluginRuntime:
    """Load enabled plugins and manage their contributions."""

    def __init__(
        self,
        config: Config,
        *,
        registry: PluginRegistry | None = None,
        app: Any = None,
        database: Any = None,
        register_globals: bool = True,
        entry_points: Iterable[importlib.metadata.EntryPoint] | None = None,
        plugins_dir: Path | None = None,
    ) -> None:
        # ``plugins-state.json`` has the highest precedence, including when a
        # caller constructs ``Config(..., plugins=PluginsConfig())`` directly
        # without going through ``load_config``.  Update the existing
        # ``PluginsConfig.state_overrides`` mapping in place so the config
        # object shared with ``app.state.tc`` observes the persisted state too.
        persisted_state = read_plugin_state(config.data_dir)
        if persisted_state:
            config.plugins.state_overrides.update(persisted_state)
        # State configs saved from the settings center override TOML
        # ``[plugins.<id>]`` keys even for directly-constructed Config objects.
        for plugin_id, values in read_plugin_configs(config.data_dir).items():
            merged = dict(config.plugins.configs.get(plugin_id, {}))
            merged.update(values)
            config.plugins.configs[plugin_id] = merged
        self.config = config
        self.app = app
        self.database = database
        self.register_globals = register_globals
        self._entry_points = entry_points
        self._entry_point_map: dict[str, Any] = {}
        if entry_points is not None:
            for ep in entry_points:
                ep_name = getattr(ep, "name", None)
                if isinstance(ep_name, str):
                    self._entry_point_map[ep_name] = ep
        self.plugins_dir = plugins_dir
        self.registry: PluginRegistry = registry or PluginRegistry(
            plugins_dir=plugins_dir if plugins_dir is not None else config.project_root / "plugins",
            config=config.plugins,
        )
        self._loaded: dict[str, LoadedPlugin] = {}
        self._errors: dict[str, str] = {}
        self._load_failures: dict[str, str] = {}
        self._job_owners: dict[str, str] = {}
        self._review_providers: dict[str, Any] = {}
        self._material_sources: dict[str, list[Any]] = {}
        self._ai_tools: dict[str, str] = {}
        self._prompts: dict[str, list[str]] = {}
        self._cli_commands: dict[str, dict[str, Any]] = {}
        self._api_routes: dict[str, list[Any]] = {}
        self._ui_slots: dict[str, list[dict[str, Any]]] = {}
        self._artifact_openers: list[ArtifactOpener] = []
        self._file_sources: list[RegisteredFileSource] = []
        self._file_center_sections: list[FileCenterSection] = []
        self._migrations: dict[str, list[MigrationDeclaration]] = {}
        self._tasks: set[asyncio.Task[Any]] = set()

    # -- discovery/loading ---------------------------------------------
    def load_all(self) -> builtins.list[PluginRecord]:
        if not self.registry.list() and not self.registry.errors():
            self.registry.discover(entry_points=self._entry_points)
        records = list(self.registry.list())
        self._suppress_disabled_defaults(records)
        for record in records:
            if record.status != STATUS_ENABLED:
                continue
            self._load_record(record)
        # A plugin that failed during import/register must not leave its
        # kernel fallback handler active either.
        self._suppress_disabled_defaults(self.registry.list())
        return self.registry.list()

    # -- hot enable/disable --------------------------------------------
    def _sync_plugins_config(
        self,
        state_overrides: Mapping[str, bool],
        configs: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> None:
        plugins = replace(self.config.plugins, state_overrides=dict(state_overrides))
        if configs is not None:
            plugins = replace(plugins, configs={key: dict(value) for key, value in configs.items()})
        self.config = replace(self.config, plugins=plugins)
        self.registry.set_config(plugins)
        state = getattr(self.app.state, "tc", None) if self.app is not None else None
        if state is not None:
            state.config = self.config

    def apply_plugin_config(
        self, plugin_id: str, values: Mapping[str, Any] | None = None
    ) -> PluginRecord | None:
        """Refresh a plugin's config and hot-reload it when currently active.

        Persisted enable/disable state is never modified.  Disabled plugins are
        only re-configured (never loaded); an errored plugin whose persisted
        state is enabled gets one retry so a fixed config can recover it.
        """

        configs = {key: dict(value) for key, value in self.config.plugins.configs.items()}
        if values is not None:
            merged = dict(configs.get(plugin_id, {}))
            merged.update(values)
            configs[plugin_id] = merged
        self._sync_plugins_config(self.config.plugins.state_overrides, configs)
        record = self.registry.get(plugin_id)
        if record is None:
            return None
        if record.status == STATUS_ERROR:
            if record.manifest is not None and is_plugin_enabled(
                record.manifest, self.config.plugins
            ):
                try:
                    return self.enable_plugin(plugin_id, persist=False)
                except PluginActionError:
                    return self.registry.get(plugin_id)
            return record
        if record.status != STATUS_ENABLED:
            return record
        # Safe unload/reload without touching the persisted enabled boolean.
        self._rollback(plugin_id, call_unload=True)
        self._errors.pop(plugin_id, None)
        self._load_failures.pop(plugin_id, None)
        self.registry.clear_failure(plugin_id)
        current = self.registry.get(plugin_id)
        if current is not None and current.status == STATUS_ENABLED:
            self._load_record(current)
        self._suppress_disabled_defaults(self.registry.list())
        self._refresh_week_card()
        return self.registry.get(plugin_id)

    def _refresh_week_card(self) -> None:
        if self.app is None:
            return
        ensure = getattr(self.app.state, "ensure_kernel_dashboard", None)
        if callable(ensure):
            ensure()
        from task_center.api.week_card import install_week_card

        install_week_card(self.app)

    def _requires_satisfied(self, manifest: PluginManifest) -> None:
        manifests = self.registry.manifests()
        for raw_requirement in manifest.requires:
            requirement = parse_requirement(raw_requirement)
            target_manifest = manifests.get(requirement.plugin_id)
            if target_manifest is None:
                raise PluginActionError(
                    f"缺少依赖插件: {requirement.plugin_id}（来自 {raw_requirement}）"
                )
            target_record = self.registry.get(requirement.plugin_id)
            if target_record is None or target_record.status == STATUS_DISABLED:
                raise PluginActionError(f"依赖插件已被禁用: {requirement.plugin_id}")
            if target_record.status == STATUS_ERROR:
                detail = target_record.error or "加载失败"
                raise PluginActionError(f"依赖插件加载失败: {requirement.plugin_id}（{detail}）")
            if not requirement.satisfied_by(target_manifest.version):
                raise PluginActionError(
                    f"依赖版本不满足: {raw_requirement}（当前 {target_manifest.version}）"
                )

    def enable_plugin(self, plugin_id: str, *, persist: bool = True) -> PluginRecord:
        """Persistently enable and hot-load one plugin (no app restart).

        If another enabled plugin is declared in this plugin's
        ``conflicts_with``, the persisted state is recorded but the plugin
        steps aside (declarative surrender) and is returned disabled with
        ``conflict_reason`` set; no code or providers are registered.
        """

        record = self.registry.get(plugin_id)
        if record is None or record.manifest is None:
            raise PluginNotFoundError(plugin_id)
        manifest = record.manifest
        self._requires_satisfied(manifest)
        state_overrides = dict(self.config.plugins.state_overrides)
        state_overrides[plugin_id] = True
        if persist:
            set_plugin_enabled(self.config, plugin_id, True)
        self._load_failures.pop(plugin_id, None)
        self.registry.clear_failure(plugin_id)
        self._sync_plugins_config(state_overrides)
        self.registry.recompute()
        self._reconcile_loaded()
        updated = self.registry.get(plugin_id)
        if updated is None:
            raise PluginNotFoundError(plugin_id)
        if updated.status == STATUS_ENABLED and not self.is_loaded(plugin_id):
            # Load the requested plugin plus any enabled dependents that were
            # previously blocked (registry order is dependency-first).
            for current in self.registry.list():
                if current.status != STATUS_ENABLED:
                    continue
                if self.is_loaded(current.id):
                    continue
                self._load_record(current)
        self._suppress_disabled_defaults(self.registry.list())
        self._refresh_week_card()
        final = self.registry.get(plugin_id)
        return final if final is not None else updated

    def _reconcile_loaded(self, *, skip: set[str] | None = None) -> None:
        """Unload now-disabled plugins and load newly enabled ones.

        Used after hot enable/disable so declarative conflict surrender
        (e.g. garmin vs health-review) switches ownership without a restart.
        """

        excluded = skip or set()
        for loaded_id in list(self._loaded):
            if loaded_id in excluded:
                continue
            record = self.registry.get(loaded_id)
            if record is None or record.status != STATUS_ENABLED:
                self._rollback(loaded_id, call_unload=True)
        for current in self.registry.list():
            if current.id in excluded:
                continue
            if current.status != STATUS_ENABLED or self.is_loaded(current.id):
                continue
            self._load_record(current)

    def _dependent_ids(self, plugin_id: str) -> builtins.list[str]:
        manifests = self.registry.manifests()
        dependents: builtins.list[str] = []

        def collect(target: str) -> None:
            for other_id in sorted(manifests):
                if other_id == plugin_id or other_id in dependents:
                    continue
                manifest = manifests[other_id]
                if any(parse_requirement(item).plugin_id == target for item in manifest.requires):
                    dependents.append(other_id)
                    collect(other_id)

        collect(plugin_id)
        return dependents

    def disable_plugin(self, plugin_id: str, *, persist: bool = True) -> builtins.list[str]:
        """Persistently disable and unload one plugin plus active dependents."""

        record = self.registry.get(plugin_id)
        if record is None:
            raise PluginNotFoundError(plugin_id)
        affected: builtins.list[str] = []
        for dependent_id in self._dependent_ids(plugin_id):
            dependent_record = self.registry.get(dependent_id)
            if dependent_record is None:
                continue
            if self.is_loaded(dependent_id) or dependent_record.status == STATUS_ENABLED:
                affected.append(dependent_id)
        to_disable = [plugin_id, *affected]
        state_overrides = dict(self.config.plugins.state_overrides)
        for item in to_disable:
            state_overrides[item] = False
        if persist:
            set_plugins_enabled(self.config, {item: False for item in to_disable})
        for item in reversed(to_disable):
            self._load_failures.pop(item, None)
            self.registry.clear_failure(item)
            self._rollback(item, call_unload=True)
            self._errors.pop(item, None)
        self._sync_plugins_config(state_overrides)
        self.registry.recompute()
        self._reconcile_loaded(skip=set(to_disable))
        self._suppress_disabled_defaults(self.registry.list())
        self._refresh_week_card()
        return to_disable

    def _suppress_disabled_defaults(self, records: builtins.list[PluginRecord]) -> None:
        """Remove kernel fallback handlers owned by disabled/failed plugins.

        ``task_center.jobs`` ships a fallback ``automation.argv`` handler so
        direct registry/scheduler usage keeps working (legacy P1 behavior).
        When a plugin declaring that handler is explicitly discovered but
        disabled or failed, its contribution must be absent instead.
        """

        for record in records:
            if record.status == STATUS_ENABLED or record.manifest is None:
                continue
            contributions = record.manifest.contributions
            if not isinstance(contributions, dict):
                continue
            declared = contributions.get("job_handlers") or []
            if not isinstance(declared, list):
                continue
            for handler_id in declared:
                if not isinstance(handler_id, str):
                    continue
                if handler_id in self._job_owners:
                    continue
                jobs.unregister_job_handler(handler_id)

    def _load_record(self, record: PluginRecord) -> None:
        manifest = record.manifest
        if manifest is None:
            return
        plugin_id = record.id
        self._migrations.setdefault(plugin_id, [])
        self._errors.pop(plugin_id, None)
        self._load_failures.pop(plugin_id, None)
        # Always record the manifest version as an implicit migration marker.
        self.declare_migration(plugin_id, manifest.version, "manifest version")
        try:
            instance = self._resolve_instance(record)
            if instance is None:
                # Metadata-only plugin (no entrypoint/module/plugin.py).
                self.registry.mark_loaded(plugin_id, loaded=False)
                if self.register_globals:
                    self._emit_system("plugin.loaded", {"plugin_id": plugin_id, "loaded": False})
                return
            ctx = PluginContext(self, manifest)
            loaded = LoadedPlugin(plugin_id=plugin_id, manifest=manifest, instance=instance)
            self._loaded[plugin_id] = loaded
            self._call_register(instance, ctx, loaded)
            self.registry.mark_loaded(plugin_id, loaded=True)
            if self.register_globals:
                self._emit_system(
                    "plugin.loaded",
                    {"plugin_id": plugin_id, "version": manifest.version},
                )
        except Exception as exc:  # isolate per plugin failure
            message = f"{type(exc).__name__}: {exc}"
            failure = f"加载失败: {message}"
            LOGGER.warning("插件 %s 加载失败: %s", plugin_id, message)
            self._errors[plugin_id] = message
            self._load_failures[plugin_id] = failure
            self._rollback(plugin_id, call_unload=True)
            self.registry.mark_failed(plugin_id, failure)

    def _resolve_instance(self, record: PluginRecord) -> Any:
        manifest = record.manifest
        assert manifest is not None
        source = manifest.entrypoint or manifest.module
        base_dir = Path(record.path).parent if record.path else None
        if source is None:
            if base_dir is not None and (base_dir / "plugin.py").is_file():
                source = "plugin.py"
            else:
                if record.source == "entry_point" and record.entry_point_name:
                    return self._load_entry_point_object(record.entry_point_name, manifest)
                return None
        if record.source == "entry_point" and record.entry_point_name:
            # Entry point manifest may also name its own module object.  If the
            # entry point only exposed a manifest, fall back to loading the
            # module declared in the manifest (if any).
            obj = self._load_entry_point_object(record.entry_point_name, manifest)
            if obj is not None:
                return obj
            return self._load_source(source, base_dir, record.id)
        return self._load_source(source, base_dir, record.id)

    def _load_entry_point_object(self, entry_point_name: str, manifest: PluginManifest) -> Any:
        if entry_point_name in self._entry_point_map:
            target = self._entry_point_map[entry_point_name].load()
            return self._normalize_target(target, manifest)
        eps = importlib.metadata.entry_points(group=ENTRY_POINT_GROUP)
        for ep in eps:
            if ep.name != entry_point_name:
                continue
            target = ep.load()
            return self._normalize_target(target, manifest)
        raise PluginLoadError(f"未找到 entry point: {entry_point_name}")

    def _load_source(self, source: str, base_dir: Path | None, plugin_id: str) -> Any:
        module_part, _, attr_part = source.partition(":")
        attr = attr_part or None
        if module_part.endswith(".py") or "/" in module_part or "\\" in module_part:
            if base_dir is None:
                raise PluginLoadError(f"无法定位插件模块: {source}")
            path = (base_dir / module_part).resolve()
            if not path.is_file():
                raise PluginLoadError(f"插件模块文件不存在: {path}")
            module = self._load_module_from_file(plugin_id, path)
        else:
            module = self._import_module(module_part, base_dir)
        target: Any = module
        if attr:
            target = getattr(module, attr, None)
            if target is None:
                raise PluginLoadError(f"插件入口 {source} 不存在属性 {attr}")
        else:
            if hasattr(module, "Plugin"):
                target = module.Plugin
            elif hasattr(module, "register"):
                target = module
        return self._normalize_target(target, None)

    def _load_module_from_file(self, plugin_id: str, path: Path) -> Any:
        safe_id = plugin_id.replace("-", "_")
        name = f"task_center_plugin_{safe_id}_{uuid.uuid4().hex[:8]}"
        spec = importlib.util.spec_from_file_location(name, path)
        if spec is None or spec.loader is None:
            raise PluginLoadError(f"无法加载插件模块文件: {path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        try:
            spec.loader.exec_module(module)
        except Exception as exc:
            sys.modules.pop(name, None)
            raise PluginLoadError(f"导入 {path.name} 失败: {type(exc).__name__}: {exc}") from exc
        return module

    def _import_module(self, module_name: str, base_dir: Path | None) -> Any:
        inserted = False
        if base_dir is not None:
            path_text = str(base_dir)
            if path_text not in sys.path:
                sys.path.insert(0, path_text)
                inserted = True
        try:
            importlib.invalidate_caches()
            return importlib.import_module(module_name)
        except Exception as exc:
            raise PluginLoadError(
                f"导入模块 {module_name} 失败: {type(exc).__name__}: {exc}"
            ) from exc
        finally:
            if inserted and str(base_dir) in sys.path:
                sys.path.remove(str(base_dir))

    def _normalize_target(self, target: Any, manifest: PluginManifest | None) -> Any:
        # Entry point may directly return a manifest object as target; in that
        # case there is no plugin code to call.
        if isinstance(target, PluginManifest):
            return None
        if inspect.ismodule(target):
            if hasattr(target, "Plugin"):
                target = target.Plugin
            elif hasattr(target, "register"):
                return target
            else:
                return None
        if isinstance(target, type):
            try:
                return target()
            except Exception as exc:
                if hasattr(target, "register"):
                    return target
                raise PluginLoadError(f"实例化插件类失败: {exc}") from exc
        return target

    def _call_register(self, instance: Any, ctx: PluginContext, loaded: LoadedPlugin) -> None:
        register = getattr(instance, "register", None)
        if register is None and callable(instance) and not hasattr(instance, "unload"):
            register = instance
        if not callable(register):
            raise PluginLoadError("插件对象缺少可调用的 register(ctx)")
        result = register(ctx)
        self._maybe_await(result)

    # -- contribution registration -------------------------------------
    def register_job_handler(self, plugin_id: str, handler_id: str, handler: Any) -> None:
        clean = handler_id.strip() if isinstance(handler_id, str) else ""
        if not clean:
            raise PluginRegistrationError("JobHandler id 不能为空")
        existing_owner = self._job_owners.get(clean)
        if existing_owner is not None:
            message = f"JobHandler 重复注册: {clean}（已由 {existing_owner} 注册，跳过）"
            self._record_contribution_error(plugin_id, message)
            return
        if not self.register_globals:
            self._job_owners[clean] = plugin_id

            def _owner_cleanup() -> None:
                self._job_owners.pop(clean, None)

            self._track_cleanup(plugin_id, _owner_cleanup)
            return
        existing = jobs.get_job_handler_registry().get(clean)
        if existing is not None and clean != jobs.DEFAULT_JOB_HANDLER_ID:
            message = f"JobHandler 与内核/其他来源冲突: {clean}（跳过）"
            self._record_contribution_error(plugin_id, message)
            return
        jobs.register_job_handler(clean, handler)
        self._job_owners[clean] = plugin_id

        def _cleanup() -> None:
            jobs.unregister_job_handler(clean)
            self._job_owners.pop(clean, None)

        self._track_cleanup(plugin_id, _cleanup)

    def register_review_provider(self, plugin_id: str, provider: Any) -> None:
        if provider is None:
            raise PluginRegistrationError("ReviewSectionProvider 不能为空")
        if plugin_id in self._review_providers:
            self._record_contribution_error(plugin_id, "重复注册 ReviewSectionProvider（跳过）")
            return
        if self.register_globals:
            existing = review_sections.get_review_section_providers()
            if any(item is provider for item in existing):
                self._record_contribution_error(plugin_id, "ReviewSectionProvider 重复注册（跳过）")
                return
            review_sections.register_review_section_provider(provider)
        self._review_providers[plugin_id] = provider

        def _cleanup() -> None:
            if self.register_globals:
                review_sections.unregister_review_section_provider(provider)
            self._review_providers.pop(plugin_id, None)

        self._track_cleanup(plugin_id, _cleanup)

    def register_material_source(self, plugin_id: str, provider: Any) -> None:
        if provider is None:
            raise PluginRegistrationError("MaterialSourceProvider 不能为空")
        spec = getattr(provider, "spec", None)
        source_id = str(getattr(spec, "id", "") or "").strip()
        if not source_id:
            raise PluginRegistrationError("MaterialSourceProvider 缺少 spec.id")
        if self.register_globals:
            existing = material_sources.get_material_sources()
            if any(item is provider for item in existing):
                self._record_contribution_error(
                    plugin_id, f"MaterialSource 重复注册: {source_id}（跳过）"
                )
                return
            material_sources.register_material_source(provider)
        self._material_sources.setdefault(plugin_id, []).append(provider)

        def _cleanup() -> None:
            if self.register_globals:
                material_sources.unregister_material_source(provider)
            providers = self._material_sources.get(plugin_id)
            if providers and provider in providers:
                providers.remove(provider)
            if providers == []:
                self._material_sources.pop(plugin_id, None)

        self._track_cleanup(plugin_id, _cleanup)

    def register_ai_tool(self, plugin_id: str, tool: Any) -> None:
        """Register a plugin-contributed AITool into the global ToolRegistry."""

        from task_center.tool_registry import (
            PERMISSIONS,
            ToolDefinition,
            get_tool_registry,
        )

        if tool is None:
            raise PluginRegistrationError("AITool 不能为空")
        if isinstance(tool, Mapping):
            name = str(tool.get("name") or "").strip()
            permission = str(tool.get("permission") or "read")
            if permission not in PERMISSIONS:
                raise PluginRegistrationError(f"无效 AITool 权限: {permission!r}")
            definition = ToolDefinition(
                name=name,
                description=str(tool.get("description") or ""),
                schema=dict(tool.get("schema") or tool.get("parameters") or {"type": "object"}),
                handler=tool.get("handler") or (lambda **_kwargs: None),
                permission=permission,
                requires_confirmation=bool(
                    tool.get("requires_confirmation", permission == "write")
                ),
                metadata=dict(tool.get("metadata") or {}),
                source=f"plugin:{plugin_id}",
            )
        elif isinstance(tool, ToolDefinition):
            definition = ToolDefinition(
                name=tool.name.strip(),
                description=tool.description,
                schema=tool.schema,
                handler=tool.handler,
                permission=tool.permission,
                requires_confirmation=tool.requires_confirmation,
                metadata=dict(tool.metadata),
                source=tool.source if tool.source != "kernel" else f"plugin:{plugin_id}",
            )
        else:
            definition = ToolDefinition(
                name=str(getattr(tool, "name", "")).strip(),
                description=str(getattr(tool, "description", "")),
                schema=dict(getattr(tool, "schema", None) or {"type": "object"}),
                handler=getattr(tool, "handler", None) or (lambda **_kwargs: None),
                permission=str(getattr(tool, "permission", "read")),
                requires_confirmation=bool(
                    getattr(tool, "requires_confirmation", False)
                    or getattr(tool, "permission", "read") == "write"
                ),
                metadata=dict(getattr(tool, "metadata", {}) or {}),
                source=f"plugin:{plugin_id}",
            )
        if not definition.name:
            raise PluginRegistrationError("AITool name 不能为空")
        registry = get_tool_registry()
        if registry.get(definition.name) is not None or definition.name in self._ai_tools:
            self._record_contribution_error(plugin_id, f"AITool 冲突: {definition.name}（跳过）")
            return
        if self.register_globals:
            registry.register(definition)
        self._ai_tools[definition.name] = plugin_id
        loaded = self._loaded.get(plugin_id)
        if loaded is not None:
            loaded.ai_tools.append(definition.name)

        def _cleanup() -> None:
            if self.register_globals:
                registry.unregister(definition.name)
            self._ai_tools.pop(definition.name, None)

        self._track_cleanup(plugin_id, _cleanup)

    def register_prompt(self, plugin_id: str, prompt: Any) -> None:
        """Register a plugin-contributed PromptProvider into PromptRegistry."""

        from task_center.prompt_registry import PromptTemplate, get_prompt_registry

        if isinstance(prompt, PromptTemplate):
            template = PromptTemplate(
                id=prompt.id,
                version=prompt.version,
                system=prompt.system,
                user=prompt.user,
                description=prompt.description,
                response_schema=prompt.response_schema,
                metadata={**prompt.metadata, "plugin_id": plugin_id},
            )
        elif isinstance(prompt, Mapping):
            template = PromptTemplate(
                id=str(prompt.get("id") or "").strip(),
                version=int(prompt.get("version") or 1),
                system=str(prompt.get("system") or ""),
                user=str(prompt.get("user") or prompt.get("template") or ""),
                description=str(prompt.get("description") or ""),
                response_schema=prompt.get("response_schema"),
                metadata={**dict(prompt.get("metadata") or {}), "plugin_id": plugin_id},
            )
        else:
            raise PluginRegistrationError("PromptProvider 必须是 PromptTemplate 或映射")
        if not template.id:
            raise PluginRegistrationError("Prompt id 不能为空")
        registry = get_prompt_registry()
        existing = registry.get(template.id, template.version)
        if existing is not None:
            self._record_contribution_error(
                plugin_id, f"Prompt 冲突: {template.id} v{template.version}（跳过）"
            )
            return
        if self.register_globals:
            registry.register(template)
        self._prompts.setdefault(plugin_id, []).append(f"{template.id}@{template.version}")
        loaded = self._loaded.get(plugin_id)
        if loaded is not None:
            loaded.prompts.append(f"{template.id}@{template.version}")

        def _cleanup() -> None:
            if self.register_globals:
                versions = registry._prompts.get(template.id)
                if versions is not None:
                    versions.pop(template.version, None)
                    if not versions:
                        registry._prompts.pop(template.id, None)
            self._prompts.pop(plugin_id, None)

        self._track_cleanup(plugin_id, _cleanup)

    def register_cli_command(
        self,
        plugin_id: str,
        name: str,
        help: str,
        callback: Callable[..., Any],
    ) -> None:
        clean = name.strip()
        if not clean:
            raise PluginRegistrationError("CLI 命令名不能为空")
        if not clean.replace("-", "").replace("_", "").isalnum():
            raise PluginRegistrationError(f"无效的 CLI 命令名: {name!r}")
        if clean in self._cli_commands:
            owner = self._cli_commands[clean]["plugin_id"]
            self._record_contribution_error(
                plugin_id, f"CLI 命令重复注册: {clean}（已由 {owner} 注册，跳过）"
            )
            return
        if self.app is not None:
            existing = getattr(self.app, "registered_commands", []) or []
            if any(getattr(c, "name", None) == clean for c in existing):
                self._record_contribution_error(plugin_id, f"CLI 命令冲突: {clean}（跳过）")
                return
        self._cli_commands[clean] = {
            "name": clean,
            "help": help,
            "callback": callback,
            "plugin_id": plugin_id,
        }
        loaded = self._loaded.get(plugin_id)
        if loaded is not None:
            loaded.cli_commands.append(clean)

        def _command_cleanup() -> None:
            self._cli_commands.pop(clean, None)

        self._track_cleanup(plugin_id, _command_cleanup)

    def register_api_router(
        self, plugin_id: str, router: Any, *, prefix: str | None = None
    ) -> None:
        if self.app is None:
            return
        before = list(self.app.router.routes)
        self.app.include_router(router, prefix=prefix or "")
        added = [route for route in self.app.router.routes if route not in before]
        self._api_routes.setdefault(plugin_id, []).extend(added)

        def _cleanup() -> None:
            self._remove_routes(plugin_id)

        self._track_cleanup(plugin_id, _cleanup)

    def register_api_route(
        self,
        plugin_id: str,
        path: str,
        endpoint: Callable[..., Any],
        *,
        methods: Iterable[str] = ("GET",),
        name: str | None = None,
    ) -> None:
        if self.app is None:
            return
        before = list(self.app.router.routes)
        self.app.add_api_route(
            path,
            endpoint,
            methods=[m.upper() for m in methods],
            name=name,
        )
        added = [route for route in self.app.router.routes if route not in before]
        self._api_routes.setdefault(plugin_id, []).extend(added)
        self._track_cleanup(plugin_id, lambda: self._remove_routes(plugin_id))

    def _remove_routes(self, plugin_id: str) -> None:
        routes = self._api_routes.pop(plugin_id, [])
        if self.app is None:
            return
        for route in routes:
            try:
                self.app.router.routes.remove(route)
            except ValueError:
                continue

    def register_ui_slot(self, plugin_id: str, slot: str, entry: Mapping[str, Any] | str) -> None:
        clean_slot = slot.strip()
        if not clean_slot:
            raise PluginRegistrationError("UI slot 名不能为空")
        if isinstance(entry, str):
            data: dict[str, Any] = {"title": entry, "href": ""}
        elif isinstance(entry, Mapping):
            data = dict(entry)
        else:
            raise PluginRegistrationError("UI slot entry 必须是映射或字符串")
        data.setdefault("title", plugin_id)
        data.setdefault("href", "")
        data["plugin_id"] = plugin_id
        slot_key = f"{clean_slot}:{data.get('title')}:{data.get('href')}"
        entries = self._ui_slots.setdefault(clean_slot, [])
        if any(
            f"{clean_slot}:{item.get('title')}:{item.get('href')}" == slot_key
            and item.get("plugin_id") != plugin_id
            for item in entries
        ):
            self._record_contribution_error(
                plugin_id, f"UI slot 重复注册: {clean_slot} {data.get('title')}（跳过）"
            )
            return
        entries.append(data)

        def _cleanup() -> None:
            bucket = self._ui_slots.get(clean_slot)
            if bucket is not None and data in bucket:
                bucket.remove(data)

        self._track_cleanup(plugin_id, _cleanup)

    def register_artifact_opener(self, plugin_id: str, opener: Mapping[str, Any] | Any) -> None:
        """Register one artifact opener owned by ``plugin_id``."""

        if isinstance(opener, Mapping):
            raw_title = opener.get("title")
            raw_suffixes = opener.get("suffixes")
            builder = opener.get("url_builder") or opener.get("build_url")
        else:
            raw_title = getattr(opener, "title", None)
            raw_suffixes = getattr(opener, "suffixes", None)
            builder = getattr(opener, "url_builder", None) or getattr(opener, "build_url", None)
        title = str(raw_title or "").strip()
        if not title:
            raise PluginRegistrationError("artifact opener 必须提供 title")
        if not callable(builder):
            raise PluginRegistrationError("artifact opener 必须提供可调用的 url_builder")
        if isinstance(raw_suffixes, str) or not isinstance(raw_suffixes, Iterable):
            raise PluginRegistrationError("artifact opener suffixes 必须是非空列表")
        suffixes: list[str] = []
        for raw in raw_suffixes:
            if not isinstance(raw, str):
                raise PluginRegistrationError("artifact opener 后缀必须是字符串")
            clean = raw.strip().lower()
            if not clean:
                continue
            if not clean.startswith("."):
                clean = f".{clean}"
            if clean not in suffixes:
                suffixes.append(clean)
        if not suffixes:
            raise PluginRegistrationError("artifact opener 至少需要一个后缀")
        entry = ArtifactOpener(
            plugin_id=plugin_id,
            title=title,
            suffixes=tuple(suffixes),
            url_builder=builder,
        )
        loaded = self._loaded.get(plugin_id)
        if loaded is not None:
            self._artifact_openers.append(entry)

            def _cleanup() -> None:
                self._artifact_openers = [
                    item for item in self._artifact_openers if item is not entry
                ]

            self._track_cleanup(plugin_id, _cleanup)
        else:
            # Register called outside a loaded record: store and rely on
            # rollback safety net by plugin id.
            self._artifact_openers.append(entry)

    def register_file_source(self, plugin_id: str, source: Mapping[str, Any] | Any) -> None:
        """Register one file source owned by ``plugin_id``."""

        try:
            normalized = normalize_file_source(source)
        except FileCenterContributionError as exc:
            raise PluginRegistrationError(str(exc)) from exc
        if any(
            item.plugin_id == plugin_id and item.source.id == normalized.id
            for item in self._file_sources
        ):
            raise PluginRegistrationError(f"FileSource 重复注册: {normalized.id}")
        entry = RegisteredFileSource(plugin_id=plugin_id, source=normalized)
        self._file_sources.append(entry)

        def _cleanup() -> None:
            self._file_sources = [item for item in self._file_sources if item is not entry]

        if plugin_id in self._loaded:
            self._track_cleanup(plugin_id, _cleanup)

    def register_file_center_section(
        self, plugin_id: str, section: Mapping[str, Any] | Any
    ) -> None:
        """Register one structured file-center section owned by ``plugin_id``."""

        try:
            data = normalize_file_center_section(section)
        except FileCenterContributionError as exc:
            raise PluginRegistrationError(str(exc)) from exc
        slot = str(data["slot"])
        section_id = str(data["id"])
        if any(
            item.plugin_id == plugin_id and item.slot == slot and item.id == section_id
            for item in self._file_center_sections
        ):
            raise PluginRegistrationError(f"FileCenterSection 重复注册: {slot}:{section_id}")
        entry = FileCenterSection(
            plugin_id=plugin_id,
            slot=slot,
            id=section_id,
            title=str(data["title"]),
            order=int(data["order"]),
            provider=data["provider"],
        )
        self._file_center_sections.append(entry)

        def _cleanup() -> None:
            self._file_center_sections = [
                item for item in self._file_center_sections if item is not entry
            ]

        if plugin_id in self._loaded:
            self._track_cleanup(plugin_id, _cleanup)

    def subscribe_event(
        self, plugin_id: str, event: str, callback: Callable[[dict[str, Any]], Any]
    ) -> Any:
        if not self.register_globals:
            return None
        subscription = get_event_bus().subscribe(event, callback, plugin_id=plugin_id)

        def _subscription_cleanup() -> None:
            get_event_bus().unsubscribe(subscription)

        self._track_cleanup(plugin_id, _subscription_cleanup)
        return subscription

    def emit_event(self, event: str, payload: Mapping[str, Any] | None = None) -> int:
        if not self.register_globals:
            return 0
        return get_event_bus().emit(event, payload)

    def _emit_system(self, event: str, payload: Mapping[str, Any]) -> None:
        if self.register_globals:
            get_event_bus().emit(event, payload)

    def declare_migration(self, plugin_id: str, version: str, note: str = "") -> None:
        clean = version.strip()
        if not clean:
            raise PluginRegistrationError("迁移版本不能为空")
        bucket = self._migrations.setdefault(plugin_id, [])
        if any(item.version == clean for item in bucket):
            return
        bucket.append(MigrationDeclaration(plugin_id=plugin_id, version=clean, note=note))

    def declared_migrations(self, plugin_id: str) -> builtins.list[MigrationDeclaration]:
        return list(self._migrations.get(plugin_id, []))

    def _track_cleanup(self, plugin_id: str, cleanup: Callable[[], None]) -> None:
        loaded = self._loaded.get(plugin_id)
        if loaded is not None:
            loaded.cleanup.append(cleanup)
        else:
            cleanup()

    def _record_contribution_error(self, plugin_id: str, message: str) -> None:
        LOGGER.warning("插件 %s 贡献点冲突: %s", plugin_id, message)
        self._errors[plugin_id] = message

    # -- unload --------------------------------------------------------
    def unload_plugin(self, plugin_id: str, *, emit: bool = True) -> None:
        self._rollback(plugin_id, call_unload=True)
        record = self.registry.get(plugin_id)
        if record is not None and record.status == STATUS_ENABLED:
            self.registry.set_enabled(plugin_id, False)
        if emit:
            self._emit_system("plugin.unloaded", {"plugin_id": plugin_id})

    def unload_all(self) -> None:
        for plugin_id in list(self._loaded):
            self.unload_plugin(plugin_id)
        for plugin_id in list(self._job_owners):
            self._rollback(plugin_id, call_unload=False)
        for plugin_id in list(self._review_providers):
            self._rollback(plugin_id, call_unload=False)
        for plugin_id in list(self._material_sources):
            self._rollback(plugin_id, call_unload=False)
        for slot in list(self._ui_slots):
            self._ui_slots[slot] = [
                entry
                for entry in self._ui_slots[slot]
                if entry.get("plugin_id") not in self._loaded
            ]

    def _rollback(self, plugin_id: str, *, call_unload: bool) -> None:
        loaded = self._loaded.pop(plugin_id, None)
        if loaded is not None and call_unload and loaded.instance is not None:
            for attr in ("unload", "shutdown"):
                method = getattr(loaded.instance, attr, None)
                if callable(method):
                    try:
                        result = method()
                        self._maybe_await(result)
                    except Exception as exc:
                        self._errors[plugin_id] = f"unload 失败: {type(exc).__name__}: {exc}"
                        LOGGER.warning("插件 %s unload 失败: %s", plugin_id, exc)
                    break
        if loaded is not None:
            for cleanup in reversed(loaded.cleanup):
                try:
                    cleanup()
                except Exception:  # pragma: no cover - defensive
                    LOGGER.warning("插件 %s 清理贡献点失败", plugin_id, exc_info=True)
        else:
            # Contributions may exist even if register partially failed before
            # the LoadedPlugin entry was stored (e.g. _track_cleanup fallback).
            self._job_owners.pop(plugin_id, None)
        if self.register_globals:
            get_event_bus().unsubscribe_owner(plugin_id)
        self._api_routes.pop(plugin_id, None)
        self._review_providers.pop(plugin_id, None)
        self._material_sources.pop(plugin_id, None)
        self._ai_tools = {
            name: owner for name, owner in self._ai_tools.items() if owner != plugin_id
        }
        self._prompts.pop(plugin_id, None)
        # Remove UI slot entries owned by this plugin as a safety net.
        for slot, entries in self._ui_slots.items():
            self._ui_slots[slot] = [e for e in entries if e.get("plugin_id") != plugin_id]
        self._artifact_openers = [
            item for item in self._artifact_openers if item.plugin_id != plugin_id
        ]
        self._file_sources = [item for item in self._file_sources if item.plugin_id != plugin_id]
        self._file_center_sections = [
            item for item in self._file_center_sections if item.plugin_id != plugin_id
        ]
        # Remove CLI commands owned by this plugin.
        for name in [
            name
            for name, entry in self._cli_commands.items()
            if entry.get("plugin_id") == plugin_id
        ]:
            self._cli_commands.pop(name, None)

    def _maybe_await(self, result: Any) -> None:
        if not inspect.isawaitable(result):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(_await(result))
            return
        self._tasks.add(loop.create_task(_await(result)))

    # -- queries -------------------------------------------------------
    def list(self) -> builtins.list[PluginRecord]:
        return self.registry.list()

    def get(self, plugin_id: str) -> PluginRecord | None:
        return self.registry.get(plugin_id)

    def errors(self) -> dict[str, str]:
        merged = dict(self.registry.errors())
        merged.update(self._errors)
        return merged

    def conflicts(self) -> builtins.list[dict[str, Any]]:
        """Relationship diagnostics from the registry (duplicates, shadowed plugins)."""

        return self.registry.conflicts()

    def relationships(self, plugin_id: str) -> dict[str, Any]:
        """Dependency/artifact/conflict relationships for one plugin."""

        return self.registry.relationships(plugin_id)

    def artifact_owners(self) -> dict[str, str]:
        return self.registry.artifact_owners()

    def loaded_ids(self) -> builtins.list[str]:
        return list(self._loaded)

    def is_loaded(self, plugin_id: str) -> bool:
        return plugin_id in self._loaded

    def job_handlers(self) -> dict[str, str]:
        return dict(self._job_owners)

    def review_providers(self) -> dict[str, Any]:
        return dict(self._review_providers)

    def material_sources(self) -> dict[str, builtins.list[Any]]:
        return {key: list(value) for key, value in self._material_sources.items()}

    def cli_commands(self) -> dict[str, dict[str, Any]]:
        return {name: dict(entry) for name, entry in self._cli_commands.items()}

    def api_routes(self) -> dict[str, builtins.list[Any]]:
        return {key: list(value) for key, value in self._api_routes.items()}

    def ui_slots(self) -> dict[str, builtins.list[dict[str, Any]]]:
        return {key: [dict(e) for e in value] for key, value in self._ui_slots.items()}

    def ui_slot_entries(self, slot: str) -> builtins.list[dict[str, Any]]:
        return [dict(entry) for entry in self._ui_slots.get(slot, [])]

    def artifact_openers(self) -> builtins.list[ArtifactOpener]:
        """All currently registered artifact openers (loaded plugins only)."""

        return [item for item in self._artifact_openers if item.plugin_id in self._loaded]

    def file_sources(self) -> builtins.list[RegisteredFileSource]:
        """File sources contributed by currently loaded plugins."""

        return [
            RegisteredFileSource(plugin_id=item.plugin_id, source=item.source)
            for item in self._file_sources
            if item.plugin_id in self._loaded
        ]

    def file_center_sections(self, slot: str = "recent") -> builtins.list[FileCenterSection]:
        """Structured file-center sections for one slot (loaded plugins only)."""

        entries = [
            item
            for item in self._file_center_sections
            if item.plugin_id in self._loaded and item.slot == slot
        ]
        entries.sort(key=lambda item: (item.order, item.plugin_id, item.id))
        return entries

    def artifact_opener_entries(
        self, artifact: Mapping[str, Any], *, kind: str = "file"
    ) -> builtins.list[dict[str, str]]:
        """Opener buttons for one artifact; directories/other kinds get none."""

        if kind != "file":
            return []
        suffix = str(artifact.get("suffix") or "").lower()
        if not suffix and isinstance(artifact.get("name"), str):
            suffix = Path(str(artifact["name"])).suffix.lower()
        entries: list[dict[str, str]] = []
        for opener in self.artifact_openers():
            if not opener.matches(suffix):
                continue
            try:
                entries.append(opener.to_dict(artifact))
            except Exception:  # pragma: no cover - defensive against bad builders
                LOGGER.warning(
                    "插件 %s 的 artifact opener URL 生成失败", opener.plugin_id, exc_info=True
                )
        return entries

    def contributions(self) -> dict[str, Any]:
        return {
            "plugins": self.loaded_ids(),
            "job_handlers": sorted(self._job_owners),
            "review_section_providers": sorted(self._review_providers),
            "material_sources": sorted(
                str(getattr(getattr(item, "spec", None), "id", ""))
                for items in self._material_sources.values()
                for item in items
            ),
            "ai_tools": sorted(self._ai_tools),
            "prompts": sorted(f"{key}" for items in self._prompts.values() for key in items),
            "cli_commands": sorted(self._cli_commands),
            "api_routes": {k: len(v) for k, v in self._api_routes.items()},
            "ui_slots": {k: len(v) for k, v in self._ui_slots.items()},
            "artifact_openers": sorted(
                f"{item.plugin_id}:{item.title}" for item in self.artifact_openers()
            ),
            "file_sources": sorted(
                f"{item.plugin_id}:{item.source.id}" for item in self.file_sources()
            ),
            "file_center_sections": sorted(
                f"{item.plugin_id}:{item.slot}:{item.id}"
                for item in [
                    *self.file_center_sections("recent"),
                ]
            ),
        }

    # -- migrations ----------------------------------------------------
    async def apply_migrations(self, database: Any) -> dict[str, Any]:
        """Record declared migrations into ``plugin_migrations`` idempotently."""

        from task_center.storage.models import PluginMigration
        from task_center.timeutil import now_iso

        result: dict[str, Any] = {"recorded": [], "skipped": [], "errors": {}}
        for plugin_id, declarations in list(self._migrations.items()):
            record = self.registry.get(plugin_id)
            if record is None or (
                record.status != STATUS_ENABLED and plugin_id not in self._loaded
            ):
                continue
            try:
                async with database.write_lock, database.session() as session:
                    for declaration in declarations:
                        existing = await session.get(
                            PluginMigration, (plugin_id, declaration.version)
                        )
                        if existing is not None:
                            result["skipped"].append(f"{plugin_id}@{declaration.version}")
                            continue
                        session.add(
                            PluginMigration(
                                plugin_id=plugin_id,
                                version=declaration.version,
                                applied_at=now_iso(),
                                note=declaration.note,
                            )
                        )
                        result["recorded"].append(f"{plugin_id}@{declaration.version}")
                    await session.commit()
            except Exception as exc:  # isolate migration failure
                message = f"迁移登记失败: {type(exc).__name__}: {exc}"
                self._errors[plugin_id] = message
                result["errors"][plugin_id] = message
                self._rollback(plugin_id, call_unload=True)
                self.registry.mark_failed(plugin_id, message)
        return result


async def _await(awaitable: Any) -> Any:
    return await awaitable


def load_runtime(
    config: Config,
    *,
    app: Any = None,
    database: Any = None,
    register_globals: bool = True,
    register_migrations: bool = False,
    plugins_dir: Path | None = None,
    entry_points: Iterable[importlib.metadata.EntryPoint] | None = None,
) -> PluginRuntime:
    """Convenience constructor: create a runtime and load all enabled plugins."""

    runtime = PluginRuntime(
        config,
        app=app,
        database=database,
        register_globals=register_globals,
        plugins_dir=plugins_dir,
        entry_points=entry_points,
    )
    runtime.load_all()
    if register_migrations and database is not None:
        # Best-effort synchronous helper for callers outside an event loop.
        with contextlib.suppress(RuntimeError):
            asyncio.run(runtime.apply_migrations(database))
    return runtime
