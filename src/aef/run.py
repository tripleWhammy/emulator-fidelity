"""Runs the selected tests against one target and writes its results."""

from __future__ import annotations

import fcntl
import os
import re
import threading
from collections.abc import Generator
from concurrent.futures import Future, ThreadPoolExecutor, wait
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from aef import classify as _classify
from aef import home as _home
from aef import results as _results
from aef import runner as _runner
from aef import runtime as _runtime
from aef import tlsfront as _tlsfront
from aef.errors import AefError
from aef.runner import DEFAULT_TIMEOUT_S
from aef.runtime import ContainerRuntime, Probe
from aef.suite import PINNED_COMMIT, Selection, SuiteTest
from aef.system import Clock, Process
from aef.targets import TLS_NATIVE, Target, require_digest
from aef.tlsfront import FrontFactory

UNHEALTHY_LIMIT = 3
REPORTS_DIR = "reports"
LOCK_NAME = ".lock"
MAX_JOBS = 32
DETAIL_NOT_STARTED = "container did not start"
DETAIL_NOT_HEALTHY = "target never became healthy"

_KEY_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*(/[A-Za-z0-9][A-Za-z0-9._-]*)*")
_NOT_STARTED = _classify.Verdict(_classify.HARNESS, "target_not_started", DETAIL_NOT_STARTED)
_NOT_HEALTHY = _classify.Verdict(_classify.HARNESS, "target_not_healthy", DETAIL_NOT_HEALTHY)
_EXCLUDED = _classify.Verdict(_classify.EXCLUDED, "out_of_scope_service")


@dataclass(frozen=True)
class RunPlan:
    target: Target
    selection: Selection
    services: tuple[str, ...]
    suite_dir: Path
    out_dir: Path
    fresh: str = "per-test"
    jobs: int = 1
    timeout_s: int = DEFAULT_TIMEOUT_S
    suite_commit: str = PINNED_COMMIT


def report_name(key: str) -> str:
    if _KEY_RE.fullmatch(key) is None:
        raise ValueError(f"not a manifest key: {key!r}")
    return key.replace("/", "__") + ".json"


# One test's outcome: its verdict and how long the runner took (0 when it did not run).
_Outcome = tuple[_classify.Verdict, int]


def _check_plan(plan: RunPlan) -> None:
    if not 1 <= plan.jobs <= MAX_JOBS:
        raise ValueError(f"jobs must be from 1 to {MAX_JOBS}: {plan.jobs}")
    if plan.fresh not in _results.FRESH_MODES:
        raise ValueError(f"fresh must be one of {', '.join(_results.FRESH_MODES)}: {plan.fresh!r}")
    if plan.timeout_s < 1:
        raise ValueError(f"timeout_s must be at least 1: {plan.timeout_s}")


def _read_native_ca(target: Target) -> bytes:
    if target.ca_file is None:
        raise AefError(f"target {target.name} uses tls: {TLS_NATIVE} but names no ca_file")
    path = Path(target.ca_file)
    limit = _home.MAX_CA_BYTES
    try:
        with path.open("rb") as handle:
            data = handle.read(limit + 1)
    except OSError as error:
        raise AefError(f"cannot read the CA file {path}: {error.strerror or error}") from error
    if len(data) > limit:
        raise AefError(f"the CA file {path} is larger than {limit} bytes")
    return data


@contextmanager
def _locked(folder: Path) -> Generator[None, None, None]:
    """Hold an exclusive lock on the target's output folder, then clear its old raw reports."""
    try:
        folder.mkdir(parents=True, exist_ok=True)
        fd = os.open(folder / LOCK_NAME, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o644)
    except OSError as error:
        raise AefError(f"cannot lock {folder}: {error.strerror or error}") from error
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise AefError(f"another run is writing {folder}") from None
        except OSError as error:
            raise AefError(f"cannot lock {folder}: {error.strerror or error}") from error
        _clear_reports(folder / REPORTS_DIR)
        yield
    finally:
        os.close(fd)


def _clear_reports(reports: Path) -> None:
    try:
        if not reports.is_dir() or reports.is_symlink():
            return
        for entry in reports.iterdir():
            if entry.is_symlink() or not entry.is_dir():
                entry.unlink()
    except OSError as error:
        raise AefError(f"cannot clear {reports}: {error.strerror or error}") from error


