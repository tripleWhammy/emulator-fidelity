"""Builds and runs the fidelity-tests-runner command; reads its report."""

from __future__ import annotations

import json
import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from aef.home import RunHome
from aef.system import Clock, Process

# --no-sync: the suite's environment is synced once beforehand, not by concurrent runs.
RUNNER_PREFIX = ("uv", "run", "--no-sync", "--project")
RUNNER_NAME = "fidelity-tests-runner"
OPT_ENDPOINT = "--endpoint"
OPT_REPORT = "--report"
OPT_HOME = "--emulator-home"
OPT_KEY_FILE = "--credentials-file"
OPT_CA_BUNDLE = "--ca-bundle"
OPT_REGION = "--region"
OPT_TIMEOUT = "--timeout"
FORBIDDEN_OPTION = "--no-verify-ssl"
EXIT_PASSED = 0
EXIT_INVALID = 2
EXIT_FAILED = 11
EXIT_ERROR = 12
EXIT_TEARDOWN = 13
REPORT_SCHEMA = "fidelity-tests-runner/report/v1"
VERDICTS = ("passed", "failed", "error")
# The runner's finer outcomes (its verdicts.py).
KINDS = (
    "passed",
    "failed",
    "published_url",
    "timeout",
    "target_error",
    "not_implemented",
    "not_up",
    "runner_fault",
    "tool_missing",
    "unloadable",
)
# Exceptions of a behavioral test that mean the endpoint gave no HTTP answer.
NO_ANSWER_EXCEPTIONS = ("ConnectionClosedError", "ConnectTimeoutError", "EndpointConnectionError")
DEFAULT_REGION = "us-east-1"
DEFAULT_TIMEOUT_S = 120
GRACE_S = 30
MAX_REPORT_BYTES = 8 * 1024 * 1024
MAX_STEPS = 10_000
STDERR_TAIL_CHARS = 2000


class ReportError(ValueError):
    """The report file is not a report this harness can read."""


@dataclass(frozen=True)
class Step:
    index: int
    operation: str = ""
    status: int | None = None  # the HTTP status the target answered with; None: no answer
    error_code: str | None = None
    diverged: bool = False
    detail: str = ""


@dataclass(frozen=True)
class Report:
    verdict: str
    message: str = ""
    steps: tuple[Step, ...] = ()
    kind: str = ""
    operation: str = ""  # a behavioral test's failing operation
    no_answer: bool = False  # the request that failed got no HTTP answer


@dataclass(frozen=True)
class RunnerRequest:
    test_path: str
    endpoint: str
    home: RunHome
    report_file: Path
    suite_dir: Path
    region: str = DEFAULT_REGION
    timeout_s: int = DEFAULT_TIMEOUT_S


@dataclass(frozen=True)
class RunnerOutcome:
    exit_code: int | None  # None: the runner was killed after its timeout
    report: Report | None = None
    report_error: str = ""
    stderr_tail: str = ""
    duration_ms: int = 0


_ENDPOINT_RE = re.compile(r"^https://127\.0\.0\.1:[0-9]{1,5}$")
_TEST_PATH_RE = re.compile(r"^[A-Za-z0-9_./-]+$")
_REGION_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")


def _check_request(req: RunnerRequest) -> None:
    if not _ENDPOINT_RE.fullmatch(req.endpoint):
        raise ValueError("endpoint must be https://127.0.0.1:<port>")
    path = req.test_path
    if (
        not path
        or not _TEST_PATH_RE.fullmatch(path)
        or path.startswith(("/", "-"))
        or ".." in path.split("/")
    ):
        raise ValueError("unsafe test path")
    if not _REGION_RE.fullmatch(req.region):
        raise ValueError("invalid region")
    if req.timeout_s < 1:
        raise ValueError("timeout must be at least 1 second")


def build_command(req: RunnerRequest) -> list[str]:
    _check_request(req)
    return [
        *RUNNER_PREFIX,
        str(req.suite_dir),
        RUNNER_NAME,
        "run",
        req.test_path,
        OPT_ENDPOINT,
        req.endpoint,
        OPT_REPORT,
        str(req.report_file),
        OPT_HOME,
        str(req.home.root),
        OPT_KEY_FILE,
        str(req.home.key_file),
        OPT_CA_BUNDLE,
        str(req.home.ca_file),
        OPT_REGION,
        req.region,
        OPT_TIMEOUT,
        str(req.timeout_s),
    ]


