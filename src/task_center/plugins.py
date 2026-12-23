"""Minimal kernel plugin manifest and registry skeleton (P2 start).

This module adds *discovery*, *manifest validation*, *dependency ordering*,
*enable/disable* and *failure isolation* for plugins.  It deliberately does
**not** load plugin code for local ``plugin.toml`` files and does **not**
claim any sandbox: in-process Python plugins are trusted code and the
``capabilities`` field is informational only.

Sources discovered by :class:`PluginRegistry`:

* local files: ``<plugins_dir>/<id>/plugin.toml`` and ``<plugins_dir>/*.toml``;
* Python entry points in group ``task_center.plugins`` whose object resolves to
  a :class:`PluginManifest`, a mapping, or a callable returning one.

Failures are isolated per plugin: an invalid manifest or dependency problem is
recorded in :meth:`PluginRegistry.errors` and never prevents other plugins or
the service from starting.
"""

from __future__ import annotations

import builtins
import importlib.metadata
import json
import logging
import math
import re
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from task_center.config import Config, PluginsConfig, canonical_plugin_id

LOGGER = logging.getLogger(__name__)

API_VERSION = "1"
ENTRY_POINT_GROUP = "task_center.plugins"
MANIFEST_FILENAME = "plugin.toml"

SOURCE_LOCAL = "local"
SOURCE_ENTRY_POINT = "entry_point"
SOURCE_REGISTERED = "registered"

STATUS_ENABLED = "enabled"
STATUS_DISABLED = "disabled"
STATUS_ERROR = "error"

_ID_RE = re.compile(r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$")
_VERSION_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:[-+][0-9A-Za-z.-]+)?$")
_REQUIRE_RE = re.compile(
    r"^([a-z][a-z0-9]*(?:-[a-z0-9]+)*)(?:(>=|<=|==|>|<)\s*(\d+(?:\.\d+){0,2}))?$"
)
_API_VERSION_RE = re.compile(r"^(\d+)(?:\.(\d+))?(?:\.(\d+))?$")
_MODULE_RE = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*(?::[A-Za-z_][A-Za-z0-9_.]*)?$"
)
_PY_ENTRYPOINT_RE = re.compile(
    r"^(?:\./)?[A-Za-z0-9_][A-Za-z0-9_./-]*\.py(?::[A-Za-z_][A-Za-z0-9_.]*)?$"
)
# Artifact ids use the ``kind:id`` convention (e.g. ``review_section:garmin.health``)
# or a bare lowercase id (e.g. ``links``); whitespace is never allowed.
_ARTIFACT_ID_RE = re.compile(r"^[a-z][a-z0-9_-]*(?::[A-Za-z0-9][A-Za-z0-9_.:/-]*)?$")


def _valid_entrypoint(value: str) -> bool:
    return bool(_MODULE_RE.fullmatch(value) or _PY_ENTRYPOINT_RE.fullmatch(value))


class PluginManifestError(ValueError):
    """Raised when a plugin manifest cannot be loaded or validated."""


@dataclass(frozen=True)
class PluginRecord:
    """One discovered plugin plus its computed lifecycle status."""

    id: str
    manifest: PluginManifest | None
    source: str
    status: str
    error: str | None = None
    path: str | None = None
    enabled: bool = False
    loaded: bool = False
    entry_point_name: str | None = None
    conflict_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        manifest = self.manifest
        return {
            "id": self.id,
            "name": manifest.name if manifest is not None else self.id,
            "version": manifest.version if manifest is not None else "",
            "api_version": manifest.api_version if manifest is not None else "",
            "description": manifest.description if manifest is not None else "",
            "status": self.status,
            "source": self.source,
            "enabled": self.enabled,
            "loaded": self.loaded,
            "entrypoint": (
                (manifest.entrypoint or manifest.module) if manifest is not None else None
            ),
            "entry_point_name": self.entry_point_name,
            "error": self.error,
            "path": self.path,
            "requires": list(manifest.requires) if manifest is not None else [],
            "provides": list(manifest.provides) if manifest is not None else [],
            "consumes": list(manifest.consumes) if manifest is not None else [],
            "conflicts_with": list(manifest.conflicts_with) if manifest is not None else [],
            "conflict_reason": self.conflict_reason,
            "capabilities": dict(manifest.capabilities) if manifest is not None else {},
            "contributions": _contributions_to_json(manifest) if manifest is not None else {},
        }


def _contributions_to_json(manifest: PluginManifest) -> dict[str, Any] | list[Any]:
    if isinstance(manifest.contributions, dict):
        return dict(manifest.contributions)
    return list(manifest.contributions)


def _api_version_compatible(value: str) -> bool:
    match = _API_VERSION_RE.fullmatch(value)
    if match is None:
        return False
    return int(match.group(1)) == int(API_VERSION)


def _parse_version(value: str) -> tuple[int, int, int]:
    """Parse a semver-ish string into a comparable numeric triple."""

    core = value.split("+", 1)[0].split("-", 1)[0]
    parts = core.split(".")
    if not 1 <= len(parts) <= 3 or not all(part.isdigit() for part in parts):
        raise PluginManifestError(f"无效的版本号: {value!r}")
    numbers = [int(part) for part in parts]
    while len(numbers) < 3:
        numbers.append(0)
    return numbers[0], numbers[1], numbers[2]


@dataclass(frozen=True)
class PluginRequirement:
    """One parsed ``requires`` entry such as ``capture>=1.0``."""

    plugin_id: str
    operator: str | None = None
    version: str | None = None

    def satisfied_by(self, version: str) -> bool:
        if self.operator is None or self.version is None:
            return True
        current = _parse_version(version)
        expected = _parse_version(self.version)
        if self.operator == ">=":
            return current >= expected
        if self.operator == "<=":
            return current <= expected
        if self.operator == ">":
            return current > expected
        if self.operator == "<":
            return current < expected
        return current == expected


def parse_requirement(text: str) -> PluginRequirement:
    """Parse a ``requires`` entry (``id`` or ``id<op><version>``)."""

    if not isinstance(text, str):
        raise PluginManifestError("requires 条目必须是字符串")
    raw = text.strip()
    match = _REQUIRE_RE.fullmatch(raw)
    if match is None:
        raise PluginManifestError(
            f"无效的 requires 条目: {text!r}（示例: 'capture' 或 'capture>=1.0'）"
        )
    plugin_id, operator, version = match.groups()
    if operator is not None and version is not None:
        _parse_version(version)
    return PluginRequirement(plugin_id=plugin_id, operator=operator, version=version)


