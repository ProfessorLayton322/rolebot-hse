from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from pydantic import ValidationError

from larp_bot.adapters.google_drive.tables import GoogleDriveMirroredUploader, mirrored_table_name
from larp_bot.adapters.memory import MemoryDeferredTransport
from larp_bot.adapters.yandex_disk.repository import YandexDiskShowcaseRepository
from larp_bot.adapters.ymq.client import QueueEnvelope
from larp_bot.application.services import OrderedMutationService
from larp_bot.application.statistics import StatisticsService
from larp_bot.application.worker import OrderedWorker
from larp_bot.domain.models import (
    AttendanceStatus,
    BotIdentity,
    Event,
    EventProfileRefreshPayload,
    Operation,
    OrderedRegistrationCommand,
    Platform,
    Registration,
    TelegramUser,
    VkUser,
)
from tests.conftest import MemoryDiskStore
from tests.unit.test_conversation import engine_setup
from tests.unit.test_google_drive_tables import FailingUploader, MemoryTableDrive
from tests.unit.test_statistics import sheet
from tests.unit.test_worker import FakeConsumer


def game(event_id: str) -> Event:
    return Event(
        event_id=event_id,
        name="Тестовая игра",
        disk_resource_path=f"disk:/larp-bot/events/{event_id}/master.xlsx",
        public_registration_url="https://drive.example/master",
        public_table_resource_path=f"disk:/larp-bot/events/{event_id}/public.xlsx",
        public_table_public_url="https://drive.example/public",
        registrations_migrated_at=datetime.now(UTC),
    )


async def test_statistics_batches_shared_games_and_retries_after_publish_failure() -> None:
    source, target, unrelated, archived = [game(str(uuid4())) for _ in range(4)]
    archived.archived_at = datetime.now(UTC)
    engine, users, publisher, rows = await engine_setup(MemoryDiskStore(), source, target, unrelated, archived)
    confirmed: set[str] = set()
    # More than the number of per-player refreshes observed in production.
    for user_id in range(1, 21):
        user = TelegramUser(
            tg_id=user_id,
            full_name="Иванов Иван",
            vk_url=f"https://vk.com/id{user_id}",
            crossplay=False,
            needs_pass=False,
            larp_experience=False,
        )
        await users.save(user)
        for event in (source, target, archived):
            key = engine.registrations.key(Platform.TELEGRAM, user_id, event.event_id)
            await rows.import_missing(
                [Registration(event_id=event.event_id, participant_key=key, display_name="Иванов Иван", wish_play="")]
            )
            if event.event_id == source.event_id:
                confirmed.add(key)
    engine.registrations.users = users
    await users.save(VkUser(vk_id=101, full_name="Связанный Игрок", telegram_handle="linked"))
    linked = await users.get(Platform.TELEGRAM, 1)
    assert isinstance(linked, TelegramUser)
    linked.telegram_handle = "linked"
    linked.linked_vk_id = 101
    await users.save(linked)
    # A linked profile which is only a master must also be included.
    await engine.events.add_leader(target.event_id, BotIdentity(platform=Platform.VK, platform_user_id=101))
    service = StatisticsService(
        AsyncMock(), AsyncMock(), engine.admins, engine.administration, engine.registrations, batch_profile_updates=True
    )
    operation_id = str(uuid4())
    publish = publisher.publish
    with patch.object(publisher, "publish", new=AsyncMock(side_effect=RuntimeError("publish failed"))):
        with pytest.raises(RuntimeError, match="publish failed"):
            await service._grant_experience(source.event_id, confirmed, operation_id)
    assert all(user.larp_experience for user in await users.list_all() if isinstance(user, TelegramUser))
    with (
        patch.object(publisher, "publish", new=AsyncMock(wraps=publish)) as published,
        patch.object(engine.administration, "refresh_event_tables", new=AsyncMock()) as refreshed,
    ):
        await service._grant_experience(source.event_id, confirmed, operation_id)
        await service._grant_experience(source.event_id, confirmed, operation_id)
    assert refreshed.await_count == 2  # One source rebuild per statistics attempt.
    assert published.await_count == 2
    assert len(publisher.commands) == 1  # Deterministic game-level operation ID on retry.
    command = publisher.commands[0]
    assert command.operation is Operation.REFRESH_EVENT_PROFILES
    assert command.event_id == target.event_id
    assert command.queue_group_id == target.event_id
    assert command.platform is Platform.SYSTEM
    assert isinstance(command.payload, EventProfileRefreshPayload)
    assert {(identity.platform, identity.platform_user_id) for identity in command.payload.identities} == {
        *((Platform.TELEGRAM, user_id) for user_id in range(1, 21)),
        (Platform.VK, 101),
    }
    assert OrderedRegistrationCommand.model_validate_json(command.model_dump_json()) == command


async def test_profile_batches_scan_past_event_page_limit() -> None:
    source = game(str(uuid4()))
    targets = [game(str(uuid4())) for _ in range(11)]
    for index, target in enumerate(targets):
        target.created_at = source.created_at + timedelta(seconds=index + 1)
    engine, users, publisher, rows = await engine_setup(MemoryDiskStore(), source, *targets)
    user = await users.get(Platform.TELEGRAM, 1)
    assert user is not None
    await rows.import_missing(
        [
            Registration(
                event_id=target.event_id,
                participant_key=engine.registrations.key(Platform.TELEGRAM, 1, target.event_id),
                display_name="Иванов Иван",
                wish_play="",
            )
            for target in targets
        ]
    )
    queued = await engine.registrations.enqueue_profile_batches(
        [user], idempotency_key="statistics", excluded_event_ids=(source.event_id,)
    )
    assert queued == len(targets)
    assert {command.event_id for command in publisher.commands} == {target.event_id for target in targets}


