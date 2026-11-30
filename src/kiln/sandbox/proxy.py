"""Host-side egress proxy: the sandbox's only way out to the network.

The sandbox has no network of its own. Inside it, a small bridge forwards
connections to a Unix socket that this proxy listens on. The proxy accepts only
HTTPS ``CONNECT host:port`` requests for hosts on the allowlist, and records
every allowed and denied destination.

Allowlist entries:
- ``api.anthropic.com``: that host, port 443
- ``*.example.com``: any subdomain of example.com, port 443
- ``host:8443``: that host and port
- ``*``: any public host on port 443 (for agents allowed on the internet)
- ``127.0.0.1:9000``: an IP literal, matched exactly. Names that resolve to
  private, loopback or link-local addresses are refused unless listed as IPs, so
  a public name can't be used to reach the local network.
"""

from __future__ import annotations

import contextlib
import ipaddress
import selectors
import socket
import socketserver
import threading
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

_MAX_HEAD = 8192
_CONNECT_TIMEOUT = 10.0
_IDLE_TIMEOUT = 600.0


@dataclass
class NetLog:
    allowed: dict[str, int] = field(default_factory=dict)  # "host:port" -> connections
    denied: list[str] = field(default_factory=list)  # "host:port (reason)"
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def allow(self, dest: str) -> None:
        with self._lock:
            self.allowed[dest] = self.allowed.get(dest, 0) + 1

    def deny(self, what: str) -> None:
        with self._lock:
            if len(self.denied) < 1000:
                self.denied.append(what)


@dataclass(frozen=True)
class _Rule:
    host: str
    port: int
    wildcard: bool
    ip_literal: bool


def _parse_rule(entry: str) -> _Rule:
    entry = entry.strip().lower()
    if entry == "*":
        return _Rule("*", 443, True, False)
    host, _, port_s = entry.rpartition(":") if entry.count(":") == 1 else (entry, "", "")
    port = int(port_s) if port_s else 443
    wildcard = host.startswith("*.")
    if wildcard:
        host = host[2:]
    try:
        ipaddress.ip_address(host)
        ip_literal = True
    except ValueError:
        ip_literal = False
    if not host:
        raise ValueError(f"bad allowlist entry: {entry!r}")
    return _Rule(host, port, wildcard, ip_literal)


class Allowlist:
    def __init__(self, entries: Iterable[str]) -> None:
        self.rules = [_parse_rule(e) for e in entries]

    def match(self, host: str, port: int) -> _Rule | None:
        host = host.lower().rstrip(".")
        for r in self.rules:
            if r.port != port:
                continue
            if r.host == "*":
                return r
            if r.wildcard:
                if host.endswith("." + r.host):
                    return r
            elif r.host == host:
                return r
        return None


def _is_internal(addr: str) -> bool:
    ip = ipaddress.ip_address(addr)
    return ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast


def _resolve_public(host: str, port: int) -> tuple[str, int] | None:
    """First address for ``host`` that isn't internal, or None."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        return None
    for _family, _type, _proto, _name, sockaddr in infos:
        addr = str(sockaddr[0])
        if not _is_internal(addr):
            return addr, port
    return None


def _pump(a: socket.socket, b: socket.socket) -> None:
    sel = selectors.DefaultSelector()
    sel.register(a, selectors.EVENT_READ, b)
    sel.register(b, selectors.EVENT_READ, a)
    try:
        while True:
            events = sel.select(timeout=_IDLE_TIMEOUT)
            if not events:
                return
            for key, _ in events:
                src: socket.socket = key.fileobj  # type: ignore[assignment]
                dst: socket.socket = key.data
                data = src.recv(65536)
                if not data:
                    return
                dst.sendall(data)
    except OSError:
        return
    finally:
        sel.close()


class _Handler(socketserver.BaseRequestHandler):
    server: EgressProxy

    def handle(self) -> None:
        conn: socket.socket = self.request
        conn.settimeout(_CONNECT_TIMEOUT)
        head = b""
        try:
            while b"\r\n\r\n" not in head:
                chunk = conn.recv(1024)
                if not chunk:
                    return
                head += chunk
                if len(head) > _MAX_HEAD:
                    return self._reply(conn, 431, "Request Header Fields Too Large")
        except OSError:
            return
        line = head.split(b"\r\n", 1)[0].decode("latin-1")
        parts = line.split()
        if len(parts) != 3:
            return self._reply(conn, 400, "Bad Request")
        method, target, _version = parts
        if method.upper() != "CONNECT":
            self.server.log.deny(f"{target} (plain {method}: only HTTPS CONNECT is allowed)")
            return self._reply(conn, 405, "Method Not Allowed")
        host, sep, port_s = target.rpartition(":")
        if not sep or not port_s.isdigit():
            return self._reply(conn, 400, "Bad Request")
        host, port = host.strip("[]"), int(port_s)
        dest = f"{host}:{port}"

        rule = self.server.allowlist.match(host, port)
        if rule is None:
            self.server.log.deny(f"{dest} (not on allowlist)")
            return self._reply(conn, 403, "Forbidden")
        address = (host, port) if rule.ip_literal else _resolve_public(host, port)
        if address is None:
            self.server.log.deny(f"{dest} (no public address)")
            return self._reply(conn, 403, "Forbidden")
        try:
            upstream = socket.create_connection(address, timeout=_CONNECT_TIMEOUT)
        except OSError:
            self.server.log.deny(f"{dest} (connect failed)")
            return self._reply(conn, 502, "Bad Gateway")
        self.server.log.allow(dest)
        with upstream:
            conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            rest = head.split(b"\r\n\r\n", 1)[1]
            if rest:
                upstream.sendall(rest)
            conn.settimeout(None)
            upstream.settimeout(None)
            _pump(conn, upstream)

    @staticmethod
    def _reply(conn: socket.socket, code: int, reason: str) -> None:
        with contextlib.suppress(OSError):
            conn.sendall(f"HTTP/1.1 {code} {reason}\r\nContent-Length: 0\r\n\r\n".encode())


class EgressProxy(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

    def __init__(self, socket_path: Path, allow: Iterable[str]) -> None:
        self.allowlist = Allowlist(allow)
        self.log = NetLog()
        self.socket_path = socket_path
        super().__init__(str(socket_path), _Handler)
        socket_path.chmod(0o600)
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self.shutdown()
        self.server_close()
        self.socket_path.unlink(missing_ok=True)

    def __enter__(self) -> EgressProxy:
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()