def _normalize_capabilities(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise PluginManifestError("capabilities 必须是表")
    normalized: dict[str, Any] = {}
    for key, item in value.items():
        if not isinstance(key, str) or not key.strip():
            raise PluginManifestError("capabilities 的键必须是非空字符串")
        if isinstance(item, bool):
            normalized[key] = item
        elif isinstance(item, Mapping):
            normalized[key] = dict(item)
        else:
            raise PluginManifestError(f"capabilities.{key} 必须是布尔值或表")
    return normalized


def _normalize_contributions(value: Any) -> dict[str, Any] | list[Any]:
    if value is None:
        return {}
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, list):
        return list(value)
    raise PluginManifestError("contributions 必须是表或数组")


def _normalize_artifacts(value: Any, field_name: str) -> tuple[str, ...]:
    """Validate ``provides``/``consumes``: non-empty ``kind:id`` strings, no duplicates."""

    if isinstance(value, str) or not isinstance(value, (list, tuple)):
        raise PluginManifestError(f"{field_name} 必须是字符串数组")
    normalized: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str):
            raise PluginManifestError(f"{field_name} 必须是字符串数组")
        clean = item.strip()
        if not clean or _ARTIFACT_ID_RE.fullmatch(clean) is None:
            raise PluginManifestError(
                f"无效的 {field_name} 条目: {item!r}（须为非空 artifact id，推荐 kind:id，"
                "例如 'review_section:garmin.health'）"
            )
        if clean in seen:
            raise PluginManifestError(f"{field_name} 存在重复条目: {clean!r}")
        seen.add(clean)
        normalized.append(clean)
    return tuple(normalized)


def _normalize_conflicts(value: Any, plugin_id: str) -> tuple[str, ...]:
    """Validate ``conflicts_with``: kebab-case plugin ids, no duplicates/self."""

    if isinstance(value, str) or not isinstance(value, (list, tuple)):
        raise PluginManifestError("conflicts_with 必须是字符串数组")
    normalized: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str):
            raise PluginManifestError("conflicts_with 必须是字符串数组")
        clean = item.strip()
        if not clean or _ID_RE.fullmatch(clean) is None:
            raise PluginManifestError(
                f"无效的 conflicts_with 条目: {item!r}（须为 kebab-case 插件 id）"
            )
        if clean == plugin_id:
            raise PluginManifestError("conflicts_with 不能包含插件自身")
        if clean in seen:
            raise PluginManifestError(f"conflicts_with 存在重复条目: {clean!r}")
        seen.add(clean)
        normalized.append(clean)
    return tuple(normalized)


CONFIG_FIELD_TYPES = ("string", "text", "boolean", "integer", "number", "path", "select")


def _validate_config_default(key: str, field_type: str, default: Any, options: Any) -> None:
    label = f"config_schema.{key}.default"
    if field_type == "boolean":
        if not isinstance(default, bool):
            raise PluginManifestError(f"{label} 必须是布尔值")
    elif field_type == "integer":
        if isinstance(default, bool) or not isinstance(default, int):
            raise PluginManifestError(f"{label} 必须是整数")
    elif field_type == "number":
        if (
            isinstance(default, bool)
            or not isinstance(default, (int, float))
            or not math.isfinite(float(default))
        ):
            raise PluginManifestError(f"{label} 必须是有限数字")
    elif field_type == "select":
        if not isinstance(default, str) or not isinstance(options, list) or default not in options:
            raise PluginManifestError(f"{label} 必须是 options 中的字符串")
    elif not isinstance(default, str):
        raise PluginManifestError(f"{label} 必须是字符串")


def _normalize_config_schema(value: Any) -> dict[str, dict[str, Any]]:
    """Validate and normalize ``[plugin.config_schema.<key>]`` declarations."""

    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise PluginManifestError("config_schema 必须是表")
    normalized: dict[str, dict[str, Any]] = {}
    for key, raw in value.items():
        if not isinstance(key, str) or not key.strip():
            raise PluginManifestError("config_schema 的键必须是非空字符串")
        if not isinstance(raw, Mapping):
            raise PluginManifestError(f"config_schema.{key} 必须是表")
        field_type = raw.get("type", "string")
        if not isinstance(field_type, str) or field_type not in CONFIG_FIELD_TYPES:
            supported = "/".join(CONFIG_FIELD_TYPES)
            raise PluginManifestError(
                f"config_schema.{key}.type 无效: {field_type!r}（支持 {supported}）"
            )
        spec: dict[str, Any] = {"type": field_type}
        label = raw.get("label", key)
        if not isinstance(label, str) or not label.strip():
            raise PluginManifestError(f"config_schema.{key}.label 必须是非空字符串")
        spec["label"] = label.strip()
        required = raw.get("required", False)
        if not isinstance(required, bool):
            raise PluginManifestError(f"config_schema.{key}.required 必须是布尔值")
        spec["required"] = required
        restart_required = raw.get("restart_required", False)
        if not isinstance(restart_required, bool):
            raise PluginManifestError(f"config_schema.{key}.restart_required 必须是布尔值")
        spec["restart_required"] = restart_required
        for text_key in ("help", "placeholder"):
            if text_key in raw:
                if not isinstance(raw[text_key], str):
                    raise PluginManifestError(f"config_schema.{key}.{text_key} 必须是字符串")
                spec[text_key] = raw[text_key]
        options = raw.get("options")
        if field_type == "select":
            if (
                not isinstance(options, list)
                or not options
                or not all(isinstance(option, str) and option for option in options)
            ):
                raise PluginManifestError(
                    f"config_schema.{key}.options 必须是非空字符串数组（select 类型必填）"
                )
            spec["options"] = list(options)
        elif options is not None:
            if not isinstance(options, list) or not all(
                isinstance(option, str) for option in options
            ):
                raise PluginManifestError(f"config_schema.{key}.options 必须是字符串数组")
            spec["options"] = list(options)
        if "default" in raw:
            default = raw["default"]
            _validate_config_default(key, field_type, default, options)
            spec["default"] = default
        normalized[key] = spec
    return normalized


def _optional_str(data: Mapping[str, Any], key: str) -> str | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise PluginManifestError(f"{key} 必须是字符串")
    stripped = value.strip()
    return stripped or None


