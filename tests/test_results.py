"""B10: the results.json model, schema check and digest."""

from __future__ import annotations

import copy
import hashlib
import json
import os
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from aef import __version__, results
from aef.errors import AefError
from aef.results import (
    ResultRow,
    RunMeta,
    build_document,
    canonical_json,
    format_run_at,
    load_all,
    load_results,
    results_digest,
    summarize,
    validate,
    write_results,
)
from aef.suite import PINNED_COMMIT
from tests.fakes import DIGEST, OTHER_COMMIT, make_doc, make_target, row

ROWS = (
    row("sqs/send-receive-basic", "passed", duration_ms=120),
    row("sqs/fifo-dedup-within-window", "failed", "step_diverged",
        detail="step 4: status 200, expected 400", operation="sqs:SendMessage", duration_ms=812),
    row("sqs/one", "harness", "connection_failed", detail="Connection refused"),
    row("sns/topic-attributes", "failed", "unimplemented", operation="sns:GetTopicAttributes"),
    row("sns/publish-fanout-sqs", "error", "runner_error", kind="behavioral"),
    row("sns/lambda-subscription", "excluded", "out_of_scope_service", kind="behavioral"),
    row("sns/basic", "passed"),
)  # fmt: skip


def meta(**over: Any) -> RunMeta:
    values: dict[str, Any] = {
        "target": make_target("floci"),
        "services": ("sqs", "sns"),
        "suite_commit": PINNED_COMMIT,
        "run_at": "2027-01-10T00:00:00Z",
    }
    values.update(over)
    return RunMeta(**values)


def doc(**over: Any) -> dict[str, Any]:
    return build_document(meta(**over), ROWS)


# --- time


def test_o11_b10_format_run_at_is_utc_to_the_second() -> None:
    assert format_run_at(datetime(2027, 1, 10, 0, 0, 0, tzinfo=UTC)) == "2027-01-10T00:00:00Z"
    paris = timezone(timedelta(hours=2))
    assert format_run_at(datetime(2027, 6, 1, 1, 30, 59, 999999, tzinfo=paris)) == (
        "2027-05-31T23:30:59Z"
    )


def test_o11_b10_format_run_at_rejects_a_naive_datetime() -> None:
    with pytest.raises(ValueError):
        format_run_at(datetime(2027, 1, 10))


# --- summary


def test_o11_b10_summary_counts_rates_and_services() -> None:
    assert summarize(ROWS, ("sqs", "sns", "kinesis")) == {
        "passed": 2,
        "failed": 2,
        "error": 1,
        "harness": 1,
        "excluded": 1,
        "pass_rate": 0.5,
        "harness_share": 0.1667,
        "by_service": {
            "kinesis": {"passed": 0, "failed": 0, "error": 0, "harness": 0, "excluded": 0},
            "sns": {"passed": 1, "failed": 1, "error": 1, "harness": 0, "excluded": 1},
            "sqs": {"passed": 1, "failed": 1, "error": 0, "harness": 1, "excluded": 0},
        },
    }


def test_o11_b10_failed_counts_in_the_pass_rate_and_harness_does_not() -> None:
    scored = (row("sqs/a", "passed"), row("sqs/b", "failed", "step_diverged"))
    assert summarize(scored)["pass_rate"] == 0.5
    with_harness = (*scored, row("sqs/c", "harness", "connection_failed"))
    summary = summarize(with_harness)
    assert summary["pass_rate"] == 0.5
    assert summary["harness_share"] == 0.3333
    with_error = (*with_harness, row("sqs/d", "error", "runner_error"))
    assert summarize(with_error)["pass_rate"] == 0.5
    assert summarize(with_error)["harness_share"] == 0.25


def test_o11_b10_excluded_rows_change_no_rate() -> None:
    rows = (row("sqs/a", "passed"), row("sqs/x", "excluded", "out_of_scope_service"))
    assert summarize(rows)["pass_rate"] == 1.0
    assert summarize(rows)["harness_share"] == 0.0


def test_o11_b10_rates_are_zero_when_nothing_was_scored() -> None:
    assert summarize(())["pass_rate"] == 0.0 and summarize(())["harness_share"] == 0.0
    only_harness = (row("sqs/a", "harness", "target_not_healthy"),)
    assert summarize(only_harness)["pass_rate"] == 0.0
    assert summarize(only_harness)["harness_share"] == 1.0
    assert summarize((), ("sqs",))["by_service"] == {
        "sqs": {"passed": 0, "failed": 0, "error": 0, "harness": 0, "excluded": 0}
    }


def test_o11_b10_rates_round_to_four_places() -> None:
    rows = (row("sqs/a", "passed"), row("sqs/b", "failed", "step_diverged"), row("sqs/c", "passed"))
    assert summarize(rows)["pass_rate"] == 0.6667


# --- the document


