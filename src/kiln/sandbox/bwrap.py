"""bubblewrap sandbox (Linux).

What the agent sees:
- ``/usr`` and ``/etc`` read-only, a fresh ``/tmp``, ``/proc`` and ``/dev``.
- An empty home folder (same path as the real one, but nothing in it), plus:
  - the agent binary, read-only;
  - with ``credentials="subscription"``: only the Claude login file, read-only;
  - the work folder, read-write;
  - any extra ``ro_binds`` / ``rw_binds`` Kiln adds (for example a repo's .git).
- No environment from the host: it's cleared, then set to a known minimum.
- No network of its own (``--unshare-all``). The only way out is the bridge to
  the host-side egress proxy, which allows only the configured hosts.
- New PID, IPC and UTS namespaces; it dies with Kiln (``--die-with-parent``).

With ``credentials="api_key"``, the key is passed through a file descriptor
(``--file``), never on a command line, and exported only to the agent.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

from kiln.sandbox.base import SandboxError, SandboxSession
from kiln.sandbox.proxy import EgressProxy

BRIDGE = Path(__file__).with_name("bridge.py")
PYTHON = "/usr/bin/python3"
Credentials = Literal["subscription", "api_key", "none"]
API_KEY_ENV = "KILN_ANTHROPIC_API_KEY"


def claude_login_file(home: Path) -> Path:
    return home / ".claude" / ".credentials.json"


class BwrapSandbox:
    name = "bwrap"

    def __init__(
        self,
        allow_hosts: Iterable[str],
        *,
        credentials: Credentials = "subscription",
        ro_binds: Iterable[Path] = (),
        rw_binds: Iterable[Path] = (),
        proxy_port: int = 3128,
        bwrap: str = "bwrap",
    ) -> None:
        self.allow_hosts = list(allow_hosts)
        self.credentials = credentials
        self.ro_binds = [Path(p) for p in ro_binds]
        self.rw_binds = [Path(p) for p in rw_binds]
        self.proxy_port = proxy_port
        self.bwrap = bwrap

    def available(self) -> tuple[bool, str]:
        exe = shutil.which(self.bwrap)
        if exe is None:
            return False, "bwrap not found (install bubblewrap)"
        if not Path(PYTHON).exists():
            return False, f"{PYTHON} not found (needed inside the sandbox)"
        probe = [exe, "--unshare-all", "--die-with-parent", *self._system_binds(), "true"]
        try:
            out = subprocess.run(probe, capture_output=True, text=True, timeout=30, check=False)
        except (OSError, subprocess.TimeoutExpired) as e:
            return False, f"bwrap failed to start: {e}"
        if out.returncode != 0:
            hint = " (unprivileged user namespaces may be disabled)" if out.stderr else ""
            return False, f"bwrap can't create a sandbox: {out.stderr.strip()}{hint}"
        return True, exe

    @staticmethod
    def _system_binds() -> list[str]:
        args = ["--ro-bind", "/usr", "/usr"]
        for name in ("bin", "lib", "lib64", "sbin"):
            p = Path("/") / name
            if p.is_symlink():
                args += ["--symlink", os.readlink(p), str(p)]
            elif p.is_dir():
                args += ["--ro-bind", str(p), str(p)]
        return args

    @contextmanager
    def session(self, workdir: Path) -> Iterator[SandboxSession]:
        ok, why = self.available()
        if not ok:
            raise SandboxError(why)
        workdir = workdir.resolve()
        home = Path.home().resolve()
        login = claude_login_file(home)
        if self.credentials == "subscription" and not login.is_file():
            raise SandboxError(f"no Claude login at {login}; run `claude` once to log in")
        key = os.environ.get(API_KEY_ENV, "") if self.credentials == "api_key" else ""
        if self.credentials == "api_key" and not key:
            raise SandboxError(f"credentials is api_key but {API_KEY_ENV} is not set")

        tmp = Path(tempfile.mkdtemp(prefix="kiln-sbx-"))
        tmp.chmod(0o700)
        net_dir = tmp / "net"
        net_dir.mkdir()
        key_fd: int | None = None
        try:
            with EgressProxy(net_dir / "proxy.sock", self.allow_hosts) as proxy:
                pass_fds: tuple[int, ...] = ()
                if key:
                    r, w = os.pipe()
                    os.write(w, key.encode())
                    os.close(w)
                    key_fd = r
                    pass_fds = (r,)
                prefix = self._argv(workdir, home, login, net_dir, key_fd)
                infix = [PYTHON, "-I", "/kiln/bridge.py", "/kiln/net/proxy.sock",
                         str(self.proxy_port)]  # fmt: skip
                if key_fd is not None:
                    infix += ["--key-file", "/kiln/api_key"]
                infix.append("--")
                session = _BwrapSession(
                    name=self.name, prefix=prefix, infix=infix, pass_fds=pass_fds, net=proxy.log
                )
                yield session
        finally:
            if key_fd is not None:
                with contextlib.suppress(OSError):
                    os.close(key_fd)
            shutil.rmtree(tmp, ignore_errors=True)

    def _argv(
        self, workdir: Path, home: Path, login: Path, net_dir: Path, key_fd: int | None
    ) -> list[str]:
        proxy_url = f"http://127.0.0.1:{self.proxy_port}"
        a = [
            self.bwrap,
            "--unshare-all",
            "--die-with-parent",
            "--new-session",
            "--clearenv",
            *self._system_binds(),
            "--ro-bind", "/etc", "/etc",
            "--proc", "/proc",
            "--dev", "/dev",
            "--tmpfs", "/tmp",  # noqa: S108 - a fresh, empty /tmp inside the sandbox
            "--tmpfs", str(home),
        ]  # fmt: skip
        for p in self.ro_binds:
            a += ["--ro-bind", str(p), str(p)]
        for p in self.rw_binds:
            a += ["--bind", str(p), str(p)]
        a += ["--bind", str(workdir), str(workdir)]
        if self.credentials == "subscription":
            a += ["--ro-bind", str(login), str(login)]
        a += ["--ro-bind", str(BRIDGE), "/kiln/bridge.py", "--bind", str(net_dir), "/kiln/net"]
        if key_fd is not None:
            a += ["--file", str(key_fd), "/kiln/api_key"]
        env = {
            "HOME": str(home),
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "LANG": "C.UTF-8",
            "TERM": "dumb",
            "HTTPS_PROXY": proxy_url,
            "HTTP_PROXY": proxy_url,
            "https_proxy": proxy_url,
            "http_proxy": proxy_url,
            "NO_PROXY": "localhost,127.0.0.1",
            "no_proxy": "localhost,127.0.0.1",
        }
        for k, v in env.items():
            a += ["--setenv", k, v]
        a += ["--chdir", str(workdir), "--"]
        return a


class _BwrapSession(SandboxSession):
    def wrap(self, argv: list[str]) -> list[str]:
        """Bind the agent's real binary read-only, then run it behind the bridge."""
        exe = shutil.which(argv[0])
        if exe is None:
            raise SandboxError(f"{argv[0]} not found on PATH")
        real = os.path.realpath(exe)
        # The binary has to be visible inside: add a read-only bind before "--".
        bind = ["--ro-bind", real, real]
        prefix = [*self.prefix[:-1], *bind, self.prefix[-1]]
        return [*prefix, *self.infix, real, *argv[1:]]
