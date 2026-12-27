from __future__ import annotations

import ast
import json
import os
import socket
import subprocess
import sys
from collections.abc import Sequence
from datetime import date, timedelta
from pathlib import Path

import pytest
from scripts import daily_cards
from scripts.daily_cards import (
    DailyCardsError,
    RepoSpec,
    discover_repos,
    fit_content,
    generate_draft,
    main,
    parse_devlog,
    render_markdown,
    resolve_date_selection,
    validate_out_dir,
    write_outputs,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "daily_cards.py"


def _git(repo: Path, *args: str, env: dict[str, str] | None = None) -> str:
    merged = os.environ.copy()
    if env:
        merged.update(env)
    merged.setdefault("GIT_CONFIG_NOSYSTEM", "1")
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
        env=merged,
    )
    return result.stdout.strip()


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.name", "Tester")
    _git(path, "config", "user.email", "tester@example.com")
    return path


def _commit(
    repo: Path,
    subject: str,
    *,
    when: str,
    email: str = "tester@example.com",
    author: str = "Tester",
    filename: str | None = None,
) -> str:
    name = filename or f"{abs(hash(subject))}-{when}.txt"
    target = repo / name
    target.write_text(subject + "\n", encoding="utf-8")
    _git(repo, "add", name)
    env = {
        "GIT_AUTHOR_DATE": when,
        "GIT_COMMITTER_DATE": when,
        "GIT_AUTHOR_NAME": author,
        "GIT_AUTHOR_EMAIL": email,
        "GIT_COMMITTER_NAME": author,
        "GIT_COMMITTER_EMAIL": email,
    }
    _git(repo, "commit", "-q", "-m", subject, env=env)
    return _git(repo, "rev-parse", "HEAD")


def _write_log(repo: Path, day: str, text: str) -> Path:
    path = repo / "docs" / "selfdev" / f"{day}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _repo(name: str, path: Path) -> RepoSpec:
    return RepoSpec(name=name, path=path)


def _week_dates() -> list[date]:
    return [date(2026, 12, 21) + timedelta(days=i) for i in range(7)]


def test_cross_midnight_and_timezone_attribution(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "A")
    # 2026-12-21 02:33 +08:00 is 2026-12-20 18:33 UTC.
    early = _commit(repo, "feat(core): early morning work", when="2026-12-21T02:33:34+08:00")
    # 2026-12-21 16:30 UTC is 2026-12-22 00:30 Asia/Shanghai.
    late_utc = _commit(repo, "fix(ui): utc evening work", when="2026-12-21T16:30:00+00:00")

    shanghai = generate_draft(
        repos=[_repo("A", repo)],
        dates=_week_dates(),
        timezone_name="Asia/Shanghai",
    )
    by_day_sh = {day.date: day for day in shanghai.days}
    assert early in by_day_sh["2026-12-21"].sources["A"]
    assert late_utc in by_day_sh["2026-12-22"].sources["A"]
    assert any(
        "early morning work" in day.content for day in shanghai.days if day.date == "2026-12-21"
    )
    assert any(
        "utc evening work" in day.content for day in shanghai.days if day.date == "2026-12-22"
    )

    utc = generate_draft(
        repos=[_repo("A", repo)],
        dates=_week_dates(),
        timezone_name="UTC",
    )
    by_day_utc = {day.date: day for day in utc.days}
    # In UTC the early commit belongs to 12-20, outside the requested week.
    assert early not in by_day_utc["2026-12-21"].sources["A"]
    assert late_utc in by_day_utc["2026-12-21"].sources["A"]


def test_devlog_table_sha_overrides_commit_date_and_deduplicates(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "A")
    sha = _commit(repo, "feat(api): implement login", when="2026-12-21T23:50:00+08:00")
    _write_log(
        repo,
        "2026-12-22",
        f"""
# 夜间开发记录

## 完成 issue

| Issue | 任务 | 提交 | 结果 | 费用 |
| --- | --- | --- | --- | ---: |
| #42 | 登录接口与验收测试 | `{sha[:7]}` | success | $1.00 |

- 最终验证：100 tests passed。
""",
    )

    draft = generate_draft(repos=[_repo("A", repo)], dates=_week_dates(), max_chars=2000)
    by_day = {day.date: day for day in draft.days}
    day21 = by_day["2026-12-21"]
    day22 = by_day["2026-12-22"]

    assert sha in day22.sources["A"]
    assert sha not in day21.sources["A"]
    assert "#42" not in day22.content  # refs are optional
    assert "登录接口与验收测试" in day22.content
    # Referenced commit is presented once via the log, not as a separate bullet.
    assert "implement login" not in day22.content
    assert day22.content.count("登录接口与验收测试") == 1
    assert any(w.startswith("cross_midnight:") for w in day22.warnings)
    assert any("no_commits" in w for w in day21.warnings)


