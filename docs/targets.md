# Targets

What is in [`targets.yaml`](../targets.yaml), why each target is there, and the public page each
value was read from. Versions and digests were pinned on 2026-12-07 and checked again against Docker
Hub on 2026-12-10. The page states facts about each target, not a view of it; see
[neutrality](neutrality.md).

## How the targets were chosen

- **Comparison targets.** Floci, MiniStack and moto are free, open-source AWS emulators. Each
  serves SQS, SNS, EventBridge, Kinesis and DynamoDB Streams at one HTTP endpoint from an official
  public Docker image, and each publishes a compatibility number measured by its own tests (see
  [prior art](prior-art.md)). They are the emulators the project set out to compare.
- **ElasticMQ** implements SQS only. It was in the first targets file and is scored for SQS alone.
- **Calibration target.** AWS Emulator is not a comparison target. It is run so that
  `aef calibrate` can check the harness against AWS's published scores
  ([method](method.md#calibration)). AWS publishes no image for it; see
  [calibration](calibration.md).
- **Not included.** LocalStack: its open repository was archived on 23 March 2026. fakecloud and
  kumo: not checked yet, so not listed. Adding a target needs its official image at a digest and a
  public page for every value below.

Every target is pinned to the image digest of a released version, not a nightly build, and the tag
that carried that digest is named below. The version is the project's release number for that tag.
Where a project ships more than one image variant, the plain one is used.

## The targets

| name | image | version | digest | licence | port | health | services |
|---|---|---|---|---|---|---|---|
| aws-emulator | `127.0.0.1:5055/aef-aws-emulator` | set when built | TODO (operator) | CC0-1.0 | 9298 | `/__admin/health` | sqs, sns, events, kinesis, dynamodbstreams |
| elasticmq | `softwaremill/elasticmq-native` | 1.7.1 | `sha256:e4580ab9ad1bd5cd37b4ba04911bc5ccc8cd2d9ab4de56ece65acee71c24e05c` | Apache-2.0 | 9324 | `/health` | sqs |
| floci | `floci/floci` | 2.6.0 | `sha256:8e4febf54c41f18b68d7970e81143fea68ed5f50c54688fae0f23a122587a7b5` | MIT | 4566 | `/_floci/health` | sqs, sns, events, kinesis, dynamodbstreams |
| ministack | `ministackorg/ministack` | 1.5.47 | `sha256:29ec27bc2b9d0f0ea42e39b074a98305659ba17d2af3891f0415f0768ceee861` | MIT | 4566 | `/_ministack/health` | sqs, sns, events, kinesis, dynamodbstreams |
| moto | `motoserver/moto` | 5.2.7 | `sha256:9d6a02f85c40484818cece7a5f54cb27ca4a5eabcfe395c8da1462dcd4997219` | Apache-2.0 | 5000 | `/moto-api/` | sqs, sns, events, kinesis, dynamodbstreams |

All five are reached through the TLS front (`tls: front`).

## Sources

### MiniStack 1.5.47

- Image and digest: the [`ministackorg/ministack` tags](https://hub.docker.com/r/ministackorg/ministack/tags)
  page. Tags `1.5.47` and `1.5` carry the pinned digest (pushed 2026-12-06). The `-full` tags are a
  larger variant with optional extras and are not used.
- Services, port and health path: the
  [README at v1.5.47](https://github.com/ministackorg/ministack/blob/v1.5.47/README.md). Its service
  table lists SQS, SNS, EventBridge, Kinesis and DynamoDB Streams; it serves every service on port
  4566 and answers `GET /_ministack/health`.
- Licence: MIT, from the same README and the project's
  [LICENSE](https://github.com/ministackorg/ministack/blob/v1.5.47/LICENSE).
- MiniStack 1.6.0 was released on 2026-12-08, after the pin. Moving to it is a new pin, with the
  page above checked again.

### moto 5.2.7 (server mode)

- Image and digest: the [`motoserver/moto` tags](https://hub.docker.com/r/motoserver/moto/tags)
  page. Tag `5.2.7` carries the pinned digest (pushed 2026-12-07). The moto
  [server mode documentation](https://docs.getmoto.org/en/latest/docs/server_mode.html) names this
  image as the official one.
- Port and health path: the same documentation. The server listens on port 5000 and serves its
  dashboard at `/moto-api/`.
- Services: `moto/backend_index.py` at
  [tag 5.2.7](https://github.com/getmoto/moto/blob/5.2.7/moto/backend_index.py) routes `sqs`,
  `sns`, `events`, `kinesis` and `dynamodbstreams`.
- Licence: Apache-2.0, from the project's
  [LICENSE](https://github.com/getmoto/moto/blob/5.2.7/LICENSE).

### Floci 2.6.0

- Image and digest: the [`floci/floci` tags](https://hub.docker.com/r/floci/floci/tags) page. Tag
  `2.6.0` carries the pinned digest. The `-compat`, `-baseline` and `nightly` tags are other builds
  and are not used.
- Health path:
  [docs/configuration/endpoints.md at 2.6.0](https://github.com/floci-io/floci/blob/2.6.0/docs/configuration/endpoints.md).
- Services, port and licence: the
  [README at 2.6.0](https://github.com/floci-io/floci/blob/2.6.0/README.md).

### ElasticMQ 1.7.1

- Image and digest: the
  [`softwaremill/elasticmq-native` tags](https://hub.docker.com/r/softwaremill/elasticmq-native/tags)
  page. Tag `1.7.1` carries the pinned digest, a multi-architecture index. `2.0.0-rc1` is a release
  candidate and is not used.
- Port and health path: the
  [README at v1.7.1](https://github.com/softwaremill/elasticmq/blob/v1.7.1/README.md) (port 9324,
  health check at `/health`).

### AWS Emulator

Built from [`examples/aws-emulator`](../examples/aws-emulator/Dockerfile), which installs the
current LTS package from AWS's download site, so the version and the digest are known only after a
build. Both stay unset in `targets.yaml` until the operator builds the image on the machine that
runs it; until then `aef run` and `aef calibrate` refuse the target. The steps are in
[calibration](calibration.md). The tests come from
[aws/aws-emulator-evaluation-suite](https://github.com/aws/aws-emulator-evaluation-suite)
(CC0-1.0), fetched at the commit in [the runner contract](runner-contract.md).

## Changing a pin

1. Find the new release's tag on the image's Docker Hub tags page and copy the digest shown for it.
2. Set `digest` and `version` in `targets.yaml`. A tag alone is refused.
3. Update the row and the sources above, with the date you checked them.
4. Results from different versions are different results. Run the target again; do not mix them.
