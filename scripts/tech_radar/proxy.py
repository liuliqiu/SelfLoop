"""SOCKS5 proxy support and SSH tunnel management for the tech radar tool."""

from __future__ import annotations

import contextlib
import ipaddress
import os
import signal
import socket
import struct
import subprocess
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import unquote, urlsplit

DEFAULT_PROXY_URL = "socks5h://127.0.0.1:1081"
DEFAULT_PROXY_HOSTS: tuple[str, ...] = (
    "github.com",
    "*.github.com",
    "githubusercontent.com",
    "*.githubusercontent.com",
    "huggingface.co",
    "*.huggingface.co",
)
DEFAULT_SSH_OPTIONS: tuple[str, ...] = (
    "-o",
    "BatchMode=yes",
    "-o",
    "ExitOnForwardFailure=yes",
    "-o",
    "ConnectTimeout=10",
    "-o",
    "ServerAliveInterval=30",
    "-o",
    "ServerAliveCountMax=3",
)
DEFAULT_STARTUP_TIMEOUT = 10.0
_PROXY_OFF_VALUES = {"off", "none", "0", "false", "no", "disabled"}


class ProxyError(OSError):
    """Raised when proxy configuration or transport fails."""


@dataclass(frozen=True, slots=True)
class Socks5Proxy:
    """A SOCKS5 endpoint, including optional RFC 1929 credentials."""

    host: str
    port: int
    username: str | None = None
    password: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if not self.host:
            raise ProxyError("SOCKS5 代理 host 不能为空")
        if not 1 <= self.port <= 65535:
            raise ProxyError("SOCKS5 代理端口必须在 1-65535 之间")
        if self.password is not None and self.username is None:
            raise ProxyError("SOCKS5 密码必须与用户名一起使用")
        if self.username is not None and len(self.username.encode("utf-8")) > 255:
            raise ProxyError("SOCKS5 用户名不能超过 255 字节")
        if self.password is not None and len(self.password.encode("utf-8")) > 255:
            raise ProxyError("SOCKS5 密码不能超过 255 字节")

    @property
    def safe_url(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"socks5h://{host}:{self.port}"

    def connect(
        self,
        destination_host: str,
        destination_port: int,
        *,
        timeout: float | None = None,
        source_address: tuple[str, int] | None = None,
    ) -> socket.socket:
        """Open a SOCKS5 connection and return a connected socket."""

        if not destination_host:
            raise ProxyError("SOCKS5 目标 host 不能为空")
        if not 1 <= destination_port <= 65535:
            raise ProxyError("SOCKS5 目标端口必须在 1-65535 之间")
        sock = _open_tcp(
            self.host,
            self.port,
            timeout=timeout,
            source_address=source_address,
        )
        try:
            methods = b"\x00" if self.username is None else b"\x00\x02"
            _send(sock, b"\x05" + bytes([len(methods)]) + methods, "greeting")
            version, method = _read_exact(sock, 2, "greeting")
            if version != 5:
                raise ProxyError("SOCKS5 代理返回了错误的协议版本")
            if method == 0xFF:
                raise ProxyError("SOCKS5 代理不接受可用的认证方式")
            if method == 2:
                self._authenticate(sock)
            elif method != 0:
                raise ProxyError(f"SOCKS5 代理选择了不支持的认证方式: {method}")

            request = (
                b"\x05\x01\x00"
                + _encode_target(destination_host)
                + struct.pack("!H", destination_port)
            )
            _send(sock, request, "connect")
            version, reply, _, address_type = _read_exact(sock, 4, "reply")
            if version != 5:
                raise ProxyError("SOCKS5 代理返回了错误的响应版本")
            if reply != 0:
                raise ProxyError(f"SOCKS5 连接失败: {_reply_message(reply)}")
            _consume_reply_address(sock, address_type)
            _read_exact(sock, 2, "reply port")
            return sock
        except BaseException:
            sock.close()
            raise

    def probe(self, *, timeout: float = 5.0) -> None:
        """Verify that the endpoint is a usable SOCKS5 proxy."""

        sock = self.connect("github.com", 443, timeout=timeout)
        sock.close()

    def _authenticate(self, sock: socket.socket) -> None:
        if self.username is None:
            raise ProxyError("SOCKS5 代理要求用户名/密码认证，但未配置用户名")
        username = self.username.encode("utf-8")
        password = (self.password or "").encode("utf-8")
        payload = b"\x01" + bytes([len(username)]) + username + bytes([len(password)]) + password
        _send(sock, payload, "auth")
        version, status = _read_exact(sock, 2, "auth")
        if version != 1 or status != 0:
            raise ProxyError("SOCKS5 用户名/密码认证失败")


@dataclass(frozen=True, slots=True)
class ProxySettings:
    """Proxy routing and optional SSH tunnel configuration."""

    socks: Socks5Proxy
    hosts: tuple[str, ...] = DEFAULT_PROXY_HOSTS
    auto_start: bool = False
    ssh_target: str = ""
    ssh_command: str = "ssh"
    ssh_options: tuple[str, ...] = DEFAULT_SSH_OPTIONS
    startup_timeout: float = DEFAULT_STARTUP_TIMEOUT

    def __post_init__(self) -> None:
        if self.startup_timeout <= 0:
            raise ProxyError("proxy.startup_timeout 必须大于 0")
        if not self.ssh_command:
            raise ProxyError("proxy.ssh_command 不能为空")
        if self.auto_start:
            if not self.ssh_target:
                raise ProxyError("proxy.auto_start 需要配置 proxy.ssh_target")
            if self.ssh_target.startswith("-") or "\n" in self.ssh_target:
                raise ProxyError("proxy.ssh_target 不是合法的 SSH 目标")
            if not _is_loopback(self.socks.host):
                raise ProxyError("proxy.auto_start 只支持本机回环地址上的 SOCKS5 代理")

    @property
    def safe_url(self) -> str:
        return self.socks.safe_url

    def should_proxy(self, host: str) -> bool:
        normalized = host.strip().lower().rstrip(".")
        if not normalized:
            return False
        if not self.hosts:
            return True
        for pattern in self.hosts:
            candidate = pattern.strip().lower().rstrip(".")
            if candidate == "*":
                return True
            if candidate.startswith("*."):
                suffix = candidate[2:]
                if normalized == suffix or normalized.endswith(f".{suffix}"):
                    return True
            elif normalized == candidate:
                return True
        return False


def parse_proxy_url(value: str) -> Socks5Proxy:
    """Parse a socks5:// or socks5h:// URL into an endpoint."""

    text = value.strip()
    if not text:
        raise ProxyError("代理 URL 不能为空")
    try:
        parsed = urlsplit(text)
        port = parsed.port or 1080
    except ValueError as exc:
        raise ProxyError(f"代理 URL 端口无效: {exc}") from exc
    if parsed.scheme.lower() not in {"socks5", "socks5h"}:
        raise ProxyError("代理 URL 只支持 socks5:// 或 socks5h://")
    if parsed.hostname is None:
        raise ProxyError("代理 URL 缺少 host")
    if parsed.path or parsed.query or parsed.fragment:
        raise ProxyError("代理 URL 不能包含 path、query 或 fragment")
    username = unquote(parsed.username) if parsed.username is not None else None
    password = unquote(parsed.password) if parsed.password is not None else None
    return Socks5Proxy(
        host=parsed.hostname,
        port=port,
        username=username,
        password=password,
    )


def parse_proxy_settings(
    section: Mapping[str, Any],
    *,
    environ: Mapping[str, str] | None = None,
) -> ProxySettings | None:
    """Build proxy settings from [proxy] and .env/env toggles."""

    if "enabled" in section or "url" in section:
        raise ProxyError(
            "proxy.enabled/proxy.url 已迁移到 .env："
            "请设置 TECH_RADAR_PROXY_ENABLED / TECH_RADAR_PROXY_URL"
        )

    env = os.environ if environ is None else environ
    enabled_raw = env.get("TECH_RADAR_PROXY_ENABLED")
    legacy_url = env.get("TECH_RADAR_PROXY")
    url = env.get("TECH_RADAR_PROXY_URL") or DEFAULT_PROXY_URL
    if enabled_raw is None:
        if legacy_url is None or legacy_url.strip().lower() in _PROXY_OFF_VALUES:
            enabled = False
        else:
            enabled = True
            url = env.get("TECH_RADAR_PROXY_URL") or legacy_url
    else:
        enabled = _bool_value(enabled_raw, "TECH_RADAR_PROXY_ENABLED")
    if not enabled:
        return None

    socks = parse_proxy_url(url)

    host_value = env.get("TECH_RADAR_PROXY_HOSTS")
    if host_value is not None and host_value.strip():
        hosts = tuple(part.strip() for part in host_value.split(",") if part.strip())
    else:
        raw_hosts = section.get("hosts", list(DEFAULT_PROXY_HOSTS))
        if not isinstance(raw_hosts, list) or not all(isinstance(item, str) for item in raw_hosts):
            raise ProxyError("proxy.hosts 必须是字符串数组")
        hosts = tuple(item.strip() for item in raw_hosts if item.strip())

    auto_start = _bool_value(section.get("auto_start", False), "proxy.auto_start")
    if "TECH_RADAR_PROXY_AUTO_START" in env:
        auto_start = _bool_value(env["TECH_RADAR_PROXY_AUTO_START"], "TECH_RADAR_PROXY_AUTO_START")

    ssh_target = env.get("TECH_RADAR_SSH_TARGET") or str(section.get("ssh_target", ""))
    ssh_command = str(section.get("ssh_command", "ssh"))
    raw_options = section.get("ssh_options", list(DEFAULT_SSH_OPTIONS))
    if not isinstance(raw_options, list) or not all(isinstance(item, str) for item in raw_options):
        raise ProxyError("proxy.ssh_options 必须是字符串数组")
    ssh_options = tuple(raw_options)
    startup_timeout = _float_value(
        section.get("startup_timeout", DEFAULT_STARTUP_TIMEOUT),
        "proxy.startup_timeout",
    )
    return ProxySettings(
        socks=socks,
        hosts=hosts,
        auto_start=auto_start,
        ssh_target=ssh_target,
        ssh_command=ssh_command,
        ssh_options=ssh_options,
        startup_timeout=startup_timeout,
    )


def build_ssh_argv(proxy: ProxySettings) -> tuple[str, ...]:
    if not proxy.ssh_target:
        raise ProxyError("proxy.auto_start 需要配置 proxy.ssh_target")
    forward = _forward_spec(proxy.socks.host, proxy.socks.port)
    return (
        proxy.ssh_command,
        "-C",
        "-N",
        "-D",
        forward,
        *proxy.ssh_options,
        proxy.ssh_target,
    )


class SshTunnel:
    """Own and clean up a foreground ssh -D process when needed."""

    def __init__(
        self,
        proxy: ProxySettings,
        *,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._proxy = proxy
        self._sleep = sleep
        self._clock = clock
        self._process: subprocess.Popen[bytes] | None = None
        self._owned = False

    @property
    def owned(self) -> bool:
        return self._owned

    def start(self) -> bool:
        if self._owned:
            return True
        if self._port_open():
            self._verify_existing()
            return False
        argv = build_ssh_argv(self._proxy)
        try:
            self._process = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as exc:
            raise ProxyError(f"无法启动 SSH 代理隧道: {exc}") from exc
        self._owned = True
        try:
            self._wait_until_ready()
        except ProxyError:
            stderr = self._shutdown()
            detail = f": {stderr}" if stderr else ""
            raise ProxyError(f"SSH 代理隧道启动失败{detail}") from None
        return True

    def close(self) -> None:
        self._shutdown()

    def __enter__(self) -> SshTunnel:
        self.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _port_open(self) -> bool:
        return _can_connect(
            self._proxy.socks.host,
            self._proxy.socks.port,
            timeout=min(0.5, self._proxy.startup_timeout),
        )

    def _verify_existing(self) -> None:
        try:
            self._proxy.socks.probe(timeout=min(5.0, self._proxy.startup_timeout))
        except ProxyError as exc:
            raise ProxyError(
                f"端口 {self._proxy.socks.host}:{self._proxy.socks.port} 已被占用，"
                f"但不是可用的 SOCKS5 代理: {exc}"
            ) from exc

    def _wait_until_ready(self) -> None:
        deadline = self._clock() + self._proxy.startup_timeout
        last_error: ProxyError | None = None
        while self._clock() < deadline:
            process = self._process
            if process is not None and process.poll() is not None:
                raise ProxyError("SSH 进程提前退出")
            if self._port_open():
                try:
                    self._proxy.socks.probe(timeout=min(5.0, self._proxy.startup_timeout))
                    return
                except ProxyError as exc:
                    last_error = exc
            self._sleep(0.1)
        if last_error is not None:
            raise ProxyError(f"代理未就绪: {last_error}")
        raise ProxyError("等待 SOCKS5 代理就绪超时")

    def _shutdown(self) -> str:
        process = self._process
        self._process = None
        self._owned = False
        if process is None:
            return ""
        if process.poll() is None:
            _terminate(process)
        try:
            _, stderr = process.communicate(timeout=5.0)
        except subprocess.TimeoutExpired:
            process.kill()
            _, stderr = process.communicate()
        return stderr.decode("utf-8", errors="replace").strip()[:500] if stderr else ""


def _open_tcp(
    host: str,
    port: int,
    *,
    timeout: float | None,
    source_address: tuple[str, int] | None,
) -> socket.socket:
    try:
        sock = socket.create_connection(
            (host, port),
            timeout=timeout,
            source_address=source_address,
        )
    except OSError as exc:
        raise ProxyError(f"无法连接 SOCKS5 代理 {host}:{port}: {exc}") from exc
    sock.settimeout(timeout)
    return sock


def _send(sock: socket.socket, payload: bytes, stage: str) -> None:
    try:
        sock.sendall(payload)
    except OSError as exc:
        raise ProxyError(f"SOCKS5 {stage} 发送失败: {exc}") from exc


def _read_exact(sock: socket.socket, size: int, stage: str) -> bytes:
    chunks: list[bytes] = []
    remaining = size
    while remaining:
        try:
            chunk = sock.recv(remaining)
        except OSError as exc:
            raise ProxyError(f"SOCKS5 {stage} 读取失败: {exc}") from exc
        if not chunk:
            raise ProxyError(f"SOCKS5 代理在 {stage} 阶段提前关闭连接")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _encode_target(host: str) -> bytes:
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        encoded = host.encode("idna")
        if len(encoded) > 255:
            raise ProxyError("SOCKS5 目标 host 超过 255 字节") from None
        return b"\x03" + bytes([len(encoded)]) + encoded
    if address.version == 4:
        return b"\x01" + address.packed
    return b"\x04" + address.packed


def _consume_reply_address(sock: socket.socket, address_type: int) -> None:
    if address_type == 1:
        _read_exact(sock, 4, "reply address")
    elif address_type == 4:
        _read_exact(sock, 16, "reply address")
    elif address_type == 3:
        length = _read_exact(sock, 1, "reply address length")[0]
        _read_exact(sock, length, "reply address")
    else:
        raise ProxyError(f"SOCKS5 代理返回不支持的地址类型: {address_type}")


def _reply_message(code: int) -> str:
    messages = {
        1: "general SOCKS server failure",
        2: "connection not allowed by ruleset",
        3: "network unreachable",
        4: "host unreachable",
        5: "connection refused",
        6: "TTL expired",
        7: "command not supported",
        8: "address type not supported",
    }
    return f"{messages.get(code, 'unknown error')} (code {code})"


def _forward_spec(host: str, port: int) -> str:
    if ":" in host:
        return f"[{host}]:{port}"
    return f"{host}:{port}"


def _is_loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _can_connect(host: str, port: int, *, timeout: float) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _terminate(process: subprocess.Popen[bytes]) -> None:
    if hasattr(os, "killpg"):
        try:
            os.killpg(process.pid, signal.SIGTERM)
            return
        except OSError:
            pass
    with contextlib.suppress(OSError):
        process.terminate()


def _bool_value(value: object, name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off"}:
            return False
    raise ProxyError(f"{name} 必须是布尔值")


def _float_value(value: object, name: str) -> float:
    try:
        result = float(str(value))
    except (TypeError, ValueError) as exc:
        raise ProxyError(f"{name} 必须是数字") from exc
    return result
