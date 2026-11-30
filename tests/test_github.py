"""The GitHub bot, against a fake GitHub API (nothing here talks to github.com)."""

from __future__ import annotations

import json
import subprocess
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from kiln import git, github
from kiln.paths import RepoPaths
from kiln.publish import publish
from kiln.state import Store

PEM = (
    rsa.generate_private_key(public_exponent=65537, key_size=2048)
    .private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    .decode()
)


class FakeGitHub:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, Any]] = []
        self.prs: list[dict[str, Any]] = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a: object) -> None:
                pass

            def _send(self, status: int, body: Any) -> None:
                raw = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _body(self) -> Any:
                n = int(self.headers.get("Content-Length") or 0)
                return json.loads(self.rfile.read(n)) if n else None

            def do_GET(self) -> None:
                fake.calls.append(("GET", self.path, self.headers.get("Authorization")))
                if self.path.startswith("/users/kiln-dev-bot%5Bbot%5D"):
                    return self._send(200, {"id": 4242})
                if self.path == "/repos/me/proj/installation":
                    claims = jwt.decode(
                        self.headers["Authorization"].split()[1],
                        options={"verify_signature": False},
                    )
                    if claims["iss"] != "77":
                        return self._send(401, {"message": "bad jwt"})
                    return self._send(200, {"id": 9})
                if self.path == "/repos/me/other/installation":
                    return self._send(404, {"message": "Not Found"})
                if self.path == "/repos/me/proj":
                    return self._send(200, {"default_branch": "main"})
                if self.path.startswith("/repos/me/proj/pulls"):
                    return self._send(200, [])
                return self._send(404, {"message": "Not Found"})

            def do_POST(self) -> None:
                body = self._body()
                fake.calls.append(("POST", self.path, body))
                if self.path == "/app-manifests/goodcode123/conversions":
                    return self._send(
                        201,
                        {
                            "id": 77,
                            "slug": "kiln-dev-bot",
                            "name": "kiln-dev-bot",
                            "html_url": "https://github.com/apps/kiln-dev-bot",
                            "pem": PEM,
                        },
                    )
                if self.path == "/app/installations/9/access_tokens":
                    return self._send(201, {"token": "ghs_SECRET_TOKEN"})
                if self.path == "/repos/me/proj/pulls":
                    fake.prs.append(body)
                    return self._send(201, {"html_url": "https://github.com/me/proj/pull/1"})
                return self._send(404, {"message": "Not Found"})

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def fake_github(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeGitHub]:
    fake = FakeGitHub()
    monkeypatch.setattr(github, "API", fake.url)
    monkeypatch.setattr(github, "WEB", "https://github.example")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    yield fake
    fake.server.shutdown()


def _get(url: str) -> tuple[int, str, str | None]:
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a: Any, **k: Any) -> None:
            return None

    opener = urllib.request.build_opener(NoRedirect)
    try:
        with opener.open(url) as r:
            return r.status, r.read().decode(), None
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(), e.headers.get("Location")


def test_connect_flow(fake_github: FakeGitHub, tmp_path: Path) -> None:
    conn = github.Connection("kiln-dev-bot")
    url = conn.start()
    status, page, _ = _get(url)
    assert status == 200
    assert "https://github.example/settings/apps/new?state=" + conn.state in page
    assert "&quot;pull_requests&quot;: &quot;write&quot;" in page  # the manifest is in the form
    assert "&quot;active&quot;: false" in page  # no webhooks

    # A forged callback (wrong state) is refused.
    assert _get(f"{url}callback?code=goodcode123&state=nope")[0] == 400
    # GitHub's real redirect: Kiln saves the app and sends you on to install it.
    status, _, location = _get(f"{url}callback?code=goodcode123&state={conn.state}")
    assert status == 302
    assert location == "https://github.example/apps/kiln-dev-bot/installations/new"
    creds = conn.wait(timeout=5)
    assert (creds.app_id, creds.slug) == (77, "kiln-dev-bot")
    assert creds.bot_email == "4242+kiln-dev-bot[bot]@users.noreply.github.com"
    key = tmp_path / "config" / "kiln" / "github-app" / "private-key.pem"
    assert key.read_text() == PEM
    assert oct(key.stat().st_mode & 0o777) == "0o600"
    assert github.load() == creds


