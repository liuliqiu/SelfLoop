from __future__ import annotations

from pathlib import Path

from scripts.tech_radar.classify import Classifier
from scripts.tech_radar.models import RawItem
from scripts.tech_radar.taxonomy import load_taxonomy
from tech_radar_helpers import REPO_ROOT


def classifier() -> Classifier:
    return Classifier(load_taxonomy(REPO_ROOT / "scripts" / "tech_radar" / "taxonomy.toml"))


def test_paper_sources_default_to_ai_algorithm() -> None:
    for source in ("cool_papers", "modelscope_papers", "huggingface_papers"):
        item = RawItem(
            source=source,
            external_id="paper",
            title="A New Method for Robust Visual Representation Learning",
            url="https://example.com/paper",
        )
        assert classifier().classify(item).category == "ai_algorithm"


def test_paper_sources_explicit_agent_title_wins() -> None:
    item = RawItem(
        source="huggingface_papers",
        external_id="agent-paper",
        title="ToolSmith: An Automatic Tool-Generation Framework for Search Agents",
        url="https://huggingface.co/papers/2611.31198",
    )
    assert classifier().classify(item).category == "ai_agent"


def test_ai_agent_priority_over_algorithm() -> None:
    item = RawItem(
        source="github_trending",
        external_id="x",
        title="AI agent framework with MCP tool use",
        url="https://example.com/agent",
        summary="A coding agent for autonomous workflows.",
    )
    result = classifier().classify(item)
    assert result.category == "ai_agent"
    assert "ai_agent" in result.reason


def test_ai_algorithm_for_llm_paper() -> None:
    item = RawItem(
        source="hacker_news",
        external_id="x",
        title="LLM pretraining benchmark and transformer inference",
        url="https://example.com/paper",
    )
    assert classifier().classify(item).category == "ai_algorithm"


def test_other_tech_for_compiler() -> None:
    item = RawItem(
        source="github_trending",
        external_id="rust",
        title="Rust compiler 1.90 released with faster builds",
        url="https://example.com/rust",
    )
    assert classifier().classify(item).category == "other_tech"


def test_other_industry_for_company_news() -> None:
    item = RawItem(
        source="zhihu",
        external_id="ceo",
        title="英伟达 CEO 辞职，公司融资与裁员传闻",
        url="https://example.com/news",
    )
    assert classifier().classify(item).category == "other_industry"


def test_ai_index_agent_tag_wins() -> None:
    item = RawItem(
        source="ai_index",
        external_id="paper",
        title="Agentic LLMs and Tool Use",
        url="https://example.com/paper",
        tags=("Foundation Models & LLMs", "agent_tool_use"),
    )
    assert classifier().classify(item).category == "ai_agent"


def test_product_hunt_generic_ai_stays_industry() -> None:
    item = RawItem(
        source="product_hunt",
        external_id="app",
        title="AI-powered note taking app",
        url="https://example.com/app",
        tags=("product hunt",),
    )
    assert classifier().classify(item).category == "other_industry"


def test_wallstreetcn_source_prior_goes_to_finance() -> None:
    item = RawItem(
        source="wallstreetcn",
        external_id="spacex",
        title="SpaceX 成功回收星舰上级",
        url="https://wallstreetcn.com/articles/1",
        tags=("华尔街见闻", "全球市场"),
    )
    assert classifier().classify(item).category == "finance"


def test_finance_keywords_classify_other_sources() -> None:
    item = RawItem(
        source="hacker_news",
        external_id="macro",
        title="美联储宣布加息，CPI 通胀继续超预期",
        url="https://example.com/macro",
    )
    assert classifier().classify(item).category == "finance"


def test_wallstreetcn_ai_algorithm_still_wins_over_finance() -> None:
    item = RawItem(
        source="wallstreetcn",
        external_id="ai",
        title="OpenAI 发布新大模型，推理能力提升",
        url="https://wallstreetcn.com/articles/2",
        tags=("华尔街见闻", "AI"),
    )
    assert classifier().classify(item).category == "ai_algorithm"


