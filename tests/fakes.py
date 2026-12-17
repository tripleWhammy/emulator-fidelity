"""Test doubles for the protocols in src/aef, and builders. Not collected: no test here."""

from __future__ import annotations

import http.server
import shutil
import socket
import socketserver
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Self

from aef import results
from aef.errors import AefError
from aef.results import ResultRow, RunMeta
from aef.runner import OPT_REPORT, RUNNER_NAME
from aef.suite import PINNED_COMMIT
from aef.system import ProcessResult
from aef.targets import Health, Target
from aef.tlsfront import RunCA

FIXTURES = Path(__file__).parent / "fixtures"
REPORTS = FIXTURES / "reports"
T0 = datetime(2027, 1, 10, 0, 0, 0, tzinfo=UTC)
DIGEST = "sha256:" + "ab" * 32
OTHER_COMMIT = "1" * 40
FAKE_HEAD_FILE = ".fake-head"
CERT_PEM = b"-----BEGIN CERTIFICATE-----\nMIIBfake\n-----END CERTIFICATE-----\n"


def report_bytes(name: str) -> bytes:
    return (REPORTS / name).read_bytes()


def make_target(name: str = "floci", **over: Any) -> Target:
    values: dict[str, Any] = {
        "name": name,
        "image": f"example/{name}",
        "digest": DIGEST,
        "port": 4566,
        "health": Health(path="/health", status=200),
        "services": ("sqs", "sns"),
        "tls": "front",
        "licence": "MIT",
        "version": "1.0.0",
        "start_timeout_s": 5.0,
    }
    values.update(over)
    return Target(**values)


def targets_yaml(*entries: Mapping[str, Any]) -> str:
    """A targets file as text. Each entry overrides the valid default; None drops the key."""
    import yaml

    out: list[dict[str, Any]] = []
    for number, entry in enumerate(entries or ({},)):
        base: dict[str, Any] = {
            "name": f"target-{number}",
            "image": "example/emulator",
            "digest": DIGEST,
            "port": 4566,
            "health": {"path": "/health", "status": 200},
            "services": ["sqs", "sns"],
            "tls": "front",
            "licence": "MIT",
        }
        base.update(entry)
        out.append({k: v for k, v in base.items() if v is not None})
    return yaml.safe_dump({"version": 1, "targets": out}, sort_keys=False)


def row(
    key: str,
    cls: str,
    reason: str = "",
    *,
    kind: str = "wire",
    detail: str = "",
    operation: str = "",
    duration_ms: int = 5,
) -> ResultRow:
    service = key.split("/")[0]
    return ResultRow(
        row=key,
        kind=kind,
        service=service,
        cls=cls,
        reason=reason,
        detail=detail,
        duration_ms=duration_ms,
        operation=operation,
        path=f"tests/{kind}/{key}.json",
    )


def make_doc(
    target: Target,
    rows: Sequence[ResultRow],
    *,
    run_at: str = "2027-01-10T00:00:00Z",
    commit: str = PINNED_COMMIT,
    fresh: str = "per-test",
) -> dict[str, Any]:
    meta = RunMeta(
        target=target, services=target.services, suite_commit=commit, run_at=run_at, fresh=fresh
    )
    return results.build_document(meta, rows)


def write_doc(out_dir: Path, doc: Mapping[str, Any]) -> Path:
    return results.write_results(doc, out_dir)


class FakeClock:
    """A clock that only moves when asked to sleep or advance."""

    def __init__(self, start: datetime = T0) -> None:
        self._start = start
        self._elapsed = 0.0
        self._lock = threading.Lock()
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        with self._lock:
            return 1000.0 + self._elapsed

    def sleep(self, seconds: float) -> None:
        with self._lock:
            self.sleeps.append(seconds)
            self._elapsed += seconds

    def advance(self, seconds: float) -> None:
        with self._lock:
            self._elapsed += seconds

    def utc_now(self) -> datetime:
        with self._lock:
            return self._start + timedelta(seconds=self._elapsed)


@dataclass
class Call:
    argv: list[str]
    timeout_s: float
    env: dict[str, str] | None
    cwd: Path | None


def option(argv: Sequence[str], name: str) -> str:
    """The word after option `name`."""
    return argv[list(argv).index(name) + 1]


class FakeProcess:
    """A Process that records calls and answers from `respond` (default: exit 0, no output)."""

    def __init__(self, respond: Callable[[Call], ProcessResult] | None = None) -> None:
        self.calls: list[Call] = []
        self._respond = respond
        self._lock = threading.Lock()

    def run(
        self,
        argv: Sequence[str],
        *,
        timeout_s: float,
        env: Mapping[str, str] | None = None,
        cwd: Path | None = None,
    ) -> ProcessResult:
        call = Call(list(argv), timeout_s, dict(env) if env is not None else None, cwd)
        with self._lock:
            self.calls.append(call)
        if self._respond is not None:
            return self._respond(call)
        return ProcessResult(returncode=0, stdout="", stderr="")


