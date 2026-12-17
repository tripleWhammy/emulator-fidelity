"""B05: container runtimes and the health wait."""

from __future__ import annotations

import threading
from collections.abc import Callable

import pytest

from aef.errors import AefError
from aef.runtime import (
    LOOPBACK,
    Container,
    ContainerSpec,
    ContainerStartError,
    DockerRuntime,
    FakeRuntime,
    container_spec,
    health_url,
    http_probe,
    wait_healthy,
)
from aef.system import ProcessResult
from aef.targets import Health
from tests.fakes import DIGEST, Call, FakeClock, FakeEmulator, FakeProcess, free_port, make_target

CONTAINER_ID = "0123456789abcdef" * 4
SPEC = ContainerSpec(image=f"example/floci@{DIGEST}", port=4566, target="floci")
RUN_ARGV = [
    "docker", "run", "--detach", "--pull=missing", "--publish", "127.0.0.1::4566",
    "--label", "aef.target=floci", f"example/floci@{DIGEST}",
]  # fmt: skip
PORT_ARGV = ["docker", "port", CONTAINER_ID, "4566/tcp"]
RM_ARGV = ["docker", "rm", "--force", "--volumes", CONTAINER_ID]


def ok(stdout: str = "") -> ProcessResult:
    return ProcessResult(returncode=0, stdout=stdout, stderr="")


def docker(*, run: ProcessResult | None = None, port: ProcessResult | None = None) -> FakeProcess:
    def respond(call: Call) -> ProcessResult:
        if call.argv[:2] == ["docker", "run"]:
            return run or ok(CONTAINER_ID + "\n")
        if call.argv[:2] == ["docker", "port"]:
            return port or ok("127.0.0.1:49153\n")
        return ok()

    return FakeProcess(respond)


def argvs(process: FakeProcess) -> list[list[str]]:
    return [c.argv for c in process.calls]


# --- the spec


def test_o11_b05_container_spec_pins_the_digest_and_loopback() -> None:
    target = make_target("floci", image="floci/floci:2.6.0", port=4566)
    assert container_spec(target) == ContainerSpec(
        image=f"floci/floci:2.6.0@{DIGEST}", port=4566, target="floci", publish_host=LOOPBACK
    )


# --- docker, argv only


def test_o11_b05_docker_check_asks_the_daemon_for_its_version() -> None:
    process = FakeProcess(lambda call: ok("27.3.1\n"))
    DockerRuntime(process).check()
    assert argvs(process) == [["docker", "version", "--format", "{{.Server.Version}}"]]


def test_o11_b05_docker_check_fails_as_a_tool_error_when_the_daemon_is_down() -> None:
    process = FakeProcess(
        lambda call: ProcessResult(returncode=1, stdout="", stderr="Cannot connect to the daemon")
    )
    with pytest.raises(AefError, match="docker"):
        DockerRuntime(process).check()


def test_o11_b05_docker_check_passes_on_a_missing_binary_error() -> None:
    def respond(call: Call) -> ProcessResult:
        raise AefError("docker: program not found")

    with pytest.raises(AefError, match="docker"):
        DockerRuntime(FakeProcess(respond)).check()


def test_o11_b05_docker_check_times_out_as_a_tool_error() -> None:
    process = FakeProcess(lambda call: ProcessResult(returncode=None, stdout="", stderr=""))
    with pytest.raises(AefError, match="docker"):
        DockerRuntime(process).check()


def test_o11_b05_docker_start_runs_detached_and_reads_the_loopback_port() -> None:
    process = docker()
    container = DockerRuntime(process).start(SPEC)
    assert container == Container(id=CONTAINER_ID, host=LOOPBACK, port=49153)
    assert argvs(process) == [RUN_ARGV, PORT_ARGV]


def test_o11_b05_docker_start_never_publishes_beyond_loopback() -> None:
    process = docker()
    DockerRuntime(process).start(SPEC)
    words = [word for argv in argvs(process) for word in argv]
    assert "127.0.0.1::4566" in words
    for word in words:
        assert "0.0.0.0" not in word
        assert word not in ("-P", "--publish-all", "--privileged", "--network=host", "--net=host")


def test_o11_b05_docker_start_gives_the_pull_its_long_timeout() -> None:
    process = docker()
    DockerRuntime(process, start_timeout_s=321.0).start(SPEC)
    assert process.calls[0].timeout_s == 321.0