def test_github_repo_from_remote(tmp_path: Path) -> None:
    repo = tmp_path / "r"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    for url in (
        "https://github.com/me/proj.git",
        "git@github.com:me/proj.git",
        "https://github.com/me/proj",
    ):
        git.git(repo, "remote", "remove", "origin", check=False)
        git.git(repo, "remote", "add", "origin", url)
        assert github.github_repo(repo) == ("me", "proj")
    git.git(repo, "remote", "set-url", "origin", "https://gitlab.com/me/proj.git")
    with pytest.raises(github.GitHubError, match="isn't a GitHub"):
        github.github_repo(repo)


def _project(tmp_path: Path, name: str = "proj") -> tuple[RepoPaths, Path]:
    repo = tmp_path / name
    sh = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    (repo / "a.txt").write_text("a\n")
    subprocess.run([*sh, "add", "-A"], check=True)
    subprocess.run([*sh, "commit", "-q", "-m", "init"], check=True)
    git.git(repo, "remote", "add", "origin", f"https://github.com/me/{name}.git")
    subprocess.run([*sh, "switch", "-q", "-c", "kiln/bug-1"], check=True)
    (repo / "a.txt").write_text("fixed\n")
    subprocess.run([*sh, "commit", "-q", "-am", "fix"], check=True)
    subprocess.run([*sh, "switch", "-q", "main"], check=True)
    remote = tmp_path / f"{name}-remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    paths = RepoPaths.for_repo(repo)
    paths.ensure()
    return paths, remote


def _job(store: Store, name: str = "proj") -> Any:
    job = store.add_job("bug", "Dates are off by a day", "Client: dates are off by a day")
    job = store.update_job(
        job.id, state="done", branch="kiln/bug-1", base="HEAD", summary="Fixed the timezone"
    )
    store.record(
        "stage.result",
        actor="claude:validator",
        data={
            "job_id": job.id,
            "title": "Validator",
            "verdict": "valid",
            "summary": "Real bug.",
            "round": 0,
        },
    )
    store.record(
        "check.result", actor="kiln", data={"job_id": job.id, "command": "npm test", "passed": True}
    )
    return job


def test_publish_pushes_and_opens_draft_pr(fake_github: FakeGitHub, tmp_path: Path) -> None:
    github._save(github.AppCredentials(77, "kiln-dev-bot", "kiln-dev-bot", "u"), PEM)
    paths, remote = _project(tmp_path)
    with Store(paths.db) as store:
        job = _job(store)
        url = publish(store, paths, job, remote_url=str(remote))
        assert url == "https://github.com/me/proj/pull/1"
        assert [e.data["pr"] for e in store.events(kind="job.published")] == [url]
    # The branch reached the remote.
    assert git.git(remote, "log", "--format=%s", "kiln/bug-1").splitlines()[0] == "fix"
    # The token was limited to this repository and these permissions.
    token_call = next(c for c in fake_github.calls if c[1] == "/app/installations/9/access_tokens")
    assert token_call[2] == {
        "repositories": ["proj"],
        "permissions": {"contents": "write", "pull_requests": "write"},
    }
    [pr] = fake_github.prs
    assert pr["draft"] is True and pr["head"] == "kiln/bug-1" and pr["base"] == "main"
    assert "**Validator: valid.** Real bug." in pr["body"]
    assert "✅ `npm test`" in pr["body"]
    assert "Client: dates are off by a day" in pr["body"]


def test_publish_explains_missing_install(fake_github: FakeGitHub, tmp_path: Path) -> None:
    github._save(github.AppCredentials(77, "kiln-dev-bot", "kiln-dev-bot", "u"), PEM)
    paths, _ = _project(tmp_path, "other")
    with Store(paths.db) as store, pytest.raises(github.GitHubError, match="isn't installed"):
        publish(store, paths, _job(store))


def test_publish_needs_connection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "empty"))
    paths, _ = _project(tmp_path)
    with Store(paths.db) as store, pytest.raises(github.GitHubError, match="Connect GitHub"):
        publish(store, paths, _job(store))


def test_push_failure_never_shows_the_token(tmp_path: Path) -> None:
    paths, _ = _project(tmp_path)
    with pytest.raises(git.GitError) as e:
        github.push(
            paths.root,
            "kiln/bug-1",
            "me",
            "proj",
            "ghs_SECRET_TOKEN",
            remote_url=str(tmp_path / "does-not-exist.git"),
        )
    assert "ghs_SECRET_TOKEN" not in str(e.value)
