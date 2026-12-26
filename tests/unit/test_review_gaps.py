"""Issue #37: gap rule convergence, normalization and legacy W52 cleanup."""

from __future__ import annotations

import json

import pytest
import pytest_asyncio

from task_center.material_sources import clear_material_sources, register_material_source
from task_center.services import (
    access,
    periods,
    review_chat,
    review_gaps,
    review_process,
)
from task_center.services.review_material_providers import (
    CardsMaterialProvider,
    GarminHealthMaterialProvider,
    PeriodContextMaterialProvider,
    RunsMaterialProvider,
)
from task_center.storage.db import Database


@pytest_asyncio.fixture
async def database(config):
    db = await Database.open(config)
    try:
        yield db
    finally:
        await db.close()


@pytest.fixture(autouse=True)
def _register_sources():
    clear_material_sources()
    for provider in (
        CardsMaterialProvider(),
        RunsMaterialProvider(),
        PeriodContextMaterialProvider(),
        GarminHealthMaterialProvider(),
    ):
        register_material_source(provider)
    yield
    clear_material_sources()


async def _period(db, admin, kind: str, key: str) -> dict:
    await periods.ensure_period(db, kind, key, actor=admin)
    row = await periods.get_period_by_key(db, kind, key, actor=admin)
    return periods.period_dict(row)  # type: ignore[arg-type]


def _materials(*, intent: bool = False, runs: list[dict] | None = None) -> dict:
    categories: list[dict] = []
    if intent:
        categories.append(
            {
                "key": "context",
                "items": [
                    {
                        "source_id": "ctx_intent",
                        "title": "本周期意图",
                        "tags": ["context", "intent"],
                    }
                ],
            }
        )
    if runs:
        categories.append({"key": "runs", "items": runs})
    return {
        "categories": categories,
        "cards": [],
        "unlinked": [],
        "gaps": [],
        "coverage_notes": [],
        "summary_text": "材料汇总",
        "total": 1,
    }


def test_gap_normalization_filters_noise_merges_and_caps() -> None:
    raw = [
        {"question": "知识库 OSS 迁移是否已上线？", "reason": "想确认卡片结果"},
        {"question": "fetch_all 错误输出 1 行，需要处理吗？", "reason": "stderr"},
        {"question": "本周期你有哪些自身改变和反思？", "reason": "反思"},
        {"question": "生活事项逐条核对：每天早睡完成了吗？", "reason": "生活"},
        {"question": "本周期最想推进什么？", "kind": "intent"},
        {"question": "下一周期重点是什么？", "kind": "intent"},
        {"question": "要不要把 OSS 迁移改到下周五安排？", "kind": "decision", "priority": 2},
        {"question": "健康数据未抓取，需要补吗？"},
        {"question": "请回答：" + "很长的问题" * 30 + "？还有别的吗？", "priority": 1},
    ]
    gaps = review_gaps.normalize_gaps(raw)
    assert len(gaps) <= 3
    assert all(len(gap["question"]) <= 40 for gap in gaps)
    assert all(
        {"kind", "question", "reason", "priority", "sources", "resolution"} <= set(gap)
        for gap in gaps
    )
    assert all(gap["kind"] in review_gaps.GAP_KINDS for gap in gaps)
    assert [gap["priority"] for gap in gaps] == sorted(gap["priority"] for gap in gaps)
    questions = " ".join(gap["question"] for gap in gaps)
    for banned in ("错误输出", "自身改变", "是否已上线", "生活事项"):
        assert banned not in questions
    intent = next(gap for gap in gaps if gap["kind"] == "intent")
    assert intent["question"] == "本周期意图和下一周期重点是什么？"


def test_long_legacy_w52_result_reflection_and_life_gaps_are_filtered() -> None:
    noisy = [
        (
            "SelfLoop 周三计划里的「实现并关闭 issues #1-#6」和「#7/#9-#12/#14-#20」，"
            "到周末实际关闭了哪些、哪些还没动？"
        ),
        "知识库的「OSS数据迁移，测试，上线准备」这周走到哪一步、是否已上线？",
        "AI助理「利冲需求对齐 → 利冲需求开发」本周完成到哪一步？",
        "本周你自己有什么做法或认识上的改变？材料里没有任何反思类记录。",
        "生活侧这些事项是否都落地了：买 iPhone17 以旧换新、旧手机回收？",
        "SelfLoop 周三计划里的「实现并关闭 issues #1-#6」和「#7…",
    ]
    for question in noisy:
        assert review_gaps.is_noisy_gap(question), question
    kept = review_gaps.normalize_gaps(
        [
            *({"question": question} for question in noisy),
            {"question": "Orca 兼容阻塞下周是绕过还是等待？", "kind": "decision"},
        ]
    )
    assert len(kept) == 1
    assert kept[0]["question"].startswith("Orca")