@pytest.mark.parametrize(
    "spec",
    [
        ContainerSpec(image=SPEC.image, port=4566, target="floci", publish_host="0.0.0.0"),
        ContainerSpec(image=SPEC.image, port=4566, target="floci", publish_host=""),
        ContainerSpec(image="example/floci:latest", port=4566, target="floci"),
        ContainerSpec(image="example/floci@sha256:abc", port=4566, target="floci"),
        ContainerSpec(image=SPEC.image, port=0, target="floci"),
        ContainerSpec(image="--privileged@" + DIGEST, port=4566, target="floci"),
    ],
)
def test_o11_b05_docker_start_refuses_an_unsafe_spec(spec: ContainerSpec) -> None:
    process = docker()
    with pytest.raises(ValueError):
        DockerRuntime(process).start(spec)
    assert process.calls == []


def test_o11_b05_docker_start_reports_a_rate_limited_pull() -> None:
    process = docker(
        run=ProcessResult(returncode=125, stdout="", stderr="toomanyrequests: rate limit\n")
    )
    with pytest.raises(ContainerStartError, match="toomanyrequests"):
        DockerRuntime(process).start(SPEC)
    assert argvs(process) == [RUN_ARGV]


def test_o11_b05_docker_start_reports_a_timeout() -> None:
    process = docker(run=ProcessResult(returncode=None, stdout="", stderr=""))
    with pytest.raises(ContainerStartError, match="timed out"):
        DockerRuntime(process).start(SPEC)


def test_o11_b05_docker_start_takes_the_id_from_the_last_line() -> None:
    process = docker(run=ok(f"Unable to find image locally\n{CONTAINER_ID}\n"))
    assert DockerRuntime(process).start(SPEC).id == CONTAINER_ID


def test_o11_b05_docker_start_refuses_output_that_is_not_an_id() -> None:
    process = docker(run=ok("--force\n"))
    with pytest.raises(ContainerStartError):
        DockerRuntime(process).start(SPEC)
    assert argvs(process) == [RUN_ARGV]


@pytest.mark.parametrize(
    "port_result",
    [
        ProcessResult(returncode=1, stdout="", stderr="no public port"),
        ProcessResult(returncode=None, stdout="", stderr=""),
        ProcessResult(returncode=0, stdout="0.0.0.0:49153\n", stderr=""),
        ProcessResult(returncode=0, stdout="[::]:49153\n", stderr=""),
        ProcessResult(returncode=0, stdout="127.0.0.1:notaport\n", stderr=""),
        ProcessResult(returncode=0, stdout="", stderr=""),
    ],
)
def test_o11_b05_docker_start_removes_a_container_without_a_loopback_port(
    port_result: ProcessResult,
) -> None:
    process = docker(port=port_result)
    with pytest.raises(ContainerStartError):
        DockerRuntime(process).start(SPEC)
    assert argvs(process) == [RUN_ARGV, PORT_ARGV, RM_ARGV]


def test_o11_b05_docker_start_picks_the_loopback_line_among_several() -> None:
    process = docker(port=ok("[::1]:49160\n127.0.0.1:49153\n"))
    assert DockerRuntime(process).start(SPEC).port == 49153


def test_o11_b05_docker_remove_forces_removal_with_volumes() -> None:
    process = docker()
    DockerRuntime(process).remove(Container(id=CONTAINER_ID, host=LOOPBACK, port=49153))
    assert argvs(process) == [RM_ARGV]


def test_o11_b05_docker_remove_of_a_gone_container_does_not_raise() -> None:
    process = FakeProcess(
        lambda call: ProcessResult(returncode=1, stdout="", stderr="No such container")
    )
    runtime = DockerRuntime(process)
    container = Container(id=CONTAINER_ID, host=LOOPBACK, port=49153)
    runtime.remove(container)
    runtime.remove(container)
    assert len(process.calls) == 2


def test_o11_b05_docker_remove_refuses_an_id_that_is_an_option() -> None:
    process = docker()
    with pytest.raises(ValueError):
        DockerRuntime(process).remove(Container(id="--all", host=LOOPBACK, port=1))
    assert process.calls == []


# --- the fake


