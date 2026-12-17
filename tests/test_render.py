"""B12: summaries, the matrix, per-test detail and gaps."""

from __future__ import annotations

import io
import json
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest

from aef import cli, render
from aef.cli import Deps
from aef.errors import AefError
from aef.render import (
    NOT_DECLARED,
    NOT_SCORED,
    NOT_SCORED_REASON,
    NOTICE_END,
    NOTICE_START,
    extract_notice,
    over_limit,
)
from aef.results import ResultRow
from aef.suite import PINNED_COMMIT
from tests.fakes import DIGEST, OTHER_COMMIT, make_doc, make_target, row, write_doc

NOTICE = (
    "The tests were written by AWS, alongside AWS's own emulator.\n"
    "This page is run by the repository owner, who has contributed to Floci.\n"
    "Report an error by opening an issue on this repository."
)
NOTICE_FILE = f"# Neutrality\n\nIntro.\n\n{NOTICE_START}\n{NOTICE}\n{NOTICE_END}\n\nMore.\n"
SCRIPT = "<script>alert(1)</script>"
BANNED = ("rank", "grade", "winner", "best", "worst", "leader", "%")
ALLOWED_TAGS = {"html", "head", "meta", "title", "body", "h1", "h2", "p", "ul", "li", "table", "tr",
                "th", "td"}  # fmt: skip
ALLOWED_ATTRS = {"lang", "charset"}


def rows_for(service: str, **counts: int) -> list[ResultRow]:
    reasons = {
        "passed": "",
        "failed": "step_diverged",
        "error": "runner_error",
        "harness": "connection_failed",
        "excluded": "out_of_scope_service",
    }
    out: list[ResultRow] = []
    for cls, count in counts.items():
        out += [row(f"{service}/{cls}-{n:02d}", cls, reasons[cls]) for n in range(count)]
    return out


def three_docs() -> list[dict[str, Any]]:
    """elasticmq: sqs only. floci: harness share 0.45. moto: sqs and sns."""
    elasticmq = make_doc(
        make_target("elasticmq", services=("sqs",), version="1.6.9"),
        rows_for("sqs", passed=2, failed=1),
    )
    floci = make_doc(
        make_target("floci", version="2.6.0"),
        rows_for("sqs", passed=5, failed=3, harness=5)
        + rows_for("sns", passed=2, failed=1, harness=4),
        run_at="2027-01-11T00:00:00Z",
    )
    moto = make_doc(
        make_target("moto", version="5.1.0", digest="sha256:" + "cd" * 32),
        rows_for("sqs", passed=3, excluded=2) + rows_for("sns", passed=1, failed=1, error=1),
    )
    return [moto, floci, elasticmq]


def gap_doc() -> dict[str, Any]:
    return make_doc(
        make_target("floci"),
        [
            row("sqs/fifo-dedup", "failed", "step_diverged", operation="sqs:SendMessage",
                detail="step 4: status 200, expected 400"),
            row("sqs/fifo-order", "failed", "step_diverged", operation="sqs:SendMessage",
                detail="step 2: body differs"),
            row("sns/filter-policy", "failed", "assertion_failed", kind="behavioral",
                detail="AssertionError: 3 messages, expected 2"),
            row("sns/topic-attributes", "failed", "unimplemented",
                operation="sns:GetTopicAttributes", detail="step 2: status 400, expected 200"),
            row("sqs/basic", "passed"),
            row("sqs/unreachable", "harness", "connection_failed", detail="Connection refused"),
            row("sqs/broken-fixture", "error", "runner_error", detail="KeyError"),
        ],
    )  # fmt: skip


