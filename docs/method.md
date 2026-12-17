# How a number on the page is made

## The tests

The tests are AWS's published fidelity suite,
[aws/aws-emulator-evaluation-suite](https://github.com/aws/aws-emulator-evaluation-suite), at commit
`5861b9208a1a9c5665cd634c68f00fb562bc7088`. `aef` does not change them, and `aef run` stops before
starting any container if the checkout is at another commit.

A test is in scope when its service is one of the requested services and every operation it uses
belongs to a service the target declares. A test of a requested service that needs another service
is listed as excluded, never as a failure. The default services of `aef suite list` are `sqs`,
`sns`, `events`, `kinesis` and `dynamodbstreams`; `aef run` uses the target's declared services.

## How a target is presented

For each test, or each service, depending on the fresh mode:

1. The target's container is started from `image@digest`, with its port published on `127.0.0.1`
   only.
2. `aef` waits for the health check in `targets.yaml`, up to `start_timeout_s`.
3. A TLS front starts on a free loopback port. It terminates TLS with a certificate for `127.0.0.1`
   and `localhost`, signed by a CA made for the run, and forwards bytes unchanged. A target with
   `tls: native` serves HTTPS itself and has no front.
4. A private run directory gets a key file and the CA certificate. The key is not an AWS key.
5. The runner is given the loopback HTTPS endpoint, the key file and the CA.
6. The front is stopped and the container removed.

If the first 3 starts give no usable target, the remaining tests are recorded with the same harness
reason without starting more containers.

## Fresh modes

- `per-test` (the default): a new container for every test.
- `per-service`: one container for all the tests of a service, so state can carry from one test to
  the next.

The page states which mode each target was run in.

## Classes

Every test gets one class and a reason.

| Class | Meaning | Reasons |
|---|---|---|
| `passed` | The runner's verdict is passed | none |
| `failed` | The runner scores the test against the target and it did not pass | `step_diverged`, `unimplemented`, `assertion_failed` |
| `error` | The test did not reach a verdict about the target | `runner_error`, `runner_timeout`, `teardown_failed` |
| `harness` | The harness could not run the test properly | `target_not_healthy`, `target_not_started`, `target_not_up`, `connection_failed`, `tls_failed`, `credentials_rejected`, `no_answer`, `invalid_input`, `report_unreadable`, `report_mismatch`, `runner_crashed` |
| `excluded` | Out of scope, or the runner excluded it | `out_of_scope_service`, `runner_excluded` |

The class follows the outcome the runner itself records, so counts can be compared with AWS's
published scores. `failed`, `timeout`, `published_url` and `target_error` outcomes are `failed`;
`not_implemented` is `failed` with reason `unimplemented`; `tool_missing` is `excluded`;
`runner_fault` and `unloadable` are `error`. A request that got no HTTP answer is `harness`
(`no_answer`). Each test has a 120 s budget by default (`--timeout`).

## Rates

- Pass rate: `passed / (passed + failed)`.
- Harness share: `harness / (passed + failed + error + harness)`.

Both are 0 when the denominator is 0, and are rounded to 4 places. `error`, `harness` and `excluded`
tests are not in the pass rate.

A cell of the matrix is the count `passed / (passed + failed)` for one service and target, written
as two numbers; `-` means the run did not include that service for that target.

A target whose harness share is over the limit (`--max-harness-share`, default `0.30`) is shown as
"not scored", with no counts, and `aef matrix` exits 1. All results on one page must come from the
same suite commit.

## Results digest

Each `results.json` carries `results_digest`, the SHA-256 of its canonical JSON without `run_at`,
each test's `duration_ms` and the digest itself. Two runs with the same outcomes have the same
digest.

## Calibration

`aef calibrate` compares the AWS Emulator run (`--target`, default `aws-emulator`) with AWS's
published scores for the same suite commit and emulator version. Per service, over the tests both
contain, it counts the tests where one side passed and the other did not, so opposite differences do
not cancel. It exits 1 when that count is more than the tolerance (`--tolerance`, default 2%) of the
tests compared. If calibration fails, treat the harness as wrong and show no result.

## Limits

- A wire test fails if any one of its steps differs, error codes and messages included.
- AWS runs each test against a fresh emulator. In `per-service` mode state carries over, and a test
  can fail because of what an earlier one left behind.
- Every target but one is reached through the TLS front. A target that returns `http://` URLs of
  its own can fail a test for that.
- AWS Emulator is run with authentication off, behind a bridge inside its container
  ([Dockerfile](../examples/aws-emulator/Dockerfile)).
- A target that closes a connection without answering is counted as `harness`, not `failed`.
- The published scores name no suite commit, so calibration assumes it matches.
- The Markdown pages escape HTML and table syntax only, so links in a target's text stay live.
  Publish the HTML pages (`--format html`).
- The counts say how a target did on these tests at these versions, and nothing about the rest of
  its behaviour.
