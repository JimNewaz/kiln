from __future__ import annotations

import socket
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from kiln.sandbox.proxy import Allowlist, EgressProxy


@pytest.fixture
def echo_server() -> Iterator[int]:
    """A TCP server on 127.0.0.1 that echoes what it receives."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    port = srv.getsockname()[1]

    def serve() -> None:
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            with conn:
                while data := conn.recv(4096):
                    conn.sendall(data)

    threading.Thread(target=serve, daemon=True).start()
    yield port
    srv.close()


def _connect(sock_path: Path, target: str, payload: bytes = b"") -> tuple[str, bytes]:
    c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    c.settimeout(5)
    c.connect(str(sock_path))
    c.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode() + payload)
    head = b""
    while b"\r\n\r\n" not in head:
        chunk = c.recv(1024)
        if not chunk:
            break
        head += chunk
    status_line, _, rest = head.partition(b"\r\n")
    body = rest.split(b"\r\n\r\n", 1)[1] if b"\r\n\r\n" in rest else b""
    if status_line.startswith(b"HTTP/1.1 200") and payload:
        while len(body) < len(payload):
            body += c.recv(4096)
    c.close()
    return status_line.decode(), body


def test_allowlist_matching() -> None:
    a = Allowlist(["api.anthropic.com", "*.example.com", "host.dev:8443", "127.0.0.1:9000"])
    assert a.match("api.anthropic.com", 443)
    assert a.match("API.Anthropic.com.", 443)
    assert not a.match("api.anthropic.com", 80)
    assert not a.match("evil-api.anthropic.com", 443)
    assert a.match("a.b.example.com", 443)
    assert not a.match("example.com", 443)  # wildcard means subdomains only
    assert a.match("host.dev", 8443)
    rule = a.match("127.0.0.1", 9000)
    assert rule is not None and rule.ip_literal


def test_allowed_destination_tunnels(tmp_path: Path, echo_server: int) -> None:
    target = f"127.0.0.1:{echo_server}"
    with EgressProxy(tmp_path / "p.sock", [target]) as proxy:
        status, body = _connect(tmp_path / "p.sock", target, b"ping")
    assert status.startswith("HTTP/1.1 200")
    assert body == b"ping"
    assert proxy.log.allowed == {target: 1}
    assert proxy.log.denied == []


def test_unlisted_destination_denied(tmp_path: Path) -> None:
    with EgressProxy(tmp_path / "p.sock", ["api.anthropic.com"]) as proxy:
        status, _ = _connect(tmp_path / "p.sock", "evil.example.com:443")
    assert status.startswith("HTTP/1.1 403")
    assert proxy.log.denied == ["evil.example.com:443 (not on allowlist)"]


def test_names_resolving_to_internal_addresses_denied(tmp_path: Path, echo_server: int) -> None:
    # "localhost" is allowlisted by name, but resolves to loopback: refused.
    with EgressProxy(tmp_path / "p.sock", [f"localhost:{echo_server}"]) as proxy:
        status, _ = _connect(tmp_path / "p.sock", f"localhost:{echo_server}")
    assert status.startswith("HTTP/1.1 403")
    assert "no public address" in proxy.log.denied[0]


def test_plain_http_refused(tmp_path: Path) -> None:
    with EgressProxy(tmp_path / "p.sock", ["api.anthropic.com"]) as proxy:
        c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        c.settimeout(5)
        c.connect(str(tmp_path / "p.sock"))
        c.sendall(b"GET http://api.anthropic.com/ HTTP/1.1\r\n\r\n")
        reply = c.recv(1024)
        c.close()
    assert reply.startswith(b"HTTP/1.1 405")
    assert "only HTTPS CONNECT" in proxy.log.denied[0]


def test_socket_is_private(tmp_path: Path) -> None:
    with EgressProxy(tmp_path / "p.sock", []):
        assert oct((tmp_path / "p.sock").stat().st_mode & 0o777) == "0o600"
    assert not (tmp_path / "p.sock").exists()


@pytest.mark.parametrize("bad", ["", ":443", "*."])
def test_bad_allowlist_entries(bad: str) -> None:
    with pytest.raises(ValueError):
        Allowlist([bad])
