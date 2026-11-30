"""Escape attempts against the bwrap sandbox. Skipped where bwrap can't run."""

from __future__ import annotations

import json
import os
import shutil
import socket
import stat
import subprocess
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from kiln.adapters import AgentRequest, ClaudeAdapter
from kiln.sandbox import BwrapSandbox, SandboxError

_ok, _why = BwrapSandbox([]).available()
if not _ok and os.environ.get("KILN_REQUIRE_SANDBOX_TESTS") == "1":
    raise RuntimeError(f"sandbox tests are required here but bwrap is unavailable: {_why}")
pytestmark = pytest.mark.skipif(not _ok, reason=f"bwrap unavailable: {_why}")

FAKE = Path(__file__).with_name("fake_claude.py")


@pytest.fixture
def fake_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A home folder with a secret and a Claude login file in it."""
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "id_ed25519").write_text("PRIVATE KEY")
    (home / ".claude").mkdir()
    (home / ".claude" / ".credentials.json").write_text('{"token": "t"}')
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("KILN_TEST_SECRET", "s3cret")
    return home


@pytest.fixture
def workdir(tmp_path: Path) -> Path:
    d = tmp_path / "work"
    d.mkdir()
    return d


@pytest.fixture
def echo_server() -> Iterator[int]:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)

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
    yield srv.getsockname()[1]
    srv.close()


def run_inside(sandbox: BwrapSandbox, workdir: Path, script: str) -> tuple[int, str]:
    """Run a Python snippet inside the sandbox; return (exit code, stdout)."""
    with sandbox.session(workdir) as box:
        argv = box.wrap(["/usr/bin/python3", "-I", "-c", script])
        out = subprocess.run(
            argv, capture_output=True, text=True, timeout=60, pass_fds=box.pass_fds, check=False
        )
    return out.returncode, out.stdout + out.stderr


def test_workdir_is_writable(fake_home: Path, workdir: Path) -> None:
    code, out = run_inside(
        BwrapSandbox([]), workdir, "open('made-inside.txt','w').write('hi'); print('ok')"
    )
    assert code == 0, out
    assert (workdir / "made-inside.txt").read_text() == "hi"


def test_home_secrets_are_hidden(fake_home: Path, workdir: Path) -> None:
    code, out = run_inside(
        BwrapSandbox([]),
        workdir,
        f"import os; print(sorted(os.listdir({str(fake_home)!r})));"
        f"open({str(fake_home / '.ssh' / 'id_ed25519')!r})",
    )
    assert code != 0
    assert "['.claude']" in out  # only the login folder exists in the empty home
    assert "FileNotFoundError" in out
    assert "PRIVATE KEY" not in out


def test_login_file_is_read_only(fake_home: Path, workdir: Path) -> None:
    login = fake_home / ".claude" / ".credentials.json"
    code, out = run_inside(
        BwrapSandbox([]),
        workdir,
        f"print(open({str(login)!r}).read()); open({str(login)!r}, 'w').write('x')",
    )
    assert '{"token": "t"}' in out
    assert code != 0 and "Read-only file system" in out
    assert login.read_text() == '{"token": "t"}'


def test_no_login_mount_when_credentials_none(fake_home: Path, workdir: Path) -> None:
    code, out = run_inside(
        BwrapSandbox([], credentials="none"),
        workdir,
        f"import os; print(os.listdir({str(fake_home)!r}))",
    )
    assert code == 0 and out.strip() == "[]"


def test_host_environment_is_cleared(fake_home: Path, workdir: Path) -> None:
    code, out = run_inside(
        BwrapSandbox([]), workdir, "import os, json; print(json.dumps(dict(os.environ)))"
    )
    assert code == 0, out
    env = json.loads(out)
    assert "KILN_TEST_SECRET" not in env
    assert env["HOME"] == str(fake_home.resolve())
    assert env["HTTPS_PROXY"] == "http://127.0.0.1:3128"


def test_no_direct_network(fake_home: Path, workdir: Path) -> None:
    code, out = run_inside(
        BwrapSandbox(["1.1.1.1:443"]),
        workdir,
        "import socket; socket.create_connection(('1.1.1.1', 443), timeout=3)",
    )
    assert code != 0
    assert "OSError" in out or "unreachable" in out.lower()


def test_proxy_allows_listed_and_logs_denied(
    fake_home: Path, workdir: Path, echo_server: int
) -> None:
    allowed = f"127.0.0.1:{echo_server}"
    script = f"""