class _Breaker:
    """Stops starting containers for a target that has never come up UNHEALTHY_LIMIT times running."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._healthy = False
        self._count = 0
        self._tripped: _classify.Verdict | None = None

    def tripped(self) -> _classify.Verdict | None:
        with self._lock:
            return self._tripped

    def healthy(self) -> None:
        with self._lock:
            self._healthy = True

    def down(self, verdict: _classify.Verdict) -> None:
        with self._lock:
            if self._healthy or self._tripped is not None:
                return
            self._count += 1
            if self._count >= UNHEALTHY_LIMIT:
                self._tripped = verdict


class _Run:
    def __init__(
        self,
        plan: RunPlan,
        *,
        runtime: ContainerRuntime,
        process: Process,
        clock: Clock,
        front: FrontFactory,
        probe: Probe,
        home_base: Path | None,
        native_ca: bytes | None,
        run_ca: _tlsfront.RunCA | None,
    ) -> None:
        self.plan = plan
        self.runtime = runtime
        self.process = process
        self.clock = clock
        self.front = front
        self.probe = probe
        self.home_base = home_base
        self.native_ca = native_ca
        self.run_ca = run_ca
        self.reports = plan.out_dir / plan.target.name / REPORTS_DIR
        self.breaker = _Breaker()
        self.stop = threading.Event()

    def units(self) -> list[tuple[SuiteTest, ...]]:
        tests = sorted(self.plan.selection.selected, key=lambda t: t.key)
        if self.plan.fresh == "per-test":
            return [(test,) for test in tests]
        services = sorted({test.service for test in tests})
        return [tuple(t for t in tests if t.service == service) for service in services]

    def guarded(self, unit: tuple[SuiteTest, ...]) -> dict[str, _Outcome] | None:
        """One unit; an error in it stops further units from starting."""
        if self.stop.is_set():
            return None
        finished = False
        try:
            outcome = self.unit(unit)
            finished = True
            return outcome
        finally:
            if not finished:
                self.stop.set()

    def unit(self, unit: tuple[SuiteTest, ...]) -> dict[str, _Outcome]:
        tripped = self.breaker.tripped()
        if tripped is not None:
            return _all(unit, tripped)
        target = self.plan.target
        try:
            container = self.runtime.start(_runtime.container_spec(target))
        except _runtime.ContainerStartError:
            self.breaker.down(_NOT_STARTED)
            return _all(unit, _NOT_STARTED)
        try:
            if not _runtime.wait_healthy(container, target, clock=self.clock, probe=self.probe):
                self.breaker.down(_NOT_HEALTHY)
                return _all(unit, _NOT_HEALTHY)
            self.breaker.healthy()
            return self.with_endpoint(unit, container.port)
        finally:
            self.runtime.remove(container)

    def with_endpoint(self, unit: tuple[SuiteTest, ...], port: int) -> dict[str, _Outcome]:
        if self.run_ca is None:
            assert self.native_ca is not None
            return self.with_home(unit, f"https://{_runtime.LOOPBACK}:{port}", self.native_ca)
        try:
            started = self.front(port, self.run_ca)
        except Exception as error:
            raise AefError(f"cannot start the TLS front for port {port}: {error}") from error
        try:
            return self.with_home(unit, started.endpoint, self.run_ca.cert_pem)
        finally:
            started.close()

    def with_home(
        self, unit: tuple[SuiteTest, ...], endpoint: str, ca_pem: bytes
    ) -> dict[str, _Outcome]:
        target = self.plan.target
        keys: dict[str, str] = {}
        if target.access_key is not None and target.secret_key is not None:
            keys = {"access_key": target.access_key, "secret_key": target.secret_key}
        with _home.run_home(ca_pem, base=self.home_base, **keys) as run_home:
            outcomes: dict[str, _Outcome] = {}
            for test in unit:
                request = _runner.RunnerRequest(
                    test.path,
                    endpoint,
                    run_home,
                    # Absolute: the runner's working directory is the suite.
                    (self.reports / report_name(test.key)).absolute(),
                    self.plan.suite_dir.absolute(),
                    timeout_s=self.plan.timeout_s,
                )
                result = _runner.run_test(request, process=self.process, clock=self.clock)
                outcomes[test.key] = (_classify.classify(result), result.duration_ms)
            return outcomes

    def execute(self) -> dict[str, _Outcome]:
        units = self.units()
        futures: list[Future[dict[str, _Outcome] | None]] = []
        executor = ThreadPoolExecutor(max_workers=self.plan.jobs)
        try:
            futures = [executor.submit(self.guarded, unit) for unit in units]
            wait(futures)
        finally:
            # Leaving early (an interrupt here): start no further unit, but wait for the
            # running ones, so their cleanup has run before the lock is released.
            self.stop.set()
            executor.shutdown(wait=True, cancel_futures=True)
        outcomes: dict[str, _Outcome] = {}
        for future in futures:
            if future.cancelled():
                continue
            error = future.exception()
            if error is not None:
                raise error
            done = future.result()
            if done is not None:
                outcomes.update(done)
        return outcomes


def _all(unit: tuple[SuiteTest, ...], verdict: _classify.Verdict) -> dict[str, _Outcome]:
    return {test.key: (verdict, 0) for test in unit}


def _row(test: SuiteTest, verdict: _classify.Verdict, duration_ms: int) -> _results.ResultRow:
    return _results.ResultRow(
        row=test.key,
        kind=test.kind,
        service=test.service,
        cls=verdict.cls,
        reason=verdict.reason,
        detail=verdict.detail,
        duration_ms=duration_ms,
        operation=verdict.operation,
        path=test.path,
    )


def run_target(
    plan: RunPlan,
    *,
    runtime: ContainerRuntime,
    process: Process,
    clock: Clock,
    front: FrontFactory,
    probe: Probe,
    home_base: Path | None = None,
) -> dict[str, Any]:
    _check_plan(plan)
    require_digest(plan.target)
    native_ca = _read_native_ca(plan.target) if plan.target.tls == TLS_NATIVE else None
    runtime.check()
    with _locked(plan.out_dir / plan.target.name):
        run_at = _results.format_run_at(clock.utc_now())
        run_ca = None if native_ca is not None else _tlsfront.make_run_ca(clock.utc_now())
        outcomes = _Run(
            plan,
            runtime=runtime,
            process=process,
            clock=clock,
            front=front,
            probe=probe,
            home_base=home_base,
            native_ca=native_ca,
            run_ca=run_ca,
        ).execute()
        rows = [_row(test, *outcomes[test.key]) for test in plan.selection.selected]
        rows += [_row(test, _EXCLUDED, 0) for test in plan.selection.excluded]
        meta = _results.RunMeta(plan.target, plan.services, plan.suite_commit, run_at, plan.fresh)
        doc = _results.build_document(meta, rows)
        _results.write_results(doc, plan.out_dir)
        return doc