@dataclass(frozen=True)
class PluginManifest:
    """Minimal plugin manifest validated on construction."""

    id: str
    name: str
    version: str
    api_version: str = API_VERSION
    description: str = ""
    entrypoint: str | None = None
    module: str | None = None
    requires: tuple[str, ...] = ()
    provides: tuple[str, ...] = ()
    consumes: tuple[str, ...] = ()
    conflicts_with: tuple[str, ...] = ()
    capabilities: dict[str, Any] = field(default_factory=dict)
    contributions: dict[str, Any] | list[Any] = field(default_factory=dict)
    config_schema: dict[str, Any] = field(default_factory=dict)
    enabled: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or _ID_RE.fullmatch(self.id) is None:
            raise PluginManifestError(
                f"无效的插件 id: {self.id!r}（须为 kebab-case，例如 'radar'）"
            )
        if not isinstance(self.name, str) or not self.name.strip():
            raise PluginManifestError("插件 name 不能为空")
        if not isinstance(self.version, str) or _VERSION_RE.fullmatch(self.version) is None:
            raise PluginManifestError(
                f"无效的插件 version: {self.version!r}（须为 semver，如 0.1.0）"
            )
        if not isinstance(self.api_version, str) or not self.api_version.strip():
            raise PluginManifestError("插件 api_version 不能为空")
        if not _api_version_compatible(self.api_version.strip()):
            raise PluginManifestError(
                f"不兼容的插件 api_version: {self.api_version!r}（当前内核支持 {API_VERSION}）"
            )
        if self.description is None:
            description = ""
        elif isinstance(self.description, str):
            description = self.description
        else:
            raise PluginManifestError("description 必须是字符串")
        for key, value in (("entrypoint", self.entrypoint), ("module", self.module)):
            if value is not None and (not isinstance(value, str) or not _valid_entrypoint(value)):
                raise PluginManifestError(
                    f"无效的 {key}: {value!r}（须为 module:attr 或 plugin.py[:attr] 形式）"
                )
        if isinstance(self.requires, str):
            raise PluginManifestError("requires 必须是字符串数组")
        requires = tuple(self.requires)
        for item in requires:
            parse_requirement(item)
        provides = _normalize_artifacts(self.provides, "provides")
        consumes = _normalize_artifacts(self.consumes, "consumes")
        conflicts_with = _normalize_conflicts(self.conflicts_with, self.id)
        capabilities = _normalize_capabilities(self.capabilities)
        contributions = _normalize_contributions(self.contributions)
        config_schema = _normalize_config_schema(self.config_schema)
        if not isinstance(self.enabled, bool):
            raise PluginManifestError("enabled 必须是布尔值")
        object.__setattr__(self, "name", self.name.strip())
        object.__setattr__(self, "version", self.version.strip())
        object.__setattr__(self, "api_version", self.api_version.strip())
        object.__setattr__(self, "description", description.strip())
        object.__setattr__(self, "requires", requires)
        object.__setattr__(self, "provides", provides)
        object.__setattr__(self, "consumes", consumes)
        object.__setattr__(self, "conflicts_with", conflicts_with)
        object.__setattr__(self, "capabilities", capabilities)
        object.__setattr__(self, "contributions", contributions)
        object.__setattr__(self, "config_schema", config_schema)

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any], *, context: str = "") -> PluginManifest:
        """Build a manifest from a TOML-like mapping.

        Both flat files (fields at top level) and the ADR-002 shape with a
        ``[plugin]`` table are accepted.  Unknown keys are ignored for forward
        compatibility; invalid field values raise :class:`PluginManifestError`.
        """

        if not isinstance(data, Mapping):
            raise PluginManifestError("插件清单必须是表")
        prefix = f"{context}: " if context else ""
        raw: Mapping[str, Any] = data
        plugin_table = data.get("plugin")
        if plugin_table is not None:
            if not isinstance(plugin_table, Mapping):
                raise PluginManifestError(f"{prefix}[plugin] 必须是表")
            merged: dict[str, Any] = {
                key: value
                for key, value in data.items()
                if key not in {"plugin", "capabilities", "contributions", "config_schema"}
            }
            merged.update(plugin_table)
            for key in ("capabilities", "contributions", "config_schema"):
                if key not in merged and key in data:
                    merged[key] = data[key]
            raw = merged

        plugin_id = raw.get("id")
        if not isinstance(plugin_id, str) or not plugin_id.strip():
            raise PluginManifestError(f"{prefix}缺少插件 id")
        version = raw.get("version")
        if not isinstance(version, str) or not version.strip():
            raise PluginManifestError(f"{prefix}缺少插件 version")
        name_value = raw.get("name", plugin_id)
        if not isinstance(name_value, str):
            raise PluginManifestError(f"{prefix}name 必须是字符串")
        api_value = raw.get("api_version", API_VERSION)
        if not isinstance(api_value, str):
            raise PluginManifestError(f"{prefix}api_version 必须是字符串")
        description_value = raw.get("description", "")
        if description_value is None:
            description_value = ""
        if not isinstance(description_value, str):
            raise PluginManifestError(f"{prefix}description 必须是字符串")
        enabled_value = raw.get("enabled", True)
        if not isinstance(enabled_value, bool):
            raise PluginManifestError(f"{prefix}enabled 必须是布尔值")
        requires_value = raw.get("requires", [])
        if not isinstance(requires_value, list) or not all(
            isinstance(item, str) for item in requires_value
        ):
            raise PluginManifestError(f"{prefix}requires 必须是字符串数组")

        def _list_field(field_name: str) -> list[str]:
            value = raw.get(field_name, [])
            if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                raise PluginManifestError(f"{prefix}{field_name} 必须是字符串数组")
            return value

        provides_value = _list_field("provides")
        consumes_value = _list_field("consumes")
        conflicts_value = _list_field("conflicts_with")
        try:
            return cls(
                id=plugin_id.strip(),
                name=name_value,
                version=version,
                api_version=api_value,
                description=description_value,
                entrypoint=_optional_str(raw, "entrypoint"),
                module=_optional_str(raw, "module"),
                requires=tuple(requires_value),
                provides=tuple(provides_value),
                consumes=tuple(consumes_value),
                conflicts_with=tuple(conflicts_value),
                capabilities=raw.get("capabilities", {}),
                contributions=raw.get("contributions", {}),
                config_schema=raw.get("config_schema", {}),
                enabled=enabled_value,
            )
        except PluginManifestError as exc:
            raise PluginManifestError(f"{prefix}{exc}") from exc

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "version": self.version,
            "api_version": self.api_version,
            "description": self.description,
            "entrypoint": self.entrypoint,
            "module": self.module,
            "requires": list(self.requires),
            "provides": list(self.provides),
            "consumes": list(self.consumes),
            "conflicts_with": list(self.conflicts_with),
            "capabilities": dict(self.capabilities),
            "contributions": _contributions_to_json(self),
            "config_schema": _config_schema_to_json(self.config_schema),
            "enabled": self.enabled,
        }


