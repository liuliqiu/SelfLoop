from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from scripts.tech_radar.classify import Classifier
from scripts.tech_radar.config import Settings
from scripts.tech_radar.models import Classification, ClassifiedItem, RawItem
from scripts.tech_radar.report import build_report, write_reports
from scripts.tech_radar.report_history import load_history
from scripts.tech_radar.storage import RadarStore
from scripts.tech_radar.taxonomy import load_taxonomy
from scripts.tech_radar.urls import content_identity
from tech_radar_helpers import make_settings

NOW = datetime(2026, 11, 15, 3, 0, tzinfo=UTC)
WEEK = "2026-W46"


def seed(settings: Settings) -> None:
    taxonomy = load_taxonomy(settings.taxonomy_file)
    classifier = Classifier(taxonomy)
    groups: dict[str, list[RawItem]] = {
        "github_trending": [
            RawItem(
                source="github_trending",
                external_id="rust",
                title="Rust compiler 1.90 released",
                url="https://example.com/rust",
                summary="A faster compiler.",
            )
        ],
        "ai_index": [
            RawItem(
                source="ai_index",
                external_id="paper",
                title="LLM pretraining benchmark",
                url="https://example.com/paper",
                summary="A study of transformer training.",
                tags=("Foundation Models & LLMs",),
                score=100,
            )
        ],
        "hacker_news": [
            RawItem(
                source="hacker_news",
                external_id="agent",
                title="AI agent framework with MCP",
                url="https://example.com/agent",
                summary="Agentic tool use.",
                score=500,
            ),
            RawItem(
                source="hacker_news",
                external_id="shared-hn",
                title="Rust compiler 1.90 released",
                url="https://example.com/rust",
                score=200,
            ),
        ],
        "zhihu": [
            RawItem(
                source="zhihu",
                external_id="ceo",
                title="英伟达 CEO 辞职，公司融资与裁员",
                url="https://example.com/ceo",
                summary="公司新闻。",
                score=1_000_000,
            )
        ],
    }
    with RadarStore(settings.database_path) as store:
        for source, items in groups.items():
            run_id = f"run-{source}"
            store.start_run(
                run_id=run_id,
                source=source,
                started_at=NOW,
                week=WEEK,
                taxonomy_sha256=taxonomy.sha256,
            )
            classified = tuple(
                ClassifiedItem(item=item, classification=classifier.classify(item))
                for item in items
            )
            store.save_items(
                run_id=run_id,
                source=source,
                week=WEEK,
                fetched_at=NOW,
                items=classified,
            )
            raw = settings.raw_dir / WEEK / f"{source}.html"
            raw.parent.mkdir(parents=True, exist_ok=True)
            raw.write_text(f"raw {source}", encoding="utf-8")
            markdown = settings.markdown_dir / WEEK / f"{source}.md"
            markdown.parent.mkdir(parents=True, exist_ok=True)
            markdown.write_text(f"# {source}\n", encoding="utf-8")
            store.finish_run(
                run_id=run_id,
                finished_at=NOW,
                status="success",
                item_count=len(items),
                error="",
                raw_paths=(raw,),
                markdown_path=markdown,
            )


