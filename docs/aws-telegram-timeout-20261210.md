# Telegram cancellation notification timeout — 2026-12-10

## Cause and recovery

At 15:48:43 Moscow time (12:48:43 UTC), the ordered worker failed a `CANCEL`
command while notifying a game master. The HTTPS request to the Cloudflare
Telegram egress raised `httpx.ReadTimeout` after the transport's ten-second
read timeout. This identifies a timeout on the delivery path; AWS logs do not
establish whether Telegram, Cloudflare, or the intervening network caused it,
or whether Telegram accepted that particular send before its response was lost.

The worker returned the failed SQS batch item for automatic retry. Its Lambda
invocation therefore reported no invocation error, while the event-source
failure metric recorded one failed event. The
`larp-bot-prod-registration-event-source-failures` alarm entered ALARM at
15:49:07 and returned naturally to OK at 15:54:07.

AWS retried operation `7eae0eda-1448-566a-a6c1-9b697724f92a` at 15:50:58.
The worker logged `ordered_command_completed` at 15:51:26 after three
successful egress responses. Both the source FIFO queue and its DLQ subsequently
reported zero visible, in-flight, and delayed messages. No replay, message
deletion, queue purge, database repair, or forced alarm-state change was needed.

## Verification and disposition

Read-only inspection confirmed all 13 production alarms were OK. The affected
event retained the matching cancellation operation, two persisted notification
delivery markers, and all three required Google Drive URLs: administrative
roster, player-safe roster, and pass table. Its existing Yandex links were also
present. An authenticated `getMe` request through the production Cloudflare
egress succeeded in approximately 0.8 seconds without sending a message.
Inspection of all seven Lambda log groups from 15:30 Moscow time through the
investigation found only this failure and its successful retry, with no other
application or Lambda runtime errors.

The durable retry and persisted delivery markers behaved as designed. There
is no evidence of an application defect requiring a code or infrastructure
change. A send whose response times out may already have reached Telegram;
adding immediate retries would increase the risk of duplicate notifications.
The existing transport propagates that uncertainty to the durable queue, while
confirmed delivery markers prevent repeating previously acknowledged sends.
This does not guarantee exactly-once delivery for a response that was lost.

No application code, AWS resources, capacity, timeouts, schedules, or alarm
thresholds were changed. The frozen Yandex implementation was left intact.

Validation: all 94 tests in `test_master_participation_notifications.py`,
`test_deferred_transports.py`, and `test_worker.py` passed. These include
cancellation recovery after a later master's delivery fails, preservation of
earlier delivery markers, and propagation of uncertain Telegram send timeouts.
Pinned Ruff 0.16.4 formatting passed for all Python files.
