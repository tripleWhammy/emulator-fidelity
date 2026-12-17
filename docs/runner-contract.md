# Runner contract

What `aef` relies on in `fidelity-tests-runner`, AWS's runner for its published fidelity tests, at
the pinned commit `5861b9208a1a9c5665cd634c68f00fb562bc7088`. Read from its source and confirmed by
running it. Nothing here is fetched at run time.

## Command

`aef` runs `uv run --no-sync --project <suite> fidelity-tests-runner run <test>` as an argument list,
never through a shell. The suite's environment must be synced beforehand (see the README).

## Options the harness passes

| Option | Meaning |
|---|---|
| `--endpoint` | URL of the target, a loopback HTTPS address (the TLS front) |
| `--report` | File the runner writes its report to |
| `--emulator-home` | Directory the runner reads the key file and CA bundle from |
| `--credentials-file` | Path of the key file |
| `--ca-bundle` | Path of the CA bundle that signs the front's certificate |
| `--region` | AWS region name sent with requests |
| `--timeout` | Per-test time limit |
| `--no-verify-ssl` | Never passed. The runner documents it for loopback endpoints only; `aef` gives the runner a CA bundle instead |

## Exit codes

| Code | Meaning |
|---|---|
| `0` | passed |
| `11` | failed: a step diverged from the recording |
| `12` | error: the test could not run to a verdict |
| `2` | invalid input |
| `13` | failed teardown under strict cleanup |

## Manifest

`manifest.jsonl` holds one JSON object per test with these fields:

- `key` (behavioral) or `fixture_id` (wire): the test's identifier, `aef`'s row name
- `kind`: `behavioral` (a boto3 workflow) or `wire` (a recorded exchange replayed step by step)
- `service`: the AWS service the test covers
- `operations`: the operations it uses, written `service:Operation`
- `labels`: free-form labels, such as required tools
- `path`: where the test file lives in the suite checkout

## Report layout

`schema` is `fidelity-tests-runner/report/v1`. `kind` is `wire` or `behavioral`, and the result is
under `fixture` or `check` respectively:

- `verdict`: `passed`, `failed` or `error`
- `kind`: `passed`, `failed`, `published_url`, `timeout`, `target_error`, `not_implemented`,
  `not_up`, `runner_fault`, `tool_missing` or `unloadable`
- `detail`: text or null; a traceback for a behavioral test
- `steps` (wire): `index`, `service`, `operation`, `status`, `passed`, and `transport_error` when no
  answer arrived
- `site` (behavioral, failed): `exception`, `error_operation`, `source`

## Published scores

Each AWS Emulator release carries `scores.json.gz`: `schemaVersion`, the emulator's `commit`, and
`units` with `unitId`, `kind`, `services` and `outcome` (`pass`, `fail`, `skipped`). It names no
suite commit, so `aef calibrate` cannot check that for you.

## Key file

A text file with two lines:

```
aws_access_key_id=<fake key>
aws_secret_access_key=<fake secret>
```

The runner refuses a key that starts with an AWS-issued prefix, and a session token. `aef` refuses
the same prefixes before it writes the file: `ABIA`, `ACCA`, `AGPA`, `AIDA`, `AIPA`, `AKIA`, `ANPA`,
`ANVA`, `APKA`, `AROA`, `ASCA` and `ASIA`. The key `aef` writes is made up for each run.

## Trust rules

- Published files must be owned by the current user and not writable by group or other.
- No symbolic link may appear on the path of a published file.
- TLS is trusted for a loopback endpoint only, and the hostname is checked.

`aef` meets these by making a private per-run directory (mode `0700`, files `0600`) and by putting a
loopback TLS front, with a test CA made for the run, in front of each target.