def is_plugin_enabled(manifest: PluginManifest, config: PluginsConfig) -> bool:
    """Evaluate the plugin enabled-state precedence chain.

    ``plugins-state.json`` state overrides > ``[plugins.<id>] enabled`` /
    config enabled list > ``[plugins] disabled`` > ``[plugins] enabled``
    whitelist > manifest ``enabled`` default.
    """

    if manifest.id in config.state_overrides:
        return config.state_overrides[manifest.id]
    if manifest.id in config.overrides:
        return config.overrides[manifest.id]
    if manifest.id in config.disabled:
        return False
    if config.enabled:
        return manifest.id in config.enabled
    return manifest.enabled


@dataclass
class _Candidate:
    manifest: PluginManifest
    source: str
    path: str | None = None
    entry_point_name: str | None = None


class PluginRegistry:
    """Discover, validate and order plugins without executing plugin code.

    Discovery is explicit via :meth:`discover` so callers decide when to scan
    the filesystem or entry points.  Every failure is recorded per plugin in
    :meth:`errors`; a failing plugin never aborts discovery.
    """

    def __init__(
        self,
        *,
        plugins_dir: Path | None = None,
        config: PluginsConfig | None = None,
    ) -> None:
        self._plugins_dir = plugins_dir
        self._config = config or PluginsConfig()
        self._records: dict[str, PluginRecord] = {}
        self._errors: dict[str, str] = {}
        self._order: list[str] = []
        self._candidates: dict[str, _Candidate] = {}
        self._base_records: dict[str, PluginRecord] = {}
        self._base_errors: dict[str, str] = {}
        self._runtime_failures: dict[str, str] = {}
        self._conflicts: list[dict[str, Any]] = []
        self._artifact_owners: dict[str, str] = {}

    @classmethod
    def from_config(cls, config: Config) -> PluginRegistry:
        """Create a registry using ``<project_root>/plugins`` and ``[plugins]``."""

        return cls(plugins_dir=config.project_root / "plugins", config=config.plugins)

    @property
    def plugins_dir(self) -> Path | None:
        return self._plugins_dir

    def set_config(self, config: PluginsConfig) -> None:
        """Replace the ``[plugins]`` config used to evaluate enabled state."""

        self._config = config

    def discover(
        self,
        *,
        entry_points: Iterable[importlib.metadata.EntryPoint] | None = None,
    ) -> list[PluginRecord]:
        """Discover local manifests and entry points, then resolve statuses."""

        self._records.clear()
        self._errors.clear()
        self._order.clear()
        self._base_records.clear()
        self._base_errors.clear()
        self._runtime_failures.clear()
        self._conflicts.clear()
        self._artifact_owners.clear()

        candidates: dict[str, _Candidate] = {}
        for path in self._iter_local_manifest_paths():
            try:
                manifest = self._load_local_manifest(path)
            except Exception as exc:  # isolate per plugin failure
                key = f"local:{path}"
                message = f"本地插件清单加载失败: {exc}"
                self._errors[key] = message
                self._records[key] = PluginRecord(
                    id=key,
                    manifest=None,
                    source=SOURCE_LOCAL,
                    status=STATUS_ERROR,
                    error=message,
                    path=str(path),
                )
                continue
            self._add_candidate(candidates, manifest, source=SOURCE_LOCAL, path=str(path))

        if entry_points is None:
            entry_points = importlib.metadata.entry_points(group=ENTRY_POINT_GROUP)
        for entry_point in entry_points:
            name = getattr(entry_point, "name", "<unknown>")
            try:
                manifest = _manifest_from_entry_point(entry_point)
            except Exception as exc:  # isolate per plugin failure
                key = f"entrypoint:{name}"
                message = f"entry point 插件加载失败: {exc}"
                self._errors[key] = message
                self._records[key] = PluginRecord(
                    id=key,
                    manifest=None,
                    source=SOURCE_ENTRY_POINT,
                    status=STATUS_ERROR,
                    error=message,
                )
                continue
            self._add_candidate(
                candidates,
                manifest,
                source=SOURCE_ENTRY_POINT,
                path=None,
                entry_point_name=getattr(entry_point, "name", None),
            )

        self._candidates = candidates
        self._finalize(candidates)
        self._base_records = {
            key: record for key, record in self._records.items() if key not in candidates
        }
        self._base_errors = {
            key: message for key, message in self._errors.items() if key not in candidates
        }
        return self.list()

    def recompute(self) -> list[PluginRecord]:
        """Re-evaluate statuses from already-discovered manifests/new config.

        Preserves ``loaded`` flags for plugins that remain healthy and enabled
        so runtime hot enable/disable does not re-import untouched plugins.
        Runtime load failures (``mark_failed``) are kept and propagated to
        their dependents until cleared or explicitly disabled.
        """

        if not self._candidates:
            return self.list()
        loaded_ids = {record.id for record in self._records.values() if record.loaded}
        self._records.clear()
        self._errors.clear()
        self._order.clear()
        self._conflicts.clear()
        self._artifact_owners.clear()
        self._records.update(self._base_records)
        self._errors.update(self._base_errors)
        for key in sorted(self._base_records):
            if key not in self._order:
                self._order.append(key)
        self._finalize(self._candidates)
        self._apply_runtime_failures()
        for plugin_id in loaded_ids:
            current = self._records.get(plugin_id)
            if current is not None and current.status == STATUS_ENABLED:
                self.mark_loaded(plugin_id, loaded=True)
        return self.list()

    def manifests(self) -> dict[str, PluginManifest]:
        """Return discovered manifests keyed by plugin id (candidate set)."""

        return {plugin_id: cand.manifest for plugin_id, cand in self._candidates.items()}

    def clear_failure(self, plugin_id: str) -> None:
        """Clear a recorded runtime load failure (used before retry/disable)."""

        self._runtime_failures.pop(plugin_id, None)
        record = self._records.get(plugin_id)
        if record is not None and record.status == STATUS_ERROR:
            self._errors.pop(plugin_id, None)

    def _apply_runtime_failures(self) -> None:
        if not self._runtime_failures:
            return
        manifests = self.manifests()
        messages: dict[str, str] = {}
        for plugin_id, error in self._runtime_failures.items():
            if plugin_id not in manifests:
                continue
            record = self._records.get(plugin_id)
            if record is not None and record.status == STATUS_DISABLED:
                continue
            messages[plugin_id] = error
        changed = True
        while changed:
            changed = False
            for plugin_id, manifest in manifests.items():
                if plugin_id in messages:
                    continue
                record = self._records.get(plugin_id)
                if record is None or record.status == STATUS_DISABLED:
                    continue
                for raw_requirement in manifest.requires:
                    requirement = parse_requirement(raw_requirement)
                    if requirement.plugin_id in messages:
                        messages[plugin_id] = f"依赖插件加载失败: {requirement.plugin_id}"
                        changed = True
                        break
        for plugin_id, message in messages.items():
            candidate = self._candidates[plugin_id]
            self._errors[plugin_id] = message
            self._records[plugin_id] = PluginRecord(
                id=plugin_id,
                manifest=candidate.manifest,
                source=candidate.source,
                status=STATUS_ERROR,
                error=message,
                path=candidate.path,
                enabled=False,
                loaded=False,
                entry_point_name=candidate.entry_point_name,
            )
            if plugin_id not in self._order:
                self._order.append(plugin_id)

    def _iter_local_manifest_paths(self) -> list[Path]:
        root = self._plugins_dir
        if root is None or not root.is_dir():
            return []
        paths: list[Path] = []
        try:
            children = sorted(root.iterdir())
        except OSError as exc:
            key = f"local:{root}"
            message = f"无法读取插件目录: {exc}"
            self._errors[key] = message
            self._records[key] = PluginRecord(
                id=key,
                manifest=None,
                source=SOURCE_LOCAL,
                status=STATUS_ERROR,
                error=message,
                path=str(root),
            )
            return []
        for child in children:
            if child.is_dir():
                candidate = child / MANIFEST_FILENAME
                if candidate.is_file():
                    paths.append(candidate)
            elif child.is_file() and child.suffix == ".toml":
                paths.append(child)
        return paths

    def _load_local_manifest(self, path: Path) -> PluginManifest:
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise PluginManifestError(f"无法读取 {path}: {exc}") from exc
        return PluginManifest.from_mapping(data, context=str(path))

    def _add_candidate(
        self,
        candidates: dict[str, _Candidate],
        manifest: PluginManifest,
        *,
        source: str,
        path: str | None,
        entry_point_name: str | None = None,
    ) -> None:
        if manifest.id in candidates:
            existing = candidates[manifest.id]
            key = f"duplicate:{manifest.id}:{source}"
            message = (
                f"重复的插件 id {manifest.id!r}（已由 {existing.source} 提供，"
                f"忽略来自 {source} 的定义）"
            )
            self._errors[key] = message
            self._records[key] = PluginRecord(
                id=key,
                manifest=manifest,
                source=source,
                status=STATUS_ERROR,
                error=message,
                path=path,
            )
            return
        candidates[manifest.id] = _Candidate(
            manifest=manifest,
            source=source,
            path=path,
            entry_point_name=entry_point_name,
        )

    def _is_enabled(self, manifest: PluginManifest) -> bool:
        return is_plugin_enabled(manifest, self._config)

    def _finalize(self, candidates: dict[str, _Candidate]) -> None:
        manifests = {plugin_id: cand.manifest for plugin_id, cand in candidates.items()}
        requested_enabled = {
            plugin_id: self._is_enabled(manifest) for plugin_id, manifest in manifests.items()
        }
        # Declarative conflict surrender: if plugin A declares ``conflicts_with``
        # including plugin B and B is discovered and requested enabled, A steps
        # aside (shadowed/disabled) and does not load or register providers.
        # Symmetric mutual declarations are resolved deterministically: the
        # plugin that explicitly declares the conflict steps aside unless both
        # declare each other, in which case only the lexicographically greater
        # id steps aside (one owner remains active).
        shadowed_by: dict[str, str] = {}
        changed = True
        while changed:
            changed = False
            for plugin_id in sorted(manifests):
                if plugin_id in shadowed_by or not requested_enabled.get(plugin_id, False):
                    continue
                active_blockers: list[str] = []
                for blocker in manifests[plugin_id].conflicts_with:
                    if blocker not in manifests or not requested_enabled.get(blocker, False):
                        continue
                    if blocker in shadowed_by:
                        continue
                    mutual = plugin_id in manifests[blocker].conflicts_with
                    if mutual and plugin_id < blocker:
                        # Both declare the conflict: keep the smaller id active.
                        continue
                    active_blockers.append(blocker)
                if active_blockers:
                    shadowed_by[plugin_id] = active_blockers[0]
                    changed = True
        enabled_map = {
            plugin_id: requested_enabled[plugin_id] and plugin_id not in shadowed_by
            for plugin_id in manifests
        }
        problems: dict[str, str] = {}

        # Direct dependency problems: missing, disabled, or version mismatch.
        # Disabled plugins are not loaded, so their dependencies are not checked.
        for plugin_id, manifest in manifests.items():
            if not enabled_map[plugin_id]:
                continue
            for raw_requirement in manifest.requires:
                requirement = parse_requirement(raw_requirement)
                target = manifests.get(requirement.plugin_id)
                if target is None:
                    problems.setdefault(
                        plugin_id,
                        f"缺少依赖插件: {requirement.plugin_id}（来自 {raw_requirement}）",
                    )
                    continue
                if not enabled_map.get(requirement.plugin_id, False):
                    problems.setdefault(plugin_id, f"依赖插件已被禁用: {requirement.plugin_id}")
                    continue
                if not requirement.satisfied_by(target.version):
                    problems.setdefault(
                        plugin_id,
                        f"依赖版本不满足: {raw_requirement}（当前 {target.version}）",
                    )

        # Cycle detection over declared dependencies present in the manifest set.
        cycle_members: set[str] = set()
        visiting: list[str] = []
        visited: set[str] = set()

        def visit(plugin_id: str) -> None:
            if plugin_id in visited:
                return
            if plugin_id in visiting:
                start = visiting.index(plugin_id)
                cycle_members.update(visiting[start:])
                return
            visiting.append(plugin_id)
            for raw_requirement in manifests[plugin_id].requires:
                requirement = parse_requirement(raw_requirement)
                if requirement.plugin_id in manifests:
                    visit(requirement.plugin_id)
            visiting.pop()
            visited.add(plugin_id)

        for plugin_id in sorted(manifests):
            visit(plugin_id)
        for plugin_id in cycle_members:
            problems.setdefault(plugin_id, "插件依赖存在循环")

        # Propagate failures: a plugin depending on an errored plugin also errors.
        changed = True
        while changed:
            changed = False
            for plugin_id, manifest in manifests.items():
                if plugin_id in problems:
                    continue
                for raw_requirement in manifest.requires:
                    requirement = parse_requirement(raw_requirement)
                    if requirement.plugin_id in problems:
                        problems[plugin_id] = f"依赖插件加载失败: {requirement.plugin_id}"
                        changed = True
                        break

        # Topological order for healthy enabled plugins (deterministic by id).
        healthy_enabled = sorted(
            plugin_id
            for plugin_id in manifests
            if plugin_id not in problems and enabled_map[plugin_id]
        )
        ordered: list[str] = []
        placed: set[str] = set()
        remaining = list(healthy_enabled)
        while remaining:
            progressed = False
            for plugin_id in list(remaining):
                deps = {parse_requirement(item).plugin_id for item in manifests[plugin_id].requires}
                # Dependencies that are disabled/errored are handled above as errors,
                # so every dependency of a healthy plugin is in healthy_enabled.
                if deps <= placed:
                    ordered.append(plugin_id)
                    placed.add(plugin_id)
                    remaining.remove(plugin_id)
                    progressed = True
            if not progressed:
                # Should be unreachable after cycle detection; isolate defensively.
                for plugin_id in remaining:
                    problems[plugin_id] = "插件依赖存在循环"
                break

        for plugin_id in ordered:
            candidate = candidates[plugin_id]
            self._add_record(
                PluginRecord(
                    id=plugin_id,
                    manifest=candidate.manifest,
                    source=candidate.source,
                    status=STATUS_ENABLED,
                    error=None,
                    path=candidate.path,
                    enabled=True,
                    entry_point_name=candidate.entry_point_name,
                )
            )

        # Artifact ownership conflicts among *enabled* plugins: two plugins
        # providing the same artifact id without a conflicts_with declaration
        # are diagnosed (never silent); runtime duplicate-registration
        # isolation still keeps the service running.
        for plugin_id in ordered:
            for artifact in manifests[plugin_id].provides:
                owner = self._artifact_owners.get(artifact)
                if owner is not None and owner != plugin_id:
                    self._conflicts.append(
                        {
                            "kind": "duplicate_artifact",
                            "artifact": artifact,
                            "plugin": plugin_id,
                            "owner": owner,
                            "message": (
                                f"artifact '{artifact}' 同时由 {owner} 与 {plugin_id} 提供"
                            ),
                        }
                    )
                else:
                    self._artifact_owners[artifact] = plugin_id
        for plugin_id in sorted(shadowed_by):
            shadow_blocker = shadowed_by[plugin_id]
            reason = f"conflict_with:{shadow_blocker}"
            self._conflicts.append(
                {
                    "kind": "conflict_shadowed",
                    "plugin": plugin_id,
                    "blocker": blocker,
                    "reason": reason,
                    "message": (
                        f"插件 {plugin_id} 因 conflicts_with 声明让位给已启用插件 {shadow_blocker}"
                        f"（{reason}）"
                    ),
                }
            )

        for plugin_id in sorted(set(manifests) - set(ordered) - set(problems)):
            candidate = candidates[plugin_id]
            disabled_blocker = shadowed_by.get(plugin_id)
            self._add_record(
                PluginRecord(
                    id=plugin_id,
                    manifest=candidate.manifest,
                    source=candidate.source,
                    status=STATUS_DISABLED,
                    error=None,
                    path=candidate.path,
                    enabled=False,
                    entry_point_name=candidate.entry_point_name,
                    conflict_reason=(
                        f"conflict_with:{disabled_blocker}" if disabled_blocker else None
                    ),
                )
            )

        for plugin_id in sorted(problems):
            message = problems[plugin_id]
            candidate = candidates[plugin_id]
            self._errors[plugin_id] = message
            self._add_record(
                PluginRecord(
                    id=plugin_id,
                    manifest=candidate.manifest,
                    source=candidate.source,
                    status=STATUS_ERROR,
                    error=message,
                    path=candidate.path,
                    enabled=False,
                    entry_point_name=candidate.entry_point_name,
                )
            )

    def _add_record(self, record: PluginRecord) -> None:
        self._records[record.id] = record
        if record.id not in self._order:
            self._order.append(record.id)
        # Keep error records visible in the list (sorted) even when they were
        # recorded during raw discovery rather than during dependency resolution.
        for key in sorted(self._records):
            if self._records[key].status == STATUS_ERROR and key not in self._order:
                self._order.append(key)

    def register(
        self,
        manifest: PluginManifest,
        *,
        source: str = SOURCE_REGISTERED,
        path: str | None = None,
        enabled: bool | None = None,
    ) -> PluginRecord:
        """Register a manifest in memory (no imports, no dependency resolution)."""

        is_enabled = self._is_enabled(manifest) if enabled is None else enabled
        record = PluginRecord(
            id=manifest.id,
            manifest=manifest,
            source=source,
            status=STATUS_ENABLED if is_enabled else STATUS_DISABLED,
            error=None,
            path=path,
            enabled=is_enabled,
        )
        self._records[manifest.id] = record
        self._errors.pop(manifest.id, None)
        if manifest.id not in self._order:
            self._order.append(manifest.id)
        return record

    def mark_loaded(self, plugin_id: str, *, loaded: bool = True) -> PluginRecord | None:
        """Mark a healthy enabled plugin as loaded (or merely metadata-only)."""

        record = self._records.get(plugin_id)
        if record is None:
            return None
        if record.status == STATUS_ERROR:
            raise ValueError(f"插件 {plugin_id} 加载失败，不能标记为已加载: {record.error}")
        updated = PluginRecord(
            id=record.id,
            manifest=record.manifest,
            source=record.source,
            status=record.status,
            error=record.error,
            path=record.path,
            enabled=record.enabled,
            loaded=loaded,
            entry_point_name=record.entry_point_name,
        )
        self._records[plugin_id] = updated
        return updated

    def mark_failed(self, plugin_id: str, error: str) -> PluginRecord | None:
        """Record a runtime/load failure for a plugin and disable it."""

        record = self._records.get(plugin_id)
        if record is None:
            return None
        self._runtime_failures[plugin_id] = error
        self._errors[plugin_id] = error
        updated = PluginRecord(
            id=record.id,
            manifest=record.manifest,
            source=record.source,
            status=STATUS_ERROR,
            error=error,
            path=record.path,
            enabled=False,
            loaded=False,
            entry_point_name=record.entry_point_name,
        )
        self._records[plugin_id] = updated
        return updated

    def records(self) -> list[PluginRecord]:
        """Alias for :meth:`list` (readability for runtime callers)."""

        return self.list()

    def set_enabled(self, plugin_id: str, enabled: bool) -> PluginRecord:
        """Toggle a discovered plugin's in-memory status.

        Configuration (``[plugins.<id>] enabled`` or ``[plugins] disabled``) is
        the persistent source of truth; this only changes the current registry.
        """

        record = self._records.get(plugin_id)
        if record is None:
            raise KeyError(plugin_id)
        if record.status == STATUS_ERROR:
            raise ValueError(f"插件 {plugin_id} 加载失败，不能启用/禁用: {record.error}")
        updated = PluginRecord(
            id=record.id,
            manifest=record.manifest,
            source=record.source,
            status=STATUS_ENABLED if enabled else STATUS_DISABLED,
            error=record.error,
            path=record.path,
            enabled=enabled,
            loaded=False,
            entry_point_name=record.entry_point_name,
        )
        self._records[plugin_id] = updated
        return updated

    def apply_state(
        self, plugin_id: str, *, enabled: bool, error: str | None = None
    ) -> PluginRecord:
        """Force a discovered plugin's status for runtime hot enable/disable.

        Unlike :meth:`set_enabled` this also clears a previous runtime failure
        (used when an admin retries loading a failed plugin).
        """

        record = self._records.get(plugin_id)
        if record is None:
            raise KeyError(plugin_id)
        self._runtime_failures.pop(plugin_id, None)
        if error is not None:
            self._runtime_failures[plugin_id] = error
            self._errors[plugin_id] = error
            status = STATUS_ERROR
            enabled = False
        else:
            self._errors.pop(plugin_id, None)
            status = STATUS_ENABLED if enabled else STATUS_DISABLED
        updated = PluginRecord(
            id=record.id,
            manifest=record.manifest,
            source=record.source,
            status=status,
            error=error,
            path=record.path,
            enabled=enabled,
            loaded=False,
            entry_point_name=record.entry_point_name,
        )
        self._records[plugin_id] = updated
        return updated

    def list(self) -> list[PluginRecord]:
        """Return plugin records in dependency order (healthy enabled first)."""

        return [self._records[key] for key in self._order if key in self._records]

    def get(self, plugin_id: str) -> PluginRecord | None:
        return self._records.get(plugin_id)

    def errors(self) -> dict[str, str]:
        """Return ``{plugin id or source key: error message}`` for failed loads."""

        return dict(self._errors)

    def conflicts(self) -> builtins.list[dict[str, Any]]:
        """Return relationship diagnostics (duplicate artifacts, shadowed plugins)."""

        return [dict(item) for item in self._conflicts]

    def artifact_owners(self) -> dict[str, str]:
        """Return ``{artifact id: owning enabled plugin id}`` for unique owners."""

        return dict(self._artifact_owners)

    def required_by(self, plugin_id: str) -> builtins.list[str]:
        """Return sorted plugin ids whose ``requires`` references ``plugin_id``."""

        dependents: builtins.list[str] = []
        for other_id, candidate in sorted(self._candidates.items()):
            if other_id == plugin_id:
                continue
            if any(
                parse_requirement(item).plugin_id == plugin_id
                for item in candidate.manifest.requires
            ):
                dependents.append(other_id)
        return dependents

    def relationships(self, plugin_id: str) -> dict[str, Any]:
        """Describe one plugin's dependency / artifact / conflict relationships."""

        candidate = self._candidates.get(plugin_id)
        manifest = candidate.manifest if candidate is not None else None
        record = self._records.get(plugin_id)
        conflict_messages = [
            str(item.get("message", ""))
            for item in self._conflicts
            if plugin_id in {item.get("plugin"), item.get("owner"), item.get("blocker")}
        ]
        blocker: str | None = None
        if record is not None and record.conflict_reason:
            prefix, _, value = record.conflict_reason.partition(":")
            if prefix == "conflict_with":
                blocker = value
        return {
            "id": plugin_id,
            "requires": list(manifest.requires) if manifest is not None else [],
            "required_by": self.required_by(plugin_id) if manifest is not None else [],
            "provides": list(manifest.provides) if manifest is not None else [],
            "consumes": list(manifest.consumes) if manifest is not None else [],
            "conflicts_with": list(manifest.conflicts_with) if manifest is not None else [],
            "conflict_reason": record.conflict_reason if record is not None else None,
            "blocker": blocker,
            "conflicts": conflict_messages,
        }


