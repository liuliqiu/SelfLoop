"""GitHub material source plugin (optional, default disabled).

Contributes the ``github`` review material source: queries configured GitHub
repositories for commits, issues and PRs in the current period, attributes
"my work" using the current space owner's GitHub username / Git commit emails
(saved in 设置 → 账号 → 基本信息), and exposes real issue/PR status metadata
with explicit ``#number`` / alias references so weekly-plan cards auto-link to
matching materials.

Design notes:

* Only GitHub repositories (``owner/repo``); GitHub Projects boards are out of
  scope.
* Token is read from an environment variable named by ``token_env``
  (default ``TASK_CENTER_GITHUB_TOKEN``); it is never stored, displayed, or
  included in notes/errors.
* Every HTTP failure, missing token, missing identity, or empty repo config
  degrades gracefully into material source notes (coverage gaps), never into
  user-question gaps or hard failures.
* Uses stdlib ``urllib`` through ``asyncio.to_thread`` so the event loop is
  never blocked and runtime dependencies stay unchanged.

Trusted in-process code (no sandbox).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from task_center.errors import ValidationError
from task_center.material_sources import (
    STAGE_COLLAB_OUTPUT,
    STAGE_SELF_OUTPUT,
    MaterialItem,
    MaterialQuery,
    MaterialSpec,
)
from task_center.services import access, auth
from task_center.services.date_range import build_date_context, parse_date_arg

LOGGER = logging.getLogger(__name__)

DEFAULT_TOKEN_ENV = "TASK_CENTER_GITHUB_TOKEN"
DEFAULT_API_BASE = "https://api.github.com"
DEFAULT_TIMEOUT = 10.0
PER_PAGE = 100
MAX_PAGES = 10
TAGS = ("dev", "github")
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


@dataclass(frozen=True, slots=True)
class GitHubProject:
    repo: str
    alias: str


@dataclass(frozen=True, slots=True)
class GitHubResponse:
    status: int
    body: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)


class GitHubApiError(RuntimeError):
    """A GitHub API request failed (message never contains the token)."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


Transport = Callable[[str, dict[str, str], float], GitHubResponse]


def _urllib_transport(url: str, headers: dict[str, str], timeout: float) -> GitHubResponse:
    request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read()
            response_headers = {
                str(key).lower(): str(value) for key, value in response.headers.items()
            }
            return GitHubResponse(
                status=int(getattr(response, "status", 200)),
                body=body,
                headers=response_headers,
            )
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read() or b""
        except Exception:  # pragma: no cover - defensive
            body = b""
        response_headers = {}
        if exc.headers is not None:
            response_headers = {str(key).lower(): str(value) for key, value in exc.headers.items()}
        return GitHubResponse(status=int(exc.code), body=body, headers=response_headers)
    except urllib.error.URLError as exc:
        raise GitHubApiError(0, f"GitHub API 连接失败: {exc.reason}") from exc
    except TimeoutError as exc:
        raise GitHubApiError(0, "GitHub API 请求超时") from exc
    except OSError as exc:  # pragma: no cover - network edge cases
        raise GitHubApiError(0, f"GitHub API 请求失败: {exc}") from exc


