# Registration notifier throttling — 2026-11-29

## Cause and recovery

At 15:00:31 UTC (18:00:31 Moscow time), `larp-bot-prod-registration-notifier`
failed while persisting registration notification delivery progress. DynamoDB
returned `ProvisionedThroughputExceededException` for `UpdateItem` after the
Go SDK exhausted its default three attempts. Two games opened registration
at 18:00 Moscow time, creating a burst of delivery-marker writes against the
events table's existing one provisioned write capacity unit.

Lambda automatically retried the same invocation at 15:01:30 UTC; that attempt
finished successfully at 15:01:33 UTC. Both games have persisted registration
notification completion timestamps and nine processed recipient markers each.
Permanent VK refusal warnings were handled and were not the invocation failure.
The aggregate invocation-error alarm entered ALARM at 18:01:27 Moscow time and
returned to OK at 18:06:27. The registration dead-letter queue was empty during
inspection. No replay or manual data repair was needed.

## Change

The AWS registration notifier now uses a dedicated adaptive DynamoDB retryer
with at most 20 attempts, matching the Python AWS clients. Adaptive waits and
backoff honor the invocation context. Permanent errors still fail immediately;
exhausted or cancelled requests remain failures so Lambda can retry them.
Delivery markers and conditional revision checks retain their existing behavior.
The client accesses only the events table, so its adaptive pacing is scoped to
that table. No provisioned capacity, Lambda sizing, schedules, or AWS resources
are changed. The legacy notifier is unchanged.

The AWS Python dependency pin for `pyasn1` is also updated from 0.6.4 to 0.6.5
to clear the existing dependency-audit failure that would otherwise block CI.

## Validation

The regression test reproduces three consecutive DynamoDB throttling responses
using the real Go SDK and a local HTTP endpoint, then verifies that the fourth
attempt saves the delivery markers while preserving unrelated fields and
conditional revisions. Before the fix, it failed with the same three-attempt
exhaustion as production. Additional cases cover cancellation during throttling
and immediate propagation of permanent DynamoDB errors.

Local checks passed: AWS notifier Go tests and vet, the production Linux/amd64
notifier build, all 999 Python tests, 55 Drive/snapshot/AWS contract tests after
installing the updated dependency, Ruff 0.16.4 formatting and lint, mypy,
the AWS dependency audit, and storage/Telegram-isolation checks. The optional
legacy Go test run stalled on a dead local WSL compiler process and was stopped;
the changed notifier files are excluded from that build by the `aws` build tag.
