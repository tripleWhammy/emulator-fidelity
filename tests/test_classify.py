"""B09: a runner outcome becomes a class and a reason, following the runner's own kinds."""

from __future__ import annotations

import pytest

from aef.classify import REASONS, Verdict, classify
from aef.runner import Report, RunnerOutcome, Step, parse_report
from tests.fakes import report_bytes


def outcome(code: int | None, name: str | None = None) -> RunnerOutcome:
    parsed = parse_report(report_bytes(name)) if name else None
    return RunnerOutcome(exit_code=code, report=parsed)


@pytest.mark.parametrize(
    ("code", "name", "cls", "reason"),
    [
        (0, "passed.json", "passed", ""),
        (11, "failed-diverged.json", "failed", "step_diverged"),
        (11, "failed-unimplemented.json", "failed", "unimplemented"),
        (11, "error-connection-refused.json", "harness", "no_answer"),
        (12, "excluded-missing-tool.json", "excluded", "runner_excluded"),
    ],
)
def test_o11_b09_canned_reports(code: int, name: str, cls: str, reason: str) -> None:
    verdict = classify(outcome(code, name))
    assert (verdict.cls, verdict.reason) == (cls, reason)
    assert reason in REASONS[cls]


@pytest.mark.parametrize(
    ("code", "kind", "cls", "reason"),
    [
        (11, "timeout", "failed", "assertion_failed"),
        (11, "published_url", "failed", "assertion_failed"),
        (12, "target_error", "failed", "assertion_failed"),
        (12, "not_implemented", "failed", "unimplemented"),
        (12, "not_up", "harness", "target_not_up"),
        (12, "runner_fault", "error", "runner_error"),
        (12, "unloadable", "error", "runner_error"),
        (13, "failed", "error", "teardown_failed"),
    ],
)
def test_o11_b09_runner_kinds(code: int, kind: str, cls: str, reason: str) -> None:
    report = Report(verdict="failed" if code == 11 else "error", kind=kind)
    verdict = classify(RunnerOutcome(exit_code=code, report=report))
    assert (verdict.cls, verdict.reason) == (cls, reason)


@pytest.mark.parametrize(
    ("given", "reason"),
    [
        (RunnerOutcome(exit_code=None), "runner_timeout"),
        (RunnerOutcome(exit_code=2, stderr_tail="bad option"), "invalid_input"),
        (RunnerOutcome(exit_code=1), "runner_crashed"),
        (RunnerOutcome(exit_code=0, report_error="missing"), "report_unreadable"),
        (outcome(0, "failed-diverged.json"), "report_mismatch"),
    ],
)
def test_o11_b09_outcomes_without_a_usable_report(given: RunnerOutcome, reason: str) -> None:
    assert classify(given).reason == reason


def test_o11_b09_the_diverging_operation_and_a_one_line_detail_are_kept() -> None:
    report = Report(
        verdict="failed",
        kind="failed",
        message="a\nb",
        steps=(Step(index=1, operation="sqs:SendMessage", status=200, diverged=True),),
    )
    assert classify(RunnerOutcome(exit_code=11, report=report)) == Verdict(
        "failed", "step_diverged", "a b", "sqs:SendMessage"
    )
