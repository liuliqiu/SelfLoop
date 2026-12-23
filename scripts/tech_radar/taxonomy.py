"""Taxonomy loader for the radar tool (``radar.toml`` single-file format).

``radar.toml`` declares both chapter metadata (``[categories.<key>]`` in
declaration order with ``label``/``description``/``priority``) and
classification rules (``tags``/``keywords`` per category, optional
``[scoring]``, ``[source_defaults]`` and ``[fallback].category``).
``topic_rules`` validates the rules and supplies built-in mechanism defaults.

Legacy ``scripts/tech_radar/taxonomy.toml`` files (``[[categories]]`` array
with only ``key``/``label``/``description``/``priority``/``threshold``) are
still accepted; their rules fall back to the built-in defaults.  Deprecated
``[[categories.keywords]]`` and ``[source_priors.*]`` blocks are ignored so
existing local overrides do not break.
"""

from __future__ import annotations

import hashlib
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .topic_rules import RuleSet, TopicRulesError, builtin_rule_set, rules_from_mapping


class TaxonomyError(ValueError):
    """Raised when a taxonomy/rules file is invalid."""


@dataclass(frozen=True, slots=True)
class CategoryConfig:
    key: str
    label: str
    description: str
    priority: int
    threshold: float = 0.0


@dataclass(frozen=True, slots=True)
class Taxonomy:
    path: Path
    sha256: str
    categories: tuple[CategoryConfig, ...]
    rules: RuleSet | None = None

    @property
    def keys(self) -> tuple[str, ...]:
        return tuple(category.key for category in self.categories)

    def category(self, key: str) -> CategoryConfig | None:
        for category in self.categories:
            if category.key == key:
                return category
        return None

    def label(self, key: str) -> str:
        category = self.category(key)
        return category.label if category is not None else key

    def effective_rules(self) -> RuleSet:
        if self.rules is not None:
            return self.rules
        return builtin_rule_set(self.keys)


def _parse_categories(data: dict[str, Any], path: Path) -> tuple[list[CategoryConfig], bool]:
    categories_raw = data.get("categories")
    legacy = False
    if isinstance(categories_raw, list):
        legacy = True
        if not categories_raw:
            raise TaxonomyError(f"{path}: categories 必须是非空数组")
        items: list[tuple[str, Any, str]] = []
        for index, item in enumerate(categories_raw):
            if not isinstance(item, dict):
                raise TaxonomyError(f"{path}: categories[{index}] 必须是表")
            key = _required_str(item, "key", f"categories[{index}]")
            items.append((key, item, f"categories[{index}]"))
    elif isinstance(categories_raw, dict):
        if not categories_raw:
            raise TaxonomyError("分类配置必须至少包含一个 [categories.<key>] 表")
        items = []
        seen: set[str] = set()
        for raw_key, item in categories_raw.items():
            key = _required_str({"key": raw_key}, "key", "categories")
            if key in seen:
                raise TaxonomyError(f"分类 key 重复: {key}")
            seen.add(key)
            if not isinstance(item, dict):
                raise TaxonomyError(f"categories.{key} 必须是表")
            items.append((key, item, f"categories.{key}"))
    else:
        raise TaxonomyError("必须提供 [categories.<key>] 分类表（或旧 [[categories]] 数组）")

    categories: list[CategoryConfig] = []
    seen_keys: set[str] = set()
    for key, item, prefix in items:
        if key in seen_keys:
            raise TaxonomyError(f"分类 key 重复: {key}")
        seen_keys.add(key)
        label = _required_str(item, "label", prefix)
        description = item.get("description", "")
        if description is None:
            description = ""
        if not isinstance(description, str):
            raise TaxonomyError(f"{prefix}.description 必须是字符串")
        raw_priority = item.get("priority", 0)
        if isinstance(raw_priority, bool) or not isinstance(raw_priority, int):
            raise TaxonomyError(f"{prefix}.priority 必须是整数")
        threshold = _float_value(item.get("threshold", 0.0), f"{prefix}.threshold")
        if threshold < 0:
            raise TaxonomyError(f"{prefix}.threshold 不能小于 0")
        categories.append(
            CategoryConfig(
                key=key,
                label=label,
                description=description.strip(),
                priority=raw_priority,
                threshold=threshold,
            )
        )
    return categories, legacy


def load_taxonomy(path: str | Path) -> Taxonomy:
    taxonomy_path = Path(path).expanduser().resolve()
    try:
        raw = taxonomy_path.read_bytes()
    except OSError as exc:
        raise TaxonomyError(f"无法读取分类配置 {taxonomy_path}: {exc}") from exc
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except tomllib.TOMLDecodeError as exc:
        message = str(exc)
        lowered_message = message.lower()
        if (
            "overwrite a value" in lowered_message
            or "already exists" in lowered_message
            or "twice" in lowered_message
            or "duplicate" in lowered_message
        ):
            raise TaxonomyError(
                f"无法解析分类配置 {taxonomy_path}: 分类 key 重复（TOML 不允许重复键）: {exc}"
            ) from exc
        raise TaxonomyError(f"无法解析分类配置 {taxonomy_path}: {exc}") from exc
    except UnicodeDecodeError as exc:
        raise TaxonomyError(f"无法解析分类配置 {taxonomy_path}: {exc}") from exc
    if not isinstance(data, dict):
        raise TaxonomyError(f"分类配置必须是 TOML 表: {taxonomy_path}")

    categories, legacy = _parse_categories(data, taxonomy_path)
    try:
        if legacy:
            # Legacy taxonomy preserves the legacy built-in rules unless the
            # file explicitly provides [source_defaults]/[fallback]/[scoring].
            if not any(key in data for key in ("source_defaults", "fallback", "scoring")):
                rules = builtin_rule_set([category.key for category in categories])
            else:
                legacy_data = dict(data)
                legacy_data["categories"] = [
                    {"key": category.key, **legacy_data.get("categories", [])[index]}
                    for index, category in enumerate(categories)
                ]
                rules = rules_from_mapping(legacy_data, path=str(taxonomy_path))
        else:
            rules = rules_from_mapping(data, path=str(taxonomy_path))
    except TopicRulesError as exc:
        raise TaxonomyError(str(exc)) from exc
    return Taxonomy(
        path=taxonomy_path,
        sha256=hashlib.sha256(raw).hexdigest(),
        categories=tuple(categories),
        rules=rules,
    )


def _required_str(data: dict[str, Any], key: str, prefix: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise TaxonomyError(f"{prefix}.{key} 必须是非空字符串")
    return value.strip()


def _float_value(value: object, name: str) -> float:
    if isinstance(value, bool):
        raise TaxonomyError(f"{name} 必须是数字")
    try:
        return float(str(value))
    except (TypeError, ValueError) as exc:
        raise TaxonomyError(f"{name} 必须是数字") from exc
