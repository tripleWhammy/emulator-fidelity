"""B11: calibration against published scores."""

from __future__ import annotations

import gzip
import io
import json
from pathlib import Path
from typing import Any

import pytest

from aef import calibrate as calibrate_module
from aef import cli
from aef.calibrate import (
    Calibration,
    PublishedScores,
    PublishedTest,
    ServiceDiff,
    calibrate,
    load_published,
    parse_published,
    render_calibration,
)
from aef.cli import Deps
from aef.errors import AefError
from aef.results import ResultRow
from aef.suite import PINNED_COMMIT
from tests.fakes import OTHER_COMMIT, make_doc, make_target, row, write_doc

EMULATOR = make_target("aws-emulator", version="1.4.0", services=("sqs", "sns"))


def sqs_keys(count: int = 100) -> list[str]:
    return [f"sqs/test-{n:03d}" for n in range(count)]


def our_doc(
    failing: tuple[str, ...] = (), *, extra: tuple[ResultRow, ...] = (), **over: Any
) -> dict[str, Any]:
    rows = [
        row(key, "failed", "step_diverged") if key in failing else row(key, "passed")
        for key in sqs_keys()
    ]
    return make_doc(over.pop("target", EMULATOR), [*rows, *extra], **over)


def published(
    failing: tuple[str, ...] = (), *, extra: tuple[PublishedTest, ...] = (), **over: Any
) -> PublishedScores:
    tests = tuple(PublishedTest(key, "sqs", key not in failing) for key in sqs_keys())
    values: dict[str, Any] = {
        "emulator_version": "1.4.0",
        "suite_commit": PINNED_COMMIT,
        "tests": tests + extra,
    }
    values.update(over)
    return PublishedScores(**values)


def scores_json(scores: PublishedScores) -> bytes:
    units = [
        {
            "unitId": t.key.replace("/", ".", 1),
            "kind": "behavioral",
            "services": [t.service],
            "outcome": "pass" if t.passed else "fail",
        }
        for t in scores.tests
    ]
    return json.dumps({"schemaVersion": 1, "commit": OTHER_COMMIT, "units": units}).encode()


def unstated(scores: PublishedScores) -> PublishedScores:
    """What parsing the published file gives back: it names no version or suite commit."""
    return PublishedScores("", "", scores.tests)


def sqs(cal: Calibration) -> ServiceDiff:
    return next(s for s in cal.services if s.service == "sqs")


def run_cli(
    tmp_path: Path, doc: dict[str, Any], scores: PublishedScores, *more: str
) -> tuple[int, str, str]:
    write_doc(tmp_path / "out", doc)
    path = tmp_path / "scores.json"
    path.write_bytes(scores_json(scores))
    deps = Deps(stdout=io.StringIO(), stderr=io.StringIO())
    code = cli.main(["calibrate", str(tmp_path / "out"), "--published", str(path), *more], deps)
    assert isinstance(deps.stdout, io.StringIO) and isinstance(deps.stderr, io.StringIO)
    return code, deps.stdout.getvalue(), deps.stderr.getvalue()


# --- acceptance


def test_o11_b11_ac13_one_of_a_hundred_is_within_two_percent(tmp_path: Path) -> None:
    code, out, _ = run_cli(tmp_path, our_doc(("sqs/test-042",)), published(), "--tolerance", "0.02")
    assert code == 0
    assert "sqs/test-042" in out
    assert "within tolerance" in out.lower()


def test_o11_b11_ac14_five_of_a_hundred_exits_1_and_lists_the_keys(tmp_path: Path) -> None:
    differing = ("sqs/test-003", "sqs/test-017", "sqs/test-042", "sqs/test-077", "sqs/test-099")
    code, out, _ = run_cli(tmp_path, our_doc(differing), published())
    assert code == 1
    for key in differing:
        assert key in out
    assert "sqs/test-004" not in out
    assert "exceeded" in out.lower()


# --- the comparison


def test_o11_b11_equal_runs_have_no_difference() -> None:
    cal = calibrate(our_doc(), published())
    assert cal.exceeded is False
    assert sqs(cal) == ServiceDiff(
        service="sqs", common=100, ours_passed=100, published_passed=100, differing=(), over=False
    )
    assert [s.service for s in cal.services] == ["sns", "sqs"]


