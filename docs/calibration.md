# Calibration target

`aef calibrate` checks the harness: it compares a run against AWS Emulator with the scores AWS
publishes for the same emulator release ([method](method.md#calibration)). AWS publishes no
container image for its emulator, so you build one and pin it by digest through a registry on the
machine that runs `aef`.

Until that digest is in `targets.yaml`, the `aws-emulator` entry says `digest: TODO (operator)`.
`aef targets` lists it, while `aef run --target aws-emulator` refuses it, and so does
`aef calibrate` when there is no run to compare yet. Both exit 2 and point here. No digest is
committed for you: the image is built from AWS's current LTS package, so each build has its own
version and digest, and a digest from another machine's registry does not exist on yours.

## Build and pin

Run these from `projects/emulator-fidelity` on the machine that runs `aef` (it needs Docker).
Do it again whenever you rebuild.

1. Start a registry bound to loopback, once per machine:

   ```sh
   docker run -d --restart unless-stopped -p 127.0.0.1:5055:5000 --name aef-registry registry:2
   ```

2. Build the image and push it:

   ```sh
   docker build -t 127.0.0.1:5055/aef-aws-emulator examples/aws-emulator
   docker push 127.0.0.1:5055/aef-aws-emulator
   ```

   The last line `docker push` prints ends in `digest: sha256:<64 hex digits>`. That is the digest.
   To read it again later:

   ```sh
   docker image inspect --format '{{index .RepoDigests 0}}' 127.0.0.1:5055/aef-aws-emulator
   ```

3. Read the emulator version the image installed:

   ```sh
   docker run --rm --entrypoint rpm 127.0.0.1:5055/aef-aws-emulator -q aws-emulator
   ```

   It prints `aws-emulator-<version>-<release>.<arch>`. The version is the part after
   `aws-emulator-` and before the next `-`.

4. In `targets.yaml`, in the `aws-emulator` entry, replace `TODO (operator)` with the digest and add
   the version:

   ```yaml
   digest: sha256:<the digest from step 2>
   version: "<the version from step 3>"
   ```

5. Check it: `uv run aef targets` shows the digest in place of `TODO (operator)`.

Keep the registry running while you run `aef`: the image is started as
`127.0.0.1:5055/aef-aws-emulator@<digest>`.

## Run the calibration

1. Get `scores.json.gz` from the AWS Emulator release with the version from step 3. Scores for
   another release do not calibrate this one ([the runner contract](runner-contract.md#published-scores)).
2. Run the target and compare:

   ```sh
   uv run aef run --target aws-emulator --fresh per-service
   uv run aef calibrate results --published scores.json.gz
   ```

`aef calibrate` exits 0 within tolerance and 1 when any service is over it. If it is over, treat the
harness as wrong and show no comparison; the differing tests are listed under each service.

## Notes

- The digest is specific to the registry that holds it. A digest committed for one machine works
  only on that machine, and only while its registry keeps the image.
- `docs/targets.md` records the version once you set it, with the date of the build.
- The build downloads AWS's emulator package; nothing else here contacts AWS. The emulator runs
  locally with authentication off and a fixed fake key pair, and no AWS account is used.
