"""Shared fixtures. Every test runs under the hermetic guard (AEF-AC-16)."""

from __future__ import annotations

import errno
import os
import shutil
import socket
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

FIXTURES = Path(__file__).parent / "fixtures"
BLOCKED_PROGRAMS = frozenset({"docker", "podman", "git", "uv"})
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost", ""})


class HermeticGuard:
    """Refuses, and records, any connection beyond loopback and any docker, git or uv process."""

    def __init__(self) -> None:
        self.blocked: list[str] = []

    def refuse(self, what: str) -> OSError:
        self.blocked.append(what)
        return OSError(errno.ENETUNREACH, f"blocked by the hermetic test guard: {what}")


def _host(address: Any) -> str | None:
    if isinstance(address, tuple) and address:
        first: Any = address[0]  # pyright: ignore[reportUnknownVariableType]
        if isinstance(first, bytes):
            return first.decode("ascii", "replace")
        return str(first)  # pyright: ignore[reportUnknownArgumentType]
    return None  # a unix socket path


def _program(args: Any) -> str:
    first: Any = args
    if isinstance(args, (list, tuple)) and args:
        first = args[0]  # pyright: ignore[reportUnknownVariableType]
    if isinstance(first, (str, bytes, os.PathLike)):
        return os.path.basename(os.fsdecode(first)).split(" ")[0]  # pyright: ignore[reportUnknownArgumentType]
    return ""


@pytest.fixture(autouse=True)
def hermetic(monkeypatch: pytest.MonkeyPatch) -> Iterator[HermeticGuard]:
    guard = HermeticGuard()
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex
    real_getaddrinfo = socket.getaddrinfo
    real_popen_init = subprocess.Popen.__init__

    def connect(self: socket.socket, address: Any) -> None:
        host = _host(address)
        if host is not None and host not in LOOPBACK_HOSTS:
            raise guard.refuse(f"connect to {host}")
        real_connect(self, address)

    def connect_ex(self: socket.socket, address: Any) -> int:
        host = _host(address)
        if host is not None and host not in LOOPBACK_HOSTS:
            raise guard.refuse(f"connect to {host}")
        return real_connect_ex(self, address)

    def getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
        name = host.decode("ascii", "replace") if isinstance(host, bytes) else host
        if name is not None and str(name) not in LOOPBACK_HOSTS:
            raise guard.refuse(f"resolve {name}")
        return real_getaddrinfo(host, *args, **kwargs)

    def popen_init(self: Any, args: Any, *rest: Any, **kwargs: Any) -> None:
        program = _program(args)
        if program in BLOCKED_PROGRAMS:
            raise guard.refuse(f"start {program}")
        real_popen_init(self, args, *rest, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(subprocess.Popen, "__init__", popen_init)
    yield guard
    assert guard.blocked == [], f"the test left the machine or started a tool: {guard.blocked}"


@pytest.fixture
def fixtures_dir() -> Path:
    return FIXTURES


@pytest.fixture
def suite_dir(tmp_path: Path) -> Path:
    """A copy of the manifest slice, as a suite checkout would hold it."""
    dest = tmp_path / "suite"
    shutil.copytree(FIXTURES / "suite", dest)
    return dest
