from __future__ import annotations

from scripts.tech_radar import topic_rules
from scripts.tech_radar.taxonomy import load_taxonomy
from tech_radar_helpers import REPO_ROOT


def test_rule_categories_exist_in_taxonomy() -> None:
    taxonomy = load_taxonomy(REPO_ROOT / "scripts" / "tech_radar" / "taxonomy.toml")
    keys = set(taxonomy.keys)
    assert set(topic_rules.TAG_RULES) <= keys
    assert set(topic_rules.TITLE_RULES) <= keys
    assert set(topic_rules.SOURCE_DEFAULTS.values()) <= keys
    assert topic_rules.DEFAULT_FALLBACK_CATEGORY in keys
    assert topic_rules.PRODUCT_HUNT_CATEGORY in keys
    assert topic_rules.AI_INDEX_DEFAULT_CATEGORY in keys


def test_tag_terms_are_unique_and_positive() -> None:
    seen: dict[str, str] = {}
    for category, rules in topic_rules.TAG_RULES.items():
        for term, weight in rules.items():
            assert term.strip()
            assert weight > 0
            assert term not in seen, f"{term} 同时出现在 {seen[term]} 和 {category}"
            seen[term] = category


def test_title_cues_are_unique_and_positive() -> None:
    seen: dict[str, str] = {}
    for category, rules in topic_rules.TITLE_RULES.items():
        for term, weight in rules.items():
            assert term.strip()
            assert weight > 0
            assert term not in seen, f"{term} 同时出现在 {seen[term]} 和 {category}"
            seen[term] = category


def test_agent_hints_cover_specific_and_bare_agent_tags() -> None:
    assert "agentic" in topic_rules.AGENT_TAG_HINTS
    assert "智能体" in topic_rules.AGENT_TAG_HINTS
    assert "agent" in topic_rules.AGENT_TAG_HINTS
    assert "reinforcement" in topic_rules.AGENT_EXCLUDE_TERMS
