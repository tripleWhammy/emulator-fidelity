"""B13: the example workflow for a manual run."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / "examples" / "workflows" / "aef-run.yml"
OUTWARD = (
    "git push",
    "gh pr",
    "gh issue",
    "gh release",
    "gh api",
    "docker push",
    "twine",
    "npm publish",
    "deploy-pages",
    "upload-pages-artifact",
    "create-pull-request",
    "github-script",
    "curl ",
    "wget ",
)


def load() -> tuple[str, dict[Any, Any]]:
    text = WORKFLOW.read_text()
    return text, yaml.safe_load(text)


def steps(workflow: dict[Any, Any]) -> list[dict[str, Any]]:
    return [step for job in workflow["jobs"].values() for step in job["steps"]]


def test_o11_b13_ac18_example_workflow_is_manual_read_only_pinned_and_quiet() -> None:
    text, workflow = load()
    trigger = workflow.get("on", workflow.get(True))
    assert trigger is not None
    names = [trigger] if isinstance(trigger, str) else list(trigger)
    assert names == ["workflow_dispatch"]
    assert workflow["permissions"] == {"contents": "read"}
    uses = [step["uses"] for step in steps(workflow) if "uses" in step]
    assert uses, "the workflow uses no action"
    for ref in uses:
        assert re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", ref), ref
    lowered = text.lower()
    for phrase in OUTWARD:
        assert phrase not in lowered, phrase


def test_o11_b13_example_workflow_grants_no_job_more_than_read() -> None:
    text, workflow = load()
    for name, job in workflow["jobs"].items():
        assert job.get("permissions", {"contents": "read"}) == {"contents": "read"}, name
    assert "secrets." not in text and "pull_request_target" not in text
    assert "write" not in text.lower()


def test_o11_b13_example_workflow_runs_the_tool_and_keeps_results_as_an_artifact() -> None:
    _, workflow = load()
    commands = " ".join(str(step.get("run", "")) for step in steps(workflow))
    assert "uv sync --frozen" in commands
    assert "aef suite fetch" in commands and "aef run" in commands
    uses = [step["uses"].split("@")[0] for step in steps(workflow) if "uses" in step]
    assert "actions/checkout" in uses and "actions/upload-artifact" in uses


def test_o11_b13_example_workflow_is_not_active_in_this_repository() -> None:
    assert WORKFLOW.is_file()
    active = ROOT / ".github" / "workflows"
    names = [p.name for p in active.iterdir()] if active.is_dir() else []
    assert "aef-run.yml" not in names