def test_cleanup_legacy_gaps_always_merges_regenerated_intent_and_coverage() -> None:
    state = {
        "draft": {
            "sections": [],
            "gaps": [
                {
                    "question": "AI助理「利冲需求对齐」本周完成到哪一步？",
                    "sources": [],
                    "resolution": "",
                },
                {
                    "question": "Orca 兼容阻塞下周是绕过还是等待？",
                    "kind": "decision",
                    "priority": 2,
                    "sources": [],
                    "resolution": "",
                },
            ],
        }
    }
    materials = _materials()
    materials["coverage_notes"] = [
        {
            "source_id": "coverage_health",
            "label": "健康数据未抓取（Garmin）",
            "reason": "健康源本周期没有数据。",
        }
    ]
    assert review_gaps.cleanup_legacy_gaps(state, materials) is True
    gaps = state["draft"]["gaps"]
    assert any(gap["kind"] == "intent" for gap in gaps)
    assert not any("完成到哪一步" in gap["question"] for gap in gaps)
    assert len(gaps) <= 3


def test_gap_normalization_coverage_is_note_not_question() -> None:
    gaps = review_gaps.normalize_gaps(
        [
            {"question": "GitHub 未配置，是否需要接入？", "kind": "decision"},
            {"question": "健康数据未抓取，怎么办？"},
        ],
        previous={},
    )
    coverage = [gap for gap in gaps if gap["kind"] == "coverage"]
    assert coverage
    assert all(not gap["question"].endswith(("?", "？")) for gap in coverage)
    assert all(gap["question"].startswith("覆盖提示：") for gap in coverage)
    assert all(gap["priority"] >= 4 for gap in coverage)
    assert all(gap["resolution"] == "" for gap in coverage)


def test_gap_normalization_preserves_resolution_and_merges_duplicates() -> None:
    previous = {
        "gaps": [
            {"question": "要不要继续推进 OSS 迁移？", "resolution": "next_cycle"},
        ]
    }
    gaps = review_gaps.normalize_gaps(
        [
            {
                "question": "要不要继续推进 OSS 迁移？",
                "kind": "decision",
                "priority": 3,
                "sources": ["cap_1"],
            },
            {
                "question": "要不要继续推进 OSS 迁移",
                "kind": "decision",
                "priority": 1,
                "sources": ["cap_2"],
            },
        ],
        previous=previous,
    )
    assert len(gaps) == 1
    assert gaps[0]["question"] == "要不要继续推进 OSS 迁移？"
    assert gaps[0]["priority"] == 1
    assert gaps[0]["resolution"] == "next_cycle"
    assert gaps[0]["sources"] == ["cap_1", "cap_2"]


def test_rule_gaps_merge_intent_runs_and_coverage() -> None:
    materials = _materials(
        runs=[
            {
                "source_id": "run_group_fetch",
                "title": "fetch_all",
                "metadata": {
                    "total": 5,
                    "success_count": 5,
                    "failed_count": 0,
                    "no_output_count": 0,
                    "status": "success",
                },
            }
        ]
    )
    materials["coverage_notes"] = [
        {
            "source_id": "coverage_health",
            "label": "健康数据未抓取（Garmin）",
            "reason": "健康与运动（Garmin）在本周期没有可用数据。",
        }
    ]
    gaps = review_gaps.rule_gaps(materials, previous={"sections": []})
    assert len(gaps) <= 3
    intent = next(gap for gap in gaps if gap["kind"] == "intent")
    assert intent["question"] == "本周期意图和下一周期重点是什么？"
    assert len(intent["question"]) <= 40
    coverage = next(gap for gap in gaps if gap["kind"] == "coverage")
    assert coverage["question"] == "覆盖提示：健康数据未抓取"
    assert not coverage["question"].endswith(("?", "？"))
    # Successful runs (even with ordinary stderr) never become gaps.
    assert not any(gap["kind"] == "contradiction" for gap in gaps)

    # Current intent present -> only next-period focus remains as intent gap.
    with_intent = review_gaps.rule_gaps(_materials(intent=True), previous={"sections": []})
    intent_only = next(gap for gap in with_intent if gap["kind"] == "intent")
    assert intent_only["question"] == "下一周期（下周）重点是什么？"
    # Both present -> no intent gap at all.
    complete = review_gaps.rule_gaps(_materials(intent=True), previous={"next_steps": ["写周报"]})
    assert not any(gap["kind"] == "intent" for gap in complete)


def test_rule_gaps_failed_or_no_output_run_is_contradiction() -> None:
    for metadata in (
        {"failed_count": 1, "no_output_count": 0, "status": "mixed", "total": 2},
        {"failed_count": 0, "no_output_count": 1, "status": "mixed", "total": 1},
    ):
        materials = _materials(
            intent=True,
            runs=[
                {
                    "source_id": "run_group_fetch",
                    "title": "fetch_all",
                    "metadata": metadata,
                }
            ],
        )
        gaps = review_gaps.rule_gaps(materials, previous={"next_steps": ["x"]})
        contradiction = next(gap for gap in gaps if gap["kind"] == "contradiction")
        assert contradiction["priority"] == 1
        assert "fetch_all" in contradiction["question"]
        assert contradiction["sources"] == ["run_group_fetch"]


