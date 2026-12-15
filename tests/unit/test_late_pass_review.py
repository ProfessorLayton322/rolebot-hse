from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from larp_bot.adapters.aws.dynamodb import DynamoRegistrationRepository
from larp_bot.adapters.memory import MemoryDeferredTransport
from larp_bot.adapters.telegram.adapter import parse_telegram_update, telegram_inline_payload
from larp_bot.adapters.transports.deferred import CloudflareTelegramEgress
from larp_bot.adapters.ymq.client import QueueEnvelope
from larp_bot.application.conversation_support import PAGE_BACK, PAGE_FORWARD, PAGE_SIZE
from larp_bot.application.navigation import PASS_REVIEW_PREFIX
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
    PassReview,
    PassReviewDecisionPayload,
    Platform,
    PrivilegedRole,
    Registration,
    TelegramUser,
    VkUser,
)
from tests.conftest import MemoryDiskStore
from tests.unit.test_conversation import engine_setup, inbound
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


@pytest.mark.parametrize("admit", [True, False])
async def test_master_can_page_through_pending_late_pass_reviews_and_decide(
    admit: bool, disk_store: MemoryDiskStore, event: Event
) -> None:
    event.event_id = str(uuid4())
    engine, users, publisher, tables = await engine_setup(disk_store, event, tg_admin_ids={9})
    await users.save(TelegramUser(tg_id=7, privileged_role=PrivilegedRole.GAMEMASTER))
    await engine.events.add_leader(event.event_id, BotIdentity(platform=Platform.TELEGRAM, platform_user_id=7))

    created_at = datetime.now(UTC)
    rows = []
    for index in range(PAGE_SIZE + 2):
        player = BotIdentity(platform=Platform.TELEGRAM, platform_user_id=100 + index)
        rows.append(
            Registration(
                event_id=event.event_id,
                participant_key=engine.registrations.key(player.platform, player.platform_user_id, event.event_id),
                created_at=created_at + timedelta(seconds=index),
                display_name=f"Ёлкин Игрок {index}",
                nickname="Лис",
                wish_play="Нет",
                character_wish="Врач",
                pass_review=PassReview(
                    request_id=str(uuid4()), player=player, identity_group=f"telegram:{player.platform_user_id}"
                ),
            )
        )
    duplicate = rows[0].model_copy(
        update={
            "participant_key": engine.registrations.key(Platform.VK, 200, event.event_id),
            "display_name": "Дубликат профиля",
            "created_at": created_at + timedelta(milliseconds=1),
        }
    )
    unrelated = rows[0].model_copy(
        update={"participant_key": "u" * 43, "display_name": "Обычный ожидающий", "pass_review": None}
    )
    resolved = rows[-1].model_copy(update={"attendance_status": AttendanceStatus.CONFIRMED})
    await tables.import_missing([*rows[:-1], duplicate, unrelated, resolved])

    update_id = 1

    async def choose(response: BotResponse, label: str, *, user_id: int = 7) -> BotResponse:
        nonlocal update_id
        selected = next(i for i, button in enumerate(response.buttons) if button.label == label)
        inline = telegram_inline_payload(response, user_id)["reply_markup"]["inline_keyboard"]
        deferred = CloudflareTelegramEgress._message_payload(user_id, response.text, response.buttons)
        encoded = [row[0]["callback_data"] for row in inline]
        assert encoded == [row[0]["callback_data"] for row in deferred["reply_markup"]["inline_keyboard"]]
        assert all(1 <= len(value.encode("utf-8")) <= 64 for value in encoded)
        update_id += 1
        update = parse_telegram_update(
            {"update_id": update_id, "callback_query": {"from": {"id": user_id}, "data": encoded[selected]}}
        )
        assert update.callback == response.buttons[selected].value
        return await engine.handle(update)

    management = f"ag:players:{event.event_id}"
    admin_menu = await engine.handle(inbound(1, management, callback=True, user_id=9))
    assert "Опоздавшие без пропуска" not in {button.label for button in admin_menu.buttons}

    menu = await engine.handle(inbound(1, management, callback=True, user_id=7))
    denied = await choose(menu, "Опоздавшие без пропуска", user_id=9)
    assert "доступен мастерам" in denied.text

    first = await choose(menu, "Опоздавшие без пропуска")
    labels = [button.label for button in first.buttons if button.value.startswith(f"{PASS_REVIEW_PREFIX}v:")]
    assert labels == [f"Ёлкин Игрок {i} (Лис)" for i in range(PAGE_SIZE)]
    second = await choose(first, PAGE_FORWARD)
    assert [button.label for button in second.buttons if button.value.startswith(f"{PASS_REVIEW_PREFIX}v:")] == [
        f"Ёлкин Игрок {PAGE_SIZE} (Лис)"
    ]
    assert (await choose(second, PAGE_BACK)).buttons == first.buttons
    card = await choose(second, f"Ёлкин Игрок {PAGE_SIZE} (Лис)")
    assert f"Ёлкин Игрок {PAGE_SIZE}" in card.text
    assert [button.label for button in card.buttons] == ["Допустить до игры", "Отказать в участии", "⬅️ К списку"]

    response = await choose(card, "Допустить до игры" if admit else "Отказать в участии")
    assert response.command_enqueued
    command = publisher.commands[0]
    request = rows[PAGE_SIZE].pass_review
    assert request is not None
    assert command.operation is Operation.DECIDE_PASS_REVIEW
    assert command.payload == PassReviewDecisionPayload(request_id=request.request_id, admit=admit)

    await tables.cancel(event.event_id, operation_id=str(uuid4()), participant_key=rows[PAGE_SIZE].participant_key)
    stale = await choose(second, f"Ёлкин Игрок {PAGE_SIZE} (Лис)")
    assert "больше не ожидает решения" in stale.text
    assert PAGE_FORWARD not in {button.label for button in (await choose(stale, "⬅️ К списку")).buttons}
