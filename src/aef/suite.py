"""The evaluation suite: fetch at a pinned commit, manifest, selection."""

from __future__ import annotations

import json
import os
import re
import shutil
from collections.abc import Sequence
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
from typing import Protocol, cast

from aef.errors import AefError
from aef.system import Process

SUITE_NAME = "aws-emulator-evaluation-suite"
SUITE_URL = "https://github.com/aws/aws-emulator-evaluation-suite"
SUITE_LICENCE = "CC0-1.0"
PINNED_COMMIT = "5861b9208a1a9c5665cd634c68f00fb562bc7088"
MANIFEST_NAME = "manifest.jsonl"
MAX_MANIFEST_BYTES = 64 * 1024 * 1024
DEFAULT_SERVICES = ("sqs", "sns", "events", "kinesis", "dynamodbstreams")
KINDS = ("behavioral", "wire")
OUT_OF_SCOPE = "out_of_scope_service"

_MAX_KEY_CHARS = 200
_MAX_PATH_CHARS = 300
_CLONE_TIMEOUT_S = 600.0
_GIT_TIMEOUT_S = 60.0
_COMMIT_RE = re.compile(r"[0-9a-f]{40}")
_KEY_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*(/[A-Za-z0-9][A-Za-z0-9._-]*)*")
_SERVICE_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,127}")  # cross-service: a__b
_OPERATION_RE = re.compile(r"[a-z0-9-]+:[A-Za-z0-9]+")
_PATH_RE = re.compile(r"[A-Za-z0-9_./-]+")


@dataclass(frozen=True)
class SuiteTest:
    key: str
    kind: str
    service: str
    operations: tuple[str, ...]
    labels: tuple[str, ...]
    path: str


@dataclass(frozen=True)
class Selection:
    selected: tuple[SuiteTest, ...]
    excluded: tuple[SuiteTest, ...]


class Git(Protocol):
    def clone(self, url: str, dest: Path) -> None: ...

    def checkout(self, repo: Path, commit: str) -> None: ...

    def head(self, repo: Path) -> str: ...


class SubprocessGit:
    def __init__(self, process: Process) -> None:
        self._process = process

    def clone(self, url: str, dest: Path) -> None:
        if not url.startswith("https://"):
            raise AefError("the suite can only be cloned from an https URL")
        self._git(["clone", "--quiet", "--no-checkout", url, str(dest)], _CLONE_TIMEOUT_S)

    def checkout(self, repo: Path, commit: str) -> None:
        _check_commit(commit)
        self._git(["-C", str(repo), "checkout", "--quiet", "--detach", commit], _GIT_TIMEOUT_S)

    def head(self, repo: Path) -> str:
        found = self._git(["-C", str(repo), "rev-parse", "HEAD"], _GIT_TIMEOUT_S).strip()
        if _COMMIT_RE.fullmatch(found) is None:
            raise AefError(f"git rev-parse in {repo} did not print a commit id")
        return found

    def _git(self, args: list[str], timeout_s: float) -> str:
        result = self._process.run(["git", *args], timeout_s=timeout_s)
        command = args[2] if args[0] == "-C" else args[0]
        if result.returncode is None:
            raise AefError(f"git {command} timed out after {timeout_s:.0f} s")
        if result.returncode != 0:
            lines = result.stderr.strip().splitlines()
            reason = lines[-1] if lines else f"exit code {result.returncode}"
            raise AefError(f"git {command} failed: {reason}")
        return result.stdout


def parse_manifest(text: str) -> tuple[SuiteTest, ...]:
    tests: list[SuiteTest] = []
    seen: set[str] = set()
    for number, line in enumerate(text.split("\n"), start=1):
        if not line.strip():
            continue
        try:
            test = _parse_line(line)
            if test.key in seen:
                raise ValueError(f"repeated key {test.key}")
        except (TypeError, ValueError, RecursionError) as error:
            raise AefError(f"{MANIFEST_NAME} line {number}: {error}") from error
        seen.add(test.key)
        tests.append(test)
    if not tests:
        raise AefError(f"{MANIFEST_NAME} is empty")
    return tuple(tests)


def load_manifest(suite_dir: Path) -> tuple[SuiteTest, ...]:
    path = suite_dir / MANIFEST_NAME
    try:
        with path.open("rb") as stream:
            data = stream.read(MAX_MANIFEST_BYTES + 1)
    except OSError as error:
        raise AefError(f"cannot read {path}: {error.strerror or error}") from error
    if len(data) > MAX_MANIFEST_BYTES:
        raise AefError(f"{path} is too large (more than {MAX_MANIFEST_BYTES} bytes)")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise AefError(f"{path} is not valid UTF-8") from error
    return parse_manifest(text)


