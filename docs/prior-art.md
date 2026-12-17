# Prior art

What exists today, and what each leaves open. Counts marked **(unverified)** were not confirmed
from an opened page.

| Project | What it covers | What it leaves open |
|---|---|---|
| [AWS emulator evaluation suite](https://github.com/aws/aws-emulator-evaluation-suite) (CC0-1.0) | Behavioural tests (boto3 workflows) and wire tests (recorded exchanges replayed step by step); each test "was verified against at least two sandboxed AWS accounts". About 1,200 single-service tests for SQS, SNS, EventBridge, Kinesis and DynamoDB Streams **(unverified)** | It "does not accept issues or pull requests", publishes scores for AWS's own emulator only, and its runner trusts only a loopback HTTPS endpoint with keys and a CA bundle the emulator wrote |
| [Parity Suite](https://paritysuite.org/) | A neutral scoreboard for DynamoDB only (Apache-2.0, 23 stars, 14 targets) **(unverified)** | Messaging services are not covered |
| [LocalStack](https://github.com/localstack/localstack) | The open repository, archived on 23 March 2026 | No longer maintained, so users must pick another emulator |
| Floci, MiniStack, moto, fakecloud and kumo | Each publishes a compatibility number measured by its own tests | The numbers are self-published and use different tests, so they cannot be compared with each other |
| [honua-server issue 7391](https://github.com/honua-io/honua-server/issues/7391) | A project choosing an emulator wrote that it would compare AWS's published scores "against the third-party options" | Those third-party scores do not exist |

`aef` fills the gap: it runs AWS's suite, unmodified, against each emulator at a pinned version and
reports pass counts per service. It writes no tests of its own and makes no call to AWS.
