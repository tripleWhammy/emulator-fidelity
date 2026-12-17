"""B15: running the selected tests against one target."""

from __future__ import annotations

import fcntl
import http.client
import io
import ssl
import stat
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from aef import cli, results
from aef.cli import Deps
from aef.errors import AefError
from aef.home import FAKE_ACCESS_KEY_ID, FAKE_SECRET_ACCESS_KEY
from aef.run import (
    DETAIL_NOT_HEALTHY,
    DETAIL_NOT_STARTED,
    LOCK_NAME,
    MAX_JOBS,
    REPORTS_DIR,
    UNHEALTHY_LIMIT,
    RunPlan,
    report_name,
    run_target,
)
from aef.runner import OPT_CA_BUNDLE, OPT_ENDPOINT, OPT_HOME, OPT_KEY_FILE, OPT_TIMEOUT
from aef.runtime import LOOPBACK, FakeRuntime
from aef.suite import PINNED_COMMIT, Selection, SuiteTest
from aef.system import ProcessResult
from tests.conftest import HermeticGuard
from tests.fakes import (
    CERT_PEM,
    OTHER_COMMIT,
    T0,
    Call,
    FakeClock,
    FakeEmulator,
    FakeFrontFactory,
    FakeGit,
    FakeProcess,
    FakeRunner,
    dead_probe,
    fake_checkout,
    healthy_probe,
    make_target,
    option,
    report_bytes,
    targets_yaml,
)


def suite_test(key: str, *operations: str, kind: str = "wire") -> SuiteTest:
    service = key.split("/")[0]
    return SuiteTest(key, kind, service, operations, (), f"tests/{kind}/{key}.json")


BASIC = suite_test("sqs/send-receive-basic", "sqs:CreateQueue", "sqs:SendMessage")
FIFO = suite_test("sqs/fifo-dedup-within-window", "sqs:SendMessage")
ONE = suite_test("sqs/one", "sqs:ListQueues")
TOPIC = suite_test("sns/topic-attributes", "sns:GetTopicAttributes")
LAMBDA = suite_test("sqs/lambda-event-source", "lambda:CreateEventSourceMapping", kind="behavioral")
SELECTED = (BASIC, FIFO, ONE, TOPIC)
CANNED: dict[str, tuple[int | None, bytes | None]] = {
    BASIC.path: (0, report_bytes("passed.json")),
    FIFO.path: (11, report_bytes("failed-diverged.json")),
    TOPIC.path: (11, report_bytes("failed-unimplemented.json")),
    ONE.path: (11, report_bytes("error-connection-refused.json")),
}
EXPECTED = {
    "sqs/send-receive-basic": ("passed", ""),
    "sqs/fifo-dedup-within-window": ("failed", "step_diverged"),
    "sns/topic-attributes": ("failed", "unimplemented"),
    "sqs/one": ("harness", "no_answer"),
    "sqs/lambda-event-source": ("excluded", "out_of_scope_service"),
}


class Rig:
    """Everything one run needs, faked, with the records the tests read."""

    def __init__(self, tmp_path: Path, **runner_options: Any) -> None:
        self.tmp_path = tmp_path
        self.clock = FakeClock()
        self.runtime = FakeRuntime(port=40123)
        self.fronts = FakeFrontFactory()
        self.process: Any = FakeRunner(CANNED, clock=self.clock, **runner_options)
        self.probe: Any = healthy_probe
        self.home_base = tmp_path / "homes"
        self.home_base.mkdir(mode=0o700, parents=True, exist_ok=True)

    def plan(self, **over: Any) -> RunPlan:
        values: dict[str, Any] = {
            "target": make_target("floci"),
            "selection": Selection(selected=SELECTED, excluded=(LAMBDA,)),
            "services": ("sqs", "sns"),
            "suite_dir": self.tmp_path / "suite",
            "out_dir": self.tmp_path / "out",
        }
        values.update(over)
        return RunPlan(**values)

    def run(self, **over: Any) -> dict[str, Any]:
        return run_target(
            self.plan(**over),
            runtime=self.runtime,
            process=self.process,
            clock=self.clock,
            front=self.fronts,
            probe=self.probe,
            home_base=self.home_base,
        )

    def cleaned_up(self) -> bool:
        return (
            self.runtime.running() == ()
            and all(front.closed >= 1 for front in self.fronts.fronts)
            and list(self.home_base.iterdir()) == []
        )


