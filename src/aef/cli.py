"""The `aef` command: parser, dispatch, exit codes."""

from __future__ import annotations

import argparse
import math
import re
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

from aef import __version__
from aef.errors import AefError
from aef.runtime import ContainerRuntime, Probe
from aef.suite import Git
from aef.system import Clock, Process
from aef.tlsfront import FrontFactory

DEFAULT_TARGETS_FILE = Path("targets.yaml")
DEFAULT_SUITE_DIR = Path.home() / ".cache" / "aef" / "suite"
DEFAULT_OUT = Path("results")
DEFAULT_NOTICE: Path | None = None


@dataclass
class Deps:
    """What a command may touch. None means: the handler builds the real one."""

    stdout: TextIO
    stderr: TextIO
    git: Git | None = None
    runtime: ContainerRuntime | None = None
    process: Process | None = None
    clock: Clock | None = None
    front: FrontFactory | None = None
    probe: Probe | None = None
    home_base: Path | None = None


Handler = Callable[[argparse.Namespace, Deps], int]


def cmd_suite_fetch(args: argparse.Namespace, deps: Deps) -> int:
    from aef.suite import SubprocessGit, fetch
    from aef.system import SubprocessProcess

    git = deps.git
    if git is None:
        git = SubprocessGit(deps.process or SubprocessProcess())
    fetch(args.suite_dir, git, args.commit)
    deps.stdout.write(f"suite at {args.commit} in {args.suite_dir}\n")
    return 0


def cmd_suite_list(args: argparse.Namespace, deps: Deps) -> int:
    from aef.suite import load_manifest, render_list, select

    selection = select(load_manifest(args.suite_dir), args.services, args.services)
    deps.stdout.write(render_list(selection))
    return 0


def cmd_targets(args: argparse.Namespace, deps: Deps) -> int:
    from aef.targets import load_targets, render_targets

    deps.stdout.write(render_targets(load_targets(args.targets_file), args.format))
    return 0


def cmd_run(args: argparse.Namespace, deps: Deps) -> int:
    from aef import runtime, suite, targets, tlsfront
    from aef.results import RESULTS_NAME
    from aef.run import RunPlan, run_target
    from aef.system import SubprocessProcess, SystemClock

    target = targets.get_target(targets.load_targets(args.targets_file), args.target)
    targets.require_digest(target)
    process = deps.process or SubprocessProcess()
    suite.verify_checkout(args.suite_dir, deps.git or suite.SubprocessGit(process))
    services: tuple[str, ...] = tuple(args.services or target.services)
    for service in services:
        if service not in target.services:
            raise AefError(f"target {target.name} does not declare the service {service!r}")
    selection = suite.select(suite.load_manifest(args.suite_dir), services, target.services)
    if args.tests is not None:
        matched = set(suite.filter_tests((*selection.selected, *selection.excluded), args.tests))
        selection = suite.Selection(
            selected=tuple(t for t in selection.selected if t in matched),
            excluded=tuple(t for t in selection.excluded if t in matched),
        )
    plan = RunPlan(
        target, selection, services, args.suite_dir, args.out, args.fresh, args.jobs, args.timeout
    )
    doc = run_target(
        plan,
        runtime=deps.runtime or runtime.DockerRuntime(process),
        process=process,
        clock=deps.clock or SystemClock(),
        front=deps.front or tlsfront.start_front,
        probe=deps.probe or runtime.http_probe,
        home_base=deps.home_base,
    )
    counts = doc["summary"]
    path = args.out / target.name / RESULTS_NAME
    deps.stdout.write(
        f"{target.name}: passed {counts['passed']}, failed {counts['failed']}, "
        f"error {counts['error']}, harness {counts['harness']}, "
        f"excluded {counts['excluded']} -> {path}\n"
    )
    return 0


def cmd_summarize(args: argparse.Namespace, deps: Deps) -> int:
    from aef.render import summarize
    from aef.results import load_all

    deps.stdout.write(summarize(load_all(args.dir), args.format))
    return 0


