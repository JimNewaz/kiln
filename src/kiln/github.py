"""GitHub bot: push a job's branch and open a draft PR as a GitHub App.

Connecting (once):
    Kiln starts a small page on 127.0.0.1 that sends GitHub a pre-filled
    "create app" form (GitHub's app-manifest flow). You click Create, GitHub
    redirects back with a one-time code, Kiln exchanges it for the app's key,
    then sends you to install the app on the repositories you choose.

The key is stored in ``$XDG_CONFIG_HOME/kiln/github-app/`` (0600). It never enters
the sandbox: ~/.config is never shared with agents, and only Kiln itself, on
the host, pushes and opens PRs.

Each push uses a short-lived (1 hour) installation token, limited to the one
repository and to contents + pull requests. The token goes to git through
environment variables, never on a command line.
"""

from __future__ import annotations

import base64
import html
import json
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import jwt

from kiln import git

API = os.environ.get("KILN_GITHUB_API", "https://api.github.com")
WEB = os.environ.get("KILN_GITHUB_WEB", "https://github.com")
PERMISSIONS = {"contents": "write", "pull_requests": "write", "metadata": "read"}
DEFAULT_NAME = "kiln-dev-bot"


class GitHubError(Exception):
    pass


def config_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "kiln" / "github-app"


@dataclass
class AppCredentials:
    app_id: int
    slug: str
    name: str
    html_url: str
    bot_name: str = ""  # e.g. "kiln-dev-bot[bot]"
    bot_email: str = ""  # <id>+<slug>[bot]@users.noreply.github.com, links commits to the bot

    @property
    def key_path(self) -> Path:
        return config_dir() / "private-key.pem"

    def install_url(self) -> str:
        return f"{WEB}/apps/{self.slug}/installations/new"


def load() -> AppCredentials | None:
    path = config_dir() / "app.json"
    if not path.is_file():
        return None
    try:
        return AppCredentials(**json.loads(path.read_text()))
    except (ValueError, TypeError):
        return None


def _save(creds: AppCredentials, pem: str) -> None:
    d = config_dir()
    d.mkdir(parents=True, exist_ok=True)
    d.chmod(0o700)
    key = d / "private-key.pem"
    fd = os.open(key, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(pem)
    (d / "app.json").write_text(json.dumps(asdict(creds), indent=2))


# -- HTTP -------------------------------------------------------------------------------


def _request(
    method: str, url: str, *, token: str | None = None, bearer: str | None = None,
    body: dict[str, Any] | None = None,
) -> Any:  # fmt: skip
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "kiln",
    }
    if token:
        headers["Authorization"] = f"token {token}"
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"
    data = json.dumps(body).encode() if body is not None else None
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)  # noqa: S310
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310
            raw = resp.read()
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:500]
        raise GitHubError(
            f"GitHub said {e.code} for {method} {urlparse(url).path}: {detail}"
        ) from None
    except urllib.error.URLError as e:
        raise GitHubError(f"couldn't reach GitHub: {e.reason}") from None
    return json.loads(raw) if raw else None


# -- connecting -------------------------------------------------------------------------


def manifest(name: str, redirect_url: str) -> dict[str, Any]:
    return {
        "name": name,
        "url": "https://github.com/JimNewaz/kiln",
        "description": "Kiln's bot: pushes the branches Kiln's AI agents prepare and opens "
        "draft pull requests for a human to review.",
        "redirect_url": redirect_url,
        "public": False,
        "hook_attributes": {"url": "https://example.invalid/kiln-has-no-webhooks", "active": False},
        "default_permissions": PERMISSIONS,
        "default_events": [],
    }


def exchange_code(code: str) -> tuple[AppCredentials, str]:
    """Turn the one-time manifest code into the app's id and private key."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,200}", code):
        raise GitHubError("GitHub sent back an unexpected code")
    data = _request("POST", f"{API}/app-manifests/{code}/conversions")
    slug = data["slug"]
    creds = AppCredentials(app_id=int(data["id"]), slug=slug, name=data.get("name", slug),
                           html_url=data.get("html_url", f"{WEB}/apps/{slug}"))  # fmt: skip
    try:
        bot = _request("GET", f"{API}/users/{slug}%5Bbot%5D")
        creds.bot_name = f"{slug}[bot]"
        creds.bot_email = f"{bot['id']}+{slug}[bot]@users.noreply.github.com"
    except GitHubError:
        pass  # commits still work; they just won't link to the bot's profile
    return creds, data["pem"]


class Connection:
    """The local page that hands GitHub the manifest and receives the result.

    ``start()`` returns the URL to open in the browser; ``wait()`` blocks until
    GitHub redirects back (or the time runs out) and returns the saved app.
    """

    def __init__(self, name: str = DEFAULT_NAME) -> None:
        self.name = name
        self.state = secrets.token_urlsafe(24)
        self.result: AppCredentials | None = None
        self.error: str | None = None
        self._done = threading.Event()
        self._server: HTTPServer | None = None

    def start(self) -> str:
        conn = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                pass

            def _page(self, body: str, status: int = 200) -> None:
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(body.encode())

            def do_GET(self) -> None:
                url = urlparse(self.path)
                if url.path == "/":
                    return self._page(conn._form_page())
                if url.path == "/callback":
                    q = parse_qs(url.query)
                    if q.get("state", [""])[0] != conn.state:
                        return self._page("<p>That link doesn't belong to this Kiln.</p>", 400)
                    try:
                        creds, pem = exchange_code(q.get("code", [""])[0])
                        _save(creds, pem)
                        conn.result = creds
                    except GitHubError as e:
                        conn.error = str(e)
                        conn._done.set()
                        return self._page(f"<p>Something went wrong: {html.escape(str(e))}</p>",
                                          500)  # fmt: skip
                    self.send_response(302)
                    self.send_header("Location", creds.install_url())
                    self.end_headers()
                    conn._done.set()
                    return None
                return self._page("<p>Not found</p>", 404)

        self._server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{self._server.server_port}/"

    @property
    def redirect_url(self) -> str:
        assert self._server is not None  # noqa: S101 - only after start()
        return f"http://127.0.0.1:{self._server.server_port}/callback"

    def _form_page(self) -> str:
        data = html.escape(json.dumps(manifest(self.name, self.redirect_url)))
        action = f"{WEB}/settings/apps/new?state={self.state}"
        return f"""<!doctype html><meta charset="utf-8"><title>Connect Kiln to GitHub</title>
