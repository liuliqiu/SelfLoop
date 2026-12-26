"""Review material source SPI and registry.

Plugins contribute material sources (planner cards, captures, files, runs,
links, Garmin health, period context, ...) instead of the review service
hard-coding categories.  Every source declares metadata (title, description,
tags, stage) and implements a time-range query returning normalized items.

Stages describe provenance:
* ``self_output``: produced by me (own notes, plans, intent, outputs)
* ``collab_output``: co-produced with others or AI (a subtype of self_output)
* ``external_input``: produced by other people or devices (files received,
  links, Garmin watch measurements, ...)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Protocol, runtime_checkable

LOGGER = logging.getLogger(__name__)

STAGE_SELF_OUTPUT = "self_output"
STAGE_COLLAB_OUTPUT = "collab_output"
STAGE_EXTERNAL_INPUT = "external_input"

STAGE_LABELS = {
    STAGE_SELF_OUTPUT: "我的输出",
    STAGE_COLLAB_OUTPUT: "协作产出",
    STAGE_EXTERNAL_INPUT: "外部输入",
}
STAGE_GROUPS = {
    STAGE_SELF_OUTPUT: STAGE_SELF_OUTPUT,
    STAGE_COLLAB_OUTPUT: STAGE_SELF_OUTPUT,
    STAGE_EXTERNAL_INPUT: STAGE_EXTERNAL_INPUT,
}

TAG_LABELS = {
    "work": "工作",
    "life": "生活",
    "health": "健康",
    "sleep": "睡眠",
    "sport": "运动",
    "study": "学习",
    "plan": "计划",
    "context": "周期上下文",
    "intent": "意图",
    "next_steps": "下一步",
    "next_focus": "下一周期重点",
    "reading": "阅读",
    "file": "文件",
    "run": "运行",
    "link": "链接",
    "capture": "捕获",
    "supplement": "对话补充",
    "metrics": "周指标",
    "dev": "开发",
    "github": "GitHub",
    "other": "其他",
}


@dataclass(frozen=True, slots=True)
class MaterialSpec:
    """Metadata a plugin declares for its material source."""

    id: str
    title: str
    description: str
    tags: tuple[str, ...] = ()
    stage: str = STAGE_EXTERNAL_INPUT
    order: int = 100
    # Optional coverage hint emitted when this source has no data for a period
    # (for example Garmin health not fetched).  It becomes a coverage note, not
    # a user question (issue #37).
    coverage_label: str = ""


@dataclass(frozen=True, slots=True)
class MaterialQuery:
    """Time-range query passed to every registered source."""

    owner_id: str
    period: dict[str, Any]
    start_date: date
    end_date: date
    config: Any = None
    database: Any = None
    actor: Any = None
    extras: tuple[dict[str, Any], ...] = ()
    include_raw: bool = False


@dataclass(slots=True)
class MaterialItem:
    """One normalized material item returned by a source."""

    source_id: str
    time: str = ""
    source: str = ""
    title: str = ""
    summary: str = ""
    href: str = ""
    object_id: str = ""
    tags: tuple[str, ...] = ()
    stage: str = ""
    detail: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class MaterialSourceProvider(Protocol):
    """Protocol implemented by plugin-contributed material sources."""

    spec: MaterialSpec

    async def collect(self, query: MaterialQuery) -> list[MaterialItem] | None: ...


_PROVIDERS: list[MaterialSourceProvider] | None = None


def get_material_sources() -> list[MaterialSourceProvider]:
    global _PROVIDERS
    if _PROVIDERS is None:
        _PROVIDERS = []
    return list(_PROVIDERS)


def register_material_source(provider: MaterialSourceProvider) -> None:
    global _PROVIDERS
    if _PROVIDERS is None:
        _PROVIDERS = []
    _PROVIDERS.append(provider)


def unregister_material_source(provider: MaterialSourceProvider) -> None:
    global _PROVIDERS
    if _PROVIDERS is None:
        return
    try:
        _PROVIDERS.remove(provider)
    except ValueError:
        return


def clear_material_sources() -> None:
    global _PROVIDERS
    _PROVIDERS = []


def reset_material_sources() -> None:
    global _PROVIDERS
    _PROVIDERS = None


def stage_label(stage: str) -> str:
    return STAGE_LABELS.get(stage, stage or STAGE_EXTERNAL_INPUT)


def stage_group(stage: str) -> str:
    return STAGE_GROUPS.get(stage, STAGE_EXTERNAL_INPUT)


def tag_label(tag: str) -> str:
    return TAG_LABELS.get(tag, tag)


async def collect_material_sources(
    query: MaterialQuery,
) -> tuple[list[tuple[MaterialSpec, list[MaterialItem]]], list[str]]:
    """Query all registered sources; isolate failures and return notes."""

    results: list[tuple[MaterialSpec, list[MaterialItem]]] = []
    notes: list[str] = []
    for provider in get_material_sources():
        spec = getattr(provider, "spec", None)
        if not isinstance(spec, MaterialSpec):
            LOGGER.warning("Material source missing MaterialSpec; skipping")
            continue
        try:
            collector = getattr(provider, "collect_with_notes", None)
            if callable(collector):
                collected = await collector(query)
                if isinstance(collected, tuple) and len(collected) == 2:
                    raw_items, source_notes = collected
                    items = raw_items
                    for note in source_notes or []:
                        text = str(note or "").strip()
                        if text:
                            notes.append(text)
                else:
                    items = collected
            else:
                items = await provider.collect(query)
        except Exception:
            LOGGER.warning("Material source %s failed; skipping", spec.id, exc_info=True)
            notes.append(f"数据源 {spec.title} 读取失败，已跳过")
            continue
        if items:
            results.append((spec, list(items)))
    results.sort(key=lambda pair: pair[0].order)
    return results, notes


__all__ = [
    "STAGE_COLLAB_OUTPUT",
    "STAGE_EXTERNAL_INPUT",
    "STAGE_GROUPS",
    "STAGE_LABELS",
    "STAGE_SELF_OUTPUT",
    "TAG_LABELS",
    "MaterialItem",
    "MaterialQuery",
    "MaterialSourceProvider",
    "MaterialSpec",
    "clear_material_sources",
    "collect_material_sources",
    "get_material_sources",
    "register_material_source",
    "reset_material_sources",
    "stage_group",
    "stage_label",
    "tag_label",
    "unregister_material_source",
]
