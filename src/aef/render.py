"""Summaries, the matrix, per-test detail and gaps."""

from __future__ import annotations

import html
import json
import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from aef.errors import AefError

NOTICE_START = "<!-- notice:start -->"
NOTICE_END = "<!-- notice:end -->"
# What a page says when no notice file is named.
TESTS_NOTICE = "The tests were written by AWS, alongside AWS's own emulator, AWS Emulator."
NOT_SCORED = "not scored"
NOT_SCORED_REASON = "not scored: harness could not run enough tests"
NOT_DECLARED = "-"
DEFAULT_MAX_HARNESS_SHARE = 0.30
MATRIX_TITLE = "AWS emulator fidelity matrix"
SECTION_DIFFERENT = "Different behaviour"
SECTION_UNIMPLEMENTED = "Not implemented"
MAX_NOTICE_BYTES = 64 * 1024

_COUNTS = ("passed", "failed", "error", "harness", "excluded")
_DETAIL_FIELDS = ("row", "kind", "class", "reason", "operation", "detail", "path")


def extract_notice(text: str) -> str:
    if text.count(NOTICE_START) == 1 and text.count(NOTICE_END) == 1:
        before, end, _ = text.partition(NOTICE_END)
        _, start, notice = before.partition(NOTICE_START)
        if start and end and notice.strip():
            return notice.strip()
    raise AefError(f"need exactly one non-empty notice between {NOTICE_START} and {NOTICE_END}")


def read_notice(path: Path) -> str:
    """The marked notice of the file at `path`."""
    try:
        with path.open("rb") as stream:
            data = stream.read(MAX_NOTICE_BYTES + 1)
    except OSError as error:
        raise AefError(f"cannot read the notice {path}: {error.strerror or error}") from error
    if len(data) > MAX_NOTICE_BYTES:
        raise AefError(f"the notice file {path} is too large (over {MAX_NOTICE_BYTES} bytes)")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise AefError(f"the notice file {path} is not valid UTF-8") from error
    return extract_notice(text)


def write_pages(pages: Mapping[Path, str]) -> None:
    """Write each page whole: a temporary file beside it, then a rename."""
    for path, text in pages.items():
        try:
            _write_whole(path, text)
        except OSError as error:
            raise AefError(f"cannot write {path}: {error.strerror or error}") from error


def over_limit(docs: Sequence[Mapping[str, Any]], max_harness_share: float) -> tuple[str, ...]:
    return tuple(
        sorted(
            doc["target"]["name"]
            for doc in docs
            if doc["summary"]["harness_share"] > max_harness_share
        )
    )


def summarize(docs: Sequence[Mapping[str, Any]], fmt: str) -> str:
    ordered = _by_name(docs)
    if fmt == "json":
        targets = [{"name": d["target"]["name"], "summary": d["summary"]} for d in ordered]
        return json.dumps({"targets": targets}, indent=2) + "\n"
    if fmt != "md":
        raise ValueError(f"unknown format: {fmt!r}")
    rows: list[list[str]] = [["target", "service", *_COUNTS]]
    for doc in ordered:
        summary = doc["summary"]
        per_service = sorted(summary["by_service"].items())
        for service, counts in [*per_service, ("all", summary)]:
            rows.append([doc["target"]["name"], service, *(str(counts[c]) for c in _COUNTS)])
    return _md_table(rows)


def matrix(
    docs: Sequence[Mapping[str, Any]],
    fmt: str,
    *,
    notice: str,
    max_harness_share: float = DEFAULT_MAX_HARNESS_SHARE,
) -> str:
    _check_page_format(fmt)
    if not docs:
        raise ValueError("no results to render")
    if not notice.strip():
        raise ValueError("the notice must not be blank")
    ordered = _by_name(docs)
    commits = sorted({d["suite"]["commit"] for d in ordered})
    if len(commits) > 1:
        raise AefError(f"results come from different suite commits: {', '.join(commits)}")
    unscored = over_limit(ordered, max_harness_share)

    facts = [f"Suite: {ordered[0]['suite']['name']} at commit {commits[0]}"]
    for doc in ordered:
        target = doc["target"]
        line = (
            f"{target['name']}: version {target['version']}, digest {target['digest']}, "
            f"run {doc['run_at']}, {doc['fresh']}, "
            f"harness share {doc['summary']['harness_share']}"
        )
        if target["name"] in unscored:
            line += f" — {NOT_SCORED_REASON}"
        facts.append(line)

    rows: list[list[str]] = [["service", *(d["target"]["name"] for d in ordered)]]
    for service in sorted({name for d in ordered for name in d["services"]}):
        rows.append([service, *(_cell(d, service, unscored) for d in ordered)])

    notice_lines = notice.splitlines()
    if fmt == "md":
        return "\n".join(
            [
                f"# {MATRIX_TITLE}",
                "",
                *(_md(line) for line in notice_lines),
                "",
                *(f"- {_md(fact)}" for fact in facts),
                "",
                _md_table(rows),
            ]
        )
    return _html_page(
        MATRIX_TITLE,
        [
            *(f"<p>{html.escape(line)}</p>" for line in notice_lines),
            "<ul>",
            *(f"<li>{html.escape(fact)}</li>" for fact in facts),
            "</ul>",
            *_html_table(rows),
        ],
    )