async def test_batched_worker_retries_google_upload_and_rebuilds_every_table_once() -> None:
    event = game(str(uuid4()))
    event.game_date = date(2026, 12, 12)
    event = event.model_copy(
        update={
            "pass_table_resource_path": f"disk:/larp-bot/passes/{event.event_id}.xlsx",
            "pass_table_public_url": "https://drive.example/pass",
        }
    )
    engine, users, _, rows = await engine_setup(MemoryDiskStore(), event)
    for user_id in range(1, 5):
        await users.save(
            TelegramUser(
                tg_id=user_id,
                full_name="Иванов Иван",
                vk_url=f"https://vk.com/id{user_id}",
                crossplay=False,
                needs_pass=False,
                larp_experience=True,
            )
        )
        await rows.import_missing(
            [
                Registration(
                    event_id=event.event_id,
                    participant_key=engine.registrations.key(Platform.TELEGRAM, user_id, event.event_id),
                    display_name="Старое Имя",
                    wish_play="",
                    attendance_status=AttendanceStatus.CONFIRMED,
                    larp_experience=False,
                )
            ]
        )
    drive = MemoryTableDrive()
    delegate = FailingUploader()
    showcase = YandexDiskShowcaseRepository(MemoryDiskStore(), GoogleDriveMirroredUploader(delegate, drive, "folder"))
    engine.administration.showcase = showcase
    engine.administration.catalog.showcase = showcase
    await engine.administration.create_daily_pass_table(event.game_date)
    service = StatisticsService(AsyncMock(), AsyncMock(), engine.admins, engine.administration, engine.registrations)
    command = OrderedRegistrationCommand(
        operation_id=str(uuid4()),
        event_id=event.event_id,
        operation=Operation.REFRESH_EVENT_PROFILES,
        platform=Platform.SYSTEM,
        platform_user_id=0,
        payload=EventProfileRefreshPayload(
            identities=[BotIdentity(platform=Platform.TELEGRAM, platform_user_id=user_id) for user_id in range(1, 5)]
        ),
    )
    transport = MemoryDeferredTransport()
    consumer = FakeConsumer([QueueEnvelope(command=command, receipt_handle="batch")])
    worker = OrderedWorker(
        consumer,
        OrderedMutationService(engine.events, engine.administration.catalog),
        users,
        transport,
        statistics=service,
    )
    with patch.object(drive, "upsert_xlsx", new=AsyncMock(side_effect=RuntimeError("Drive unavailable"))):
        with pytest.raises(RuntimeError, match="Drive unavailable"):
            await worker.run()
    assert consumer.deleted == []
    assert all(row.larp_experience for row in await rows.list_for_event(event.event_id))
    consumer.envelopes = [QueueEnvelope(command=command, receipt_handle="batch")]
    with patch.object(drive, "upsert_xlsx", new=AsyncMock(wraps=drive.upsert_xlsx)) as uploaded:
        assert await worker.run() == 1
    assert consumer.deleted == ["batch"]
    assert transport.sent == []
    names = [call.args[1] for call in uploaded.await_args_list]
    assert len(names) == len(set(names)) == 4  # Master, player, event pass, daily pass.
    master = sheet(drive.contents[("folder", mirrored_table_name(event.disk_resource_path))])
    assert [master.cell(row, 2).value for row in range(2, 6)] == ["Иван Иванов"] * 4
    assert [master.cell(row, 5).value for row in range(2, 6)] == ["Да"] * 4
    stored = await engine.events.get(event.event_id)
    assert stored is not None
    assert stored.master_table_google_url and stored.public_table_google_url and stored.pass_table_google_url
    assert delegate.files  # Yandex upload was attempted despite its best-effort failure.


@pytest.mark.parametrize("deleted", [False, True])
async def test_batch_does_not_refresh_a_game_archived_or_deleted_after_enqueue(deleted: bool) -> None:
    event = game(str(uuid4()))
    engine, _, _, _ = await engine_setup(MemoryDiskStore(), event)
    if deleted:
        await engine.events.delete(event.event_id)
    else:
        await engine.events.archive(event.event_id, datetime.now(UTC))
    service = StatisticsService(AsyncMock(), AsyncMock(), engine.admins, engine.administration, engine.registrations)
    command = OrderedRegistrationCommand(
        operation_id=str(uuid4()),
        event_id=event.event_id,
        operation=Operation.REFRESH_EVENT_PROFILES,
        platform=Platform.SYSTEM,
        platform_user_id=0,
        payload=EventProfileRefreshPayload(identities=[BotIdentity(platform=Platform.TELEGRAM, platform_user_id=1)]),
    )
    with patch.object(engine.administration, "refresh_pass_table", new=AsyncMock()) as refresh:
        await service.refresh_event_profiles(command)
    refresh.assert_not_awaited()


def test_player_cannot_submit_system_profile_batch() -> None:
    with pytest.raises(ValidationError, match="system platform"):
        OrderedRegistrationCommand(
            operation_id=str(uuid4()),
            event_id=str(uuid4()),
            operation=Operation.REFRESH_EVENT_PROFILES,
            platform=Platform.TELEGRAM,
            platform_user_id=1,
            payload=EventProfileRefreshPayload(
                identities=[BotIdentity(platform=Platform.TELEGRAM, platform_user_id=1)]
            ),
        )
