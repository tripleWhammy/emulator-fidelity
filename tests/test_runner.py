"""B08: the runner command, its execution and its report."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from aef import runner
from aef.errors import AefError
from aef.home import RunHome
from aef.runner import (
    GRACE_S,
    STDERR_TAIL_CHARS,
    ReportError,
    RunnerRequest,
    Step,
    build_command,
    parse_report,
    run_test,
    runner_env,
)
from aef.system import ProcessResult
from tests.fakes import Call, FakeClock, FakeProcess, FakeRunner, report_bytes

TEST_PATH = "tests/wire/sqs/one.json"
ENDPOINT = "https://127.0.0.1:45000"


def request(tmp_path: Path, **over: Any) -> RunnerRequest:
    root = tmp_path / "home"
    values: dict[str, Any] = {
        "test_path": TEST_PATH,
        "endpoint": ENDPOINT,
        "home": RunHome(root=root, key_file=root / "credentials", ca_file=root / "ca.pem"),
        "report_file": tmp_path / "out" / "report.json",
        "suite_dir": tmp_path / "suite",
    }
    values.update(over)
    return RunnerRequest(**values)


def report(**over: object) -> bytes:
    entry = {"verdict": "passed", "kind": "passed", "detail": None, "steps": [], **over}
    doc = {"schema": runner.REPORT_SCHEMA, "kind": "wire", "fixture": entry}
    return json.dumps(doc).encode()


def behavioral(**over: object) -> bytes:
    entry = {"verdict": "error", "kind": "target_error", "service": "sqs", **over}
    doc = {"schema": runner.REPORT_SCHEMA, "kind": "behavioral", "check": entry}
    return json.dumps(doc).encode()


# --- the command


def test_o11_b08_build_command_is_exact(tmp_path: Path) -> None:
    req = request(tmp_path)
    assert build_command(req) == [
        "uv", "run", "--no-sync", "--project", str(tmp_path / "suite"), "fidelity-tests-runner",
        "run", TEST_PATH,
        "--endpoint", ENDPOINT,
        "--report", str(tmp_path / "out" / "report.json"),
        "--emulator-home", str(tmp_path / "home"),
        "--credentials-file", str(tmp_path / "home" / "credentials"),
        "--ca-bundle", str(tmp_path / "home" / "ca.pem"),
        "--region", "us-east-1",
        "--timeout", "120",
    ]  # fmt: skip


def test_o11_b08_build_command_carries_region_and_timeout(tmp_path: Path) -> None:
    argv = build_command(request(tmp_path, region="eu-west-1", timeout_s=45))
    assert argv[argv.index("--region") + 1] == "eu-west-1"
    assert argv[argv.index("--timeout") + 1] == "45"


def test_o11_b08_build_command_never_disables_tls_verification(tmp_path: Path) -> None:
    argv = build_command(request(tmp_path))
    assert runner.FORBIDDEN_OPTION not in argv
    assert not any("no-verify" in word for word in argv)


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://127.0.0.1:45000",
        "https://example.com:443",
        "https://localhost:45000",
        "https://127.0.0.1",
        "https://127.0.0.1:45000/path",
        "https://127.0.0.1:45000 --no-verify-ssl",
        "https://127.0.0.1.evil.example:45000",
        "",
    ],
)
def test_o11_b08_build_command_accepts_only_a_loopback_https_endpoint(
    tmp_path: Path, endpoint: str
) -> None:
    with pytest.raises(ValueError):
        build_command(request(tmp_path, endpoint=endpoint))


@pytest.mark.parametrize(
    "test_path",
    ["/etc/passwd", "../outside.json", "tests/../../outside.json", "-o", "--report=/tmp/x", "",
     "tests/wire/one.json\n--no-verify-ssl", "tests/wire/a b.json"],
)  # fmt: skip
def test_o11_b08_build_command_rejects_an_unsafe_test_path(tmp_path: Path, test_path: str) -> None:
    with pytest.raises(ValueError):
        build_command(request(tmp_path, test_path=test_path))


@pytest.mark.parametrize(
    "over",
    [{"region": "us east"}, {"region": "--profile"}, {"region": ""}, {"timeout_s": 0},
     {"timeout_s": -5}],
)  # fmt: skip
def test_o11_b08_build_command_rejects_bad_region_or_timeout(
    tmp_path: Path, over: dict[str, Any]
) -> None:
    with pytest.raises(ValueError):
        build_command(request(tmp_path, **over))


# --- the report


def test_o11_b08_parse_report_reads_the_canned_passed_report() -> None:
    parsed = parse_report(report_bytes("passed.json"))
    assert (parsed.verdict, parsed.kind, parsed.message) == ("passed", "passed", "")
    assert [s.index for s in parsed.steps] == [1, 2, 3]
    assert parsed.steps[1] == Step(index=2, operation="sqs:SendMessage", status=200)


def test_o11_b08_parse_report_reads_the_diverging_step() -> None:
    parsed = parse_report(report_bytes("failed-diverged.json"))
    assert parsed.verdict == "failed" and not parsed.no_answer
    assert parsed.steps[3] == Step(index=4, operation="sqs:SendMessage", status=200, diverged=True)


def test_o11_b08_parse_report_notices_a_step_without_an_answer() -> None:
    parsed = parse_report(report_bytes("error-connection-refused.json"))
    assert parsed.no_answer and parsed.steps[0].status is None


def test_o11_b08_parse_report_reads_a_behavioral_report() -> None:
    data = behavioral(
        detail='Traceback\n  File "x.py"\nClientError: boom',
        site={"exception": "ClientError", "error_operation": "SendMessage"},
    )
    parsed = parse_report(data)
    assert (parsed.message, parsed.operation) == ("ClientError: boom", "sqs:SendMessage")
    assert parse_report(behavioral(site={"exception": "ConnectionClosedError"})).no_answer


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"   ",
        b"{broken",
        b"[]",
        b'"passed"',
        b"\xff\xfe",
        b"[" * 100_000,
        b'{"verdict": "passed"}',
        report(verdict="maybe"),
        report(verdict=None),
        report(verdict=7),
        report(kind="odd"),
        report(detail=5),
        report(steps={"index": 1}),
        report(steps=["step"]),
        report(steps=[{}]),
        report(steps=[{"index": "1", "passed": True}]),
        report(steps=[{"index": True, "passed": True}]),
        report(steps=[{"index": 1, "passed": True, "status": "200"}]),
        report(steps=[{"index": 1, "passed": "yes"}]),
        report(steps=[{"index": 1, "passed": True, "operation": 7}]),
    ],
)
def test_o11_b08_parse_report_rejects_what_it_cannot_read(data: bytes) -> None:
    with pytest.raises(ReportError):
        parse_report(data)


def test_o11_b08_parse_report_refuses_an_oversized_report(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runner, "MAX_REPORT_BYTES", 20)
    with pytest.raises(ReportError, match="too large"):
        parse_report(report_bytes("passed.json"))


def test_o11_b08_parse_report_refuses_too_many_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runner, "MAX_STEPS", 2)
    with pytest.raises(ReportError, match="steps"):
        parse_report(report_bytes("passed.json"))


# --- the environment


def test_o11_b08_runner_env_drops_every_aws_variable() -> None:
    environ = {
        "PATH": "/usr/bin",
        "HOME": "/home/op",
        "AWS_ACCESS_KEY_ID": "x",
        "AWS_SECRET_ACCESS_KEY": "x",
        "AWS_SESSION_TOKEN": "x",
        "AWS_PROFILE": "production",
        "aws_default_region": "eu-west-1",
        "AWSOME": "kept",
    }
    before = dict(environ)
    assert runner_env(environ) == {"PATH": "/usr/bin", "HOME": "/home/op", "AWSOME": "kept"}
    assert environ == before


# --- running


def test_o11_b08_run_test_runs_the_command_and_reads_the_report(tmp_path: Path) -> None:
    clock = FakeClock()
    process = FakeRunner({TEST_PATH: (0, report_bytes("passed.json"))}, clock=clock, seconds=0.25)
    req = request(tmp_path)
    outcome = run_test(req, process=process, clock=clock, environ={"PATH": "/usr/bin"})
    assert outcome.exit_code == 0
    assert outcome.report == parse_report(report_bytes("passed.json"))
    assert outcome.report_error == ""
    assert outcome.duration_ms == 250
    (call,) = process.calls
    assert call.argv == build_command(req)
    assert call.cwd == tmp_path / "suite"
    assert call.timeout_s == req.timeout_s + GRACE_S
    assert call.env == {"PATH": "/usr/bin"}


def test_o11_b08_run_test_never_hands_the_operators_aws_settings_to_the_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AWS_PROFILE", "production")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "real-looking")
    monkeypatch.setenv("AEF_MARKER", "kept")
    process = FakeRunner()
    run_test(request(tmp_path), process=process, clock=FakeClock())
    env = process.calls[0].env
    assert env is not None
    assert not [name for name in env if name.upper().startswith("AWS_")]
    assert env["AEF_MARKER"] == "kept"


def test_o11_b08_run_test_does_not_read_a_report_left_by_an_earlier_run(tmp_path: Path) -> None:
    req = request(tmp_path)
    req.report_file.parent.mkdir(parents=True)
    req.report_file.write_bytes(report_bytes("passed.json"))
    process = FakeRunner({TEST_PATH: (12, None)})
    outcome = run_test(req, process=process, clock=FakeClock())
    assert outcome.exit_code == 12
    assert outcome.report is None and outcome.report_error == "missing"
    assert not req.report_file.exists()


def test_o11_b08_run_test_unlinks_a_planted_link_instead_of_following_it(tmp_path: Path) -> None:
    req = request(tmp_path)
    req.report_file.parent.mkdir(parents=True)
    victim = tmp_path / "victim.json"
    victim.write_bytes(report_bytes("passed.json"))
    req.report_file.symlink_to(victim)
    outcome = run_test(req, process=FakeRunner({TEST_PATH: (12, None)}), clock=FakeClock())
    assert outcome.report is None
    assert not req.report_file.is_symlink()
    assert victim.read_bytes() == report_bytes("passed.json")


def test_o11_b08_run_test_does_not_read_through_a_link_made_during_the_run(tmp_path: Path) -> None:
    req = request(tmp_path)
    victim = tmp_path / "victim.json"
    victim.write_bytes(report_bytes("passed.json"))
    process = FakeRunner(
        {TEST_PATH: (0, None)}, on_call=lambda call: req.report_file.symlink_to(victim)
    )
    outcome = run_test(req, process=process, clock=FakeClock())
    assert outcome.report is None and outcome.report_error not in ("", "missing")


def test_o11_b08_run_test_checks_the_request_before_touching_the_disk(tmp_path: Path) -> None:
    req = request(tmp_path, endpoint="http://127.0.0.1:45000")
    process = FakeRunner()
    with pytest.raises(ValueError):
        run_test(req, process=process, clock=FakeClock())
    assert process.calls == [] and not req.report_file.parent.exists()


def test_o11_b08_run_test_creates_the_report_directory(tmp_path: Path) -> None:
    req = request(tmp_path, report_file=tmp_path / "a" / "b" / "report.json")
    outcome = run_test(req, process=FakeRunner(), clock=FakeClock())
    assert outcome.report is not None and outcome.report.verdict == "passed"


@pytest.mark.parametrize(
    ("body", "needle"),
    [(b"{broken", "JSON"), (b"", "empty"), (report(verdict="maybe"), "verdict")],
)
def test_o11_b08_run_test_keeps_going_when_the_report_is_unreadable(
    tmp_path: Path, body: bytes, needle: str
) -> None:
    outcome = run_test(
        request(tmp_path), process=FakeRunner({TEST_PATH: (11, body)}), clock=FakeClock()
    )
    assert outcome.exit_code == 11
    assert outcome.report is None
    assert needle in outcome.report_error


def test_o11_b08_run_test_refuses_an_oversized_report_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runner, "MAX_REPORT_BYTES", 20)
    outcome = run_test(request(tmp_path), process=FakeRunner(), clock=FakeClock())
    assert outcome.report is None and "too large" in outcome.report_error


def test_o11_b08_run_test_reports_a_timeout_as_no_exit_code(tmp_path: Path) -> None:
    clock = FakeClock()
    process = FakeRunner({TEST_PATH: (None, None)}, clock=clock, seconds=150.0)
    outcome = run_test(request(tmp_path), process=process, clock=clock)
    assert outcome.exit_code is None
    assert outcome.duration_ms == 150_000


def test_o11_b08_run_test_keeps_the_tail_of_stderr(tmp_path: Path) -> None:
    noise = "x" * 5000 + "the last words"

    def respond(call: Call) -> ProcessResult:
        return ProcessResult(returncode=1, stdout="", stderr=noise)

    outcome = run_test(request(tmp_path), process=FakeProcess(respond), clock=FakeClock())
    assert outcome.exit_code == 1
    assert outcome.stderr_tail == noise[-STDERR_TAIL_CHARS:]
    assert outcome.report is None and outcome.report_error == "missing"


def test_o11_b08_run_test_lets_a_tool_error_through(tmp_path: Path) -> None:
    def respond(call: Call) -> ProcessResult:
        raise AefError("uv: program not found")

    with pytest.raises(AefError, match="uv"):
        run_test(request(tmp_path), process=FakeProcess(respond), clock=FakeClock())