def format_relationship_graph(relationships: Mapping[str, Any]) -> str:
    """Render :meth:`PluginRegistry.relationships` as an ASCII tree."""

    plugin_id = str(relationships.get("id", ""))
    lines = [f"plugin {plugin_id}"]

    def branch(label: str, items: list[str], *, last: bool) -> None:
        connector = "└─" if last else "├─"
        lines.append(f"{connector} {label}")
        indent = "   " if last else "│  "
        if not items:
            lines.append(f"{indent}└─ (无)")
            return
        for index, item in enumerate(items):
            prefix = "└─" if index == len(items) - 1 else "├─"
            lines.append(f"{indent}{prefix} {item}")

    branch("requires", list(relationships.get("requires", [])), last=False)
    branch("required_by", list(relationships.get("required_by", [])), last=False)
    branch("provides", list(relationships.get("provides", [])), last=False)
    branch("consumes", list(relationships.get("consumes", [])), last=False)
    conflicts = list(relationships.get("conflicts_with", []))
    branch("conflicts_with", conflicts, last=False)
    notes = []
    if relationships.get("conflict_reason"):
        notes.append(f"conflict_reason: {relationships['conflict_reason']}")
    notes.extend(str(message) for message in relationships.get("conflicts", []))
    branch("conflicts", notes, last=True)
    return "\n".join(lines)


