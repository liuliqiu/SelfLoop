"""Small synchronous HTTP client used by the standalone tech radar CLI.

The Task Center service uses async HTTP; this tool is a separate process and
uses the standard library so it can run without the project package installed.
"""

from __future__ import annotations

import gzip
import http.client
import json
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from http.client import HTTPException
from typing import Any, Protocol, cast
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import (
    HTTPHandler,
    HTTPSHandler,
    OpenerDirector,
    ProxyHandler,
    Request,
    build_opener,
)

from .proxy import ProxySettings

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

_RETRY_STATUS = {429, 500, 502, 503, 504}


@dataclass(frozen=True, slots=True)
class HttpResponse:
    url: str
    status: int
    headers: Mapping[str, str]
    body: bytes

    @property
    def text(self) -> str:
        encoding = _charset(self.headers)
        try:
            return self.body.decode(encoding)
        except (LookupError, UnicodeDecodeError):
            return self.body.decode("utf-8", errors="replace")

    @property
    def content_type(self) -> str:
        return _header(self.headers, "content-type")


class HttpError(RuntimeError):
    """HTTP failure with optional response payload."""

    def __init__(self, message: str, *, response: HttpResponse | None = None) -> None:
        super().__init__(message)
        self.response = response


class HttpStatusError(HttpError):
    """Non-success HTTP status."""


class HttpTransportError(HttpError):
    """Network/timeout failure without a usable response."""


class HttpClient(Protocol):
    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        json_body: Mapping[str, Any] | None = None,
    ) -> HttpResponse:
        """Perform one HTTP request and return the decoded response wrapper."""
        ...


@dataclass(slots=True)
class RecordedResponse:
    method: str
    url: str
    fetched_at: datetime
    response: HttpResponse


class RecordingHttpClient:
    """Wrap a client and remember every response for raw-file archiving."""

    def __init__(
        self,
        inner: HttpClient,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._inner = inner
        self._clock = clock or (lambda: datetime.now(UTC))
        self.responses: list[RecordedResponse] = []

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        json_body: Mapping[str, Any] | None = None,
    ) -> HttpResponse:
        try:
            response = self._inner.request(method, url, headers=headers, json_body=json_body)
        except HttpError as exc:
            if exc.response is not None:
                self.responses.append(
                    RecordedResponse(
                        method=method,
                        url=url,
                        fetched_at=self._clock(),
                        response=exc.response,
                    )
                )
            raise
        self.responses.append(
            RecordedResponse(
                method=method,
                url=url,
                fetched_at=self._clock(),
                response=response,
            )
        )
        return response


@dataclass(slots=True)
class UrllibHttpClient:
    timeout_seconds: float = 20.0
    retries: int = 2
    user_agent: str = DEFAULT_USER_AGENT
    sleep: Callable[[float], None] = field(default=time.sleep)
    proxy: ProxySettings | None = None
    _opener: OpenerDirector = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self._opener = _build_opener(self.proxy)

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        json_body: Mapping[str, Any] | None = None,
    ) -> HttpResponse:
        data: bytes | None = None
        request_headers = {
            "User-Agent": self.user_agent,
            "Accept": "*/*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Accept-Encoding": "identity",
        }
        if headers:
            request_headers.update(headers)
        if json_body is not None:
            data = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            request_headers.setdefault("Content-Type", "application/json")

        attempts = max(0, self.retries) + 1
        last_error: HttpError | None = None
        for attempt in range(attempts):
            request = Request(
                url,
                data=data,
                headers=request_headers,
                method=method,
            )
            try:
                with self._opener.open(request, timeout=self.timeout_seconds) as raw:
                    body = raw.read()
                    response = HttpResponse(
                        url=url,
                        status=int(raw.status),
                        headers=dict(raw.headers.items()),
                        body=_decompress(body, dict(raw.headers.items())),
                    )
                if response.status in _RETRY_STATUS and attempt + 1 < attempts:
                    last_error = HttpStatusError(
                        f"HTTP {response.status}: {url}", response=response
                    )
                    self.sleep(1.0 + attempt)
                    continue
                if response.status >= 400:
                    raise HttpStatusError(f"HTTP {response.status}: {url}", response=response)
                return response
            except HTTPError as exc:
                body = exc.read() if exc.fp is not None else b""
                header_map = dict(exc.headers.items()) if exc.headers is not None else {}
                response = HttpResponse(
                    url=url,
                    status=int(exc.code),
                    headers=header_map,
                    body=_decompress(body, header_map),
                )
                if response.status in _RETRY_STATUS and attempt + 1 < attempts:
                    last_error = HttpStatusError(
                        f"HTTP {response.status}: {url}", response=response
                    )
                    retry_after = _retry_after(response.headers)
                    self.sleep(retry_after if retry_after is not None else 1.0 + attempt)
                    continue
                raise HttpStatusError(f"HTTP {response.status}: {url}", response=response) from exc
            except (URLError, TimeoutError, OSError, HTTPException) as exc:
                last_error = HttpTransportError(f"请求失败: {url}{self._proxy_hint(url)}: {exc}")
                if attempt + 1 < attempts:
                    self.sleep(1.0 + attempt)
                    continue
                raise last_error from exc
        raise last_error or HttpTransportError(f"请求失败: {url}")

    def _proxy_hint(self, url: str) -> str:
        if self.proxy is None:
            return ""
        host = urlsplit(url).hostname or ""
        if not self.proxy.should_proxy(host):
            return ""
        return f"（代理 {self.proxy.socks.host}:{self.proxy.socks.port}）"