def cmd_matrix(args: argparse.Namespace, deps: Deps) -> int:
    from aef.render import TESTS_NOTICE, detail, matrix, over_limit, read_notice, write_pages
    from aef.results import load_all

    docs = load_all(args.dir)
    page = matrix(
        docs,
        args.format,
        notice=TESTS_NOTICE if args.notice is None else read_notice(args.notice),
        max_harness_share=args.max_harness_share,
    )
    if args.out is None:
        deps.stdout.write(page)
    else:
        pages = {args.out: page}
        for doc in docs:
            name = f"detail-{doc['target']['name']}.{args.format}"
            pages[args.out.parent / name] = detail(doc, args.format)
        write_pages(pages)
    return 1 if over_limit(docs, args.max_harness_share) else 0


def cmd_gaps(args: argparse.Namespace, deps: Deps) -> int:
    from aef.render import gaps
    from aef.results import RESULTS_NAME, load_results

    doc = load_results(args.dir / args.target / RESULTS_NAME)
    deps.stdout.write(gaps(doc, args.format))
    return 0


def cmd_calibrate(args: argparse.Namespace, deps: Deps) -> int:
    from aef.calibrate import calibrate, load_published, render_calibration
    from aef.results import RESULTS_NAME, load_results
    from aef.targets import get_target, load_targets, require_digest

    path = args.dir / args.target / RESULTS_NAME
    if not path.exists() and args.targets_file.exists():
        # No run to compare yet: say so plainly when the reason is the unset digest.
        listed = load_targets(args.targets_file)
        if any(target.name == args.target for target in listed):
            require_digest(get_target(listed, args.target))
    doc = load_results(path)
    cal = calibrate(doc, load_published(args.published), tolerance=args.tolerance)
    deps.stdout.write(render_calibration(cal))
    return 1 if cal.exceeded else 0


COMMANDS: dict[str, Handler] = {
    "suite fetch": cmd_suite_fetch,
    "suite list": cmd_suite_list,
    "targets": cmd_targets,
    "run": cmd_run,
    "summarize": cmd_summarize,
    "matrix": cmd_matrix,
    "gaps": cmd_gaps,
    "calibrate": cmd_calibrate,
}


_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
_COMMIT_RE = re.compile(r"[0-9a-f]{40}")


def _name(text: str) -> str:
    if _NAME_RE.fullmatch(text) is None:
        raise argparse.ArgumentTypeError(f"invalid name {text!r}: want ^[a-z0-9][a-z0-9-]{{0,31}}$")
    return text


def _services(text: str) -> tuple[str, ...]:
    names = text.split(",")
    for name in names:
        _name(name)
    if len(set(names)) != len(names):
        raise argparse.ArgumentTypeError(f"repeated service in {text!r}")
    return tuple(names)


def _commit(text: str) -> str:
    if _COMMIT_RE.fullmatch(text) is None:
        raise argparse.ArgumentTypeError("want a full 40-character lower-case hex commit id")
    return text


def _int_in(low: int, high: int | None) -> Callable[[str], int]:
    def convert(text: str) -> int:
        try:
            value = int(text)
        except ValueError:
            raise argparse.ArgumentTypeError(f"invalid integer {text!r}") from None
        if value < low or (high is not None and value > high):
            bound = f"at least {low}" if high is None else f"from {low} to {high}"
            raise argparse.ArgumentTypeError(f"must be {bound}")
        return value

    return convert


