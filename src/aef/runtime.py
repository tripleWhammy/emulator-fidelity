"""Containers behind a protocol, and the health wait."""

from __future__ import annotations

import contextlib
import http.client
import re
import ssl
import threading
from dataclasses import dataclass
from typing import Protocol

from aef.errors import AefError
from aef.system import Clock, Process
from aef.targets import TLS_NATIVE, Target

LOOPBACK = "127.0.0.1"
DOCKER_START_TIMEOUT_S = 600.0

_DOCKER_CHECK_TIMEOUT_S = 30.0
_DOCKER_PORT_TIMEOUT_S = 30.0
_DOCKER_RM_TIMEOUT_S = 60.0
_PROBE_TIMEOUT_CAP_S = 2.0
_MAX_PORT = 65535

_CONTAINER_ID = re.compile(r"[0-9a-f]{12,64}")
_SAFE_IMAGE = re.compile(r"[A-Za-z0-9][^\s@]*@sha256:[0-9a-f]{64}")
_LOOPBACK_PORT_LINE = re.compile(r"127\.0\.0\.1:([0-9]+)")
# The path is printable ASCII without spaces or a fragment marker (`#`).
_LOOPBACK_URL = re.compile(r"(https?)://127\.0\.0\.1:([0-9]{1,5})(/[!-\"$-~]*)")


@dataclass(frozen=True)
class ContainerSpec:
    image: str
    port: int
    target: str
    publish_host: str = LOOPBACK


@dataclass(frozen=True)
class Container:
    id: str
    host: str
    port: int


class ContainerStartError(Exception):
    """The container did not start (pull failed, non-zero exit, timeout, no loopback port)."""


class ContainerRuntime(Protocol):
    def check(self) -> None: ...

    def start(self, spec: ContainerSpec) -> Container: ...

    def remove(self, container: Container) -> None: ...


class Probe(Protocol):
    def __call__(self, url: str, *, ca_file: str | None, timeout_s: float) -> int: ...


def container_spec(target: Target) -> ContainerSpec:
    return ContainerSpec(
        image=f"{target.image}@{target.digest}", port=target.port, target=target.name
    )


def _check_spec(spec: ContainerSpec) -> None:
    """Refuse a spec that would publish beyond loopback, float a tag, or smuggle an option."""
    if spec.publish_host != LOOPBACK:
        raise ValueError(f"container must publish on {LOOPBACK} only, not {spec.publish_host!r}")
    if not _SAFE_IMAGE.fullmatch(spec.image):
        raise ValueError(f"image must be pinned by digest (name@sha256:<64 hex>): {spec.image!r}")
    if not 1 <= spec.port <= _MAX_PORT:
        raise ValueError(f"port must be within 1..{_MAX_PORT}: {spec.port}")


def _check_id(container_id: str) -> None:
    if not _CONTAINER_ID.fullmatch(container_id):
        raise ValueError(f"not a container id: {container_id!r}")


def _last_line(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1] if lines else ""


def _loopback_port(stdout: str) -> int | None:
    """The host port from the first `127.0.0.1:<digits>` line of `docker port`, if usable."""
    for line in stdout.splitlines():
        match = _LOOPBACK_PORT_LINE.fullmatch(line.strip())
        if match:
            port = int(match.group(1))
            return port if 1 <= port <= _MAX_PORT else None
    return None


class DockerRuntime:
    def __init__(
        self, process: Process, *, start_timeout_s: float = DOCKER_START_TIMEOUT_S
    ) -> None:
        self._process = process
        self._start_timeout_s = start_timeout_s

    def check(self) -> None:
        argv = ["docker", "version", "--format", "{{.Server.Version}}"]
        result = self._process.run(argv, timeout_s=_DOCKER_CHECK_TIMEOUT_S)
        if result.returncode is None:
            raise AefError("docker did not answer: `docker version` timed out")
        if result.returncode != 0:
            detail = _last_line(result.stderr) or f"exit code {result.returncode}"
            raise AefError(f"docker is not usable: {detail}")

    def start(self, spec: ContainerSpec) -> Container:
        _check_spec(spec)
        argv = [
            "docker", "run", "--detach", "--pull=missing",
            "--publish", f"{LOOPBACK}::{spec.port}",
            "--label", f"aef.target={spec.target}",
            spec.image,
        ]  # fmt: skip
        result = self._process.run(argv, timeout_s=self._start_timeout_s)
        if result.returncode is None:
            raise ContainerStartError(
                f"docker run for {spec.target} timed out after {self._start_timeout_s:g}s"
            )
        if result.returncode != 0:
            detail = _last_line(result.stderr) or f"exit code {result.returncode}"
            raise ContainerStartError(f"docker run for {spec.target} failed: {detail}")
        container_id = _last_line(result.stdout)
        if not _CONTAINER_ID.fullmatch(container_id):
            raise ContainerStartError(f"docker run for {spec.target} printed no container id")
        port: int | None = None
        try:
            answer = self._process.run(
                ["docker", "port", container_id, f"{spec.port}/tcp"],
                timeout_s=_DOCKER_PORT_TIMEOUT_S,
            )
            if answer.returncode == 0:
                port = _loopback_port(answer.stdout)
        finally:
            # Also reached on an interrupt: never leave a container we started without its port.
            if port is None:
                with contextlib.suppress(AefError):
                    self._remove_id(container_id)
        if port is None:
            raise ContainerStartError(
                f"container for {spec.target} has no port published on {LOOPBACK}"
            )
        return Container(container_id, LOOPBACK, port)

    def remove(self, container: Container) -> None:
        _check_id(container.id)
        self._remove_id(container.id)

    def _remove_id(self, container_id: str) -> None:
        # A non-zero exit or a timeout is ignored: the container may already be gone.
        self._process.run(
            ["docker", "rm", "--force", "--volumes", container_id], timeout_s=_DOCKER_RM_TIMEOUT_S
        )