def detail(doc: Mapping[str, Any], fmt: str) -> str:
    _check_page_format(fmt)
    title = f"{doc['target']['name']}: per-test results"
    commit = f"Suite commit: {doc['suite']['commit']}"
    rows: list[list[str]] = [["test", *_DETAIL_FIELDS[1:]]]
    for entry in sorted(doc["results"], key=lambda e: e["row"]):
        rows.append([entry[field] for field in _DETAIL_FIELDS])
    if fmt == "md":
        return f"# {_md(title)}\n\n{_md(commit)}\n\n{_md_table(rows)}"
    return _html_page(title, [f"<p>{html.escape(commit)}</p>", *_html_table(rows)])


def gaps(doc: Mapping[str, Any], fmt: str) -> str:
    if fmt not in ("md", "json"):
        raise ValueError(f"unknown format: {fmt!r}")
    failed = [e for e in doc["results"] if e["class"] == "failed"]
    different = _groups([e for e in failed if e["reason"] != "unimplemented"])
    unimplemented = _groups([e for e in failed if e["reason"] == "unimplemented"])
    target = doc["target"]["name"]
    commit = doc["suite"]["commit"]
    if fmt == "json":
        report = {
            "target": target,
            "suite_commit": commit,
            "different": different,
            "unimplemented": unimplemented,
        }
        return json.dumps(report, indent=2) + "\n"
    lines = [f"# Gaps: {_md(target)}", "", f"Suite commit: {_md(commit)}"]
    for section, groups in (
        (SECTION_DIFFERENT, different),
        (SECTION_UNIMPLEMENTED, unimplemented),
    ):
        lines += ["", f"## {section}"]
        for group in groups:
            operation = group["operation"] or "(no diverging step)"
            lines += ["", f"### {_md(group['service'])} · {_md(operation)}", ""]
            lines += [
                f"- `{_md(row['row'])}`: {_md(row['detail'])} (`{_md(row['path'])}`)"
                for row in group["rows"]
            ]
    return "".join(f"{line}\n" for line in lines)


def _by_name(docs: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return sorted(docs, key=lambda d: d["target"]["name"])


def _check_page_format(fmt: str) -> None:
    if fmt not in ("md", "html"):
        raise ValueError(f"unknown format: {fmt!r}")


def _cell(doc: Mapping[str, Any], service: str, unscored: Sequence[str]) -> str:
    if doc["target"]["name"] in unscored:
        return NOT_SCORED
    if service not in doc["services"]:
        return NOT_DECLARED
    counts = doc["summary"]["by_service"][service]
    return f"{counts['passed']} / {counts['passed'] + counts['failed']}"


def _groups(entries: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[tuple[str, str], list[dict[str, str]]] = {}
    for entry in sorted(entries, key=lambda e: e["row"]):
        row = {name: entry[name] for name in ("row", "detail", "path")}
        grouped.setdefault((entry["service"], entry["operation"]), []).append(row)
    return [
        {"service": service, "operation": operation, "rows": rows}
        for (service, operation), rows in sorted(grouped.items())
    ]


def _md(text: str) -> str:
    escaped = html.escape(text, quote=False).replace("|", "\\|")
    return re.sub(r"[\r\n]", " ", escaped)


def _md_table(rows: Sequence[Sequence[str]]) -> str:
    """The first row is the header."""
    lines = ["| " + " | ".join(_md(cell) for cell in row) + " |" for row in rows]
    lines.insert(1, "|" + "---|" * len(rows[0]))
    return "".join(f"{line}\n" for line in lines)


def _html_table(rows: Sequence[Sequence[str]]) -> list[str]:
    """The first row is the header."""
    lines = ["<table>"]
    for number, row in enumerate(rows):
        tag = "td" if number else "th"
        cells = "".join(f"<{tag}>{html.escape(cell)}</{tag}>" for cell in row)
        lines.append(f"<tr>{cells}</tr>")
    lines.append("</table>")
    return lines


def _html_page(title: str, body: Sequence[str]) -> str:
    lines = [
        "<!doctype html>",
        '<html lang="en">',
        "<head>",
        '<meta charset="utf-8">',
        f"<title>{html.escape(title)}</title>",
        "</head>",
        "<body>",
        f"<h1>{html.escape(title)}</h1>",
        *body,
        "</body>",
        "</html>",
    ]
    return "".join(f"{line}\n" for line in lines)


def _write_whole(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".aef-", suffix=".tmp")
    temporary = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
            os.fchmod(stream.fileno(), 0o644)
            stream.write(text)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
