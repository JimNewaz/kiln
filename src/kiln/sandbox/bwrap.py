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
from kiln.sandbox.deps import Shares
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
        share_from: Path | None = None,
        shares: Shares | None = None,
    ) -> None:
        self.allow_hosts = list(allow_hosts)
        self.credentials = credentials
        self.ro_binds = [Path(p) for p in ro_binds]
        self.rw_binds = [Path(p) for p in rw_binds]
        self.proxy_port = proxy_port
        self.bwrap = bwrap
        # The main checkout whose installed dependencies (node_modules, venvs) a job's
        # fresh checkout should see; see kiln.sandbox.deps.
        self.share_from = share_from.resolve() if share_from else None
        self.shares = shares or Shares()
        self._overlay_ok: bool | None = None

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

    def overlay_supported(self) -> bool:
        """Whether bwrap can give a throwaway writable layer (overlayfs in user namespaces)."""
        if self._overlay_ok is None:
            # Paths are inside the probe's own empty sandbox, not the host's /tmp.
            probe = [self.bwrap, "--unshare-all", "--die-with-parent", *self._system_binds(),
                     "--tmpfs", "/tmp", "--overlay-src", "/usr", "--tmp-overlay",  # noqa: S108
                     "/tmp/probe", "true"]  # fmt: skip  # noqa: S108
            try:
                out = subprocess.run(probe, capture_output=True, timeout=30, check=False)
                self._overlay_ok = out.returncode == 0
            except (OSError, subprocess.TimeoutExpired):
                self._overlay_ok = False
        return self._overlay_ok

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
        a += self._share_args(workdir)
        if self.credentials == "subscription":
            a += ["--ro-bind", str(login), str(login)]
        a += ["--ro-bind", str(BRIDGE), "/kiln/bridge.py", "--bind", str(net_dir), "/kiln/net"]
        if key_fd is not None:
            a += ["--file", str(key_fd), "/kiln/api_key"]
        env = {
            "HOME": str(home),
            "PATH": ":".join([*self.shares.path, "/usr/local/bin", "/usr/bin", "/bin"]),
            "LANG": "C.UTF-8",
            "TERM": "dumb",
            "HTTPS_PROXY": proxy_url,
            "HTTP_PROXY": proxy_url,
            "https_proxy": proxy_url,
            "http_proxy": proxy_url,
            "NO_PROXY": "localhost,127.0.0.1",
            "no_proxy": "localhost,127.0.0.1",
            # No update checks, audits or funding pings from npm: they'd only be blocked.
            "npm_config_update_notifier": "false",
            "npm_config_audit": "false",
            "npm_config_fund": "false",
            "NO_UPDATE_NOTIFIER": "1",
            "CI": "1",  # tools stay non-interactive (no watch mode, no prompts)
        }
        for k, v in env.items():
            a += ["--setenv", k, v]
        a += ["--chdir", str(workdir), "--"]
        return a

    def _share_args(self, workdir: Path) -> list[str]:
        a: list[str] = []
        for p in self.shares.ro_binds:
            if p.exists():
                a += ["--ro-bind", str(p), str(p)]
        src_root = self.share_from
        if src_root is None:
            return a
        same = workdir == src_root
        for rel in self.shares.venvs:
            src = src_root / rel
            if src.is_dir() and not same:  # same path as on the host: venvs hold absolute paths
                a += ["--ro-bind", str(src), str(src)]
        for rel in self.shares.overlays:
            src, dest = src_root / rel, workdir / rel
            # An empty folder is a mount point left by an earlier run; one with content
            # means the checkout has its own copy.
            if not src.is_dir() or same or (dest.is_dir() and any(dest.iterdir())):
                continue
            if self.overlay_supported():
                a += ["--overlay-src", str(src), "--tmp-overlay", str(dest)]
            else:
                a += ["--ro-bind", str(src), str(dest)]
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