def test_unreferenced_commits_supplement_log_and_clean_subject(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "A")
    _commit(repo, "feat(scope): referenced work", when="2026-12-22T10:00:00+08:00")
    _write_log(
        repo,
        "2026-12-22",
        """
## 完成 issue

| Issue | 任务 | 提交 | 结果 |
| --- | --- | --- | --- |
| #1 | 已完成的需求 | `aaaaaaa` | success |
""",
    )
    extra = _commit(
        repo,
        "docs: README sync (via LikeWater run-x); save R1 data",
        when="2026-12-22T11:00:00+08:00",
    )
    draft = generate_draft(repos=[_repo("A", repo)], dates=_week_dates())
    content = next(day.content for day in draft.days if day.date == "2026-12-22")
    assert "已完成的需求" in content
    # `feat(scope):` prefix and trailing run/save noise are removed.
    assert "referenced work" in content
    assert "feat(scope)" not in content
    assert "README sync" in content
    assert "via LikeWater" not in content
    assert "save R1 data" not in content
    # Long SHA never appears in card content.
    assert extra not in content
    assert "aaaaaaa" not in content


def test_with_refs_appends_short_sha_and_issue_refs(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "A")
    sha = _commit(repo, "fix(cli): handle #7 edge case", when="2026-12-22T10:00:00+08:00")
    draft = generate_draft(repos=[_repo("A", repo)], dates=_week_dates(), with_refs=True)
    content = next(day.content for day in draft.days if day.date == "2026-12-22")
    assert sha[:7] in content
    assert "#7" in content
    assert sha not in content


def test_repo_and_author_filters(tmp_path: Path) -> None:
    repo_a = _init_repo(tmp_path / "A")
    repo_b = _init_repo(tmp_path / "B")
    mine = _commit(
        repo_a, "feat(a): my change", when="2026-12-22T10:00:00+08:00", email="me@example.com"
    )
    _commit(
        repo_a, "feat(a): other change", when="2026-12-22T11:00:00+08:00", email="other@example.com"
    )
    other_repo = _commit(repo_b, "feat(b): b change", when="2026-12-22T12:00:00+08:00")

    only_a = generate_draft(
        repos=[_repo("A", repo_a)],
        dates=_week_dates(),
        author_email="me@example.com",
    )
    day = next(day for day in only_a.days if day.date == "2026-12-22")
    assert list(only_a.repos) == ["A"]
    assert list(day.sources) == ["A"]
    assert day.sources["A"] == [mine]
    assert "my change" in day.content
    assert "other change" not in day.content
    assert "b change" not in day.content
    assert other_repo not in day.sources["A"]


def test_max_bullets_and_max_chars_keep_all_projects(tmp_path: Path) -> None:
    repo_a = _init_repo(tmp_path / "SelfLoop")
    repo_b = _init_repo(tmp_path / "LikeWater")
    for index in range(4):
        _commit(
            repo_a,
            f"feat(core): selfloop change number {index} with a fairly long description",
            when=f"2026-12-22T1{index}:00:00+08:00",
        )
        _commit(
            repo_b,
            f"fix(tool): likewater change number {index} with a fairly long description",
            when=f"2026-12-22T1{index}:30:00+08:00",
        )

    bullet_limited = generate_draft(
        repos=[_repo("SelfLoop", repo_a), _repo("LikeWater", repo_b)],
        dates=_week_dates(),
        max_bullets=2,
    )
    day = next(day for day in bullet_limited.days if day.date == "2026-12-22")
    assert day.content.count("- ") == 4
    assert "### SelfLoop" in day.content
    assert "### LikeWater" in day.content

    char_limited = generate_draft(
        repos=[_repo("SelfLoop", repo_a), _repo("LikeWater", repo_b)],
        dates=_week_dates(),
        max_chars=110,
    )
    short_day = next(day for day in char_limited.days if day.date == "2026-12-22")
    assert len(short_day.content) <= 110
    assert "### SelfLoop" in short_day.content
    assert "### LikeWater" in short_day.content
    assert "（详见开发日志/git）" in short_day.content