import socket
def tunnel(target):
    s = socket.create_connection(('127.0.0.1', 3128), timeout=5)
    s.sendall(f'CONNECT {{target}} HTTP/1.1\\r\\n\\r\\n'.encode())
    head = s.recv(1024).split(b'\\r\\n')[0].decode()
    if head.startswith('HTTP/1.1 200'):
        s.sendall(b'ping')
        head += ' ' + s.recv(1024).decode()
    print(head)
tunnel({allowed!r})
tunnel('evil.example.com:443')
"""
    sandbox = BwrapSandbox([allowed])
    with sandbox.session(workdir) as box:
        argv = box.wrap(["/usr/bin/python3", "-I", "-c", script])
        out = subprocess.run(argv, capture_output=True, text=True, timeout=60, check=False)
        net = box.net
    lines = out.stdout.strip().splitlines()
    assert lines[0].startswith("HTTP/1.1 200") and lines[0].endswith("ping"), out.stderr
    assert lines[1].startswith("HTTP/1.1 403")
    assert net.allowed == {allowed: 1}
    assert net.denied == ["evil.example.com:443 (not on allowlist)"]


def test_missing_login_refuses_to_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    with pytest.raises(SandboxError, match="no Claude login"), BwrapSandbox([]).session(tmp_path):
        pass


def test_api_key_reaches_agent_only_via_fd(
    fake_home: Path, workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KILN_ANTHROPIC_API_KEY", "sk-test-123")
    sandbox = BwrapSandbox([], credentials="api_key")
    with sandbox.session(workdir) as box:
        argv = box.wrap(
            ["/usr/bin/python3", "-I", "-c", "import os; print(os.environ['ANTHROPIC_API_KEY'])"]
        )
        assert "sk-test-123" not in " ".join(argv)
        out = subprocess.run(
            argv, capture_output=True, text=True, timeout=60, pass_fds=box.pass_fds, check=False
        )
    assert out.stdout.strip() == "sk-test-123", out.stderr


def test_adapter_runs_inside_sandbox(fake_home: Path, workdir: Path, tmp_path: Path) -> None:
    exe = tmp_path / "bin" / "claude"
    exe.parent.mkdir()
    shutil.copy(FAKE, exe)
    exe.write_text(exe.read_text().replace("#!/usr/bin/env python3", "#!/usr/bin/python3", 1))
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)

    r = ClaudeAdapter(str(exe), sandbox=BwrapSandbox(["api.anthropic.com"])).run(
        AgentRequest(prompt="hello", cwd=workdir, model="opus", timeout_s=60)
    )
    assert r.ok, r.error
    assert r.sandbox == "bwrap"
    assert r.text == "answer to: hello"


def test_kiln_run_inside_sandbox(fake_home: Path, tmp_path: Path, kiln_home: Path) -> None:
    """The coder and the checks both run in the sandbox; Kiln commits on the host."""
    from kiln import config as cfg
    from kiln import git
    from kiln.paths import RepoPaths
    from kiln.runner import run_task
    from kiln.state import Store, TaskState

    exe = tmp_path / "bin" / "claude"
    exe.parent.mkdir()
    exe.write_text(FAKE.read_text().replace("#!/usr/bin/env python3", "#!/usr/bin/python3", 1))
    exe.chmod(0o755)

    repo = tmp_path / "proj"
    repo.mkdir()
    sh = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    (repo / ".fake_mode").write_text("edit")
    subprocess.run([*sh, "add", "-A"], check=True)
    subprocess.run([*sh, "commit", "-q", "-m", "init"], check=True)

    paths = RepoPaths.for_repo(repo)
    paths.ensure()
    conf = cfg.KilnConfig.model_validate(
        # The second check proves checks are sandboxed: the host's ~/.ssh isn't there.
        {"checks": ["test -f HELLO.txt", f"test ! -e {fake_home}/.ssh/id_ed25519"]}
    )
    sandbox = BwrapSandbox(["api.anthropic.com"])
    with Store(paths.db) as store:
        t = store.add_task("Say hello")
        out = run_task(store, paths, conf, t.id, ClaudeAdapter(str(exe), sandbox=sandbox),
                       sandbox, timeout_s=60)  # fmt: skip
    assert out.task.state == TaskState.MERGE_READY, (
        out.reason,
        [c.output_tail for c in out.checks],
    )
    assert out.agent is not None and out.agent.sandbox == "bwrap"
    assert git.git(repo, "show", "kiln/task-1:HELLO.txt") == "hello from the coder"
