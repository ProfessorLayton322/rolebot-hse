from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from larp_bot.adapters.aws.dynamodb import DynamoRegistrationRepository
from larp_bot.adapters.memory import MemoryDeferredTransport
from larp_bot.adapters.telegram.adapter import parse_telegram_update, telegram_inline_payload
from larp_bot.adapters.transports.deferred import CloudflareTelegramEgress
from larp_bot.adapters.ymq.client import QueueEnvelope
from larp_bot.application.services import ConfirmationNotificationService, OrderedMutationService
from larp_bot.application.worker import OrderedWorker
from larp_bot.domain.models import (
    AttendanceStatus,
    BotIdentity,
    BotResponse,
    CharacterWishPayload,
    Event,
    Operation,
    OrderedRegistrationCommand,
    Platform,
    Registration,
    TelegramUser,
    VkUser,
)
from tests.conftest import MemoryDiskStore
from tests.unit.test_conversation import engine_setup
from tests.unit.test_dynamodb_repositories import MemoryDynamoClient
from tests.unit.test_worker import FakeConsumer


@pytest.mark.parametrize(
    ("needs_pass", "seconds_after_deadline", "admit"),
    [(True, 1, True), (True, 1, False), (False, 1, None), (True, 0, None), (True, -1, None)],
)
async def test_late_pass_review_routes_and_resolves_through_worker(
    needs_pass: bool,
    seconds_after_deadline: int,
    admit: bool | None,
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    event.event_id = str(uuid4())
    deadline = datetime.now(UTC) - timedelta(days=1)
    event.confirmation_deadline = deadline
    event.confirmed_notifications = ["Сообщение участникам"]
    engine, users, publisher, _ = await engine_setup(disk_store, event)
    catalog = engine.registrations.catalog
    secret = engine.registrations.participant_secret
    tables = DynamoRegistrationRepository(MemoryDynamoClient(), registrations_table="registrations")
    catalog.registrations = tables
    for master_id in (7, 8):
        await engine.events.add_leader(
            event.event_id, BotIdentity(platform=Platform.TELEGRAM, platform_user_id=master_id)
        )
        await users.save(TelegramUser(tg_id=master_id))
    await users.save(
        TelegramUser(tg_id=1, telegram_handle="@player", linked_vk_id=2, needs_pass=not needs_pass, updated_at=deadline)
    )
    await users.save(VkUser(vk_id=2, telegram_handle="@player", needs_pass=needs_pass))
    keys = [
        engine.registrations.key(platform, uid, event.event_id)
        for platform, uid in [(Platform.TELEGRAM, 1), (Platform.VK, 2)]
    ]
    await tables.import_missing(
        [
            Registration(event_id=event.event_id, participant_key=key, display_name="Иванов Иван", wish_play="Нет")
            for key in keys
        ]
    )
    transport = MemoryDeferredTransport()
    notifications = ConfirmationNotificationService(engine.events, catalog, users, transport, secret)

    async def run(*commands: OrderedRegistrationCommand) -> None:
        worker = OrderedWorker(
            FakeConsumer([QueueEnvelope(command=command, receipt_handle=str(i)) for i, command in enumerate(commands)]),
            OrderedMutationService(engine.events, catalog, users, secret),
            users,
            transport,
            notifications,
        )
        assert await worker.run() == len(commands)

    confirmation = OrderedRegistrationCommand(
        operation_id=str(uuid4()),
        event_id=event.event_id,
        operation=Operation.CONFIRM,
        platform=Platform.TELEGRAM,
        platform_user_id=1,
        participant_key=keys[0],
        identity_group="telegram:1:vk:2",
        payload=CharacterWishPayload(character_wish="Врач"),
        created_at=deadline + timedelta(seconds=seconds_after_deadline),
    )
    await run(confirmation)
    if admit is None:
        assert "подтверждено" in transport.sent[0][3]
        assert all(
            row.attendance_status is AttendanceStatus.CONFIRMED for row in await tables.list_for_event(event.event_id)
        )
        return

    await run(confirmation)
    assert [message[1] for message in transport.sent] == [1, 7, 8]
    assert "после дедлайна выдачи пропусков" in transport.sent[0][3]
    assert "не можем гарантировать допуск" in transport.sent[0][3]
    for row in await tables.list_for_event(event.event_id):
        assert row.attendance_status is AttendanceStatus.WAITING
        assert row.character_wish == "Врач"
        assert row.pass_review is not None and row.pass_review.request_id == confirmation.operation_id

    _, _, _, text, buttons = transport.sent[1]
    assert "Иван Иванов" in text and event.name in text
    assert [button.label for button in buttons] == ["Допустить до игры", "Исключить из игры"]
    payloads = (
        telegram_inline_payload(BotResponse(text=text, buttons=list(buttons)), 7),
        CloudflareTelegramEgress._message_payload(7, text, buttons),
    )
    for payload in payloads:
        encoded = [row[0]["callback_data"] for row in payload["reply_markup"]["inline_keyboard"]]
        assert all(1 <= len(value.encode("utf-8")) <= 64 for value in encoded)
    inline = payloads[0]["reply_markup"]["inline_keyboard"]
    selected, opposite = (0, 1) if admit else (1, 0)

    async def press(index: int, master_id: int, update_id: int) -> BotResponse:
        update = parse_telegram_update(
            {
                "update_id": update_id,
                "callback_query": {"from": {"id": master_id}, "data": inline[index][0]["callback_data"]},
            }
        )
        assert update.callback == buttons[index].value
        return await engine.handle(update)

    assert "только мастер" in (await press(selected, 9, 1)).text
    assert (await press(selected, 7, 2)).command_enqueued
    assert (await press(opposite, 8, 3)).command_enqueued
    assert all(command.queue_group_id == confirmation.queue_group_id for command in publisher.commands)
    await run(*publisher.commands)
    await run(publisher.commands[0])

    expected = AttendanceStatus.CONFIRMED if admit else AttendanceStatus.CANCELLED
    assert all(row.attendance_status is expected for row in await tables.list_for_event(event.event_id))
    player_texts = [message[3] for message in transport.sent if message[1] == 1]
    assert ("подтверждено" if admit else "Вы не записаны") in player_texts[1]
    assert len(player_texts) == (3 if admit else 2)
    assert ("уже допущен" if admit else "уже исключён") in transport.sent[-1][3]