def classes(doc: dict[str, Any]) -> dict[str, tuple[str, str]]:
    return {r["row"]: (r["class"], r["reason"]) for r in doc["results"]}


def many(count: int) -> tuple[SuiteTest, ...]:
    return tuple(suite_test(f"sqs/t{n:02d}", "sqs:ListQueues") for n in range(count))


# --- one run


def test_o11_b15_run_classifies_every_test_and_writes_results(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    doc = rig.run()
    assert classes(doc) == EXPECTED
    path = tmp_path / "out" / "floci" / "results.json"
    assert results.load_results(path) == doc
    assert doc["run_at"] == results.format_run_at(T0)
    assert doc["services"] == ["sqs", "sns"] and doc["fresh"] == "per-test"
    assert doc["suite"]["commit"] == PINNED_COMMIT
    assert rig.cleaned_up()


def test_o11_b15_canned_reports_give_the_pass_rate_and_harness_share(tmp_path: Path) -> None:
    summary = Rig(tmp_path).run()["summary"]
    assert (summary["passed"], summary["failed"], summary["harness"], summary["excluded"]) == (
        1, 2, 1, 1,
    )  # fmt: skip
    assert summary["pass_rate"] == 0.3333
    assert summary["harness_share"] == 0.25


def test_o11_b15_rows_carry_kind_path_operation_and_duration(tmp_path: Path) -> None:
    rig = Rig(tmp_path, seconds=0.25)
    rows = {r["row"]: r for r in rig.run()["results"]}
    fifo = rows["sqs/fifo-dedup-within-window"]
    assert fifo["operation"] == "sqs:SendMessage"
    assert fifo["detail"].startswith("step 4 task/sqs.SendMessage: status 200, expected 400")
    assert fifo["path"] == FIFO.path and fifo["kind"] == "wire" and fifo["duration_ms"] == 250
    skipped = rows["sqs/lambda-event-source"]
    assert skipped["kind"] == "behavioral" and skipped["duration_ms"] == 0
    assert skipped["path"] == LAMBDA.path


def test_o11_b15_per_test_mode_gives_every_test_a_fresh_container_on_loopback(
    tmp_path: Path,
) -> None:
    rig = Rig(tmp_path)
    rig.run()
    assert len(rig.runtime.specs) == len(SELECTED)
    for spec in rig.runtime.specs:
        assert spec.publish_host == LOOPBACK
        assert spec.image == f"example/floci@{make_target().digest}"
        assert spec.port == 4566 and spec.target == "floci"
    assert sorted(rig.runtime.removed) == [f"fake-{n}" for n in range(1, len(SELECTED) + 1)]
    assert rig.fronts.upstream_ports == [40123] * len(SELECTED)
    assert len({id(ca) for ca in rig.fronts.cas}) == 1


def test_o11_b15_per_service_mode_shares_one_container_per_service(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    doc = rig.run(fresh="per-service")
    assert len(rig.runtime.specs) == 2 and len(rig.fronts.fronts) == 2
    assert classes(doc) == EXPECTED and doc["fresh"] == "per-service"
    endpoints = {rig.process.path_of(c): option(c.argv, OPT_ENDPOINT) for c in rig.process.calls}
    assert endpoints[BASIC.path] == endpoints[FIFO.path] == endpoints[ONE.path]
    assert endpoints[TOPIC.path] != endpoints[BASIC.path]
    assert rig.cleaned_up()


def test_o11_b15_runner_gets_the_front_endpoint_and_a_private_home(tmp_path: Path) -> None:
    seen: list[tuple[str, int, int, str, bytes]] = []

    def inspect(call: Call) -> None:
        key_file = Path(option(call.argv, OPT_KEY_FILE))
        ca_file = Path(option(call.argv, OPT_CA_BUNDLE))
        assert key_file.parent == ca_file.parent == Path(option(call.argv, OPT_HOME))
        seen.append(
            (
                option(call.argv, OPT_ENDPOINT),
                stat.S_IMODE(key_file.stat().st_mode),
                stat.S_IMODE(key_file.parent.stat().st_mode),
                key_file.read_text(),
                ca_file.read_bytes(),
            )
        )

    rig = Rig(tmp_path, on_call=inspect)
    rig.run(selection=Selection(selected=(ONE,), excluded=()), timeout_s=45)
    ((endpoint, key_mode, dir_mode, key_text, ca_bytes),) = seen
    assert endpoint == rig.fronts.fronts[0].endpoint == "https://127.0.0.1:45000"
    assert (key_mode, dir_mode) == (0o600, 0o700)
    assert key_text == (
        f"aws_access_key_id={FAKE_ACCESS_KEY_ID}\naws_secret_access_key={FAKE_SECRET_ACCESS_KEY}\n"
    )
    assert ca_bytes == rig.fronts.cas[0].cert_pem
    (call,) = rig.process.calls
    assert option(call.argv, OPT_TIMEOUT) == "45"
    assert call.cwd == tmp_path / "suite"
    assert rig.cleaned_up()


def test_o11_b15_raw_reports_are_kept_beside_the_results(tmp_path: Path) -> None:
    Rig(tmp_path).run()
    reports = tmp_path / "out" / "floci" / REPORTS_DIR
    assert sorted(p.name for p in reports.iterdir()) == [
        "sns__topic-attributes.json",
        "sqs__fifo-dedup-within-window.json",
        "sqs__one.json",
        "sqs__send-receive-basic.json",
    ]
    assert (reports / "sqs__one.json").read_bytes() == report_bytes("error-connection-refused.json")


def test_o11_b15_report_name_flattens_the_key() -> None:
    assert report_name("sqs/fifo-dedup-within-window") == "sqs__fifo-dedup-within-window.json"


@pytest.mark.parametrize("key", ["../x", "a/../b", "", "/abs", "a\\b", "a/b/", ".hidden", "a b"])
def test_o11_b15_report_name_rejects_a_key_that_could_leave_the_folder(key: str) -> None:
    with pytest.raises(ValueError):
        report_name(key)


# --- targets that do not come up


def test_o11_b15_unhealthy_target_makes_every_test_harness_and_stops_starting(
    tmp_path: Path,
) -> None:
    rig = Rig(tmp_path)
    rig.probe = dead_probe
    doc = rig.run(selection=Selection(selected=many(10), excluded=(LAMBDA,)))
    rows = classes(doc)
    assert rows.pop("sqs/lambda-event-source") == ("excluded", "out_of_scope_service")
    assert set(rows.values()) == {("harness", "target_not_healthy")} and len(rows) == 10
    assert len(rig.runtime.specs) == UNHEALTHY_LIMIT
    assert rig.process.calls == [] and rig.fronts.fronts == []
    assert rig.cleaned_up()
    harness = [r for r in doc["results"] if r["class"] == "harness"]
    assert {(r["detail"], r["operation"], r["duration_ms"]) for r in harness} == {
        (DETAIL_NOT_HEALTHY, "", 0)
    }
    skipped = next(r for r in doc["results"] if r["class"] == "excluded")
    assert (skipped["detail"], skipped["operation"]) == ("", "")


def test_o11_b15_a_target_that_came_up_once_is_always_tried_again(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    answers = iter([200])

    def flaky(url: str, *, ca_file: str | None, timeout_s: float) -> int:
        try:
            return next(answers)
        except StopIteration:
            raise ConnectionRefusedError(111, "refused") from None

    rig.probe = flaky
    doc = rig.run(selection=Selection(selected=many(6), excluded=()))
    assert len(rig.runtime.specs) == 6
    assert sorted(classes(doc).values()) == [("harness", "target_not_healthy")] * 5 + [
        ("passed", "")
    ]
    assert rig.cleaned_up()


def test_o11_b15_a_container_that_does_not_start_is_harness_not_a_crash(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.runtime = FakeRuntime(fail_starts=1)
    doc = rig.run(selection=Selection(selected=many(3), excluded=()))
    assert sorted(classes(doc).values()) == [
        ("harness", "target_not_started"),
        ("passed", ""),
        ("passed", ""),
    ]
    assert rig.cleaned_up()


def test_o11_b15_a_target_that_never_starts_stops_being_started(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.runtime = FakeRuntime(fail_starts=1000)
    doc = rig.run(selection=Selection(selected=many(8), excluded=()))
    assert set(classes(doc).values()) == {("harness", "target_not_started")}
    assert len(rig.runtime.specs) == UNHEALTHY_LIMIT
    assert {r["detail"] for r in doc["results"]} == {DETAIL_NOT_STARTED}


def test_o11_b15_skipped_tests_take_the_reason_of_the_start_that_tripped_the_breaker(
    tmp_path: Path,
) -> None:
    rig = Rig(tmp_path)
    rig.runtime = FakeRuntime(fail_starts=UNHEALTHY_LIMIT - 1)
    rig.probe = dead_probe
    doc = rig.run(selection=Selection(selected=many(6), excluded=()))
    reasons = [r["reason"] for r in doc["results"]]
    assert reasons == ["target_not_started"] * (UNHEALTHY_LIMIT - 1) + ["target_not_healthy"] * (
        6 - UNHEALTHY_LIMIT + 1
    )
    assert len(rig.runtime.specs) == UNHEALTHY_LIMIT and rig.cleaned_up()


# --- failures part-way


def test_o11_b15_a_crashed_runner_is_a_row_and_the_container_is_removed(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.process = FakeRunner({ONE.path: (1, None)}, clock=rig.clock)
    doc = rig.run(selection=Selection(selected=(ONE, BASIC), excluded=()))
    assert classes(doc) == {
        "sqs/one": ("harness", "runner_crashed"),
        "sqs/send-receive-basic": ("passed", ""),
    }
    assert rig.cleaned_up()


def test_o11_b15_a_tool_error_from_the_runner_cleans_up_and_writes_nothing(tmp_path: Path) -> None:
    rig = Rig(tmp_path)

    def respond(call: Call) -> ProcessResult:
        raise AefError("uv: program not found")

    rig.process = FakeProcess(respond)
    with pytest.raises(AefError, match="uv"):
        rig.run()
    assert rig.cleaned_up()
    assert len(rig.runtime.specs) == 1, "no further test is started after a tool error"
    assert not (tmp_path / "out" / "floci" / "results.json").exists()


def test_o11_b15_a_failed_run_leaves_the_earlier_results_as_they_were(tmp_path: Path) -> None:
    earlier = Rig(tmp_path).run()
    path = tmp_path / "out" / "floci" / "results.json"
    before = path.read_bytes()
    rig = Rig(tmp_path)

    def respond(call: Call) -> ProcessResult:
        raise AefError("uv: program not found")

    rig.process = FakeProcess(respond)
    with pytest.raises(AefError):
        rig.run()
    assert path.read_bytes() == before and results.load_results(path) == earlier


def test_o11_b15_the_lock_is_held_while_tests_run(tmp_path: Path) -> None:
    lock = tmp_path / "out" / "floci" / LOCK_NAME
    seen: list[bool] = []

    def try_lock(call: Call) -> None:
        with lock.open("a") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                seen.append(True)
            else:
                seen.append(False)

    rig = Rig(tmp_path, on_call=try_lock)
    rig.run()
    assert seen == [True] * len(SELECTED)


def test_o11_b15_an_interrupt_removes_containers_fronts_and_homes(tmp_path: Path) -> None:
    def interrupt(call: Call) -> None:
        raise KeyboardInterrupt

    rig = Rig(tmp_path, on_call=interrupt)
    with pytest.raises(KeyboardInterrupt):
        rig.run()
    assert len(rig.runtime.specs) >= 1 and rig.cleaned_up()


def test_o11_b15_a_front_that_cannot_start_is_a_tool_error_after_cleanup(tmp_path: Path) -> None:
    rig = Rig(tmp_path)

    def no_front(upstream_port: int, ca: Any) -> Any:
        raise OSError(98, "Address already in use")

    with pytest.raises(AefError, match="front"):
        run_target(
            rig.plan(),
            runtime=rig.runtime,
            process=rig.process,
            clock=rig.clock,
            front=no_front,
            probe=rig.probe,
            home_base=rig.home_base,
        )
    assert rig.runtime.running() == () and list(rig.home_base.iterdir()) == []


def test_o11_b15_a_rerun_after_a_crash_gives_complete_results(tmp_path: Path) -> None:
    first = Rig(tmp_path)
    calls = 0

    def crash_on_second(call: Call) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise AefError("the machine went away")

    first.process = FakeRunner(CANNED, clock=first.clock, on_call=crash_on_second)
    with pytest.raises(AefError):
        first.run()
    assert not (tmp_path / "out" / "floci" / "results.json").exists()
    second = Rig(tmp_path)
    assert classes(second.run()) == EXPECTED
    reports = tmp_path / "out" / "floci" / REPORTS_DIR
    assert len(list(reports.iterdir())) == 4


def test_o11_b15_a_rerun_replaces_earlier_results_and_reports(tmp_path: Path) -> None:
    Rig(tmp_path).run()
    stale = tmp_path / "out" / "floci" / REPORTS_DIR / "sqs__gone-from-the-suite.json"
    stale.write_text("{}")
    later = Rig(tmp_path)
    later.clock = FakeClock(T0.replace(month=3))
    later.process = FakeRunner(CANNED, clock=later.clock)
    doc = later.run(selection=Selection(selected=(BASIC,), excluded=()))
    assert not stale.exists()
    assert [p.name for p in stale.parent.iterdir()] == ["sqs__send-receive-basic.json"]
    assert results.load_results(tmp_path / "out" / "floci" / "results.json") == doc
    assert doc["run_at"] == "2027-03-10T00:00:00Z"


def test_o11_b15_two_runs_cannot_write_one_target_folder_at_once(tmp_path: Path) -> None:
    folder = tmp_path / "out" / "floci"
    folder.mkdir(parents=True)
    rig = Rig(tmp_path)
    with (folder / LOCK_NAME).open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(AefError, match="another run"):
            rig.run()
        assert rig.runtime.specs == []
    assert classes(rig.run()) == EXPECTED


def test_o11_b15_docker_is_checked_before_anything_is_started_or_written(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.runtime = FakeRuntime(docker_missing=True)
    with pytest.raises(AefError, match="docker"):
        rig.run()
    assert rig.runtime.specs == [] and rig.process.calls == []
    assert not (tmp_path / "out" / "floci" / "results.json").exists()


def test_o11_b15_nothing_selected_writes_only_the_excluded_rows(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    doc = rig.run(selection=Selection(selected=(), excluded=(LAMBDA,)))
    assert classes(doc) == {"sqs/lambda-event-source": ("excluded", "out_of_scope_service")}
    assert rig.runtime.specs == []


@pytest.mark.parametrize(
    "over", [{"jobs": 0}, {"jobs": MAX_JOBS + 1}, {"fresh": "weekly"}, {"timeout_s": 0}]
)
def test_o11_b15_a_plan_out_of_range_is_rejected_before_any_work(
    tmp_path: Path, over: dict[str, Any]
) -> None:
    rig = Rig(tmp_path)
    with pytest.raises(ValueError):
        rig.run(**over)
    assert rig.runtime.specs == []


# --- native TLS and custom keys


def test_o11_b15_native_tls_skips_the_front_and_uses_the_targets_ca(tmp_path: Path) -> None:
    ca_path = tmp_path / "emulator-ca.pem"
    ca_path.write_bytes(CERT_PEM)
    seen: list[tuple[str, bytes]] = []

    def inspect(call: Call) -> None:
        seen.append(
            (option(call.argv, OPT_ENDPOINT), Path(option(call.argv, OPT_CA_BUNDLE)).read_bytes())
        )

    rig = Rig(tmp_path, on_call=inspect)
    target = make_target("aws-emulator", tls="native", ca_file=str(ca_path))
    doc = rig.run(target=target, selection=Selection(selected=(ONE,), excluded=()))
    assert seen == [("https://127.0.0.1:40123", CERT_PEM)]
    assert rig.fronts.fronts == []
    assert doc["target"]["tls"] == "native"


def test_o11_b15_native_tls_without_its_ca_file_fails_before_any_container(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    target = make_target("aws-emulator", tls="native", ca_file=str(tmp_path / "absent.pem"))
    with pytest.raises(AefError, match=r"absent\.pem"):
        rig.run(target=target)
    assert rig.runtime.specs == []


def test_o11_b15_a_targets_own_keys_reach_the_key_file(tmp_path: Path) -> None:
    seen: list[str] = []
    rig = Rig(
        tmp_path,
        on_call=lambda call: seen.append(Path(option(call.argv, OPT_KEY_FILE)).read_text()),
    )
    target = make_target("floci", access_key="LOCALKEY", secret_key="localsecret")
    rig.run(target=target, selection=Selection(selected=(ONE,), excluded=()))
    assert seen == ["aws_access_key_id=LOCALKEY\naws_secret_access_key=localsecret\n"]


# --- jobs


def concurrency_probe(jobs: int) -> tuple[Any, list[int]]:
    lock = threading.Lock()
    active = 0
    peak = [0]
    together = threading.Barrier(jobs) if jobs > 1 else None

    def on_call(call: Call) -> None:
        nonlocal active
        with lock:
            active += 1
            peak[0] = max(peak[0], active)
        try:
            if together is not None:
                together.wait(timeout=20)
        finally:
            with lock:
                active -= 1

    return on_call, peak


def test_o11_b15_jobs_run_that_many_tests_at_once(tmp_path: Path) -> None:
    on_call, peak = concurrency_probe(4)
    rig = Rig(tmp_path, on_call=on_call)
    doc = rig.run(selection=Selection(selected=many(8), excluded=()), jobs=4)
    assert peak[0] == 4
    assert [r["row"] for r in doc["results"]] == [t.key for t in many(8)]
    assert rig.cleaned_up()


def test_o11_b15_one_job_never_overlaps(tmp_path: Path) -> None:
    on_call, peak = concurrency_probe(1)
    rig = Rig(tmp_path, on_call=on_call)
    rig.run(selection=Selection(selected=many(5), excluded=()))
    assert peak[0] == 1


def test_o11_b15_jobs_do_not_change_the_digest(tmp_path: Path) -> None:
    serial = Rig(tmp_path / "a").run()
    parallel = Rig(tmp_path / "b").run(jobs=4)
    assert serial["results_digest"] == parallel["results_digest"]

    def timeless(doc: dict[str, Any]) -> list[dict[str, Any]]:
        return [{k: v for k, v in r.items() if k != "duration_ms"} for r in doc["results"]]

    assert timeless(serial) == timeless(parallel)


# --- the command


class Bench:
    """A targets file, a suite checkout and fake deps for `aef run`."""

    def __init__(self, tmp_path: Path, *, commit: str = PINNED_COMMIT, **entry: Any) -> None:
        tmp_path.mkdir(parents=True, exist_ok=True)
        self.tmp_path = tmp_path
        self.rig = Rig(tmp_path)
        self.suite = fake_checkout(tmp_path / "suite", commit)
        self.targets_file = tmp_path / "targets.yaml"
        self.targets_file.write_text(targets_yaml({"name": "floci", **entry}))
        self.out = tmp_path / "out"

    def deps(self, **over: Any) -> Deps:
        values: dict[str, Any] = {
            "stdout": io.StringIO(),
            "stderr": io.StringIO(),
            "git": FakeGit(),
            "runtime": self.rig.runtime,
            "process": self.rig.process,
            "clock": self.rig.clock,
            "front": self.rig.fronts,
            "probe": self.rig.probe,
            "home_base": self.rig.home_base,
        }
        values.update(over)
        return Deps(**values)

    def run(self, *more: str, deps: Deps | None = None) -> tuple[int, str, str]:
        given = deps or self.deps()
        code = cli.main(
            ["run", "--target", "floci", "--targets-file", str(self.targets_file),
             "--suite-dir", str(self.suite), "--out", str(self.out), *more],
            given,
        )  # fmt: skip
        assert isinstance(given.stdout, io.StringIO) and isinstance(given.stderr, io.StringIO)
        return code, given.stdout.getvalue(), given.stderr.getvalue()

    def doc(self) -> dict[str, Any]:
        return results.load_results(self.out / "floci" / "results.json")


def test_o11_b15_ac03_loopback_publish_front_endpoint_and_removal(tmp_path: Path) -> None:
    bench = Bench(tmp_path / "ok")
    code, _, _ = bench.run("--tests", "one.json")
    assert code == 0
    (spec,) = bench.rig.runtime.specs
    assert spec.publish_host == "127.0.0.1"
    (call,) = bench.rig.process.calls
    (front,) = bench.rig.fronts.fronts
    assert option(call.argv, OPT_ENDPOINT) == f"https://127.0.0.1:{front.port}"
    assert bench.rig.runtime.removed == ["fake-1"] and bench.rig.cleaned_up()
    assert [r["row"] for r in bench.doc()["results"]] == ["sqs/one"]

    failing = Bench(tmp_path / "failing")
    failing.rig.process = FakeRunner({ONE.path: (1, None)}, clock=failing.rig.clock)
    code, _, _ = failing.run("--tests", "one.json")
    assert code == 0
    assert failing.rig.runtime.removed == ["fake-1"] and failing.rig.cleaned_up()
    assert classes(failing.doc()) == {"sqs/one": ("harness", "runner_crashed")}


def test_o11_b15_ac09_never_healthy_is_all_harness_exit_0_and_removed(tmp_path: Path) -> None:
    bench = Bench(tmp_path)
    bench.rig.probe = dead_probe
    code, _, _ = bench.run()
    assert code == 0
    rows = classes(bench.doc())
    selected = {key: value for key, value in rows.items() if value[0] != "excluded"}
    assert len(selected) == 5
    assert set(selected.values()) == {("harness", "target_not_healthy")}
    assert bench.rig.runtime.specs and bench.rig.runtime.running() == ()


def test_o11_b15_ac10_results_validate_and_two_runs_share_a_digest(tmp_path: Path) -> None:
    first = Bench(tmp_path / "first")
    assert first.run()[0] == 0
    second = Bench(tmp_path / "second")
    second.rig.clock = FakeClock(T0.replace(year=2028))
    second.rig.process = FakeRunner(CANNED, clock=second.rig.clock, seconds=3.5)
    assert second.run("--jobs", "3")[0] == 0
    results.validate(first.doc())
    results.validate(second.doc())
    assert first.doc()["results_digest"] == second.doc()["results_digest"]
    assert first.doc()["run_at"] != second.doc()["run_at"]


def test_o11_b15_ac16_a_whole_run_stays_on_loopback_and_starts_no_tool(
    tmp_path: Path, hermetic: HermeticGuard
) -> None:
    statuses: list[int] = []

    def call_the_target(call: Call) -> None:
        port = int(option(call.argv, OPT_ENDPOINT).rsplit(":", 1)[1])
        context = ssl.create_default_context(cafile=option(call.argv, OPT_CA_BUNDLE))
        connection = http.client.HTTPSConnection("127.0.0.1", port, context=context, timeout=15)
        try:
            connection.request("POST", "/", body=b'{"Action":"ListQueues"}')
            statuses.append(connection.getresponse().status)
        finally:
            connection.close()

    with FakeEmulator() as emulator:
        bench = Bench(tmp_path)
        bench.rig.clock = FakeClock(datetime.now(UTC))
        bench.rig.runtime = FakeRuntime(port=emulator.port)
        bench.rig.process = FakeRunner(CANNED, clock=bench.rig.clock, on_call=call_the_target)
        code, _, err = bench.run("--tests", "sqs/*", deps=bench.deps(front=None, probe=None))
        assert (code, err) == (0, "")
        assert statuses == [200, 200, 200]
        posts = [seen for seen in emulator.seen if seen.method == "POST"]
        assert len(posts) == 3 and posts[0].body == b'{"Action":"ListQueues"}'
    assert hermetic.blocked == []
    assert bench.rig.runtime.running() == ()


def test_o11_b15_ac17_wrong_suite_commit_exits_2_before_any_container(tmp_path: Path) -> None:
    bench = Bench(tmp_path, commit=OTHER_COMMIT)
    code, out, err = bench.run()
    assert code == 2 and out == ""
    assert "commit" in err and OTHER_COMMIT[:12] in err
    assert bench.rig.runtime.specs == [] and bench.rig.process.calls == []
    assert not bench.out.exists()


def test_o11_b15_run_command_prints_counts_and_the_results_path(tmp_path: Path) -> None:
    bench = Bench(tmp_path)
    code, out, _ = bench.run()
    assert code == 0
    path = bench.out / "floci" / "results.json"
    assert out == f"floci: passed 2, failed 2, error 0, harness 1, excluded 2 -> {path}\n"
    assert classes(bench.doc())["sqs/lambda-event-source"] == ("excluded", "out_of_scope_service")
    assert classes(bench.doc())["sns/lambda-subscription"] == ("excluded", "out_of_scope_service")
    assert "lambda/invoke-basic" not in classes(bench.doc())
    assert "kinesis/put-get-records" not in classes(bench.doc())


def test_o11_b15_run_command_limits_services_and_passes_fresh_and_timeout(tmp_path: Path) -> None:
    bench = Bench(tmp_path)
    code, _, _ = bench.run("--services", "sns", "--fresh", "per-service", "--timeout", "33")
    assert code == 0
    doc = bench.doc()
    assert doc["services"] == ["sns"] and doc["fresh"] == "per-service"
    assert {r["service"] for r in doc["results"]} == {"sns"}
    assert len(bench.rig.runtime.specs) == 1
    assert {option(c.argv, OPT_TIMEOUT) for c in bench.rig.process.calls} == {"33"}


@pytest.mark.parametrize(
    ("more", "needle"),
    [
        (("--services", "kinesis"), "kinesis"),
        (("--tests", "nothing-*"), "no test matches"),
    ],
)
def test_o11_b15_run_command_bad_selection_exits_2_before_any_container(
    tmp_path: Path, more: tuple[str, ...], needle: str
) -> None:
    bench = Bench(tmp_path)
    code, _, err = bench.run(*more)
    assert code == 2 and needle in err
    assert bench.rig.runtime.specs == []


def test_o11_b15_run_command_keeps_an_excluded_test_that_matches_the_pattern(
    tmp_path: Path,
) -> None:
    bench = Bench(tmp_path)
    code, _, _ = bench.run("--tests", "sqs/lambda-*")
    assert code == 0
    assert classes(bench.doc()) == {"sqs/lambda-event-source": ("excluded", "out_of_scope_service")}
    assert bench.rig.runtime.specs == []
    both = Bench(tmp_path / "both")
    assert both.run("--tests", "sqs/*")[0] == 0
    assert sorted(classes(both.doc())) == [
        "sqs/fifo-dedup-within-window",
        "sqs/lambda-event-source",
        "sqs/one",
        "sqs/send-receive-basic",
    ]


def test_o11_b15_run_command_passes_jobs_on(tmp_path: Path) -> None:
    lock = threading.Lock()
    calls = 0
    second = threading.Event()

    def overlap(call: Call) -> None:
        nonlocal calls
        with lock:
            calls += 1
            mine = calls
        if mine == 1:
            assert second.wait(timeout=20), "no second test ran while the first was running"
        else:
            second.set()

    bench = Bench(tmp_path)
    bench.rig.process = FakeRunner(CANNED, clock=bench.rig.clock, on_call=overlap)
    assert bench.run("--jobs", "4")[0] == 0


def test_o11_b15_run_command_unknown_target_or_missing_docker_exits_2(tmp_path: Path) -> None:
    bench = Bench(tmp_path)
    deps = bench.deps()
    code = cli.main(
        ["run", "--target", "ministack", "--targets-file", str(bench.targets_file),
         "--suite-dir", str(bench.suite), "--out", str(bench.out)],
        deps,
    )  # fmt: skip
    assert code == 2 and bench.rig.runtime.specs == []
    assert isinstance(deps.stderr, io.StringIO) and "ministack" in deps.stderr.getvalue()
    code, _, err = bench.run(deps=bench.deps(runtime=FakeRuntime(docker_missing=True)))
    assert code == 2 and "docker" in err


def test_o11_b15_run_command_uses_the_targets_declared_tls_and_keys(tmp_path: Path) -> None:
    seen: list[str] = []
    bench = Bench(tmp_path, access_key="LOCALKEY", secret_key="localsecret")
    bench.rig.process = FakeRunner(
        CANNED,
        clock=bench.rig.clock,
        on_call=lambda call: seen.append(Path(option(call.argv, OPT_KEY_FILE)).read_text()),
    )
    assert bench.run("--tests", "one.json")[0] == 0
    assert seen == ["aws_access_key_id=LOCALKEY\naws_secret_access_key=localsecret\n"]
    assert isinstance(bench.doc()["target"], dict) and bench.doc()["target"]["name"] == "floci"


def test_o11_b15_relative_directories_reach_the_runner_as_absolute_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    rig = Rig(Path("."))
    rig.run()
    for call in rig.process.calls:
        argv = call.argv
        assert Path(argv[argv.index("--report") + 1]).is_absolute()
        assert Path(argv[argv.index("--project") + 1]).is_absolute()
