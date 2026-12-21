from __future__ import annotations

import socket
import threading

import pytest
import scripts.tech_radar.proxy as proxy_module
from scripts.tech_radar.proxy import (
    ProxyError,
    ProxySettings,
    Socks5Proxy,
    SshTunnel,
    build_ssh_argv,
    parse_proxy_url,
)


class FakeSocksServer:
    def __init__(
        self,
        *,
        auth: str = "none",
        reply: int = 0,
        selected_method: int | None = None,
        username: str = "user",
        password: str = "pass",
    ) -> None:
        self.auth = auth
        self.reply = reply
        self.selected_method = selected_method
        self.username = username
        self.password = password
        self.received_username = ""
        self.received_password = ""
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._socket.bind(("127.0.0.1", 0))
        self._socket.listen(1)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self.error: BaseException | None = None

    @property
    def port(self) -> int:
        return int(self._socket.getsockname()[1])

    def __enter__(self) -> FakeSocksServer:
        self._thread.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._socket.close()
        self._thread.join(timeout=2)

    def _serve(self) -> None:
        try:
            conn, _ = self._socket.accept()
            with conn:
                conn.settimeout(2)
                greeting = _recv_exact(conn, 2)
                methods = _recv_exact(conn, greeting[1])
                if self.selected_method is not None:
                    method = self.selected_method
                elif self.auth == "none":
                    method = 0 if 0 in methods else 0xFF
                else:
                    method = 2 if 2 in methods else 0xFF
                conn.sendall(bytes([5, method]))
                if method == 0xFF:
                    return
                if method == 2:
                    _recv_exact(conn, 1)
                    user = _recv_exact(conn, _recv_exact(conn, 1)[0]).decode()
                    password_length = _recv_exact(conn, 1)[0]
                    password = _recv_exact(conn, password_length).decode()
                    self.received_username = user
                    self.received_password = password
                    if self.auth == "fail" or user != self.username or password != self.password:
                        conn.sendall(b"\x01\x01")
                        return
                    conn.sendall(b"\x01\x00")
                request = _recv_exact(conn, 4)
                atyp = request[3]
                if atyp == 1:
                    _recv_exact(conn, 4)
                elif atyp == 3:
                    _recv_exact(conn, _recv_exact(conn, 1)[0])
                elif atyp == 4:
                    _recv_exact(conn, 16)
                else:
                    return
                _recv_exact(conn, 2)
                if self.reply != 0:
                    conn.sendall(bytes([5, self.reply, 0, 1]) + b"\x00" * 6)
                    return
                conn.sendall(b"\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x00")
                while True:
                    data = conn.recv(1024)
                    if not data:
                        return
                    conn.sendall(data)
        except (OSError, IndexError) as exc:
            self.error = exc

    def raise_if_failed(self) -> None:
        if self.error is not None:
            raise AssertionError(f"fake SOCKS server failed: {self.error}")


def _recv_exact(conn: socket.socket, size: int) -> bytes:
    chunks: list[bytes] = []
    remaining = size
    while remaining:
        chunk = conn.recv(remaining)
        if not chunk:
            raise OSError("connection closed")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def test_parse_proxy_url_and_safe_url() -> None:
    proxy = parse_proxy_url("socks5h://user:p%40ss@127.0.0.1:1081")
    assert proxy.host == "127.0.0.1"
    assert proxy.port == 1081
    assert proxy.username == "user"
    assert proxy.password == "p@ss"
    assert proxy.safe_url == "socks5h://127.0.0.1:1081"
    assert "p@ss" not in repr(proxy)


def test_parse_proxy_url_rejects_invalid_values() -> None:
    with pytest.raises(ProxyError):
        parse_proxy_url("http://127.0.0.1:1081")
    with pytest.raises(ProxyError):
        parse_proxy_url("socks5h://127.0.0.1:99999")
    with pytest.raises(ProxyError):
        parse_proxy_url("socks5h://127.0.0.1:1081/path")


def test_should_proxy_matches_exact_and_wildcard_hosts() -> None:
    proxy = ProxySettings(
        socks=Socks5Proxy("127.0.0.1", 1081),
        hosts=("github.com", "*.github.com", "*.githubusercontent.com"),
    )
    assert proxy.should_proxy("github.com")
    assert proxy.should_proxy("api.github.com")
    assert proxy.should_proxy("raw.githubusercontent.com")
    assert proxy.should_proxy("GitHub.com.")
    assert not proxy.should_proxy("juejin.cn")
    assert not proxy.should_proxy("example.com")


def test_should_proxy_empty_hosts_means_all() -> None:
    proxy = ProxySettings(socks=Socks5Proxy("127.0.0.1", 1081), hosts=())
    assert proxy.should_proxy("anything.example")


def test_socks5_no_auth_round_trip() -> None:
    with FakeSocksServer() as server:
        proxy = Socks5Proxy("127.0.0.1", server.port)
        sock = proxy.connect("github.com", 443, timeout=2)
        try:
            sock.sendall(b"ping")
            assert sock.recv(4) == b"ping"
        finally:
            sock.close()
        server.raise_if_failed()


def test_socks5_auth_round_trip() -> None:
    with FakeSocksServer(auth="required") as server:
        proxy = Socks5Proxy("127.0.0.1", server.port, "user", "pass")
        sock = proxy.connect("github.com", 443, timeout=2)
        sock.close()
        server.raise_if_failed()
        assert server.received_username == "user"
        assert server.received_password == "pass"