async def test_legacy_w52_gaps_cleaned_on_view_and_resume_without_losing_history(
    database,
) -> None:
    admin = await access.ensure_default_admin(database)
    period = await _period(database, admin, "week", "2026-W52")
    started = await review_chat.start_or_resume(
        database, period["id"], gateway=None, config=None, actor=admin
    )
    state = dict(started["state"])
    state["messages"] = [
        {
            "role": "user",
            "content": "用户澄清：OSS 迁移下周上线",
            "created_at": "2026-12-25T00:00:00+00:00",
        },
        {
            "role": "assistant",
            "content": "材料汇总：旧回复",
            "created_at": "2026-12-25T00:01:00+00:00",
        },
    ]
    state["draft"] = {
        "sections": [
            {"title": "目标回顾", "content": "旧目标内容", "sources": []},
            {"title": "进展与成果", "content": "旧成果内容", "sources": []},
            {"title": "反思与收获", "content": "旧反思", "sources": []},
            {"title": "下周期重点", "content": "- 继续推进 OSS 迁移", "sources": []},
            {"title": "其他", "content": "", "sources": []},
        ],
        "gaps": [
            {
                "question": "知识库 OSS 迁移是否已上线？",
                "sources": [],
                "resolution": "now",
            },
            {
                "question": "fetch_all 错误输出 1 行，是否需要处理？",
                "sources": [],
                "resolution": "",
            },
            {
                "question": "本周期你有哪些自身改变和反思？",
                "sources": [],
                "resolution": "",
            },
            {
                "question": "生活事项逐条核对：每天运动完成了吗？",
                "sources": [],
                "resolution": "",
            },
            {
                "question": "下周要不要调整 OSS 迁移上线窗口？",
                "kind": "decision",
                "priority": 1,
                "sources": ["card_oss"],
                "resolution": "next_cycle",
            },
            {
                "question": (
                    "请详细说明本周所有生活事项以及每张计划卡片实际完成情况，"
                    "并逐条回答是否按计划完成？"
                ),
                "sources": [],
                "resolution": "",
            },
        ],
        "next_steps": [],
        "strengthen": ["继续推进 OSS 迁移"],
        "statements": ["用户澄清：OSS 迁移下周上线"],
        "updated_at": "2026-12-25T00:02:00+00:00",
    }
    process = started["process"]
    await review_process.save_process_state(
        database, str(process["id"]), state, actor=admin, owner_id=admin.id
    )

    # Read-only view shows cleaned, structured, short gaps without persisting.
    view = await review_chat.build_review_view(
        database,
        period=period,
        owner_id=admin.id,
        config=None,
        can_write=True,
        actor=admin,
    )
    assert view["view_state"] == "draft"
    gaps = view["draft"]["gaps"]
    assert 1 <= len(gaps) <= 3
    assert all(gap["kind"] in review_gaps.GAP_KINDS for gap in gaps)
    assert all(len(gap["question"]) <= 40 for gap in gaps)
    text = json.dumps(gaps, ensure_ascii=False)
    assert "错误输出" not in text
    assert "自身改变" not in text
    assert "生活事项" not in text
    assert "是否已上线" not in text
    decision = next(gap for gap in gaps if gap["question"].startswith("下周要不要"))
    assert decision["resolution"] == "next_cycle"
    assert view["state"]["messages"][0]["content"] == "用户澄清：OSS 迁移下周上线"
    sections = {section["title"]: section for section in view["draft"]["sections"]}
    assert sections["目标回顾"]["content"] == "旧目标内容"
    assert sections["进展与成果"]["content"] == "旧成果内容"
    archive = view["state"].get("gap_cleanup") or []
    assert archive and archive[0]["dropped"][0]["question"] == "知识库 OSS 迁移是否已上线？"
    assert archive[0]["dropped"][0]["resolution"] == "now"
    # GET/view did not write the process row.
    raw = await review_process.get_process_for_period(
        database, period["id"], actor=admin, owner_id=admin.id
    )
    assert raw is not None
    assert any("是否已上线" in str(gap.get("question")) for gap in raw["state"]["draft"]["gaps"])

    # Resuming persists the normalized gaps; messages/history remain intact.
    resumed = await review_chat.start_or_resume(
        database, period["id"], gateway=None, config=None, actor=admin
    )
    persisted = resumed["state"]
    assert persisted.get("gaps_normalized", {}).get("version") == 2
    assert all(gap["kind"] in review_gaps.GAP_KINDS for gap in persisted["draft"]["gaps"])
    assert persisted["messages"][0]["content"] == "用户澄清：OSS 迁移下周上线"
    assert persisted["draft"]["statements"] == ["用户澄清：OSS 迁移下周上线"]
    assert persisted["draft"]["strengthen"] == ["继续推进 OSS 迁移"]
    assert persisted.get("gap_cleanup")
    # Idempotent second resume.
    again = await review_chat.start_or_resume(
        database, period["id"], gateway=None, config=None, actor=admin
    )
    assert again["state"]["draft"]["gaps"] == persisted["draft"]["gaps"]