def manifest_from_object(target: Any, *, context: str = "") -> PluginManifest | None:
    """Extract a manifest from a plugin object (class/instance) if it exposes one."""

    for attr in ("get_manifest", "manifest"):
        candidate = getattr(target, attr, None)
        if candidate is None:
            continue
        if callable(candidate) and not isinstance(candidate, type):
            try:
                candidate = candidate()
            except TypeError:
                continue
        if isinstance(candidate, PluginManifest):
            return candidate
        if isinstance(candidate, Mapping):
            return PluginManifest.from_mapping(candidate, context=context)
    return None


def _manifest_from_entry_point(entry_point: importlib.metadata.EntryPoint) -> PluginManifest:
    target: Any = entry_point.load()
    context = f"entry point {entry_point.name}"
    if isinstance(target, PluginManifest):
        return target
    if isinstance(target, Mapping):
        return PluginManifest.from_mapping(target, context=context)
    # Plugin class/instance exposing a manifest attribute or get_manifest().
    from_object = manifest_from_object(target, context=context)
    if from_object is not None:
        return from_object
    if callable(target):
        result = target()
        if isinstance(result, PluginManifest):
            return result
        if isinstance(result, Mapping):
            return PluginManifest.from_mapping(result, context=context)
        from_result = manifest_from_object(result, context=context)
        if from_result is not None:
            return from_result
        target = result
    raise PluginManifestError(
        f"entry point 必须提供 PluginManifest、映射或可调用对象，实际为 {type(target).__name__}"
    )


