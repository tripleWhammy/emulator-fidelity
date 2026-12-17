# Neutrality

## What the page shows

- Counts only: for each service and target, how many tests passed out of those that passed or
  failed. There is no ranking, grade, colour scale or sort by score.
- Targets are listed in alphabetical order.
- A target the harness could not run enough tests for is shown as "not scored", with no counts.
- Each target's version, image digest, run date, fresh mode and harness share, and the suite commit.

The page says nothing about which emulator to choose. How the counts are made is in
[method.md](method.md).

## Which targets

How each target was chosen, its version and the public page each pinned value comes from are in
[targets.md](targets.md). AWS Emulator is run only to calibrate the harness
([calibration.md](calibration.md)).

## Notice

`aef matrix` prints the block below on the page. It reads this file by default (`--notice FILE`
names another) and writes no page without a notice. If you publish your own page, replace these
lines with your own.

<!-- notice:start -->
The tests were written by AWS, alongside AWS's own emulator, AWS Emulator.
This page is run by: tripleWhammy on GitHub.
The operator's own contributions to any listed project: none, as of 17 December 2026.
To report an error on this page: open an issue at https://github.com/tripleWhammy/emulator-fidelity/issues.
<!-- notice:end -->