def _unit_float(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid number {text!r}") from None
    if not math.isfinite(value) or not 0.0 <= value <= 1.0:
        raise argparse.ArgumentTypeError("must be a number from 0 to 1")
    return value


def build_parser() -> argparse.ArgumentParser:
    # Imported here so the defaults are read when the parser is built.
    from aef import calibrate, render, run, runner, suite

    parser = argparse.ArgumentParser(
        prog="aef", description="Run AWS's published fidelity suite against AWS emulators."
    )
    parser.add_argument("--version", action="version", version=f"aef {__version__}")
    top = parser.add_subparsers(dest="top_command", metavar="COMMAND", required=True)

    def add(name: str, help_text: str, key: str | None = None) -> argparse.ArgumentParser:
        sub = top.add_parser(name, help=help_text, description=help_text)
        sub.set_defaults(command=key or name)
        return sub

    def add_format(sub: argparse.ArgumentParser, choices: tuple[str, ...]) -> None:
        sub.add_argument("--format", choices=choices, default="md")

    suite_parser = top.add_parser("suite", help="fetch or list the pinned suite")
    suite_top = suite_parser.add_subparsers(
        dest="suite_command", metavar="SUBCOMMAND", required=True
    )
    fetch = suite_top.add_parser("fetch", help="fetch the suite at a pinned commit")
    fetch.set_defaults(command="suite fetch")
    fetch.add_argument("--commit", type=_commit, default=suite.PINNED_COMMIT)
    fetch.add_argument("--suite-dir", type=Path, default=DEFAULT_SUITE_DIR)
    listing = suite_top.add_parser("list", help="list the tests in scope and excluded")
    listing.set_defaults(command="suite list")
    listing.add_argument("--services", type=_services, default=suite.DEFAULT_SERVICES)
    listing.add_argument("--suite-dir", type=Path, default=DEFAULT_SUITE_DIR)

    targets = add("targets", "show the targets file")
    add_format(targets, ("md", "json"))
    targets.add_argument("--targets-file", type=Path, default=DEFAULT_TARGETS_FILE)

    run_parser = add("run", "run the suite against one target")
    run_parser.add_argument("--target", type=_name, required=True)
    run_parser.add_argument("--services", type=_services, default=None)
    run_parser.add_argument("--tests", default=None)
    run_parser.add_argument("--fresh", choices=("per-test", "per-service"), default="per-test")
    run_parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    run_parser.add_argument("--jobs", type=_int_in(1, run.MAX_JOBS), default=1)
    run_parser.add_argument("--timeout", type=_int_in(1, None), default=runner.DEFAULT_TIMEOUT_S)
    run_parser.add_argument("--targets-file", type=Path, default=DEFAULT_TARGETS_FILE)
    run_parser.add_argument("--suite-dir", type=Path, default=DEFAULT_SUITE_DIR)

    summarize = add("summarize", "summarize one results directory")
    summarize.add_argument("dir", metavar="DIR", type=Path)
    add_format(summarize, ("md", "json"))

    matrix = add("matrix", "build the matrix of targets and services")
    matrix.add_argument("dir", metavar="DIR", type=Path)
    add_format(matrix, ("md", "html"))
    matrix.add_argument("--out", type=Path, default=None)
    matrix.add_argument(
        "--max-harness-share", type=_unit_float, default=render.DEFAULT_MAX_HARNESS_SHARE
    )
    matrix.add_argument("--notice", type=Path, default=DEFAULT_NOTICE)

    gaps = add("gaps", "list the gaps of one target")
    gaps.add_argument("dir", metavar="DIR", type=Path)
    gaps.add_argument("--target", type=_name, required=True)
    add_format(gaps, ("md", "json"))

    calibrate_parser = add("calibrate", "compare our scores with published ones")
    calibrate_parser.add_argument("dir", metavar="DIR", type=Path)
    calibrate_parser.add_argument("--published", type=Path, required=True)
    calibrate_parser.add_argument(
        "--tolerance", type=_unit_float, default=calibrate.DEFAULT_TOLERANCE
    )
    calibrate_parser.add_argument("--target", type=_name, default=calibrate.DEFAULT_TARGET)
    calibrate_parser.add_argument("--targets-file", type=Path, default=DEFAULT_TARGETS_FILE)
    return parser


def main(argv: Sequence[str] | None = None, deps: Deps | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    if deps is None:
        deps = Deps(stdout=sys.stdout, stderr=sys.stderr)
    try:
        args = build_parser().parse_args(list(argv))
    except SystemExit as stop:
        code = stop.code
        return code if isinstance(code, int) else (0 if code is None else 2)
    try:
        return COMMANDS[args.command](args, deps)
    except AefError as error:
        deps.stderr.write(f"aef: error: {error}\n")
        return 2
    except Exception as error:  # noqa: BLE001
        text = " ".join(f"{type(error).__name__}: {error}".split("\n"))
        deps.stderr.write(f"aef: internal error: {text}\n")
        return 2