<body style="font-family:system-ui;max-width:640px;margin:3em auto;line-height:1.5">
<h2>Connect Kiln to GitHub</h2>
<p>This creates a private GitHub App called <b>{html.escape(self.name)}</b> on your account.
It may only push branches and open pull requests, in the repositories you pick next.</p>
<form id="f" method="post" action="{action}">
<input type="hidden" name="manifest" value="{data}">
<button type="submit" style="font-size:1.1em;padding:.5em 1.2em">Continue to GitHub</button>
</form><script>document.getElementById("f").submit()</script></body>"""

    def wait(self, timeout: float = 600.0) -> AppCredentials:
        try:
            if not self._done.wait(timeout):
                raise GitHubError("timed out waiting for GitHub (nothing was created)")
            if self.error or self.result is None:
                raise GitHubError(self.error or "GitHub didn't create the app")
            return self.result
        finally:
            self.close()

    def close(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None


# -- tokens -----------------------------------------------------------------------------


def app_jwt(creds: AppCredentials) -> str:
    now = int(time.time())
    payload = {"iat": now - 60, "exp": now + 540, "iss": str(creds.app_id)}
    return jwt.encode(payload, creds.key_path.read_text(), algorithm="RS256")


def repo_token(creds: AppCredentials, owner: str, repo: str) -> str:
    """A 1-hour token for one repository, with only the permissions Kiln uses."""
    bearer = app_jwt(creds)
    try:
        inst = _request("GET", f"{API}/repos/{owner}/{repo}/installation", bearer=bearer)
    except GitHubError as e:
        raise GitHubError(
            f"the {creds.slug} app isn't installed on {owner}/{repo}. Add the repository at "
            f"{creds.install_url()}"
        ) from e
    tok = _request(
        "POST", f"{API}/app/installations/{inst['id']}/access_tokens", bearer=bearer,
        body={"repositories": [repo],
              "permissions": {"contents": "write", "pull_requests": "write"}},
    )  # fmt: skip
    return str(tok["token"])


# -- repositories, push, pull requests ------------------------------------------------------


_REMOTE = re.compile(r"github\.com[:/](?P<owner>[\w.-]+)/(?P<repo>[\w.-]+?)(?:\.git)?/?$")


def github_repo(root: Path, remote: str = "origin") -> tuple[str, str]:
    try:
        url = git.git(root, "remote", "get-url", remote)
    except git.GitError as e:
        raise GitHubError(f"this project has no '{remote}' remote on GitHub") from e
    m = _REMOTE.search(url)
    if not m:
        raise GitHubError(f"'{remote}' ({url}) isn't a GitHub repository")
    return m.group("owner"), m.group("repo")


def push(root: Path, branch: str, owner: str, repo: str, token: str,
         remote_url: str | None = None) -> None:  # fmt: skip
    """Push ``branch`` with the token, passed through git's environment, not argv."""
    url = remote_url or f"{WEB}/{owner}/{repo}.git"
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    env = {
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": f"http.{WEB}/.extraheader",
        "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {basic}",
        "GIT_CONFIG_KEY_1": "credential.helper",
        "GIT_CONFIG_VALUE_1": "",
        "GIT_TERMINAL_PROMPT": "0",
    }
    git.git_env(root, env, "push", "--quiet", url, f"refs/heads/{branch}:refs/heads/{branch}")


def open_pr(owner: str, repo: str, token: str, *, branch: str, title: str, body: str,
            base: str | None = None) -> str:  # fmt: skip
    if base is None:
        base = _request("GET", f"{API}/repos/{owner}/{repo}", token=token)["default_branch"]
    existing = _request("GET", f"{API}/repos/{owner}/{repo}/pulls?head={owner}:{branch}&state=open",
                        token=token)  # fmt: skip
    if existing:
        return str(existing[0]["html_url"])
    pr = _request("POST", f"{API}/repos/{owner}/{repo}/pulls", token=token,
                  body={"title": title[:250], "head": branch, "base": base, "body": body,
                        "draft": True})  # fmt: skip
    return str(pr["html_url"])
