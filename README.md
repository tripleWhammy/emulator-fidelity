# emulator-fidelity

`aef` runs AWS's own published fidelity tests, unchanged, against third-party AWS emulators such as
Floci, MiniStack, moto and ElasticMQ, and reports pass counts per service. It is for teams and tool
authors choosing an emulator for SQS, SNS, EventBridge, Kinesis or DynamoDB Streams, and for
emulator maintainers looking for gaps.

This is an independent project, not affiliated with or endorsed by AWS.

**Status: alpha.** Every command works and is tested, but no calibrated run has finished yet, so
no counts are published ([results](docs/results.md)).

## What is emulator-fidelity?

It is a harness: it starts each emulator at a pinned image digest, runs AWS's evaluation suite
against it without changing a test, classifies each result, and writes `results.json` per emulator
and a comparison matrix. It also lists one emulator's failing tests. It writes no fidelity tests of
its own and never calls AWS.

The tests come from
[aws/aws-emulator-evaluation-suite](https://github.com/aws/aws-emulator-evaluation-suite) (CC0-1.0).
They are fetched at a pinned commit and not copied into this repository. The emulators come from
`targets.yaml`; this is what `uv run aef targets` prints for the one included here (versions,
sources and how each was chosen: [targets](docs/targets.md)):

```console
$ uv run aef targets
| name | image | digest | services |
|---|---|---|---|
| aws-emulator | 127.0.0.1:5055/aef-aws-emulator | TODO (operator) | sqs, sns, events, kinesis, dynamodbstreams |
| elasticmq | softwaremill/elasticmq-native | sha256:e4580ab9ad1bd5cd37b4ba04911bc5ccc8cd2d9ab4de56ece65acee71c24e05c | sqs |
| floci | floci/floci | sha256:8e4febf54c41f18b68d7970e81143fea68ed5f50c54688fae0f23a122587a7b5 | sqs, sns, events, kinesis, dynamodbstreams |
| ministack | ministackorg/ministack | sha256:29ec27bc2b9d0f0ea42e39b074a98305659ba17d2af3891f0415f0768ceee861 | sqs, sns, events, kinesis, dynamodbstreams |
| moto | motoserver/moto | sha256:9d6a02f85c40484818cece7a5f54cb27ca4a5eabcfe395c8da1462dcd4997219 | sqs, sns, events, kinesis, dynamodbstreams |
```

## Install

You need Python 3.11 or later, `uv`, `git` (to fetch the suite) and Docker (to run emulators).
There is no package release yet, so install from a checkout:

```sh
git clone https://github.com/tripleWhammy/emulator-fidelity.git
cd emulator-fidelity
uv sync --frozen
```

`aef` reads `targets.yaml` from the directory you run it in. One is included: see
[Targets file](#targets-file).

## Quick start

Run from a checkout of this repository:

```sh
uv sync --frozen
uv run aef suite fetch
uv sync --project ~/.cache/aef/suite --locked --extra checks --no-install-package xgboost-cpu
uv run aef run --target floci --fresh per-service
uv run aef matrix results --format html --out results/matrix.html
```

The third command prepares AWS's runner once; `aef run` does not sync it. `xgboost-cpu` is left out
because it does not build on every machine and no test in the default scope needs it.

`aef run` writes `results/floci/results.json` and the runner's raw reports. `aef matrix` writes the
comparison page and, beside it, a `detail-<target>` page per target.

## How does it compare with other emulator scores?

`aef` runs one set of tests, AWS's, against every emulator, while each alternative below measures
with its own tests, or covers one emulator or one service; which is better depends on your
question. To see the comparison `aef` makes, run the quick start against two targets and then:

```sh
uv run aef summarize results
```

| Alternative | What it gives you | The better choice when |
|---|---|---|
| AWS's published scores in [aws-emulator-evaluation-suite](https://github.com/aws/aws-emulator-evaluation-suite) | Scores for AWS's own emulator, run by AWS | You only consider AWS's emulator: those numbers come straight from AWS |
| [Parity Suite](https://paritysuite.org/) | A neutral scoreboard for DynamoDB | You need DynamoDB itself; `aef` covers DynamoDB Streams only |
| Each emulator's own compatibility number (Floci, MiniStack, moto and others) | What its maintainers measure, with their own tests | You need a service this suite does not cover, or the maintainers' own view of what works |
| `aef` | Pass counts per service from AWS's tests, for every emulator in `targets.yaml` | You want one yardstick across emulators for SQS, SNS, EventBridge, Kinesis and DynamoDB Streams |

The suite was written by AWS alongside AWS's own emulator, so it may favour that emulator. `aef`
shows counts only, with no ranking, checks itself against AWS's published scores
(`aef calibrate`), and shows per-test detail so anyone can check a row. More in
[prior art](docs/prior-art.md) and [neutrality](docs/neutrality.md).

## Targets file

`targets.yaml` pins each emulator by image digest, with its port, health path and services.
Required keys: `name`, `image`, `digest` (a tag alone is refused), `port`, `health`, `services`,
`tls` and `licence`. Optional: `version`, `start_timeout_s` (default 60), and `access_key` with
`secret_key`. A target that serves HTTPS with a fixed CA sets `tls: native` and gives `ca_file`.
The one value allowed in place of a digest is `TODO (operator)`, for an image you build yourself
and have not pinned yet: `aef targets` lists such a target, and `aef run` refuses it.

### AWS Emulator

AWS publishes no image, so build one and give it a digest through a registry on your machine:

```sh
docker run -d -p 127.0.0.1:5055:5000 --name aef-registry registry:2
docker build -t 127.0.0.1:5055/aef-aws-emulator examples/aws-emulator
docker push 127.0.0.1:5055/aef-aws-emulator
```

Put the digest that `docker push` prints, and the version the emulator reports, in `targets.yaml`
in place of `TODO (operator)`. Until then `aef run` and `aef calibrate` refuse the target. The
full steps, including how to read the version: [calibration](docs/calibration.md).

## Commands

| Command | What it does |
|---|---|
| `aef suite fetch` | Fetches the suite at the pinned commit and verifies the commit id |
| `aef suite list` | Lists the tests in scope and excluded |
| `aef targets` | Shows the targets file |
| `aef run --target NAME` | Runs the selected tests against one target |
| `aef summarize DIR` | Prints counts per target and service |
| `aef matrix DIR` | Builds the comparison page |
| `aef gaps DIR --target NAME` | Lists a target's failed tests, grouped by service and operation |
| `aef calibrate DIR --published FILE` | Compares the AWS Emulator run with published scores |

`uv run aef COMMAND --help` shows the options. Exit codes: `0` completed, whatever the verdicts;
`1` a calibration or harness-share limit was exceeded; `2` tool error or usage error.

## More

- [How a number on the page is made](docs/method.md)
- [Targets: versions, sources and how each was chosen](docs/targets.md)
- [Building and pinning the calibration target](docs/calibration.md)
- [Neutrality and the page notice](docs/neutrality.md)
- [What `aef` assumes about the runner](docs/runner-contract.md)
- [Prior art](docs/prior-art.md)
- [Example workflow for a manual run](examples/workflows/aef-run.yml)
- [Contributing](CONTRIBUTING.md), [code of conduct](CODE_OF_CONDUCT.md),
  [AI policy](AI_POLICY.md), [security](SECURITY.md), [licence](LICENSE) (Apache-2.0)
- [How to cite it](CITATION.cff)
