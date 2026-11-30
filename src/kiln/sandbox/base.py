"""Sandbox contract: how an agent process is wrapped before it runs."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from kiln.sandbox.proxy import NetLog


class SandboxError(Exception):
    """The sandbox can't be set up, so the agent must not run."""


@dataclass
class SandboxSession:
    """One sandboxed run.

    ``wrap`` turns the agent's argv into the argv to execute. ``pass_fds`` must be
    handed to ``subprocess.Popen``. ``net`` fills in while the agent runs.
    """

    name: str
    prefix: list[str] = field(default_factory=list)
    infix: list[str] = field(default_factory=list)  # goes between prefix and the agent's argv
    pass_fds: tuple[int, ...] = ()
    net: NetLog = field(default_factory=NetLog)

    def wrap(self, argv: list[str]) -> list[str]:
        return [*self.prefix, *self.infix, *argv]


class Sandbox(Protocol):
    name: str

    def available(self) -> tuple[bool, str]: ...

    def session(self, workdir: Path) -> AbstractContextManager[SandboxSession]: ...


class NoSandbox:
    """Runs the agent directly on the host. Only for an explicit ``sandbox.kind: none``."""

    name = "none"

    def available(self) -> tuple[bool, str]:
        return True, "no sandbox: the agent runs on the host"

    @contextmanager
    def session(self, workdir: Path) -> Iterator[SandboxSession]:
        yield SandboxSession(name=self.name)