class _SocksHTTPConnection(http.client.HTTPConnection):
    def __init__(self, *args: Any, proxy: ProxySettings, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._proxy = proxy

    def connect(self) -> None:
        connection = cast(Any, self)
        timeout = self.timeout if isinstance(self.timeout, (int, float)) else None
        self.sock = self._proxy.socks.connect(
            self.host,
            self.port,
            timeout=timeout,
            source_address=connection.source_address,
        )
        if connection._tunnel_host:
            connection._tunnel()


class _SocksHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, *args: Any, proxy: ProxySettings, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._proxy = proxy

    def connect(self) -> None:
        connection = cast(Any, self)
        timeout = self.timeout if isinstance(self.timeout, (int, float)) else None
        self.sock = self._proxy.socks.connect(
            self.host,
            self.port,
            timeout=timeout,
            source_address=connection.source_address,
        )
        if connection._tunnel_host:
            connection._tunnel()
            server_hostname = connection._tunnel_host
        else:
            server_hostname = self.host
        self.sock = connection._context.wrap_socket(
            self.sock,
            server_hostname=server_hostname,
        )


class _SocksHTTPHandler(HTTPHandler):
    def __init__(self, proxy: ProxySettings) -> None:
        super().__init__()
        self._proxy = proxy

    def http_open(self, req: Request) -> Any:
        if self._proxy.should_proxy(_request_host(req)):
            return self.do_open(partial(_SocksHTTPConnection, proxy=self._proxy), req)
        return self.do_open(http.client.HTTPConnection, req)


class _SocksHTTPSHandler(HTTPSHandler):
    def __init__(self, proxy: ProxySettings) -> None:
        super().__init__()
        self._proxy = proxy

    def https_open(self, req: Request) -> Any:
        if self._proxy.should_proxy(_request_host(req)):
            context = cast(Any, self)._context
            return self.do_open(
                partial(_SocksHTTPSConnection, proxy=self._proxy),
                req,
                context=context,
            )
        context = cast(Any, self)._context
        return self.do_open(http.client.HTTPSConnection, req, context=context)


def _build_opener(proxy: ProxySettings | None) -> OpenerDirector:
    if proxy is None:
        return build_opener()
    return build_opener(
        _SocksHTTPHandler(proxy),
        _SocksHTTPSHandler(proxy),
        ProxyHandler({}),
    )


def _request_host(req: Request) -> str:
    return (urlsplit(req.full_url).hostname or "").lower()


def _header(headers: Mapping[str, str], name: str) -> str:
    lowered = name.lower()
    for key, value in headers.items():
        if key.lower() == lowered:
            return value
    return ""


def _charset(headers: Mapping[str, str]) -> str:
    content_type = _header(headers, "content-type")
    for part in content_type.split(";")[1:]:
        key, _, value = part.strip().partition("=")
        if key.lower() == "charset" and value:
            return value.strip('"')
    return "utf-8"


def _decompress(body: bytes, headers: Mapping[str, str]) -> bytes:
    if _header(headers, "content-encoding").lower() == "gzip":
        try:
            return gzip.decompress(body)
        except OSError:
            return body
    return body


def _retry_after(headers: Mapping[str, str]) -> float | None:
    raw = _header(headers, "retry-after")
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        return None


def json_object(response: HttpResponse) -> dict[str, Any]:
    """Parse a JSON object from a response with a useful error message."""

    try:
        payload = json.loads(response.text)
    except json.JSONDecodeError as exc:
        raise HttpError(f"响应不是有效 JSON: {response.url}: {exc}") from exc
    if not isinstance(payload, dict):
        raise HttpError(f"响应 JSON 不是对象: {response.url}")
    return cast(dict[str, Any], payload)