def parse_projects_config(raw: str) -> tuple[list[GitHubProject], list[str]]:
    """Parse ``projects`` text: one ``owner/repo`` or ``alias = owner/repo`` per line."""

    projects: list[GitHubProject] = []
    errors: list[str] = []
    seen: set[str] = set()
    for raw_line in str(raw or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" in line:
            alias_raw, repo_raw = line.split("=", 1)
            alias = alias_raw.strip()
            repo = repo_raw.strip()
            if not alias:
                errors.append(f"无效仓库配置行（别名为空）: {line}")
                continue
        else:
            alias = ""
            repo = line
        parts = repo.split("/")
        if (
            _REPO_RE.fullmatch(repo) is None
            or len(parts) != 2
            or any(part in (".", "..") for part in parts)
        ):
            errors.append(f"无效仓库配置行: {line}（应为 owner/repo 或 别名 = owner/repo）")
            continue
        key = repo.lower()
        if key in seen:
            continue
        seen.add(key)
        projects.append(GitHubProject(repo=repo, alias=alias or parts[1]))
    return projects, errors


def _parse_dt(value: Any) -> datetime | None:
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _iso(value: datetime | None) -> str:
    if value is None:
        return ""
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _timezone(config: Any) -> ZoneInfo:
    name = getattr(config, "timezone", None) or "Asia/Shanghai"
    try:
        return ZoneInfo(str(name))
    except Exception:  # pragma: no cover - defensive
        return ZoneInfo("UTC")


def _period_window(start: Any, end: Any, tz: ZoneInfo) -> tuple[datetime, datetime]:
    begin = datetime.combine(start, time.min, tzinfo=tz).astimezone(UTC)
    finish = datetime.combine(end + timedelta(days=1), time.min, tzinfo=tz).astimezone(UTC)
    return begin, finish


def _token_env(config: Mapping[str, Any] | None) -> str:
    raw = (config or {}).get("token_env") or DEFAULT_TOKEN_ENV
    return str(raw).strip() or DEFAULT_TOKEN_ENV


def _read_token(config: Mapping[str, Any] | None) -> tuple[str, str]:
    """Return ``(token, env_name)`` from the environment (never persisted)."""

    env_name = _token_env(config)
    return os.environ.get(env_name, "").strip(), env_name


def _timezone_name(config: Any) -> str:
    raw = getattr(config, "timezone", None) or "Asia/Shanghai"
    return str(raw).strip() or "Asia/Shanghai"


async def _load_identity(db: Any, owner_id: str) -> tuple[str, list[str]]:
    profile = await auth.get_user_profile(db, owner_id)
    github_username = str((profile or {}).get("github_username") or "").strip()
    git_emails = [
        str(email).strip().lower()
        for email in ((profile or {}).get("git_emails") or [])
        if str(email or "").strip()
    ]
    return github_username, git_emails


def _in_window(value: datetime | None, begin: datetime, finish: datetime) -> bool:
    return value is not None and begin <= value < finish


def _login(user: Any) -> str:
    if not isinstance(user, dict):
        return ""
    return str(user.get("login") or "").strip()


def _slug(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", value).strip("_").lower()


def _dedupe(values: list[str]) -> list[str]:
    seen: set[str] = set()
    output: list[str] = []
    for value in values:
        key = value.strip()
        if not key or key.lower() in seen:
            continue
        seen.add(key.lower())
        output.append(key)
    return output


def _add_match(
    matched_by: list[str],
    actions: list[dict[str, Any]],
    action: str,
    at: datetime | None,
    **extra: Any,
) -> None:
    if action not in matched_by:
        matched_by.append(action)
    if at is not None:
        actions.append({"action": action, "at": _iso(at), **extra})


def _parse_next_link(headers: Mapping[str, str]) -> str:
    for key, value in headers.items():
        if key.lower() != "link":
            continue
        match = re.search(r'<([^>]+)>\s*;\s*rel="next"', str(value))
        if match is not None:
            return match.group(1)
    return ""


def _excerpt(text: Any, limit: int = 220) -> str:
    cleaned = " ".join(str(text or "").split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1] + "…"


class GitHubClient:
    """Minimal GitHub REST GET client with timeout and Link-header pagination."""

    def __init__(
        self,
        token: str,
        *,
        transport: Transport | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        api_base_url: str = DEFAULT_API_BASE,
    ) -> None:
        self._token = token
        self._transport = transport or _urllib_transport
        self._timeout = timeout
        self._api_base = api_base_url.rstrip("/")

    def _headers(self) -> dict[str, str]:
        return {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {self._token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "SelfLoop-GitHub-Plugin",
        }

    def _build_url(self, path: str, params: Mapping[str, Any] | None = None) -> str:
        if path.startswith("http://") or path.startswith("https://"):
            url = path
        else:
            url = f"{self._api_base}/{path.lstrip('/')}"
        if params:
            clean = {
                str(key): str(value)
                for key, value in params.items()
                if value is not None and str(value) != ""
            }
            if clean:
                separator = "&" if "?" in url else "?"
                url = f"{url}{separator}{urllib.parse.urlencode(clean)}"
        return url

    def _request_json(self, url: str) -> tuple[Any, dict[str, str]]:
        try:
            response = self._transport(url, self._headers(), self._timeout)
        except GitHubApiError:
            raise
        except Exception as exc:
            raise GitHubApiError(0, f"GitHub API 请求失败: {type(exc).__name__}") from exc
        if response.status >= 400:
            if response.status == 401:
                message = "GitHub token 无效或已过期（HTTP 401）"
            elif response.status == 403:
                message = "GitHub 访问被拒绝或触发限流（HTTP 403）"
            elif response.status == 404:
                message = "GitHub 仓库不存在或无权访问（HTTP 404）"
            else:
                message = f"GitHub API 返回 HTTP {response.status}"
            raise GitHubApiError(response.status, message)
        try:
            data: Any = json.loads(response.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise GitHubApiError(response.status, "GitHub API 响应不是合法 JSON") from exc
        return data, dict(response.headers)

    def get_json(self, path: str, params: Mapping[str, Any] | None = None) -> Any:
        data, _headers = self._request_json(self._build_url(path, params))
        return data

    def paginate(
        self,
        path: str,
        params: Mapping[str, Any] | None = None,
        *,
        max_pages: int = MAX_PAGES,
    ) -> list[dict[str, Any]]:
        query = dict(params or {})
        query.setdefault("per_page", PER_PAGE)
        url: str | None = self._build_url(path, query)
        items: list[dict[str, Any]] = []
        pages = 0
        while url and pages < max_pages:
            data, headers = self._request_json(url)
            pages += 1
            if isinstance(data, list):
                chunk = [item for item in data if isinstance(item, dict)]
            elif isinstance(data, dict) and isinstance(data.get("items"), list):
                chunk = [item for item in data["items"] if isinstance(item, dict)]
            else:
                raise GitHubApiError(200, "GitHub API 返回结构异常（预期列表）")
            items.extend(chunk)
            url = _parse_next_link(headers)
        return items


@dataclass
class MatchedIssue:
    project: GitHubProject
    number: int
    title: str
    body: str
    state: str
    state_reason: str
    url: str
    author: str
    assignees: list[str]
    created_at: str
    updated_at: str
    closed_at: str
    closed_by: str
    matched_by: list[str] = field(default_factory=list)
    actions: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class MatchedPR:
    project: GitHubProject
    number: int
    title: str
    state: str
    status: str
    url: str
    author: str
    assignees: list[str]
    created_at: str
    updated_at: str
    merged_at: str
    merged_by: str
    matched_by: list[str] = field(default_factory=list)
    actions: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class ProjectCollection:
    project: GitHubProject
    commits: list[MaterialItem]
    issues: list[MatchedIssue]
    prs: list[MatchedPR]
    summary: dict[str, Any]
    notes: list[str]
    begin_time: str


async def _paginate_async(
    client: GitHubClient, path: str, params: Mapping[str, Any] | None = None
) -> list[dict[str, Any]]:
    return await asyncio.to_thread(client.paginate, path, params)


async def _fetch_issue_events(client: GitHubClient, repo: str, number: int) -> list[dict[str, Any]]:
    try:
        return await _paginate_async(
            client, f"/repos/{repo}/issues/{number}/events", {"per_page": PER_PAGE}
        )
    except GitHubApiError:
        return []


async def _match_issues(
    client: GitHubClient,
    project: GitHubProject,
    raw_issues: list[dict[str, Any]],
    *,
    begin: datetime,
    finish: datetime,
    me: str,
) -> list[MatchedIssue]:
    me_lower = me.lower()
    matched_issues: list[MatchedIssue] = []
    for raw in raw_issues:
        if raw.get("pull_request"):
            continue
        try:
            number = int(raw.get("number"))
        except (TypeError, ValueError):
            continue
        created = _parse_dt(raw.get("created_at"))
        updated = _parse_dt(raw.get("updated_at"))
        closed = _parse_dt(raw.get("closed_at"))
        state = str(raw.get("state") or "open").lower()
        state_reason = str(raw.get("state_reason") or "")
        author = _login(raw.get("user"))
        assignees = _dedupe(
            [
                _login(raw.get("assignee")),
                *[_login(item) for item in (raw.get("assignees") or []) if isinstance(item, dict)],
            ]
        )
        assignee_logins = {item.lower() for item in assignees if item}
        closed_by_login = _login(raw.get("closed_by"))
        title = str(raw.get("title") or "").strip()
        body = str(raw.get("body") or "")
        url = str(raw.get("html_url") or f"https://github.com/{project.repo}/issues/{number}")
        matched_by: list[str] = []
        actions: list[dict[str, Any]] = []

        if _in_window(created, begin, finish) and author.lower() == me_lower:
            _add_match(matched_by, actions, "opened_by_me", created)
        if me_lower in assignee_logins and _in_window(updated, begin, finish):
            _add_match(matched_by, actions, "assigned_to_me", updated)

        if state == "closed" and (closed_by_login == "" or closed_by_login.lower() == me_lower):
            closed_fields_ok = closed_by_login.lower() == me_lower and _in_window(
                closed, begin, finish
            )
            if closed_fields_ok:
                _add_match(matched_by, actions, "closed_by_me", closed)
            else:
                events = await _fetch_issue_events(client, project.repo, number)
                for event in events:
                    if not isinstance(event, dict):
                        continue
                    event_type = str(event.get("event") or "")
                    event_time = _parse_dt(event.get("created_at"))
                    actor_raw = event.get("actor")
                    actor_login = (
                        _login(actor_raw) if isinstance(actor_raw, dict) else str(actor_raw or "")
                    )
                    if (
                        event_type == "closed"
                        and actor_login.lower() == me_lower
                        and _in_window(event_time, begin, finish)
                    ):
                        _add_match(matched_by, actions, "closed_by_me", event_time)
                        break
                    if event_type == "assigned":
                        assignee_login = _login(event.get("assignee"))
                        if assignee_login.lower() == me_lower and _in_window(
                            event_time, begin, finish
                        ):
                            _add_match(matched_by, actions, "assigned_to_me", event_time)
        if not matched_by:
            continue
        matched_issues.append(
            MatchedIssue(
                project=project,
                number=number,
                title=title or f"#{number}",
                body=body,
                state=state,
                state_reason=state_reason,
                url=url,
                author=author,
                assignees=assignees,
                created_at=_iso(created),
                updated_at=_iso(updated),
                closed_at=_iso(closed),
                closed_by=closed_by_login,
                matched_by=matched_by,
                actions=actions,
            )
        )
    return matched_issues


async def _pr_merged_by(
    client: GitHubClient, project: GitHubProject, raw: dict[str, Any], number: int
) -> str:
    merged_by = _login(raw.get("merged_by"))
    if merged_by:
        return merged_by
    if "merged_by" in raw and raw.get("merged_by") is None:
        return ""
    try:
        detail = await asyncio.to_thread(client.get_json, f"/repos/{project.repo}/pulls/{number}")
    except GitHubApiError:
        return ""
    return _login(detail.get("merged_by")) if isinstance(detail, dict) else ""


async def _match_prs(
    client: GitHubClient,
    project: GitHubProject,
    raw_pulls: list[dict[str, Any]],
    *,
    begin: datetime,
    finish: datetime,
    me: str,
) -> list[MatchedPR]:
    me_lower = me.lower()
    matched_prs: list[MatchedPR] = []
    for raw in raw_pulls:
        try:
            number = int(raw.get("number"))
        except (TypeError, ValueError):
            continue
        created = _parse_dt(raw.get("created_at"))
        updated = _parse_dt(raw.get("updated_at"))
        merged_at = _parse_dt(raw.get("merged_at"))
        state = str(raw.get("state") or "open").lower()
        merged_flag = bool(raw.get("merged") or merged_at is not None)
        author = _login(raw.get("user"))
        assignees = _dedupe(
            [
                _login(raw.get("assignee")),
                *[_login(item) for item in (raw.get("assignees") or []) if isinstance(item, dict)],
            ]
        )
        assignee_logins = {item.lower() for item in assignees if item}
        title = str(raw.get("title") or "").strip()
        url = str(raw.get("html_url") or f"https://github.com/{project.repo}/pull/{number}")
        matched_by: list[str] = []
        actions: list[dict[str, Any]] = []

        if _in_window(created, begin, finish) and author.lower() == me_lower:
            _add_match(matched_by, actions, "authored", created)
        if merged_flag and _in_window(merged_at, begin, finish):
            merged_by = await _pr_merged_by(client, project, raw, number)
            if merged_by.lower() == me_lower:
                _add_match(matched_by, actions, "merged_by_me", merged_at)
        if me_lower in assignee_logins and _in_window(updated, begin, finish):
            _add_match(matched_by, actions, "assigned_to_me", updated)
        if _in_window(updated, begin, finish):
            try:
                reviews = await _paginate_async(
                    client,
                    f"/repos/{project.repo}/pulls/{number}/reviews",
                    {"per_page": PER_PAGE},
                )
            except GitHubApiError:
                reviews = []
            for review in reviews:
                if not isinstance(review, dict):
                    continue
                reviewer = _login(review.get("user"))
                submitted = _parse_dt(review.get("submitted_at"))
                review_state = str(review.get("state") or "").upper()
                if (
                    reviewer.lower() == me_lower
                    and _in_window(submitted, begin, finish)
                    and review_state != "PENDING"
                ):
                    _add_match(
                        matched_by,
                        actions,
                        "reviewed_by_me",
                        submitted,
                        review_state=review_state,
                    )
                    break
        if not matched_by:
            continue
        if merged_flag:
            status = "merged"
        elif state == "closed":
            status = "closed"
        else:
            status = "open"
        matched_prs.append(
            MatchedPR(
                project=project,
                number=number,
                title=title or f"#{number}",
                state=state,
                status=status,
                url=url,
                author=author,
                assignees=assignees,
                created_at=_iso(created),
                updated_at=_iso(updated),
                merged_at=_iso(merged_at),
                merged_by=_login(raw.get("merged_by")),
                matched_by=matched_by,
                actions=actions,
            )
        )
    return matched_prs


async def _collect_project(
    client: GitHubClient,
    project: GitHubProject,
    *,
    begin: datetime,
    finish: datetime,
    github_username: str,
    git_emails: list[str],
    kinds: set[str] | None = None,
) -> ProjectCollection:
    repo = project.repo
    selected = set(kinds) if kinds is not None else {"commit", "issue", "pr"}
    notes: list[str] = []
    commits: list[MaterialItem] = []
    issues: list[MatchedIssue] = []
    prs: list[MatchedPR] = []
    fetched_any = False
    email_set = {email.lower() for email in git_emails if email}
    username_lower = github_username.lower()

    if "commit" in selected:
        try:
            raw_commits = await _paginate_async(
                client,
                f"/repos/{repo}/commits",
                {
                    "since": _iso(begin),
                    "until": _iso(finish),
                    "per_page": PER_PAGE,
                },
            )
            fetched_any = True
        except GitHubApiError as exc:
            raw_commits = []
            notes.append(f"GitHub 仓库 {repo} commits 读取失败：{exc}")
        for index, raw in enumerate(raw_commits):
            if not isinstance(raw, dict):
                continue
            commit = raw.get("commit") if isinstance(raw.get("commit"), dict) else {}
            author = commit.get("author") if isinstance(commit.get("author"), dict) else {}
            committer = commit.get("committer") if isinstance(commit.get("committer"), dict) else {}
            email = str(author.get("email") or "").strip().lower()
            date = _parse_dt(author.get("date") or committer.get("date"))
            if not _in_window(date, begin, finish):
                continue
            api_author = raw.get("author") if isinstance(raw.get("author"), dict) else {}
            login = _login(api_author)
            matched_email = bool(email and email in email_set)
            matched_login = bool(login and username_lower and login.lower() == username_lower)
            if not (matched_email or matched_login):
                continue
            sha = str(raw.get("sha") or f"unknown{index}")
            message = str(commit.get("message") or "").strip()
            subject = message.splitlines()[0] if message else "(no commit message)"
            url = str(raw.get("html_url") or f"https://github.com/{repo}/commit/{sha}")
            author_name = str(author.get("name") or "").strip()
            match_basis = [
                basis for basis, ok in (("email", matched_email), ("login", matched_login)) if ok
            ]
            commits.append(
                MaterialItem(
                    source_id=f"github_commit_{_slug(repo)}_{sha[:12]}",
                    time=_iso(date),
                    source="GitHub",
                    title=_excerpt(subject, 120),
                    summary=f"commit {sha[:7]} · {login or author_name or email} · {_iso(date)}",
                    href=url,
                    object_id=sha,
                    tags=TAGS,
                    stage=STAGE_SELF_OUTPUT,
                    detail=(
                        f"{repo}@{sha[:7]} · commit · {_iso(date)}\n"
                        f"作者: {author_name or login or email} <{email}>\n"
                        f"{subject}\n"
                        f"{url}"
                    ).strip(),
                    metadata={
                        "kind": "commit",
                        "repo": repo,
                        "alias": project.alias,
                        "sha": sha,
                        "url": url,
                        "time": _iso(date),
                        "author_name": author_name,
                        "author_email": email,
                        "author_login": login,
                        "matched_by": match_basis,
                    },
                )
            )

    if github_username and ({"issue", "pr"} & selected):
        if "issue" in selected:
            try:
                raw_issues = await _paginate_async(
                    client,
                    f"/repos/{repo}/issues",
                    {
                        "state": "all",
                        "since": _iso(begin),
                        "sort": "updated",
                        "direction": "desc",
                        "per_page": PER_PAGE,
                    },
                )
                fetched_any = True
            except GitHubApiError as exc:
                raw_issues = []
                notes.append(f"GitHub 仓库 {repo} issues 读取失败：{exc}")
            issues = await _match_issues(
                client, project, raw_issues, begin=begin, finish=finish, me=github_username
            )
        if "pr" in selected:
            try:
                raw_pulls = await _paginate_async(
                    client,
                    f"/repos/{repo}/pulls",
                    {
                        "state": "all",
                        "sort": "updated",
                        "direction": "desc",
                        "per_page": PER_PAGE,
                    },
                )
                fetched_any = True
            except GitHubApiError as exc:
                raw_pulls = []
                notes.append(f"GitHub 仓库 {repo} pulls 读取失败：{exc}")
            prs = await _match_prs(
                client, project, raw_pulls, begin=begin, finish=finish, me=github_username
            )

    summary: dict[str, Any] = {
        "project": repo,
        "alias": project.alias,
        "commits": len(commits),
        "issues": {
            "closed_by_me": [
                f"#{issue.number}" for issue in issues if "closed_by_me" in issue.matched_by
            ],
            "opened_by_me": sum(1 for issue in issues if "opened_by_me" in issue.matched_by),
            "assigned_open": [
                f"#{issue.number}"
                for issue in issues
                if "assigned_to_me" in issue.matched_by and issue.state == "open"
            ],
        },
        "prs": {
            "authored": sum(1 for pr in prs if "authored" in pr.matched_by),
            "merged": sum(1 for pr in prs if "merged_by_me" in pr.matched_by),
            "assigned": sum(1 for pr in prs if "assigned_to_me" in pr.matched_by),
            "reviewed": sum(1 for pr in prs if "reviewed_by_me" in pr.matched_by),
        },
    }
    if not fetched_any:
        summary = {}
    return ProjectCollection(
        project=project,
        commits=commits,
        issues=issues,
        prs=prs,
        summary=summary,
        notes=notes,
        begin_time=_iso(begin),
    )


def _reference_tokens(
    project: GitHubProject, number: int, number_repos: dict[int, set[str]]
) -> list[str]:
    tokens: list[str] = []
    if len(number_repos.get(number, set())) <= 1:
        tokens.append(f"#{number}")
    repo_short = project.repo.split("/", 1)[1]
    for alias in (project.alias, repo_short, project.repo):
        if not alias:
            continue
        tokens.append(f"{alias}#{number}")
        tokens.append(f"{alias} #{number}")
    return _dedupe(tokens)


def _issue_item(
    issue: MatchedIssue,
    number_repos: dict[int, set[str]],
) -> MaterialItem:
    project = issue.project
    status_label = issue.state
    if issue.state_reason:
        status_label = f"{issue.state} ({issue.state_reason})"
    action_times = [
        action["at"] for action in issue.actions if isinstance(action, dict) and action.get("at")
    ]
    time_text = max(action_times) if action_times else (issue.updated_at or issue.created_at)
    stage = STAGE_SELF_OUTPUT
    if set(issue.matched_by) == {"assigned_to_me"}:
        stage = STAGE_COLLAB_OUTPUT
    detail_lines = [
        f"{project.repo}#{issue.number} · Issue · 状态: {status_label}",
        f"标题: {issue.title}",
        f"归属依据: {', '.join(issue.matched_by)}",
    ]
    if issue.created_at:
        detail_lines.append(f"创建: {issue.created_at}")
    if issue.closed_at:
        detail_lines.append(f"关闭: {issue.closed_at}")
    if issue.closed_by:
        detail_lines.append(f"关闭者: {issue.closed_by}")
    if issue.assignees:
        detail_lines.append(f"指派: {', '.join(issue.assignees)}")
    if issue.body:
        detail_lines.append(f"正文: {_excerpt(issue.body, 500)}")
    detail_lines.append(issue.url)
    return MaterialItem(
        source_id=f"github_issue_{_slug(project.repo)}_{issue.number}",
        time=time_text,
        source="GitHub",
        title=f"#{issue.number} {issue.title}",
        summary=(
            f"Issue · 状态: {status_label} · 归属: {', '.join(issue.matched_by)} · {project.repo}"
        ),
        href=issue.url,
        object_id=f"{project.repo}#{issue.number}",
        tags=TAGS,
        stage=stage,
        detail="\n".join(detail_lines),
        metadata={
            "kind": "issue",
            "repo": project.repo,
            "alias": project.alias,
            "number": issue.number,
            "status": issue.state,
            "status_label": status_label,
            "state_reason": issue.state_reason,
            "url": issue.url,
            "html_url": issue.url,
            "time": time_text,
            "author": issue.author,
            "assignees": issue.assignees,
            "created_at": issue.created_at,
            "updated_at": issue.updated_at,
            "closed_at": issue.closed_at,
            "closed_by": issue.closed_by,
            "matched_by": issue.matched_by,
            "actions": issue.actions,
            "reference_id": f"{project.repo}#{issue.number}",
            "references": _reference_tokens(project, issue.number, number_repos),
        },
    )


def _pr_item(pr: MatchedPR, number_repos: dict[int, set[str]]) -> MaterialItem:
    project = pr.project
    action_times = [
        action["at"] for action in pr.actions if isinstance(action, dict) and action.get("at")
    ]
    time_text = max(action_times) if action_times else (pr.updated_at or pr.created_at)
    stage = STAGE_SELF_OUTPUT
    if not ({"authored", "merged_by_me"} & set(pr.matched_by)):
        stage = STAGE_COLLAB_OUTPUT
    detail_lines = [
        f"{project.repo}#{pr.number} · PR · 状态: {pr.status}",
        f"标题: {pr.title}",
        f"归属依据: {', '.join(pr.matched_by)}",
    ]
    if pr.created_at:
        detail_lines.append(f"创建: {pr.created_at}")
    if pr.merged_at:
        detail_lines.append(f"合并: {pr.merged_at}")
    if pr.merged_by:
        detail_lines.append(f"合并者: {pr.merged_by}")
    if pr.assignees:
        detail_lines.append(f"指派: {', '.join(pr.assignees)}")
    detail_lines.append(pr.url)
    return MaterialItem(
        source_id=f"github_pr_{_slug(project.repo)}_{pr.number}",
        time=time_text,
        source="GitHub",
        title=f"#{pr.number} {pr.title}",
        summary=(f"PR · 状态: {pr.status} · 归属: {', '.join(pr.matched_by)} · {project.repo}"),
        href=pr.url,
        object_id=f"{project.repo}#{pr.number}",
        tags=TAGS,
        stage=stage,
        detail="\n".join(detail_lines),
        metadata={
            "kind": "pr",
            "repo": project.repo,
            "alias": project.alias,
            "number": pr.number,
            "status": pr.status,
            "status_label": pr.status,
            "state": pr.state,
            "url": pr.url,
            "html_url": pr.url,
            "time": time_text,
            "author": pr.author,
            "assignees": pr.assignees,
            "created_at": pr.created_at,
            "updated_at": pr.updated_at,
            "merged_at": pr.merged_at,
            "merged_by": pr.merged_by,
            "matched_by": pr.matched_by,
            "actions": pr.actions,
            "reference_id": f"{project.repo}#{pr.number}",
            "references": _reference_tokens(project, pr.number, number_repos),
        },
    )


def _summary_item(collection: ProjectCollection) -> MaterialItem:
    project = collection.project
    summary = collection.summary
    issues = summary.get("issues") if isinstance(summary.get("issues"), dict) else {}
    prs = summary.get("prs") if isinstance(summary.get("prs"), dict) else {}
    summary_text = (
        f"commits {summary.get('commits', 0)} · "
        f"issues 关闭 {len(issues.get('closed_by_me') or [])} / 新建 "
        f"{issues.get('opened_by_me', 0)} / 指派未关 {len(issues.get('assigned_open') or [])} · "
        f"PRs 创建 {prs.get('authored', 0)} / 合并 {prs.get('merged', 0)}"
    )
    return MaterialItem(
        source_id=f"github_summary_{_slug(project.repo)}",
        time=collection.begin_time,
        source="GitHub",
        title=f"{project.alias}（{project.repo}）GitHub 周期概览",
        summary=summary_text,
        href=f"https://github.com/{project.repo}",
        object_id=project.repo,
        tags=TAGS,
        stage=STAGE_SELF_OUTPUT,
        detail=json.dumps(summary, ensure_ascii=False, indent=2),
        metadata={
            "kind": "summary",
            "repo": project.repo,
            "alias": project.alias,
            "structured": summary,
            "time": collection.begin_time,
        },
    )


def _build_items(collections: list[ProjectCollection]) -> list[MaterialItem]:
    number_repos: dict[int, set[str]] = {}
    for collection in collections:
        repo_key = collection.project.repo.lower()
        numbers = [
            *[issue.number for issue in collection.issues],
            *[pr.number for pr in collection.prs],
        ]
        for number in numbers:
            number_repos.setdefault(number, set()).add(repo_key)
    items: list[MaterialItem] = []
    for collection in collections:
        items.extend(collection.commits)
        items.extend(_issue_item(issue, number_repos) for issue in collection.issues)
        items.extend(_pr_item(pr, number_repos) for pr in collection.prs)
        if collection.summary:
            items.append(_summary_item(collection))
    return items


class GitHubMaterialProvider:
    """Review material source ``github`` (commits / issues / PRs)."""

    spec = MaterialSpec(
        id="github",
        title="GitHub 开发动态",
        description=(
            "周期内配置 GitHub 仓库的 commits / issues / PRs（按当前账号的 GitHub 用户名与 "
            "Git 提交邮箱归属我的开发，带真实状态与卡片 #编号 关联）。"
        ),
        tags=TAGS,
        stage=STAGE_SELF_OUTPUT,
        order=75,
    )

    def __init__(
        self,
        *,
        config: Mapping[str, Any] | None = None,
        transport: Transport | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        api_base_url: str = DEFAULT_API_BASE,
    ) -> None:
        self._config = dict(config or {})
        self._transport = transport
        self._timeout = timeout
        self._api_base_url = api_base_url

    async def collect(self, query: MaterialQuery) -> list[MaterialItem]:
        items, _notes = await self.collect_with_notes(query)
        return items

    async def collect_with_notes(
        self, query: MaterialQuery
    ) -> tuple[list[MaterialItem], list[str]]:
        notes: list[str] = []
        if query.database is None:
            notes.append("GitHub 数据源缺少数据库上下文，无法读取账号身份；已跳过")
            return [], notes
        projects, errors = parse_projects_config(str(self._config.get("projects") or ""))
        notes.extend(errors)
        if not projects:
            if not errors:
                notes.append("GitHub 插件未配置关注仓库（projects）；已跳过 GitHub 材料")
            return [], notes
        token_env = _token_env(self._config)
        token = os.environ.get(token_env, "").strip()
        if not token:
            notes.append(f"GitHub token 未配置：请设置环境变量 {token_env}；已跳过 GitHub 材料")
            return [], notes
        github_username, git_emails = await _load_identity(query.database, query.owner_id)
        if not github_username and not git_emails:
            notes.append(
                "GitHub 身份未配置：请在 设置→账号→基本信息 填写 GitHub 用户名或 Git 提交邮箱；"
                "已跳过 GitHub 材料"
            )
            return [], notes
        if not github_username:
            notes.append("未配置 GitHub 用户名：issues/PRs 无法归属，仅按 Git 提交邮箱收集 commits")
        if not git_emails:
            notes.append("未配置 Git 提交邮箱：commits 仅按 GitHub 用户名归属")
        tz = _timezone(query.config)
        begin, finish = _period_window(query.start_date, query.end_date, tz)
        client = GitHubClient(
            token,
            transport=self._transport,
            timeout=self._timeout,
            api_base_url=self._api_base_url,
        )
        collections: list[ProjectCollection] = []
        for project in projects:
            try:
                collection = await _collect_project(
                    client,
                    project,
                    begin=begin,
                    finish=finish,
                    github_username=github_username,
                    git_emails=git_emails,
                )
            except GitHubApiError as exc:
                notes.append(f"GitHub 仓库 {project.repo} 读取失败：{exc}")
                continue
            except Exception:
                LOGGER.warning("GitHub project %s failed; skipping", project.repo, exc_info=True)
                notes.append(f"GitHub 仓库 {project.repo} 读取失败，已跳过")
                continue
            notes.extend(collection.notes)
            if collection.summary or collection.commits or collection.issues or collection.prs:
                collections.append(collection)
        items = _build_items(collections)
        return items, _dedupe(notes)


MAX_ACTIVITY_LIMIT = 50
DEFAULT_ACTIVITY_LIMIT = 20
MAX_BODY_EXCERPT = 1000
ACTIVITY_KINDS = ("commit", "issue", "pr")


def _resolve_project(projects: list[GitHubProject], repo: str | None) -> GitHubProject | None:
    if not repo:
        return None
    query = str(repo).strip().lower()
    if not query:
        return None
    for project in projects:
        if project.repo.lower() == query or project.alias.lower() == query:
            return project
    short = query.split("/", 1)[1] if "/" in query else query
    for project in projects:
        if project.repo.split("/", 1)[1].lower() == short and "/" not in query:
            return project
    return None


def _parse_activity_window(
    start_date: Any,
    end_date: Any,
    *,
    date_context: Mapping[str, Any] | None,
    tz_name: str,
) -> tuple[Any, Any]:
    start = parse_date_arg(start_date, "start_date")
    end = parse_date_arg(end_date, "end_date")
    if start is None and end is None:
        context = (
            dict(date_context)
            if isinstance(date_context, Mapping) and date_context
            else build_date_context(tz_name)
        )
        start = parse_date_arg(context.get("recent7_start"), "start_date")
        end = parse_date_arg(context.get("recent7_end"), "end_date")
    elif start is None and end is not None:
        start = end - timedelta(days=6)
    elif end is None and start is not None:
        local = datetime.now(UTC)
        context = dict(date_context) if isinstance(date_context, Mapping) else {}
        if context.get("local_date"):
            end = parse_date_arg(context.get("local_date"), "end_date")
        else:
            end = local.astimezone(_timezone_name_to_zone(tz_name)).date()
    if start is not None and end is not None and start > end:
        raise ValidationError(
            f"无效日期范围: start_date={start.isoformat()} 晚于 end_date={end.isoformat()}"
            "（invalid_date_range）",
            code="invalid_date_range",
        )
    return start, end


def _timezone_name_to_zone(tz_name: str) -> ZoneInfo:
    try:
        return ZoneInfo(tz_name)
    except Exception:  # pragma: no cover - defensive
        return ZoneInfo("UTC")


def _parse_kinds(raw: Any) -> list[str]:
    if raw is None:
        return list(ACTIVITY_KINDS)
    values = raw if isinstance(raw, list) else [raw]
    selected: list[str] = []
    for item in values:
        clean = str(item or "").strip().lower()
        if not clean:
            continue
        if clean not in ACTIVITY_KINDS:
            raise ValidationError(
                f"无效参数 kinds: {item!r}，应为 commit/issue/pr 子集（invalid_kinds）",
                code="invalid_kinds",
            )
        if clean not in selected:
            selected.append(clean)
    return selected or list(ACTIVITY_KINDS)


def _issue_activity_item(issue: MatchedIssue) -> dict[str, Any]:
    action_times = [
        str(action["at"])
        for action in issue.actions
        if isinstance(action, dict) and action.get("at")
    ]
    time_value = max(action_times) if action_times else (issue.updated_at or issue.created_at)
    return {
        "kind": "issue",
        "repo": issue.project.repo,
        "alias": issue.project.alias,
        "number": issue.number,
        "title": issue.title,
        "status": issue.state,
        "action": issue.matched_by[0] if issue.matched_by else "",
        "matched_by": list(issue.matched_by),
        "time": time_value,
        "url": issue.url,
    }


def _pr_activity_item(pr: MatchedPR) -> dict[str, Any]:
    action_times = [
        str(action["at"]) for action in pr.actions if isinstance(action, dict) and action.get("at")
    ]
    time_value = max(action_times) if action_times else (pr.updated_at or pr.created_at)
    return {
        "kind": "pr",
        "repo": pr.project.repo,
        "alias": pr.project.alias,
        "number": pr.number,
        "title": pr.title,
        "status": pr.status,
        "action": pr.matched_by[0] if pr.matched_by else "",
        "matched_by": list(pr.matched_by),
        "time": time_value,
        "url": pr.url,
    }


async def github_activity_tool(
    *,
    config: Mapping[str, Any],
    context: dict[str, Any] | None,
    start_date: Any = None,
    end_date: Any = None,
    repo: str | None = None,
    kinds: Any = None,
    limit: int = DEFAULT_ACTIVITY_LIMIT,
    offset: int = 0,
    transport: Transport | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    api_base_url: str = DEFAULT_API_BASE,
) -> dict[str, Any]:
    """Read-only assistant tool: GitHub commits/issues/PRs for the current owner."""

    ctx = context or {}
    config_obj = ctx.get("config")
    tz_name = _timezone_name(config_obj)
    date_context = ctx.get("date_context") if isinstance(ctx.get("date_context"), Mapping) else None
    start, end = _parse_activity_window(
        start_date, end_date, date_context=date_context, tz_name=tz_name
    )
    range_meta = {
        "start_date": start.isoformat() if start else None,
        "end_date": end.isoformat() if end else None,
    }
    selected_kinds = _parse_kinds(kinds)
    clean_limit = max(1, min(int(limit or DEFAULT_ACTIVITY_LIMIT), MAX_ACTIVITY_LIMIT))
    clean_offset = max(0, int(offset or 0))
    notes: list[str] = []
    result_base: dict[str, Any] = {
        "range": range_meta,
        "timezone": tz_name,
        "repos": [],
        "summary": {},
        "items": [],
        "total": 0,
        "returned": 0,
        "has_more": False,
        "next_offset": None,
        "notes": notes,
    }

    db = ctx.get("db")
    if db is None:
        notes.append("GitHub 数据源缺少数据库上下文，无法读取账号身份")
        result_base["available"] = False
        return result_base
    acting = await access.resolve_actor(db, ctx.get("actor"))
    target = str(ctx.get("owner_id") or acting.id)
    await access.assert_can_view(db, acting, target)

    projects, errors = parse_projects_config(str(config.get("projects") or ""))
    notes.extend(errors)
    if not projects:
        if not errors:
            notes.append("GitHub 插件未配置关注仓库（projects）")
        result_base["available"] = False
        return result_base
    token_env = _token_env(config)
    token = os.environ.get(token_env, "").strip()
    if not token:
        notes.append(f"GitHub token 未配置：请设置环境变量 {token_env}")
        result_base["available"] = False
        return result_base
    github_username, git_emails = await _load_identity(db, target)
    if not github_username and not git_emails:
        notes.append("GitHub 身份未配置：请在 设置→账号→基本信息 填写 GitHub 用户名或 Git 提交邮箱")
        result_base["available"] = False
        return result_base
    if not github_username:
        notes.append("未配置 GitHub 用户名：issues/PRs 无法归属，仅按 Git 提交邮箱收集 commits")
    if not git_emails:
        notes.append("未配置 Git 提交邮箱：commits 仅按 GitHub 用户名归属")

    selected_projects = projects
    if repo:
        matched = _resolve_project(projects, repo)
        if matched is None:
            notes.append(f"仓库不在配置中: {repo}")
            result_base["available"] = True
            return result_base
        selected_projects = [matched]

    tz = _timezone_name_to_zone(tz_name)
    begin, finish = _period_window(start, end, tz)
    client = GitHubClient(
        token,
        transport=transport,
        timeout=timeout,
        api_base_url=api_base_url,
    )

    all_items: list[dict[str, Any]] = []
    summary: dict[str, Any] = {}
    hit_repos: list[dict[str, Any]] = []
    for project in selected_projects:
        try:
            collection = await _collect_project(
                client,
                project,
                begin=begin,
                finish=finish,
                github_username=github_username,
                git_emails=git_emails,
                kinds=set(selected_kinds),
            )
        except GitHubApiError as exc:
            notes.append(f"GitHub 仓库 {project.repo} 读取失败：{exc}")
            continue
        except Exception:
            LOGGER.warning("GitHub project %s failed; skipping", project.repo, exc_info=True)
            notes.append(f"GitHub 仓库 {project.repo} 读取失败，已跳过")
            continue
        notes.extend(collection.notes)
        repo_items: list[dict[str, Any]] = []
        if "commit" in selected_kinds:
            # Collection commits are MaterialItems; keep only commit metadata.
            for item in collection.commits:
                repo_items.append(
                    {
                        "kind": "commit",
                        "repo": item.metadata.get("repo") or project.repo,
                        "alias": item.metadata.get("alias") or project.alias,
                        "sha": item.metadata.get("sha"),
                        "title": item.title,
                        "status": "committed",
                        "matched_by": list(item.metadata.get("matched_by") or []),
                        "time": item.metadata.get("time") or item.time,
                        "url": item.metadata.get("url") or item.href,
                    }
                )
        if "issue" in selected_kinds:
            repo_items.extend(_issue_activity_item(issue) for issue in collection.issues)
        if "pr" in selected_kinds:
            repo_items.extend(_pr_activity_item(pr) for pr in collection.prs)
        if collection.summary or repo_items:
            hit_repos.append({"repo": project.repo, "alias": project.alias})
            summary[project.repo] = {
                "alias": project.alias,
                "counts": {
                    "commit": sum(1 for item in repo_items if item["kind"] == "commit"),
                    "issue": sum(1 for item in repo_items if item["kind"] == "issue"),
                    "pr": sum(1 for item in repo_items if item["kind"] == "pr"),
                },
                "total": len(repo_items),
            }
            all_items.extend(repo_items)

    all_items.sort(key=lambda item: str(item.get("time") or ""), reverse=True)
    total = len(all_items)
    page = all_items[clean_offset : clean_offset + clean_limit]
    returned = len(page)
    has_more = clean_offset + returned < total
    result_base.update(
        {
            "available": True,
            "repos": hit_repos,
            "summary": summary,
            "items": page,
            "total": total,
            "returned": returned,
            "has_more": has_more,
            "next_offset": clean_offset + returned if has_more else None,
        }
    )
    return result_base


async def github_get_item_tool(
    *,
    config: Mapping[str, Any],
    context: dict[str, Any] | None,
    repo: str,
    number: int,
    transport: Transport | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    api_base_url: str = DEFAULT_API_BASE,
) -> dict[str, Any]:
    """Read-only assistant tool: one GitHub issue/PR detail (no token/headers)."""

    ctx = context or {}
    db = ctx.get("db")
    if db is None:
        return {"ok": False, "error": "GitHub 数据源缺少数据库上下文，无法读取账号身份"}
    acting = await access.resolve_actor(db, ctx.get("actor"))
    target = str(ctx.get("owner_id") or acting.id)
    await access.assert_can_view(db, acting, target)

    projects, errors = parse_projects_config(str(config.get("projects") or ""))
    if not projects:
        reason = errors[0] if errors else "GitHub 插件未配置关注仓库（projects）"
        return {"ok": False, "error": reason}
    matched = _resolve_project(projects, repo)
    if matched is None:
        return {"ok": False, "error": f"仓库不在配置中: {repo}"}
    token_env = _token_env(config)
    token = os.environ.get(token_env, "").strip()
    if not token:
        return {
            "ok": False,
            "error": f"GitHub token 未配置：请设置环境变量 {token_env}",
        }
    try:
        number_value = int(number)
    except (TypeError, ValueError):
        return {"ok": False, "error": f"无效的 issue/PR 编号: {number!r}"}
    if number_value <= 0:
        return {"ok": False, "error": "issue/PR 编号必须为正整数"}
    client = GitHubClient(
        token,
        transport=transport,
        timeout=timeout,
        api_base_url=api_base_url,
    )
    raw: Any
    try:
        raw = await asyncio.to_thread(
            client.get_json, f"/repos/{matched.repo}/issues/{number_value}"
        )
    except GitHubApiError as exc:
        if exc.status == 404:
            return {
                "ok": False,
                "error": f"GitHub issue/PR 不存在或无权访问: {matched.repo}#{number_value}",
            }
        return {"ok": False, "error": f"GitHub 读取失败：{exc}"}
    if not isinstance(raw, dict):
        return {"ok": False, "error": "GitHub API 返回结构异常"}
    is_pr = bool(raw.get("pull_request"))
    kind = "pr" if is_pr else "issue"
    state = str(raw.get("state") or "open").lower()
    status = state
    merged_at = _iso(_parse_dt(raw.get("merged_at")))
    if is_pr and (raw.get("merged") or raw.get("merged_at")):
        status = "merged"
    body = str(raw.get("body") or "")
    cleaned_body = " ".join(body.split())
    excerpt = (
        cleaned_body
        if len(cleaned_body) <= MAX_BODY_EXCERPT
        else cleaned_body[: MAX_BODY_EXCERPT - 1] + "…"
    )
    labels: list[str] = []
    for label in raw.get("labels") or []:
        if isinstance(label, dict):
            name = str(label.get("name") or "").strip()
        else:
            name = str(label or "").strip()
        if name:
            labels.append(name)
    assignees = _dedupe(
        [
            _login(raw.get("assignee")),
            *[_login(item) for item in (raw.get("assignees") or []) if isinstance(item, dict)],
        ]
    )
    url = str(
        raw.get("html_url")
        or (
            f"https://github.com/{matched.repo}/pull/{number_value}"
            if is_pr
            else f"https://github.com/{matched.repo}/issues/{number_value}"
        )
    )
    result: dict[str, Any] = {
        "ok": True,
        "kind": kind,
        "repo": matched.repo,
        "alias": matched.alias,
        "number": number_value,
        "title": str(raw.get("title") or f"#{number_value}").strip(),
        "status": status,
        "state": state,
        "author": _login(raw.get("user")),
        "assignees": assignees,
        "labels": labels,
        "created_at": _iso(_parse_dt(raw.get("created_at"))),
        "updated_at": _iso(_parse_dt(raw.get("updated_at"))),
        "closed_at": _iso(_parse_dt(raw.get("closed_at"))),
        "merged_at": merged_at,
        "body_excerpt": excerpt,
        "url": url,
    }
    return result


class Plugin:
    """Plugin lifecycle object registering the GitHub material source + AI tools."""

    def __init__(self) -> None:
        self.provider: GitHubMaterialProvider | None = None
        self.config: dict[str, Any] = {}

    def register(self, ctx: Any) -> None:
        self.config = dict(ctx.config)
        self.provider = GitHubMaterialProvider(config=self.config)
        ctx.register_material_source(self.provider)
        config = dict(self.config)

        async def github_activity(
            start_date: str | None = None,
            end_date: str | None = None,
            repo: str | None = None,
            kinds: list[str] | None = None,
            limit: int = DEFAULT_ACTIVITY_LIMIT,
            offset: int = 0,
            _context: dict[str, Any] | None = None,
        ) -> dict[str, Any]:
            return await github_activity_tool(
                config=config,
                context=_context,
                start_date=start_date,
                end_date=end_date,
                repo=repo,
                kinds=kinds,
                limit=limit,
                offset=offset,
            )

        async def github_get_item(
            repo: str,
            number: int,
            _context: dict[str, Any] | None = None,
        ) -> dict[str, Any]:
            return await github_get_item_tool(
                config=config,
                context=_context,
                repo=repo,
                number=number,
            )

        ctx.register_ai_tool(
            {
                "name": "github_activity",
                "description": (
                    "查询当前账号在日期范围内配置 GitHub 仓库的 commits/issues/PRs 活动"
                    "（只读；按别名/仓库或 kinds 过滤；分页 limit/offset；不返回正文）。"
                    "默认日期范围使用本回合日期上下文（最近 7 个自然日）；"
                    "看单条详情用 github_get_item。"
                ),
                "schema": {
                    "type": "object",
                    "properties": {
                        "start_date": {
                            "type": "string",
                            "minLength": 10,
                            "maxLength": 10,
                            "description": "起始本地日期 YYYY-MM-DD（含）",
                        },
                        "end_date": {
                            "type": "string",
                            "minLength": 10,
                            "maxLength": 10,
                            "description": "结束本地日期 YYYY-MM-DD（含）",
                        },
                        "repo": {
                            "type": "string",
                            "maxLength": 200,
                            "description": "配置中的 owner/repo 或别名（可选，默认全部仓库）",
                        },
                        "kinds": {
                            "type": "array",
                            "items": {"type": "string", "enum": ["commit", "issue", "pr"]},
                            "description": "活动类型子集，默认全部",
                        },
                        "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                        "offset": {"type": "integer", "minimum": 0},
                    },
                    "additionalProperties": False,
                },
                "handler": github_activity,
                "permission": "read",
            }
        )
        ctx.register_ai_tool(
            {
                "name": "github_get_item",
                "description": (
                    "按仓库（owner/repo 或别名）与编号读取单个 GitHub issue/PR 的状态、"
                    "标题、作者、指派、时间、标签、URL 与正文摘录（最多 1000 字符）；只读"
                ),
                "schema": {
                    "type": "object",
                    "properties": {
                        "repo": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 200,
                            "description": "配置中的 owner/repo 或仓库别名",
                        },
                        "number": {
                            "type": "integer",
                            "minimum": 1,
                            "description": "issue/PR 编号（正整数）",
                        },
                    },
                    "required": ["repo", "number"],
                    "additionalProperties": False,
                },
                "handler": github_get_item,
                "permission": "read",
            }
        )
        ctx.register_migration("0.1.0", "github material source")

    def unload(self) -> None:
        self.provider = None
