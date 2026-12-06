# Statistics profile-refresh backlog — 2026-12-06

## Cause and recovery

The registration queue-age alarm entered ALARM at 03:13:30 Moscow time and
returned to OK at 03:16:30. Its two breaching five-minute windows reported
oldest-message ages of 338 and 468 seconds.

The ordered-worker logs show two automatic game closures beginning at
00:00:30 UTC (03:00:30 Moscow time). Their statistics stages granted player
experience and queued 20 individual `UPDATE_PROFILE` commands for other
unarchived games. Fourteen of those commands took approximately 29–32 seconds
each, rebuilding the same games' roster and pass tables separately for each
player. Six remaining updates completed quickly after their game was archived.
The AWS runtime deliberately shares one FIFO group and one worker invocation,
so this background work delayed later commands and closure finalization.

All 26 commands completed without worker errors in the inspected interval;
the last closure finalized at 00:09:50 UTC. Both the source queue and DLQ were
empty at investigation, and all 13 alarms were OK. No message replay, deletion,
purge, or forced alarm-state change was necessary.

## Fix

AWS statistics updates now enqueue one `REFRESH_EVENT_PROFILES` command per
affected game, carrying the local identities whose current profiles must be
projected. The publisher scans games in bounded pages, includes reciprocal
linked profiles and master-only membership, excludes archived and unrelated
games, and uses deterministic operation IDs for retries. The source game's
existing combined projection and refresh remain in the statistics stage.

The worker reloads current profiles, projects their registration rows, then
rebuilds the administrative roster, player-safe roster, and existing pass
tables once for the batch. Failed uploads leave the command retryable even
after the projection is committed. A game archived or deleted before execution
is skipped. Google Drive links remain authoritative and persisted; Yandex Disk
uploads remain bounded and best effort.

Batch publishing is enabled only by the AWS container. Existing per-player
commands and the frozen legacy runtime retain their behavior. The change adds
no AWS resources and changes no capacity, concurrency, timeouts, or alarms;
it reduces repeated database reads, file uploads, and Lambda execution.

## Validation

Regression coverage includes 20 players sharing a game, retry after experience
was granted but publishing failed, deterministic batch deduplication, reciprocal
linked accounts, master-only membership, multi-page event scans, upload failure
after projection, Google URL persistence during Yandex failure, silent worker
delivery, and worker-time archival/deletion checks. The integration test verifies
one upload each for the administrative roster, player-safe roster, event pass
table, and daily pass table after successful retry.

All 1,060 Python tests passed. Pinned Ruff 0.16.4 formatting and lint, mypy,
the AWS dependency audit, storage constraints, Telegram isolation, and AWS
entrypoint imports also passed.
