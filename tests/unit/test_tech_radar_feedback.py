from __future__ import annotations

from scripts.tech_radar.feedback import build_feedback
from scripts.tech_radar.link_proxy import LinkProxyError
from scripts.tech_radar.report_types import HistoryEntry, HistoryTrace
from scripts.tech_radar.taxonomy import load_taxonomy
from tech_radar_helpers import REPO_ROOT


class FakeLinkClient:
    def __init__(self, links: list[dict[str, object]]) -> None:
        self.links = links
        self.calls: list[str] = []

    def list_links(self, *, source: str, limit: int = 500) -> list[dict[str, object]]:
        self.calls.append(source)
        return self.links


def _history() -> HistoryTrace:
    history = HistoryTrace(weeks=["2026-W46"])
    history.entries["https://example.com/a"] = HistoryEntry(
        week="2026-W46",
        category="ai_agent",
        sources=["github_trending"],
        title="Agent A",
        url="https://example.com/a",
        canonical_url="https://example.com/a",
        summary_hash="x",
        rank_score=0.5,
        score=100,
    )
    history.entries["https://example.com/b"] = HistoryEntry(
        week="2026-W46",
        category="other_tech",
        sources=["github_trending"],
        title="Tech B",
        url="https://example.com/b",
        canonical_url="https://example.com/b",
        summary_hash="y",
        rank_score=0.4,
        score=50,
    )
    return history


def test_feedback_computes_category_ctr_and_boost() -> None:
    taxonomy = load_taxonomy(REPO_ROOT / "scripts" / "tech_radar" / "taxonomy.toml")
    client = FakeLinkClient(
        [
            {"url": "https://example.com/a", "title": "Agent A", "click_count": 10},
            {"url": "https://example.com/unknown", "title": "?", "click_count": 2},
        ]
    )
    feedback = build_feedback(client, _history(), taxonomy, weeks=1, weight=0.15)
    assert feedback.available
    assert feedback.total_clicks == 10
    by_key = {entry.key: entry for entry in feedback.categories}
    assert by_key["ai_agent"].clicks == 10
    assert by_key["ai_agent"].selected == 1
    assert by_key["ai_agent"].ctr == 10.0
    assert by_key["other_tech"].clicks == 0
    assert feedback.unmatched
    assert client.calls == ["tech-radar/2026-W46"]


def test_feedback_without_client_unavailable() -> None:
    taxonomy = load_taxonomy(REPO_ROOT / "scripts" / "tech_radar" / "taxonomy.toml")
    feedback = build_feedback(None, _history(), taxonomy)
    assert not feedback.available
    assert "链接代理" in feedback.error


def test_feedback_handles_no_data() -> None:
    taxonomy = load_taxonomy(REPO_ROOT / "scripts" / "tech_radar" / "taxonomy.toml")
    feedback = build_feedback(FakeLinkClient([]), _history(), taxonomy, weeks=1)
    assert feedback.available
    assert feedback.total_clicks == 0
    assert all(entry.boost == 1.0 for entry in feedback.categories)


def test_feedback_api_failure_is_non_fatal() -> None:
    class FailingClient:
        def list_links(self, *, source: str, limit: int = 500) -> list[dict[str, object]]:
            raise LinkProxyError("down")

    taxonomy = load_taxonomy(REPO_ROOT / "scripts" / "tech_radar" / "taxonomy.toml")
    feedback = build_feedback(FailingClient(), _history(), taxonomy)  # type: ignore[arg-type]
    assert not feedback.available
    assert "down" in feedback.error
