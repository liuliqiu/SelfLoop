"""Issue #44: pure review quality validators (shared by prod + eval)."""

from __future__ import annotations

from task_center.services import review_quality


def test_meta_phrase_detection_and_first_person() -> None:
    dirty = "你补充的判定标准（原话）：把计划做扎实。"
    found = review_quality.detect_meta_phrases(dirty)
    assert "你补充的" in found
    assert "原话" in found
    assert "用户明确说法" in review_quality.detect_meta_phrases("用户明确说法：我做了接口。")
    clean = "我这周聚焦复盘 AI 的编辑范围保护。"
    assert review_quality.detect_meta_phrases(clean) == []
    assert review_quality.has_first_person(clean) is True
    assert review_quality.has_first_person("本周完成接口联调。") is False
    check = review_quality.check_first_person("本周完成接口联调。", require=True)
    assert check["ok"] is True
    assert check["has_first_person"] is False
    assert check["warnings"]


def test_edit_instruction_leak_detection() -> None:
    message = "只改目标回顾和下周期重点两段，更简洁清晰、用我的视角、其他不变"
    assert review_quality.detect_edit_instruction_leaks(
        "用户要求只改目标回顾和下周期重点两段，更简洁清晰、用我的视角、其他不变。", (message,)
    )
    assert review_quality.detect_edit_instruction_leaks("请帮我重写一下这段。", ())
    assert review_quality.detect_edit_instruction_leaks("我下周跑通测评基线。", (message,)) == []


def test_source_leak_and_sources_validation() -> None:
    text = "参考 card_abcdef123456 和 https://example.com/a 以及 [链接](https://x.test)。"
    leaks = review_quality.detect_source_leaks(text)
    assert "card_abcdef123456" in leaks
    assert any("example.com" in leak for leak in leaks)
    assert review_quality.detect_source_leaks("我完成了接口联调，参考相关材料。") == []
    assert review_quality.validate_sources(["card_1", "cap_2"]) == []
    assert review_quality.validate_sources(["card_1", "cap_2"], allowed_ids={"card_1"})
    problems = review_quality.validate_sources(["https://example.com", "bad_id", "", 3])
    assert len(problems) == 4
    assert review_quality.validate_sources("card_1")


def test_duplicate_line_and_bullet_detection() -> None:
    text = "- 我下周继续打磨\n- 我下周继续打磨\n我继续推进\n我继续推进\n"
    assert review_quality.detect_duplicate_bullets(text)
    assert review_quality.detect_duplicate_lines(text)
    assert review_quality.detect_duplicate_bullets("- 我下周继续打磨\n- 补测试") == []


def test_next_focus_granularity_rules() -> None:
    assert review_quality.check_next_focus_granularity("我下周聚焦复盘质量。") == []
    too_many = "\n".join(f"- 目标 {index}" for index in range(1, 5))
    assert any(
        "超过 3 条" in item for item in review_quality.check_next_focus_granularity(too_many)
    )
    dup = "- 打磨体验\n- 打磨体验"
    assert any("重复" in item for item in review_quality.check_next_focus_granularity(dup))
    checklist = "- 逐台硬盘检查\n- 逐项核对目录规则"
    assert any(
        "执行清单" in item for item in review_quality.check_next_focus_granularity(checklist)
    )
    clean = "我下周写周报并整理复盘材料。"
    assert review_quality.check_next_focus_granularity(
        clean, next_steps=["写周报"], strengthen=["整理复盘材料"]
    )
    strict = review_quality.check_next_focus_granularity(
        "- 写周报",
        next_steps=["写周报"],
        strengthen=[],
        strict_cross_field=True,
    )
    assert any("next_steps" in item for item in strict)


def test_gap_constraints_validation() -> None:
    good = [
        {
            "kind": "intent",
            "question": "本周期最想推进什么？",
            "priority": 2,
            "sources": [],
            "resolution": "",
        }
    ]
    assert review_quality.check_gap_constraints(good) == []
    too_many = [{"kind": "intent", "question": "本周目标是什么？", "priority": 2} for _ in range(6)]
    assert any("数量" in item for item in review_quality.check_gap_constraints(too_many))
    invalid = [
        {"kind": "bad", "question": "x" * 50, "priority": 2},
        {"kind": "decision", "question": "生活事项逐条核对：每天运动完成了吗？", "priority": 2},
    ]
    violations = review_quality.check_gap_constraints(invalid)
    assert any("kind 非法" in item for item in violations)
    assert any("过长" in item for item in violations)
    assert any("噪声" in item for item in violations)


def test_statement_cleanup_and_meta_line_stripping() -> None:
    kept, removed = review_quality.clean_statement_list(
        [
            "我做了接口联调",
            "你重写一下",
            "只改目标回顾和下周期重点两段，其他不变",
            "用户明确说法：我做了接口联调",
            "我做了接口联调",
            "用户说：下周继续",
        ]
    )
    assert kept == ["我做了接口联调"]
    assert "你重写一下" in removed
    assert "用户明确说法：我做了接口联调" in removed
    content = "我原来的反思。\n- 用户明确说法：你重写一下\n"
    cleaned, lines = review_quality.strip_meta_lines(content)
    assert cleaned == "我原来的反思。"
    assert lines == ["- 用户明确说法：你重写一下"]
    assert review_quality.strip_meta_lines("我原来的反思。") == ("我原来的反思。", [])


def test_draft_quality_validation_aggregate() -> None:
    draft = {
        "sections": [
            {"title": "目标回顾", "content": "我这周聚焦范围保护。", "sources": ["card_1"]},
            {"title": "进展与成果", "content": "我完成了接口联调。", "sources": []},
            {
                "title": "下周期重点",
                "content": "- 我下周跑通测评。\n- 我下周跑通测评。",
                "sources": [],
            },
            {"title": "其他", "content": "", "sources": []},
        ],
        "next_steps": ["我下周跑通测评"],
        "strengthen": [],
        "gaps": [],
    }
    report = review_quality.validate_draft_quality(draft, require_first_person=True)
    assert report.passed is False
    codes = {issue.code for issue in report.issues}
    assert "duplicate_line" in codes or "duplicate_bullet" in codes
    assert "next_focus_granularity" in codes
    clean = review_quality.validate_draft_quality(
        {
            "sections": [
                {"title": "目标回顾", "content": "我这周聚焦范围保护。", "sources": ["card_1"]},
                {
                    "title": "下周期重点",
                    "content": "我下周先跑通测评基线，再整理复盘体验。",
                    "sources": [],
                },
            ],
            "next_steps": ["写周报"],
            "strengthen": [],
            "gaps": [],
        },
        reply="已更新目标回顾。",
        require_first_person=True,
    )
    assert clean.passed is True
    assert clean.metrics["has_first_person"] is True