def test_o11_b05_fake_runtime_numbers_containers_and_records_specs() -> None:
    fake = FakeRuntime(port=40123)
    first = fake.start(SPEC)
    second = fake.start(SPEC)
    assert first == Container(id="fake-1", host=LOOPBACK, port=40123)
    assert second.id == "fake-2"
    assert fake.specs == [SPEC, SPEC]
    assert fake.running() == ("fake-1", "fake-2")
    fake.remove(first)
    fake.remove(first)
    assert fake.removed == ["fake-1", "fake-1"]
    assert fake.running() == ("fake-2",)


def test_o11_b05_fake_runtime_check_passes_or_reports_missing_docker() -> None:
    FakeRuntime().check()
    with pytest.raises(AefError, match="docker"):
        FakeRuntime(docker_missing=True).check()


def test_o11_b05_fake_runtime_refuses_a_publish_beyond_loopback() -> None:
    fake = FakeRuntime()
    with pytest.raises(ValueError):
        fake.start(ContainerSpec(image=SPEC.image, port=4566, target="x", publish_host="0.0.0.0"))
    assert fake.running() == ()


def test_o11_b05_fake_runtime_fails_the_first_starts_when_told_to() -> None:
    fake = FakeRuntime(fail_starts=2)
    for _ in range(2):
        with pytest.raises(ContainerStartError):
            fake.start(SPEC)
    assert fake.start(SPEC).id == "fake-1"
    assert len(fake.specs) == 3


