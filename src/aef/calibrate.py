"""Compares a run with AWS's published scores."""

from __future__ import annotations

import gzip
import json
import zlib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from aef.errors import AefError

DEFAULT_TOLERANCE = 0.02
DEFAULT_TARGET = "aws-emulator"
MAX_PUBLISHED_BYTES = 256 * 1024 * 1024


@dataclass(frozen=True)
class PublishedTest:
    key: str
    service: str
    passed: bool


@dataclass(frozen=True)
class PublishedScores:
    emulator_version: str
    suite_commit: str
    tests: tuple[PublishedTest, ...]


@dataclass(frozen=True)
class ServiceDiff:
    service: str
    common: int
    ours_passed: int
    published_passed: int
    differing: tuple[str, ...]
    over: bool


@dataclass(frozen=True)
class Calibration:
    services: tuple[ServiceDiff, ...]
    exceeded: bool


def _text(entry: Mapping[str, Any], name: str, where: str) -> str:
    value = entry.get(name)
    if not isinstance(value, str):
        raise AefError(f"published scores: {where}{name!r} must be a string")
    return value


def _object(value: object, what: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise AefError(f"published scores: {what} must be an object")
    return cast("dict[str, Any]", value)


def _row_key(unit_id: str, kind: str) -> str:
    """The results row of a published unit: a behavioral ID is `<service>.<name>`."""
    return unit_id.replace(".", "/", 1) if kind == "behavioral" else unit_id


def parse_published(data: bytes) -> PublishedScores:
    """AWS's `scores.json`. It names neither the suite commit nor the emulator's version
    (its `commit` is the emulator's), so both are left empty here."""
    try:
        doc: object = json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError) as error:
        raise AefError(f"published scores are not valid JSON: {type(error).__name__}") from None
    top = _object(doc, "the document")
    if top.get("schemaVersion") != 1:
        raise AefError("published scores: 'schemaVersion' must be 1")
    entries = top.get("units")
    if not isinstance(entries, list):
        raise AefError("published scores: 'units' must be a list")
    tests: dict[str, PublishedTest] = {}
    for index, value in enumerate(cast("list[object]", entries)):
        where = f"units[{index}] "
        entry = _object(value, where.strip())
        outcome = _text(entry, "outcome", where)
        if outcome == "skipped":
            continue
        key = _row_key(_text(entry, "unitId", where), _text(entry, "kind", where))
        if key in tests:
            raise AefError(f"published scores: repeated unit {key!r}")
        services = entry.get("services")
        first = cast("list[object]", services)[0] if isinstance(services, list) and services else ""
        tests[key] = PublishedTest(key=key, service=str(first), passed=outcome == "pass")
    return PublishedScores("", "", tuple(tests.values()))


def load_published(path: Path) -> PublishedScores:
    limit = MAX_PUBLISHED_BYTES
    opener = gzip.open if path.name.endswith(".gz") else open
    try:
        with opener(path, "rb") as handle:
            data = handle.read(limit + 1)
    except (OSError, EOFError, zlib.error) as error:
        raise AefError(f"cannot read {path}: {error}") from None
    if len(data) > limit:
        raise AefError(f"{path} is too large (over {limit} bytes)")
    return parse_published(data)


def calibrate(
    doc: Mapping[str, Any],
    published: PublishedScores,
    *,
    tolerance: float = DEFAULT_TOLERANCE,
) -> Calibration:
    if not 0.0 <= tolerance <= 1.0:
        raise ValueError(f"tolerance must be from 0 to 1, not {tolerance}")
    commit: str = doc["suite"]["commit"]
    if published.suite_commit and commit != published.suite_commit:
        raise AefError(
            f"suite commit differs: ours {commit[:12]}, published {published.suite_commit[:12]}"
        )
    version: str = doc["target"]["version"]
    if version and published.emulator_version and version != published.emulator_version:
        raise AefError(
            f"emulator version differs: ours {version!r}, published {published.emulator_version!r}"
        )
    theirs = {test.key: test.passed for test in published.tests}
    common = [r for r in doc["results"] if r["class"] != "excluded" and r["row"] in theirs]
    if not common:
        raise AefError(
            "nothing to compare: no test is in both the results and the published scores"
        )
    services: list[ServiceDiff] = []
    for name in sorted(doc["services"]):
        # key -> (passed here, passed in the published scores)
        pairs: dict[str, tuple[bool, bool]] = {
            r["row"]: (r["class"] == "passed", theirs[r["row"]])
            for r in common
            if r["service"] == name
        }
        differing = tuple(sorted(key for key, (here, there) in pairs.items() if here != there))
        services.append(
            ServiceDiff(
                service=name,
                common=len(pairs),
                ours_passed=sum(here for here, _ in pairs.values()),
                published_passed=sum(there for _, there in pairs.values()),
                differing=differing,
                over=len(differing) > round(tolerance * len(pairs), 9),
            )
        )
    return Calibration(tuple(services), any(s.over for s in services))


def render_calibration(cal: Calibration) -> str:
    lines: list[str] = []
    for diff in cal.services:
        lines.append(
            f"{diff.service}: {diff.common} common, {diff.ours_passed} passed here, "
            f"{diff.published_passed} published, {len(diff.differing)} differing"
        )
        lines.extend(f"  {key}" for key in diff.differing)
    lines.append(f"calibration: {'EXCEEDED' if cal.exceeded else 'within tolerance'}")
    return "".join(f"{line}\n" for line in lines)