def load_plugins(config: Config) -> PluginRegistry:
    """Convenience helper: build and discover a registry from ``config``."""

    registry = PluginRegistry.from_config(config)
    registry.discover()
    return registry


PLUGIN_STATE_FILENAME = "plugins-state.json"


def plugin_state_path(config: Config) -> Path:
    return config.data_dir / PLUGIN_STATE_FILENAME


def _config_schema_to_json(schema: Mapping[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, spec in schema.items():
        item = dict(spec)
        if "options" in item:
            item["options"] = list(item["options"])
        result[key] = item
    return result


def _read_state_payload(path: Path) -> tuple[dict[str, bool], dict[str, dict[str, Any]]]:
    """Read ``plugins`` + ``configs`` from ``plugins-state.json`` (tolerant).

    Legacy files with only ``{"plugins": {...}}`` or a bare ``{id: bool}``
    mapping are accepted and yield empty ``configs``.
    """

    if not path.is_file():
        return {}, {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}, {}
    if not isinstance(raw, dict):
        return {}, {}
    if "plugins" in raw or "configs" in raw:
        entries: Any = raw.get("plugins", {})
    else:
        entries = raw
    plugins: dict[str, bool] = {}
    if isinstance(entries, dict):
        for key, value in entries.items():
            if not isinstance(key, str) or not isinstance(value, bool):
                continue
            canonical = canonical_plugin_id(key)
            if canonical != key and canonical in entries and isinstance(entries[canonical], bool):
                continue
            plugins[canonical] = value
    configs_raw = raw.get("configs", {})
    configs: dict[str, dict[str, Any]] = {}
    if isinstance(configs_raw, dict):
        for plugin_id, values in configs_raw.items():
            if not isinstance(plugin_id, str) or not isinstance(values, dict):
                continue
            canonical = canonical_plugin_id(plugin_id)
            if (
                canonical != plugin_id
                and canonical in configs_raw
                and isinstance(configs_raw[canonical], dict)
            ):
                configs[canonical] = {**values, **configs_raw[canonical]}
                continue
            configs[canonical] = dict(values)
    return plugins, configs


def _read_state_file(path: Path) -> dict[str, bool]:
    plugins, _configs = _read_state_payload(path)
    return plugins


def _read_nav_raw(path: Path) -> dict[str, list[str]]:
    """Read the optional ``nav`` section from ``plugins-state.json`` (tolerant)."""

    hidden: list[str] = []
    order: list[str] = []
    if not path.is_file():
        return {"hidden": hidden, "order": order}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"hidden": hidden, "order": order}
    if not isinstance(raw, dict) or not isinstance(raw.get("nav"), dict):
        return {"hidden": hidden, "order": order}
    nav = raw["nav"]
    for key, target in (("hidden", hidden), ("order", order)):
        values = nav.get(key)
        if not isinstance(values, list):
            continue
        for item in values:
            if isinstance(item, str) and item and item not in target:
                target.append(item)
    return {"hidden": hidden, "order": order}


def _write_state_payload(
    path: Path,
    plugins: Mapping[str, bool],
    configs: Mapping[str, Mapping[str, Any]],
    nav: Mapping[str, list[str]] | None = None,
) -> None:
    payload: dict[str, Any] = {"plugins": dict(sorted(plugins.items()))}
    if configs:
        payload["configs"] = {
            plugin_id: dict(values) for plugin_id, values in sorted(configs.items())
        }
    nav_payload: dict[str, list[str]] | None
    if nav is None:
        existing = _read_nav_raw(path)
        nav_payload = existing if (existing["hidden"] or existing["order"]) else None
    else:
        nav_payload = {
            "hidden": [str(item) for item in nav.get("hidden", []) if str(item)],
            "order": [str(item) for item in nav.get("order", []) if str(item)],
        }
        if not nav_payload["hidden"] and not nav_payload["order"]:
            nav_payload = None
    if nav_payload is not None:
        payload["nav"] = nav_payload
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def set_nav_preferences(
    config: Config,
    *,
    hidden: Iterable[str],
    order: Iterable[str],
) -> Path:
    """Persist sidebar navigation preferences under ``nav`` in the state file.

    ``plugins`` enable/disable booleans and ``configs`` are preserved.  Keys
    are nav entry hrefs (e.g. ``/agents`` or ``/periods``).
    """

    path = plugin_state_path(config)
    plugins, configs = _read_state_payload(path)
    clean_hidden = list(dict.fromkeys(str(item) for item in hidden if str(item)))
    clean_order = list(dict.fromkeys(str(item) for item in order if str(item)))
    _write_state_payload(path, plugins, configs, nav={"hidden": clean_hidden, "order": clean_order})
    return path


def set_plugins_enabled(config: Config, states: Mapping[str, bool]) -> Path:
    """Persist multiple plugin enable/disable states atomically."""

    path = plugin_state_path(config)
    current, configs = _read_state_payload(path)
    for plugin_id, enabled in states.items():
        current[canonical_plugin_id(plugin_id)] = bool(enabled)
    _write_state_payload(path, current, configs)
    return path


def set_plugin_config(config: Config, plugin_id: str, values: Mapping[str, Any]) -> Path:
    """Persist one plugin's config under ``configs[plugin_id]`` atomically.

    Existing plugin enable/disable booleans and other plugins' configs are
    preserved; the target plugin's config is replaced with ``values``.
    """

    if not isinstance(plugin_id, str) or not plugin_id.strip():
        raise ValueError("plugin_id 必须是非空字符串")
    plugin_id = canonical_plugin_id(plugin_id)
    path = plugin_state_path(config)
    plugins, configs = _read_state_payload(path)
    configs[plugin_id] = dict(values)
    _write_state_payload(path, plugins, configs)
    return path


def set_plugin_enabled(config: Config, plugin_id: str, enabled: bool) -> Path:
    """Persist ``plugin_id`` enable/disable in ``<data_dir>/plugins-state.json``.

    A JSON sidecar is used instead of rewriting ``task-center.toml`` so user
    comments and formatting are preserved.  The state has the highest
    precedence when loading configuration and is compatible with old configs.
    """

    return set_plugins_enabled(config, {plugin_id: enabled})
