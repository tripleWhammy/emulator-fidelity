"""B13: README quick start, method and neutrality docs, changelog."""

from __future__ import annotations

import re
import shlex
from pathlib import Path

import pytest

from aef import __version__, cli, render
from aef.classify import CLASSES
from aef.suite import PINNED_COMMIT

ROOT = Path(__file__).resolve().parent.parent
DOCS = ("docs/method.md", "docs/neutrality.md")
LINK = re.compile(r"\]\(([^)\s]+)\)")
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)*\.[A-Za-z]{2,}")
FENCE = re.compile(r"```(?:sh|bash|console|shell)\n(.*?)```", re.DOTALL)


def read(name: str) -> str:
    return (ROOT / name).read_text()


def quick_start_commands() -> list[str]:
    text = read("README.md")
    heading = re.search(r"^## Quick start\s*$", text, re.MULTILINE)
    assert heading, "README.md has no '## Quick start' heading"
    block = FENCE.search(text, heading.end())
    assert block, "no fenced shell block after the quick start heading"
    return [line.strip() for line in block.group(1).splitlines() if line.strip()]


def test_o11_b13_quick_start_is_five_commands_or_fewer() -> None:
    commands = quick_start_commands()
    assert 1 <= len(commands) <= 5
    assert not any(line.startswith("#") for line in commands)


def test_o11_b13_quick_start_commands_are_real_aef_commands() -> None:
    commands = [line for line in quick_start_commands() if line.startswith("uv run aef ")]
    assert len(commands) >= 3
    parser = cli.build_parser()
    seen = [parser.parse_args(shlex.split(line)[3:]).command for line in commands]
    for needed in ("suite fetch", "run", "matrix"):
        assert needed in seen, needed


def test_o11_b13_readme_says_what_the_tool_does_and_does_not_do() -> None:
    text = read("README.md")
    lowered = text.lower()
    assert "never calls aws" in lowered
    assert "docker" in lowered and "uv" in lowered
    for target in ("docs/method.md", "docs/neutrality.md", "docs/runner-contract.md"):
        assert f"]({target})" in text, target
    for target in LINK.findall(text):
        if "://" in target:
            assert target.startswith("https://"), target
        elif not target.startswith("#"):
            assert (ROOT / target.split("#")[0]).exists(), target
    assert not EMAIL.search(text)


def test_o11_b13_method_defines_the_classes_and_both_rates() -> None:
    text = read("docs/method.md")
    for name in CLASSES:
        assert f"`{name}`" in text, name
    assert "passed / (passed + failed)" in text
    assert "harness / (passed + failed + error + harness)" in text
    assert PINNED_COMMIT in text


def test_o11_b13_method_states_the_limits_and_the_fresh_modes() -> None:
    text = read("docs/method.md")
    assert str(render.DEFAULT_MAX_HARNESS_SHARE) in text or "0.30" in text
    assert "2%" in text
    for mode in ("per-test", "per-service"):
        assert f"`{mode}`" in text, mode
    assert "digest" in text.lower() and "calibrat" in text.lower()


def test_o11_b13_neutrality_holds_a_notice_the_matrix_can_use() -> None:
    notice = render.extract_notice(read("docs/neutrality.md"))
    lowered = notice.lower()
    assert "aws" in lowered
    for part in ("written by", "run by", "contribut", "report"):
        assert part in lowered, part


def test_o11_b13_neutrality_says_counts_only() -> None:
    lowered = read("docs/neutrality.md").lower()
    assert "no rank" in lowered or "no ranking" in lowered
    assert "alphabetical" in lowered


def test_o11_b13_changelog_has_the_release_entry() -> None:
    assert re.search(rf"^## \[?{re.escape(__version__)}\]?", read("CHANGELOG.md"), re.MULTILINE)


@pytest.mark.parametrize("doc", DOCS)
def test_o11_b13_doc_links_are_https_or_resolve(doc: str) -> None:
    path = ROOT / doc
    for target in LINK.findall(path.read_text()):
        if target.startswith("#"):
            continue
        if "://" in target:
            assert target.startswith("https://"), target
            continue
        assert (path.parent / target.split("#")[0]).exists(), target


@pytest.mark.parametrize("doc", DOCS)
def test_o11_b13_docs_hold_no_email_address_or_attribution(doc: str) -> None:
    text = read(doc)
    assert not EMAIL.search(text)
    assert "generated with" not in text.lower() and "co-authored-by" not in text.lower()
