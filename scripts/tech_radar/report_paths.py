"""Report artifact names and category file naming."""

from __future__ import annotations

import re
from collections.abc import Sequence

REPORT_PREFIX = "radar"
LEGACY_REPORT_PREFIX = "tech-radar"
CATEGORY_LABEL_SUFFIXES = ("方面最新进展", "最新进展", "方面")
_UNSAFE_FILENAME = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_MAX_FILENAME_CHARS = 80


def report_stem(week: str) -> str:
    """Return the current report stem, for example ``radar-2026-W47``."""

    return f"{REPORT_PREFIX}-{week}"


def legacy_report_stem(week: str) -> str:
    """Return the old report stem kept for reading historical reports."""

    return f"{LEGACY_REPORT_PREFIX}-{week}"


def category_filename(label: str, key: str) -> str:
    """Build a stable, filesystem-safe category file name."""

    short = short_category_label(label)
    safe = _safe_filename(short)
    if not safe:
        safe = _safe_filename(key) or "未分类"
    return f"{safe}.md"


def short_category_label(label: str) -> str:
    """Strip the report suffix so ``AI 算法方面最新进展`` becomes ``AI 算法``."""

    text = label.strip()
    for suffix in CATEGORY_LABEL_SUFFIXES:
        if text.endswith(suffix) and len(text) > len(suffix):
            text = text[: -len(suffix)].strip()
            break
    return text or label.strip()


def category_filenames(categories: Sequence[tuple[str, str]]) -> dict[str, str]:
    """Map category keys to unique file names, preserving taxonomy order."""

    used: set[str] = set()
    result: dict[str, str] = {}
    for key, label in categories:
        base = category_filename(label, key)
        candidate = base
        if candidate.casefold() in used:
            stem = base[:-3]
            key_part = _safe_filename(key)
            candidate = f"{stem}-{key_part}.md" if key_part else f"{stem}-2.md"
        index = 2
        while candidate.casefold() in used:
            stem = base[:-3]
            key_part = _safe_filename(key)
            suffix = f"-{key_part}-{index}" if key_part else f"-{index}"
            candidate = f"{stem}{suffix}.md"
            index += 1
        used.add(candidate.casefold())
        result[key] = candidate
    return result


def _safe_filename(value: str) -> str:
    cleaned = _UNSAFE_FILENAME.sub("-", value).strip(" .")
    cleaned = " ".join(cleaned.split())
    return cleaned[:_MAX_FILENAME_CHARS].rstrip(" .")