def test_o11_b05_fake_runtime_is_safe_across_threads() -> None:
    fake = FakeRuntime()
    ids: list[str] = []

    def work() -> None:
        for _ in range(50):
            container = fake.start(SPEC)
            ids.append(container.id)
            fake.remove(container)

    threads = [threading.Thread(target=work) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(set(ids)) == 400
    assert fake.running() == ()


# --- health


def test_o11_b05_health_url_follows_the_tls_mode() -> None:
    container = Container(id="c", host=LOOPBACK, port=49152)
    front = make_target()
    native = make_target(tls="native", ca_file="ca.pem")
    assert health_url(container, front) == "http://127.0.0.1:49152/health"
    assert health_url(container, native) == "https://127.0.0.1:49152/health"


def scripted(
    statuses: list[int | BaseException], seen: list[tuple[str, str | None]]
) -> Callable[..., int]:
    def probe(url: str, *, ca_file: str | None, timeout_s: float) -> int:
        assert timeout_s > 0
        seen.append((url, ca_file))
        answer = statuses.pop(0) if len(statuses) > 1 else statuses[0]
        if isinstance(answer, BaseException):
            raise answer
        return answer

    return probe


def test_o11_b05_wait_healthy_returns_at_once_when_the_target_answers() -> None:
    clock = FakeClock()
    seen: list[tuple[str, str | None]] = []
    container = Container(id="c", host=LOOPBACK, port=49152)
    assert wait_healthy(container, make_target(), clock=clock, probe=scripted([200], seen))
    assert clock.sleeps == []
    assert seen == [("http://127.0.0.1:49152/health", None)]


def test_o11_b05_wait_healthy_retries_through_refusals_and_wrong_statuses() -> None:
    clock = FakeClock()
    seen: list[tuple[str, str | None]] = []
    answers: list[int | BaseException] = [ConnectionRefusedError(111, "refused"), 503, 200]
    container = Container(id="c", host=LOOPBACK, port=49152)
    healthy = wait_healthy(
        container, make_target(), clock=clock, probe=scripted(answers, seen), interval_s=0.5
    )
    assert healthy
    assert clock.sleeps == [0.5, 0.5]
    assert len(seen) == 3


def test_o11_b05_wait_healthy_gives_up_at_the_start_timeout() -> None:
    clock = FakeClock()
    started = clock.monotonic()
    container = Container(id="c", host=LOOPBACK, port=49152)
    target = make_target(start_timeout_s=5.0)
    healthy = wait_healthy(
        container, target, clock=clock, probe=scripted([TimeoutError()], []), interval_s=0.5
    )
    assert not healthy
    assert 5.0 <= clock.monotonic() - started <= 5.5


def test_o11_b05_wait_healthy_does_not_outlast_a_slow_probe() -> None:
    clock = FakeClock()
    calls: list[float] = []

    def slow(url: str, *, ca_file: str | None, timeout_s: float) -> int:
        calls.append(timeout_s)
        clock.advance(10.0)
        return 503

    container = Container(id="c", host=LOOPBACK, port=49152)
    assert not wait_healthy(container, make_target(start_timeout_s=5.0), clock=clock, probe=slow)
    assert len(calls) == 1
    assert 0 < calls[0] <= 5.0


def test_o11_b05_wait_healthy_checks_the_expected_status_exactly() -> None:
    clock = FakeClock()
    target = make_target(health=Health(path="/ready", status=204))
    container = Container(id="c", host=LOOPBACK, port=49152)
    assert not wait_healthy(
        container, target, clock=clock, probe=scripted([200], []), interval_s=1.0
    )
    assert wait_healthy(container, target, clock=clock, probe=scripted([204], []))


def test_o11_b05_wait_healthy_hands_a_native_target_its_ca_file() -> None:
    seen: list[tuple[str, str | None]] = []
    container = Container(id="c", host=LOOPBACK, port=49152)
    target = make_target(tls="native", ca_file="certs/ca.pem")
    assert wait_healthy(container, target, clock=FakeClock(), probe=scripted([200], seen))
    assert seen == [("https://127.0.0.1:49152/health", "certs/ca.pem")]


def test_o11_b05_http_probe_returns_the_status_of_a_loopback_server() -> None:
    with FakeEmulator() as emulator:
        assert http_probe(f"http://127.0.0.1:{emulator.port}/health") == 200
        assert [(s.method, s.path) for s in emulator.seen] == [("GET", "/health")]


def test_o11_b05_http_probe_returns_an_error_status_instead_of_raising() -> None:
    response = b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
    with FakeEmulator(response) as emulator:
        assert http_probe(f"http://127.0.0.1:{emulator.port}/health") == 503


def test_o11_b05_http_probe_does_not_follow_a_redirect() -> None:
    response = (
        b"HTTP/1.1 302 Found\r\nLocation: http://example.com/\r\n"
        b"Content-Length: 0\r\nConnection: close\r\n\r\n"
    )
    with FakeEmulator(response) as emulator:
        assert http_probe(f"http://127.0.0.1:{emulator.port}/health") == 302
        assert len(emulator.seen) == 1


def test_o11_b05_http_probe_treats_an_answer_that_is_not_http_as_no_answer() -> None:
    with FakeEmulator(b"starting up...\r\n\r\n") as emulator, pytest.raises(OSError):
        http_probe(f"http://127.0.0.1:{emulator.port}/health", timeout_s=2.0)


def test_o11_b05_http_probe_ignores_proxy_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(name, "http://203.0.113.1:3128")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    with FakeEmulator() as emulator:
        assert http_probe(f"http://127.0.0.1:{emulator.port}/health") == 200


@pytest.mark.parametrize("timeout_s", [0, -1.0])
def test_o11_b05_http_probe_rejects_a_timeout_that_is_not_positive(timeout_s: float) -> None:
    with pytest.raises(ValueError):
        http_probe("http://127.0.0.1:4566/health", timeout_s=timeout_s)


def test_o11_b05_wait_healthy_rejects_an_interval_that_is_not_positive() -> None:
    container = Container(id="c", host=LOOPBACK, port=49152)
    with pytest.raises(ValueError):
        wait_healthy(
            container, make_target(), clock=FakeClock(), probe=scripted([200], []), interval_s=0
        )


def test_o11_b05_http_probe_raises_oserror_when_nothing_listens() -> None:
    with pytest.raises(OSError):
        http_probe(f"http://127.0.0.1:{free_port()}/health", timeout_s=1.0)


def test_o11_b05_http_probe_gives_up_on_a_server_that_never_answers() -> None:
    with FakeEmulator(delay_s=5.0) as emulator, pytest.raises(OSError):
        http_probe(f"http://127.0.0.1:{emulator.port}/health", timeout_s=0.3)


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com/health",
        "http://169.254.169.254/latest/meta-data/",
        "http://0.0.0.0:4566/health",
        "file:///etc/passwd",
        "ftp://127.0.0.1/health",
        "http://127.0.0.1.example.com/health",
        "http://user@127.0.0.1:4566/health",
        "127.0.0.1:4566/health",
    ],
)
def test_o11_b05_http_probe_refuses_anything_but_loopback_http(url: str) -> None:
    with pytest.raises(ValueError):
        http_probe(url)
