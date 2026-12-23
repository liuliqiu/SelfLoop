"""Issue #11: radar.toml single-file categories + classification rules."""

from __future__ import annotations

from pathlib import Path

import pytest
from scripts.tech_radar.classify import Classifier
from scripts.tech_radar.config import ConfigError, load_settings
from scripts.tech_radar.models import RawItem
from scripts.tech_radar.taxonomy import TaxonomyError, load_taxonomy
from scripts.tech_radar.topic_rules import TopicRulesError
from tech_radar_helpers import REPO_ROOT, make_settings

RULES_FILE = REPO_ROOT / "radar.toml"
LEGACY_TAXONOMY = REPO_ROOT / "scripts" / "tech_radar" / "taxonomy.toml"


def _item(
    *,
    source: str = "hacker_news",
    title: str = "",
    tags: tuple[str, ...] = (),
) -> RawItem:
    return RawItem(
        source=source,
        external_id="x",
        title=title,
        url="https://example.com/x",
        tags=tags,
    )


def _classifier(rules_file: Path) -> Classifier:
    return Classifier(load_taxonomy(rules_file))


def test_default_radar_toml_matches_legacy_builtin_classification() -> None:
    """Default radar.toml yields the same rules and decisions as legacy taxonomy."""

    new_taxonomy = load_taxonomy(RULES_FILE)
    legacy_taxonomy = load_taxonomy(LEGACY_TAXONOMY)
    assert new_taxonomy.keys == legacy_taxonomy.keys
    assert [(c.label, c.description, c.priority) for c in new_taxonomy.categories] == [
        (c.label, c.description, c.priority) for c in legacy_taxonomy.categories
    ]
    assert new_taxonomy.effective_rules() == legacy_taxonomy.effective_rules()

    samples = [
        _item(source="hacker_news", title="LLM pretraining benchmark and transformer"),
        _item(
            source="github_trending", title="Rust compiler 1.90 released", tags=("github", "Rust")
        ),
        _item(source="zhihu", title="英伟达 CEO 辞职，公司融资与裁员"),
        _item(source="wallstreetcn", title="某公司财报提到 LLM", tags=("美股", "财经", "AI")),
        _item(source="ai_index", title="Agentic LLMs and Tool Use", tags=("agent_tool_use",)),
        _item(source="product_hunt", title="AI-powered note taking app"),
        _item(source="yiche", title="新能源车企销量", tags=("易车", "汽车销量")),
        _item(
            source="hacker_news",
            title="美联储宣布加息，CPI 通胀继续超预期",
        ),
    ]
    new_classifier = Classifier(new_taxonomy)
    legacy_classifier = Classifier(legacy_taxonomy)
    for sample in samples:
        assert new_classifier.classify(sample) == legacy_classifier.classify(sample)


def test_default_rules_file_is_repo_radar_toml(tmp_path: Path) -> None:
    config = tmp_path / "tech-radar.toml"
    config.write_text('[paths]\nhome = "data"\n', encoding="utf-8")
    settings = load_settings(config, ensure_dirs=False)
    assert settings.taxonomy_file == RULES_FILE
    assert settings.rules_file == RULES_FILE

    repo_config = load_settings(
        REPO_ROOT / "tech-radar.toml", home_override=tmp_path, ensure_dirs=False
    )
    assert repo_config.taxonomy_file == RULES_FILE
    assert repo_config.rules_file == RULES_FILE


def test_report_rules_file_and_legacy_taxonomy_file(tmp_path: Path) -> None:
    config = tmp_path / "tech-radar.toml"
    custom = tmp_path / "custom-radar.toml"
    custom.write_text(RULES_FILE.read_text(encoding="utf-8"), encoding="utf-8")
    config.write_text(f'[report]\nrules_file = "{custom}"\n', encoding="utf-8")
    settings = load_settings(config, ensure_dirs=False)
    assert settings.taxonomy_file == custom.resolve()

    config.write_text(f'[report]\ntaxonomy_file = "{custom}"\n', encoding="utf-8")
    settings = load_settings(config, ensure_dirs=False)
    assert settings.taxonomy_file == custom.resolve()