def test_o11_b11_exactly_at_the_tolerance_is_not_over() -> None:
    cal = calibrate(our_doc(("sqs/test-001", "sqs/test-002")), published(), tolerance=0.02)
    assert sqs(cal).differing == ("sqs/test-001", "sqs/test-002")
    assert not sqs(cal).over and not cal.exceeded
    three = calibrate(
        our_doc(("sqs/test-001", "sqs/test-002", "sqs/test-003")), published(), tolerance=0.02
    )
    assert sqs(three).over and three.exceeded


def test_o11_b11_the_limit_is_not_moved_by_float_rounding() -> None:
    at_limit = calibrate(our_doc(tuple(sqs_keys(29))), published(), tolerance=0.29)
    assert len(sqs(at_limit).differing) == 29 and not at_limit.exceeded
    assert calibrate(our_doc(tuple(sqs_keys(30))), published(), tolerance=0.29).exceeded
    assert not calibrate(our_doc(tuple(sqs_keys(57))), published(), tolerance=0.57).exceeded


def test_o11_b11_differences_in_both_directions_do_not_cancel() -> None:
    ours = our_doc(("sqs/test-001", "sqs/test-002", "sqs/test-003"))
    theirs = published(("sqs/test-097", "sqs/test-098", "sqs/test-099"))
    diff = sqs(calibrate(ours, theirs))
    assert (diff.ours_passed, diff.published_passed) == (97, 97)
    assert len(diff.differing) == 6 and diff.over


def test_o11_b11_only_tests_both_sides_hold_are_compared() -> None:
    ours = our_doc(extra=(row("sqs/only-ours", "failed", "step_diverged"),))
    theirs = published(extra=(PublishedTest("sqs/only-published", "sqs", False),))
    diff = sqs(calibrate(ours, theirs))
    assert diff.common == 100 and diff.differing == ()


def test_o11_b11_a_harness_row_counts_as_not_passed_and_an_excluded_row_is_skipped() -> None:
    doc = make_doc(
        EMULATOR,
        [
            row("sqs/a", "harness", "connection_failed"),
            row("sqs/b", "excluded", "out_of_scope_service"),
            row("sqs/c", "error", "runner_error"),
            row("sqs/d", "passed"),
        ],
    )
    scores = PublishedScores(
        "1.4.0", PINNED_COMMIT, tuple(PublishedTest(f"sqs/{k}", "sqs", True) for k in "abcd")
    )
    diff = sqs(calibrate(doc, scores, tolerance=1.0))
    assert diff.common == 3
    assert diff.differing == ("sqs/a", "sqs/c")
    assert (diff.ours_passed, diff.published_passed) == (1, 3)


def test_o11_b11_zero_tolerance_flags_a_single_difference() -> None:
    assert calibrate(our_doc(("sqs/test-000",)), published(), tolerance=0.0).exceeded


@pytest.mark.parametrize("tolerance", [-0.01, 1.01, float("nan")])
def test_o11_b11_tolerance_must_be_a_share(tolerance: float) -> None:
    with pytest.raises(ValueError):
        calibrate(our_doc(), published(), tolerance=tolerance)


def test_o11_b11_a_different_suite_commit_cannot_be_compared() -> None:
    with pytest.raises(AefError) as caught:
        calibrate(our_doc(), published(suite_commit=OTHER_COMMIT))
    assert OTHER_COMMIT[:12] in str(caught.value) and PINNED_COMMIT[:12] in str(caught.value)


def test_o11_b11_a_different_emulator_version_cannot_be_compared() -> None:
    with pytest.raises(AefError, match="version"):
        calibrate(our_doc(), published(emulator_version="1.5.0"))


def test_o11_b11_an_unstated_version_on_either_side_is_not_checked() -> None:
    unversioned = make_target("aws-emulator", version="", services=("sqs", "sns"))
    assert not calibrate(our_doc(target=unversioned), published()).exceeded
    assert not calibrate(our_doc(), published(emulator_version="")).exceeded


def test_o11_b11_nothing_in_common_is_a_tool_error() -> None:
    scores = PublishedScores("1.4.0", PINNED_COMMIT, (PublishedTest("kinesis/x", "kinesis", True),))
    with pytest.raises(AefError, match="nothing to compare"):
        calibrate(our_doc(), scores)


