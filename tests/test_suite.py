"""B03: the manifest, selection and suite fetch."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import pytest

from aef import cli, suite
from aef.cli import Deps
from aef.errors import AefError
from aef.suite import (
    PINNED_COMMIT,
    SUITE_URL,
    Selection,
    SubprocessGit,
    SuiteTest,
    fetch,
    filter_tests,
    load_manifest,
    parse_manifest,
    render_list,
    select,
    verify_checkout,
)
from aef.system import ProcessResult
from tests.fakes import FAKE_HEAD_FILE, OTHER_COMMIT, Call, FakeGit, FakeProcess, fake_checkout


def line(**over: Any) -> str:
    entry: dict[str, Any] = {
        "key": "sqs/basic",
        "kind": "wire",
        "service": "sqs",
        "operations": ["sqs:CreateQueue"],
        "labels": [],
        "path": "tests/wire/sqs/basic.json",
    }
    entry.update(over)
    return json.dumps({k: v for k, v in entry.items() if v is not None})


def keys(tests: tuple[SuiteTest, ...]) -> list[str]:
    return [t.key for t in tests]


def deps(**over: Any) -> Deps:
    return Deps(stdout=io.StringIO(), stderr=io.StringIO(), **over)


def text_of(stream: Any) -> str:
    assert isinstance(stream, io.StringIO)
    return stream.getvalue()


def partial_of(path: Path) -> Path:
    return path.with_name(path.name + ".partial")


# --- manifest


def test_o11_b03_load_manifest_reads_the_slice(suite_dir: Path) -> None:
    tests = load_manifest(suite_dir)
    assert len(tests) == 10
    assert tests[0] == SuiteTest(
        key="sqs/send-receive-basic",
        kind="wire",
        service="sqs",
        operations=("sqs:CreateQueue", "sqs:SendMessage", "sqs:ReceiveMessage"),
        labels=("standard",),
        path="tests/wire/sqs/send-receive-basic.json",
    )


def test_o11_b03_parse_manifest_skips_blank_lines_and_ignores_unknown_fields() -> None:
    text = "\n" + line() + "\n\n" + line(key="sqs/two", added_upstream={"x": 1}) + "\n"
    assert keys(parse_manifest(text)) == ["sqs/basic", "sqs/two"]


@pytest.mark.parametrize(
    "bad",
    [
        "{not json",
        "[1, 2]",
        line(key=None),
        line(path=None),
        line(operations="sqs:CreateQueue"),
        line(operations=["sqsCreateQueue"]),
        line(operations=[7]),
        line(labels="fifo"),
        line(kind="load"),
        line(service=""),
        line(service="SQS"),
        line(key=""),
        line(key="sqs/../etc"),
        line(key="-sqs/basic"),
        line(key="sqs basic"),
        line(path="/etc/passwd"),
        line(path="tests/../../etc/passwd"),
        line(path="-o/evil.json"),
        line(path=""),
    ],
)
def test_o11_b03_bad_manifest_line_is_a_tool_error_naming_the_line(bad: str) -> None:
    with pytest.raises(AefError, match="line 2"):
        parse_manifest(line(key="sqs/ok") + "\n" + bad + "\n")


def test_o11_b03_duplicate_key_is_a_tool_error() -> None:
    with pytest.raises(AefError, match="sqs/basic"):
        parse_manifest(line() + "\n" + line() + "\n")


@pytest.mark.parametrize("text", ["", "\n\n  \n"])
def test_o11_b03_empty_manifest_is_a_tool_error(text: str) -> None:
    with pytest.raises(AefError, match="empty"):
        parse_manifest(text)


def test_o11_b03_missing_manifest_is_a_tool_error(tmp_path: Path) -> None:
    with pytest.raises(AefError, match=r"manifest\.jsonl"):
        load_manifest(tmp_path)


def test_o11_b03_oversized_manifest_is_refused(
    suite_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(suite, "MAX_MANIFEST_BYTES", 200)
    with pytest.raises(AefError, match="too large"):
        load_manifest(suite_dir)


def test_o11_b03_manifest_that_is_not_utf8_is_a_tool_error(tmp_path: Path) -> None:
    (tmp_path / "manifest.jsonl").write_bytes(b"\xff\xfe{}\n")
    with pytest.raises(AefError):
        load_manifest(tmp_path)


# --- selection


def test_o11_b03_select_keeps_tests_whose_operations_are_all_declared(suite_dir: Path) -> None:
    chosen = select(load_manifest(suite_dir), ("sqs", "sns"), ("sqs", "sns"))
    assert keys(chosen.selected) == [
        "sns/publish-fanout-sqs",
        "sns/topic-attributes",
        "sqs/fifo-dedup-within-window",
        "sqs/one",
        "sqs/send-receive-basic",
    ]
    assert keys(chosen.excluded) == ["sns/lambda-subscription", "sqs/lambda-event-source"]


def test_o11_b03_select_uses_declared_services_for_operations(suite_dir: Path) -> None:
    chosen = select(load_manifest(suite_dir), ("sqs",), ("sqs", "lambda"))
    assert "sqs/lambda-event-source" in keys(chosen.selected)
    assert chosen.excluded == ()


def test_o11_b03_select_drops_services_that_were_not_requested(suite_dir: Path) -> None:
    chosen = select(load_manifest(suite_dir), ("kinesis",), ("kinesis", "sqs", "sns"))
    assert keys(chosen.selected) == ["kinesis/put-get-records"]
    assert chosen.excluded == ()


def test_o11_b03_select_takes_a_test_without_operations() -> None:
    tests = parse_manifest(line(operations=[]))
    assert keys(select(tests, ("sqs",), ("sqs",)).selected) == ["sqs/basic"]


def test_o11_b03_select_with_no_services_selects_nothing(suite_dir: Path) -> None:
    assert select(load_manifest(suite_dir), (), ("sqs",)) == Selection(selected=(), excluded=())


def test_o11_b03_select_order_does_not_depend_on_manifest_order(suite_dir: Path) -> None:
    tests = load_manifest(suite_dir)
    forward = select(tests, ("sqs", "sns"), ("sqs", "sns"))
    assert select(tuple(reversed(tests)), ("sns", "sqs"), ("sns", "sqs")) == forward


@pytest.mark.parametrize(
    ("pattern", "expected"),
    [
        (
            "sqs/*",
            [
                "sqs/fifo-dedup-within-window",
                "sqs/lambda-event-source",
                "sqs/one",
                "sqs/send-receive-basic",
            ],
        ),
        ("one.json", ["sqs/one"]),
        ("tests/wire/sns/topic-attributes.json", ["sns/topic-attributes"]),
        ("test_lambda_*.py", ["sns/lambda-subscription", "sqs/lambda-event-source"]),
        ("sqs/one", ["sqs/one"]),
    ],
)
def test_o11_b03_filter_matches_key_path_or_file_name(
    suite_dir: Path, pattern: str, expected: list[str]
) -> None:
    assert sorted(keys(filter_tests(load_manifest(suite_dir), pattern))) == expected


@pytest.mark.parametrize("pattern", ["nothing-*", "SQS/ONE", ""])
def test_o11_b03_filter_that_matches_nothing_is_a_tool_error(suite_dir: Path, pattern: str) -> None:
    with pytest.raises(AefError, match="no test matches"):
        filter_tests(load_manifest(suite_dir), pattern)


def test_o11_b03_render_list_is_one_tab_separated_line_per_test(suite_dir: Path) -> None:
    chosen = select(load_manifest(suite_dir), ("sqs",), ("sqs",))
    assert render_list(chosen) == (
        "sqs/fifo-dedup-within-window\tsqs\twire\tin_scope\n"
        "sqs/lambda-event-source\tsqs\tbehavioral\texcluded\tout_of_scope_service\n"
        "sqs/one\tsqs\twire\tin_scope\n"
        "sqs/send-receive-basic\tsqs\twire\tin_scope\n"
    )
    assert render_list(Selection(selected=(), excluded=())) == ""


# --- fetch


def test_o11_b03_fetch_clones_beside_then_renames_into_place(tmp_path: Path) -> None:
    dest = tmp_path / "cache" / "suite"
    git = FakeGit()
    fetch(dest, git)
    partial = partial_of(dest)
    assert git.calls[0] == ("clone", SUITE_URL, str(partial))
    assert ("checkout", str(partial), PINNED_COMMIT) in git.calls
    assert (dest / "manifest.jsonl").is_file()
    assert not partial.exists()
    assert git.head(dest) == PINNED_COMMIT


def test_o11_b03_fetch_failure_leaves_no_suite_dir_and_no_partial(tmp_path: Path) -> None:
    dest = tmp_path / "suite"
    with pytest.raises(AefError, match="clone"):
        fetch(dest, FakeGit(fail_clone=True))
    assert not dest.exists() and not partial_of(dest).exists()


def test_o11_b03_fetch_after_a_crash_replaces_the_stale_partial(tmp_path: Path) -> None:
    dest = tmp_path / "suite"
    stale = partial_of(dest)
    stale.mkdir()
    (stale / "left-over").write_text("from the crashed run")
    fetch(dest, FakeGit())
    assert (dest / "manifest.jsonl").is_file()
    assert not (dest / "left-over").exists() and not stale.exists()


def test_o11_b03_fetch_again_is_a_no_op(tmp_path: Path) -> None:
    dest = tmp_path / "suite"
    fetch(dest, FakeGit())
    again = FakeGit()
    fetch(dest, again)
    assert [c[0] for c in again.calls] == ["head"]


def test_o11_b03_fetch_refuses_an_existing_checkout_at_another_commit(tmp_path: Path) -> None:
    dest = fake_checkout(tmp_path / "suite", OTHER_COMMIT)
    git = FakeGit()
    with pytest.raises(AefError, match=OTHER_COMMIT[:12]):
        fetch(dest, git)
    assert (dest / FAKE_HEAD_FILE).read_text() == OTHER_COMMIT
    assert all(c[0] == "head" for c in git.calls)


def test_o11_b03_fetch_refuses_a_directory_that_is_not_a_checkout(tmp_path: Path) -> None:
    dest = tmp_path / "suite"
    dest.mkdir()
    (dest / "notes.txt").write_text("mine")
    with pytest.raises(AefError):
        fetch(dest, FakeGit())
    assert (dest / "notes.txt").read_text() == "mine"


def test_o11_b03_fetch_verifies_the_commit_it_landed_on(tmp_path: Path) -> None:
    dest = tmp_path / "suite"
    with pytest.raises(AefError, match="commit"):
        fetch(dest, FakeGit(lands_on=OTHER_COMMIT))
    assert not dest.exists() and not partial_of(dest).exists()


def test_o11_b03_fetch_of_an_unknown_commit_fails_cleanly(tmp_path: Path) -> None:
    dest = tmp_path / "suite"
    with pytest.raises(AefError):
        fetch(dest, FakeGit(), OTHER_COMMIT)
    assert not dest.exists() and not partial_of(dest).exists()


@pytest.mark.parametrize(
    "commit",
    ["5861b92", "G" * 40, "--upload-pack=touch /tmp/x", "", "A" * 40, PINNED_COMMIT + "\n"],
)
def test_o11_b03_fetch_rejects_a_malformed_commit_before_calling_git(
    tmp_path: Path, commit: str
) -> None:
    git = FakeGit()
    with pytest.raises(AefError, match="commit"):
        fetch(tmp_path / "suite", git, commit)
    assert git.calls == []


def test_o11_b03_verify_checkout_accepts_the_pinned_commit(tmp_path: Path) -> None:
    verify_checkout(fake_checkout(tmp_path / "suite"), FakeGit())


def test_o11_b03_verify_checkout_names_both_commits_on_mismatch(tmp_path: Path) -> None:
    dest = fake_checkout(tmp_path / "suite", OTHER_COMMIT)
    with pytest.raises(AefError) as caught:
        verify_checkout(dest, FakeGit())
    assert OTHER_COMMIT[:12] in str(caught.value) and PINNED_COMMIT[:12] in str(caught.value)


def test_o11_b03_verify_checkout_of_a_missing_directory_is_a_tool_error(tmp_path: Path) -> None:
    with pytest.raises(AefError, match="suite fetch"):
        verify_checkout(tmp_path / "absent", FakeGit())


# --- the real git adapter, argv only


def test_o11_b03_subprocess_git_builds_exact_commands(tmp_path: Path) -> None:
    def respond(call: Call) -> ProcessResult:
        out = PINNED_COMMIT + "\n" if "rev-parse" in call.argv else ""
        return ProcessResult(returncode=0, stdout=out, stderr="")

    process = FakeProcess(respond)
    git = SubprocessGit(process)
    repo = tmp_path / "suite"
    git.clone(SUITE_URL, repo)
    git.checkout(repo, PINNED_COMMIT)
    assert git.head(repo) == PINNED_COMMIT
    assert [c.argv for c in process.calls] == [
        ["git", "clone", "--quiet", "--no-checkout", SUITE_URL, str(repo)],
        ["git", "-C", str(repo), "checkout", "--quiet", "--detach", PINNED_COMMIT],
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
    ]
    assert all(c.timeout_s > 0 for c in process.calls)


@pytest.mark.parametrize(
    "url",
    ["ext::sh -c id", "file:///srv/suite", "http://github.com/aws/x", "--upload-pack=id", ""],
)
def test_o11_b03_subprocess_git_clones_https_only(tmp_path: Path, url: str) -> None:
    process = FakeProcess()
    with pytest.raises(AefError, match="https"):
        SubprocessGit(process).clone(url, tmp_path / "suite")
    assert process.calls == []


def test_o11_b03_subprocess_git_failure_carries_stderr(tmp_path: Path) -> None:
    process = FakeProcess(
        lambda call: ProcessResult(returncode=128, stdout="", stderr="fatal: rate limit exceeded\n")
    )
    with pytest.raises(AefError, match="rate limit exceeded"):
        SubprocessGit(process).clone(SUITE_URL, tmp_path / "suite")


def test_o11_b03_subprocess_git_timeout_is_a_tool_error(tmp_path: Path) -> None:
    process = FakeProcess(lambda call: ProcessResult(returncode=None, stdout="", stderr=""))
    with pytest.raises(AefError, match="timed out"):
        SubprocessGit(process).clone(SUITE_URL, tmp_path / "suite")


def test_o11_b03_subprocess_git_rejects_a_head_that_is_not_a_commit(tmp_path: Path) -> None:
    process = FakeProcess(lambda call: ProcessResult(returncode=0, stdout="HEAD\n", stderr=""))
    with pytest.raises(AefError):
        SubprocessGit(process).head(tmp_path)


def test_o11_b03_subprocess_git_checkout_rejects_an_option_as_commit(tmp_path: Path) -> None:
    process = FakeProcess()
    with pytest.raises(AefError, match="commit"):
        SubprocessGit(process).checkout(tmp_path, "--orphan")
    assert process.calls == []


# --- commands


def test_o11_b03_ac01_suite_list_shows_in_scope_and_excluded(suite_dir: Path) -> None:
    mine = deps()
    code = cli.main(["suite", "list", "--services", "sqs,sns", "--suite-dir", str(suite_dir)], mine)
    assert code == 0
    listed = dict(row.split("\t", 1) for row in text_of(mine.stdout).splitlines())
    assert listed == {
        "sns/lambda-subscription": "sns\tbehavioral\texcluded\tout_of_scope_service",
        "sns/publish-fanout-sqs": "sns\tbehavioral\tin_scope",
        "sns/topic-attributes": "sns\twire\tin_scope",
        "sqs/fifo-dedup-within-window": "sqs\twire\tin_scope",
        "sqs/lambda-event-source": "sqs\tbehavioral\texcluded\tout_of_scope_service",
        "sqs/one": "sqs\twire\tin_scope",
        "sqs/send-receive-basic": "sqs\twire\tin_scope",
    }


def test_o11_b03_suite_list_without_a_suite_exits_2(tmp_path: Path) -> None:
    mine = deps()
    assert cli.main(["suite", "list", "--suite-dir", str(tmp_path / "absent")], mine) == 2
    assert text_of(mine.stderr).startswith("aef: error: ")
    assert text_of(mine.stdout) == ""


def test_o11_b03_suite_fetch_command_fetches_then_is_idempotent(tmp_path: Path) -> None:
    dest = tmp_path / "suite"
    mine = deps(git=FakeGit())
    assert cli.main(["suite", "fetch", "--suite-dir", str(dest)], mine) == 0
    assert PINNED_COMMIT in text_of(mine.stdout)
    assert (dest / "manifest.jsonl").is_file()
    assert cli.main(["suite", "fetch", "--suite-dir", str(dest)], deps(git=FakeGit())) == 0


def test_o11_b03_suite_fetch_command_failure_exits_2(tmp_path: Path) -> None:
    mine = deps(git=FakeGit(fail_clone=True))
    assert cli.main(["suite", "fetch", "--suite-dir", str(tmp_path / "suite")], mine) == 2
    assert "clone" in text_of(mine.stderr)
    assert not (tmp_path / "suite").exists()


def test_o11_b03_suite_fetch_command_passes_the_commit_option(tmp_path: Path) -> None:
    git = FakeGit(known=(OTHER_COMMIT,))
    code = cli.main(
        ["suite", "fetch", "--commit", OTHER_COMMIT, "--suite-dir", str(tmp_path / "suite")],
        deps(git=git),
    )
    assert code == 0
    assert git.head(tmp_path / "suite") == OTHER_COMMIT
