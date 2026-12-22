"""Minimal review-section SPI and registry (P1 seam).

Review sections are contributed by independent providers.  The weekly summary
only knows about this module and never imports concrete providers such as the
Garmin health module.  Providers are expected to degrade gracefully: a missing
provider simply means that no section is emitted.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ReviewSection:
    """One rendered block contributed to a review/summary."""

    id: str
    title: str
    content: str
    order: int = 100
    source_refs: tuple[str, ...] = ()
    allow_ai_rewrite: bool = True


@dataclass(frozen=True, slots=True)
class ReviewContext:
    """Read-only context passed to section providers."""

    week: str
    start: date | None = None
    end: date | None = None
    config: Any = None
    data_dir: Path | None = None
    payload: dict[str, Any] | None = None
    entries: tuple[Any, ...] = ()
    metrics: dict[str, Any] | None = None


@runtime_checkable
class ReviewSectionProvider(Protocol):
    """Protocol implemented by review section contributors."""

    async def section(self, ctx: ReviewContext) -> ReviewSection | list[ReviewSection] | None: ...


# ``None`` means "defaults not loaded yet"; an explicit empty list means the
# caller disabled all providers (e.g. in a standalone or test embedding).
# Built-in providers are contributed by plugins (for example the bundled
# ``plugins/health-review`` plugin) when the plugin runtime loads them.  Core
# itself no longer installs any concrete provider by default, so a project
# without personal/health plugins still starts and produces summaries without
# health sections.
_PROVIDERS: list[ReviewSectionProvider] | None = None


def _load_default_providers() -> list[ReviewSectionProvider]:
    return []


def get_review_section_providers() -> list[ReviewSectionProvider]:
    """Return registered providers (defaults are empty unless plugins add them)."""

    global _PROVIDERS
    if _PROVIDERS is None:
        _PROVIDERS = _load_default_providers()
    return list(_PROVIDERS)


def register_review_section_provider(provider: ReviewSectionProvider) -> None:
    """Register an additional provider (typically from a loaded plugin)."""

    global _PROVIDERS
    if _PROVIDERS is None:
        _PROVIDERS = _load_default_providers()
    _PROVIDERS.append(provider)


def unregister_review_section_provider(provider: ReviewSectionProvider) -> None:
    """Remove a provider if present."""

    global _PROVIDERS
    if _PROVIDERS is None:
        return
    try:
        _PROVIDERS.remove(provider)
    except ValueError:
        return


def clear_review_section_providers() -> None:
    """Disable all providers (including built-ins) until reset."""

    global _PROVIDERS
    _PROVIDERS = []


def reset_review_section_providers() -> None:
    """Restore the default built-in provider set."""

    global _PROVIDERS
    _PROVIDERS = None


async def collect_review_sections(ctx: ReviewContext) -> list[ReviewSection]:
    """Collect sections from all providers, isolating provider failures."""

    sections: list[ReviewSection] = []
    for provider in get_review_section_providers():
        try:
            result = await provider.section(ctx)
        except Exception:
            LOGGER.warning("Review section provider failed; skipping", exc_info=True)
            continue
        if result is None:
            continue
        if isinstance(result, ReviewSection):
            sections.append(result)
        else:
            sections.extend(result)
    return sorted(sections, key=lambda item: item.order)


def strip_review_sections(content: str) -> str:
    """Let providers strip their own previously rendered blocks from content."""

    cleaned = content
    for provider in get_review_section_providers():
        stripper = getattr(provider, "strip_managed_content", None)
        if not callable(stripper):
            continue
        try:
            result = stripper(cleaned)
        except Exception:
            LOGGER.warning("Review section stripper failed; skipping", exc_info=True)
            continue
        if isinstance(result, str):
            cleaned = result
    return cleaned
