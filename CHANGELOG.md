# Changelog

All notable changes to this project are recorded here.

## Unreleased

- `aef matrix` no longer reads `docs/neutrality.md`. Without `--notice FILE`, the page says only who
  wrote the tests.
- Removed `docs/neutrality.md`, `docs/prior-art.md` and `docs/results.md`.

## 0.1.0

First version, run against `fidelity-tests-runner` 1.0.2. The `aef` commands:

- `suite fetch` and `suite list`: fetch the evaluation suite at a pinned commit and list its tests.
- `targets`: show the targets file.
- `run`: run the selected tests against one target and write `results.json`.
- `summarize`: counts per target and service.
- `matrix`: the comparison page and per-test detail pages, as Markdown or HTML.
- `gaps`: a target's failed tests, grouped by service and operation.
- `calibrate`: compare a run with published scores.

Exit codes are 0, 1 and 2. Also: documentation of the method, neutrality and the runner contract, an
example workflow for a manual run, and continuous integration on pull requests.

Targets and calibration:

- `targets.yaml`: versions for ElasticMQ (1.7.1) and moto (5.2.7); every pin checked against Docker
  Hub. The AWS Emulator digest is `TODO (operator)` until it is built on the machine that runs it.
- A targets file may give `digest: TODO (operator)`. `aef targets` lists the target; `aef run`
  refuses it, and so does `aef calibrate` (new `--targets-file` option) when there is no run yet.
- Docs: [targets](docs/targets.md) (how each target was chosen, versions and sources) and
  [calibration](docs/calibration.md) (building and pinning the AWS Emulator image).