class FakeRunner(FakeProcess):
    """Plays fidelity-tests-runner: writes the canned report for the test path, returns its exit code.

    `canned` maps a manifest path to (exit code, report bytes or None for "writes no report").
    """

    def __init__(
        self,
        canned: Mapping[str, tuple[int | None, bytes | None]] | None = None,
        *,
        default: tuple[int | None, bytes | None] | None = None,
        clock: FakeClock | None = None,
        seconds: float = 0.25,
        on_call: Callable[[Call], None] | None = None,
    ) -> None:
        super().__init__(self._play)
        self._canned = dict(canned or {})
        self._default = default if default is not None else (0, report_bytes("passed.json"))
        self._clock = clock
        self._seconds = seconds
        self._on_call = on_call

    def path_of(self, call: Call) -> str:
        return call.argv[call.argv.index(RUNNER_NAME) + 2]

    def _play(self, call: Call) -> ProcessResult:
        if self._on_call is not None:
            self._on_call(call)
        code, body = self._canned.get(self.path_of(call), self._default)
        if body is not None:
            Path(option(call.argv, OPT_REPORT)).write_bytes(body)
        if self._clock is not None:
            self._clock.advance(self._seconds)
        return ProcessResult(returncode=code, stdout="", stderr="")


def fake_checkout(path: Path, commit: str = PINNED_COMMIT) -> Path:
    """Mark `path` as a checkout FakeGit reports at `commit`, holding the manifest slice."""
    path.mkdir(parents=True, exist_ok=True)
    shutil.copy(FIXTURES / "suite" / "manifest.jsonl", path / "manifest.jsonl")
    (path / FAKE_HEAD_FILE).write_text(commit)
    return path


class FakeGit:
    """A Git that clones the manifest slice. The head lives in a file, so it survives a rename."""

    def __init__(
        self,
        *,
        known: Sequence[str] = (PINNED_COMMIT,),
        fail_clone: bool = False,
        lands_on: str | None = None,
    ) -> None:
        self.calls: list[tuple[str, ...]] = []
        self._known = tuple(known)
        self._fail_clone = fail_clone
        self._lands_on = lands_on

    def clone(self, url: str, dest: Path) -> None:
        self.calls.append(("clone", url, str(dest)))
        dest.mkdir()
        (dest / "half-written").write_text("x")
        if self._fail_clone:
            raise AefError("git clone failed: network is unreachable")
        fake_checkout(dest, "0" * 40)

    def checkout(self, repo: Path, commit: str) -> None:
        self.calls.append(("checkout", str(repo), commit))
        if commit not in self._known:
            raise AefError(f"git checkout failed: unknown commit {commit}")
        (repo / FAKE_HEAD_FILE).write_text(self._lands_on or commit)

    def head(self, repo: Path) -> str:
        self.calls.append(("head", str(repo)))
        marker = repo / FAKE_HEAD_FILE
        if not marker.is_file():
            raise AefError(f"{repo} is not a git checkout")
        return marker.read_text().strip()


@dataclass
class FakeFront:
    port: int
    closed: int = 0

    @property
    def endpoint(self) -> str:
        return f"https://127.0.0.1:{self.port}"

    def close(self) -> None:
        self.closed += 1


@dataclass
class FakeFrontFactory:
    """A FrontFactory that listens nowhere. Front n gets port first_port + n."""

    first_port: int = 45000
    fronts: list[FakeFront] = field(default_factory=list)
    upstream_ports: list[int] = field(default_factory=list)
    cas: list[RunCA] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def __call__(self, upstream_port: int, ca: RunCA) -> FakeFront:
        with self._lock:
            front = FakeFront(self.first_port + len(self.fronts))
            self.fronts.append(front)
            self.upstream_ports.append(upstream_port)
            self.cas.append(ca)
            return front


def healthy_probe(url: str, *, ca_file: str | None, timeout_s: float) -> int:
    return 200


def dead_probe(url: str, *, ca_file: str | None, timeout_s: float) -> int:
    raise ConnectionRefusedError(111, "Connection refused")


@dataclass
class Seen:
    method: str
    path: str
    headers: list[tuple[str, str]]
    body: bytes


class FakeEmulator:
    """A plain-HTTP server on 127.0.0.1 that records each request and answers `response` verbatim."""

    def __init__(self, response: bytes | None = None, *, delay_s: float = 0.0) -> None:
        body = b'{"QueueUrl":"http://127.0.0.1/000000000000/q"}'
        self.response = response or (
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: application/x-amz-json-1.0\r\n"
            b"x-amzn-RequestId: 0f0e0d0c-0001\r\n"
            b"Content-Length: " + str(len(body)).encode() + b"\r\n"
            b"Connection: close\r\n\r\n" + body
        )
        self.seen: list[Seen] = []
        emulator = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _answer(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                emulator.seen.append(
                    Seen(self.command, self.path, list(self.headers.items()), body)
                )
                if delay_s:
                    threading.Event().wait(delay_s)
                self.wfile.write(emulator.response)
                self.wfile.flush()
                self.close_connection = True

            do_GET = do_POST = do_PUT = do_DELETE = _answer

            def log_message(self, format: str, *args: Any) -> None:
                return

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.port: int = self._server.server_address[1]
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )

    def __enter__(self) -> Self:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


class RawUpstream:
    """A TCP server on 127.0.0.1: reads exactly `expect` bytes, records them, replies, closes."""

    def __init__(self, expect: int, reply: bytes) -> None:
        self.received: list[bytes] = []
        upstream = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                sock: socket.socket = self.request
                sock.settimeout(10)
                data = b""
                while len(data) < expect:
                    chunk = sock.recv(65536)
                    if not chunk:
                        break
                    data += chunk
                upstream.received.append(data)
                sock.sendall(reply)

        class Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._server = Server(("127.0.0.1", 0), Handler)
        self.port: int = self._server.server_address[1]
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )

    def __enter__(self) -> Self:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


def free_port() -> int:
    """A loopback port nothing listens on (closed again before returning)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])
