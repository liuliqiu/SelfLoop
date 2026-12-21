"""Category metadata for the tech radar.

Classification rules live in ``topic_rules.py``.  This module only loads the
chapter order, labels, descriptions and tie-break priorities from
``taxonomy.toml``.

Legacy ``[[categories.keywords]]`` and ``[source_priors.*]`` blocks in custom
taxonomy files are accepted but ignored, so existing local overrides do not
break.
"""

from __future__ import annotations

import hashlib
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class TaxonomyError(ValueError):
    """Raised when taxonomy.toml is invalid."""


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


def load_taxonomy(path: str | Path) -> Taxonomy:
    taxonomy_path = Path(path).expanduser().resolve()
    try:
        raw = taxonomy_path.read_bytes()
    except OSError as exc:
        raise TaxonomyError(f"无法读取分类配置 {taxonomy_path}: {exc}") from exc
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise TaxonomyError(f"无法解析分类配置 {taxonomy_path}: {exc}") from exc

    categories_raw = data.get("categories")
    if not isinstance(categories_raw, list) or not categories_raw:
        raise TaxonomyError("taxonomy.categories 必须是非空数组")

    categories: list[CategoryConfig] = []
    seen: set[str] = set()
    for index, item in enumerate(categories_raw):
        if not isinstance(item, dict):
            raise TaxonomyError(f"categories[{index}] 必须是表")
        key = _required_str(item, "key", f"categories[{index}]")
        if key in seen:
            raise TaxonomyError(f"分类 key 重复: {key}")
        seen.add(key)
        label = _required_str(item, "label", f"categories[{index}]")
        description = str(item.get("description", ""))
        priority = _int_value(item.get("priority", 0), f"categories[{index}].priority")
        threshold = _float_value(item.get("threshold", 0.0), f"categories[{index}].threshold")
        if threshold < 0:
            raise TaxonomyError(f"categories[{index}].threshold 不能小于 0")
        categories.append(
            CategoryConfig(
                key=key,
                label=label,
                description=description,
                priority=priority,
                threshold=threshold,
            )
        )

    return Taxonomy(
        path=taxonomy_path,
        sha256=hashlib.sha256(raw).hexdigest(),
        categories=tuple(categories),
    )


def _required_str(data: dict[str, Any], key: str, prefix: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise TaxonomyError(f"{prefix}.{key} 必须是非空字符串")
    return value.strip()


def _int_value(value: object, name: str) -> int:
    try:
        return int(str(value))
    except (TypeError, ValueError) as exc:
        raise TaxonomyError(f"{name} 必须是整数") from exc


def _float_value(value: object, name: str) -> float:
    try:
        return float(str(value))
    except (TypeError, ValueError) as exc:
        raise TaxonomyError(f"{name} 必须是数字") from exc
