"""Runner outcome to class and reason."""

from __future__ import annotations

import re
from dataclasses import dataclass

from aef.runner import RunnerOutcome

PASSED = "passed"
FAILED = "failed"
ERROR = "error"
HARNESS = "harness"
EXCLUDED = "excluded"
CLASSES = (PASSED, FAILED, ERROR, HARNESS, EXCLUDED)
REASONS: dict[str, tuple[str, ...]] = {
    PASSED: ("",),
    FAILED: ("step_diverged", "unimplemented", "assertion_failed"),
    ERROR: ("runner_error", "runner_timeout", "teardown_failed"),
    HARNESS: (
        "target_not_healthy",
        "target_not_started",
        "target_not_up",
        "connection_failed",
        "tls_failed",
        "credentials_rejected",
        "no_answer",
        "invalid_input",
        "report_unreadable",
        "report_mismatch",
        "runner_crashed",
    ),
    EXCLUDED: ("out_of_scope_service", "runner_excluded"),
}
MAX_DETAIL_CHARS = 300
MAX_OPERATION_CHARS = 100


@dataclass(frozen=True)
class Verdict:
    cls: str
    reason: str = ""
    detail: str = ""
    operation: str = ""


_RUN = re.compile(r"[\s\x00-\x1f\x7f]+")
_KNOWN_EXITS = (0, 11, 12, 13)
_EXPECTED_VERDICTS: dict[int, str] = {0: "passed", 11: "failed", 12: "error"}


def one_line(text: str) -> str:
    collapsed = _RUN.sub(" ", text).strip()
    return collapsed[:MAX_DETAIL_CHARS].strip()


def _operation(text: str) -> str:
    return one_line(text)[:MAX_OPERATION_CHARS].strip()


def _last_line(text: str) -> str:
    for line in reversed(text.splitlines()):
        if line.strip():
            return line
    return ""


def _verdict(cls: str, reason: str, detail: str = "", operation: str = "") -> Verdict:
    return Verdict(cls=cls, reason=reason, detail=one_line(detail), operation=operation)


def classify(outcome: RunnerOutcome) -> Verdict:
    """Follows the runner's own outcome kinds, so counts compare with published scores."""
    code = outcome.exit_code
    if code is None:
        return _verdict(ERROR, "runner_timeout", "runner timed out")
    if code == 2:
        return _verdict(HARNESS, "invalid_input", _last_line(outcome.stderr_tail))
    if code not in _KNOWN_EXITS:
        detail = f"runner exited {code}: {_last_line(outcome.stderr_tail)}"
        return _verdict(HARNESS, "runner_crashed", detail)
    report = outcome.report
    if report is None:
        return _verdict(HARNESS, "report_unreadable", f"report {outcome.report_error}")
    expected = _EXPECTED_VERDICTS.get(code)
    if expected is not None and report.verdict != expected:
        return _verdict(HARNESS, "report_mismatch", f"exit {code} with verdict {report.verdict}")
    kind = report.kind
    if kind == "passed" and code == 0:
        return _verdict(PASSED, "")
    if kind == "tool_missing":
        return _verdict(EXCLUDED, "runner_excluded", report.message)
    if kind == "not_up":
        return _verdict(HARNESS, "target_not_up", report.message)
    if kind in ("runner_fault", "unloadable"):
        return _verdict(ERROR, "runner_error", report.message)
    if report.no_answer:
        return _verdict(HARNESS, "no_answer", report.message)
    if code == 13:
        return _verdict(ERROR, "teardown_failed", report.message)
    step = next((s for s in report.steps if s.diverged), None)
    operation = _operation(step.operation if step else report.operation)
    if kind == "not_implemented":
        reason = "unimplemented"
    else:
        reason = "step_diverged" if step else "assertion_failed"
    return _verdict(FAILED, reason, report.message, operation)