def test_o11_b10_document_has_the_v1_shape() -> None:
    built = doc()
    assert list(built) == [
        "schema", "suite", "tool", "run_at", "target", "services", "fresh", "summary", "results",
        "results_digest",
    ]  # fmt: skip
    assert built["schema"] == "emulator-fidelity/results/v1"
    assert built["suite"] == {
        "name": "aws-emulator-evaluation-suite",
        "commit": PINNED_COMMIT,
        "licence": "CC0-1.0",
    }
    assert built["tool"] == {"name": "aef", "version": __version__}
    assert built["run_at"] == "2027-01-10T00:00:00Z"
    assert built["target"] == {
        "name": "floci",
        "image": "example/floci",
        "digest": DIGEST,
        "version": "1.0.0",
        "tls": "front",
    }
    assert built["services"] == ["sqs", "sns"]
    assert built["fresh"] == "per-test"
    assert built["summary"] == summarize(ROWS, ("sqs", "sns"))


def test_o11_b10_rows_are_sorted_by_key_and_use_the_class_field() -> None:
    built = doc()
    assert [r["row"] for r in built["results"]] == sorted(r.row for r in ROWS)
    assert built["results"][2] == {
        "row": "sns/publish-fanout-sqs",
        "kind": "behavioral",
        "service": "sns",
        "class": "error",
        "reason": "runner_error",
        "detail": "",
        "duration_ms": 5,
        "operation": "",
        "path": "tests/behavioral/sns/publish-fanout-sqs.json",
    }


def test_o11_b10_a_built_document_is_valid() -> None:
    validate(doc())
    validate(build_document(meta(fresh="per-service"), ()))
    validate(json.loads(json.dumps(doc())))


def test_o11_b10_ac10_digest_ignores_run_time_and_durations() -> None:
    first = build_document(meta(run_at="2027-01-10T00:00:00Z"), ROWS)
    slower = tuple(
        ResultRow(r.row, r.kind, r.service, r.cls, r.reason, r.detail, r.duration_ms + 977,
                  r.operation, r.path)
        for r in reversed(ROWS)
    )  # fmt: skip
    second = build_document(meta(run_at="2027-03-04T05:06:07Z"), slower)
    validate(first)
    validate(second)
    assert first["results_digest"] == second["results_digest"]
    assert first["run_at"] != second["run_at"]


def test_o11_b10_digest_is_sha256_of_the_canonical_document_without_volatile_fields() -> None:
    built = doc()
    stripped = copy.deepcopy(built)
    del stripped["run_at"], stripped["results_digest"]
    for entry in stripped["results"]:
        del entry["duration_ms"]
    expected = "sha256:" + hashlib.sha256(canonical_json(stripped)).hexdigest()
    assert built["results_digest"] == expected == results_digest(built)


@pytest.mark.parametrize(
    "over",
    [
        {"suite_commit": OTHER_COMMIT},
        {"target": make_target("floci", digest="sha256:" + "cd" * 32)},
        {"target": make_target("floci", version="1.0.1")},
        {"fresh": "per-service"},
        {"tool_version": "9.9.9"},
    ],
)
def test_o11_b10_digest_changes_with_anything_that_is_not_volatile(over: dict[str, Any]) -> None:
    assert doc(**over)["results_digest"] != doc()["results_digest"]


def test_o11_b10_digest_changes_when_one_row_changes() -> None:
    changed = (*ROWS[:-1], row("sns/basic", "failed", "assertion_failed"))
    assert build_document(meta(), changed)["results_digest"] != doc()["results_digest"]


def test_o11_b10_canonical_json_is_sorted_compact_utf8() -> None:
    assert canonical_json({"b": [1, 2.5, None, True], "a": "é"}) == (
        '{"a":"é","b":[1,2.5,null,true]}'.encode()
    )
    with pytest.raises(ValueError):
        canonical_json({"rate": float("nan")})


@pytest.mark.parametrize(
    "rows",
    [
        (row("sqs/a", "passed"), row("sqs/a", "failed", "step_diverged")),
        (row("sqs/a", "skipped"),),
        (row("sqs/a", "failed", "because"),),
        (row("sqs/a", "passed", "step_diverged"),),
        (row("sqs/a", "failed", ""),),
        (row("sqs/a", "harness", "unimplemented"),),
        (row("sqs/a", "excluded", "runner_error"),),
        (row("sqs/a\n", "passed"),),
        (row("sqs/a", "failed", "step_diverged", detail="two\nlines"),),
        (row("sqs/a", "passed", detail="x" * 301),),
        (row("kinesis/a", "passed"),),
        (row("sqs/a", "passed", kind="load"),),
        (row("sqs/a", "passed", duration_ms=-1),),
        (row("sqs/../a", "passed"),),
    ],
)
def test_o11_b10_build_refuses_rows_the_schema_does_not_allow(rows: tuple[ResultRow, ...]) -> None:
    with pytest.raises(AefError):
        build_document(meta(), rows)


@pytest.mark.parametrize(
    "over",
    [
        {"suite_commit": "5861b92"},
        {"run_at": "10 January 2027"},
        {"fresh": "weekly"},
        {"services": ()},
        {"tool_version": ""},
        {"target": make_target("floci\n")},
        {"run_at": "2027-01-10T00:00:00Z\n"},
    ],
)
def test_o11_b10_build_refuses_metadata_the_schema_does_not_allow(over: dict[str, Any]) -> None:
    with pytest.raises(AefError):
        doc(**over)


