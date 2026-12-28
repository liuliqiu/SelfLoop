"""Register report links with SelfLoop and obtain proxy URLs."""

from __future__ import annotations

import json
import os
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode, urlsplit

from .http import HttpClient, HttpError, UrllibHttpClient


class LinkProxyError(RuntimeError):
    """SelfLoop link registration failed."""


@dataclass(slots=True)
class LinkProxyClient:
    base_url: str
    http: HttpClient = field(
        default_factory=lambda: UrllibHttpClient(timeout_seconds=5.0, retries=1)
    )
    token: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        self.base_url = self.base_url.rstrip("/")
        parsed = urlsplit(self.base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise LinkProxyError(f"SELF_LOOP_URL/TASK_CENTER_URL 无效: {self.base_url}")
        self.token = _normalize_token(self.token)

    def _auth_headers(self) -> dict[str, str] | None:
        if not self.token:
            return None
        return {"Authorization": f"Bearer {self.token}"}

    def proxy_urls(self, items: Iterable[tuple[str, str]], *, source: str) -> dict[str, str]:
        mapping: dict[str, str] = {}
        for raw_url, title in items:
            url = raw_url.strip()
            if not url or url in mapping:
                continue
            try:
                response = self.http.request(
                    "POST",
                    f"{self.base_url}/api/v1/links",
                    headers=self._auth_headers(),
                    json_body={
                        "url": url,
                        "title": (title or "").strip()[:500],
                        "source": source[:500],
                    },
                )
            except HttpError as exc:
                raise LinkProxyError(f"登记链接失败: {url}: {exc}") from exc
            if response.status not in {200, 201}:
                body = response.text[:300]
                raise LinkProxyError(f"登记链接失败: {url}: HTTP {response.status} {body}")
            try:
                data: Any = json.loads(response.text)
            except json.JSONDecodeError as exc:
                raise LinkProxyError(f"登记链接返回非 JSON: {url}") from exc
            if not isinstance(data, dict):
                raise LinkProxyError(f"登记链接返回格式错误: {url}")
            proxy = str(data.get("proxy_url") or "")
            if not proxy:
                path = str(data.get("proxy_path") or "")
                if path.startswith("/"):
                    proxy = self.base_url + path
            if not proxy:
                raise LinkProxyError(f"登记链接未返回代理地址: {url}")
            mapping[url] = proxy
        return mapping

    def list_links(self, *, source: str, limit: int = 500) -> list[dict[str, Any]]:
        """Read click statistics for one report source."""

        result: list[dict[str, Any]] = []
        offset = 0
        while offset < 2000:
            query = urlencode({"source": source, "limit": min(limit, 500), "offset": offset})
            try:
                response = self.http.request(
                    "GET",
                    f"{self.base_url}/api/v1/links?{query}",
                    headers=self._auth_headers(),
                )
            except HttpError as exc:
                raise LinkProxyError(f"读取链接反馈失败: {exc}") from exc
            if response.status != 200:
                raise LinkProxyError(
                    f"读取链接反馈失败: HTTP {response.status} {response.text[:300]}"
                )
            try:
                payload: Any = json.loads(response.text)
            except json.JSONDecodeError as exc:
                raise LinkProxyError("读取链接反馈返回非 JSON") from exc
            if not isinstance(payload, dict):
                raise LinkProxyError("读取链接反馈返回格式错误")
            items = payload.get("items")
            if not isinstance(items, list):
                raise LinkProxyError("读取链接反馈缺少 items")
            page = [item for item in items if isinstance(item, dict)]
            result.extend(page)
            total = int(payload.get("total") or 0)
            offset += len(page)
            if not page or offset >= total:
                break
        return result


def link_proxy_from_env(enabled: bool | None) -> LinkProxyClient | None:
    if enabled is False:
        return None
    base_url = (
        os.environ.get("SELF_LOOP_URL")
        or os.environ.get("TASK_CENTER_URL")
        or "http://127.0.0.1:8765"
    )
    token = os.environ.get("SELF_LOOP_TOKEN") or os.environ.get("TASK_CENTER_TOKEN") or None
    return LinkProxyClient(base_url=base_url, token=token)


def _normalize_token(raw: str | None) -> str | None:
    """Strip and validate an API token without echoing its value in errors."""

    if raw is None:
        return None
    token = raw.strip()
    if not token:
        return None
    if any(ord(character) < 0x20 or ord(character) == 0x7F for character in token):
        raise LinkProxyError("SELF_LOOP_TOKEN 无效: 不能包含换行或控制字符")
    return token