class Cells(HTMLParser):
    """Collects the text of every table row, cell by cell, and every tag name."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[list[str]] = []
        self.tags: set[str] = set()
        self.attrs: set[str] = set()
        self._cell: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.add(tag)
        self.attrs |= {name for name, _ in attrs}
        if tag == "tr":
            self.rows.append([])
        elif tag in ("td", "th"):
            self._cell = []

    def handle_endtag(self, tag: str) -> None:
        if tag in ("td", "th") and self._cell is not None:
            self.rows[-1].append(" ".join("".join(self._cell).split()))
            self._cell = None

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell.append(data)


def cells(page: str) -> Cells:
    parser = Cells()
    parser.feed(page)
    return parser


def md_table(text: str, first_header: str) -> list[list[str]]:
    lines = text.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith(f"| {first_header} |"))
    table: list[list[str]] = []
    for line in lines[start:]:
        if not line.startswith("|"):
            break
        table.append([cell.strip() for cell in line.strip("|").split("|")])
    return [table[0], *table[2:]]


def run_cli(*argv: str) -> tuple[int, str, str]:
    deps = Deps(stdout=io.StringIO(), stderr=io.StringIO())
    code = cli.main(list(argv), deps)
    assert isinstance(deps.stdout, io.StringIO) and isinstance(deps.stderr, io.StringIO)
    return code, deps.stdout.getvalue(), deps.stderr.getvalue()


@pytest.fixture
def out_dir(tmp_path: Path) -> Path:
    for doc in three_docs():
        write_doc(tmp_path / "out", doc)
    return tmp_path / "out"


@pytest.fixture
def notice_file(tmp_path: Path) -> Path:
    path = tmp_path / "neutrality.md"
    path.write_text(NOTICE_FILE)
    return path


EXPECTED_MATRIX = [
    ["service", "elasticmq", "floci", "moto"],
    ["sns", NOT_DECLARED, NOT_SCORED, "1 / 2"],
    ["sqs", "2 / 3", NOT_SCORED, "3 / 3"],
]


# --- notice


def test_o11_b12_extract_notice_returns_the_marked_block() -> None:
    assert extract_notice(NOTICE_FILE) == NOTICE


@pytest.mark.parametrize(
    "text",
    [
        "no markers at all",
        f"{NOTICE_START}\nnever closed",
        f"{NOTICE_END}\nwrong order\n{NOTICE_START}",
        f"{NOTICE_START}\n   \n{NOTICE_END}",
        f"{NOTICE_START}\na\n{NOTICE_END}\n{NOTICE_START}\nb\n{NOTICE_END}",
        "",
    ],
)
def test_o11_b12_extract_notice_refuses_a_missing_empty_or_repeated_block(text: str) -> None:
    with pytest.raises(AefError, match="notice"):
        extract_notice(text)


# --- matrix


def test_o11_b12_ac11_matrix_shows_counts_or_not_scored_in_alphabetical_order() -> None:
    text = render.matrix(three_docs(), "md", notice=NOTICE)
    assert text.startswith(f"# {render.MATRIX_TITLE}\n")
    assert md_table(text, "service") == EXPECTED_MATRIX
    assert "| service | elasticmq | floci | moto |\n|---|---|---|---|\n" in text
    lowered = text.lower()
    for word in BANNED:
        assert word not in lowered, word
    floci_lines = [line for line in text.splitlines() if "floci" in line and "|" not in line]
    assert any(NOT_SCORED_REASON in line for line in floci_lines)
    assert not any(
        NOT_SCORED in line for line in text.splitlines() if "moto" in line and "|" not in line
    )


def test_o11_b12_matrix_html_holds_the_same_cells_as_markdown() -> None:
    page = render.matrix(three_docs(), "html", notice=NOTICE)
    parsed = cells(page)
    assert parsed.rows == EXPECTED_MATRIX
    assert page.lstrip().lower().startswith("<!doctype html>")
    for word in BANNED:
        assert word not in page.lower(), word


def test_o11_b12_matrix_html_has_no_script_style_colour_or_outside_resource() -> None:
    parsed = cells(render.matrix(three_docs(), "html", notice=NOTICE))
    assert parsed.tags <= ALLOWED_TAGS and parsed.attrs <= ALLOWED_ATTRS
    detail = cells(render.detail(gap_doc(), "html"))
    assert detail.tags <= ALLOWED_TAGS and detail.attrs <= ALLOWED_ATTRS


@pytest.mark.parametrize("fmt", ["md", "html"])
def test_o11_b12_matrix_header_states_commit_versions_digests_dates_and_harness_shares(
    fmt: str,
) -> None:
    text = render.matrix(three_docs(), fmt, notice=NOTICE)
    assert PINNED_COMMIT in text
    for needle in ("1.6.9", "2.6.0", "5.1.0", DIGEST, "sha256:" + "cd" * 32,
                   "2027-01-10T00:00:00Z", "2027-01-11T00:00:00Z", "0.45", "per-test"):  # fmt: skip
        assert needle in text, needle
    for line in NOTICE.splitlines():
        assert line.replace("'", "&#x27;") in text or line in text, line


def test_o11_b12_matrix_limit_is_strictly_greater_than() -> None:
    at_limit = render.matrix(three_docs(), "md", notice=NOTICE, max_harness_share=0.45)
    assert md_table(at_limit, "service")[2] == ["sqs", "2 / 3", "5 / 8", "3 / 3"]
    assert NOT_SCORED not in at_limit
    assert over_limit(three_docs(), 0.45) == ()
    assert over_limit(three_docs(), 0.30) == ("floci",)
    assert over_limit(three_docs(), 0.0) == ("floci",)


def test_o11_b12_matrix_shows_zero_over_zero_for_a_declared_service_nothing_scored_in() -> None:
    doc = make_doc(make_target("moto"), rows_for("sqs", passed=1) + rows_for("sns", error=2))
    assert md_table(render.matrix([doc], "md", notice=NOTICE), "service") == [
        ["service", "moto"],
        ["sns", "0 / 0"],
        ["sqs", "1 / 1"],
    ]


def test_o11_b12_matrix_refuses_results_from_different_suite_commits() -> None:
    docs = three_docs()
    docs[0] = make_doc(make_target("moto"), rows_for("sqs", passed=1), commit=OTHER_COMMIT)
    with pytest.raises(AefError, match="commit"):
        render.matrix(docs, "md", notice=NOTICE)


def test_o11_b12_matrix_needs_results_a_notice_and_a_known_format() -> None:
    with pytest.raises(ValueError):
        render.matrix([], "md", notice=NOTICE)
    with pytest.raises(ValueError):
        render.matrix(three_docs(), "md", notice="  ")
    with pytest.raises(ValueError):
        render.matrix(three_docs(), "pdf", notice=NOTICE)


def hostile_doc() -> dict[str, Any]:
    target = make_target("floci", version="<b>2.6</b>|x", image='evil/"><i>img</i>')
    return make_doc(
        target,
        [
            row("sqs/a", "failed", "step_diverged", detail=SCRIPT, operation="sqs:<u>Op</u>"),
            row("sqs/b", "passed"),
        ],
    )


def test_o11_b12_matrix_escapes_target_text_in_html_and_markdown() -> None:
    page = render.matrix([hostile_doc()], "html", notice="Run by <b>me</b> & co.")
    assert "<b>" not in page and "<i>" not in page
    assert "&lt;b&gt;2.6&lt;/b&gt;|x" in page
    assert "Run by &lt;b&gt;me&lt;/b&gt; &amp; co." in page
    text = render.matrix([hostile_doc()], "md", notice=NOTICE)
    assert "<b>" not in text
    assert "&lt;b&gt;2.6&lt;/b&gt;\\|x" in text


# --- detail


@pytest.mark.parametrize("fmt", ["md", "html"])
def test_o11_b12_detail_lists_every_test_with_class_reason_and_path(fmt: str) -> None:
    page = render.detail(gap_doc(), fmt)
    table = cells(page).rows if fmt == "html" else md_table(page, "test")
    assert table[0] == ["test", "kind", "class", "reason", "operation", "detail", "path"]
    assert [line[0] for line in table[1:]] == sorted(r["row"] for r in gap_doc()["results"])
    assert ["sqs/fifo-dedup", "wire", "failed", "step_diverged", "sqs:SendMessage",
            "step 4: status 200, expected 400", "tests/wire/sqs/fifo-dedup.json"] in table  # fmt: skip
    assert "floci: per-test results" in page and PINNED_COMMIT in page
    if fmt == "md":
        assert page.startswith("# floci: per-test results\n")


def test_o11_b12_detail_escapes_what_the_target_sent() -> None:
    page = render.detail(hostile_doc(), "html")
    assert "<script" not in page and "<u>" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert not cells(page).tags & {"script", "u", "b", "i"}
    text = render.detail(hostile_doc(), "md")
    assert "<script" not in text and "&lt;script&gt;" in text


def test_o11_b12_detail_keeps_a_pipe_or_newline_inside_one_markdown_cell() -> None:
    doc = make_doc(
        make_target("floci"), [row("sqs/a", "failed", "assertion_failed", detail="a | b")]
    )
    doc["results"][0]["detail"] = (
        "a | b\r\nc"  # a hand-edited file: render must still stay in one cell
    )
    table = md_table(render.detail(doc, "md").replace("\\|", "¦"), "test")
    assert len(table) == 2 and table[1][5] in ("a ¦ b  c", "a ¦ b c")


# --- summarize


def test_o11_b12_summarize_markdown_has_a_row_per_target_and_service() -> None:
    table = md_table(render.summarize(three_docs(), "md"), "target")
    assert table[0] == ["target", "service", "passed", "failed", "error", "harness", "excluded"]
    assert table[1:] == [
        ["elasticmq", "sqs", "2", "1", "0", "0", "0"],
        ["elasticmq", "all", "2", "1", "0", "0", "0"],
        ["floci", "sns", "2", "1", "0", "4", "0"],
        ["floci", "sqs", "5", "3", "0", "5", "0"],
        ["floci", "all", "7", "4", "0", "9", "0"],
        ["moto", "sns", "1", "1", "1", "0", "0"],
        ["moto", "sqs", "3", "0", "0", "0", "2"],
        ["moto", "all", "4", "1", "1", "0", "2"],
    ]


def test_o11_b12_summarize_json_is_the_summaries_by_target() -> None:
    text = render.summarize(three_docs(), "json")
    assert text.endswith("\n")
    by_name = {d["target"]["name"]: d["summary"] for d in three_docs()}
    assert json.loads(text) == {
        "targets": [{"name": name, "summary": by_name[name]} for name in sorted(by_name)]
    }


def test_o11_b12_summarize_rejects_an_unknown_format() -> None:
    with pytest.raises(ValueError):
        render.summarize(three_docs(), "html")


# --- gaps


def test_o11_b12_ac15_gaps_group_failed_rows_and_set_unimplemented_apart() -> None:
    assert json.loads(render.gaps(gap_doc(), "json")) == {
        "target": "floci",
        "suite_commit": PINNED_COMMIT,
        "different": [
            {
                "service": "sns",
                "operation": "",
                "rows": [
                    {
                        "row": "sns/filter-policy",
                        "detail": "AssertionError: 3 messages, expected 2",
                        "path": "tests/behavioral/sns/filter-policy.json",
                    }
                ],
            },
            {
                "service": "sqs",
                "operation": "sqs:SendMessage",
                "rows": [
                    {
                        "row": "sqs/fifo-dedup",
                        "detail": "step 4: status 200, expected 400",
                        "path": "tests/wire/sqs/fifo-dedup.json",
                    },
                    {
                        "row": "sqs/fifo-order",
                        "detail": "step 2: body differs",
                        "path": "tests/wire/sqs/fifo-order.json",
                    },
                ],
            },
        ],
        "unimplemented": [
            {
                "service": "sns",
                "operation": "sns:GetTopicAttributes",
                "rows": [
                    {
                        "row": "sns/topic-attributes",
                        "detail": "step 2: status 400, expected 200",
                        "path": "tests/wire/sns/topic-attributes.json",
                    }
                ],
            }
        ],
    }


def test_o11_b12_gaps_markdown_has_two_sections_with_key_divergence_and_path() -> None:
    text = render.gaps(gap_doc(), "md")
    assert text.startswith("# Gaps: floci\n")
    assert "### sqs · sqs:SendMessage\n" in text and "### sns · (no diverging step)\n" in text
    assert (
        "- `sqs/fifo-dedup`: step 4: status 200, expected 400 (`tests/wire/sqs/fifo-dedup.json`)\n"
        in text
    )
    different = text.index(f"## {render.SECTION_DIFFERENT}")
    unimplemented = text.index(f"## {render.SECTION_UNIMPLEMENTED}")
    assert 0 < different < unimplemented
    first, second = text[different:unimplemented], text[unimplemented:]
    for key in ("sqs/fifo-dedup", "sqs/fifo-order", "sns/filter-policy"):
        assert key in first and key not in second
    assert "sns/topic-attributes" in second and "sns/topic-attributes" not in first
    line = next(row for row in first.splitlines() if "sqs/fifo-dedup" in row)
    assert "step 4: status 200, expected 400" in line
    assert "tests/wire/sqs/fifo-dedup.json" in line
    assert "sqs:SendMessage" in first and "sns:GetTopicAttributes" in second
    for key in ("sqs/basic", "sqs/unreachable", "sqs/broken-fixture"):
        assert key not in text


def test_o11_b12_gaps_add_no_judgement_about_priority() -> None:
    lowered = (render.gaps(gap_doc(), "md") + render.gaps(gap_doc(), "json")).lower()
    for word in ("priority", "critical", "severity", "important", "urgent", "rank"):
        assert word not in lowered


def test_o11_b12_gaps_without_failures_say_so_and_keep_both_sections() -> None:
    doc = make_doc(make_target("floci"), [row("sqs/basic", "passed")])
    assert json.loads(render.gaps(doc, "json")) == {
        "target": "floci",
        "suite_commit": PINNED_COMMIT,
        "different": [],
        "unimplemented": [],
    }
    text = render.gaps(doc, "md")
    assert f"## {render.SECTION_DIFFERENT}" in text and f"## {render.SECTION_UNIMPLEMENTED}" in text


def test_o11_b12_gaps_markdown_escapes_what_the_target_sent() -> None:
    text = render.gaps(hostile_doc(), "md")
    assert "<script" not in text and "<u>" not in text
    assert "&lt;script&gt;" in text


# --- commands


def test_o11_b12_summarize_command_prints_the_table(out_dir: Path) -> None:
    code, out, _ = run_cli("summarize", str(out_dir))
    assert code == 0 and out == render.summarize(three_docs(), "md")
    code, out, _ = run_cli("summarize", str(out_dir), "--format", "json")
    assert code == 0 and json.loads(out)["targets"][0]["name"] == "elasticmq"


def test_o11_b12_matrix_command_needs_no_notice_file(
    out_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    code, out, _ = run_cli("matrix", str(out_dir), "--max-harness-share", "0.5")
    assert code == 0
    assert render.TESTS_NOTICE in out


def test_o11_b12_matrix_command_prints_markdown_with_the_notice(
    out_dir: Path, notice_file: Path
) -> None:
    code, out, _ = run_cli(
        "matrix", str(out_dir), "--notice", str(notice_file), "--max-harness-share", "0.5"
    )
    assert code == 0
    assert md_table(out, "service")[2] == ["sqs", "2 / 3", "5 / 8", "3 / 3"]
    assert NOTICE.splitlines()[0] in out
    assert list(out_dir.parent.glob("detail-*")) == [] and list(Path.cwd().glob("detail-*")) == []


def test_o11_b12_matrix_command_exits_1_when_a_target_is_over_the_harness_limit(
    out_dir: Path, notice_file: Path
) -> None:
    code, out, _ = run_cli("matrix", str(out_dir), "--notice", str(notice_file))
    assert code == 1
    assert md_table(out, "service") == EXPECTED_MATRIX


def test_o11_b12_matrix_command_writes_the_page_and_a_detail_page_per_target(
    out_dir: Path, notice_file: Path, tmp_path: Path
) -> None:
    page = tmp_path / "site" / "matrix.html"
    code, out, _ = run_cli(
        "matrix", str(out_dir), "--format", "html", "--out", str(page), "--notice", str(notice_file)
    )
    assert code == 1 and out == ""
    assert cells(page.read_text()).rows == EXPECTED_MATRIX
    assert sorted(p.name for p in page.parent.iterdir()) == [
        "detail-elasticmq.html",
        "detail-floci.html",
        "detail-moto.html",
        "matrix.html",
    ]
    assert "sqs/passed-00" in (page.parent / "detail-moto.html").read_text()


def test_o11_b12_ac12_script_in_a_detail_is_escaped_in_html_output(
    tmp_path: Path, notice_file: Path
) -> None:
    write_doc(tmp_path / "out", hostile_doc())
    page = tmp_path / "matrix.html"
    code, _, _ = run_cli(
        "matrix", str(tmp_path / "out"), "--format", "html", "--out", str(page),
        "--notice", str(notice_file),
    )  # fmt: skip
    assert code == 0
    written = {p.name: p.read_text() for p in tmp_path.glob("*.html")}
    assert sorted(written) == ["detail-floci.html", "matrix.html"]
    for text in written.values():
        assert "<script" not in text.lower() and "<b>" not in text and "<i>" not in text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in written["detail-floci.html"]
    assert "&lt;b&gt;2.6&lt;/b&gt;" in written["matrix.html"]


@pytest.mark.parametrize("notice", ["missing", "unmarked"])
def test_o11_b12_matrix_command_without_a_usable_notice_exits_2(
    out_dir: Path, tmp_path: Path, notice: str
) -> None:
    path = tmp_path / "n.md"
    if notice == "unmarked":
        path.write_text("# Neutrality\n\nNo marked block.\n")
    page = tmp_path / "matrix.md"
    code, out, err = run_cli("matrix", str(out_dir), "--notice", str(path), "--out", str(page))
    assert code == 2 and out == "" and "notice" in err
    assert not page.exists()


def test_o11_b12_matrix_command_without_results_exits_2(tmp_path: Path, notice_file: Path) -> None:
    code, _, err = run_cli("matrix", str(tmp_path / "empty"), "--notice", str(notice_file))
    assert code == 2 and "no results" in err


def test_o11_b12_gaps_command_prints_one_targets_gaps(tmp_path: Path) -> None:
    write_doc(tmp_path / "out", gap_doc())
    code, out, _ = run_cli("gaps", str(tmp_path / "out"), "--target", "floci")
    assert code == 0 and out == render.gaps(gap_doc(), "md")
    code, out, _ = run_cli("gaps", str(tmp_path / "out"), "--target", "floci", "--format", "json")
    assert code == 0 and json.loads(out)["target"] == "floci"


def test_o11_b12_gaps_command_for_a_target_without_results_exits_2(tmp_path: Path) -> None:
    write_doc(tmp_path / "out", gap_doc())
    code, out, err = run_cli("gaps", str(tmp_path / "out"), "--target", "moto")
    assert code == 2 and out == "" and "moto" in err