def edited(change: str) -> dict[str, Any]:
    built = doc()
    if change == "missing":
        del built["suite"]
    elif change == "extra":
        built["rank"] = 1
    elif change == "row":
        built["results"][0]["class"] = "error"
    elif change == "summary":
        built["summary"]["passed"] += 1
    elif change == "order":
        built["results"].reverse()
    elif change == "digest":
        built["results_digest"] = "sha256:" + "0" * 64
    elif change == "target":
        built["target"]["digest"] = "sha256:" + "cd" * 32
    elif change == "summary-redigested":
        built["summary"]["passed"] += 1
        built["results_digest"] = results_digest(built)
    elif change == "order-redigested":
        built["results"].reverse()
        built["results_digest"] = results_digest(built)
    return built


@pytest.mark.parametrize(
    "change",
    [
        "missing",
        "extra",
        "row",
        "summary",
        "order",
        "digest",
        "target",
        "summary-redigested",
        "order-redigested",
    ],
)
def test_o11_b10_validate_refuses_an_edited_document(change: str) -> None:
    with pytest.raises(AefError):
        validate(edited(change))


@pytest.mark.parametrize("value", [None, [], "results", 7])
def test_o11_b10_validate_refuses_what_is_not_an_object(value: Any) -> None:
    with pytest.raises(AefError):
        validate(value)


# --- files


def test_o11_b10_write_puts_results_under_the_target_name(tmp_path: Path) -> None:
    built = doc()
    path = write_results(built, tmp_path / "out")
    assert path == tmp_path / "out" / "floci" / "results.json"
    text = path.read_text(encoding="utf-8")
    assert text == json.dumps(built, indent=2, ensure_ascii=False) + "\n"
    assert load_results(path) == built


def test_o11_b10_write_replaces_an_earlier_file_whole(tmp_path: Path) -> None:
    write_results(doc(), tmp_path)
    newer = doc(run_at="2027-02-02T00:00:00Z")
    path = write_results(newer, tmp_path)
    assert load_results(path)["run_at"] == "2027-02-02T00:00:00Z"
    assert sorted(p.name for p in path.parent.iterdir()) == ["results.json"]


def test_o11_b10_write_refuses_an_invalid_document_and_writes_nothing(tmp_path: Path) -> None:
    with pytest.raises(AefError):
        write_results(edited("summary"), tmp_path)
    assert not (tmp_path / "floci" / "results.json").exists()


def test_o11_b10_a_crash_while_writing_keeps_the_earlier_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write_results(doc(), tmp_path)
    before = path.read_bytes()

    def crash(src: Any, dst: Any, **kwargs: Any) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "replace", crash)
    with pytest.raises(OSError):
        write_results(doc(run_at="2027-02-02T00:00:00Z"), tmp_path)
    assert path.read_bytes() == before
    assert sorted(p.name for p in path.parent.iterdir()) == ["results.json"]


def test_o11_b10_load_of_a_missing_file_names_it(tmp_path: Path) -> None:
    with pytest.raises(AefError, match=r"floci/results\.json"):
        load_results(tmp_path / "floci" / "results.json")


@pytest.mark.parametrize("body", [b"", b"{broken", b"[]", b"\xff\xfe", b"[" * 100_000])
def test_o11_b10_load_refuses_what_is_not_a_results_document(tmp_path: Path, body: bytes) -> None:
    path = tmp_path / "results.json"
    path.write_bytes(body)
    with pytest.raises(AefError):
        load_results(path)


def test_o11_b10_load_refuses_a_file_edited_after_the_run(tmp_path: Path) -> None:
    path = write_results(doc(), tmp_path)
    tampered = json.loads(path.read_text())
    tampered["results"][4]["detail"] = "nothing to see here"
    path.write_text(json.dumps(tampered))
    with pytest.raises(AefError):
        load_results(path)


def test_o11_b10_load_refuses_an_oversized_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write_results(doc(), tmp_path)
    monkeypatch.setattr(results, "MAX_RESULTS_BYTES", 100)
    with pytest.raises(AefError, match="too large"):
        load_results(path)


def test_o11_b10_load_all_returns_every_target_in_name_order(tmp_path: Path) -> None:
    for name in ("moto", "elasticmq", "floci"):
        write_results(make_doc(make_target(name), ROWS), tmp_path)
    (tmp_path / "notes").mkdir()
    (tmp_path / "README.txt").write_text("not a result")
    assert [d["target"]["name"] for d in load_all(tmp_path)] == ["elasticmq", "floci", "moto"]


@pytest.mark.parametrize("make_dir", [True, False])
def test_o11_b10_load_all_without_results_is_a_tool_error(tmp_path: Path, make_dir: bool) -> None:
    out = tmp_path / "out"
    if make_dir:
        out.mkdir()
    with pytest.raises(AefError, match="no results"):
        load_all(out)


def test_o11_b10_load_all_refuses_a_folder_named_for_another_target(tmp_path: Path) -> None:
    path = write_results(doc(), tmp_path)
    path.parent.rename(tmp_path / "moto")
    with pytest.raises(AefError, match="moto"):
        load_all(tmp_path)
