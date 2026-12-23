"""Production classification rules for the tech radar.

This module is the single source of truth for how tags and titles map to report
categories.  ``taxonomy.toml`` only defines the available chapters, their order
and their tie-break priority.

Design:

* Tags are the strongest signal.  A finance tag such as ``美股`` or a language
  tag such as ``Python`` describes the item directly.
* ``AI`` / ``人工智能`` are deliberately weak: they appear in finance, product
  and engineering news alike and cannot choose a category alone.
* The summary is never used.  A single incidental mention of ``LLM`` should not
  turn a finance or engineering article into AI research.
* The title is the main-topic tie-breaker, and the primary signal for sources
  whose tags are only source labels (Hacker News, 知乎, Product Hunt).
* Product Hunt is a product-launch source; it always goes to other industry.
* AI Index tags are research taxonomy labels, so an unmatched AI Index tag
  defaults to AI algorithm.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .models import SOURCE_KEYS

RULES_VERSION = 2

DEFAULT_SCORING_TAG = 3.0
DEFAULT_SCORING_KEYWORD = 1.0


class TopicRulesError(ValueError):
    """Raised when a rules configuration (radar.toml) is invalid."""


@dataclass(frozen=True, slots=True)
class Scoring:
    """Global weights configurable from ``[scoring]`` in ``radar.toml``."""

    tag: float = DEFAULT_SCORING_TAG
    keyword: float = DEFAULT_SCORING_KEYWORD


DEFAULT_SCORING = Scoring()


@dataclass(frozen=True, slots=True)
class RuleSet:
    """Effective classification rules for one taxonomy/rules file."""

    tag_rules: dict[str, dict[str, float]]
    title_rules: dict[str, dict[str, float]]
    source_defaults: dict[str, str]
    fallback_category: str
    product_hunt_category: str | None
    ai_index_default_category: str | None
    ai_index_default_weight: float
    scoring: Scoring = DEFAULT_SCORING


# Tag weights, keyed by category.  Exact tag names, case-sensitive.
TAG_RULES: dict[str, dict[str, float]] = {
    "ai_algorithm": {
        "AI": 0.2,
        "人工智能": 0.2,
    },
    "finance": {
        "财经": 3.0,
        "美股": 3.0,
        "股市": 3.0,
        "债市": 3.0,
        "商品": 3.0,
        "外汇": 3.0,
        "房地产": 3.0,
        "百城价格指数": 3.0,
        "新建住宅": 3.0,
        "二手住宅": 3.0,
        "北交所": 3.0,
        "研报": 1.5,
        "全球市场": 1.0,
    },
    "other_tech": {
        "TypeScript": 2.5,
        "Python": 2.5,
        "Rust": 2.5,
        "Ruby": 2.5,
        "C++": 2.5,
        "Go": 2.5,
        "JavaScript": 2.5,
        "前端": 2.5,
        "后端": 2.5,
        "开发工具": 2.5,
        "open_source_open_platform": 2.5,
        "Android": 2.0,
        "iOS": 2.0,
        "github": 1.0,
    },
    "other_industry": {
        "TMT 公司": 2.0,
        "TMT 人物": 2.0,
        "消费": 1.2,
        "地产": 1.2,
        "汽车": 1.2,
        "医药": 1.2,
        "新能源车": 1.2,
        "储能": 1.2,
        "电子": 1.2,
        "企业": 1.0,
        "科技": 0.8,
        "国内": 0.8,
    },
}

# Source labels, sections and boilerplate do not describe the item's topic.
IGNORED_TAGS: frozenset[str] = frozenset(
    {
        "ai_index",
        "cool_papers",
        "modelscope_papers",
        "huggingface_papers",
        "华尔街见闻",
        "掘金",
        "hacker news",
        "story",
        "product hunt",
        "product",
        "知乎热榜",
        "question",
        "凤凰网",
        "财联社",
        "中指云",
        "精选",
        "转载",
        "付费",
        "columns",
        "asset-manage",
        "早餐",
    }
)

# A tag containing one of these is an Agent tag.  The bare "agent" catches
# AI Index tags such as ``agent_tool_use``; reinforcement-learning tags are
# excluded below because "multi-agent RL" is an algorithm topic.
AGENT_TAG_HINTS: tuple[str, ...] = (
    "ai agent",
    "agentic",
    "multi-agent",
    "multi agent",
    "agents",
    "智能体",
    "mcp",
    "model context protocol",
    "tool use",
    "tool calling",
    "function calling",
    "computer use",
    "browser agent",
    "coding agent",
    "agent framework",
    "autonomous agent",
    "agent",
)

AGENT_EXCLUDE_TERMS: tuple[str, ...] = ("reinforcement",)

MODEL_NAMES: tuple[str, ...] = (
    "gpt",
    "chatgpt",
    "claude",
    "gemini",
    "qwen",
    "deepseek",
    "llama",
    "mistral",
    "grok",
    "kimi",
)

# Model names match as prefixes so "Qwen4" and "GPT-6" also match.
PREFIX_MATCH_TERMS: frozenset[str] = frozenset(MODEL_NAMES)

_TITLE_CUES: dict[str, tuple[str, ...]] = {
    "ai_agent": (
        "ai agent",
        "ai agents",
        "agentic",
        "multi-agent",
        "multi agent",
        "智能体",
        "mcp",
        "model context protocol",
        "tool use",
        "tool calling",
        "function calling",
        "computer use",
        "browser agent",
        "coding agent",
        "agent framework",
        "autonomous agent",
        "agents",
        "agent",
    ),
    "ai_algorithm": (
        "大模型",
        "世界模型",
        "多模态",
        "transformer",
        "diffusion",
        "llm",
        "large language model",
        "foundation model",
        "机器学习",
        "深度学习",
        "强化学习",
        "rlhf",
        "dpo",
        "预训练",
        "微调",
        "推理",
        "训练",
        "benchmark",
        "论文",
        "算法",
        "具身",
        "机器人",
        "生成式",
        *MODEL_NAMES,
    ),
    "finance": (
        "美股",
        "股市",
        "a股",
        "港股",
        "债市",
        "债券",
        "美联储",
        "加息",
        "降息",
        "通胀",
        "cpi",
        "ppi",
        "gdp",
        "财报",
        "股价",
        "市值",
        "估值",
        "黄金",
        "原油",
        "商品",
        "期货",
        "汇率",
        "外汇",
        "人民币",
        "比特币",
        "加密货币",
        "基金",
        "券商",
        "银行",
        "楼市",
        "房价",
        "房地产",
        "ipo",
        "上市",
        "标普",
        "纳指",
        "道指",
        "关税",
        "财政",
        "stock",
        "stocks",
        "trades",
    ),
    "other_tech": (
        "开源",
        "框架",
        "数据库",
        "编程",
        "代码",
        "漏洞",
        "服务器",
        "芯片",
        "浏览器",
        "linux",
        "api",
        "sdk",
        "flutter",
        "android",
        "ios",
        "typescript",
        "python",
        "rust",
        "golang",
        "javascript",
        "前端",
        "后端",
        "开发工具",
        "内存",
        "编译器",
        "容器",
        "kubernetes",
        "docker",
    ),
    "other_industry": (
        "融资",
        "收购",
        "并购",
        "裁员",
        "辞职",
        "离职",
        "ceo",
        "重组",
        "startup",
        "company",
        "companies",
        "founder",
        "staff",
        "invoice",
        "business",
        "customer",
        "公司",
        "企业",
        "创业",
    ),
}

# Most title cues score 3.0.  A bare "agent" and model names score 2.5; this
# reproduces the approved experiment where a lone model name is weaker than a
# research phrase such as "大模型".
_TITLE_WEIGHT_OVERRIDES: dict[tuple[str, str], float] = {
    ("ai_agent", "agent"): 2.5,
    **{("ai_algorithm", model): 2.5 for model in MODEL_NAMES},
}

TITLE_RULES: dict[str, dict[str, float]] = {
    category: {cue: _TITLE_WEIGHT_OVERRIDES.get((category, cue), 3.0) for cue in cues}
    for category, cues in _TITLE_CUES.items()
}

TITLE_EXTRA_WEIGHT = 0.5

EXPLICIT_AGENT_TITLE_PHRASES: tuple[str, ...] = (
    "agentic",
    "autonomous agent",
    "coding agent",
    "ai agent",
    "multi-agent",
    "multi agent",
    "智能体",
)

SOURCE_DEFAULTS: dict[str, str] = {
    "ai_index": "ai_algorithm",
    "cool_papers": "ai_algorithm",
    "modelscope_papers": "ai_algorithm",
    "huggingface_papers": "ai_algorithm",
    "github_trending": "other_tech",
    "juejin": "other_tech",
    "hacker_news": "other_tech",
    "product_hunt": "other_industry",
    "zhihu": "other_industry",
    "wallstreetcn": "finance",
    "cls": "finance",
    "ifeng": "finance",
    "cih_index": "finance",
    "yiche": "finance",
}

DEFAULT_FALLBACK_CATEGORY = "other_industry"
PRODUCT_HUNT_CATEGORY = "other_industry"
AI_INDEX_DEFAULT_CATEGORY = "ai_algorithm"
AI_INDEX_DEFAULT_WEIGHT = 3.0


# ---------------------------------------------------------------------------
# Built-in mechanism rules (not user-configurable).  The user-facing rules
# live in ``radar.toml``; these remain the default behavior for compatibility.
# ---------------------------------------------------------------------------


def _builtin_tags(category: str) -> dict[str, float]:
    return dict(TAG_RULES.get(category, {}))


def builtin_rule_set(
    categories: Sequence[str],
    *,
    scoring: Scoring = DEFAULT_SCORING,
) -> RuleSet:
    """Return the built-in default rules restricted to ``categories``."""

    keys = tuple(categories)
    key_set = set(keys)
    tag_rules = {key: _builtin_tags(key) for key in keys if key in TAG_RULES}
    title_rules = {key: dict(TITLE_RULES.get(key, {})) for key in keys if key in TITLE_RULES}
    source_defaults = {
        source: target for source, target in SOURCE_DEFAULTS.items() if target in key_set
    }
    fallback = DEFAULT_FALLBACK_CATEGORY if DEFAULT_FALLBACK_CATEGORY in key_set else keys[0]
    product_hunt = PRODUCT_HUNT_CATEGORY if PRODUCT_HUNT_CATEGORY in key_set else None
    ai_index = AI_INDEX_DEFAULT_CATEGORY if AI_INDEX_DEFAULT_CATEGORY in key_set else None
    tag_rules = {key: value for key, value in tag_rules.items() if value}
    return RuleSet(
        tag_rules=tag_rules,
        title_rules=title_rules,
        source_defaults=source_defaults,
        fallback_category=fallback,
        product_hunt_category=product_hunt,
        ai_index_default_category=ai_index,
        ai_index_default_weight=AI_INDEX_DEFAULT_WEIGHT,
        scoring=scoring,
    )


def _required_str(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise TopicRulesError(f"{label} 必须是非空字符串")
    return value.strip()


def _string_list(value: Any, label: str, *, allow_empty: bool = True) -> list[str]:
    if value is None:
        if allow_empty:
            return []
        raise TopicRulesError(f"{label} 必须是非空字符串数组")
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise TopicRulesError(f"{label} 必须是字符串数组")
    cleaned = [item.strip() for item in value]
    if any(not item for item in cleaned):
        raise TopicRulesError(f"{label} 中的条目必须是非空字符串")
    if not cleaned and not allow_empty:
        raise TopicRulesError(f"{label} 不能为空数组")
    seen: set[str] = set()
    duplicates: list[str] = []
    for item in cleaned:
        if item in seen and item not in duplicates:
            duplicates.append(item)
        seen.add(item)
    if duplicates:
        raise TopicRulesError(f"{label} 中存在重复条目: {', '.join(duplicates)}")
    return cleaned


def _number(value: Any, label: str, *, positive: bool = True) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TopicRulesError(f"{label} 必须是数字")
    number = float(value)
    if not math.isfinite(number):
        raise TopicRulesError(f"{label} 必须是有限数字")
    if positive and number <= 0:
        raise TopicRulesError(f"{label} 必须大于 0")
    return number


def _priority(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TopicRulesError(f"{label} 必须是整数")
    return value


def parse_scoring(raw: Any) -> Scoring:
    if raw is None:
        return Scoring()
    if not isinstance(raw, Mapping):
        raise TopicRulesError("[scoring] 必须是表")
    allowed = {"tag", "keyword"}
    unknown = sorted(key for key in raw if key not in allowed)
    if unknown:
        raise TopicRulesError(f"[scoring] 包含未知字段: {', '.join(unknown)}（支持 tag/keyword）")
    tag = _number(raw.get("tag", DEFAULT_SCORING_TAG), "scoring.tag")
    keyword = _number(raw.get("keyword", DEFAULT_SCORING_KEYWORD), "scoring.keyword")
    return Scoring(tag=tag, keyword=keyword)


def rules_from_mapping(
    data: Mapping[str, Any],
    *,
    categories: Sequence[str] | None = None,
    path: str = "radar.toml",
) -> RuleSet:
    """Validate and build a :class:`RuleSet` from a ``radar.toml`` mapping.

    ``[categories.<key>]`` tables (in declaration order) define chapter order,
    metadata and per-category ``tags`` (exact tag names, score = ``scoring.tag``)
    and ``keywords`` (title cues, score = ``scoring.keyword``).  ``[scoring]``
    sets global weights, ``[source_defaults]`` maps sources to categories and
    ``[fallback].category`` is the final fallback.  Built-in mechanism rules
    (AI/人工智能 weak tags, model-name prefixes, agent tag hints, AI Index
    defaults, Product Hunt rule) remain internal defaults.
    """

    raw_categories = data.get("categories")
    if raw_categories is None and categories is not None:
        category_keys = list(categories)
        category_bodies: dict[str, Mapping[str, Any]] = {}
    elif isinstance(raw_categories, Mapping) and raw_categories:
        category_keys = []
        category_bodies = {}
        seen: set[str] = set()
        for key, body in raw_categories.items():
            if not isinstance(key, str) or not key.strip():
                raise TopicRulesError(f"{path}: 分类 key 必须是非空字符串")
            clean = key.strip()
            if clean in seen:
                raise TopicRulesError(f"{path}: 分类 key 重复: {clean}")
            seen.add(clean)
            if not isinstance(body, Mapping):
                raise TopicRulesError(f"{path}: categories.{clean} 必须是表")
            category_keys.append(clean)
            category_bodies[clean] = body
    elif isinstance(raw_categories, list):
        # Legacy taxonomy.toml ([[categories]]) => categories from list, rules
        # fall back to built-in defaults.
        category_keys = []
        category_bodies = {}
        seen = set()
        for index, item in enumerate(raw_categories):
            if not isinstance(item, Mapping):
                raise TopicRulesError(f"{path}: categories[{index}] 必须是表")
            key = _required_str(item.get("key"), f"categories[{index}].key")
            if key in seen:
                raise TopicRulesError(f"{path}: 分类 key 重复: {key}")
            seen.add(key)
            category_keys.append(key)
            category_bodies[key] = item
    else:
        raise TopicRulesError(f"{path}: [categories] 必须是非空表（或旧 taxonomy 数组）")
    if not category_keys:
        raise TopicRulesError(f"{path}: 至少需要定义一个分类 [categories.<key>]")
    if categories is not None and isinstance(raw_categories, Mapping):
        missing = [key for key in categories if key not in category_bodies]
        if missing:
            raise TopicRulesError(f"{path}: 缺少分类: {', '.join(missing)}")

    scoring = parse_scoring(data.get("scoring"))
    defaults = builtin_rule_set(category_keys, scoring=scoring)
    key_set = set(category_keys)

    legacy_mode = isinstance(raw_categories, list)
    tag_rules: dict[str, dict[str, float]] = {}
    title_rules: dict[str, dict[str, float]] = {}
    if legacy_mode:
        tag_rules = {key: dict(defaults.tag_rules.get(key, {})) for key in category_keys}
        title_rules = {key: dict(defaults.title_rules.get(key, {})) for key in category_keys}
    else:
        for key in category_keys:
            body = category_bodies[key]
            label = body.get("label")
            if label is not None and (not isinstance(label, str) or not label.strip()):
                raise TopicRulesError(f"{path}: categories.{key}.label 必须是非空字符串")
            if "priority" in body:
                _priority(body["priority"], f"{path}: categories.{key}.priority")
            known = {"label", "description", "priority", "tags", "keywords", "threshold"}
            unknown = sorted(str(extra) for extra in body if extra not in known)
            if unknown:
                raise TopicRulesError(
                    f"{path}: categories.{key} 包含未知字段: {', '.join(unknown)}"
                )
            tags = _string_list(body.get("tags", []), f"{path}: categories.{key}.tags")
            keywords = _string_list(body.get("keywords", []), f"{path}: categories.{key}.keywords")
            # Built-in per-tag weight overrides (e.g. 研报=1.5, 消费=1.2,
            # AI/人工智能=0.2) stay internal mechanism defaults so migrated
            # rules preserve the approved behavior; other tags use
            # ``scoring.tag``.
            builtin_tags = TAG_RULES.get(key, {})
            if tags:
                tag_rules[key] = {tag: builtin_tags.get(tag, scoring.tag) for tag in tags}
            else:
                tag_rules[key] = {}
            # ``keyword`` is a relative title-cue weight where 1.0 equals a
            # strong title cue (3.0 points); the title threshold stays 2.5.
            title_weight = scoring.keyword * 3.0
            builtin_cues = TITLE_RULES.get(key, {})
            title_rules[key] = {}
            for keyword in keywords:
                override = builtin_cues.get(keyword)
                if override is not None and ((key, keyword) in _TITLE_WEIGHT_OVERRIDES):
                    title_rules[key][keyword] = override
                else:
                    title_rules[key][keyword] = title_weight

    source_defaults_raw = data.get("source_defaults")
    if source_defaults_raw is None:
        source_defaults = {
            source: target
            for source, target in defaults.source_defaults.items()
            if target in key_set
        }
    else:
        if not isinstance(source_defaults_raw, Mapping):
            raise TopicRulesError(f"{path}: [source_defaults] 必须是表")
        unknown_sources = sorted(
            str(source) for source in source_defaults_raw if source not in SOURCE_KEYS
        )
        if unknown_sources:
            raise TopicRulesError(f"{path}: source_defaults 未知来源: {', '.join(unknown_sources)}")
        source_defaults = {}
        for source, target in source_defaults_raw.items():
            target_value = _required_str(target, f"{path}: source_defaults.{source}")
            if target_value not in key_set:
                raise TopicRulesError(
                    f"{path}: source_defaults.{source} 指向不存在的分类: {target_value}"
                )
            source_defaults[str(source)] = target_value

    fallback_raw = data.get("fallback")
    if fallback_raw is None:
        fallback = defaults.fallback_category
    else:
        if not isinstance(fallback_raw, Mapping):
            raise TopicRulesError(f"{path}: [fallback] 必须是表")
        fallback = _required_str(fallback_raw.get("category"), f"{path}: fallback.category")
        if fallback not in key_set:
            raise TopicRulesError(f"{path}: fallback.category 指向不存在的分类: {fallback}")

    product_hunt = (
        source_defaults.get("product_hunt")
        if "product_hunt" in source_defaults
        else (PRODUCT_HUNT_CATEGORY if PRODUCT_HUNT_CATEGORY in key_set else None)
    )
    ai_index = (
        source_defaults.get("ai_index")
        if "ai_index" in source_defaults
        else (AI_INDEX_DEFAULT_CATEGORY if AI_INDEX_DEFAULT_CATEGORY in key_set else None)
    )
    tag_rules = {key: value for key, value in tag_rules.items() if value}
    return RuleSet(
        tag_rules=tag_rules,
        title_rules=title_rules,
        source_defaults=source_defaults,
        fallback_category=fallback,
        product_hunt_category=product_hunt,
        ai_index_default_category=ai_index,
        ai_index_default_weight=AI_INDEX_DEFAULT_WEIGHT,
        scoring=scoring,
    )


def load_rules(path: Any, *, categories: Sequence[str] | None = None) -> RuleSet:
    """Load a rules file (radar.toml or legacy taxonomy.toml)."""

    import tomllib
    from pathlib import Path

    rules_path = Path(path).expanduser().resolve()
    try:
        raw = rules_path.read_bytes()
    except OSError as exc:
        raise TopicRulesError(f"无法读取分类规则配置 {rules_path}: {exc}") from exc
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise TopicRulesError(f"无法解析分类规则配置 {rules_path}: {exc}") from exc
    if not isinstance(data, dict):
        raise TopicRulesError(f"分类规则配置必须是 TOML 表: {rules_path}")
    return rules_from_mapping(data, categories=categories, path=str(rules_path))


def apply_rules(rules: RuleSet) -> None:
    """Make ``rules`` the active module-level rules (used by audit/process)."""

    global TAG_RULES, TITLE_RULES, SOURCE_DEFAULTS, DEFAULT_FALLBACK_CATEGORY
    global PRODUCT_HUNT_CATEGORY, AI_INDEX_DEFAULT_CATEGORY, AI_INDEX_DEFAULT_WEIGHT
    TAG_RULES = {key: dict(value) for key, value in rules.tag_rules.items()}
    TITLE_RULES = {key: dict(value) for key, value in rules.title_rules.items()}
    SOURCE_DEFAULTS = dict(rules.source_defaults)
    DEFAULT_FALLBACK_CATEGORY = rules.fallback_category
    PRODUCT_HUNT_CATEGORY = rules.product_hunt_category or rules.fallback_category
    AI_INDEX_DEFAULT_CATEGORY = rules.ai_index_default_category or rules.fallback_category
    AI_INDEX_DEFAULT_WEIGHT = rules.ai_index_default_weight
