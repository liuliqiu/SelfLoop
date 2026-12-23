"""Tag-first classification for the tech radar.

The summary is intentionally ignored.  Tags are the primary signal, the title
is the main-topic tie-breaker, and source defaults only apply when neither is
strong enough.  Rules come from the taxonomy/rules file (``radar.toml``) with
built-in mechanism defaults from :mod:`topic_rules`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from . import topic_rules
from .models import Classification, RawItem
from .taxonomy import CategoryConfig, Taxonomy
from .topic_rules import RuleSet

AGENT_CATEGORY = "ai_agent"
AI_CATEGORIES = frozenset({"ai_algorithm", "ai_agent"})
INDUSTRY_CATEGORIES = frozenset({"finance", "other_industry"})


@dataclass(frozen=True, slots=True)
class Classifier:
    taxonomy: Taxonomy

    def classify(self, item: RawItem) -> Classification:
        categories = self.taxonomy.categories
        rules = self.taxonomy.effective_rules()
        category_keys = tuple(category.key for category in categories)
        tag_scores = {key: 0.0 for key in category_keys}
        tag_matches: list[tuple[str, str, float]] = []

        for tag in item.tags:
            category, weight = _tag_category(tag, item.source, category_keys, rules)
            if category is None:
                continue
            tag_scores[category] += weight
            tag_matches.append((category, tag, weight))

        title_hits = _title_hits(item.title, category_keys, rules)
        title_scores = _title_scores(title_hits, rules)

        tag_best, tag_top, tag_second = _top_category(tag_scores, categories)
        title_best, title_top, _ = _top_category(title_scores, categories)
        chosen, note = _choose(
            item,
            category_keys,
            rules,
            tag_best=tag_best,
            tag_top=tag_top,
            tag_second=tag_second,
            title_best=title_best,
            title_top=title_top,
        )

        combined = {
            key: tag_scores[key] + 1.5 * title_scores.get(key, 0.0) for key in category_keys
        }
        confidence = _confidence(chosen, combined)

        chosen_tags = [entry for entry in tag_matches if entry[0] == chosen]
        chosen_tags.sort(key=lambda entry: (-entry[2], entry[1]))
        evidence: list[str] = []
        if chosen_tags:
            details = "、".join(f"{tag}(+{weight:g})" for _, tag, weight in chosen_tags[:4])
            evidence.append(f"标签 {details}")
        if chosen in title_hits:
            evidence.append(f"标题 {'、'.join(title_hits[chosen][:4])}")
        if not evidence:
            evidence.append("无标签/标题强信号")
        reason = f"{chosen}: "
        reason += f"{note}；" if note else ""
        reason += "；".join(evidence)

        return Classification(category=chosen, confidence=confidence, reason=reason)


def _tag_category(
    tag: str,
    source: str,
    category_keys: tuple[str, ...],
    rules: RuleSet,
) -> tuple[str | None, float]:
    value = tag.strip()
    if not value or value in topic_rules.IGNORED_TAGS:
        return None, 0.0
    lowered = value.casefold()
    if (
        AGENT_CATEGORY in category_keys
        and any(hint in lowered for hint in topic_rules.AGENT_TAG_HINTS)
        and not any(term in lowered for term in topic_rules.AGENT_EXCLUDE_TERMS)
    ):
        return AGENT_CATEGORY, rules.scoring.tag
    for category in category_keys:
        weight = rules.tag_rules.get(category, {}).get(value)
        if weight is not None:
            return category, weight
    if source == "ai_index" and rules.ai_index_default_category in category_keys:
        return rules.ai_index_default_category, rules.ai_index_default_weight
    return None, 0.0


def _title_hits(
    title: str,
    category_keys: tuple[str, ...],
    rules: RuleSet,
) -> dict[str, list[str]]:
    text = title.casefold()
    hits: dict[str, list[str]] = {}
    for category in category_keys:
        matched = [
            cue for cue in rules.title_rules.get(category, {}) if _cue_matches(text, cue, rules)
        ]
        if matched:
            hits[category] = matched
    return hits


def _cue_matches(text: str, cue: str, rules: RuleSet) -> bool:
    normalized = cue.casefold().strip()
    if not normalized:
        return False
    if normalized in topic_rules.PREFIX_MATCH_TERMS:
        return normalized in text
    if normalized.isascii() and " " not in normalized and "-" not in normalized:
        pattern = rf"(?<![a-z0-9]){re.escape(normalized)}(?![a-z0-9])"
        return re.search(pattern, text) is not None
    return normalized in text


def _title_scores(hits: dict[str, list[str]], rules: RuleSet) -> dict[str, float]:
    scores: dict[str, float] = {}
    for category, matched in hits.items():
        category_rules = rules.title_rules.get(category, {})
        weights = [category_rules[cue] for cue in matched if cue in category_rules]
        if not weights:
            continue
        scores[category] = max(weights) + topic_rules.TITLE_EXTRA_WEIGHT * min(len(weights) - 1, 3)
    return scores


def _top_category(
    scores: dict[str, float],
    categories: tuple[CategoryConfig, ...],
) -> tuple[str, float, float]:
    index = {category.key: position for position, category in enumerate(categories)}
    ordered = sorted(
        categories,
        key=lambda category: (
            -scores.get(category.key, 0.0),
            -category.priority,
            index[category.key],
        ),
    )
    best = ordered[0]
    second = ordered[1] if len(ordered) > 1 else None
    return (
        best.key,
        scores.get(best.key, 0.0),
        scores.get(second.key, 0.0) if second is not None else 0.0,
    )


def _choose(
    item: RawItem,
    category_keys: tuple[str, ...],
    rules: RuleSet,
    *,
    tag_best: str,
    tag_top: float,
    tag_second: float,
    title_best: str,
    title_top: float,
) -> tuple[str, str]:
    product_hunt = rules.product_hunt_category
    if item.source == "product_hunt" and product_hunt in category_keys:
        return (
            product_hunt,
            "Product Hunt 是产品发布源，统一归其他业界",
        )

    if tag_top >= rules.scoring.tag and tag_top >= tag_second + 1.0:
        chosen = tag_best
        note = ""
        if title_best in AI_CATEGORIES and title_top >= 4.0 and tag_best in INDUSTRY_CATEGORIES:
            chosen = title_best
            note = f"标题的 AI 主旨强于「{tag_best}」标签"
        if (
            item.source == "ai_index"
            and AGENT_CATEGORY in category_keys
            and _explicit_agent_title(item.title)
            and "reinforcement" not in item.title.casefold()
        ):
            chosen = AGENT_CATEGORY
            note = "AI Index 标题明确指向 Agent"
        return chosen, note

    if title_top >= 2.5:
        return title_best, "标签不足以定类，按标题主旨判断"

    fallback = rules.source_defaults.get(
        item.source,
        rules.fallback_category,
    )
    if fallback not in category_keys:
        fallback = rules.fallback_category
    if fallback not in category_keys:
        fallback = category_keys[0]
    return fallback, f"标签和标题都没有强信号，按来源 {item.source or 'unknown'} 兜底"


def _confidence(chosen: str, scores: dict[str, float]) -> float:
    chosen_score = scores.get(chosen, 0.0)
    second = max((value for key, value in scores.items() if key != chosen), default=0.0)
    total = chosen_score + second
    return round(chosen_score / total, 2) if total > 0 else 0.0


def _explicit_agent_title(title: str) -> bool:
    text = title.casefold()
    return any(phrase in text for phrase in topic_rules.EXPLICIT_AGENT_TITLE_PHRASES)