def test_env_rules_and_legacy_taxonomy_env_override(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.delenv("TECH_RADAR_RULES", raising=False)
    monkeypatch.delenv("TECH_RADAR_TAXONOMY", raising=False)
    rules = tmp_path / "rules.toml"
    rules.write_text(RULES_FILE.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("TECH_RADAR_RULES", str(rules))
    settings = load_settings(home_override=tmp_path, ensure_dirs=False)
    assert settings.rules_file == rules.resolve()
    monkeypatch.delenv("TECH_RADAR_RULES")
    monkeypatch.setenv("TECH_RADAR_TAXONOMY", str(rules))
    settings = load_settings(home_override=tmp_path, ensure_dirs=False)
    assert settings.rules_file == rules.resolve()


def test_legacy_taxonomy_toml_still_loads_and_classifies() -> None:
    taxonomy = load_taxonomy(LEGACY_TAXONOMY)
    assert taxonomy.keys == ("ai_algorithm", "ai_agent", "other_tech", "other_industry", "finance")
    result = Classifier(taxonomy).classify(
        _item(source="hacker_news", title="LLM pretraining benchmark")
    )
    assert result.category == "ai_algorithm"


def test_custom_rules_add_category_with_tags_and_keywords(tmp_path: Path) -> None:
    rules_path = tmp_path / "radar.toml"
    rules_path.write_text(
        """
[scoring]
tag = 3.0
keyword = 1.0

[categories.other_industry]
label = "其他业界"
priority = 40

[categories.robotics]
label = "机器人"
description = "机器人硬件与具身智能"
priority = 60
tags = ["机器人", "具身智能"]
keywords = ["机械臂", "人形机器人"]

[fallback]
category = "other_industry"
""",
        encoding="utf-8",
    )
    classifier = _classifier(rules_path)
    taxonomy = load_taxonomy(rules_path)
    assert taxonomy.keys == ("other_industry", "robotics")
    assert taxonomy.category("robotics").label == "机器人"

    by_tag = classifier.classify(
        _item(source="hacker_news", title="some launch", tags=("具身智能",))
    )
    assert by_tag.category == "robotics"
    by_keyword = classifier.classify(_item(source="hacker_news", title="新款人形机器人发布"))
    assert by_keyword.category == "robotics"


def test_custom_rules_source_defaults_and_fallback(tmp_path: Path) -> None:
    rules_path = tmp_path / "radar.toml"
    rules_path.write_text(
        """
[categories.other_industry]
label = "其他业界"
priority = 10

[categories.finance]
label = "财经"
priority = 20

[source_defaults]
github_trending = "finance"

[fallback]
category = "finance"
""",
        encoding="utf-8",
    )
    classifier = _classifier(rules_path)
    from_source = classifier.classify(_item(source="github_trending", title="unrelated title"))
    assert from_source.category == "finance"
    # Unknown/empty source falls back to [fallback].category instead of builtin.
    from_fallback = classifier.classify(_item(source="", title="unrelated title"))
    assert from_fallback.category == "finance"


def test_custom_scoring_changes_tag_weight(tmp_path: Path) -> None:
    base = """
[categories.one]
label = "One"
priority = 1
tags = ["Foo"]

[categories.two]
label = "Two"
priority = 2
tags = ["Bar"]

[fallback]
category = "two"
"""
    rules_path = tmp_path / "radar.toml"
    # With tag = 1.0 a single Foo tag is enough to choose one.
    rules_path.write_text(base + "\n[scoring]\ntag = 1.0\nkeyword = 1.0\n", encoding="utf-8")
    result = _classifier(rules_path).classify(
        _item(source="hacker_news", title="neutral", tags=("Foo",))
    )
    assert result.category == "one"

    # With tag = 0.5 a single Foo tag is below the threshold => fallback two.
    rules_path.write_text(base + "\n[scoring]\ntag = 0.5\nkeyword = 1.0\n", encoding="utf-8")
    result = _classifier(rules_path).classify(
        _item(source="hacker_news", title="neutral", tags=("Foo",))
    )
    assert result.category == "two"


def test_rules_validation_errors(tmp_path: Path) -> None:
    path = tmp_path / "bad.toml"

    # Unknown source in source_defaults.
    path.write_text(
        """
[categories.other_industry]
label = "Other"

[source_defaults]
no_such_source = "other_industry"
""",
        encoding="utf-8",
    )
    with pytest.raises(TaxonomyError, match="source_defaults 未知来源"):
        load_taxonomy(path)

    # fallback points to a missing category.
    path.write_text(
        """
[categories.other_industry]
label = "Other"

[fallback]
category = "missing"
""",
        encoding="utf-8",
    )
    with pytest.raises(TaxonomyError, match=r"fallback\.category 指向不存在的分类"):
        load_taxonomy(path)

    # source_defaults points to a missing category.
    path.write_text(
        """
[categories.other_industry]
label = "Other"

[source_defaults]
github_trending = "missing"
""",
        encoding="utf-8",
    )
    with pytest.raises(TaxonomyError, match="指向不存在的分类"):
        load_taxonomy(path)

    # Tags must be strings.
    path.write_text(
        """
[categories.other_industry]
label = "Other"
tags = [1, 2]
""",
        encoding="utf-8",
    )
    with pytest.raises(TaxonomyError, match="tags 必须是字符串数组"):
        load_taxonomy(path)

    # Empty string inside tags is invalid.
    path.write_text(
        """
[categories.other_industry]
label = "Other"
keywords = ["ok", " "]
""",
        encoding="utf-8",
    )
    with pytest.raises(TaxonomyError, match="keywords"):
        load_taxonomy(path)

    # Priority must be an integer.
    path.write_text(
        """
[categories.other_industry]
label = "Other"
priority = "high"
""",
        encoding="utf-8",
    )
    with pytest.raises(TaxonomyError, match="priority 必须是整数"):
        load_taxonomy(path)

    # Invalid scoring weights.
    path.write_text(
        """
[categories.other_industry]
label = "Other"

[scoring]
tag = 0
""",
        encoding="utf-8",
    )
    with pytest.raises(TaxonomyError, match=r"scoring\.tag 必须大于 0"):
        load_taxonomy(path)

    path.write_text(
        """
[categories.other_industry]
label = "Other"

[scoring]
tag = "fast"
""",
        encoding="utf-8",
    )
    with pytest.raises(TaxonomyError, match=r"scoring\.tag 必须是数字"):
        load_taxonomy(path)

    path.write_text(
        """
[categories.other_industry]
label = "Other"

[scoring]
unknown = 1.0
""",
        encoding="utf-8",
    )
    with pytest.raises(TaxonomyError, match="未知字段"):
        load_taxonomy(path)

    # Label required.
    path.write_text(
        """
[categories.other_industry]
priority = 1
""",
        encoding="utf-8",
    )
    with pytest.raises(TaxonomyError, match="label 必须是非空字符串"):
        load_taxonomy(path)

    # Duplicate TOML key yields a clear error.
    path.write_text(
        """
[categories.other_industry]
label = "Other"

[categories.other_industry]
label = "Again"
""",
        encoding="utf-8",
    )
    with pytest.raises(TaxonomyError, match="分类 key 重复"):
        load_taxonomy(path)

    # No categories at all.
    path.write_text("[scoring]\ntag = 3.0\n", encoding="utf-8")
    with pytest.raises(TaxonomyError):
        load_taxonomy(path)

    # Missing file.
    with pytest.raises(TaxonomyError, match="无法读取分类配置"):
        load_taxonomy(tmp_path / "missing.toml")


def test_rules_from_mapping_accepts_empty_arrays(tmp_path: Path) -> None:
    path = tmp_path / "radar.toml"
    path.write_text(
        """
[categories.other_industry]
label = "Other"
tags = []
keywords = []

[fallback]
category = "other_industry"
""",
        encoding="utf-8",
    )
    taxonomy = load_taxonomy(path)
    assert taxonomy.keys == ("other_industry",)
    assert taxonomy.effective_rules().tag_rules == {}
    assert taxonomy.effective_rules().fallback_category == "other_industry"


def test_rules_error_types(tmp_path: Path) -> None:
    path = tmp_path / "bad.toml"
    path.write_text(
        """
[categories.other_industry]
label = "Other"

[fallback]
category = "missing"
""",
        encoding="utf-8",
    )
    with pytest.raises(TopicRulesError):
        from scripts.tech_radar import topic_rules

        topic_rules.load_rules(path)


def test_report_settings_with_custom_rules_file_used_by_build(tmp_path: Path) -> None:
    rules_path = tmp_path / "radar.toml"
    rules_path.write_text(
        """
[categories.other_industry]
label = "其他业界"
priority = 40

[categories.robotics]
label = "机器人"
description = "机器人"
priority = 60
tags = ["机器人"]
keywords = ["机械臂"]
""",
        encoding="utf-8",
    )
    settings = make_settings(tmp_path, taxonomy_file=rules_path)
    assert settings.taxonomy_file == rules_path.resolve()
    taxonomy = load_taxonomy(settings.taxonomy_file)
    assert [c.label for c in taxonomy.categories] == ["其他业界", "机器人"]


def test_invalid_rules_file_rejected_from_config(tmp_path: Path) -> None:
    config = tmp_path / "tech-radar.toml"
    config.write_text('[report]\nrules_file = "does-not-exist.toml"\n', encoding="utf-8")
    settings = load_settings(config, ensure_dirs=False)
    with pytest.raises(TaxonomyError):
        load_taxonomy(settings.taxonomy_file)


def test_config_error_if_report_is_not_table(tmp_path: Path) -> None:
    config = tmp_path / "tech-radar.toml"
    config.write_text('report = "nope"\n', encoding="utf-8")
    with pytest.raises(ConfigError):
        load_settings(config, ensure_dirs=False)