def test_fit_content_edge_cases() -> None:
    sections = [("A", ["x" * 100]), ("B", ["y" * 100])]
    fitted = fit_content(sections, max_chars=60)
    assert len(fitted) <= 60
    assert "### A" in fitted and "### B" in fitted
    assert fitted.endswith("（详见开发日志/git）")
    empty = fit_content([], max_chars=100)
    assert empty == "- 无提交记录"


def test_empty_day_missing_repo_and_missing_devlog_warnings(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "A")
    _commit(repo, "feat: day work", when="2026-12-22T10:00:00+08:00")
    _write_log(repo, "2026-12-22", "# 记录\n\n- 说明\n")
    missing = tmp_path / "does-not-exist"
    draft = generate_draft(
        repos=[_repo("A", repo), _repo("Ghost", missing)],
        dates=_week_dates(),
    )
    by_day = {day.date: day for day in draft.days}
    assert "### A" in by_day["2026-12-22"].content
    empty_day = by_day["2026-12-24"]
    assert "- 无提交记录" in empty_day.content
    assert any(w.startswith("missing_repo:") for w in empty_day.warnings)
    assert any(w.startswith("missing_devlog:") for w in empty_day.warnings)
    assert any("no_commits" in w for w in empty_day.warnings)
    assert empty_day.sources == {"A": [], "Ghost": []}
    # Missing repo must not silently disappear from title or sources.
    assert "Ghost" in empty_day.title
    assert "Ghost" in empty_day.sources


def test_week_last_this_and_date_selection() -> None:
    tz = daily_cards.load_timezone("Asia/Shanghai")
    today = date(2026, 12, 30)  # Wednesday of 2026-W53
    this_days, this_week = resolve_date_selection(
        week="this", day=None, date_from=None, date_to=None, tz=tz, today=today
    )
    assert this_week == "2026-W53"
    assert this_days[0] == date(2026, 12, 28)
    assert this_days[-1] == date(2027, 1, 3)

    last_days, last_week = resolve_date_selection(
        week="last", day=None, date_from=None, date_to=None, tz=tz, today=today
    )
    assert last_week == "2026-W52"
    assert last_days[0] == date(2026, 12, 21)
    assert last_days[-1] == date(2026, 12, 27)

    explicit_days, explicit_week = resolve_date_selection(
        week="2026-W52", day=None, date_from=None, date_to=None, tz=tz, today=today
    )
    assert explicit_week == "2026-W52"
    assert explicit_days == last_days

    single_days, single_week = resolve_date_selection(
        week=None, day="2026-12-27", date_from=None, date_to=None, tz=tz, today=today
    )
    assert single_days == [date(2026, 12, 27)]
    assert single_week == "2026-W52"

    range_days, range_week = resolve_date_selection(
        week=None, day=None, date_from="2026-12-21", date_to="2026-12-27", tz=tz, today=today
    )
    assert range_days == last_days
    assert range_week == "2026-W52"

    with pytest.raises(DailyCardsError):
        resolve_date_selection(
            week="this", day="2026-12-27", date_from=None, date_to=None, tz=tz, today=today
        )
    with pytest.raises(DailyCardsError):
        resolve_date_selection(
            week=None, day=None, date_from="2026-12-27", date_to="2026-12-21", tz=tz, today=today
        )
    with pytest.raises(DailyCardsError):
        resolve_date_selection(
            week="bad", day=None, date_from=None, date_to=None, tz=tz, today=today
        )