def test_o11_b11_render_states_counts_keys_and_the_outcome() -> None:
    text = render_calibration(calibrate(our_doc(("sqs/test-042",)), published()))
    line = next(row for row in text.splitlines() if row.startswith("sqs:"))
    for number in ("100", "99", "1"):
        assert number in line.replace(",", " ").split()
    assert "sqs: 100 common, 99 passed here, 100 published, 1 differing\n  sqs/test-042\n" in text
    assert text.endswith("calibration: within tolerance\n")
    over = render_calibration(calibrate(our_doc(tuple(sqs_keys(10))), published()))
    assert "exceeded" in over.lower() and "within tolerance" not in over.lower()


# --- the published file


def test_o11_b11_parse_published_reads_the_sample_layout() -> None:
    scores = published(("sqs/test-007",))
    assert parse_published(scores_json(scores)) == unstated(scores)


def units(*items: object, version: int = 1) -> bytes:
    return json.dumps({"schemaVersion": version, "units": list(items)}).encode()


UNIT = {"unitId": "sqs-a", "kind": "wire", "services": ["sqs"], "outcome": "pass"}


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"{broken",
        b"[]",
        b"\xff",
        b"[" * 100_000,
        b"{}",
        units(version=2),
        units("unit"),
        units({**UNIT, "unitId": 1}),
        units({**UNIT, "outcome": None}),
        units(UNIT, UNIT),
    ],
)
def test_o11_b11_parse_published_rejects_what_it_cannot_read(body: bytes) -> None:
    with pytest.raises(AefError):
        parse_published(body)


def test_o11_b11_wire_ids_are_kept_and_skipped_units_are_dropped() -> None:
    body = units(
        UNIT,
        {**UNIT, "unitId": "sqs-b", "outcome": "fail"},
        {**UNIT, "unitId": "sqs-c", "outcome": "skipped"},
    )
    assert [(t.key, t.passed) for t in parse_published(body).tests] == [
        ("sqs-a", True),
        ("sqs-b", False),
    ]


def test_o11_b11_load_published_reads_plain_and_gzip(tmp_path: Path) -> None:
    scores = published()
    plain = tmp_path / "scores.json"
    plain.write_bytes(scores_json(scores))
    packed = tmp_path / "scores.json.gz"
    packed.write_bytes(gzip.compress(scores_json(scores)))
    assert load_published(plain) == unstated(scores) == load_published(packed)


def test_o11_b11_load_published_refuses_a_gzip_that_expands_too_far(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    packed = tmp_path / "scores.json.gz"
    packed.write_bytes(gzip.compress(b" " * 5_000_000 + scores_json(published())))
    monkeypatch.setattr(calibrate_module, "MAX_PUBLISHED_BYTES", 100_000)
    with pytest.raises(AefError, match="too large"):
        load_published(packed)


def test_o11_b11_load_published_refuses_missing_and_corrupt_files(tmp_path: Path) -> None:
    with pytest.raises(AefError, match=r"absent\.json"):
        load_published(tmp_path / "absent.json")
    corrupt = tmp_path / "scores.json.gz"
    corrupt.write_bytes(b"not gzip at all")
    with pytest.raises(AefError):
        load_published(corrupt)


# --- the command


def test_o11_b11_command_reads_the_named_target(tmp_path: Path) -> None:
    other = make_target("awsemu", version="1.4.0", services=("sqs", "sns"))
    code, out, _ = run_cli(tmp_path, our_doc(target=other), published(), "--target", "awsemu")
    assert code == 0 and "within tolerance" in out.lower()


def test_o11_b11_command_without_that_targets_results_exits_2(tmp_path: Path) -> None:
    other = make_target("floci", version="1.4.0", services=("sqs", "sns"))
    code, out, err = run_cli(tmp_path, our_doc(target=other), published())
    assert code == 2 and out == ""
    assert "aws-emulator" in err


def test_o11_b11_command_honours_the_tolerance_option(tmp_path: Path) -> None:
    failing = tuple(sqs_keys(5))
    assert run_cli(tmp_path, our_doc(failing), published(), "--tolerance", "0.05")[0] == 0
    assert run_cli(tmp_path, our_doc(failing), published(), "--tolerance", "0.04")[0] == 1