def select(
    tests: Sequence[SuiteTest], services: Sequence[str], declared: Sequence[str]
) -> Selection:
    selected: list[SuiteTest] = []
    excluded: list[SuiteTest] = []
    for test in sorted(tests, key=lambda t: t.key):
        if test.service not in services:
            continue
        in_scope = all(op.partition(":")[0] in declared for op in test.operations)
        (selected if in_scope else excluded).append(test)
    return Selection(selected=tuple(selected), excluded=tuple(excluded))


def filter_tests(tests: Sequence[SuiteTest], pattern: str) -> tuple[SuiteTest, ...]:
    kept = tuple(
        test
        for test in tests
        if any(
            fnmatchcase(name, pattern)
            for name in (test.key, test.path, PurePosixPath(test.path).name)
        )
    )
    if not kept:
        raise AefError(f"no test matches {pattern!r}")
    return kept


def render_list(selection: Selection) -> str:
    rows = [(test, "in_scope") for test in selection.selected]
    rows += [(test, f"excluded\t{OUT_OF_SCOPE}") for test in selection.excluded]
    rows.sort(key=lambda row: row[0].key)
    return "".join(f"{t.key}\t{t.service}\t{t.kind}\t{state}\n" for t, state in rows)


def fetch(suite_dir: Path, git: Git, commit: str = PINNED_COMMIT) -> None:
    _check_commit(commit)
    if suite_dir.exists():
        _check_head(suite_dir, git, commit)
        return
    partial = suite_dir.with_name(suite_dir.name + ".partial")
    try:
        if partial.is_symlink() or partial.is_file():
            partial.unlink()
        elif partial.exists():
            shutil.rmtree(partial)
        suite_dir.parent.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise AefError(f"cannot prepare {partial}: {error.strerror or error}") from error
    try:
        git.clone(SUITE_URL, partial)
        git.checkout(partial, commit)
        _check_head(partial, git, commit)
        try:
            os.replace(partial, suite_dir)
        except OSError as error:
            raise AefError(
                f"cannot move the suite to {suite_dir}: {error.strerror or error}"
            ) from error
    finally:
        # After a successful rename there is nothing here to remove.
        shutil.rmtree(partial, ignore_errors=True)


def verify_checkout(suite_dir: Path, git: Git, commit: str = PINNED_COMMIT) -> None:
    _check_commit(commit)
    if not suite_dir.is_dir():
        raise AefError(f"no suite in {suite_dir}: run `aef suite fetch` first")
    _check_head(suite_dir, git, commit)


def _check_commit(commit: str) -> None:
    if _COMMIT_RE.fullmatch(commit) is None:
        raise AefError(f"not a full 40-character lower-case hex commit id: {commit!r}")


def _check_head(repo: Path, git: Git, commit: str) -> None:
    found = git.head(repo)
    if found != commit:
        raise AefError(f"suite commit mismatch in {repo}: found {found}, want {commit}")


def _parse_line(line: str) -> SuiteTest:
    """One manifest line. Raises ValueError saying what is wrong with it."""
    entry: object = json.loads(line)
    if not isinstance(entry, dict):
        raise TypeError("not a JSON object")
    fields = cast("dict[str, object]", entry)
    # A wire row has no "key": its "fixture_id" is its name in reports and published scores.
    key = _string(fields, "key" if "key" in fields else "fixture_id")
    if len(key) > _MAX_KEY_CHARS or _KEY_RE.fullmatch(key) is None:
        raise ValueError("invalid key")
    kind = _string(fields, "kind")
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {', '.join(KINDS)}")
    service = _string(fields, "service")
    if _SERVICE_RE.fullmatch(service) is None:
        raise ValueError("invalid service")
    operations = _strings(fields, "operations")
    if any(_OPERATION_RE.fullmatch(op) is None for op in operations):
        raise ValueError("every operation must be written service:Operation")
    labels = _strings(fields, "labels")
    path = _string(fields, "path")
    if (
        len(path) > _MAX_PATH_CHARS
        or _PATH_RE.fullmatch(path) is None
        or path.startswith(("-", "/"))
        or ".." in path.split("/")
    ):
        raise ValueError("invalid path")
    return SuiteTest(
        key=key, kind=kind, service=service, operations=operations, labels=labels, path=path
    )


def _string(fields: dict[str, object], name: str) -> str:
    value = fields.get(name)
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a string")
    return value


def _strings(fields: dict[str, object], name: str) -> tuple[str, ...]:
    value = fields.get(name)
    if isinstance(value, list):
        items = cast("list[object]", value)
        strings = tuple(item for item in items if isinstance(item, str))
        if len(strings) == len(items):
            return strings
    raise ValueError(f"{name} must be a list of strings")