def test_cih_index_source_prior_goes_to_finance() -> None:
    item = RawItem(
        source="cih_index",
        external_id="newhouse-2026-10",
        title="2026年10月百城新建住宅价格指数",
        url="https://www.cih-index.com/data/index/newHouse.html?month=2026-10",
        tags=("中指云", "百城价格指数", "新建住宅", "房地产"),
    )
    assert classifier().classify(item).category == "finance"


def test_yiche_source_prior_goes_to_finance() -> None:
    item = RawItem(
        source="yiche",
        external_id="yiche-company-2026-10",
        title="2026年10月新能源车企销量与市场份额",
        url="https://car.yiche.com/newcar/salesrank/?month=2026-10&view=company",
        tags=("易车", "汽车销量", "新能源", "车企"),
    )
    assert classifier().classify(item).category == "finance"


def test_cls_source_prior_goes_to_finance() -> None:
    item = RawItem(
        source="cls",
        external_id="1001",
        title="央行开展公开市场操作，资金面保持平稳",
        url="https://www.cls.cn/detail/1001",
        tags=("财联社", "财经"),
    )
    assert classifier().classify(item).category == "finance"


def test_ifeng_source_prior_goes_to_finance() -> None:
    item = RawItem(
        source="ifeng",
        external_id="ifeng001",
        title="金价新低，投资者关注美联储政策",
        url="https://finance.ifeng.com/c/ifeng001",
        tags=("凤凰网", "财经"),
    )
    assert classifier().classify(item).category == "finance"


def test_generic_ai_tag_alone_does_not_decide() -> None:
    item = RawItem(
        source="juejin",
        external_id="daily",
        title="记录一次日常工具使用",
        url="https://juejin.cn/post/1",
        tags=("人工智能", "掘金"),
    )
    assert classifier().classify(item).category == "other_tech"


def test_finance_tags_beat_incidental_llm_in_title() -> None:
    item = RawItem(
        source="wallstreetcn",
        external_id="finance-llm",
        title="某公司财报提到 LLM，但文章主题是美股",
        url="https://wallstreetcn.com/articles/3",
        tags=("美股", "财经", "AI"),
    )
    assert classifier().classify(item).category == "finance"


def test_model_name_prefix_in_title_goes_to_algorithm() -> None:
    item = RawItem(
        source="hacker_news",
        external_id="qwen",
        title="Qwen4-Max",
        url="https://example.com/qwen",
        tags=("hacker news", "story"),
    )
    assert classifier().classify(item).category == "ai_algorithm"


def test_empty_item_falls_back_to_industry() -> None:
    item = RawItem(
        source="",
        external_id="empty",
        title="",
        url="https://example.com/empty",
    )
    assert classifier().classify(item).category == "other_industry"


def test_agent_reinforcement_tag_stays_algorithm() -> None:
    item = RawItem(
        source="ai_index",
        external_id="rl",
        title="Statistical Foundations of Reinforcement Learning",
        url="https://example.com/rl",
        tags=("multi_agent_reinforcement_learning",),
    )
    assert classifier().classify(item).category == "ai_algorithm"


def test_github_repo_with_agent_name_stays_tech() -> None:
    item = RawItem(
        source="github_trending",
        external_id="agent-browser",
        title="vercel-labs/agent-browser",
        url="https://github.com/vercel-labs/agent-browser",
        tags=("github", "Rust"),
    )
    assert classifier().classify(item).category == "other_tech"


def test_custom_taxonomy_ignores_legacy_keywords_and_uses_first_category(
    tmp_path: Path,
) -> None:
    taxonomy_path = tmp_path / "taxonomy.toml"
    taxonomy_path.write_text(
        """
[[categories]]
key = "first"
label = "First"
priority = 1

[[categories.keywords]]
term = "rust"
weight = 10.0

[[categories]]
key = "second"
label = "Second"
priority = 2
""",
        encoding="utf-8",
    )
    item = RawItem(
        source="github_trending",
        external_id="rust",
        title="Rust compiler released",
        url="https://example.com/rust",
    )
    result = Classifier(load_taxonomy(taxonomy_path)).classify(item)
    assert result.category == "first"
