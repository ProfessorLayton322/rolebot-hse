# Google Drive timeout and FIFO recovery — 2026-11-29

## Cause and operational recovery

At 18:33:45 Moscow time, the ordered worker failed an `ENLIST` command while
looking up an existing roster in Google Drive. `requests.ReadTimeout` reported
that `www.googleapis.com` exceeded the client's 30-second timeout. This was
separate from the earlier registration-notifier DynamoDB throttling incident;
that fix had already deployed successfully.

The application reported a failed SQS batch item, so the Lambda invocation's
`Errors` metric stayed zero while the event-source failure metric increased.
The failure held up later commands in the shared FIFO group until the existing
180-second visibility timeout expired. The retry completed the same operation
at 18:36:44. Subsequent commands drained, and both the source queue and DLQ
were empty at the 18:40 inspection. The event-source alarm recovered naturally
at 18:39:25. No messages were purged, manually acknowledged, or replayed, and
no alarm state was overridden.

## Fix

The AWS container and database snapshot function now use a Drive client with
at most three attempts for safe GET requests and replacement PATCH requests.
It retries network timeouts/connection failures and HTTP 429, 500, 502, 503,
and 504, using exponential backoff with jitter. Each attempt uses separate
3.05-second connection and 10-second read timeouts. Short `Retry-After` values
are honored; longer throttles return a failure to the durable queue instead
of consuming the invocation budget or retrying before the server permits it.

PATCH retries preserve the same file ID and exact request bytes. POST creates
and permission changes are not automatically repeated after uncertain results.
Permanent errors and exhausted retries remain failures. Cancellation stops
backoff. Retry logs contain no request URLs, content, or credentials.

Google Drive remains authoritative, with the existing bounded, best-effort
Yandex Disk staging preserved. The base Drive client and legacy bootstrap are
unchanged. Lambda sizing and invocation timeouts, provisioned DynamoDB
capacity, schedules, and alarm configuration are unchanged.

The retry classification follows Google's
[Drive error guidance](https://developers.google.com/workspace/drive/api/guides/handle-errors).

## Validation

Regression coverage includes the observed lookup timeout, transient HTTP errors,
finite retry exhaustion, permanent failures, identical replacement bytes,
uncertain creates, `Retry-After`, cancellation, safe logging, and preservation
of the legacy client's behavior. Integration cases cover administrative,
player-safe, and pass tables: a lookup timeout recovers before the Yandex
staging call while preserving the Google URL and workbook bytes.

All 1,025 Python tests passed, including 26 new retry cases. Ruff 0.16.4
formatting/lint, mypy, the AWS dependency audit, storage constraints, and
Telegram transport isolation passed. Both AWS entrypoints import successfully.
At 18:46 Moscow time, read-only production checks confirmed all three required
Google URLs remain persisted for each affected active game.
At 18:47, all 13 alarms were OK, both queues were empty, and all seven Lambda
log groups had no new errors since 18:38.