def test_json_schema_and_markdown_render_are_stable(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "A")
    sha = _commit(repo, "feat: one change", when="2026-12-22T10:00:00+08:00")
    draft = generate_draft(
        repos=[_repo("A", repo)],
        dates=[date(2026, 12, 21), date(2026, 12, 22)],
        week="2026-W52",
    )
    payload = draft.to_dict()
    assert list(payload) == ["week", "timezone", "repos", "days"]
    assert payload["week"] == "2026-W52"
    assert payload["timezone"] == "Asia/Shanghai"
    assert payload["repos"] == ["A"]
    raw_days = payload["days"]
    assert isinstance(raw_days, list)
    assert len(raw_days) == 2
    first = raw_days[0]
    assert isinstance(first, dict)
    assert list(first) == ["date", "weekday", "title", "tag", "content", "sources", "warnings"]
    assert first["date"] == "2026-12-21"
    assert first["weekday"] == "周一"
    assert first["tag"] == "work"
    assert first["title"] == "12月21日（周一）A 开发记录"
    second = raw_days[1]
    assert isinstance(second, dict)
    assert second["sources"] == {"A": [sha]}
    assert isinstance(second["warnings"], list)

    again = generate_draft(
        repos=[_repo("A", repo)],
        dates=[date(2026, 12, 21), date(2026, 12, 22)],
        week="2026-W52",
    )
    assert again.to_dict() == payload
    markdown = render_markdown(draft)
    assert markdown == render_markdown(again)
    assert "## 2026-12-21（周一）" in markdown
    assert "- tag: work" in markdown
    assert "### A" in markdown


def test_out_dir_rejects_traversal_and_writes_only_inside(tmp_path: Path) -> None:
    for bad in ("../escape", "a/../../b", "..", "foo\\..\\bar", ""):
        with pytest.raises(DailyCardsError):
            validate_out_dir(bad)
    with pytest.raises(DailyCardsError):
        validate_out_dir("../escape")

    payload: dict[str, object] = {
        "week": "2026-W52",
        "timezone": "Asia/Shanghai",
        "repos": [],
        "days": [],
    }
    out_dir = tmp_path / "nested" / "cards"
    md_path, json_path = write_outputs(out_dir, payload, "# markdown\n")
    assert md_path == out_dir / "cards.md"
    assert json_path == out_dir / "cards.json"
    assert md_path.parent == out_dir and json_path.parent == out_dir
    assert json.loads(json_path.read_text(encoding="utf-8")) == payload

    outside = tmp_path / "outside.md"
    target_dir = tmp_path / "linkdir"
    target_dir.mkdir()
    link = target_dir / "cards.md"
    link.symlink_to(outside)
    with pytest.raises(DailyCardsError):
        write_outputs(target_dir, payload, "x")