def test_report_has_dynamic_categories_and_process_outputs(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    taxonomy = load_taxonomy(settings.taxonomy_file)
    seed(settings)
    trace = build_report(settings, taxonomy, WEEK, now=NOW)
    assert [category.key for category in trace.categories] == [
        "ai_algorithm",
        "ai_agent",
        "other_tech",
        "other_industry",
        "finance",
    ]
    assert trace.flow["unique_items"] == 5
    assert trace.flow["deduped_items"] == 4
    assert trace.dedupe
    assert trace.selected_items
    paths = write_reports(trace)
    for path in paths.values():
        assert path.exists()
    summary = paths["summary_md"].read_text(encoding="utf-8")
    assert "AI 算法方面最新进展" in summary
    assert "AI Agent 方面最新进展" in summary
    assert "生成过程" in summary
    assert "| 中指云 |" not in summary
    summary_json = json.loads(paths["summary_json"].read_text(encoding="utf-8"))
    assert summary_json["report_version"] == 2
    assert summary_json["sections"]
    assert summary_json["novelty"]["new"] > 0
    assert all(entry["source"] != "cih_index" for entry in summary_json["sources"])
    process = paths["process_md"].read_text(encoding="utf-8")
    assert "源文件清单" in process
    assert "raw/" in process
    assert "markdown/" in process
    assert "条目与源文件映射" in process
    process_json = json.loads(paths["process_json"].read_text(encoding="utf-8"))
    assert process_json["flow"]["unique_items"] == 5
    assert "zhihu_cookie_set" in process_json["config"]


def test_write_reports_splits_categories_and_uses_radar_prefix(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    seed(settings)
    taxonomy = load_taxonomy(settings.taxonomy_file)
    trace = build_report(settings, taxonomy, WEEK, now=NOW)
    paths = write_reports(trace)

    assert paths["summary_md"].name == f"radar-{WEEK}.md"
    assert paths["category_dir"].name == f"radar-{WEEK}"
    category_names = {path.name for path in trace.category_md_paths.values()}
    assert {"AI 算法.md", "AI Agent.md", "财经.md"} <= category_names

    index = paths["summary_md"].read_text(encoding="utf-8")
    assert index.startswith(f"# 雷达周报 · {WEEK}")
    assert "技术雷达周报" not in index
    assert "## 分类分册" in index
    assert "`AI 算法.md`" in index
    assert "`AI Agent.md`" in index

    ai_algorithm = paths["category_dir"] / "AI 算法.md"
    content = ai_algorithm.read_text(encoding="utf-8")
    assert content.startswith(f"# AI 算法 · {WEEK}")
    assert "AI 算法方面最新进展" in content
    assert "AI Agent 方面最新进展" not in content
    assert "https://example.com/paper" in content
    assert "https://example.com/agent" not in content

    ai_agent = (paths["category_dir"] / "AI Agent.md").read_text(encoding="utf-8")
    assert "AI Agent 方面最新进展" in ai_agent
    assert "https://example.com/agent" in ai_agent

    summary_json = json.loads(paths["summary_json"].read_text(encoding="utf-8"))
    assert summary_json["outputs"]["category_dir"].endswith(f"radar-{WEEK}")
    assert summary_json["outputs"]["category_mds"]["ai_agent"].endswith("AI Agent.md")


def test_taxonomy_can_add_a_fifth_category(tmp_path: Path) -> None:
    taxonomy_path = tmp_path / "taxonomy.toml"
    blocks = []
    for index in range(1, 6):
        blocks.append(
            f"""
[[categories]]
key = "cat{index}"
label = "分类{index}"
priority = {index}
threshold = 0.0
"""
        )
    taxonomy_path.write_text("\n".join(blocks), encoding="utf-8")
    settings = make_settings(tmp_path, taxonomy_file=taxonomy_path)
    seed(settings)
    taxonomy = load_taxonomy(taxonomy_path)
    trace = build_report(settings, taxonomy, WEEK, now=NOW)
    assert len(trace.categories) == 5
    paths = write_reports(trace)
    summary = paths["summary_md"].read_text(encoding="utf-8")
    assert "分类5" in summary


def test_process_document_does_not_leak_cookie(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    settings = replace(settings, zhihu_cookie="super-secret-cookie")
    seed(settings)
    taxonomy = load_taxonomy(settings.taxonomy_file)
    trace = build_report(settings, taxonomy, WEEK, now=NOW)
    paths = write_reports(trace)
    assert "super-secret-cookie" not in paths["process_json"].read_text(encoding="utf-8")
    assert "super-secret-cookie" not in paths["process_md"].read_text(encoding="utf-8")


def seed_mismatched_agent(settings: Settings) -> None:
    taxonomy = load_taxonomy(settings.taxonomy_file)
    item = RawItem(
        source="hacker_news",
        external_id="mismatch",
        title="AI agent framework with MCP",
        url="https://example.com/mismatch",
        summary="Agentic tool use.",
        score=500,
    )
    with RadarStore(settings.database_path) as store:
        run_id = "run-mismatch"
        store.start_run(
            run_id=run_id,
            source="hacker_news",
            started_at=NOW,
            week=WEEK,
            taxonomy_sha256=taxonomy.sha256,
        )
        store.save_items(
            run_id=run_id,
            source="hacker_news",
            week=WEEK,
            fetched_at=NOW,
            items=(
                ClassifiedItem(
                    item=item,
                    classification=Classification(
                        category="other_tech",
                        confidence=0.9,
                        reason="seeded mismatch",
                    ),
                ),
            ),
        )
        store.finish_run(
            run_id=run_id,
            finished_at=NOW,
            status="success",
            item_count=1,
            error="",
            raw_paths=(),
            markdown_path=None,
        )


def test_report_reclassifies_with_current_rules(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    seed_mismatched_agent(settings)
    taxonomy = load_taxonomy(settings.taxonomy_file)
    trace = build_report(settings, taxonomy, WEEK, now=NOW)
    item = next(entry for entry in trace.items if entry.title == "AI agent framework with MCP")
    assert item.fetch_category == "other_tech"
    assert item.report_category == "ai_agent"
    paths = write_reports(trace)
    process = paths["process_md"].read_text(encoding="utf-8")
    assert "分类变化" in process
    assert "AI agent framework with MCP" in process


def test_process_document_redacts_proxy_credentials(tmp_path: Path) -> None:
    from scripts.tech_radar.proxy import ProxySettings, Socks5Proxy

    settings = make_settings(tmp_path)
    settings = replace(
        settings,
        proxy=ProxySettings(
            socks=Socks5Proxy("127.0.0.1", 1081, "user", "proxy-secret"),
            hosts=("github.com",),
        ),
    )
    seed(settings)
    taxonomy = load_taxonomy(settings.taxonomy_file)
    trace = build_report(settings, taxonomy, WEEK, now=NOW)
    paths = write_reports(trace)
    process_md = paths["process_md"].read_text(encoding="utf-8")
    process_json = paths["process_json"].read_text(encoding="utf-8")
    assert "proxy-secret" not in process_md
    assert "proxy-secret" not in process_json
    assert "socks5h://127.0.0.1:1081" in process_md


def test_report_suppresses_repeats_and_can_keep_them(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    seed(settings)
    taxonomy = load_taxonomy(settings.taxonomy_file)
    history_root = tmp_path / "history"
    history_week = "2026-W45"
    directory = history_root / history_week
    directory.mkdir(parents=True)
    (directory / f"tech-radar-{history_week}.process.json").write_text(
        json.dumps(
            {
                "week": history_week,
                "items": [
                    {
                        "url": "https://example.com/rust",
                        "title": "Rust compiler 1.90 released",
                        "sources": ["github_trending", "hacker_news"],
                        "report_category": "other_tech",
                        "summary": "A faster compiler.",
                        "rank_score": 0.5,
                        "score": None,
                        "tags": ["github"],
                        "decision": "selected",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    history = load_history([history_root], WEEK, weeks=1)
    trace = build_report(settings, taxonomy, WEEK, now=NOW, history=history)
    rust = next(item for item in trace.items if item.url == "https://example.com/rust")
    assert rust.novelty == "repeat"
    assert rust.decision == "repeat_suppressed"
    assert all(item.url != "https://example.com/rust" for item in trace.selected_items)

    kept = build_report(
        settings,
        taxonomy,
        WEEK,
        now=NOW,
        history=history,
        repeat_policy="include",
    )
    kept_rust = next(item for item in kept.items if item.url == "https://example.com/rust")
    assert kept_rust.decision == "selected"


def test_write_reports_uses_link_proxy_map(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    seed(settings)
    taxonomy = load_taxonomy(settings.taxonomy_file)
    trace = build_report(settings, taxonomy, WEEK, now=NOW)
    assert trace.selected_items
    item = trace.selected_items[0]
    proxy = "http://127.0.0.1:8765/l/l_test"
    paths = write_reports(trace, link_urls={item.url: proxy})

    summary_md = paths["summary_md"].read_text(encoding="utf-8")
    assert proxy in summary_md
    assert item.url not in summary_md

    summary_json = json.loads(paths["summary_json"].read_text(encoding="utf-8"))
    summary_urls = [
        entry["url"] for category in summary_json["categories"] for entry in category["items"]
    ]
    assert proxy in summary_urls

    process_json = paths["process_json"].read_text(encoding="utf-8")
    assert item.url in process_json


def seed_content(settings: Settings, *, with_ai: bool = True) -> None:
    taxonomy = load_taxonomy(settings.taxonomy_file)
    classifier = Classifier(taxonomy)
    markdown = settings.markdown_dir / WEEK / "cih.md"
    markdown.parent.mkdir(parents=True, exist_ok=True)
    markdown.write_text("# 中指云\n\n## 城市指数\n", encoding="utf-8")
    item = RawItem(
        source="cih_index",
        external_id="newhouse-2026-10",
        title="2026年10月百城新建住宅价格指数",
        url="https://example.com/cih?month=2026-10",
        summary="规则摘要",
        tags=("中指云", "房地产"),
        extra=(
            {
                "ai_summary": "AI 总结：均价环比微涨，上涨城市增加。",
                "ai_summary_status": "ok",
                "ai_summary_model": "fake-model",
                "ai_summary_input_chars": 1234,
            }
            if with_ai
            else {}
        ),
    )
    with RadarStore(settings.database_path) as store:
        store.start_run(
            run_id="run-cih",
            source="cih_index",
            started_at=NOW,
            week=WEEK,
            taxonomy_sha256=taxonomy.sha256,
        )
        store.save_items(
            run_id="run-cih",
            source="cih_index",
            week=WEEK,
            fetched_at=NOW,
            items=(
                ClassifiedItem(
                    item=item,
                    classification=classifier.classify(item),
                ),
            ),
        )
        store.finish_run(
            run_id="run-cih",
            finished_at=NOW,
            status="success",
            item_count=1,
            error="",
            raw_paths=(),
            markdown_path=markdown,
        )


def test_content_item_links_to_markdown_and_uses_ai_summary(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    seed_content(settings)
    taxonomy = load_taxonomy(settings.taxonomy_file)
    trace = build_report(settings, taxonomy, WEEK, now=NOW)
    item = next(entry for entry in trace.selected_items if entry.sources == ["cih_index"])
    assert item.fetch_type == "content"
    assert item.ai_summary.startswith("AI 总结")

    paths = write_reports(trace)
    summary = paths["summary_md"].read_text(encoding="utf-8")
    finance = (paths["category_dir"] / "财经.md").read_text(encoding="utf-8")
    assert "/artifacts/view?path=" in summary
    assert "/artifacts/view?path=" in finance
    assert "AI 总结：均价环比微涨" in summary
    assert "AI 总结：均价环比微涨" in finance
    assert "https://example.com/cih?month=2026-10" not in finance

    payload = json.loads(paths["summary_json"].read_text(encoding="utf-8"))
    json_item = next(
        entry
        for category in payload["categories"]
        for entry in category["items"]
        if entry["source_url"] == "https://example.com/cih?month=2026-10"
    )
    assert json_item["url"].startswith("/artifacts/view?")
    assert json_item["fetch_type"] == "content"
    assert json_item["summary"] == "规则摘要"
    assert json_item["display_summary"].startswith("AI 总结")
    assert json_item["ai_summary_status"] == "ok"

    process = json.loads(paths["process_json"].read_text(encoding="utf-8"))
    process_item = process["items"][0]
    assert process_item["source_url"] == "https://example.com/cih?month=2026-10"
    assert process_item["link_url"].startswith("/artifacts/view?")
    assert process_item["ai_summary_model"] == "fake-model"


def test_content_item_without_ai_uses_deterministic_summary(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    seed_content(settings, with_ai=False)
    taxonomy = load_taxonomy(settings.taxonomy_file)
    trace = build_report(settings, taxonomy, WEEK, now=NOW)
    paths = write_reports(trace)
    finance = (paths["category_dir"] / "财经.md").read_text(encoding="utf-8")
    assert "/artifacts/view?path=" in finance
    assert "规则摘要" in finance
    assert "AI 摘要" not in finance


def _seed_groups(settings: Settings, groups: dict[str, list[RawItem]]) -> None:
    taxonomy = load_taxonomy(settings.taxonomy_file)
    classifier = Classifier(taxonomy)
    with RadarStore(settings.database_path) as store:
        for source, raw_items in groups.items():
            run_id = f"run-{source}"
            store.start_run(
                run_id=run_id,
                source=source,
                started_at=NOW,
                week=WEEK,
                taxonomy_sha256=taxonomy.sha256,
            )
            store.save_items(
                run_id=run_id,
                source=source,
                week=WEEK,
                fetched_at=NOW,
                items=tuple(
                    ClassifiedItem(item=item, classification=classifier.classify(item))
                    for item in raw_items
                ),
            )
            store.finish_run(
                run_id=run_id,
                finished_at=NOW,
                status="success",
                item_count=len(raw_items),
                error="",
                raw_paths=(),
                markdown_path=None,
            )


def _paper(
    *,
    source: str,
    arxiv_id: str,
    url: str,
    title: str,
    summary: str = "",
    score: int | None = None,
    score_label: str = "",
) -> RawItem:
    return RawItem(
        source=source,
        external_id=arxiv_id,
        title=title,
        url=url,
        summary=summary,
        score=score,
        score_label=score_label,
        extra={"arxiv_id": arxiv_id},
    )


def test_content_identity_normalizes_arxiv_versions() -> None:
    assert content_identity("https://arxiv.org/abs/2611.28231v2", {}) == "arxiv:2611.28231"
    assert content_identity("https://huggingface.co/papers/2611.28231", {}) == "arxiv:2611.28231"
    assert content_identity("https://example.com/paper", {"arxiv_id": "2611.28231v3"}) == (
        "arxiv:2611.28231"
    )


def test_report_dedupes_same_arxiv_across_sources(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    title = "Evaluating Memanto on DolphinBench for AI Agents"
    arxiv_id = "2611.28231"
    _seed_groups(
        settings,
        {
            "modelscope_papers": [
                _paper(
                    source="modelscope_papers",
                    arxiv_id=arxiv_id,
                    url=f"https://arxiv.org/abs/{arxiv_id}",
                    title=title,
                    summary="中文摘要",
                    score=350,
                    score_label="影响力",
                )
            ],
            "huggingface_papers": [
                _paper(
                    source="huggingface_papers",
                    arxiv_id=arxiv_id,
                    url=f"https://huggingface.co/papers/{arxiv_id}",
                    title=title,
                    summary="English summary",
                    score=4,
                    score_label="点赞",
                )
            ],
        },
    )
    taxonomy = load_taxonomy(settings.taxonomy_file)
    trace = build_report(settings, taxonomy, WEEK, now=NOW)

    matches = [item for item in trace.items if item.title == title]
    assert len(matches) == 1
    assert matches[0].sources == ["modelscope_papers", "huggingface_papers"]
    assert matches[0].content_key == f"arxiv:{arxiv_id}"
    assert len(trace.dedupe) == 1
    assert trace.dedupe[0].key == f"arxiv:{arxiv_id}"

    paths = write_reports(trace)
    process = json.loads(paths["process_json"].read_text(encoding="utf-8"))
    entry = next(item for item in process["items"] if item["title"] == title)
    assert entry["content_key"] == f"arxiv:{arxiv_id}"
    assert process["dedupe"][0]["key"] == f"arxiv:{arxiv_id}"


def test_report_does_not_merge_different_arxiv_ids_by_title(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    title = "A sufficiently distinctive paper title"
    _seed_groups(
        settings,
        {
            "modelscope_papers": [
                _paper(
                    source="modelscope_papers",
                    arxiv_id="2611.11111",
                    url="https://arxiv.org/abs/2611.11111",
                    title=title,
                )
            ],
            "huggingface_papers": [
                _paper(
                    source="huggingface_papers",
                    arxiv_id="2611.22222",
                    url="https://huggingface.co/papers/2611.22222",
                    title=title,
                )
            ],
        },
    )
    taxonomy = load_taxonomy(settings.taxonomy_file)
    trace = build_report(settings, taxonomy, WEEK, now=NOW)
    matches = [item for item in trace.items if item.title == title]
    assert len(matches) == 2
    assert {item.content_key for item in matches} == {"arxiv:2611.11111", "arxiv:2611.22222"}
    assert trace.dedupe == []


def test_report_merges_same_title_without_strong_identity(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    title = "A long enough duplicate title for fallback"
    _seed_groups(
        settings,
        {
            "wallstreetcn": [
                RawItem(
                    source="wallstreetcn",
                    external_id="a",
                    title=title,
                    url="https://example.com/a",
                )
            ],
            "cls": [
                RawItem(
                    source="cls",
                    external_id="b",
                    title=title,
                    url="https://example.com/b",
                )
            ],
        },
    )
    taxonomy = load_taxonomy(settings.taxonomy_file)
    trace = build_report(settings, taxonomy, WEEK, now=NOW)
    matches = [item for item in trace.items if item.title == title]
    assert len(matches) == 1
    assert matches[0].sources == ["wallstreetcn", "cls"]
    assert trace.dedupe[0].key.startswith("title:")


def test_report_merges_same_url_with_different_titles(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    url = "https://example.com/shared"
    _seed_groups(
        settings,
        {
            "wallstreetcn": [
                RawItem(
                    source="wallstreetcn",
                    external_id="a",
                    title="First sufficiently long title",
                    url=url,
                ),
                RawItem(
                    source="wallstreetcn",
                    external_id="b",
                    title="Second sufficiently long title",
                    url=url,
                ),
            ]
        },
    )
    taxonomy = load_taxonomy(settings.taxonomy_file)
    trace = build_report(settings, taxonomy, WEEK, now=NOW)
    assert len([item for item in trace.items if item.canonical_url == url]) == 1
    assert trace.dedupe[0].key == url
