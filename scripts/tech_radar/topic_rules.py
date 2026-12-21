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

RULES_VERSION = 1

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
