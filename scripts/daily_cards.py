"""Generate daily weekly-planner card drafts from git history and dev logs.

This is a standalone, read-only helper tool.  It uses only the Python standard
library: no database, no network, no application runtime imports and no
``.env``/token reads.  Git is invoked with an argv list and a timeout; output is
written only to the explicitly selected ``--out-dir``.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_TIMEZONE = "Asia/Shanghai"
DEFAULT_MAX_BULLETS = 5
DEFAULT_MAX_CHARS = 1200
DEFAULT_TAG = "work"
GIT_TIMEOUT_SECONDS = 30.0
TRUNCATION_HINT = "（详见开发日志/git）"
WEEKDAY_NAMES = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
EMPTY_DAY_CONTENT = "- 无提交记录"

LOG_DESCRIPTION_LIMIT = 160
COMMIT_SUBJECT_LIMIT = 120
GENERIC_SHA_RE = re.compile(r"(?<![0-9a-fA-F])([0-9a-fA-F]{7,40})(?![0-9a-fA-F])")
BACKTICK_SHA_RE = re.compile(r"`([0-9a-fA-F]{7,40})`")
ISSUE_RE = re.compile(r"#\d+")
COMMIT_PREFIX_RE = re.compile(r"^[A-Za-z]+(?:\([^)]*\))?!?:\s*")
VIA_SUFFIX_RE = re.compile(r"\s*\(via [^)]*\)", re.IGNORECASE)
SAVE_SUFFIX_RE = re.compile(r";\s*save\s+\S+\s+data\s*$", re.IGNORECASE)
ISSUE_SUFFIX_RE = re.compile(r"\s*\((?:issues?\s+)?#\d+(?:\s*[,/]\s*#\d+)*\)\s*$", re.IGNORECASE)
TABLE_SEPARATOR_RE = re.compile(r"^:?-{3,}:?$")
MONTH_DAY_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})$")
WEEK_RE = re.compile(r"^(\d{4})-W(\d{2})$")
PRETTY_FORMAT = "%H%x1f%ad%x1f%ae%x1f%an%x1f%s%x1f%b%x1e"
GIT_LOG_WINDOW_BUFFER_DAYS = 2


class DailyCardsError(ValueError):
    """Raised when inputs or output paths are invalid."""


@dataclass(frozen=True, slots=True)
class RepoSpec:
    name: str
    path: Path


@dataclass(frozen=True, slots=True)
class Commit:
    sha: str
    local_date: date
    local_dt: datetime
    email: str
    author: str
    subject: str


@dataclass(frozen=True, slots=True)
class LogIssue:
    issues: tuple[str, ...]
    description: str
    shas: tuple[str, ...]
    result: str


@dataclass(frozen=True, slots=True)
class DevLog:
    day: date
    path: Path
    issues: tuple[LogIssue, ...]
    overview: tuple[str, ...]
    shas: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class DayDraft:
    date: str
    weekday: str
    title: str
    tag: str
    content: str
    sources: dict[str, list[str]]
    warnings: list[str]

    def to_dict(self) -> dict[str, object]:
        return {
            "date": self.date,
            "weekday": self.weekday,
            "title": self.title,
            "tag": self.tag,
            "content": self.content,
            "sources": {name: list(shas) for name, shas in self.sources.items()},
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True, slots=True)
class Draft:
    week: str
    timezone: str
    repos: list[str]
    days: list[DayDraft]

    def to_dict(self) -> dict[str, object]:
        return {
            "week": self.week,
            "timezone": self.timezone,
            "repos": list(self.repos),
            "days": [day.to_dict() for day in self.days],
        }


class Runner(Protocol):
    def __call__(
        self, argv: Sequence[str], *, timeout: float
    ) -> subprocess.CompletedProcess[str]: ...


@dataclass(slots=True)
class _RepoState:
    spec: RepoSpec
    exists: bool
    commits: list[Commit] = field(default_factory=list)
    commits_by_sha: dict[str, Commit] = field(default_factory=dict)
    logs: dict[date, DevLog] = field(default_factory=dict)
    assigned: dict[str, date] = field(default_factory=dict)
    referenced: set[str] = field(default_factory=set)
    git_warning: str | None = None


def _default_runner(argv: Sequence[str], *, timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(argv),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
        shell=False,
    )


def load_timezone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise DailyCardsError(f"无效时区：{name}") from exc


def week_label(value: date) -> str:
    year, week, _ = value.isocalendar()
    return f"{year}-W{week:02d}"


def parse_iso_date(value: str) -> date:
    if not MONTH_DAY_RE.match(value):
        raise DailyCardsError(f"日期格式应为 YYYY-MM-DD：{value}")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise DailyCardsError(f"无效日期：{value}") from exc


def parse_week_label(value: str) -> date:
    match = WEEK_RE.match(value)
    if match is None:
        raise DailyCardsError(f"周格式应为 YYYY-Www：{value}")
    year = int(match.group(1))
    week = int(match.group(2))
    try:
        return date.fromisocalendar(year, week, 1)
    except ValueError as exc:
        raise DailyCardsError(f"无效 ISO 周：{value}") from exc


def resolve_date_selection(
    *,
    week: str | None,
    day: str | None,
    date_from: str | None,
    date_to: str | None,
    tz: ZoneInfo,
    today: date | None = None,
) -> tuple[list[date], str]:
    """Resolve CLI date selectors into sorted days and a week/range label."""
    selectors = [week is not None, day is not None, date_from is not None or date_to is not None]
    if sum(selectors) > 1:
        raise DailyCardsError("--week、--date、--from/--to 只能选择一个")
    if (date_from is None) != (date_to is None):
        raise DailyCardsError("--from 与 --to 必须同时提供")

    current = today or datetime.now(tz).date()
    if day is not None:
        selected = parse_iso_date(day)
        return [selected], week_label(selected)
    if date_from is not None and date_to is not None:
        start = parse_iso_date(date_from)
        end = parse_iso_date(date_to)
        if end < start:
            raise DailyCardsError("--to 不能早于 --from")
        days = [start + timedelta(days=offset) for offset in range((end - start).days + 1)]
        labels = {week_label(item) for item in days}
        if len(labels) == 1:
            return days, next(iter(labels))
        return days, f"{start.isoformat()}~{end.isoformat()}"

    week_value = week or "this"
    if week_value == "this":
        start = current - timedelta(days=current.weekday())
    elif week_value == "last":
        current_monday = current - timedelta(days=current.weekday())
        start = current_monday - timedelta(days=7)
    else:
        start = parse_week_label(week_value)
    days = [start + timedelta(days=offset) for offset in range(7)]
    return days, week_label(start)


def parse_repo_arg(value: str) -> RepoSpec:
    if "=" not in value:
        raise DailyCardsError(f"--repo 需要 NAME=PATH 格式：{value}")
    name, raw_path = value.split("=", 1)
    name = name.strip()
    raw_path = raw_path.strip()
    if not name or not raw_path:
        raise DailyCardsError(f"--repo 需要 NAME=PATH 格式：{value}")
    return RepoSpec(name=name, path=Path(raw_path).expanduser())


def discover_repos(cwd: Path | None = None) -> list[RepoSpec]:
    """Discover the current git repository root plus sibling ``../LikeWater``."""
    base = (cwd or Path.cwd()).resolve()
    root = base
    try:
        result = _default_runner(
            ["git", "-C", str(base), "rev-parse", "--show-toplevel"],
            timeout=GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
        result = None
    if result is not None and result.returncode == 0 and result.stdout.strip():
        candidate = Path(result.stdout.strip()).resolve()
        if candidate.is_dir():
            root = candidate
    repos = [RepoSpec(name=root.name, path=root)]
    sibling = root.parent / "LikeWater"
    if sibling.is_dir() and sibling.resolve() != root:
        repos.append(RepoSpec(name="LikeWater", path=sibling))
    return repos


def _parse_repos(raw_values: Sequence[str]) -> list[RepoSpec]:
    repos = [parse_repo_arg(item) for item in raw_values]
    seen: set[str] = set()
    for repo in repos:
        if repo.name in seen:
            raise DailyCardsError(f"仓库名称重复：{repo.name}")
        seen.add(repo.name)
    return repos


def _clean_inline(text: str) -> str:
    cleaned = text.replace("**", "").replace("__", "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    if limit <= 1:
        return text[:limit]
    return text[: limit - 1].rstrip(" ，。；、,;") + "…"


def _extract_log_shas(text: str) -> tuple[str, ...]:
    found: list[str] = []
    seen: set[str] = set()

    def add(token: str, *, require_digit: bool) -> None:
        lowered = token.lower()
        if require_digit and not any(ch.isdigit() for ch in lowered):
            return
        if lowered not in seen:
            seen.add(lowered)
            found.append(lowered)

    for match in BACKTICK_SHA_RE.finditer(text):
        add(match.group(1), require_digit=False)
    for match in GENERIC_SHA_RE.finditer(text):
        add(match.group(1), require_digit=True)
    return tuple(found)


def _extract_table_shas(text: str) -> tuple[str, ...]:
    found: list[str] = []
    seen: set[str] = set()
    for match in BACKTICK_SHA_RE.finditer(text):
        token = match.group(1).lower()
        if token not in seen:
            seen.add(token)
            found.append(token)
    for match in GENERIC_SHA_RE.finditer(text):
        token = match.group(1).lower()
        if token not in seen:
            seen.add(token)
            found.append(token)
    return tuple(found)


def _is_separator_row(line: str) -> bool:
    cells = _split_table_row(line)
    return bool(cells) and all(TABLE_SEPARATOR_RE.match(cell) for cell in cells)


def _split_table_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def _parse_tables(text: str) -> list[tuple[list[str], list[list[str]]]]:
    lines = text.splitlines()
    tables: list[tuple[list[str], list[list[str]]]] = []
    index = 0
    while index < len(lines) - 1:
        if "|" in lines[index] and _is_separator_row(lines[index + 1]):
            headers = _split_table_row(lines[index])
            rows: list[list[str]] = []
            row_index = index + 2
            while row_index < len(lines) and "|" in lines[row_index] and lines[row_index].strip():
                cells = _split_table_row(lines[row_index])
                if len(cells) < len(headers):
                    cells = cells + [""] * (len(headers) - len(cells))
                rows.append(cells)
                row_index += 1
            tables.append((headers, rows))
            index = row_index
        else:
            index += 1
    return tables


def _parse_overview(text: str) -> tuple[str, ...]:
    entries: list[str] = []
    in_overview = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            heading = stripped.lstrip("#").strip()
            in_overview = ("概述" in heading) or ("要点" in heading)
            continue
        if not in_overview:
            continue
        match = re.match(r"^[-*]\s+(.+)", stripped)
        if match is None:
            continue
        item = _clean_inline(match.group(1))
        lowered = item.lower()
        if not item:
            continue
        if any(
            keyword in lowered
            for keyword in ("花费", "费用", "预算", "tokens", "costusd", "合计", "$")
        ):
            continue
        entries.append(item)
    return tuple(entries)


def parse_devlog(text: str, *, day: date, path: Path) -> DevLog:
    issues: list[LogIssue] = []
    for headers, rows in _parse_tables(text):
        lowered = [cell.lower() for cell in headers]
        issue_idx = next((i for i, cell in enumerate(lowered) if "issue" in cell), None)
        task_idx = next(
            (i for i, cell in enumerate(lowered) if "任务" in cell or "task" in cell), None
        )
        commit_idx = next(
            (i for i, cell in enumerate(lowered) if "提交" in cell or "commit" in cell), None
        )
        if issue_idx is None or task_idx is None or commit_idx is None:
            continue
        result_idx = next(
            (i for i, cell in enumerate(lowered) if "结果" in cell or "返工" in cell), None
        )
        for row in rows:
            issue_cell = row[issue_idx] if issue_idx < len(row) else ""
            issue_refs = tuple(ISSUE_RE.findall(issue_cell))
            if not issue_refs:
                continue
            description = _clean_inline(row[task_idx] if task_idx < len(row) else "")
            if not description:
                continue
            commit_cell = row[commit_idx] if commit_idx < len(row) else ""
            result_cell = ""
            if result_idx is not None and result_idx < len(row):
                result_cell = _clean_inline(row[result_idx])
            issues.append(
                LogIssue(
                    issues=issue_refs,
                    description=description,
                    shas=_extract_table_shas(commit_cell),
                    result=result_cell,
                )
            )
    return DevLog(
        day=day,
        path=path,
        issues=tuple(issues),
        overview=_parse_overview(text),
        shas=_extract_log_shas(text),
    )


def _load_devlog(path: Path, day: date) -> DevLog | None:
    if not path.is_file():
        return None
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return parse_devlog(text, day=day, path=path)


def _parse_commits(
    stdout: str,
    *,
    tz: ZoneInfo,
) -> list[Commit]:
    commits: list[Commit] = []
    for record in stdout.split("\x1e"):
        record = record.strip("\r\n")
        if not record.strip():
            continue
        parts = record.split("\x1f", 5)
        if len(parts) != 6:
            continue
        sha, iso_date, email, author, subject, _body = parts
        sha = sha.strip().lower()
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            continue
        try:
            parsed = datetime.fromisoformat(iso_date.strip())
        except ValueError:
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=tz)
        local_dt = parsed.astimezone(tz)
        commits.append(
            Commit(
                sha=sha,
                local_date=local_dt.date(),
                local_dt=local_dt,
                email=email.strip().lower(),
                author=author.strip(),
                subject=subject.strip(),
            )
        )
    commits.sort(key=lambda item: (item.local_dt, item.sha))
    return commits


def _query_repo_commits(
    repo: RepoSpec,
    *,
    start: date,
    end: date,
    tz: ZoneInfo,
    runner: Runner,
) -> tuple[list[Commit], str | None]:
    since_day = start - timedelta(days=GIT_LOG_WINDOW_BUFFER_DAYS)
    until_day = end + timedelta(days=GIT_LOG_WINDOW_BUFFER_DAYS + 1)
    since = datetime.combine(since_day, time.min, tzinfo=tz).astimezone(UTC)
    until = datetime.combine(until_day, time.min, tzinfo=tz).astimezone(UTC)
    argv = [
        "git",
        "-C",
        str(repo.path),
        "log",
        "--no-merges",
        f"--since={since.strftime('%Y-%m-%dT%H:%M:%SZ')}",
        f"--until={until.strftime('%Y-%m-%dT%H:%M:%SZ')}",
        "--date=iso-strict",
        f"--pretty=format:{PRETTY_FORMAT}",
    ]
    try:
        result = runner(argv, timeout=GIT_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        return [], f"git_timeout: {repo.name} git log 超时"
    except OSError as exc:
        return [], f"git_error: {repo.name} 无法执行 git（{exc}）"
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        message = detail[-1] if detail else f"exit {result.returncode}"
        return [], f"git_error: {repo.name} {message[:160]}"
    return _parse_commits(result.stdout, tz=tz), None


def _clean_subject(subject: str) -> str:
    text = _clean_inline(subject)
    text = COMMIT_PREFIX_RE.sub("", text, count=1)
    text = VIA_SUFFIX_RE.sub("", text)
    text = SAVE_SUFFIX_RE.sub("", text)
    text = ISSUE_SUFFIX_RE.sub("", text)
    text = _clean_inline(text)
    return text or _clean_inline(subject) or "（无标题）"


def _subject_refs(subject: str) -> tuple[str, ...]:
    return tuple(dict.fromkeys(ISSUE_RE.findall(subject)))


def _condense_result(result: str) -> str:
    if not result:
        return ""
    lowered = result.lower()
    if not any(word in lowered for word in ("返工", "首次", "未完成", "阻塞", "失败", "耗尽")):
        return ""
    cleaned = re.sub(r"\$[\d.]+", "", result).strip()
    return _truncate(cleaned, 80)


def _format_log_bullet(entry: LogIssue, *, with_refs: bool) -> str:
    description = _truncate(entry.description, LOG_DESCRIPTION_LIMIT)
    result_note = _condense_result(entry.result)
    if result_note:
        description = f"{description}（{result_note}）"
    if with_refs:
        refs: list[str] = []
        refs.extend(entry.issues)
        refs.extend(sha[:7] for sha in entry.shas)
        if refs:
            description = f"{description}（{'，'.join(refs)}）"
    return description


def _format_commit_bullet(commit: Commit, *, with_refs: bool) -> str:
    subject = _truncate(_clean_subject(commit.subject), COMMIT_SUBJECT_LIMIT)
    if with_refs:
        refs = [commit.sha[:7], *_subject_refs(commit.subject)]
        subject = f"{subject}（{'，'.join(refs)}）"
    return subject


def _resolve_token(token: str, commits_by_sha: dict[str, Commit]) -> str:
    for sha, commit in commits_by_sha.items():
        if sha.startswith(token) or commit.sha.startswith(token):
            return commit.sha
    return token


def _render_sections(sections: Sequence[tuple[str, list[str]]], *, hint: bool) -> str:
    blocks: list[str] = []
    for name, bullets in sections:
        if not bullets:
            continue
        lines = [f"### {name}", *(f"- {bullet}" for bullet in bullets)]
        blocks.append("\n".join(lines))
    text = "\n\n".join(blocks)
    if hint:
        text = f"{text}\n\n{TRUNCATION_HINT}" if text else TRUNCATION_HINT
    return text


def _shorten_bullet(text: str) -> str:
    if len(text) <= 1:
        return text
    keep = max(1, len(text) // 2)
    if keep >= len(text):
        keep = len(text) - 1
    base = text[:keep].rstrip(" ，。；、,;")
    if not base:
        base = text[:keep]
    candidate = f"{base}…"
    if len(candidate) >= len(text):
        candidate = text[: len(text) - 1]
    return candidate


def fit_content(sections: Sequence[tuple[str, list[str]]], *, max_chars: int) -> str:
    """Fit grouped project bullets into ``max_chars`` without dropping projects."""
    if max_chars <= 0:
        return ""
    working: list[tuple[str, list[str]]] = [
        (name, list(bullets)) for name, bullets in sections if bullets
    ]
    if not working:
        return EMPTY_DAY_CONTENT if len(EMPTY_DAY_CONTENT) <= max_chars else ""
    plain = _render_sections(working, hint=False)
    if len(plain) <= max_chars:
        return plain
    hint_size = len(TRUNCATION_HINT) + 2
    if max_chars <= hint_size:
        return TRUNCATION_HINT[:max_chars]
    target = max_chars - hint_size

    while len(_render_sections(working, hint=False)) > target:
        multi = [(i, bullets) for i, (_, bullets) in enumerate(working) if len(bullets) > 1]
        if multi:
            # Drop from the currently largest multi-bullet project, keeping order.
            index, _ = max(
                multi,
                key=lambda item: (
                    len(_render_sections([working[item[0]]], hint=False)),
                    -item[0],
                ),
            )
            working[index][1].pop()
            continue
        longest: tuple[int, int, int] | None = None
        for section_index, (_, bullets) in enumerate(working):
            if not bullets:
                continue
            bullet_len = len(bullets[0])
            if bullet_len > 1:
                candidate = (bullet_len, -section_index, section_index)
                if longest is None or candidate > longest:
                    longest = candidate
        if longest is None:
            break
        _, _, section_index = longest
        working[section_index][1][0] = _shorten_bullet(working[section_index][1][0])

    rendered = _render_sections(working, hint=False)
    if len(rendered) > target:
        rendered = rendered[:target].rstrip()
    return f"{rendered}\n\n{TRUNCATION_HINT}" if rendered else TRUNCATION_HINT


def _weekday_name(day: date) -> str:
    return WEEKDAY_NAMES[day.isoweekday() - 1]


def _day_title(day: date, repo_names: Sequence[str]) -> str:
    joined = " / ".join(repo_names) if repo_names else "项目"
    return f"{day.month}月{day.day}日（{_weekday_name(day)}）{joined} 开发记录"


def _prepare_repo_states(
    repos: Sequence[RepoSpec],
    *,
    dates: Sequence[date],
    tz: ZoneInfo,
    author_email: str | None,
    runner: Runner,
) -> list[_RepoState]:
    start = dates[0]
    end = dates[-1]
    log_dates = set(dates)
    log_dates.add(start - timedelta(days=1))
    log_dates.add(end + timedelta(days=1))
    ordered_log_dates = sorted(log_dates)
    email_filter = author_email.strip().lower() if author_email else None

    states: list[_RepoState] = []
    for spec in repos:
        exists = spec.path.is_dir()
        state = _RepoState(spec=spec, exists=exists)
        if not exists:
            states.append(state)
            continue

        commits, warning = _query_repo_commits(spec, start=start, end=end, tz=tz, runner=runner)
        state.git_warning = warning
        if email_filter is not None:
            commits = [commit for commit in commits if commit.email == email_filter]
        state.commits = commits
        state.commits_by_sha = {commit.sha: commit for commit in commits}

        for log_day in ordered_log_dates:
            log_path = spec.path / "docs" / "selfdev" / f"{log_day.isoformat()}.md"
            loaded = _load_devlog(log_path, log_day)
            if loaded is not None:
                state.logs[log_day] = loaded

        for commit in commits:
            matching_dates = sorted(
                log_day
                for log_day, log in state.logs.items()
                if any(commit.sha.startswith(token) for token in log.shas)
            )
            if matching_dates:
                state.referenced.add(commit.sha)
                state.assigned[commit.sha] = matching_dates[0]
            else:
                state.assigned[commit.sha] = commit.local_date
        states.append(state)
    return states


def _repo_day_sources(
    state: _RepoState,
    *,
    day: date,
    log: DevLog | None,
) -> list[str]:
    shas: set[str] = set()
    for commit in state.commits:
        if state.assigned.get(commit.sha) == day:
            shas.add(commit.sha)
    if log is not None:
        for entry in log.issues:
            for token in entry.shas:
                shas.add(_resolve_token(token, state.commits_by_sha))
    return sorted(shas)


def _repo_day_bullets(
    state: _RepoState,
    *,
    day: date,
    log: DevLog | None,
    max_bullets: int,
    with_refs: bool,
) -> list[str]:
    bullets: list[str] = []
    seen: set[str] = set()

    def add(bullet: str) -> None:
        if bullet and bullet not in seen:
            seen.add(bullet)
            bullets.append(bullet)

    if log is not None:
        for entry in log.issues:
            add(_format_log_bullet(entry, with_refs=with_refs))
        if len(bullets) < max_bullets:
            for item in log.overview:
                add(_truncate(item, LOG_DESCRIPTION_LIMIT))

    for commit in sorted(state.commits, key=lambda item: (item.local_dt, item.sha)):
        if state.assigned.get(commit.sha) != day:
            continue
        if commit.sha in state.referenced:
            continue
        add(_format_commit_bullet(commit, with_refs=with_refs))

    return bullets[:max_bullets]


def generate_draft(
    *,
    repos: Sequence[RepoSpec],
    dates: Sequence[date],
    timezone_name: str = DEFAULT_TIMEZONE,
    week: str | None = None,
    tag: str = DEFAULT_TAG,
    author_email: str | None = None,
    max_bullets: int = DEFAULT_MAX_BULLETS,
    max_chars: int = DEFAULT_MAX_CHARS,
    with_refs: bool = False,
    runner: Runner | None = None,
) -> Draft:
    if not repos:
        raise DailyCardsError("至少需要一个仓库")
    if not dates:
        raise DailyCardsError("至少需要一个日期")
    if max_bullets < 1:
        raise DailyCardsError("--max-bullets 必须大于 0")
    if max_chars < 1:
        raise DailyCardsError("--max-chars 必须大于 0")
    tz = load_timezone(timezone_name)
    ordered_dates = sorted(set(dates))
    week_text = week or week_label(ordered_dates[0])
    actual_runner = runner or _default_runner
    states = _prepare_repo_states(
        repos,
        dates=ordered_dates,
        tz=tz,
        author_email=author_email,
        runner=actual_runner,
    )
    repo_names = [spec.name for spec in repos]
    days: list[DayDraft] = []

    for day in ordered_dates:
        sources: dict[str, list[str]] = {spec.name: [] for spec in repos}
        warnings: list[str] = []
        sections: list[tuple[str, list[str]]] = []

        for state in states:
            name = state.spec.name
            if not state.exists:
                warnings.append(f"missing_repo: 缺少仓库 {name}（{state.spec.path}）")
                continue
            if state.git_warning:
                warnings.append(state.git_warning)
            log = state.logs.get(day)
            if log is None:
                warnings.append(
                    f"missing_devlog: 无开发日志 {name} docs/selfdev/{day.isoformat()}.md"
                )
            sources[name] = _repo_day_sources(state, day=day, log=log)
            bullets = _repo_day_bullets(
                state,
                day=day,
                log=log,
                max_bullets=max_bullets,
                with_refs=with_refs,
            )
            if bullets:
                sections.append((name, bullets))
            else:
                warnings.append(f"no_commits: {name} 当日无提交记录")

            for commit in state.commits:
                if (
                    state.assigned.get(commit.sha) == day
                    and commit.sha in state.referenced
                    and commit.local_date != day
                ):
                    warnings.append(
                        "cross_midnight: "
                        f"{name} {commit.sha[:7]} 提交日期 {commit.local_date.isoformat()} "
                        f"按开发日志归属 {day.isoformat()}"
                    )

        if sections:
            content = fit_content(sections, max_chars=max_chars)
        else:
            content = EMPTY_DAY_CONTENT if len(EMPTY_DAY_CONTENT) <= max_chars else ""
            warnings.append("no_commits: 当日无提交记录")
        deduped_warnings = list(dict.fromkeys(warnings))
        days.append(
            DayDraft(
                date=day.isoformat(),
                weekday=_weekday_name(day),
                title=_day_title(day, repo_names),
                tag=tag,
                content=content,
                sources=sources,
                warnings=deduped_warnings,
            )
        )

    return Draft(week=week_text, timezone=timezone_name, repos=repo_names, days=days)


def render_markdown(draft: Draft) -> str:
    lines = [f"# 每日周计划卡片草稿 · {draft.week}", ""]
    lines.append(f"- 时区：{draft.timezone}")
    lines.append(f"- 仓库：{', '.join(draft.repos) if draft.repos else '（无）'}")
    lines.append(f"- 天数：{len(draft.days)}")
    lines.append("")
    for day in draft.days:
        day_value = date.fromisoformat(day.date)
        lines.append("---")
        lines.append("")
        lines.append(f"## {day.date}（{day.weekday}）")
        lines.append("")
        lines.append(f"- date: {day.date}")
        lines.append(f"- weekday: {day.weekday}")
        lines.append(f"- week: {week_label(day_value)}")
        lines.append(f"- tag: {day.tag}")
        lines.append(f"- title: {day.title}")
        if day.sources:
            source_parts = [
                f"{name}: {', '.join(shas) if shas else '（无）'}"
                for name, shas in day.sources.items()
            ]
            lines.append(f"- sources: {'；'.join(source_parts)}")
        else:
            lines.append("- sources: （无）")
        if day.warnings:
            lines.append(f"- warnings: {'；'.join(day.warnings)}")
        else:
            lines.append("- warnings: （无）")
        lines.append("")
        lines.append(day.content)
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def validate_out_dir(raw: str) -> Path:
    if not raw or not raw.strip():
        raise DailyCardsError("--out-dir 不能为空")
    normalized = raw.replace("\\", "/")
    parts = [part for part in normalized.split("/") if part]
    if ".." in parts:
        raise DailyCardsError(f"拒绝路径穿越：{raw}")
    path = Path(raw).expanduser()
    if ".." in path.parts:
        raise DailyCardsError(f"拒绝路径穿越：{raw}")
    if path.exists() and not path.is_dir():
        raise DailyCardsError(f"--out-dir 不是目录：{raw}")
    return path


def write_outputs(out_dir: Path, payload: dict[str, object], markdown: str) -> tuple[Path, Path]:
    directory = validate_out_dir(str(out_dir))
    directory.mkdir(parents=True, exist_ok=True)
    resolved = directory.resolve()
    if not resolved.is_dir():
        raise DailyCardsError(f"--out-dir 不是目录：{out_dir}")
    targets: dict[str, str] = {
        "cards.md": markdown,
        "cards.json": json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
    }
    paths: list[Path] = []
    for filename in targets:
        target = directory / filename
        if target.is_symlink():
            raise DailyCardsError(f"拒绝写入符号链接：{target}")
        if target.resolve().parent != resolved:
            raise DailyCardsError(f"拒绝写入目标目录之外：{target}")
        paths.append(target)
    for target, (_, text) in zip(paths, targets.items(), strict=True):
        target.write_text(text, encoding="utf-8", newline="\n")
    return paths[0], paths[1]


def _default_out_dir(week: str) -> str:
    slug = re.sub(r"[^0-9A-Za-z._-]", "_", week) or "draft"
    return f"var/daily-cards/{slug}"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="daily_cards.py",
        description=(
            "从本地 git 提交与 docs/selfdev 开发日志生成每日周计划卡片草稿"
            "（Markdown + JSON，只读，不联网、不写库）"
        ),
    )
    parser.add_argument(
        "--repo",
        action="append",
        default=[],
        metavar="NAME=PATH",
        help="仓库（可重复），如 SelfLoop=.；默认发现当前仓库及同级 ../LikeWater",
    )
    parser.add_argument("--week", help="ISO 周：YYYY-Www、last 或 this（默认 this）")
    parser.add_argument("--date", help="单日：YYYY-MM-DD")
    parser.add_argument("--from", dest="date_from", help="起始日期 YYYY-MM-DD（与 --to 同用）")
    parser.add_argument("--to", dest="date_to", help="结束日期 YYYY-MM-DD（包含）")
    parser.add_argument(
        "--timezone",
        default=DEFAULT_TIMEZONE,
        help=f"本地日期换算时区，默认 {DEFAULT_TIMEZONE}",
    )
    parser.add_argument("--author-email", help="只保留指定作者邮箱的提交")
    parser.add_argument(
        "--max-bullets",
        type=int,
        default=DEFAULT_MAX_BULLETS,
        help=f"每个项目每天最多 bullet 数，默认 {DEFAULT_MAX_BULLETS}",
    )
    parser.add_argument(
        "--max-chars",
        type=int,
        default=DEFAULT_MAX_CHARS,
        help=f"单张卡片正文长度上限，默认 {DEFAULT_MAX_CHARS}",
    )
    parser.add_argument(
        "--with-refs", action="store_true", help="在 bullet 后追加短 SHA / issue 引用"
    )
    parser.add_argument("--tag", default=DEFAULT_TAG, help=f"卡片 tag，默认 {DEFAULT_TAG}")
    parser.add_argument(
        "--out-dir",
        help="输出目录，默认 var/daily-cards/<week>/；只在该目录写 cards.md/cards.json",
    )
    parser.add_argument(
        "--json", action="store_true", dest="json_output", help="只向 stdout 输出 JSON"
    )
    parser.add_argument("--no-write", action="store_true", help="只预览，不写 out-dir")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        tz = load_timezone(str(args.timezone))
        dates, selected_week = resolve_date_selection(
            week=args.week,
            day=args.date,
            date_from=args.date_from,
            date_to=args.date_to,
            tz=tz,
        )
        if args.max_bullets < 1:
            raise DailyCardsError("--max-bullets 必须大于 0")
        if args.max_chars < 1:
            raise DailyCardsError("--max-chars 必须大于 0")
        raw_repos: list[str] = list(args.repo or [])
        repos = _parse_repos(raw_repos) if raw_repos else discover_repos()
        out_raw = str(args.out_dir) if args.out_dir is not None else _default_out_dir(selected_week)
        out_dir = validate_out_dir(out_raw)
        draft = generate_draft(
            repos=repos,
            dates=dates,
            timezone_name=str(args.timezone),
            week=selected_week,
            tag=str(args.tag),
            author_email=args.author_email,
            max_bullets=int(args.max_bullets),
            max_chars=int(args.max_chars),
            with_refs=bool(args.with_refs),
        )
        payload = draft.to_dict()
        markdown = render_markdown(draft)
        if not args.no_write:
            write_outputs(out_dir, payload, markdown)
            if not args.json_output:
                print(
                    f"已写入：{out_dir / 'cards.md'}、{out_dir / 'cards.json'}",
                    file=sys.stderr,
                )
    except (DailyCardsError, OSError) as exc:
        print(f"daily_cards: {exc}", file=sys.stderr)
        return 2

    if args.json_output:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(markdown, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