class FakeRuntime:
    specs: list[ContainerSpec]
    removed: list[str]

    def __init__(
        self, *, port: int = 49152, docker_missing: bool = False, fail_starts: int = 0
    ) -> None:
        self.specs = []
        self.removed = []
        self._port = port
        self._docker_missing = docker_missing
        self._fail_starts = fail_starts
        self._started = 0
        self._running: list[str] = []
        self._lock = threading.Lock()

    def check(self) -> None:
        if self._docker_missing:
            raise AefError("docker is not usable: program not found")

    def start(self, spec: ContainerSpec) -> Container:
        _check_spec(spec)
        with self._lock:
            self.specs.append(spec)
            if len(self.specs) <= self._fail_starts:
                raise ContainerStartError(f"fake start of {spec.target} failed")
            self._started += 1
            container_id = f"fake-{self._started}"
            self._running.append(container_id)
        return Container(container_id, LOOPBACK, self._port)

    def remove(self, container: Container) -> None:
        with self._lock:
            self.removed.append(container.id)
            if container.id in self._running:
                self._running.remove(container.id)

    def running(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._running)


def _tls_context(ca_file: str | None) -> ssl.SSLContext:
    """Verify against `ca_file` only; with no file, nothing is trusted."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    if ca_file is not None:
        context.load_verify_locations(cafile=ca_file)
    return context


def http_probe(url: str, *, ca_file: str | None = None, timeout_s: float = 2.0) -> int:
    if timeout_s <= 0:
        raise ValueError(f"timeout_s must be positive: {timeout_s}")
    match = _LOOPBACK_URL.fullmatch(url)
    if not match:
        raise ValueError(f"probe URL must be http(s)://{LOOPBACK}:<port>/...: {url!r}")
    scheme, port_text, path = match.group(1), match.group(2), match.group(3)
    port = int(port_text)
    if not 1 <= port <= _MAX_PORT:
        raise ValueError(f"probe URL port must be within 1..{_MAX_PORT}: {url!r}")
    # http.client never consults proxy settings, so the environment cannot redirect the probe.
    connection: http.client.HTTPConnection
    if scheme == "https":
        connection = http.client.HTTPSConnection(
            LOOPBACK, port, timeout=timeout_s, context=_tls_context(ca_file)
        )
    else:
        connection = http.client.HTTPConnection(LOOPBACK, port, timeout=timeout_s)
    try:
        connection.request("GET", path, headers={"Connection": "close"})
        response = connection.getresponse()
        return response.status
    except (http.client.HTTPException, ValueError) as exc:
        raise OSError(f"no HTTP answer from {url}: {exc!r}") from exc
    finally:
        connection.close()


def health_url(container: Container, target: Target) -> str:
    scheme = "https" if target.tls == TLS_NATIVE else "http"
    return f"{scheme}://{LOOPBACK}:{container.port}{target.health.path}"


def wait_healthy(
    container: Container,
    target: Target,
    *,
    clock: Clock,
    probe: Probe,
    interval_s: float = 0.5,
) -> bool:
    if interval_s <= 0:
        raise ValueError(f"interval_s must be positive: {interval_s}")
    url = health_url(container, target)
    deadline = clock.monotonic() + target.start_timeout_s
    while True:
        left = deadline - clock.monotonic()
        if left <= 0:
            return False
        try:
            status = probe(url, ca_file=target.ca_file, timeout_s=min(_PROBE_TIMEOUT_CAP_S, left))
        except OSError:
            status = None
        if status == target.health.status:
            return True
        left = deadline - clock.monotonic()
        if left <= 0:
            return False
        clock.sleep(min(interval_s, left))