def test_cli_json_stdout_and_help(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _init_repo(tmp_path / "A")
    _commit(repo, "feat: cli smoke", when="2026-12-22T10:00:00+08:00")
    out_dir = tmp_path / "out"
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--repo",
            f"A={repo}",
            "--week",
            "2026-W52",
            "--out-dir",
            str(out_dir),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
        cwd=tmp_path,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["week"] == "2026-W52"
    assert len(payload["days"]) == 7
    assert (out_dir / "cards.md").is_file()
    assert (out_dir / "cards.json").is_file()
    assert json.loads((out_dir / "cards.json").read_text(encoding="utf-8")) == payload

    preview = subprocess.run(
        [sys.executable, str(SCRIPT), "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert preview.returncode == 0
    for needle in ("--repo", "--week", "--max-bullets", "--max-chars", "--with-refs"):
        assert needle in preview.stdout

    traversal = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--repo",
            f"A={repo}",
            "--week",
            "2026-W52",
            "--out-dir",
            "../escape",
        ],
        capture_output=True,
        text=True,
        check=False,
        cwd=tmp_path,
    )
    assert traversal.returncode == 2
    assert "路径穿越" in traversal.stderr
    assert not (tmp_path.parent / "escape").exists()

    # In-process main returns nonzero on invalid selectors.
    assert main(["--week", "bad", "--repo", f"A={repo}", "--no-write"]) == 2
    monkeypatch.chdir(tmp_path)
    assert main(["--repo", f"A={repo}", "--week", "2026-W52", "--no-write", "--json"]) == 0


def test_discover_repo_and_sibling(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    main_repo = _init_repo(tmp_path / "SelfLoop")
    sibling = _init_repo(tmp_path / "LikeWater")
    monkeypatch.chdir(main_repo)
    repos = discover_repos()
    names = [repo.name for repo in repos]
    assert "SelfLoop" in names
    assert "LikeWater" in names
    assert sibling in [repo.path for repo in repos]
    assert main_repo.resolve() in [repo.path for repo in repos]


def test_devlog_parser_handles_tables_and_skips_cost_lines(tmp_path: Path) -> None:
    log = parse_devlog(
        """
# 夜间开发记录

## 概述

- 完成登录与权限隔离。
- 累计花费：**$12.34** · 100 轮。
- 最终 120 tests passed。

## 完成 issue

| Issue | 任务 | 提交 | 结果 | 费用 |
| --- | --- | --- | --- | ---: |
| #42 | 登录接口 | `abc1234` | 首次失败，返工 `abc1234b` 通过 | $3.00 |
| 无编号 | 非 issue 行 | `def5678` | success | $0 |

## 其他

- 其它说明
""",
        day=date(2026, 12, 22),
        path=tmp_path / "log.md",
    )
    assert log.issues
    issue = log.issues[0]
    assert issue.issues == ("#42",)
    assert issue.description == "登录接口"
    assert "abc1234" in issue.shas
    assert "返工" in issue.result
    assert log.overview == ("完成登录与权限隔离。", "最终 120 tests passed。")
    assert "abc1234" in log.shas
    assert "def5678" in log.shas


def test_script_is_read_only_stdlib_and_does_not_use_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = SCRIPT.read_text(encoding="utf-8")
    tree = ast.parse(source)
    stdlib = set(sys.stdlib_module_names)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] in stdlib
                assert not alias.name.startswith("task_center")
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert node.module.split(".")[0] in stdlib
            assert not node.module.startswith("task_center")
    for forbidden in (
        "shell=True",
        "load_dotenv",
        "task_center",
        "sqlite3",
        "urllib.request",
        "http.client",
        "aiohttp",
        "requests",
    ):
        assert forbidden not in source

    def fail_socket(*args: object, **kwargs: object) -> None:
        raise AssertionError("network access attempted")

    monkeypatch.setattr(socket, "socket", fail_socket)
    repo = _init_repo(tmp_path / "A")
    _commit(repo, "feat: offline only", when="2026-12-22T10:00:00+08:00")
    draft = generate_draft(repos=[_repo("A", repo)], dates=_week_dates())
    assert any("offline only" in day.content for day in draft.days)


def test_git_runner_is_called_with_argv_and_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path / "A")
    _commit(repo, "feat: argv check", when="2026-12-22T10:00:00+08:00")
    calls: list[tuple[list[str], float]] = []
    real_runner = daily_cards._default_runner

    def recording(argv: Sequence[str], *, timeout: float) -> subprocess.CompletedProcess[str]:
        assert not isinstance(argv, str)
        calls.append((list(argv), timeout))
        return real_runner(argv, timeout=timeout)

    draft = generate_draft(
        repos=[_repo("A", repo)],
        dates=_week_dates(),
        runner=recording,
    )
    assert calls
    for argv, timeout in calls:
        assert isinstance(argv, list)
        assert argv[:2] == ["git", "-C"]
        assert "log" in argv
        assert any(item.startswith("--since=") for item in argv)
        assert any(item.startswith("--until=") for item in argv)
        assert "--date=iso-strict" in argv
        assert "--no-merges" in argv
        assert timeout > 0
    assert any("argv check" in day.content for day in draft.days)


def test_git_timeout_and_git_error_become_warnings(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "A")

    def timeout_runner(argv: Sequence[str], *, timeout: float) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd=list(argv), timeout=timeout)

    draft = generate_draft(
        repos=[_repo("A", repo)],
        dates=[date(2026, 12, 22)],
        runner=timeout_runner,
    )
    day = draft.days[0]
    assert any("git_timeout" in warning for warning in day.warnings)
    assert day.content == "- 无提交记录"

    def failing_runner(argv: Sequence[str], *, timeout: float) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=list(argv), returncode=128, stdout="", stderr="boom"
        )

    failed = generate_draft(
        repos=[_repo("A", repo)],
        dates=[date(2026, 12, 22)],
        runner=failing_runner,
    )
    assert any("git_error" in warning for warning in failed.days[0].warnings)
