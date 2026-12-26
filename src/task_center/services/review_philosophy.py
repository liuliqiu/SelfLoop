"""Review philosophy (复盘理念) settings storage (issue #29).

The philosophy is an ordered list of section titles that guides the AI and
organizes the current review draft / Markdown result.  It is *not* a fixed set
of database columns: it is stored as an admin setting under the optional
``review_philosophy`` key of ``<data_dir>/plugins-state.json`` (preserving the
``plugins``, ``configs`` and ``nav`` sections).  The setting only takes effect
for the *next* newly started review; in-progress reviews keep the snapshot
stored in their own ``ai_meta['review_chat']['philosophy']``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from task_center.config import Config
from task_center.errors import ValidationError

PLUGIN_STATE_FILENAME = "plugins-state.json"
PHILOSOPHY_KEY = "review_philosophy"

EXTRA_SECTION_TITLE = "其他"
EXTRA_SECTION_DESCRIPTION = "AI 无法归入其他段落的有价值内容放在这里；为空时保存后的总结隐藏。"

DEFAULT_PHILOSOPHY: tuple[str, ...] = (
    "目标回顾",
    "进展与成果",
    "反思与收获",
    "下周期重点",
)

_DEFAULT_IDS = {
    "目标回顾": "goals",
    "进展与成果": "progress",
    "反思与收获": "reflection",
    "下周期重点": "next_focus",
    # Legacy titles (kept for compatibility with old process snapshots).
    "意图": "intent",
    "输入": "input",
    "输出": "output",
    "做成了什么": "done",
    "自身改变": "change",
    "下一步": "next_steps",
}
MAX_ITEMS = 12
MAX_TITLE_LENGTH = 40


def _slug(title: str) -> str:
    if title in _DEFAULT_IDS:
        return _DEFAULT_IDS[title]
    digest = hashlib.sha1(title.encode("utf-8")).hexdigest()[:8]
    return f"p_{digest}"


def default_philosophy() -> list[dict[str, str]]:
    return [{"id": _slug(title), "title": title} for title in DEFAULT_PHILOSOPHY]


def normalize_philosophy(raw: Any) -> list[dict[str, str]]:
    """Validate/normalize a philosophy list; empty/invalid falls back to default."""
    items: list[dict[str, str]] = []
    seen: set[str] = set()
    if isinstance(raw, list):
        for entry in raw:
            if isinstance(entry, str):
                title = entry.strip()
            elif isinstance(entry, dict):
                title = str(entry.get("title") or "").strip()
            else:
                continue
            if not title:
                continue
            title = re.sub(r"\s+", " ", title)
            if len(title) > MAX_TITLE_LENGTH:
                raise ValidationError(
                    f"复盘理念标题不能超过 {MAX_TITLE_LENGTH} 个字符", code="invalid_philosophy"
                )
            if title in seen:
                continue
            seen.add(title)
            items.append({"id": _slug(title), "title": title})
            if len(items) >= MAX_ITEMS:
                break
    return items or default_philosophy()


def validate_philosophy(raw: Any) -> list[dict[str, str]]:
    """Strict validation for admin saves (non-empty, unique, bounded)."""
    if not isinstance(raw, list):
        raise ValidationError("复盘理念格式无效", code="invalid_philosophy")
    items: list[dict[str, str]] = []
    seen: set[str] = set()
    for entry in raw:
        title = str(entry.get("title") if isinstance(entry, dict) else entry or "").strip()
        if not title:
            raise ValidationError("复盘理念标题不能为空", code="invalid_philosophy")
        if len(title) > MAX_TITLE_LENGTH:
            raise ValidationError(
                f"复盘理念标题不能超过 {MAX_TITLE_LENGTH} 个字符", code="invalid_philosophy"
            )
        if any(ord(ch) < 32 for ch in title):
            raise ValidationError("复盘理念标题不能包含控制字符", code="invalid_philosophy")
        if title in seen:
            raise ValidationError(f"复盘理念标题重复: {title}", code="invalid_philosophy")
        seen.add(title)
        items.append({"id": _slug(title), "title": title})
        if len(items) > MAX_ITEMS:
            raise ValidationError(f"复盘理念最多 {MAX_ITEMS} 项", code="invalid_philosophy")
    if not items:
        raise ValidationError("至少需要一项复盘理念", code="invalid_philosophy")
    return items


def _state_path(config: Config) -> Path:
    return config.data_dir / PLUGIN_STATE_FILENAME


def _read_payload(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _write_payload(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def read_philosophy(config: Config | None) -> list[dict[str, str]]:
    """Return the configured review philosophy (default six aspects if unset)."""
    if config is None:
        return default_philosophy()
    raw = _read_payload(_state_path(config)).get(PHILOSOPHY_KEY)
    if not isinstance(raw, list):
        return default_philosophy()
    return normalize_philosophy(raw)


def save_philosophy(config: Config, items: Iterable[Any]) -> list[dict[str, str]]:
    """Persist the review philosophy without touching other state keys."""
    validated = validate_philosophy(list(items))
    path = _state_path(config)
    payload = _read_payload(path)
    payload[PHILOSOPHY_KEY] = validated
    _write_payload(path, payload)
    return validated


def reset_philosophy(config: Config) -> list[dict[str, str]]:
    """Restore the default six aspects."""
    return save_philosophy(config, default_philosophy())


__all__ = [
    "DEFAULT_PHILOSOPHY",
    "EXTRA_SECTION_DESCRIPTION",
    "EXTRA_SECTION_TITLE",
    "PHILOSOPHY_KEY",
    "default_philosophy",
    "normalize_philosophy",
    "read_philosophy",
    "reset_philosophy",
    "save_philosophy",
    "validate_philosophy",
]