def test_socks5_auth_failure_is_reported() -> None:
    with FakeSocksServer(auth="fail") as server:
        proxy = Socks5Proxy("127.0.0.1", server.port, "user", "wrong")
        with pytest.raises(ProxyError, match="认证失败"):
            proxy.connect("github.com", 443, timeout=2)


def test_socks5_rejected_method_is_reported() -> None:
    with FakeSocksServer(selected_method=0xFF) as server:
        proxy = Socks5Proxy("127.0.0.1", server.port)
        with pytest.raises(ProxyError, match="认证方式"):
            proxy.connect("github.com", 443, timeout=2)


def test_socks5_reply_error_is_reported() -> None:
    with FakeSocksServer(reply=5) as server:
        proxy = Socks5Proxy("127.0.0.1", server.port)
        with pytest.raises(ProxyError, match="connection refused"):
            proxy.connect("github.com", 443, timeout=2)


def test_socks5_unreachable_proxy_is_reported() -> None:
    placeholder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    placeholder.bind(("127.0.0.1", 0))
    port = int(placeholder.getsockname()[1])
    placeholder.close()
    proxy = Socks5Proxy("127.0.0.1", port)
    with pytest.raises(ProxyError, match="无法连接"):
        proxy.connect("github.com", 443, timeout=0.5)


def test_build_ssh_argv_uses_loopback_forward_and_target() -> None:
    proxy = ProxySettings(
        socks=Socks5Proxy("127.0.0.1", 1081),
        auto_start=True,
        ssh_target="omar@example.com",
        ssh_options=("-o", "BatchMode=yes"),
    )
    assert build_ssh_argv(proxy) == (
        "ssh",
        "-C",
        "-N",
        "-D",
        "127.0.0.1:1081",
        "-o",
        "BatchMode=yes",
        "omar@example.com",
    )


def test_tunnel_reuses_existing_socks(monkeypatch: pytest.MonkeyPatch) -> None:
    proxy = ProxySettings(
        socks=Socks5Proxy("127.0.0.1", 1081),
        auto_start=True,
        ssh_target="omar@example.com",
    )
    monkeypatch.setattr(proxy_module, "_can_connect", lambda *args, **kwargs: True)
    monkeypatch.setattr(Socks5Proxy, "probe", lambda self, **kwargs: None)
    tunnel = SshTunnel(proxy)
    assert tunnel.start() is False
    assert tunnel.owned is False
    tunnel.close()


def test_tunnel_starts_and_cleans_up(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeProcess:
        pid = 1234

        def poll(self) -> int | None:
            return None

        def communicate(self, timeout: float | None = None) -> tuple[bytes, bytes]:
            return b"", b""

        def kill(self) -> None:
            raise AssertionError("should not kill")

    created: list[tuple[str, ...]] = []

    def fake_popen(argv: tuple[str, ...], **kwargs: object) -> FakeProcess:
        created.append(argv)
        return FakeProcess()

    states = iter([False, True])
    monkeypatch.setattr(proxy_module, "_can_connect", lambda *args, **kwargs: next(states))
    monkeypatch.setattr(proxy_module.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(proxy_module, "_terminate", lambda process: None)
    monkeypatch.setattr(Socks5Proxy, "probe", lambda self, **kwargs: None)
    proxy = ProxySettings(
        socks=Socks5Proxy("127.0.0.1", 1081),
        auto_start=True,
        ssh_target="omar@example.com",
    )
    tunnel = SshTunnel(proxy, sleep=lambda seconds: None)
    assert tunnel.start() is True
    assert tunnel.owned is True
    assert created
    tunnel.close()
    assert tunnel.owned is False


def test_tunnel_start_failure_includes_stderr(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeProcess:
        pid = 1234

        def poll(self) -> int:
            return 1

        def communicate(self, timeout: float | None = None) -> tuple[bytes, bytes]:
            return b"", b"Permission denied (publickey)."

        def kill(self) -> None:
            raise AssertionError("should not kill")

    monkeypatch.setattr(proxy_module, "_can_connect", lambda *args, **kwargs: False)
    monkeypatch.setattr(proxy_module.subprocess, "Popen", lambda *args, **kwargs: FakeProcess())
    proxy = ProxySettings(
        socks=Socks5Proxy("127.0.0.1", 1081),
        auto_start=True,
        ssh_target="omar@example.com",
    )
    tunnel = SshTunnel(proxy, sleep=lambda seconds: None)
    with pytest.raises(ProxyError, match="Permission denied"):
        tunnel.start()


def test_tunnel_rejects_non_socks_listener(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(proxy_module, "_can_connect", lambda *args, **kwargs: True)

    def fail_probe(self: Socks5Proxy, **kwargs: object) -> None:
        raise ProxyError("bad protocol")

    monkeypatch.setattr(Socks5Proxy, "probe", fail_probe)
    proxy = ProxySettings(
        socks=Socks5Proxy("127.0.0.1", 1081),
        auto_start=True,
        ssh_target="omar@example.com",
    )
    with pytest.raises(ProxyError, match="不是可用的 SOCKS5"):
        SshTunnel(proxy).start()


def test_proxy_settings_validation() -> None:
    with pytest.raises(ProxyError):
        ProxySettings(
            socks=Socks5Proxy("127.0.0.1", 1081),
            auto_start=True,
            ssh_target="",
        )
    with pytest.raises(ProxyError):
        ProxySettings(
            socks=Socks5Proxy("example.com", 1081),
            auto_start=True,
            ssh_target="omar@example.com",
        )
    with pytest.raises(ProxyError):
        ProxySettings(
            socks=Socks5Proxy("127.0.0.1", 1081),
            auto_start=True,
            ssh_target="-oProxyCommand=bad",
        )
