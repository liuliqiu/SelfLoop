from __future__ import annotations

import select
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from scripts.tech_radar.http import HttpTransportError, UrllibHttpClient
from scripts.tech_radar.proxy import ProxySettings, Socks5Proxy


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        body = b"hello from origin"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        return


class _ForwardingSocksServer:
    def __init__(self) -> None:
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._socket.bind(("127.0.0.1", 0))
        self._socket.listen(1)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self.error: BaseException | None = None

    @property
    def port(self) -> int:
        return int(self._socket.getsockname()[1])

    def __enter__(self) -> _ForwardingSocksServer:
        self._thread.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._socket.close()
        self._thread.join(timeout=2)

    def _serve(self) -> None:
        try:
            client, _ = self._socket.accept()
            with client:
                client.settimeout(3)
                greeting = _recv_exact(client, 2)
                methods = _recv_exact(client, greeting[1])
                if 0 not in methods:
                    client.sendall(b"\x05\xff")
                    return
                client.sendall(b"\x05\x00")
                request = _recv_exact(client, 4)
                address_type = request[3]
                if address_type == 1:
                    host = socket.inet_ntoa(_recv_exact(client, 4))
                elif address_type == 3:
                    length = _recv_exact(client, 1)[0]
                    host = _recv_exact(client, length).decode()
                elif address_type == 4:
                    host = socket.inet_ntop(socket.AF_INET6, _recv_exact(client, 16))
                else:
                    client.sendall(b"\x05\x08\x00\x01" + b"\x00" * 6)
                    return
                port = int.from_bytes(_recv_exact(client, 2), "big")
                upstream = socket.create_connection((host, port), timeout=2)
                with upstream:
                    client.sendall(b"\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x00")
                    _relay(client, upstream)
        except (OSError, IndexError) as exc:
            self.error = exc

    def raise_if_failed(self) -> None:
        if self.error is not None:
            raise AssertionError(f"fake forwarding SOCKS server failed: {self.error}")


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


def _relay(client: socket.socket, upstream: socket.socket) -> None:
    sockets = [client, upstream]
    while True:
        readable, _, _ = select.select(sockets, [], [], 3)
        if not readable:
            return
        for source in readable:
            data = source.recv(4096)
            if not data:
                return
            target = upstream if source is client else client
            target.sendall(data)


def _origin_server() -> tuple[ThreadingHTTPServer, threading.Thread]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def test_http_client_uses_socks_proxy_for_matching_host() -> None:
    origin, origin_thread = _origin_server()
    try:
        with _ForwardingSocksServer() as socks:
            proxy = ProxySettings(
                socks=Socks5Proxy("127.0.0.1", socks.port),
                hosts=("127.0.0.1",),
            )
            client = UrllibHttpClient(timeout_seconds=2, retries=0, proxy=proxy)
            response = client.request(
                "GET",
                f"http://127.0.0.1:{origin.server_port}/hello",
            )
            assert response.status == 200
            assert response.body == b"hello from origin"
            socks.raise_if_failed()
    finally:
        origin.shutdown()
        origin.server_close()
        origin_thread.join(timeout=2)


def test_http_client_uses_direct_connection_for_non_matching_host() -> None:
    origin, origin_thread = _origin_server()
    try:
        proxy = ProxySettings(
            socks=Socks5Proxy("127.0.0.1", 1),
            hosts=("github.com",),
        )
        client = UrllibHttpClient(timeout_seconds=2, retries=0, proxy=proxy)
        response = client.request(
            "GET",
            f"http://127.0.0.1:{origin.server_port}/direct",
        )
        assert response.status == 200
        assert response.body == b"hello from origin"
    finally:
        origin.shutdown()
        origin.server_close()
        origin_thread.join(timeout=2)


def test_http_client_reports_proxy_endpoint_on_failure() -> None:
    placeholder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    placeholder.bind(("127.0.0.1", 0))
    port = int(placeholder.getsockname()[1])
    placeholder.close()
    proxy = ProxySettings(
        socks=Socks5Proxy("127.0.0.1", port),
        hosts=("127.0.0.1",),
    )
    client = UrllibHttpClient(timeout_seconds=0.5, retries=0, proxy=proxy)
    with pytest.raises(HttpTransportError, match=f"代理 127.0.0.1:{port}"):
        client.request("GET", "http://127.0.0.1:9/never")