def _plain_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _object(value: Any, what: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ReportError(f"{what} must be a JSON object")
    return cast("dict[str, Any]", value)


def _optional_str(item: dict[str, Any], key: str, what: str) -> str:
    """A string field that may be absent or null."""
    value = item.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ReportError(f"{what}: {key} must be a string")
    return value


def _parse_step(value: Any, position: int) -> tuple[Step, bool]:
    """One wire step, and whether it failed without an HTTP answer."""
    what = f"steps[{position}]"
    item = _object(value, what)
    index = item.get("index")
    if not _plain_int(index):
        raise ReportError(f"{what}: index must be an integer")
    status = item.get("status")
    if status is not None and not _plain_int(status):
        raise ReportError(f"{what}: status must be an integer or null")
    passed = item.get("passed")
    if not isinstance(passed, bool):
        raise ReportError(f"{what}: passed must be a boolean")
    service = _optional_str(item, "service", what)
    operation = _optional_str(item, "operation", what)
    transport = _optional_str(item, "transport_error", what)
    step = Step(
        index=cast("int", index),
        operation=f"{service}:{operation}" if service and operation else operation,
        status=status,
        diverged=not passed,
        detail=transport,
    )
    return step, not passed and bool(transport) and status is None


def parse_report(data: bytes) -> Report:
    if len(data) > MAX_REPORT_BYTES:
        raise ReportError("report too large")
    if not data.strip():
        raise ReportError("report is empty")
    try:
        loaded: Any = json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise ReportError("report is not valid UTF-8 JSON") from exc
    doc = _object(loaded, "report")
    if doc.get("schema") != REPORT_SCHEMA:
        raise ReportError(f"report schema is not {REPORT_SCHEMA}")
    shape = doc.get("kind")
    if shape not in ("wire", "behavioral"):
        raise ReportError("report kind must be wire or behavioral")
    name = "fixture" if shape == "wire" else "check"
    entry = _object(doc.get(name), name)
    verdict = entry.get("verdict")
    if not isinstance(verdict, str) or verdict not in VERDICTS:
        raise ReportError("report verdict missing or not one of " + ", ".join(VERDICTS))
    kind = entry.get("kind")
    if not isinstance(kind, str) or kind not in KINDS:
        raise ReportError("report outcome kind missing or unknown")
    message = _optional_str(entry, "detail", name)
    if shape == "wire":
        raw: Any = entry.get("steps", [])
        if not isinstance(raw, list):
            raise ReportError("report steps must be a list")
        items = cast("list[Any]", raw)
        if len(items) > MAX_STEPS:
            raise ReportError("report has too many steps")
        parsed = [_parse_step(item, pos) for pos, item in enumerate(items)]
        first = next(((step, silent) for step, silent in parsed if step.diverged), None)
        return Report(
            verdict=verdict,
            message=message,
            steps=tuple(step for step, _ in parsed),
            kind=kind,
            no_answer=first is not None and first[1],
        )
    site = _object(entry.get("site") or {}, "check: site")
    exception = _optional_str(site, "exception", "site")
    operation = _optional_str(site, "error_operation", "site")
    service = _optional_str(entry, "service", name)
    # A behavioral detail is a traceback: its last line says what went wrong.
    lines = [line.strip() for line in message.splitlines() if line.strip()]
    summary = lines[-1] if lines else ""
    if exception == "AssertionError":
        summary = f"AssertionError: {_optional_str(site, 'source', 'site')}"
    return Report(
        verdict=verdict,
        message=summary,
        kind=kind,
        operation=f"{service}:{operation}" if service and operation else operation,
        no_answer=exception in NO_ANSWER_EXCEPTIONS,
    )


def runner_env(environ: Mapping[str, str]) -> dict[str, str]:
    return {k: v for k, v in environ.items() if not k.upper().startswith("AWS_")}


def _read_report(path: Path) -> tuple[Report | None, str]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None, "missing"
    except OSError as exc:
        return None, "not a regular file" if exc.errno in (40, 21, 6) else str(exc)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None, "not a regular file"
        with os.fdopen(fd, "rb", closefd=False) as handle:
            data = handle.read(MAX_REPORT_BYTES + 1)
    except OSError as exc:
        return None, str(exc)
    finally:
        os.close(fd)
    try:
        return parse_report(data), ""
    except ReportError as exc:
        return None, str(exc)


def run_test(
    req: RunnerRequest,
    *,
    process: Process,
    clock: Clock,
    environ: Mapping[str, str] | None = None,
) -> RunnerOutcome:
    argv = build_command(req)
    req.report_file.parent.mkdir(parents=True, exist_ok=True)
    req.report_file.unlink(missing_ok=True)
    start = clock.monotonic()
    result = process.run(
        argv,
        timeout_s=req.timeout_s + GRACE_S,
        env=runner_env(environ if environ is not None else os.environ),
        cwd=req.suite_dir,
    )
    duration_ms = round((clock.monotonic() - start) * 1000)
    report, report_error = _read_report(req.report_file)
    return RunnerOutcome(
        exit_code=result.returncode,
        report=report,
        report_error=report_error,
        stderr_tail=result.stderr[-STDERR_TAIL_CHARS:],
        duration_ms=duration_ms,
    )
