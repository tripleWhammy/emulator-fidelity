"""The results.json model, schema check and digest."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import jsonschema
import jsonschema.protocols

from aef import __version__, suite
from aef.errors import AefError
from aef.targets import Target

SCHEMA_ID = "emulator-fidelity/results/v1"
SCHEMA_PATH = Path(__file__).resolve().parents[2] / "schema" / "results-v1.json"
TOOL_NAME = "aef"
RESULTS_NAME = "results.json"
MAX_RESULTS_BYTES = 64 * 1024 * 1024
FRESH_MODES = ("per-test", "per-service")
RATE_DIGITS = 4


@dataclass(frozen=True)
class ResultRow:
    row: str
    kind: str
    service: str
    cls: str
    reason: str = ""
    detail: str = ""
    duration_ms: int = 0
    operation: str = ""
    path: str = ""


@dataclass(frozen=True)
class RunMeta:
    target: Target
    services: tuple[str, ...]
    suite_commit: str
    run_at: str
    fresh: str = "per-test"
    tool_version: str = __version__


_CLASSES = ("passed", "failed", "error", "harness", "excluded")


def format_run_at(moment: datetime) -> str:
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError("run time must be timezone-aware")
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _rate(top: int, bottom: int) -> float:
    return round(top / bottom, RATE_DIGITS) if bottom else 0.0


def _counts(rows: Sequence[ResultRow]) -> dict[str, int]:
    return {name: sum(1 for r in rows if r.cls == name) for name in _CLASSES}


def summarize(rows: Sequence[ResultRow], services: Sequence[str] = ()) -> dict[str, Any]:
    counts = _counts(rows)
    names = sorted({*services, *(r.service for r in rows)})
    return {
        **counts,
        "pass_rate": _rate(counts["passed"], counts["passed"] + counts["failed"]),
        "harness_share": _rate(
            counts["harness"],
            counts["passed"] + counts["failed"] + counts["error"] + counts["harness"],
        ),
        "by_service": {n: _counts([r for r in rows if r.service == n]) for n in names},
    }


def canonical_json(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")


def results_digest(doc: Mapping[str, Any]) -> str:
    stripped = {
        k: copy.deepcopy(v) for k, v in doc.items() if k not in ("run_at", "results_digest")
    }
    for entry in stripped.get("results", []):
        if isinstance(entry, dict):
            cast("dict[str, Any]", entry).pop("duration_ms", None)
    return "sha256:" + hashlib.sha256(canonical_json(stripped)).hexdigest()


def build_document(meta: RunMeta, rows: Sequence[ResultRow]) -> dict[str, Any]:
    target = meta.target
    doc: dict[str, Any] = {
        "schema": SCHEMA_ID,
        "suite": {
            "name": suite.SUITE_NAME,
            "commit": meta.suite_commit,
            "licence": suite.SUITE_LICENCE,
        },
        "tool": {"name": TOOL_NAME, "version": meta.tool_version},
        "run_at": meta.run_at,
        "target": {
            "name": target.name,
            "image": target.image,
            "digest": target.digest,
            "version": target.version,
            "tls": target.tls,
        },
        "services": list(meta.services),
        "fresh": meta.fresh,
        "summary": summarize(rows, meta.services),
        "results": [
            {
                "row": r.row,
                "kind": r.kind,
                "service": r.service,
                "class": r.cls,
                "reason": r.reason,
                "detail": r.detail,
                "duration_ms": r.duration_ms,
                "operation": r.operation,
                "path": r.path,
            }
            for r in sorted(rows, key=lambda r: r.row)
        ],
    }
    doc["results_digest"] = _safe_digest(doc)
    validate(doc)
    return doc


def _safe_digest(doc: Mapping[str, Any]) -> str:
    try:
        return results_digest(doc)
    except (ValueError, TypeError, RecursionError) as error:
        raise AefError(f"results cannot be digested: {error}") from None


def _validator() -> jsonschema.protocols.Validator:
    try:
        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise AefError(f"cannot read the results schema {SCHEMA_PATH}: {error}") from None
    return jsonschema.Draft202012Validator(schema)


def _schema_errors(doc: Mapping[str, Any]) -> list[str]:
    validator = _validator()
    errors = sorted(
        validator.iter_errors(cast("Any", doc)), key=lambda e: [str(p) for p in e.absolute_path]
    )
    return [f"{'/'.join(str(p) for p in e.absolute_path) or '<root>'}: {e.message}" for e in errors]


def validate(doc: object) -> None:
    if not isinstance(doc, dict):
        raise AefError("results must be a JSON object")
    try:
        problems = _schema_errors(cast("dict[str, Any]", doc))
    except RecursionError:
        raise AefError("results are nested too deeply") from None
    if problems:
        raise AefError(f"results do not match the schema: {problems[0]}")
    data = cast("dict[str, Any]", doc)
    entries = cast("list[dict[str, Any]]", data["results"])
    keys = [e["row"] for e in entries]
    if keys != sorted(set(keys)):
        raise AefError("results rows must be sorted by row, with no repeat")
    services = cast("list[str]", data["services"])
    for entry in entries:
        if entry["service"] not in services:
            raise AefError(f"row {entry['row']!r} has a service outside services")
    rows = [
        ResultRow(
            e["row"], e["kind"], e["service"], e["class"], e["reason"], e["detail"],
            e["duration_ms"], e["operation"], e["path"],
        )
        for e in entries
    ]  # fmt: skip
    if data["summary"] != summarize(rows, services):
        raise AefError("results summary does not match the rows")
    if data["results_digest"] != _safe_digest(data):
        raise AefError("results digest does not match the document")


def write_results(doc: Mapping[str, Any], out_dir: Path) -> Path:
    validate(doc)
    path = out_dir / doc["target"]["name"] / RESULTS_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(doc, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".results-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return path


def load_results(path: Path) -> dict[str, Any]:
    limit = MAX_RESULTS_BYTES
    try:
        with open(path, "rb") as handle:
            raw = handle.read(limit + 1)
    except OSError as error:
        raise AefError(f"cannot read {path}: {error.strerror or error}") from None
    if len(raw) > limit:
        raise AefError(f"{path} is too large (over {limit} bytes)")
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError) as error:
        raise AefError(f"{path} is not valid JSON: {type(error).__name__}") from None
    try:
        validate(doc)
    except AefError as error:
        raise AefError(f"{path}: {error}") from None
    return cast("dict[str, Any]", doc)


def load_all(out_dir: Path) -> list[dict[str, Any]]:
    try:
        names = sorted(p.name for p in out_dir.iterdir())
    except OSError:
        names = []
    docs: list[dict[str, Any]] = []
    for name in names:
        path = out_dir / name / RESULTS_NAME
        if not path.is_file():
            continue
        doc = load_results(path)
        if doc["target"]["name"] != name:
            raise AefError(f"folder {name!r} holds results for target {doc['target']['name']!r}")
        docs.append(doc)
    if not docs:
        raise AefError(f"no results found under {out_dir}")
    return docs
