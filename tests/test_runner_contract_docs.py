"""B02: docs/runner-contract.md and docs/prior-art.md."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from aef import runner
from aef.home import AWS_KEY_PREFIXES
from aef.suite import PINNED_COMMIT

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = Path(__file__).parent / "fixtures"
DOCS = ("docs/runner-contract.md", "docs/prior-art.md")
LINK = re.compile(r"\]\(([^)\s]+)\)")
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)*\.[A-Za-z]{2,}")


def contract() -> str:
    return (ROOT / "docs" / "runner-contract.md").read_text()


def prior_art() -> str:
    return (ROOT / "docs" / "prior-art.md").read_text()


def lines_with(text: str, needle: str) -> list[str]:
    return [line for line in text.splitlines() if needle in line]


def test_o11_b02_contract_names_the_pinned_commit() -> None:
    assert PINNED_COMMIT in contract()


@pytest.mark.parametrize(
    "option",
    [
        runner.OPT_ENDPOINT,
        runner.OPT_REPORT,
        runner.OPT_HOME,
        runner.OPT_KEY_FILE,
        runner.OPT_CA_BUNDLE,
        runner.OPT_REGION,
        runner.OPT_TIMEOUT,
        runner.FORBIDDEN_OPTION,
    ],
)
def test_o11_b02_contract_lists_every_runner_option(option: str) -> None:
    assert f"`{option}`" in contract()
    assert f"`{runner.RUNNER_NAME}`" in contract()


def test_o11_b02_contract_says_the_forbidden_option_is_never_passed() -> None:
    rows = lines_with(contract(), f"`{runner.FORBIDDEN_OPTION}`")
    assert rows and any("never" in line.lower() for line in rows)


@pytest.mark.parametrize(
    ("code", "word"),
    [
        (runner.EXIT_PASSED, "passed"),
        (runner.EXIT_FAILED, "failed"),
        (runner.EXIT_ERROR, "error"),
        (runner.EXIT_INVALID, "invalid"),
        (runner.EXIT_TEARDOWN, "teardown"),
    ],
)
def test_o11_b02_contract_has_a_table_row_per_exit_code(code: int, word: str) -> None:
    rows = [line for line in lines_with(contract(), f"`{code}`") if line.lstrip().startswith("|")]
    assert any(word in line.lower() for line in rows), (code, word)


def test_o11_b02_contract_documents_every_manifest_field_in_the_slice() -> None:
    text = contract()
    fields: set[str] = set()
    for line in (FIXTURES / "suite" / "manifest.jsonl").read_text().splitlines():
        fields |= set(json.loads(line))
    assert fields == {"key", "kind", "service", "operations", "labels", "path"}
    for name in sorted(fields):
        assert f"`{name}`" in text, name
    for kind in ("behavioral", "wire"):
        assert f"`{kind}`" in text


def test_o11_b02_contract_documents_every_report_field_in_the_canned_reports() -> None:
    text = contract()
    names: set[str] = set()
    for path in sorted((FIXTURES / "reports").glob("*.json")):
        report = json.loads(path.read_text())
        entry = report.get("fixture") or report["check"]
        names |= {"schema", "kind", "verdict", "detail", entry["verdict"], entry["kind"]}
        for step in entry.get("steps", []):
            names |= set(step) - {"phase"}
    for name in sorted(names):
        assert f"`{name}`" in text, name


def test_o11_b02_contract_describes_the_key_file_and_refused_prefixes() -> None:
    text = contract()
    assert "aws_access_key_id=" in text and "aws_secret_access_key=" in text
    for prefix in AWS_KEY_PREFIXES:
        assert f"`{prefix}`" in text, prefix


def test_o11_b02_contract_states_the_file_trust_rules() -> None:
    text = contract().lower()
    for phrase in ("owned by the current user", "group or other", "symbolic link", "loopback"):
        assert phrase in text, phrase


def test_o11_b02_prior_art_lists_the_known_projects_with_sources() -> None:
    text = prior_art()
    rows = [line for line in text.splitlines() if line.lstrip().startswith("|")]
    assert len(rows) >= 5
    for name in ("aws-emulator-evaluation-suite", "Parity Suite", "LocalStack"):
        assert any(name in line for line in rows), name
    assert "https://github.com/aws/aws-emulator-evaluation-suite" in text


@pytest.mark.parametrize("doc", DOCS)
def test_o11_b02_doc_links_are_https_or_resolve(doc: str) -> None:
    path = ROOT / doc
    targets = LINK.findall(path.read_text())
    for target in targets:
        if target.startswith("#"):
            continue
        if "://" in target:
            assert target.startswith("https://"), target
            continue
        assert (path.parent / target.split("#")[0]).exists(), target


@pytest.mark.parametrize("doc", DOCS)
def test_o11_b02_docs_hold_no_email_address_or_attribution(doc: str) -> None:
    text = (ROOT / doc).read_text()
    assert not EMAIL.search(text)
    assert "generated with" not in text.lower() and "co-authored-by" not in text.lower()
