from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, date, datetime, timedelta
from io import BytesIO
from unittest.mock import AsyncMock

import pytest
from openpyxl import load_workbook

from larp_bot.adapters.memory import (
    MemoryCommandPublisher,
    MemoryDeferredTransport,
    MemoryEventRepository,
    MemoryRegistrationRepository,
    MemoryUserRepository,
    MemoryVkUserIdResolver,
    StaticAdminProvider,
)
from larp_bot.adapters.telegram import telegram_inline_payload
from larp_bot.adapters.telegram.callbacks import decode_callback, encode_callback
from larp_bot.adapters.transports.deferred import CloudflareTelegramEgress
from larp_bot.adapters.vk.adapter import parse_vk_event, vk_keyboard
from larp_bot.adapters.yandex_disk.repository import DiskUpload, YandexDiskShowcaseRepository
from larp_bot.application.conversation import (
    ADD_EVENT_LEADER,
    ADD_POST_LINKS,
    ADD_SELF_EVENT_LEADER,
    ADMIN,
    ADMIN_MENU,
    ARCHIVE_GAME,
    ARCHIVED_GAMES,
    BACK,
    BUTTON_DIALOG_STATES,
    CANCEL,
    CHANGE_GAME_DETAILS,
    CHANGE_PLAYER_AMOUNT,
    CHANGE_STATUS,
    CHARACTER_WISHES,
    CO_PLAYER_WISH_SKIP,
    CO_PLAYER_WISHES,
    CONFIRM,
    CREATE_AS_MASTER,
    CREATE_WITH_OTHER_MASTER,
    CREATE_WITHOUT_MASTER,
    CREATION_MASTER_QUESTION,
    CYRILLIC_FULL_NAME_PROMPT,
    DAILY_PASSES_ACTION,
    DAILY_PASSES_DATE_PREFIX,
    DELETE_GAME,
    EDIT_GAME,
    EDIT_PROFILE,
    EMAIL_PROMPT,
    ENLIST,
    EVENT_TABLES,
    EXPORT_ACHIEVEMENTS,
    GAME_FILES,
    GAME_WISHES,
    GAMEMASTER_NOTIFICATION,
    GAMEMASTER_REVOKED_NOTIFICATION,
    GET_DAILY_PASSES,
    GRANT_GAMEMASTER,
    GRANT_GAMEMASTER_VIEWER,
    GRANT_PASS_MANAGER,
    INACTIVE_GAME_RESPONSE,
    INVALID_INPUT_RESPONSE,
    LATIN_FULL_NAME_PROMPT,
    LIST_EVENT_LEADERS,
    LIST_GAMEMASTERS,
    LIST_PLAYER_PROFILES,
    LIST_WAITING_PLAYERS,
    MAIN_MENU,
    MAIN_MENU_LABEL,
    MANAGE_GAMES,
    MANAGE_MASTERS,
    MANAGE_MODERATORS,
    MANAGE_NOTIFICATIONS,
    MANAGE_PLAYERS,
    MASTER_TABLE_DISCLAIMER,
    MY_GAMES,
    NICKNAME_PROMPT,
    PAGE_BACK,
    PAGE_FORWARD,
    PAGE_SIZE,
    PHONE_PROMPT,
    PROFILE,
    PROFILE_EDITED,
    PROMOTE_RESERVE_PLAYER,
    REFILL_PROFILE,
    REMOVE_EVENT_LEADER,
    REMOVE_NICKNAME,
    REMOVE_PLAYER,
    REMOVE_WAITING_PLAYERS,
    REVOKE_GAMEMASTER,
    SCHEDULE_CONFIRMATION_QUESTION,
    SCHEDULE_REGISTRATION_QUESTION,
    SEND_ALL_PLAYERS_NOTIFICATION,
    SEND_CONFIRMATION_REMINDER,
    SEND_CONFIRMED_LINK,
    SEND_CONFIRMED_NOTIFICATION,
    STATS_ADD_GAME,
    STATUS_CLOSED,
    STATUS_CONFIRMATION,
    STATUS_REGISTRATION,
    TEXT_DIALOG_FIELDS,
    UNARCHIVE_GAME,
    UNSUPPORTED_CONTENT_RESPONSE,
    VENUE_ADDRESS,
    WELCOME_TEXT,
    ConversationEngine,
)
from larp_bot.application.deadlines import MOSCOW_TIMEZONE, TUESDAY_BEFORE_GAME_18
from larp_bot.application.navigation import cancellation_button, confirmation_button
from larp_bot.application.services import (
    EventAdministrationService,
    RegistrationCatalog,
    RegistrationService,
    game_signup_token,
)
from larp_bot.domain.models import (
    MAX_EVENT_PAGE_SIZE,
    AttendanceStatus,
    BotIdentity,
    BotResponse,
    Button,
    CharacterWishPayload,
    ConfirmationDeadlinePayload,
    CoPlayerWishPayload,
    EmptyPayload,
    EnlistPayload,
    Event,
    EventDetailsPayload,
    EventStatus,
    InboundMessage,
    NotificationPayload,
    Operation,
    PassDetails,
    Platform,
    PlayerAmountPayload,
    PrivilegedRole,
    ProfileSyncPayload,
    Registration,
    TelegramUser,
    VkUser,
    event_name_with_date,
)
from tests.conftest import MemoryDiskStore, achievement_template_bytes


def inbound(
    update: int,
    value: str,
    *,
    callback: bool = False,
    user_id: int = 1,
    telegram_username: str | None = None,
) -> InboundMessage:
    return InboundMessage(
        identity=BotIdentity(platform=Platform.TELEGRAM, platform_user_id=user_id),
        update_id=str(update),
        text="" if callback else value,
        callback=value if callback else None,
        chat_id=user_id,
        telegram_username=telegram_username,
    )


class FailOnceTransport(MemoryDeferredTransport):
    def __init__(self) -> None:
        super().__init__()
        self.failed = False

    async def send(
        self,
        *,
        platform: Platform,
        user_id: int,
        request_id: str,
        text: str,
        buttons: Sequence[Button] = (),
    ) -> None:
        if not self.failed:
            self.failed = True
            raise RuntimeError("temporary transport failure")
        await super().send(
            platform=platform,
            user_id=user_id,
            request_id=request_id,
            text=text,
            buttons=buttons,
        )


class DeferredMemoryDiskStore(MemoryDiskStore):
    deferred_uploads = True

    def __init__(self) -> None:
        super().__init__()
        self.jobs: list[tuple[tuple[DiskUpload, ...], dict[str, object] | None]] = []

    async def submit(
        self,
        files: Sequence[DiskUpload],
        *,
        callback: dict[str, object] | None = None,
        before_invoke: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self.jobs.append((tuple(files), callback))
        if before_invoke is not None:
            await before_invoke()


async def engine_setup(
    store: MemoryDiskStore,
    event: Event,
    *additional_events: Event,
    admin: bool = False,
    gamemaster: bool = False,
    privileged_role: PrivilegedRole | None = None,
    tg_admin_ids: set[int] | None = None,
    vk_admin_ids: set[int] | None = None,
    vk_profile_ids: dict[str, int] | None = None,
    achievement_template: bytes | None = None,
) -> tuple[
    ConversationEngine,
    MemoryUserRepository,
    MemoryCommandPublisher,
    MemoryRegistrationRepository,
]:
    users = MemoryUserRepository()
    await users.save(
        TelegramUser(
            tg_id=1,
            full_name="Иван Иванов",
            vk_url="https://vk.com/id1",
            crossplay=True,
            larp_experience=True,
            needs_pass=False,
            is_gamemaster=privileged_role is not None,
            privileged_role=privileged_role,
        )
    )
    events = MemoryEventRepository([event, *additional_events])
    tables = MemoryRegistrationRepository()
    showcase = YandexDiskShowcaseRepository(store, achievement_template=achievement_template)
    await showcase.create_event_workbook(event.disk_resource_path)
    catalog = RegistrationCatalog(events, tables, showcase)
    publisher = MemoryCommandPublisher()
    registrations = RegistrationService(events, catalog, publisher, "participant-secret")
    transport = MemoryDeferredTransport()
    conversation = ConversationEngine(
        users,
        events,
        registrations,
        EventAdministrationService(events, showcase, catalog, users, "participant-secret"),
        StaticAdminProvider(
            tg_ids=({1} if admin else set()) | (tg_admin_ids or set()),
            vk_ids=vk_admin_ids,
            tg_gamemaster_ids={1} if gamemaster else set(),
            secrets={"TG_BOT_USERNAME": "rolebot_test_bot", "VK_GROUP_ID": "42"},
        ),
        transport=transport,
        vk_user_ids=MemoryVkUserIdResolver(vk_profile_ids),
    )
    return conversation, users, publisher, tables


def test_game_signup_token_transliterates_words_date_and_random_suffix() -> None:
    token = game_signup_token("Ёжик в тумане!", date(2026, 11, 14), random_suffix="A7z")

    assert token == "Yozhik_v_tumane_14_11_2026_A7z"


def test_game_signup_token_stays_within_telegram_start_limit() -> None:
    token = game_signup_token("Щ" * 200, date(2026, 11, 14), random_suffix="123")

    assert len(token) == 64
    assert token.endswith("_14_11_2026_123")
    assert token.replace("_", "").isalnum()


@pytest.mark.asyncio
@pytest.mark.parametrize("start_message", ["/start {token}", "/start={token}"])
async def test_game_deep_link_starts_signup_for_complete_profile(
    start_message: str,
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    signup_token = "Lesnoi_predel_14_11_2026_A7z"
    linked_event = event.model_copy(update={"signup_token": signup_token, "game_date": date(2026, 11, 14)})
    engine, users, _, _ = await engine_setup(disk_store, linked_event)

    response = await engine.handle(inbound(1, start_message.format(token=signup_token)))
    saved = await users.get(Platform.TELEGRAM, 1)

    assert response.text.startswith("Это меню записи на игру «Лесной предел» (14.11.26).")
    assert "Есть ли игроки" in response.text
    assert response.buttons[0].label == "Пропустить и записаться"
    assert "символ" not in response.text.casefold()
    assert saved is not None and saved.dialog_state == "ENLIST_WISH_PLAY"
    assert saved.dialog_context["event_id"] == event.event_id


@pytest.mark.asyncio
@pytest.mark.parametrize("preexisting_user", [False, True])
async def test_incomplete_profile_deep_link_continues_into_concrete_game_signup(
    preexisting_user: bool,
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    signup_token = "Lesnoi_predel_14_11_2026_A7z"
    linked_event = event.model_copy(update={"signup_token": signup_token, "game_date": date(2026, 11, 14)})
    engine, users, _, _ = await engine_setup(disk_store, linked_event)
    if preexisting_user:
        await users.save(TelegramUser(tg_id=2))

    unknown = await engine.handle(inbound(1, "/start missing_token", user_id=1))
    started = await engine.handle(inbound(2, f"/start {signup_token}", user_id=2))
    pending = await users.get(Platform.TELEGRAM, 2)
    await engine.handle(inbound(3, "Иванов Иван", user_id=2))
    await engine.handle(inbound(4, "Нет", user_id=2))
    await engine.handle(inbound(5, "https://vk.com/id2", user_id=2))
    completed = await engine.handle(inbound(6, "Да", user_id=2))
    saved = await users.get(Platform.TELEGRAM, 2)

    assert unknown.text.startswith("Привет!")
    assert started.text == (
        f"{WELCOME_TEXT}\n\nПеред записью на игру необходимо обязательно заполнить профиль.\n\n"
        f"{CYRILLIC_FULL_NAME_PROMPT}"
    )
    assert pending is not None and pending.dialog_state == "PROFILE_FULL_NAME_CYRILLIC"
    assert pending.dialog_context["signup_event_id"] == event.event_id
    assert completed.text.startswith(
        "✅ Профиль успешно заполнен.\n\nЭто меню записи на игру «Лесной предел» (14.11.26)."
    )
    assert "\n\nЕсть ли игроки" in completed.text
    assert saved is not None and saved.dialog_state == "ENLIST_WISH_PLAY"
    assert saved.dialog_context["event_id"] == event.event_id


@pytest.mark.asyncio
@pytest.mark.parametrize("preexisting_user", [False, True])
async def test_incomplete_user_start_greets_and_immediately_begins_profile(
    disk_store: MemoryDiskStore,
    event: Event,
    preexisting_user: bool,
) -> None:
    engine, users, _, _ = await engine_setup(disk_store, event)
    if preexisting_user:
        await users.save(TelegramUser(tg_id=2))

    response = await engine.handle(inbound(1, "/start", user_id=2))
    saved = await users.get(Platform.TELEGRAM, 2)

    assert response.text == (
        f"{WELCOME_TEXT}\n\nПеред записью на игру необходимо обязательно заполнить профиль.\n\n"
        f"{CYRILLIC_FULL_NAME_PROMPT}"
    )
    assert [button.value for button in response.buttons] == ["Отмена"]
    assert saved is not None and saved.dialog_state == "PROFILE_FULL_NAME_CYRILLIC"
    assert saved.dialog_context == {
        "profile_format": "combined-full-name-v2-statistics-experience",
        "profile_flow": "initial",
    }


@pytest.mark.asyncio
async def test_archived_game_link_is_not_retained_during_new_user_profile(
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    signup_token = "Archived_game_14_11_2026_A7z"
    archived_event = event.model_copy(
        update={
            "signup_token": signup_token,
            "status": EventStatus.CLOSED,
            "archived_at": datetime.now(UTC),
        }
    )
    engine, users, _, _ = await engine_setup(disk_store, archived_event)

    started = await engine.handle(inbound(1, f"/start {signup_token}", user_id=2))
    pending = await users.get(Platform.TELEGRAM, 2)
    for update, answer in enumerate(("Иванов Иван", "Нет", "https://vk.com/id2", "Да"), start=2):
        completed = await engine.handle(inbound(update, answer, user_id=2))
    saved = await users.get(Platform.TELEGRAM, 2)

    assert started.text == (
        f"{WELCOME_TEXT}\n\nПеред записью на игру необходимо обязательно заполнить профиль.\n\n"
        f"{CYRILLIC_FULL_NAME_PROMPT}"
    )
    assert pending is not None and "signup_event_id" not in pending.dialog_context
    assert completed.text == "✅ Профиль успешно заполнен."
    assert completed.buttons == [Button(label=MAIN_MENU_LABEL, value=MAIN_MENU)]
    assert saved is not None and saved.dialog_state == "IDLE"


@pytest.mark.asyncio
async def test_scheduled_game_deep_link_reports_not_open_and_returns_to_main_menu(
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    signup_token = "Budushchaya_igra_31_12_2040_X9q"
    linked_event = event.model_copy(
        update={
            "name": "Будущая игра",
            "game_date": date(2041, 1, 10),
            "signup_token": signup_token,
            "registration_open_at": datetime(2040, 12, 31, 15, tzinfo=UTC),
        }
    )
    engine, users, _, _ = await engine_setup(disk_store, linked_event)

    response = await engine.handle(inbound(1, f"/start {signup_token}"))
    saved = await users.get(Platform.TELEGRAM, 1)

    assert response.text == (
        "Регистрация на игру «Будущая игра» (10.01.41) ещё не открыта. Она откроется 31.12.40 18:00 (МСК)."
    )
    assert [button.value for button in response.buttons] == [PROFILE, CONFIRM]
    assert saved is not None and saved.dialog_state == "IDLE"


@pytest.mark.asyncio
async def test_unsupported_content_is_rejected_without_advancing_dialog(
    disk_store: MemoryDiskStore, event: Event
) -> None:
    engine, users, _, _ = await engine_setup(disk_store, event)
    await engine.handle(inbound(1, PROFILE))
    await engine.handle(inbound(2, "profile:edit", callback=True))
    before = await users.get(Platform.TELEGRAM, 1)
    assert before is not None
    assert before.dialog_state == "PROFILE_FULL_NAME_CYRILLIC"

    response = await engine.handle(
        InboundMessage(
            identity=BotIdentity(platform=Platform.TELEGRAM, platform_user_id=1),
            update_id="3",
            has_unsupported_content=True,
            chat_id=1,
        )
    )
    after = await users.get(Platform.TELEGRAM, 1)

    assert response.text == UNSUPPORTED_CONTENT_RESPONSE
    assert after is not None
    assert after.dialog_state == before.dialog_state
    assert after.dialog_context == before.dialog_context
    assert after.last_bot_buttons == before.last_bot_buttons


@pytest.mark.asyncio
async def test_enlist_finishes_without_confirmation_or_character_wishes(
    disk_store: MemoryDiskStore, event: Event
) -> None:
    engine, users, publisher, _ = await engine_setup(disk_store, event)
    user = await users.get(Platform.TELEGRAM, 1)
    assert user is not None
    user.nickname = "Серый Волк"
    await users.save(user)
    responses = [await engine.handle(inbound(1, ENLIST))]
    responses.append(await engine.handle(inbound(2, f"select:enlist:{event.event_id}", callback=True)))
    responses.append(await engine.handle(inbound(3, "Алиса", telegram_username="ivan_player")))
    prompts = " ".join(response.text.casefold() for response in responses)
    assert "пожелания по персонажу" not in prompts
    assert "подтвердить запись" not in prompts
    assert not any(button.value == "enlist:confirm" for response in responses for button in response.buttons)
    assert len(publisher.commands) == 1
    queued = publisher.commands[0]
    assert queued.operation is Operation.ENLIST
    assert isinstance(queued.payload, EnlistPayload)
    assert not hasattr(queued.payload, "character_wish")
    assert queued.payload.nickname == "Серый Волк"
    assert queued.payload.larp_experience is True
    assert queued.payload.crossplay is True
    assert queued.payload.vk_profile == "https://vk.com/id1"
    assert queued.payload.telegram_profile == "https://t.me/ivan_player"
    assert [(button.label, button.value) for button in queued.reply_context.buttons] == [(MAIN_MENU_LABEL, MAIN_MENU)]
    assert [(button.label, button.value) for button in responses[-1].buttons] == [(MAIN_MENU_LABEL, MAIN_MENU)]
    assert responses[-1].deferred


@pytest.mark.asyncio
async def test_cancel_confirmation_warns_about_losing_queue_position(disk_store: MemoryDiskStore, event: Event) -> None:
    engine, _, _, tables = await engine_setup(disk_store, event)
    key = engine.registrations.key(Platform.TELEGRAM, 1, event.event_id)
    await tables.enlist(
        event.event_id,
        operation_id="existing-enlist",
        participant_key=key,
        display_name="Иван Иванов",
        wish_play="Алиса",
    )

    games = await engine.handle(inbound(1, CANCEL))
    assert any(button.value == f"select:cancel:{event.event_id}" for button in games.buttons)
    response = await engine.handle(inbound(2, f"select:cancel:{event.event_id}", callback=True))

    assert response.text == (
        f"Вы уверены, что хотите отменить участие в игре «{event.name}»? "
        "Если вы отмените участие, то сможете записаться снова, но попадёте "
        "в конец очереди на основной состав."
    )
    assert [button.label for button in response.buttons] == ["Да, отменить", "Нет, оставить участие"]


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", [Platform.TELEGRAM, Platform.VK])
async def test_reminder_button_cancels_the_selected_game_in_one_click(
    disk_store: MemoryDiskStore, event: Event, platform: Platform
) -> None:
    event = event.model_copy(update={"event_id": "12345678-abcd-4321-abcd-123456789012"})
    engine, users, publisher, tables = await engine_setup(disk_store, event)
    if platform is Platform.VK:
        await users.save(VkUser(vk_id=1))
    key = engine.registrations.key(platform, 1, event.event_id)
    await tables.enlist(
        event.event_id,
        operation_id="existing-enlist",
        participant_key=key,
        display_name="Иван Иванов",
        wish_play="Алиса",
    )
    cancel = cancellation_button(event.event_id)
    buttons = [confirmation_button(event.event_id), cancel]

    def click(update: int) -> InboundMessage:
        if platform is Platform.VK:
            keyboard = vk_keyboard(buttons)
            assert keyboard is not None
            action = json.loads(keyboard)["buttons"][1][0]["action"]
            return parse_vk_event(
                {
                    "event_id": str(update),
                    "object": {"from_id": 1, "text": action["label"], "payload": action["payload"]},
                }
            )
        payload = CloudflareTelegramEgress._message_payload(1, "Напоминание", buttons)
        inline = telegram_inline_payload(BotResponse(text="Напоминание", buttons=buttons), 1)
        assert payload["reply_markup"] == inline["reply_markup"]
        keyboard = inline["reply_markup"]["inline_keyboard"]
        assert all(1 <= len(row[0]["callback_data"].encode("utf-8")) <= 64 for row in keyboard)
        return inbound(update, decode_callback(keyboard[1][0]["callback_data"]), callback=True)

    user = await users.get(platform, 1)
    assert user is not None
    user.dialog_state = "PROFILE_NICKNAME"
    await users.save(user)
    text_attempt = click(1).model_copy(update={"text": cancel.value, "callback": None})
    assert "введите никнейм ещё раз" in (await engine.handle(text_attempt)).text
    assert not publisher.commands

    response = await engine.handle(click(2))
    assert response.deferred and response.command_enqueued
    (command,) = publisher.commands
    assert command.operation is Operation.CANCEL
    assert command.event_id == event.event_id
    assert command.platform is platform
    assert command.participant_key == key

    await tables.cancel(event.event_id, operation_id=command.operation_id, participant_key=key)
    assert (await engine.handle(click(3))).text == "Участие в этой игре уже отменено."
    await engine.events.archive(event.event_id, datetime.now(UTC))
    assert (await engine.handle(click(4))).text == INACTIVE_GAME_RESPONSE
    assert len(publisher.commands) == 1


@pytest.mark.asyncio
async def test_only_idle_buttonless_user_responses_get_main_menu_navigation(
    disk_store: MemoryDiskStore, event: Event
) -> None:
    engine, _, _, _ = await engine_setup(disk_store, event)

    prompt = await engine.handle(inbound(1, PROFILE, user_id=2))
    terminal = await engine.handle(inbound(2, "select:character:missing-game", callback=True))

    assert all(button.value != MAIN_MENU for button in prompt.buttons)
    assert [(button.label, button.value) for button in terminal.buttons] == [(MAIN_MENU_LABEL, MAIN_MENU)]


@pytest.mark.asyncio
async def test_terminal_navigation_buttons_leave_active_text_dialogs(disk_store: MemoryDiskStore, event: Event) -> None:
    engine, users, _, _ = await engine_setup(disk_store, event, admin=True)
    await engine.handle(inbound(1, PROFILE, user_id=2))

    main = await engine.handle(inbound(2, MAIN_MENU, callback=True, user_id=2))
    user = await users.get(Platform.TELEGRAM, 2)

    assert PROFILE in [button.value for button in main.buttons]
    assert user is not None and user.dialog_state == "IDLE"

    await engine.handle(inbound(3, "➕ Создать игру", callback=True))

    administration = await engine.handle(inbound(4, ADMIN_MENU, callback=True))
    admin = await users.get(Platform.TELEGRAM, 1)

    assert administration.text == "🛠 Администрирование"
    assert admin is not None and admin.dialog_state == "IDLE"


@pytest.mark.asyncio
async def test_enlist_rejects_stale_game_button_and_offers_explicit_skip(
    disk_store: MemoryDiskStore, event: Event
) -> None:
    engine, _, publisher, _ = await engine_setup(disk_store, event)
    await engine.handle(inbound(1, ENLIST))
    prompt = await engine.handle(inbound(2, f"select:enlist:{event.event_id}", callback=True))
    assert prompt.text == (
        f"Это меню записи на игру «{event.name}» (не указана).\n\n"
        f"Игра: «{event.name}»\n"
        "Дата: не указана\n"
        "Пост об игре: ссылка пока не добавлена\n\n"
        "Есть ли игроки, с которыми вы хотели бы играть в одной сессии? "
        "Укажите каждого как «Фамилия Имя», через запятую. "
        "Мастера постараются учесть пожелание, но не могут его гарантировать.\n\n"
        "Если пожеланий нет, нажмите «Пропустить и записаться»."
    )
    assert "нажмите «пропустить и записаться»" in prompt.text.casefold()
    assert prompt.buttons[0] == Button(label="Пропустить и записаться", value="enlist:wish-play:skip")
    assert 1 <= len(prompt.buttons[0].value.encode("utf-8")) <= 64

    stale = await engine.handle(inbound(3, f"select:enlist:{event.event_id}", callback=True))
    assert stale.text == "Произошла ошибка, введите пожелания по соигрокам ещё раз:"
    assert stale.buttons[0].label == "Пропустить и записаться"
    assert not publisher.commands

    response = await engine.handle(inbound(4, "enlist:wish-play:skip", callback=True))
    assert response.deferred
    assert isinstance(publisher.commands[-1].payload, EnlistPayload)
    assert publisher.commands[-1].payload.wish_play == "Без пожеланий"


@pytest.mark.asyncio
async def test_signup_prompt_uses_the_current_bots_announcement_link_and_dated_game_button(
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    linked_event = event.model_copy(
        update={
            "game_date": date(2026, 11, 14),
            "telegram_post_url": "https://t.me/rolebot_news/42",
            "vk_post_url": "https://vk.com/wall-123_456",
        }
    )
    engine, users, _, _ = await engine_setup(disk_store, linked_event)

    telegram_games = await engine.handle(inbound(1, ENLIST))
    telegram_button = next(
        button for button in telegram_games.buttons if button.value == f"select:enlist:{event.event_id}"
    )
    telegram_prompt = await engine.handle(inbound(2, telegram_button.value, callback=True))

    assert telegram_button.label == "Лесной предел (14.11.26)"
    assert telegram_prompt.text.startswith(
        "Это меню записи на игру «Лесной предел» (14.11.26).\n\n"
        "Игра: «Лесной предел»\nДата: 14.11.26\n"
        "Пост об игре: https://t.me/rolebot_news/42\n\nЕсть ли игроки"
    )
    assert "https://vk.com/wall-123_456" not in telegram_prompt.text

    await users.save(
        VkUser(
            vk_id=7,
            full_name="Иван Иванов",
            crossplay=True,
            larp_experience=True,
            needs_pass=False,
        )
    )
    vk_prompt = await engine.handle(
        InboundMessage(
            identity=BotIdentity(platform=Platform.VK, platform_user_id=7),
            update_id="vk-signup-link",
            callback=f"select:enlist:{event.event_id}",
            peer_id=7,
        )
    )

    assert vk_prompt.text.startswith(
        "Это меню записи на игру «Лесной предел» (14.11.26).\n\n"
        "Игра: «Лесной предел»\nДата: 14.11.26\n"
        "Пост об игре: https://vk.com/wall-123_456\n\nЕсть ли игроки"
    )
    assert "https://t.me/rolebot_news/42" not in vk_prompt.text


@pytest.mark.asyncio
async def test_overlong_co_player_wish_is_rejected_without_leaving_the_prompt(
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    engine, users, publisher, _ = await engine_setup(disk_store, event)
    await engine.handle(inbound(1, ENLIST))
    prompt = await engine.handle(inbound(2, f"select:enlist:{event.event_id}", callback=True))

    rejected = await engine.handle(inbound(3, "А" * 2001))
    saved = await users.get(Platform.TELEGRAM, 1)

    assert rejected.text == INVALID_INPUT_RESPONSE
    assert rejected.buttons == prompt.buttons
    assert saved is not None and saved.dialog_state == "ENLIST_WISH_PLAY"
    assert publisher.commands == []


@pytest.mark.asyncio
async def test_single_registered_game_opens_wishes_menu_and_edits_co_player_wish(
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    engine, users, publisher, tables = await engine_setup(disk_store, event)
    key = engine.registrations.key(Platform.TELEGRAM, 1, event.event_id)
    await tables.enlist(
        event.event_id,
        operation_id="existing-enlist",
        participant_key=key,
        display_name="Иван Иванов",
        wish_play="Без пожеланий",
    )
    await tables.confirm(
        event.event_id,
        operation_id="existing-confirm",
        participant_key=key,
        character_wish="Doctor",
    )

    menu = await engine.handle(inbound(1, GAME_WISHES))
    prompt = await engine.handle(inbound(2, f"wishes:co-player:{event.event_id}", callback=True))
    accepted = await engine.handle(inbound(3, "Петров Пётр"))
    saved = await users.get(Platform.TELEGRAM, 1)

    assert menu.text == f"Пожелания по игре «{event.name}»"
    assert menu.buttons == [
        Button(label=CHARACTER_WISHES, value=f"wishes:character:{event.event_id}"),
        Button(label=CO_PLAYER_WISHES, value=f"wishes:co-player:{event.event_id}"),
    ]
    assert prompt.text == (
        "Есть ли игроки, с которыми вы хотели бы играть в одной сессии? "
        "Укажите каждого как «Фамилия Имя», через запятую. "
        "Мастера постараются учесть пожелание, но не могут его гарантировать.\n\n"
        "Если пожеланий нет, нажмите «Пропустить»."
    )
    assert prompt.buttons[0] == Button(label="Пропустить", value=CO_PLAYER_WISH_SKIP)
    assert accepted.deferred and accepted.command_enqueued
    assert saved is not None and saved.dialog_state == "IDLE"
    command = publisher.commands[-1]
    assert command.operation is Operation.UPDATE_CO_PLAYER_WISH
    assert isinstance(command.payload, CoPlayerWishPayload)
    assert command.payload.wish_play == "Петров Пётр"


@pytest.mark.asyncio
async def test_co_player_wish_edit_can_clear_wishes_with_skip(
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    engine, _, publisher, tables = await engine_setup(disk_store, event)
    key = engine.registrations.key(Platform.TELEGRAM, 1, event.event_id)
    await tables.enlist(
        event.event_id,
        operation_id="existing-enlist",
        participant_key=key,
        display_name="Иван Иванов",
        wish_play="Петров Пётр",
    )

    await engine.handle(inbound(1, GAME_WISHES))
    await engine.handle(inbound(2, f"wishes:co-player:{event.event_id}", callback=True))
    response = await engine.handle(inbound(3, CO_PLAYER_WISH_SKIP, callback=True))

    assert response.deferred
    command = publisher.commands[-1]
    assert command.operation is Operation.UPDATE_CO_PLAYER_WISH
    assert isinstance(command.payload, CoPlayerWishPayload)
    assert command.payload.wish_play == "Без пожеланий"


@pytest.mark.asyncio
@pytest.mark.parametrize("confirmed", [False, True])
async def test_active_registration_cannot_enlist_again(
    confirmed: bool,
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    engine, _, publisher, tables = await engine_setup(disk_store, event)
    key = engine.registrations.key(Platform.TELEGRAM, 1, event.event_id)
    await tables.enlist(
        event.event_id,
        operation_id="existing-enlist",
        participant_key=key,
        display_name="Иван Иванов",
        wish_play="Без пожеланий",
    )
    if confirmed:
        await tables.confirm(
            event.event_id,
            operation_id="existing-confirm",
            participant_key=key,
            character_wish="Doctor",
        )

    await engine.handle(inbound(1, ENLIST))
    rejected = await engine.handle(inbound(2, f"select:enlist:{event.event_id}", callback=True))

    assert rejected.text == f"Вы уже записаны на игру «{event.name}»."
    assert publisher.commands == []


@pytest.mark.asyncio
async def test_duplicate_update_does_not_enqueue_twice(disk_store: MemoryDiskStore, event: Event) -> None:
    engine, _, publisher, _ = await engine_setup(disk_store, event)
    await engine.handle(inbound(1, ENLIST))
    await engine.handle(inbound(2, f"select:enlist:{event.event_id}", callback=True))
    final = inbound(3, "Алиса")
    await engine.handle(final)
    duplicate = await engine.handle(final)
    assert duplicate.silent
    assert len(publisher.commands) == 1


@pytest.mark.asyncio
async def test_confirmation_is_first_character_wish_prompt(disk_store: MemoryDiskStore, event: Event) -> None:
    engine, _, publisher, tables = await engine_setup(disk_store, event)
    key = engine.registrations.key(Platform.TELEGRAM, 1, event.event_id)
    await tables.enlist(
        event.event_id,
        operation_id="existing-enlist",
        participant_key=key,
        display_name="Иван Иванов",
        wish_play="Алиса",
    )
    listing = await engine.handle(inbound(1, CONFIRM))
    assert any(button.value == f"select:confirm:{event.event_id}" for button in listing.buttons)
    selection = await engine.handle(inbound(2, f"select:confirm:{event.event_id}", callback=True))
    assert "пожелания" in selection.text.casefold()
    stale = await engine.handle(inbound(3, f"select:confirm:{event.event_id}", callback=True))
    assert stale.text == "Произошла ошибка, введите пожелания по персонажу ещё раз:"
    assert stale.buttons == selection.buttons
    assert not publisher.commands
    await engine.handle(inbound(4, "Doctor"))
    command = publisher.commands[-1]
    assert command.operation is Operation.CONFIRM
    assert command.reply_context.text_success == ""


@pytest.mark.asyncio
async def test_signup_wish_prompt_warns_about_another_registration_on_the_same_day(
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    game_date = date(2026, 11, 14)
    event.game_date = game_date
    other = event.model_copy(
        update={
            "event_id": "event-b1",
            "name": "Другая игра",
            "disk_resource_path": "disk:/larp-bot/events/event-b1-other.xlsx",
            "public_registration_url": "https://disk.example/public/other",
        }
    )
    engine, _, _, tables = await engine_setup(disk_store, event, other)
    other_key = engine.registrations.key(Platform.TELEGRAM, 1, other.event_id)
    await tables.enlist(
        other.event_id,
        operation_id="other-enlist",
        participant_key=other_key,
        display_name="Иван Иванов",
        wish_play="Без пожеланий",
    )

    prompt = await engine.handle(inbound(1, f"select:enlist:{event.event_id}", callback=True))

    assert prompt.text.startswith(
        f"Это меню записи на игру «{event.name}» (14.11.26).\n\n"
        f"Игра: «{event.name}»\n"
        "Дата: 14.11.26\n"
        "Пост об игре: ссылка пока не добавлена\n\n"
        "Важно: вы уже записаны на другую игру, которая проводится 14.11.26. "
        "Вы сможете подтвердить своё участие только в одной игре, когда решите, "
        "в какую именно хотите играть.\n\nЕсть ли игроки"
    )


@pytest.mark.asyncio
async def test_same_day_confirmation_requires_replacement_consent_before_character_wishes(
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    event.game_date = date(2026, 11, 14)
    other = event.model_copy(
        update={
            "event_id": "event-b1",
            "name": "Другая игра",
            "disk_resource_path": "disk:/larp-bot/events/event-b1-other.xlsx",
            "public_registration_url": "https://disk.example/public/other",
        }
    )
    engine, users, publisher, tables = await engine_setup(disk_store, event, other)
    target_key = engine.registrations.key(Platform.TELEGRAM, 1, event.event_id)
    other_key = engine.registrations.key(Platform.TELEGRAM, 1, other.event_id)
    for selected_event, key, operation_id in (
        (event, target_key, "target-enlist"),
        (other, other_key, "other-enlist"),
    ):
        await tables.enlist(
            selected_event.event_id,
            operation_id=operation_id,
            participant_key=key,
            display_name="Иван Иванов",
            wish_play="Без пожеланий",
        )
    await tables.confirm(
        other.event_id,
        operation_id="other-confirm",
        participant_key=other_key,
        character_wish="Врач",
    )

    replacement = await engine.handle(inbound(1, f"select:confirm:{event.event_id}", callback=True))

    assert replacement.text == (
        "Вы уже подтвердили своё участие в игре «Другая игра», которая проводится 14.11.26. "
        "Чтобы подтвердить своё участие в «Лесной предел» вам придётся отменить своё участие "
        "в «Другая игра». Вы уверены, что хотите это сделать?"
    )
    assert [button.label for button in replacement.buttons] == [
        "Да, я хочу участвовать в этой игре, а не в другой",
        "Нет, не хочу ничего менять",
    ]
    saved = await users.get(Platform.TELEGRAM, 1)
    assert saved is not None and saved.dialog_state == "CONFIRM_REPLACE"
    assert not publisher.commands

    wishes = await engine.handle(inbound(2, "confirm:replace:yes", callback=True))
    assert "пожелания по персонажу" in wishes.text.casefold()
    queued = await engine.handle(inbound(3, "Детектив"))

    assert queued.deferred
    command = publisher.commands[-1]
    assert command.operation is Operation.CONFIRM
    assert command.queue_group_id == "confirmation:telegram:1"
    assert command.payload == CharacterWishPayload(
        character_wish="Детектив",
        replaced_event_id=other.event_id,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "names",
    [
        ("Утренняя игра 12:00-13:00", "Дневная игра 13:00-15:00"),
        ("13.30 - 16.00 Первая игра", "16.30 - 19.00 Вторая игра"),
        ("16.30 - 19.00 Вторая игра", "13.30 - 16.00 Первая игра"),
        ("13:30 - 16:00 Первая игра", "16:30 - 19:00 Вторая игра"),
        ("13.30\u00a0–\u00a016.00 Первая игра", "16:30 — 19:00 Вторая игра"),
    ],
)
async def test_non_overlapping_same_day_confirmation_skips_replacement_consent(
    disk_store: MemoryDiskStore,
    event: Event,
    names: tuple[str, str],
) -> None:
    event.game_date = date(2026, 12, 5)
    event.name = names[0]
    other = event.model_copy(
        update={
            "event_id": "event-b1",
            "name": names[1],
            "disk_resource_path": "disk:/larp-bot/events/event-b1-other.xlsx",
            "public_registration_url": "https://disk.example/public/other",
        }
    )
    engine, users, publisher, tables = await engine_setup(disk_store, event, other)
    target_key = engine.registrations.key(Platform.TELEGRAM, 1, event.event_id)
    other_key = engine.registrations.key(Platform.TELEGRAM, 1, other.event_id)
    for selected_event, key, operation_id in (
        (event, target_key, "target-enlist"),
        (other, other_key, "other-enlist"),
    ):
        await tables.enlist(
            selected_event.event_id,
            operation_id=operation_id,
            participant_key=key,
            display_name="Иван Иванов",
            wish_play="Без пожеланий",
        )
    await tables.confirm(
        other.event_id,
        operation_id="other-confirm",
        participant_key=other_key,
        character_wish="Врач",
    )

    wishes = await engine.handle(inbound(1, f"select:confirm:{event.event_id}", callback=True))

    assert "пожелания по персонажу" in wishes.text.casefold()
    saved = await users.get(Platform.TELEGRAM, 1)
    assert saved is not None and saved.dialog_state == "CONFIRM_WISH"
    assert not publisher.commands

    queued = await engine.handle(inbound(2, "Детектив"))

    assert queued.deferred
    command = publisher.commands[-1]
    assert command.operation is Operation.CONFIRM
    assert command.payload == CharacterWishPayload(character_wish="Детектив")


@pytest.mark.asyncio
async def test_overlong_character_wish_is_rejected_without_confirming(
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    engine, users, publisher, tables = await engine_setup(disk_store, event)
    key = engine.registrations.key(Platform.TELEGRAM, 1, event.event_id)
    await tables.enlist(
        event.event_id,
        operation_id="existing-enlist",
        participant_key=key,
        display_name="Иван Иванов",
        wish_play="Без пожеланий",
    )
    await engine.handle(inbound(1, CONFIRM))
    prompt = await engine.handle(inbound(2, f"select:confirm:{event.event_id}", callback=True))

    rejected = await engine.handle(inbound(3, "А" * 3001))
    saved = await users.get(Platform.TELEGRAM, 1)

    assert rejected.text == INVALID_INPUT_RESPONSE
    assert rejected.buttons == prompt.buttons
    assert saved is not None and saved.dialog_state == "CONFIRM_WISH"
    assert publisher.commands == []


@pytest.mark.asyncio
async def test_start_always_resets_dialog_and_returns_main_menu(disk_store: MemoryDiskStore, event: Event) -> None:
    engine, users, publisher, _ = await engine_setup(disk_store, event)
    stale_button = Button(label="Устаревшая кнопка", value="stale:button")

    for update, state in enumerate(sorted(TEXT_DIALOG_FIELDS.keys() | BUTTON_DIALOG_STATES), start=1):
        user = await users.get(Platform.TELEGRAM, 1)
        assert user is not None
        user.dialog_state = state
        user.dialog_context = {"sentinel": state}
        user.last_bot_buttons = [stale_button]
        await users.save(user)

        message = inbound(update, "/start").model_copy(update={"has_unsupported_content": True})
        response = await engine.handle(message)
        saved = await users.get(Platform.TELEGRAM, 1)

        assert response.text == (
            "Привет! Этот бот поможет зарегистрироваться на кабинетные ролевые игры.\n\n"
            "Сначала заполните профиль и запишитесь на игру, даже если пока не уверены, что сможете прийти. "
            "У вас ещё будет время подтвердить или отменить участие — мы сообщим, когда откроется подтверждение."
        )
        assert [button.value for button in response.buttons] == [PROFILE, ENLIST, CONFIRM]
        assert saved is not None and saved.dialog_state == "IDLE"
        assert saved.dialog_context == {}

    assert not publisher.commands


@pytest.mark.asyncio
async def test_vk_start_messages_greet_new_users_and_begin_profiles(disk_store: MemoryDiskStore, event: Event) -> None:
    engine, users, publisher, _ = await engine_setup(disk_store, event)

    def vk(update: int, value: str, user_id: int) -> InboundMessage:
        return InboundMessage(
            identity=BotIdentity(platform=Platform.VK, platform_user_id=user_id),
            update_id=str(update),
            text=value,
            peer_id=user_id,
        )

    slash_start = await engine.handle(vk(1, "/start", 7))
    vk_start = await engine.handle(vk(2, "Начать", 8))
    slash_user = await users.get(Platform.VK, 7)
    vk_user = await users.get(Platform.VK, 8)

    assert vk_start == slash_start
    assert slash_start.text == (
        f"{WELCOME_TEXT}\n\nПеред записью на игру необходимо обязательно заполнить профиль.\n\n"
        f"{CYRILLIC_FULL_NAME_PROMPT}"
    )
    assert slash_user is not None and slash_user.dialog_state == "PROFILE_FULL_NAME_CYRILLIC"
    assert vk_user is not None and vk_user.dialog_state == "PROFILE_FULL_NAME_CYRILLIC"
    assert not publisher.commands


@pytest.mark.asyncio
@pytest.mark.parametrize("start_message", ["/start {token}", "Начать {token}"])
async def test_vk_start_messages_do_not_accept_game_parameters(
    start_message: str,
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    signup_token = "Lesnoi_predel_14_11_2026_A7z"
    linked_event = event.model_copy(update={"signup_token": signup_token})
    engine, users, publisher, _ = await engine_setup(disk_store, linked_event)
    await users.save(
        VkUser(
            vk_id=7,
            full_name="Иван Иванов",
            crossplay=True,
            larp_experience=True,
            needs_pass=False,
        )
    )

    response = await engine.handle(
        InboundMessage(
            identity=BotIdentity(platform=Platform.VK, platform_user_id=7),
            update_id="vk-start-with-parameter",
            text=start_message.format(token=signup_token),
            peer_id=7,
        )
    )
    saved = await users.get(Platform.VK, 7)

    assert response.text.startswith("Не удалось распознать команду.")
    assert saved is not None and saved.dialog_state == "IDLE"
    assert not publisher.commands


@pytest.mark.asyncio
async def test_button_dialog_states_reject_a_button_absent_from_the_last_bot_message(
    disk_store: MemoryDiskStore, event: Event
) -> None:
    engine, users, publisher, _ = await engine_setup(disk_store, event, admin=True)
    current_button = Button(label="Текущая кнопка", value="current:button")

    for update, state in enumerate(sorted(BUTTON_DIALOG_STATES), start=1):
        user = await users.get(Platform.TELEGRAM, 1)
        assert user is not None
        user.dialog_state = state
        user.dialog_context = {"sentinel": state}
        user.last_bot_buttons = [current_button]
        await users.save(user)

        response = await engine.handle(inbound(update, "stale:button", callback=True))
        saved = await users.get(Platform.TELEGRAM, 1)

        assert "кнопка устарела" in response.text.casefold()
        assert response.buttons == [current_button]
        assert saved is not None and saved.dialog_state == state
        assert saved.dialog_context == {"sentinel": state}

    assert not publisher.commands


@pytest.mark.parametrize("callback", [True, False])
async def test_text_dialog_fields_reject_confirmation_value_even_after_notification(
    disk_store: MemoryDiskStore, event: Event, callback: bool
) -> None:
    engine, users, publisher, _ = await engine_setup(disk_store, event, admin=True)
    event_id = "12345678-abcd-4321-abcd-123456789012"
    confirmation = Button(label="✅ Подтвердить участие", value=f"select:confirm:{event_id}")

    for update, (state, field) in enumerate(TEXT_DIALOG_FIELDS.items(), start=1):
        user = await users.get(Platform.TELEGRAM, 1)
        assert user is not None
        user.dialog_state = state
        user.dialog_context = {"event_id": event_id, "question_field": "text"}
        user.last_bot_buttons = [confirmation]
        await users.save(user)

        response = await engine.handle(inbound(update, confirmation.value, callback=callback))
        saved = await users.get(Platform.TELEGRAM, 1)

        assert response.text == f"Произошла ошибка, введите {field.name} ещё раз:"
        assert confirmation not in response.buttons
        assert saved is not None and saved.dialog_state == state
        assert saved.dialog_context == user.dialog_context

    assert not publisher.commands


@pytest.mark.asyncio
async def test_created_game_accepts_signup_but_does_not_offer_confirmation(
    disk_store: MemoryDiskStore, event: Event
) -> None:
    event.status = EventStatus.CREATED
    engine, _, publisher, tables = await engine_setup(disk_store, event)

    enlist_games = await engine.handle(inbound(1, ENLIST))
    assert any(button.value == f"select:enlist:{event.event_id}" for button in enlist_games.buttons)
    key = engine.registrations.key(Platform.TELEGRAM, 1, event.event_id)
    await tables.enlist(
        event.event_id,
        operation_id="existing-enlist",
        participant_key=key,
        display_name="Иван Иванов",
        wish_play="Алиса",
    )

    confirmation_games = await engine.handle(inbound(2, CONFIRM))
    assert confirmation_games.text == "Сейчас нет игр, доступных для подтверждения участия."
    assert not any(button.value == f"select:confirm:{event.event_id}" for button in confirmation_games.buttons)
    assert not publisher.commands


@pytest.mark.asyncio
async def test_confirmation_picker_filters_games_before_paginating(disk_store: MemoryDiskStore) -> None:
    base = datetime(2026, 1, 1, tzinfo=UTC)
    game_date = date(2026, 11, 14)
    events = [
        Event(
            event_id=f"event-{index:04d}",
            name=(
                f"Unavailable {index}"
                if index < PAGE_SIZE
                else f"Eligible {index - PAGE_SIZE}"
                if index < PAGE_SIZE + 3
                else "Already confirmed"
            ),
            game_date=game_date,
            disk_resource_path=f"disk:/larp-bot/events/event-{index:04d}/game.xlsx",
            public_registration_url=f"https://disk.example/{index}",
            status=EventStatus.CREATED if index < PAGE_SIZE else EventStatus.CONFIRMATION_OPEN,
            registrations_migrated_at=base,
            created_at=base + timedelta(seconds=index),
            updated_at=base + timedelta(seconds=index),
        )
        for index in range(PAGE_SIZE + 4)
    ]
    engine, _, _, registrations = await engine_setup(disk_store, *events)
    await registrations.import_missing(
        [
            Registration(
                event_id=candidate.event_id,
                participant_key=engine.registrations.key(Platform.TELEGRAM, 1, candidate.event_id),
                display_name="Иван Иванов",
                wish_play="Без пожеланий",
                attendance_status=(
                    AttendanceStatus.CANCELLED
                    if candidate is events[PAGE_SIZE - 1]
                    else AttendanceStatus.CONFIRMED
                    if candidate is events[-1]
                    else AttendanceStatus.WAITING
                ),
            )
            for candidate in events
        ]
    )

    response = await engine.handle(inbound(1, CONFIRM))
    game_buttons = [button for button in response.buttons if button.value.startswith("select:confirm:")]

    assert response.text == "✅ Выберите игру, участие в которой хотите подтвердить:"
    assert [button.label for button in game_buttons] == [
        "Eligible 0 (14.11.26)",
        "Eligible 1 (14.11.26)",
        "Eligible 2 (14.11.26)",
    ]
    assert PAGE_FORWARD not in {button.label for button in response.buttons}
    assert "Already confirmed" not in {button.label for button in response.buttons}


@pytest.mark.asyncio
async def test_game_archived_during_signup_is_not_enqueued(disk_store: MemoryDiskStore, event: Event) -> None:
    event.status = EventStatus.CREATED
    engine, _, publisher, _ = await engine_setup(disk_store, event)

    games = await engine.handle(inbound(1, ENLIST))
    assert any(button.value == f"select:enlist:{event.event_id}" for button in games.buttons)
    await engine.handle(inbound(2, f"select:enlist:{event.event_id}", callback=True))
    await engine.events.archive(event.event_id, datetime.now(UTC))

    rejected = await engine.handle(inbound(3, "enlist:wish-play:skip", callback=True))
    hidden = await engine.handle(inbound(4, ENLIST))
    stale = await engine.handle(inbound(5, f"select:enlist:{event.event_id}", callback=True))

    assert rejected.text == "Игра больше не активна; запись и изменение данных недоступны."
    assert not any(button.value == f"select:enlist:{event.event_id}" for button in hidden.buttons)
    assert stale.text == "Игра больше не активна; запись и изменение данных недоступны."
    assert publisher.commands == []


@pytest.mark.asyncio
async def test_game_archived_during_cancellation_is_not_enqueued(disk_store: MemoryDiskStore, event: Event) -> None:
    engine, _, publisher, tables = await engine_setup(disk_store, event)
    key = engine.registrations.key(Platform.TELEGRAM, 1, event.event_id)
    await tables.enlist(
        event.event_id,
        operation_id="existing-enlist",
        participant_key=key,
        display_name="Иван Иванов",
        wish_play="Алиса",
    )

    games = await engine.handle(inbound(1, CANCEL))
    assert any(button.value == f"select:cancel:{event.event_id}" for button in games.buttons)
    await engine.handle(inbound(2, f"select:cancel:{event.event_id}", callback=True))
    await engine.events.archive(event.event_id, datetime.now(UTC))

    rejected = await engine.handle(inbound(3, "cancel:yes", callback=True))
    hidden = await engine.handle(inbound(4, CANCEL))
    stale = await engine.handle(inbound(5, f"select:cancel:{event.event_id}", callback=True))

    assert rejected.text == "Игра больше не активна; запись и изменение данных недоступны."
    assert not any(button.value == f"select:cancel:{event.event_id}" for button in hidden.buttons)
    assert hidden.text == "Сейчас нет игр, доступных для отмены участия."
    assert hidden.buttons == [Button(label=MAIN_MENU_LABEL, value="Отмена")]
    assert stale.text == "Игра больше не активна; запись и изменение данных недоступны."
    assert publisher.commands == []


@pytest.mark.asyncio
async def test_closed_game_still_offers_and_accepts_cancellation(disk_store: MemoryDiskStore, event: Event) -> None:
    engine, _, publisher, tables = await engine_setup(disk_store, event)
    key = engine.registrations.key(Platform.TELEGRAM, 1, event.event_id)
    await tables.enlist(
        event.event_id,
        operation_id="existing-enlist",
        participant_key=key,
        display_name="Иван Иванов",
        wish_play="Алиса",
    )

    games = await engine.handle(inbound(1, CANCEL))
    assert any(button.value == f"select:cancel:{event.event_id}" for button in games.buttons)
    await engine.handle(inbound(2, f"select:cancel:{event.event_id}", callback=True))
    await engine.events.set_status(event.event_id, EventStatus.CLOSED)

    accepted = await engine.handle(inbound(3, "cancel:yes", callback=True))
    still_visible = await engine.handle(inbound(4, CANCEL))
    selected_again = await engine.handle(inbound(5, f"select:cancel:{event.event_id}", callback=True))

    assert accepted.text == "⏳ Отмена принята в обработку."
    assert accepted.deferred and accepted.command_enqueued
    assert any(button.value == f"select:cancel:{event.event_id}" for button in still_visible.buttons)
    assert "Вы уверены, что хотите отменить участие" in selected_again.text
    assert [command.operation for command in publisher.commands] == [Operation.CANCEL]


@pytest.mark.asyncio
async def test_cancellation_picker_shows_only_registered_closed_game_without_pagination(
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    base = datetime(2026, 1, 1, tzinfo=UTC)
    event.status = EventStatus.CLOSED
    event.registrations_migrated_at = base
    event.created_at = base
    unrelated_open_events = [
        event.model_copy(
            update={
                "event_id": f"unrelated-{index}",
                "name": f"Unrelated {index}",
                "status": EventStatus.CREATED,
                "registrations_migrated_at": base,
                "created_at": base + timedelta(seconds=index + 1),
                "updated_at": base + timedelta(seconds=index + 1),
            }
        )
        for index in range(PAGE_SIZE + 1)
    ]
    engine, _, _, registrations = await engine_setup(disk_store, event, *unrelated_open_events)
    await registrations.import_missing(
        [
            Registration(
                event_id=event.event_id,
                participant_key=engine.registrations.key(Platform.TELEGRAM, 1, event.event_id),
                display_name="Иван Иванов",
                wish_play="Без пожеланий",
            )
        ]
    )

    response = await engine.handle(inbound(1, CANCEL))

    assert response.text == "❌ Выберите игру, участие в которой хотите отменить:"
    assert response.buttons == [
        Button(label=event.name, value=f"select:cancel:{event.event_id}"),
        Button(label=MAIN_MENU_LABEL, value="Отмена"),
    ]


@pytest.mark.asyncio
async def test_archived_game_does_not_offer_or_open_character_wish_editing(
    disk_store: MemoryDiskStore, event: Event
) -> None:
    engine, _, publisher, tables = await engine_setup(disk_store, event)
    key = engine.registrations.key(Platform.TELEGRAM, 1, event.event_id)
    await tables.enlist(
        event.event_id,
        operation_id="existing-enlist",
        participant_key=key,
        display_name="Иван Иванов",
        wish_play="Алиса",
    )
    await tables.confirm(
        event.event_id,
        operation_id="existing-confirm",
        participant_key=key,
        character_wish="Doctor",
    )
    await engine.events.archive(event.event_id, datetime.now(UTC))

    games = await engine.handle(inbound(1, GAME_WISHES))
    stale = await engine.handle(inbound(2, f"select:character:{event.event_id}", callback=True))

    assert not any(button.value == f"select:character:{event.event_id}" for button in games.buttons)
    assert games.text == "Нет игр, на которые вы записаны."
    assert stale.text == "Игра больше не активна; запись и изменение данных недоступны."
    assert publisher.commands == []


@pytest.mark.asyncio
async def test_game_archived_during_character_wish_edit_is_not_enqueued(
    disk_store: MemoryDiskStore, event: Event
) -> None:
    engine, _, publisher, tables = await engine_setup(disk_store, event)
    key = engine.registrations.key(Platform.TELEGRAM, 1, event.event_id)
    await tables.enlist(
        event.event_id,
        operation_id="existing-enlist",
        participant_key=key,
        display_name="Иван Иванов",
        wish_play="Алиса",
    )
    await tables.confirm(
        event.event_id,
        operation_id="existing-confirm",
        participant_key=key,
        character_wish="Doctor",
    )

    await engine.handle(inbound(1, GAME_WISHES))
    await engine.handle(inbound(2, f"wishes:character:{event.event_id}", callback=True))
    await engine.events.archive(event.event_id, datetime.now(UTC))

    rejected = await engine.handle(inbound(3, "Medic"))

    assert rejected.text == "Игра больше не активна; запись и изменение данных недоступны."
    assert publisher.commands == []


@pytest.mark.asyncio
async def test_cancelled_registration_must_reenlist_before_confirmation(
    disk_store: MemoryDiskStore, event: Event
) -> None:
    engine, _, publisher, tables = await engine_setup(disk_store, event)
    key = engine.registrations.key(Platform.TELEGRAM, 1, event.event_id)
    await tables.enlist(
        event.event_id,
        operation_id="existing-enlist",
        participant_key=key,
        display_name="Иван",
        wish_play="A",
    )
    await tables.confirm(event.event_id, operation_id="confirm", participant_key=key, character_wish="Doctor")
    await tables.cancel(event.event_id, operation_id="cancel", participant_key=key)
    listing = await engine.handle(inbound(1, CONFIRM))
    selected = await engine.handle(inbound(2, f"select:confirm:{event.event_id}", callback=True))

    assert not any(button.value == f"select:confirm:{event.event_id}" for button in listing.buttons)
    assert "сначала запишитесь на игру снова" in listing.text.casefold()
    assert selected.text == "Сначала снова запишитесь на эту игру."
    assert publisher.commands == []


@pytest.mark.asyncio
async def test_vk_uses_same_profile_and_registration_engine(disk_store: MemoryDiskStore, event: Event) -> None:
    users = MemoryUserRepository()
    events = MemoryEventRepository([event])
    tables = MemoryRegistrationRepository()
    showcase = YandexDiskShowcaseRepository(disk_store)
    await showcase.create_event_workbook(event.disk_resource_path)
    catalog = RegistrationCatalog(events, tables, showcase)
    publisher = MemoryCommandPublisher()
    engine = ConversationEngine(
        users,
        events,
        RegistrationService(events, catalog, publisher, "secret"),
        EventAdministrationService(events, showcase, catalog, users, "secret"),
        StaticAdminProvider(vk_ids={7}),
    )

    def vk(update: int, value: str, *, callback: bool = False) -> InboundMessage:
        return InboundMessage(
            identity=BotIdentity(platform=Platform.VK, platform_user_id=7),
            update_id=str(update),
            text="" if callback else value,
            callback=value if callback else None,
            peer_id=7,
        )

    for update, value in enumerate((PROFILE, "Иванов Иван", "Нет", "Пропустить", "Да"), start=1):
        await engine.handle(vk(update, value))
    profile = await users.get(Platform.VK, 7)
    assert isinstance(profile, VkUser)
    assert profile.profile_complete and profile.telegram_handle is None
    assert profile.full_name == "Иванов Иван"

    await engine.handle(vk(10, ENLIST))
    await engine.handle(vk(11, f"select:enlist:{event.event_id}", callback=True))
    await engine.handle(vk(12, "Алиса"))
    enlist = publisher.commands[-1]
    assert enlist.operation is Operation.ENLIST
    assert isinstance(enlist.payload, EnlistPayload)
    assert enlist.participant_key is not None
    assert enlist.payload.vk_profile == "https://vk.com/id7"
    assert enlist.payload.telegram_profile is None
    await tables.enlist(
        event.event_id,
        operation_id=enlist.operation_id,
        participant_key=enlist.participant_key,
        display_name=enlist.payload.display_name,
        wish_play=enlist.payload.wish_play,
        larp_experience=enlist.payload.larp_experience,
        crossplay=enlist.payload.crossplay,
    )
    await engine.handle(vk(14, CONFIRM))
    prompt = await engine.handle(vk(15, f"select:confirm:{event.event_id}", callback=True))
    assert "пожелания" in prompt.text.casefold()
    assert "символ" not in prompt.text.casefold()
    stale = await engine.handle(vk(16, f"select:confirm:{event.event_id}", callback=True))
    assert stale.text == "Произошла ошибка, введите пожелания по персонажу ещё раз:"
    assert stale.buttons == prompt.buttons
    assert [command.operation for command in publisher.commands] == [Operation.SYNC_PROFILE, Operation.ENLIST]
    await engine.handle(vk(17, "Doctor"))
    confirmation = publisher.commands[-1]
    assert confirmation.operation is Operation.CONFIRM
    assert confirmation.participant_key is not None
    assert hasattr(confirmation.payload, "character_wish")
    await tables.confirm(
        event.event_id,
        operation_id=confirmation.operation_id,
        participant_key=confirmation.participant_key,
        character_wish=confirmation.payload.character_wish,
    )

    await engine.handle(vk(18, GAME_WISHES))
    edit_prompt = await engine.handle(vk(19, f"wishes:character:{event.event_id}", callback=True))
    assert "Отправьте новый вариант" in edit_prompt.text
    assert "символ" not in edit_prompt.text.casefold()
    await engine.handle(vk(20, "Medic"))
    assert publisher.commands[-1].operation is Operation.UPDATE_CHARACTER_WISH

    menu = await engine.handle(vk(21, ADMIN))
    assert "Администрирование" in menu.text


@pytest.mark.parametrize(
    ("telegram_profile", "expected_handle"),
    [
        ("@moscowkudesnik", "@moscowkudesnik"),
        ("moscowkudesnik", "@moscowkudesnik"),
        ("t.me/moscowkudesnik", "@moscowkudesnik"),
        ("https://t.me/moscowkudesnik", "@moscowkudesnik"),
    ],
)
@pytest.mark.asyncio
async def test_vk_profile_parses_telegram_reference(
    disk_store: MemoryDiskStore,
    event: Event,
    telegram_profile: str,
    expected_handle: str | None,
) -> None:
    engine, users, _, _ = await engine_setup(disk_store, event)

    def vk(update: int, value: str) -> InboundMessage:
        return InboundMessage(
            identity=BotIdentity(platform=Platform.VK, platform_user_id=7),
            update_id=str(update),
            text=value,
            peer_id=7,
        )

    responses = []
    for update, value in enumerate(
        (PROFILE, "Иванов Иван", "Нет", telegram_profile, "Да"),
        start=1,
    ):
        responses.append(await engine.handle(vk(update, value)))

    profile = await users.get(Platform.VK, 7)
    assert responses[3].text == "Готовы ли вы играть за персонажа противоположного пола?"
    assert isinstance(profile, VkUser)
    assert profile.profile_complete
    assert profile.telegram_handle == expected_handle


@pytest.mark.asyncio
async def test_vk_profile_retries_malformed_telegram_reference_with_skip_option(
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    engine, users, _, _ = await engine_setup(disk_store, event)

    def vk(update: int, value: str, *, callback: bool = False) -> InboundMessage:
        return InboundMessage(
            identity=BotIdentity(platform=Platform.VK, platform_user_id=7),
            update_id=str(update),
            text="" if callback else value,
            callback=value if callback else None,
            peer_id=7,
        )

    await engine.handle(vk(1, PROFILE))
    await engine.handle(vk(2, "Иванов Иван"))
    await engine.handle(vk(3, "Нет"))
    rejected = await engine.handle(vk(4, "not a telegram profile"))
    pending = await users.get(Platform.VK, 7)

    assert rejected.text == "Не удалось разобрать профиль Telegram. Попробуйте ещё раз"
    assert [button.label for button in rejected.buttons] == ["Пропустить", MAIN_MENU_LABEL]
    assert pending is not None and pending.dialog_state == "PROFILE_CONTACT"

    await engine.handle(vk(5, "Пропустить", callback=True))
    await engine.handle(vk(6, "Да"))
    profile = await users.get(Platform.VK, 7)
    assert isinstance(profile, VkUser) and profile.profile_complete
    assert profile.telegram_handle is None


@pytest.mark.asyncio
async def test_telegram_identity_handle_is_refreshed_from_each_update(
    disk_store: MemoryDiskStore, event: Event
) -> None:
    engine, users, _, _ = await engine_setup(disk_store, event)

    await engine.handle(inbound(1, "/start", user_id=2, telegram_username="Current_Name"))

    user = await users.get(Platform.TELEGRAM, 2)
    assert isinstance(user, TelegramUser)
    assert user.telegram_handle == "@current_name"


@pytest.mark.asyncio
async def test_waiting_blank_character_menu_routes_to_confirmation(disk_store: MemoryDiskStore, event: Event) -> None:
    engine, _, _, tables = await engine_setup(disk_store, event)
    key = engine.registrations.key(Platform.TELEGRAM, 1, event.event_id)
    await tables.enlist(
        event.event_id,
        operation_id="existing-enlist",
        participant_key=key,
        display_name="Иван",
        wish_play="A",
    )
    await engine.handle(inbound(1, GAME_WISHES))
    response = await engine.handle(inbound(2, f"wishes:character:{event.event_id}", callback=True))
    assert CONFIRM in response.text


@pytest.mark.asyncio
async def test_incomplete_profile_cannot_enlist(disk_store: MemoryDiskStore, event: Event) -> None:
    users = MemoryUserRepository()
    events = MemoryEventRepository([event])
    tables = MemoryRegistrationRepository()
    showcase = YandexDiskShowcaseRepository(disk_store)
    catalog = RegistrationCatalog(events, tables, showcase)
    publisher = MemoryCommandPublisher()
    engine = ConversationEngine(
        users,
        events,
        RegistrationService(events, catalog, publisher, "secret"),
        EventAdministrationService(events, showcase, catalog, users, "secret"),
        StaticAdminProvider(),
    )
    response = await engine.handle(inbound(1, ENLIST))
    assert "Сначала заполните профиль" in response.text
    assert response.buttons[0].value == PROFILE

    forged = await engine.handle(inbound(2, f"select:enlist:{event.event_id}", callback=True))
    assert "полностью заполните профиль" in forged.text
    assert not publisher.commands


@pytest.mark.asyncio
async def test_profile_validates_email_before_advancing_to_next_question(
    disk_store: MemoryDiskStore, event: Event
) -> None:
    engine, users, _, _ = await engine_setup(disk_store, event)
    user_id = 2
    answers = (
        PROFILE,
        "Иванов Иван Иванович",
        "Да",
        "Да",
        "+7 999 123-45-67",
    )
    for update, answer in enumerate(answers, start=1):
        await engine.handle(inbound(update, answer, user_id=user_id))

    invalid = await engine.handle(inbound(6, "not-an-email", user_id=user_id))

    assert "Некорректный email" in invalid.text
    pending = await users.get(Platform.TELEGRAM, user_id)
    assert pending is not None
    assert pending.dialog_state == "PROFILE_PASS_EMAIL_ADDRESS"
    assert "email" not in pending.dialog_context

    contact_prompt = await engine.handle(inbound(7, "player@example.com", user_id=user_id))
    await engine.handle(inbound(8, "https://vk.com/id2", user_id=user_id))
    saved = await engine.handle(inbound(9, "Да", user_id=user_id))
    profile = await users.get(Platform.TELEGRAM, user_id)
    assert "страницу VK" in contact_prompt.text
    assert "Профиль успешно заполнен" in saved.text
    assert profile is not None and profile.pass_details is not None
    assert profile.pass_details.email == "player@example.com"
    assert profile.pass_details.mobile_phone == "+7 999 123-45-67"
    assert profile.pass_details.foreigner is False
    assert profile.pass_details.surname_latin is None
    assert profile.full_name == "Иванов Иван"


@pytest.mark.asyncio
async def test_profile_collects_one_cyrillic_full_name_and_keeps_hyphenated_parts(
    disk_store: MemoryDiskStore, event: Event
) -> None:
    engine, users, _, _ = await engine_setup(disk_store, event)

    full_name_prompt = await engine.handle(inbound(1, PROFILE, user_id=2))
    invalid_full_name = await engine.handle(inbound(2, "Smith John", user_id=2))
    pass_prompt = await engine.handle(inbound(3, "  Семёнова-Звенигородская   Ева-Лотта Ильинична ", user_id=2))
    contact_prompt = await engine.handle(inbound(4, "Нет", user_id=2))
    for update, answer in enumerate(("https://vk.com/id2", "Нет"), start=5):
        saved = await engine.handle(inbound(update, answer, user_id=2))

    profile = await users.get(Platform.TELEGRAM, 2)
    assert full_name_prompt.text == (
        "Перед записью на игру необходимо обязательно заполнить профиль.\n\n"
        "Введите ФИО кириллицей (фамилию имя, если отчества нету):"
    )
    assert [button.value for button in full_name_prompt.buttons] == ["Отмена"]
    assert invalid_full_name.text == "Введите ФИО кириллицей, либо фамилию имя, если отчества нету"
    assert [button.value for button in invalid_full_name.buttons] == ["Отмена"]
    assert pass_prompt.text == f"Нужен ли вам пропуск для входа на место проведения игры ({VENUE_ADDRESS})?"
    assert "страницу VK" in contact_prompt.text
    assert "Профиль успешно заполнен" in saved.text
    assert profile is not None
    assert profile.full_name == "Семёнова-Звенигородская Ева-Лотта"
    assert profile.larp_experience is None
    assert profile.needs_pass is False and profile.pass_details is None


@pytest.mark.asyncio
async def test_profile_completion_shows_confirmation_before_main_menu(
    disk_store: MemoryDiskStore, event: Event
) -> None:
    engine, _, _, _ = await engine_setup(disk_store, event)
    responses = []
    for update, answer in enumerate(
        (PROFILE, "Иванов Иван", "Нет", "https://vk.com/id2", "Нет"),
        start=1,
    ):
        responses.append(await engine.handle(inbound(update, answer, user_id=2)))

    completed = responses[-1]
    assert completed.text == "✅ Профиль успешно заполнен."
    assert all(NICKNAME_PROMPT not in response.text for response in responses)
    assert completed.buttons == [Button(label=MAIN_MENU_LABEL, value=MAIN_MENU)]
    assert not completed.deferred and not completed.command_enqueued

    menu = await engine.handle(inbound(6, MAIN_MENU, callback=True, user_id=2))
    assert [button.value for button in menu.buttons] == [PROFILE, ENLIST, CONFIRM]


@pytest.mark.asyncio
async def test_profile_completion_queues_experience_lookup_without_asking_the_player(
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    engine, users, publisher, _ = await engine_setup(disk_store, event)
    responses = []
    for update, answer in enumerate(
        (PROFILE, "Иванов Иван", "Нет", "https://vk.com/id2", "Нет"),
        start=1,
    ):
        responses.append(await engine.handle(inbound(update, answer, user_id=2)))

    profile = await users.get(Platform.TELEGRAM, 2)
    shown = await engine.handle(inbound(6, PROFILE, user_id=2))

    assert "Профиль успешно заполнен" in responses[-1].text
    assert all("Играли ли вы" not in response.text for response in responses)
    assert profile is not None and profile.larp_experience is None
    assert len(publisher.commands) == 1
    sync = publisher.commands[0]
    assert sync.operation is Operation.SYNC_PROFILE
    assert sync.event_id == "profile:telegram:2"
    assert sync.payload == ProfileSyncPayload(names=["Иванов Иван"])
    assert "Опыт LARP" not in shown.text
    assert "Кросспол:" in shown.text
    assert "Кроссплей:" not in shown.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("admin", "gamemaster", "expected_status"),
    [
        (False, False, "Игрок"),
        (False, True, "Модератор"),
        (True, True, "Администратор"),
    ],
)
async def test_profile_shows_bot_user_status_with_admin_precedence(
    disk_store: MemoryDiskStore,
    event: Event,
    *,
    admin: bool,
    gamemaster: bool,
    expected_status: str,
) -> None:
    engine, _, _, _ = await engine_setup(
        disk_store,
        event,
        admin=admin,
        gamemaster=gamemaster,
    )

    shown = await engine.handle(inbound(1, PROFILE))

    assert f"Статус: {expected_status}" in shown.text


@pytest.mark.asyncio
async def test_profile_shows_persisted_moderator_status(
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    engine, users, _, _ = await engine_setup(disk_store, event)
    moderator = await users.get(Platform.TELEGRAM, 1)
    assert moderator is not None
    moderator.is_gamemaster = True
    await users.save(moderator)

    shown = await engine.handle(inbound(1, PROFILE))

    assert "Статус: Модератор" in shown.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("role", "label"),
    [
        (PrivilegedRole.GAMEMASTER_VIEWER, "Модератор-наблюдатель"),
        (PrivilegedRole.PASS_MANAGER, "Менеджер пропусков"),
    ],
)
async def test_profile_shows_higher_privileged_role(
    disk_store: MemoryDiskStore,
    event: Event,
    role: PrivilegedRole,
    label: str,
) -> None:
    engine, _, _, _ = await engine_setup(disk_store, event, privileged_role=role)

    shown = await engine.handle(inbound(1, PROFILE))

    assert f"Статус: {label}" in shown.text


@pytest.mark.asyncio
async def test_completed_profile_display_and_edit_menu_include_pass_fields(
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    engine, users, _, _ = await engine_setup(disk_store, event)
    user = await users.get(Platform.TELEGRAM, 1)
    assert isinstance(user, TelegramUser)
    user.needs_pass = True
    user.pass_details = PassDetails(
        surname_cyrillic="Иванов",
        name_cyrillic="Иван",
        patronym_cyrillic="Иванович",
        foreigner=True,
        surname_latin="Ivanov",
        name_latin="Ivan",
        patronym_latin="Ivanovich",
        mobile_phone="+7 999 123-45-67",
        email="player@example.com",
    )
    await users.save(user)

    shown = await engine.handle(inbound(1, PROFILE))

    assert "ФИО: Иванов Иван Иванович" in shown.text
    assert "Номер телефона: +7 999 123-45-67" in shown.text
    assert "Email: player@example.com" in shown.text
    assert "Российское гражданство: Нет" in shown.text
    assert "ФИО латиницей: Ivanov Ivan Ivanovich" in shown.text
    assert [button.label for button in shown.buttons] == [MAIN_MENU_LABEL, EDIT_PROFILE]

    menu = await engine.handle(inbound(2, "profile:menu", callback=True))

    assert [button.label for button in menu.buttons] == [
        REFILL_PROFILE,
        "ФИО",
        "Никнейм",
        "Профиль ВКонтакте",
        "Кросспол",
        "Пропуск",
        "Номер телефона",
        "Email",
        "Гражданство",
        "ФИО латиницей",
        BACK,
    ]


@pytest.mark.asyncio
async def test_nickname_is_a_separate_one_step_profile_edit_and_can_be_removed(
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    engine, users, publisher, _ = await engine_setup(disk_store, event)

    menu = await engine.handle(inbound(1, "profile:menu", callback=True))
    prompt = await engine.handle(inbound(2, "profile:field:nickname", callback=True))
    changed = await engine.handle(inbound(3, "  Серый Волк  "))
    saved = await users.get(Platform.TELEGRAM, 1)

    assert "Никнейм" in [button.label for button in menu.buttons]
    assert prompt.text == NICKNAME_PROMPT
    assert [button.label for button in prompt.buttons] == ["Отмена"]
    assert saved is not None and saved.nickname == "Серый Волк"
    assert "Никнейм: Серый Волк" in changed.text
    assert [command.operation for command in publisher.commands] == [Operation.SYNC_PROFILE]

    await engine.handle(inbound(4, "profile:menu", callback=True))
    remove_prompt = await engine.handle(inbound(5, "profile:field:nickname", callback=True))
    removed = await engine.handle(inbound(6, "profile:nickname:clear", callback=True))
    saved = await users.get(Platform.TELEGRAM, 1)

    assert [button.label for button in remove_prompt.buttons] == [REMOVE_NICKNAME, "Отмена"]
    assert saved is not None and saved.nickname is None
    assert "Никнейм: не указан" in removed.text
    assert [command.operation for command in publisher.commands] == [Operation.SYNC_PROFILE, Operation.SYNC_PROFILE]


async def test_confirmation_notification_during_nickname_edit_leaves_the_field_open(
    disk_store: MemoryDiskStore, event: Event
) -> None:
    engine, users, publisher, _ = await engine_setup(disk_store, event)
    await engine.handle(inbound(1, "profile:menu", callback=True))
    prompt = await engine.handle(inbound(2, "profile:field:nickname", callback=True))
    confirmation = Button(label="✅ Подтвердить участие", value="select:confirm:12345678-abcd-4321-abcd-123456789012")
    await users.claim_delivery(Platform.TELEGRAM, 1, "notification", [confirmation])

    response = await engine.handle(inbound(3, confirmation.value, callback=True))

    assert response.text == "Произошла ошибка, введите никнейм ещё раз:"
    assert response.buttons == prompt.buttons
    assert not publisher.commands

    await engine.handle(inbound(4, "Пётр: Странник"))
    saved = await users.get(Platform.TELEGRAM, 1)
    assert saved is not None and saved.nickname == "Пётр: Странник"
    assert [command.operation for command in publisher.commands] == [Operation.SYNC_PROFILE]


@pytest.mark.asyncio
async def test_vk_profile_edit_menu_names_telegram_contact(disk_store: MemoryDiskStore, event: Event) -> None:
    engine, users, _, _ = await engine_setup(disk_store, event)
    await users.save(
        VkUser(
            vk_id=7,
            full_name="Иванов Иван",
            telegram_handle="@player_ivan",
            crossplay=False,
            needs_pass=False,
        )
    )

    def vk(update: int, value: str) -> InboundMessage:
        return InboundMessage(
            identity=BotIdentity(platform=Platform.VK, platform_user_id=7),
            update_id=str(update),
            callback=value,
            peer_id=7,
        )

    shown = await engine.handle(vk(1, PROFILE))
    menu = await engine.handle(vk(2, "profile:menu"))

    assert "Профиль Telegram: @player_ivan" in shown.text
    assert "Профиль Telegram" in [button.label for button in menu.buttons]
    assert "Номер телефона" not in [button.label for button in menu.buttons]


@pytest.mark.asyncio
async def test_pass_edit_clears_details_when_pass_is_no_longer_needed(
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    engine, users, publisher, _ = await engine_setup(disk_store, event)
    user = await users.get(Platform.TELEGRAM, 1)
    assert isinstance(user, TelegramUser)
    user.needs_pass = True
    user.pass_details = PassDetails(
        surname_cyrillic="Иванов",
        name_cyrillic="Иван",
        patronym_cyrillic="-",
        foreigner=False,
        mobile_phone="+7 999 123-45-67",
        email="player@example.com",
    )
    await users.save(user)

    await engine.handle(inbound(1, "profile:field:pass", callback=True))
    changed = await engine.handle(inbound(2, "Нет", callback=True))
    saved = await users.get(Platform.TELEGRAM, 1)

    assert saved is not None and saved.needs_pass is False and saved.pass_details is None
    assert changed.text.startswith(f"{PROFILE_EDITED}\n\nПрофиль\n")
    assert "Email:" not in changed.text
    assert [button.label for button in changed.buttons] == [MAIN_MENU_LABEL, EDIT_PROFILE]
    assert [command.operation for command in publisher.commands] == [Operation.SYNC_PROFILE]


@pytest.mark.asyncio
async def test_enabling_pass_collects_every_required_field_before_saving(
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    engine, users, publisher, _ = await engine_setup(disk_store, event)

    await engine.handle(inbound(1, "profile:field:pass", callback=True))
    citizenship = await engine.handle(inbound(2, "Да", callback=True))
    latin_name = await engine.handle(inbound(3, "Нет", callback=True))
    phone = await engine.handle(inbound(4, "Ivanov Ivan"))
    email = await engine.handle(inbound(5, "+44 7700 900123"))
    changed = await engine.handle(inbound(6, "ivan@example.com"))
    saved = await users.get(Platform.TELEGRAM, 1)

    assert citizenship.text == "Есть ли у вас российское гражданство?"
    assert latin_name.text == LATIN_FULL_NAME_PROMPT
    assert phone.text == PHONE_PROMPT
    assert email.text == EMAIL_PROMPT
    assert saved is not None and saved.needs_pass is True and saved.pass_details is not None
    assert saved.pass_details.model_dump() == {
        "surname_cyrillic": "Иван",
        "name_cyrillic": "Иванов",
        "patronym_cyrillic": "-",
        "foreigner": True,
        "surname_latin": "Ivanov",
        "name_latin": "Ivan",
        "patronym_latin": "-",
        "mobile_phone": "+44 7700 900123",
        "email": "ivan@example.com",
    }
    assert changed.text.startswith(f"{PROFILE_EDITED}\n\nПрофиль\n")
    assert len(publisher.commands) == 1


@pytest.mark.asyncio
async def test_each_profile_field_can_be_edited_independently(
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    engine, users, publisher, _ = await engine_setup(disk_store, event)
    user = await users.get(Platform.TELEGRAM, 1)
    assert isinstance(user, TelegramUser)
    user.needs_pass = True
    user.pass_details = PassDetails(
        surname_cyrillic="Иван",
        name_cyrillic="Иванов",
        patronym_cyrillic="Иванович",
        foreigner=True,
        surname_latin="Ivan",
        name_latin="Ivanov",
        patronym_latin="Ivanovich",
        mobile_phone="+7 999 123-45-67",
        email="old@example.com",
    )
    await users.save(user)
    update = 0

    async def edit(field: str, answer: str) -> BotResponse:
        nonlocal update
        update += 1
        await engine.handle(inbound(update, "profile:menu", callback=True))
        update += 1
        await engine.handle(inbound(update, f"profile:field:{field}", callback=True))
        update += 1
        response = await engine.handle(inbound(update, answer))
        assert response.text.startswith(f"{PROFILE_EDITED}\n\nПрофиль\n")
        assert [button.label for button in response.buttons] == [MAIN_MENU_LABEL, EDIT_PROFILE]
        return response

    await edit("name", "Петров Пётр Петрович")
    await edit("contact", "https://vk.com/new-profile")
    await edit("crossplay", "Нет")
    await edit("phone", "+44 7700 900123")
    await edit("email", "new@example.com")
    latin_response = await edit("latin-name", "Petrov Petr Petrovich")
    citizenship_response = await edit("citizenship", "Да")
    saved = await users.get(Platform.TELEGRAM, 1)

    assert "ФИО латиницей: Petrov Petr Petrovich" in latin_response.text
    assert "ФИО латиницей:" not in citizenship_response.text
    assert isinstance(saved, TelegramUser) and saved.pass_details is not None
    assert saved.full_name == "Петров Пётр"
    assert saved.vk_url == "https://vk.com/new-profile"
    assert saved.crossplay is False
    assert saved.pass_details.model_dump() == {
        "surname_cyrillic": "Петров",
        "name_cyrillic": "Пётр",
        "patronym_cyrillic": "Петрович",
        "foreigner": False,
        "surname_latin": None,
        "name_latin": None,
        "patronym_latin": None,
        "mobile_phone": "+44 7700 900123",
        "email": "new@example.com",
    }
    assert len(publisher.commands) == 7


@pytest.mark.asyncio
async def test_cancelling_profile_field_edit_reshows_unchanged_profile(
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    engine, users, publisher, _ = await engine_setup(disk_store, event)

    prompt = await engine.handle(inbound(1, "profile:field:crossplay", callback=True))
    cancelled = await engine.handle(inbound(2, "Отмена", callback=True))
    saved = await users.get(Platform.TELEGRAM, 1)

    assert saved is not None and saved.crossplay is True
    assert prompt.buttons[-1].label == "Отмена"
    assert cancelled.text.startswith(f"{PROFILE_EDITED}\n\nПрофиль\n")
    assert "Кросспол: Да" in cancelled.text
    assert [button.label for button in cancelled.buttons] == [MAIN_MENU_LABEL, EDIT_PROFILE]
    assert publisher.commands == []

    await engine.handle(inbound(3, "profile:menu", callback=True))
    refill = await engine.handle(inbound(4, "profile:reset", callback=True))
    refill_cancelled = await engine.handle(inbound(5, "Отмена", callback=True))

    assert refill.buttons[-1].label == "Отмена"
    assert refill_cancelled.text.startswith(f"{PROFILE_EDITED}\n\nПрофиль\n")
    assert [button.label for button in refill_cancelled.buttons] == [MAIN_MENU_LABEL, EDIT_PROFILE]
    assert publisher.commands == []


@pytest.mark.asyncio
async def test_profile_save_queues_one_background_sync_instead_of_scanning_games(
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    second = event.model_copy(
        update={
            "event_id": "event-second",
            "disk_resource_path": "disk:/larp-bot/events/event-second/master_table_second.xlsx",
            "public_registration_url": "https://disk.example/second",
            "created_at": event.created_at + timedelta(seconds=1),
        }
    )
    archived = event.model_copy(
        update={
            "event_id": "event-archived",
            "disk_resource_path": "disk:/larp-bot/events/event-archived/master_table_archived.xlsx",
            "public_registration_url": "https://disk.example/archived",
            "archived_at": datetime.now(UTC),
            "created_at": event.created_at + timedelta(seconds=2),
        }
    )
    leader_only = event.model_copy(
        update={
            "event_id": "event-led",
            "disk_resource_path": "disk:/larp-bot/events/event-led/master_table_led.xlsx",
            "public_registration_url": "https://disk.example/led",
            "created_at": event.created_at + timedelta(seconds=3),
        }
    )
    engine, users, publisher, tables = await engine_setup(disk_store, event, second, archived, leader_only)
    for game in (event, second, archived):
        await tables.enlist(
            game.event_id,
            operation_id=f"enlist-{game.event_id}",
            participant_key=engine.registrations.key(Platform.TELEGRAM, 1, game.event_id),
            display_name="Иван Иванов",
            wish_play="Без пожеланий",
        )
    await engine.events.add_leader(
        leader_only.event_id,
        BotIdentity(platform=Platform.TELEGRAM, platform_user_id=1),
    )

    answers = (
        "profile:edit",
        "Новиков Новый Нович",
        "Нет",
        "https://vk.com/new-profile",
        "Нет",
    )
    for update, answer in enumerate(answers, start=1):
        response = await engine.handle(inbound(update, answer, user_id=1, telegram_username="new_profile"))

    profile = await users.get(Platform.TELEGRAM, 1)
    assert response.text.startswith(f"{PROFILE_EDITED}\n\nПрофиль\n")
    assert profile is not None and profile.full_name == "Новиков Новый"
    assert profile.larp_experience is True
    assert profile.last_update_id == "5"
    assert len(publisher.commands) == 1
    sync = publisher.commands[0]
    assert sync.operation is Operation.SYNC_PROFILE
    assert sync.event_id == "profile:telegram:1"
    assert sync.payload == ProfileSyncPayload(names=["Иван Иванов", "Новиков Новый"])


@pytest.mark.asyncio
async def test_foreign_profile_collects_combined_latin_full_name(disk_store: MemoryDiskStore, event: Event) -> None:
    engine, users, _, _ = await engine_setup(disk_store, event)
    answers = (
        PROFILE,
        "Ли Анна",
        "Да",
        "Нет",
        "Li Анна",
        "Li Anna",
        "+44 7700 900123",
        "anna@example.com",
        "https://vk.com/anna-li",
        "Нет",
    )
    responses = []
    for update, answer in enumerate(answers, start=1):
        responses.append(await engine.handle(inbound(update, answer, user_id=2)))

    profile = await users.get(Platform.TELEGRAM, 2)
    assert responses[3].text == "Введите ФИО латиницей (фамилию имя, если отчества нету):"
    assert responses[4].text == "Введите ФИО латиницей, либо фамилию имя, если отчества нету"
    assert [button.value for button in responses[4].buttons] == ["Отмена"]
    assert "Профиль успешно заполнен" in responses[-1].text
    assert profile is not None and profile.profile_complete and profile.pass_details is not None
    assert profile.pass_details.model_dump() == {
        "surname_cyrillic": "Ли",
        "name_cyrillic": "Анна",
        "patronym_cyrillic": "-",
        "foreigner": True,
        "surname_latin": "Li",
        "name_latin": "Anna",
        "patronym_latin": "-",
        "mobile_phone": "+44 7700 900123",
        "email": "anna@example.com",
    }


@pytest.mark.asyncio
async def test_admin_archive_requires_exact_case_but_trims_whitespace(
    disk_store: MemoryDiskStore, event: Event
) -> None:
    engine, _, publisher, _ = await engine_setup(disk_store, event, admin=True)
    menu = await engine.handle(inbound(1, ADMIN))
    assert MANAGE_GAMES in [button.value for button in menu.buttons]
    await engine.handle(inbound(2, MANAGE_GAMES, callback=True))
    management = await engine.handle(inbound(3, f"ag:manage:{event.event_id}", callback=True))
    assert EDIT_GAME in [button.label for button in management.buttons]
    edit_menu = await engine.handle(inbound(30, f"ag:edit:{event.event_id}", callback=True))
    assert ARCHIVE_GAME in [button.label for button in edit_menu.buttons]
    await engine.handle(inbound(4, f"ag:archive:{event.event_id}", callback=True))
    wrong = await engine.handle(inbound(5, event.name.casefold()))
    assert "не совпало" in wrong.text
    accepted = await engine.handle(inbound(6, f"  {event.name}  "))
    assert accepted.deferred
    assert [(button.label, button.value) for button in accepted.buttons] == [("⬅️ Назад", MANAGE_GAMES)]
    assert [(button.label, button.value) for button in publisher.commands[-1].reply_context.buttons] == [
        ("⬅️ Назад", MANAGE_GAMES)
    ]
    assert publisher.commands[-1].operation is Operation.ARCHIVE_EVENT


@pytest.mark.asyncio
async def test_gamemaster_has_privileged_interface_but_cannot_mutate_an_unled_game(
    disk_store: MemoryDiskStore, event: Event
) -> None:
    event = Event.model_validate(
        event.model_dump()
        | {
            "pass_table_resource_path": f"disk:/larp-bot/passes/{event.event_id}.xlsx",
            "pass_table_public_url": "https://disk.example/pass-table",
        }
    )
    engine, _, publisher, _ = await engine_setup(disk_store, event, gamemaster=True)

    main = await engine.handle(inbound(1, "/start"))
    assert ADMIN in [button.value for button in main.buttons]

    menu = await engine.handle(inbound(2, ADMIN))
    assert [button.value for button in menu.buttons] == [
        "➕ Создать игру",
        MANAGE_GAMES,
        "⬅️ Назад",
    ]

    games = await engine.handle(inbound(3, MANAGE_GAMES))
    assert any(button.value == f"ag:manage:{event.event_id}" for button in games.buttons)
    management = await engine.handle(inbound(4, f"ag:manage:{event.event_id}", callback=True))
    assert "доступны только мастерам" in management.text
    assert EVENT_TABLES not in [button.label for button in management.buttons]
    assert "https://disk.example/pass-table" not in management.text

    tables_denied = await engine.handle(inbound(5, f"ag:tables:{event.event_id}", callback=True))
    assert tables_denied.text == "Только мастера этой игры могут изменять её данные."
    assert "https://disk.example/pass-table" not in tables_denied.text
    notification_denied = await engine.handle(inbound(6, f"ag:notify:{event.event_id}", callback=True))
    assert notification_denied.text == "Только мастера этой игры могут изменять её данные."
    waiting_denied = await engine.handle(inbound(7, f"ag:waiting:{event.event_id}", callback=True))
    assert waiting_denied.text == "Только мастера этой игры могут изменять её данные."
    removal_denied = await engine.handle(inbound(8, f"ag:remove:{event.event_id}", callback=True))
    assert removal_denied.text == "Только мастера этой игры могут изменять её данные."
    profiles_denied = await engine.handle(inbound(9, f"ag:profiles:{event.event_id}", callback=True))
    assert profiles_denied.text == "Только мастера этой игры могут изменять её данные."
    achievements_denied = await engine.handle(inbound(10, f"ag:achievements:{event.event_id}", callback=True))
    assert achievements_denied.text == "Только мастера этой игры могут изменять её данные."
    assert publisher.commands == []


@pytest.mark.asyncio
@pytest.mark.parametrize("role", [PrivilegedRole.GAMEMASTER_VIEWER, PrivilegedRole.PASS_MANAGER])
async def test_viewer_roles_can_inspect_and_export_but_not_administer_an_unled_game(
    disk_store: MemoryDiskStore,
    event: Event,
    role: PrivilegedRole,
) -> None:
    event = event.model_copy(
        update={
            "public_table_resource_path": f"disk:/larp-bot/events/{event.event_id}-public.xlsx",
            "public_table_public_url": "https://disk.example/public-table",
            "pass_table_resource_path": f"disk:/larp-bot/passes/{event.event_id}.xlsx",
            "pass_table_public_url": "https://disk.example/pass-table",
        }
    )
    engine, users, publisher, registrations = await engine_setup(
        disk_store,
        event,
        privileged_role=role,
        achievement_template=achievement_template_bytes(),
    )
    await users.save(
        TelegramUser(
            tg_id=2,
            telegram_handle="@registered_player",
            full_name="Петров Пётр",
            vk_url="https://vk.com/id2",
            crossplay=False,
            needs_pass=False,
        )
    )
    await registrations.import_missing(
        [
            Registration(
                event_id=event.event_id,
                participant_key=engine.registrations.key(Platform.TELEGRAM, 2, event.event_id),
                display_name="Петров Пётр",
                wish_play="Без пожеланий",
            )
        ]
    )

    management = await engine.handle(inbound(1, f"ag:manage:{event.event_id}", callback=True))
    labels = {button.label for button in management.buttons}
    assert {MANAGE_PLAYERS, GAME_FILES, LIST_EVENT_LEADERS} <= labels
    assert {
        LIST_WAITING_PLAYERS,
        EVENT_TABLES,
        EXPORT_ACHIEVEMENTS,
        LIST_PLAYER_PROFILES,
    }.isdisjoint(labels)
    assert CHANGE_STATUS not in labels
    assert REMOVE_PLAYER not in labels

    files = await engine.handle(inbound(20, f"ag:files:{event.event_id}", callback=True))
    assert {EVENT_TABLES, EXPORT_ACHIEVEMENTS} <= {button.label for button in files.buttons}
    players = await engine.handle(inbound(21, f"ag:players:{event.event_id}", callback=True))
    assert {LIST_WAITING_PLAYERS, LIST_PLAYER_PROFILES} <= {button.label for button in players.buttons}
    assert REMOVE_PLAYER not in {button.label for button in players.buttons}
    assert PROMOTE_RESERVE_PLAYER not in {button.label for button in players.buttons}

    achievements = await engine.handle(inbound(2, f"ag:achievements:{event.event_id}", callback=True))
    assert achievements.text.endswith("https://disk.example/public/2")

    tables = await engine.handle(inbound(3, f"ag:tables:{event.event_id}", callback=True))
    assert "https://disk.example/public-table" in tables.text
    assert "https://disk.example/pass-table" in tables.text

    await engine.handle(inbound(4, f"ag:manage:{event.event_id}", callback=True))
    profiles = await engine.handle(inbound(5, f"ag:profiles:{event.event_id}", callback=True))
    profile_button = next(button for button in profiles.buttons if button.value.startswith("admin:profiles:pick:"))
    profile = await engine.handle(inbound(6, profile_button.value, callback=True))
    assert "Петров Пётр" in profile.text

    await engine.handle(inbound(7, "/start"))
    await engine.handle(inbound(8, f"ag:manage:{event.event_id}", callback=True))
    masters = await engine.handle(inbound(9, f"master:list:{event.event_id}", callback=True))
    assert "Мастера игры" in masters.text or "мастеров" in masters.text

    await engine.handle(inbound(10, "/start"))
    denied = await engine.handle(inbound(11, f"ag:remove:{event.event_id}", callback=True))
    assert denied.text == "Только мастера этой игры могут изменять её данные."
    repeated_achievements = await engine.handle(inbound(12, f"ag:achievements:{event.event_id}", callback=True))
    assert repeated_achievements.text == achievements.text
    assert publisher.commands == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("admin", "role", "allowed"),
    [
        (True, None, True),
        (False, PrivilegedRole.PASS_MANAGER, True),
        (False, PrivilegedRole.GAMEMASTER_VIEWER, False),
        (False, PrivilegedRole.GAMEMASTER, False),
    ],
)
async def test_daily_pass_button_is_limited_to_admins_and_pass_managers(
    disk_store: MemoryDiskStore,
    event: Event,
    admin: bool,
    role: PrivilegedRole | None,
    allowed: bool,
) -> None:
    dated = event.model_copy(update={"game_date": date(2026, 11, 14)})
    engine, _, _, _ = await engine_setup(disk_store, dated, admin=admin, privileged_role=role)

    menu = await engine.handle(inbound(1, ADMIN))
    daily_buttons = [button for button in menu.buttons if button.label == GET_DAILY_PASSES]

    assert bool(daily_buttons) is allowed
    if allowed:
        assert daily_buttons[0].value == DAILY_PASSES_ACTION
    else:
        denied = await engine.handle(inbound(2, DAILY_PASSES_ACTION, callback=True))
        assert denied.text == "Недостаточно прав."


@pytest.mark.asyncio
async def test_daily_pass_action_skips_or_shows_day_selection_and_has_deliverable_callbacks(
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    first = event.model_copy(
        update={
            "event_id": "2ea09780-4241-469a-829f-227e67b83473",
            "game_date": date(2026, 11, 14),
            "disk_resource_path": "disk:/larp-bot/events/2ea09780-4241-469a-829f-227e67b83473/master.xlsx",
        }
    )
    second = event.model_copy(
        update={
            "event_id": "3887fae0-bfe1-4e0f-805d-f68a6075398e",
            "name": "Вторая игра",
            "game_date": date(2026, 11, 15),
            "disk_resource_path": "disk:/larp-bot/events/3887fae0-bfe1-4e0f-805d-f68a6075398e/master.xlsx",
        }
    )
    later = [
        event.model_copy(
            update={
                "event_id": f"00000000-0000-4000-8000-{offset:012d}",
                "name": f"Игра {offset}",
                "game_date": date(2026, 11, 14 + offset),
                "disk_resource_path": f"disk:/larp-bot/events/00000000-0000-4000-8000-{offset:012d}/master.xlsx",
            }
        )
        for offset in range(2, 6)
    ]
    engine, _, _, _ = await engine_setup(
        disk_store,
        first,
        second,
        *later,
        privileged_role=PrivilegedRole.PASS_MANAGER,
    )

    picker = await engine.handle(inbound(1, DAILY_PASSES_ACTION, callback=True))

    assert picker.text == "Выберите день, за который нужно получить все пропуска:"
    assert [button.label for button in picker.buttons[:2]] == ["14.11.26", "15.11.26"]
    assert all(button.value.startswith(DAILY_PASSES_DATE_PREFIX) for button in picker.buttons[:5])
    assert PAGE_FORWARD in [button.label for button in picker.buttons]
    inline = telegram_inline_payload(picker, 1)
    deferred = CloudflareTelegramEgress._message_payload(1, picker.text, picker.buttons)
    for payload in (inline, deferred):
        callbacks = [button["callback_data"] for row in payload["reply_markup"]["inline_keyboard"] for button in row]
        assert all(1 <= len(value.encode("utf-8")) <= 64 for value in callbacks)

    following = await engine.handle(
        inbound(2, next(button.value for button in picker.buttons if button.label == PAGE_FORWARD), callback=True)
    )
    assert [button.label for button in following.buttons if button.value.startswith(DAILY_PASSES_DATE_PREFIX)] == [
        "19.11.26"
    ]

    selected = await engine.handle(inbound(3, picker.buttons[0].value, callback=True))

    assert selected.text.startswith("Таблица пропусков на 14.11.26\nУникальных пользователей: 0.")
    assert "https://disk.example/public/" in selected.text
    assert selected.buttons == [Button(label=ADMIN_MENU, value=ADMIN_MENU)]

    only_one_engine, _, _, _ = await engine_setup(
        MemoryDiskStore(),
        first,
        privileged_role=PrivilegedRole.PASS_MANAGER,
    )
    direct = await only_one_engine.handle(inbound(1, DAILY_PASSES_ACTION, callback=True))
    assert direct.text.startswith("Таблица пропусков на 14.11.26")


@pytest.mark.asyncio
async def test_daily_pass_action_reports_when_there_are_no_active_games(
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    archived = event.model_copy(
        update={
            "game_date": date(2026, 11, 14),
            "archived_at": datetime(2026, 11, 15, tzinfo=UTC),
        }
    )
    engine, _, _, _ = await engine_setup(disk_store, archived, admin=True)

    response = await engine.handle(inbound(1, DAILY_PASSES_ACTION, callback=True))

    assert response.text == "Сейчас нет активных неархивированных игр с указанной датой."


@pytest.mark.asyncio
async def test_event_leader_pages_waiting_players_and_shows_signup_profiles(
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    engine, users, _, tables = await engine_setup(disk_store, event, admin=True)
    base = datetime(2026, 1, 1, tzinfo=UTC)
    registrations: list[Registration] = []
    for index in range(10):
        player = TelegramUser(
            tg_id=100 + index,
            full_name=f"Игрок Telegram {index}",
            vk_url=f"https://vk.com/id{100 + index}",
            telegram_handle=f"@telegram_player_{index}",
            crossplay=True,
            larp_experience=True,
            needs_pass=False,
        )
        await users.save(player)
        registrations.append(
            Registration(
                event_id=event.event_id,
                participant_key=engine.registrations.key(Platform.TELEGRAM, player.tg_id, event.event_id),
                display_name=player.full_name or "",
                vk_profile=player.vk_url or "",
                telegram_profile=f"https://t.me/{player.telegram_handle.removeprefix('@')}",
                wish_play="Без пожеланий",
                created_at=base + timedelta(seconds=index),
            )
        )

    vk_player = VkUser(
        vk_id=250,
        full_name="Игрок ВК",
        telegram_handle="@vk_player_profile",
        crossplay=False,
        larp_experience=True,
        needs_pass=False,
    )
    await users.save(vk_player)
    registrations.append(
        Registration(
            event_id=event.event_id,
            participant_key=engine.registrations.key(Platform.VK, vk_player.vk_id, event.event_id),
            display_name=vk_player.full_name or "",
            vk_profile="https://vk.com/id250",
            telegram_profile="https://t.me/vk_player_profile",
            wish_play="Без пожеланий",
            created_at=base + timedelta(seconds=10),
        )
    )
    await tables.import_missing(
        [
            *registrations,
            Registration(
                event_id=event.event_id,
                participant_key="c" * 43,
                display_name="Подтвердивший игрок",
                wish_play="Без пожеланий",
                attendance_status=AttendanceStatus.CONFIRMED,
                created_at=base + timedelta(seconds=4, microseconds=1),
            ),
            Registration(
                event_id=event.event_id,
                participant_key="x" * 43,
                display_name="Отменивший игрок",
                wish_play="Без пожеланий",
                attendance_status=AttendanceStatus.CANCELLED,
                created_at=base + timedelta(seconds=5, microseconds=1),
            ),
        ]
    )

    management = await engine.handle(inbound(1, f"ag:manage:{event.event_id}", callback=True))
    assert MANAGE_PLAYERS in [button.label for button in management.buttons]
    players = await engine.handle(inbound(10, f"ag:players:{event.event_id}", callback=True))
    assert LIST_WAITING_PLAYERS in [button.label for button in players.buttons]

    first = await engine.handle(inbound(2, f"ag:waiting:{event.event_id}", callback=True))
    first_players = [button for button in first.buttons if button.value.startswith("admin:waiting:pick:")]
    assert len(first_players) == PAGE_SIZE
    assert [button.label for button in first_players] == [f"Игрок Telegram {index}" for index in range(PAGE_SIZE)]
    assert "Подтвердивший игрок" not in [button.label for button in first_players]
    assert "Отменивший игрок" not in [button.label for button in first_players]

    telegram_profile = await engine.handle(inbound(3, first_players[0].value, callback=True))
    assert telegram_profile.text == (
        "Этот пользователь зарегистрировался через бота Telegram. "
        "Вот его профиль вк: https://vk.com/id100\n"
        "Вот его профиль Telegram: https://t.me/telegram_player_0"
    )

    returned = await engine.handle(inbound(4, f"ag:waiting:{event.event_id}", callback=True))
    next_button = next(button for button in returned.buttons if button.label == PAGE_FORWARD)
    second = await engine.handle(inbound(5, next_button.value, callback=True))
    second_players = [button for button in second.buttons if button.value.startswith("admin:waiting:pick:")]
    assert [button.label for button in second_players] == [f"Игрок Telegram {index}" for index in range(5, 10)]

    next_button = next(button for button in second.buttons if button.label == PAGE_FORWARD)
    third = await engine.handle(inbound(6, next_button.value, callback=True))
    third_players = [button for button in third.buttons if button.value.startswith("admin:waiting:pick:")]
    assert [button.label for button in third_players] == ["Игрок ВК"]

    vk_profile = await engine.handle(inbound(7, third_players[0].value, callback=True))
    assert vk_profile.text == (
        "Этот пользователь зарегистрировался через бота ВК. "
        "Вот его профиль вк: https://vk.com/id250\n"
        "Вот его профиль Telegram: https://t.me/vk_player_profile"
    )


@pytest.mark.asyncio
async def test_event_leader_pages_all_active_players_and_shows_their_profiles(
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    event = event.model_copy(update={"player_amount": 3, "game_date": date(2026, 10, 3)})
    engine, users, publisher, tables = await engine_setup(disk_store, event, admin=True)
    base = datetime(2026, 1, 1, tzinfo=UTC)
    registrations: list[Registration] = []
    for index in range(6):
        player = TelegramUser(
            tg_id=100 + index,
            full_name=f"Игрок Telegram {index}",
            vk_url=f"https://vk.com/id{100 + index}",
            telegram_handle=f"@telegram_player_{index}",
            crossplay=index % 2 == 0,
            larp_experience=True,
            needs_pass=False,
            is_gamemaster=index == 1,
        )
        await users.save(player)
        registrations.append(
            Registration(
                event_id=event.event_id,
                participant_key=engine.registrations.key(Platform.TELEGRAM, player.tg_id, event.event_id),
                display_name=player.full_name or "",
                vk_profile=player.vk_url or "",
                telegram_profile=f"https://t.me/{player.telegram_handle.removeprefix('@')}",
                wish_play="Без пожеланий",
                attendance_status=AttendanceStatus.CONFIRMED if index % 2 == 0 else AttendanceStatus.WAITING,
                created_at=base + timedelta(seconds=index),
            )
        )
    vk_player = VkUser(
        vk_id=250,
        full_name="Петров Пётр",
        nickname="Пётр/Странник",
        telegram_handle="@vk_player_profile",
        crossplay=False,
        larp_experience=True,
        needs_pass=True,
        pass_details=PassDetails(
            surname_cyrillic="Петров",
            name_cyrillic="Пётр",
            patronym_cyrillic="Петрович",
            foreigner=False,
            mobile_phone="+7 999 765-43-21",
            email="petr@example.com",
        ),
    )
    await users.save(vk_player)
    registrations.append(
        Registration(
            event_id=event.event_id,
            participant_key=engine.registrations.key(Platform.VK, vk_player.vk_id, event.event_id),
            display_name="Петров Пётр",
            vk_profile="https://vk.com/id250",
            telegram_profile="https://t.me/vk_player_profile",
            wish_play="Без пожеланий",
            attendance_status=AttendanceStatus.CONFIRMED,
            created_at=base + timedelta(seconds=10),
        )
    )
    await tables.import_missing(
        [
            *registrations,
            Registration(
                event_id=event.event_id,
                participant_key="x" * 43,
                display_name="Отменивший игрок",
                wish_play="Без пожеланий",
                attendance_status=AttendanceStatus.CANCELLED,
                created_at=base + timedelta(seconds=2, microseconds=1),
            ),
        ]
    )

    player_management = await engine.handle(inbound(1, f"ag:players:{event.event_id}", callback=True))
    assert (LIST_PLAYER_PROFILES, f"ag:profiles:{event.event_id}") in [
        (button.label, button.value) for button in player_management.buttons
    ]

    first = await engine.handle(inbound(2, f"ag:profiles:{event.event_id}", callback=True))
    first_players = [button for button in first.buttons if button.value.startswith("admin:profiles:pick:")]
    assert [button.label for button in first_players] == [
        "Игрок Telegram 0 — Подтверждено",
        "Игрок Telegram 1 — Ожидает подтверждения",
        "Игрок Telegram 2 — Подтверждено",
        "Игрок Telegram 3 — Ожидает подтверждения",
        "Игрок Telegram 4 — Подтверждено",
    ]
    assert "Профили игроков игры «Лесной предел» (03.10.26)" in first.text
    assert PAGE_BACK not in [button.label for button in first.buttons]

    moderator_profile = await engine.handle(inbound(3, first_players[1].value, callback=True))
    assert moderator_profile.text == (
        "Профиль\n\n"
        "ФИО: Игрок Telegram 1\n"
        "Никнейм: не указан\n"
        "Статус: Модератор\n"
        "Профиль Telegram: https://t.me/telegram_player_1\n"
        "Профиль ВКонтакте: https://vk.com/id101\n"
        "Кросспол: Нет\n"
        "Нужен пропуск: Нет\n\n"
        "Игра: «Лесной предел» (03.10.26)\n"
        "Запись: Ожидает подтверждения, основной состав\n"
        "Зарегистрирован через бота: Telegram"
    )
    assert moderator_profile.buttons[1] == Button(label=BACK, value=f"ag:players:{event.event_id}")

    returned = await engine.handle(inbound(4, moderator_profile.buttons[0].value, callback=True))
    assert [button.label for button in returned.buttons if button.value.startswith("admin:profiles:pick:")] == [
        button.label for button in first_players
    ]

    stale = await engine.handle(inbound(5, first_players[0].value, callback=True))
    assert "кнопка устарела" in stale.text.casefold()

    next_button = next(button for button in returned.buttons if button.label == PAGE_FORWARD)
    second = await engine.handle(inbound(6, next_button.value, callback=True))
    second_players = [button for button in second.buttons if button.value.startswith("admin:profiles:pick:")]
    assert [button.label for button in second_players] == [
        "Игрок Telegram 5 — Ожидает подтверждения",
        "Петров Пётр — Подтверждено",
    ]
    assert PAGE_FORWARD not in [button.label for button in second.buttons]

    reserve_profile = await engine.handle(inbound(7, second_players[1].value, callback=True))
    assert reserve_profile.text == (
        "Профиль\n\n"
        "ФИО: Петров Пётр Петрович\n"
        "Никнейм: Пётр/Странник\n"
        "Статус: Игрок\n"
        "Профиль Telegram: https://t.me/vk_player_profile\n"
        "Профиль ВКонтакте: https://vk.com/id250\n"
        "Кросспол: Нет\n"
        "Нужен пропуск: Да\n"
        "Номер телефона: +7 999 765-43-21\n"
        "Email: petr@example.com\n"
        "Российское гражданство: Да\n\n"
        "Игра: «Лесной предел» (03.10.26)\n"
        "Запись: Подтверждено, запас\n"
        "Зарегистрирован через бота: ВК"
    )

    back_to_second = await engine.handle(inbound(8, reserve_profile.buttons[0].value, callback=True))
    second_players = [button for button in back_to_second.buttons if button.value.startswith("admin:profiles:pick:")]
    assert [button.label for button in second_players] == [
        "Игрок Telegram 5 — Ожидает подтверждения",
        "Петров Пётр — Подтверждено",
    ]

    cancelled_key = (event.event_id, registrations[5].participant_key)
    tables.rows[cancelled_key] = tables.rows[cancelled_key].model_copy(
        update={"attendance_status": AttendanceStatus.CANCELLED}
    )
    cancelled = await engine.handle(inbound(9, second_players[0].value, callback=True))
    assert cancelled.text.startswith("Этот игрок больше не записан на игру.")
    assert [button.label for button in cancelled.buttons if button.value.startswith("admin:profiles:pick:")] == [
        "Петров Пётр — Подтверждено"
    ]
    assert publisher.commands == []


@pytest.mark.asyncio
@pytest.mark.parametrize("as_admin", [False, True])
async def test_master_or_admin_pages_confirmed_reserve_players_and_confirms_promotion(
    as_admin: bool,
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    event = event.model_copy(
        update={
            "event_id": "123e4567-e89b-12d3-a456-426614174000",
            "player_amount": 2,
            "game_date": date(2026, 10, 3),
        }
    )
    engine, users, publisher, tables = await engine_setup(
        disk_store,
        event,
        admin=as_admin,
        privileged_role=None if as_admin else PrivilegedRole.GAMEMASTER,
    )
    if not as_admin:
        await engine.events.add_leader(
            event.event_id,
            BotIdentity(platform=Platform.TELEGRAM, platform_user_id=1),
        )
    base = datetime(2026, 1, 1, tzinfo=UTC)
    registrations = [
        Registration(
            event_id=event.event_id,
            participant_key=engine.registrations.key(Platform.TELEGRAM, 100 + index, event.event_id),
            display_name=f"Игрок {index}",
            wish_play="Без пожеланий",
            attendance_status=(AttendanceStatus.WAITING if index in {1, 2} else AttendanceStatus.CONFIRMED),
            created_at=base + timedelta(seconds=index),
        )
        for index in range(10)
    ]
    for index in range(3, 10):
        await users.save(
            TelegramUser(
                tg_id=100 + index,
                full_name=f"Игрок {index}",
                telegram_handle=f"@reserve_{index}",
                vk_url=f"https://vk.com/id{100 + index}",
                crossplay=False,
                larp_experience=True,
                needs_pass=False,
            )
        )
    await tables.import_missing(registrations)

    management = await engine.handle(inbound(1, f"ag:players:{event.event_id}", callback=True))
    promotion_button = next(button for button in management.buttons if button.label == PROMOTE_RESERVE_PLAYER)
    assert promotion_button.value == f"ag:promote:{event.event_id}"
    first = await engine.handle(inbound(2, promotion_button.value, callback=True))
    first_players = [button for button in first.buttons if button.value.startswith("admin:promote:pick:")]
    assert [button.label for button in first_players] == [f"Игрок {index}" for index in range(3, 8)]
    assert "Игрок 2" not in [button.label for button in first_players]

    next_button = next(button for button in first.buttons if button.label == PAGE_FORWARD)
    second = await engine.handle(inbound(3, next_button.value, callback=True))
    second_players = [button for button in second.buttons if button.value.startswith("admin:promote:pick:")]
    assert [button.label for button in second_players] == ["Игрок 8", "Игрок 9"]

    confirmation = await engine.handle(inbound(4, second_players[-1].value, callback=True))
    assert "ФИО: Игрок 9" in confirmation.text
    assert "Запись: Подтверждено, запас" in confirmation.text
    assert "Последний неподтверждённый игрок" in confirmation.text
    assert [button.label for button in confirmation.buttons] == ["Да", "Нет"]
    accepted = await engine.handle(inbound(5, confirmation.buttons[0].value, callback=True))

    assert accepted.deferred and accepted.command_enqueued
    queued = publisher.commands[-1]
    assert queued.operation is Operation.PROMOTE_RESERVE_PARTICIPANT
    assert queued.participant_key == registrations[9].participant_key
    assert queued.reply_context.text_success == (
        "✅ Игрок «Игрок 9» перемещён в основную сессию игры «Лесной предел» (03.10.26)."
    )

    feature_buttons = [
        *management.buttons,
        *first.buttons,
        *second.buttons,
        *confirmation.buttons,
        *accepted.buttons,
        *queued.reply_context.buttons,
    ]
    callback_payloads = [encode_callback(button.value) for button in feature_buttons]
    assert all(1 <= len(payload.encode("utf-8")) <= 64 for payload in callback_payloads)
    assert [decode_callback(payload) for payload in callback_payloads] == [button.value for button in feature_buttons]


@pytest.mark.asyncio
async def test_reserve_promotion_button_reports_when_main_roster_has_no_movable_slot(
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    event = event.model_copy(update={"player_amount": 1})
    engine, _, publisher, tables = await engine_setup(disk_store, event, admin=True)
    await tables.import_missing(
        [
            Registration(
                event_id=event.event_id,
                participant_key=key * 43,
                display_name=name,
                wish_play="Без пожеланий",
                attendance_status=AttendanceStatus.CONFIRMED,
                created_at=datetime(2026, 1, index + 1, tzinfo=UTC),
            )
            for index, (key, name) in enumerate([("a", "Основной"), ("b", "Запас")])
        ]
    )

    response = await engine.handle(inbound(1, f"ag:promote:{event.event_id}", callback=True))

    assert "нет свободных мест" in response.text
    assert "никого нельзя подвинуть" in response.text
    assert publisher.commands == []


@pytest.mark.asyncio
async def test_event_leader_pages_profile_names_and_confirms_player_removal(
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    engine, _, publisher, tables = await engine_setup(disk_store, event, admin=True)
    base = datetime(2026, 1, 1, tzinfo=UTC)
    registrations = [
        Registration(
            event_id=event.event_id,
            participant_key=f"{index:043d}",
            display_name=f"Фамилия{index} Имя{index}",
            wish_play="Без пожеланий",
            attendance_status=(AttendanceStatus.CONFIRMED if index % 2 else AttendanceStatus.WAITING),
            created_at=base + timedelta(seconds=index),
        )
        for index in range(11)
    ]
    await tables.import_missing(
        [
            *registrations,
            Registration(
                event_id=event.event_id,
                participant_key="c" * 43,
                display_name="Отменённый Игрок",
                wish_play="Без пожеланий",
                attendance_status=AttendanceStatus.CANCELLED,
                created_at=base + timedelta(seconds=5, microseconds=1),
            ),
        ]
    )

    management = await engine.handle(inbound(1, f"ag:manage:{event.event_id}", callback=True))
    assert MANAGE_PLAYERS in [button.label for button in management.buttons]
    assert REMOVE_PLAYER not in [button.label for button in management.buttons]

    player_management = await engine.handle(inbound(2, f"ag:players:{event.event_id}", callback=True))
    assert [button.label for button in player_management.buttons[:2]] == [REMOVE_PLAYER, REMOVE_WAITING_PLAYERS]

    first = await engine.handle(inbound(3, f"ag:remove:{event.event_id}", callback=True))
    first_players = [button for button in first.buttons if button.value.startswith("admin:remove:pick:")]
    assert len(first_players) == PAGE_SIZE
    assert first_players[0].label == "Фамилия0 Имя0 — Ожидает подтверждения"
    assert "Отменённый Игрок" not in [button.label for button in first_players]
    assert "имена из их профилей" in first.text

    next_button = next(button for button in first.buttons if button.label == PAGE_FORWARD)
    second = await engine.handle(inbound(4, next_button.value, callback=True))
    second_players = [button for button in second.buttons if button.value.startswith("admin:remove:pick:")]
    assert [button.label for button in second_players] == [
        "Фамилия5 Имя5 — Подтверждено",
        "Фамилия6 Имя6 — Ожидает подтверждения",
        "Фамилия7 Имя7 — Подтверждено",
        "Фамилия8 Имя8 — Ожидает подтверждения",
        "Фамилия9 Имя9 — Подтверждено",
    ]

    stale = await engine.handle(inbound(5, first_players[0].value, callback=True))
    assert "кнопка устарела" in stale.text.casefold()
    assert publisher.commands == []

    previous_button = next(button for button in second.buttons if button.label == PAGE_BACK)
    returned = await engine.handle(inbound(6, previous_button.value, callback=True))
    target = next(button for button in returned.buttons if button.label.startswith("Фамилия1 Имя1 —"))
    warning = await engine.handle(inbound(7, target.value, callback=True))

    assert "Это действие нельзя отменить" in warning.text
    assert "Вы уверены, что выбрали нужного человека?" in warning.text
    assert "Имя из профиля: Фамилия1 Имя1" in warning.text
    confirm = next(button for button in warning.buttons if button.value.startswith("admin:remove:confirm:"))
    accepted = await engine.handle(inbound(8, confirm.value, callback=True))

    assert accepted.deferred and accepted.command_enqueued
    command = publisher.commands[-1]
    assert command.operation is Operation.REMOVE_PARTICIPANT
    assert command.participant_key == registrations[1].participant_key
    assert command.reply_context.text_success == (f"🗑 Игрок «Фамилия1 Имя1» удалён из игры «{event.name}».")


@pytest.mark.asyncio
async def test_event_leader_confirms_exact_waiting_player_count_before_sifting(
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    engine, _, publisher, tables = await engine_setup(disk_store, event, admin=True)
    await tables.import_missing(
        [
            Registration(
                event_id=event.event_id,
                participant_key="a" * 43,
                display_name="Ожидающий Один",
                wish_play="Без пожеланий",
            ),
            Registration(
                event_id=event.event_id,
                participant_key="b" * 43,
                display_name="Ожидающий Два",
                wish_play="Без пожеланий",
            ),
            Registration(
                event_id=event.event_id,
                participant_key="c" * 43,
                display_name="Подтвердивший Игрок",
                wish_play="Без пожеланий",
                attendance_status=AttendanceStatus.CONFIRMED,
            ),
        ]
    )

    warning = await engine.handle(inbound(1, f"ag:remove-waiting:{event.event_id}", callback=True))

    assert "Не подтвердили участие: 2." in warning.text
    assert "получат уведомления" in warning.text
    confirm = next(button for button in warning.buttons if button.value.startswith("admin:remove-waiting:confirm:"))
    assert confirm.label == "Да, пересортировать"
    accepted = await engine.handle(inbound(2, confirm.value, callback=True))

    assert accepted.deferred and accepted.command_enqueued
    command = publisher.commands[-1]
    assert command.operation is Operation.REMOVE_WAITING_PARTICIPANTS
    assert command.participant_key is None
    assert command.reply_context.text_success == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", ["@Target_Player", "https://t.me/Target_Player"])
async def test_admin_grants_telegram_gamemaster_by_profile_and_notifies_them(
    profile: str, disk_store: MemoryDiskStore, event: Event
) -> None:
    engine, users, _, _ = await engine_setup(disk_store, event, admin=True)
    await users.save(
        TelegramUser(
            tg_id=2,
            telegram_handle="@target_player",
            full_name="Петрова Анна",
            vk_url="https://vk.com/anna",
            crossplay=True,
            larp_experience=False,
            needs_pass=False,
        )
    )

    menu = await engine.handle(inbound(1, ADMIN))
    assert MANAGE_MODERATORS in [button.value for button in menu.buttons]
    moderator_menu = await engine.handle(inbound(2, MANAGE_MODERATORS, callback=True))
    assert GRANT_GAMEMASTER in [button.value for button in moderator_menu.buttons]
    choose_platform = await engine.handle(inbound(3, GRANT_GAMEMASTER, callback=True))
    assert [button.label for button in choose_platform.buttons[:2]] == ["Telegram", "VK"]
    prompt = await engine.handle(inbound(4, "admin:gamemaster:telegram", callback=True))
    assert "ссылку на профиль Telegram или @username" in prompt.text
    granted = await engine.handle(inbound(5, profile))

    target = await users.get(Platform.TELEGRAM, 2)
    assert target is not None and target.is_gamemaster
    assert target.gamemaster_grant_operation_id == "gamemaster-grant:telegram:2:5"
    assert isinstance(engine.transport, MemoryDeferredTransport)
    assert engine.transport.sent == [
        (
            Platform.TELEGRAM,
            2,
            "gamemaster-grant:telegram:2:5",
            GAMEMASTER_NOTIFICATION,
            (Button(label=ADMIN_MENU, value=ADMIN_MENU),),
        ),
    ]
    assert target.last_bot_buttons == [Button(label=ADMIN_MENU, value=ADMIN_MENU)]
    assert granted.text == "✅ Пользователь назначен модератором в Telegram."

    target_main = await engine.handle(inbound(6, "/start", user_id=2, telegram_username="target_player"))
    assert ADMIN in [button.value for button in target_main.buttons]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("grant_button", "role", "role_label"),
    [
        (GRANT_GAMEMASTER_VIEWER, PrivilegedRole.GAMEMASTER_VIEWER, "Модератор-наблюдатель"),
        (GRANT_PASS_MANAGER, PrivilegedRole.PASS_MANAGER, "Менеджер пропусков"),
    ],
)
async def test_admin_assigns_higher_privileged_roles(
    disk_store: MemoryDiskStore,
    event: Event,
    grant_button: str,
    role: PrivilegedRole,
    role_label: str,
) -> None:
    engine, users, _, _ = await engine_setup(disk_store, event, admin=True)
    await users.save(
        TelegramUser(
            tg_id=2,
            telegram_handle="@target_player",
            full_name="Петрова Анна",
            vk_url="https://vk.com/anna",
            crossplay=True,
            larp_experience=False,
            needs_pass=False,
        )
    )

    role_menu = await engine.handle(inbound(1, MANAGE_MODERATORS))
    assert grant_button in {button.value for button in role_menu.buttons}
    platform = await engine.handle(inbound(2, grant_button, callback=True))
    assert [button.label for button in platform.buttons[:2]] == ["Telegram", "VK"]
    await engine.handle(inbound(3, "admin:gamemaster:telegram", callback=True))
    granted = await engine.handle(inbound(4, "@target_player"))

    target = await users.get(Platform.TELEGRAM, 2)
    assert target is not None and target.privileged_role is role and target.is_gamemaster
    assert granted.text == f"✅ Пользователю назначена роль «{role_label}» в Telegram."
    assert isinstance(engine.transport, MemoryDeferredTransport)
    assert engine.transport.sent == [
        (
            Platform.TELEGRAM,
            2,
            f"privileged-role-grant:{role.value}:telegram:2:4",
            f"Вам назначена роль «{role_label}»! 🎉",
            (Button(label=ADMIN_MENU, value=ADMIN_MENU),),
        )
    ]

    profile = await engine.handle(inbound(5, PROFILE, user_id=2, telegram_username="target_player"))
    assert f"Статус: {role_label}" in profile.text


@pytest.mark.asyncio
async def test_admin_removes_a_higher_privileged_role(
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    engine, users, _, _ = await engine_setup(disk_store, event, admin=True)
    await users.save(
        TelegramUser(
            tg_id=2,
            telegram_handle="@pass_manager",
            full_name="Петрова Анна",
            vk_url="https://vk.com/anna",
            crossplay=True,
            needs_pass=False,
            is_gamemaster=True,
            privileged_role=PrivilegedRole.PASS_MANAGER,
        )
    )

    removal = await engine.handle(inbound(1, REVOKE_GAMEMASTER))
    target_button = next(button for button in removal.buttons if button.value == "mod:remove-pick:t:2")
    warning = await engine.handle(inbound(2, target_button.value, callback=True))
    assert "Менеджер пропусков" in warning.text
    removed = await engine.handle(inbound(3, "mod:remove-confirm", callback=True))

    target = await users.get(Platform.TELEGRAM, 2)
    assert target is not None and target.effective_privileged_role is None and not target.is_gamemaster
    assert removed.text == "✅ Назначенная роль снята."
    assert isinstance(engine.transport, MemoryDeferredTransport)
    assert engine.transport.sent == [
        (
            Platform.TELEGRAM,
            2,
            "privileged-role-revoke:pass_manager:telegram:2:3",
            "С вас снята привилегированная роль.",
            (),
        )
    ]


@pytest.mark.asyncio
async def test_role_changes_apply_to_both_profiles_of_a_linked_user(
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    engine, users, _, _ = await engine_setup(disk_store, event, admin=True)
    await users.save(
        TelegramUser(
            tg_id=2,
            telegram_handle="@linked_role",
            linked_vk_id=22,
            full_name="Петрова Анна",
            vk_url="https://vk.com/id22",
            crossplay=True,
            needs_pass=False,
        )
    )
    await users.save(
        VkUser(
            vk_id=22,
            telegram_handle="@linked_role",
            full_name="Петрова Анна",
            crossplay=True,
            needs_pass=False,
        )
    )

    await engine.handle(inbound(1, GRANT_GAMEMASTER_VIEWER))
    await engine.handle(inbound(2, "admin:gamemaster:telegram", callback=True))
    await engine.handle(inbound(3, "@linked_role"))

    telegram = await users.get(Platform.TELEGRAM, 2)
    vk = await users.get(Platform.VK, 22)
    assert telegram is not None and telegram.privileged_role is PrivilegedRole.GAMEMASTER_VIEWER
    assert vk is not None and vk.privileged_role is PrivilegedRole.GAMEMASTER_VIEWER

    removal = await engine.handle(inbound(4, REVOKE_GAMEMASTER))
    target_button = next(button for button in removal.buttons if button.value == "mod:remove-pick:t:2")
    await engine.handle(inbound(5, target_button.value, callback=True))
    await engine.handle(inbound(6, "mod:remove-confirm", callback=True))

    telegram = await users.get(Platform.TELEGRAM, 2)
    vk = await users.get(Platform.VK, 22)
    assert telegram is not None and telegram.effective_privileged_role is None
    assert vk is not None and vk.effective_privileged_role is None


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", ["@legacy_player", "[id42|@legacy_player]"])
async def test_admin_grants_legacy_telegram_user_via_registration_history_and_backfills_handle(
    profile: str, disk_store: MemoryDiskStore, event: Event
) -> None:
    engine, users, _, registrations = await engine_setup(disk_store, event, admin=True)
    await users.save(
        TelegramUser(
            tg_id=2,
            full_name="Петрова Анна",
            vk_url="https://vk.com/old_alias",
            crossplay=True,
            larp_experience=False,
            needs_pass=False,
        )
    )
    await registrations.enlist(
        event.event_id,
        operation_id="legacy-enlist",
        participant_key=engine.registrations.key(Platform.TELEGRAM, 2, event.event_id),
        display_name="Петрова Анна",
        telegram_profile="https://t.me/legacy_player",
        wish_play="Anyone",
    )

    await engine.handle(inbound(1, GRANT_GAMEMASTER))
    await engine.handle(inbound(2, "admin:gamemaster:telegram", callback=True))
    granted = await engine.handle(inbound(3, profile))

    target = await users.get(Platform.TELEGRAM, 2)
    assert target is not None and target.is_gamemaster
    assert target.telegram_handle == "@legacy_player"
    assert granted.text == "✅ Пользователь назначен модератором в Telegram."


@pytest.mark.asyncio
async def test_admin_does_not_grant_when_registration_history_matches_multiple_telegram_users(
    disk_store: MemoryDiskStore, event: Event
) -> None:
    engine, users, _, registrations = await engine_setup(disk_store, event, admin=True)
    for target_id in (2, 3):
        await users.save(
            TelegramUser(
                tg_id=target_id,
                full_name=f"Игрок {target_id}",
                vk_url=f"https://vk.com/id{target_id}",
                crossplay=True,
                larp_experience=False,
                needs_pass=False,
            )
        )
        await registrations.enlist(
            event.event_id,
            operation_id=f"legacy-enlist-{target_id}",
            participant_key=engine.registrations.key(Platform.TELEGRAM, target_id, event.event_id),
            display_name=f"Игрок {target_id}",
            telegram_profile="https://t.me/reused_handle",
            wish_play="Anyone",
        )

    await engine.handle(inbound(1, GRANT_GAMEMASTER))
    await engine.handle(inbound(2, "admin:gamemaster:telegram", callback=True))
    rejected = await engine.handle(inbound(3, "@reused_handle"))

    assert rejected.text.startswith("Пользователь Telegram не найден.")
    for target_id in (2, 3):
        target = await users.get(Platform.TELEGRAM, target_id)
        assert target is not None and not target.is_gamemaster and target.telegram_handle is None


@pytest.mark.asyncio
async def test_admin_grants_vk_gamemaster_from_vanity_link(disk_store: MemoryDiskStore, event: Event) -> None:
    engine, users, _, _ = await engine_setup(
        disk_store,
        event,
        admin=True,
        vk_profile_ids={"https://vk.com/game_master": 22},
    )
    await users.save(
        VkUser(
            vk_id=22,
            full_name="Петров Пётр",
            crossplay=False,
            larp_experience=True,
            needs_pass=False,
        )
    )

    await engine.handle(inbound(1, GRANT_GAMEMASTER))
    await engine.handle(inbound(2, "admin:gamemaster:vk", callback=True))
    granted = await engine.handle(inbound(3, "vk.ru/game_master"))

    target = await users.get(Platform.VK, 22)
    assert target is not None and target.is_gamemaster
    assert isinstance(engine.transport, MemoryDeferredTransport)
    assert engine.transport.sent == [
        (
            Platform.VK,
            22,
            "gamemaster-grant:vk:22:3",
            GAMEMASTER_NOTIFICATION,
            (Button(label=ADMIN_MENU, value=ADMIN_MENU),),
        ),
    ]
    assert target.last_bot_buttons == [Button(label=ADMIN_MENU, value=ADMIN_MENU)]
    assert granted.text == "✅ Пользователь назначен модератором в VK."


@pytest.mark.asyncio
async def test_admin_rejects_incomplete_gamemaster_profile(disk_store: MemoryDiskStore, event: Event) -> None:
    engine, users, _, _ = await engine_setup(disk_store, event, admin=True)
    await users.save(TelegramUser(tg_id=2, telegram_handle="@target_player"))

    await engine.handle(inbound(1, GRANT_GAMEMASTER))
    await engine.handle(inbound(2, "admin:gamemaster:telegram", callback=True))
    rejected = await engine.handle(inbound(3, "@target_player"))

    target = await users.get(Platform.TELEGRAM, 2)
    assert target is not None and not target.is_gamemaster
    assert "заполнен не полностью" in rejected.text
    assert isinstance(engine.transport, MemoryDeferredTransport)
    assert engine.transport.sent == []


@pytest.mark.asyncio
async def test_gamemaster_notification_retries_after_role_was_persisted(
    disk_store: MemoryDiskStore, event: Event
) -> None:
    engine, users, _, _ = await engine_setup(disk_store, event, admin=True)
    engine.transport = FailOnceTransport()
    await users.save(
        TelegramUser(
            tg_id=2,
            telegram_handle="@target_player",
            full_name="Петрова Анна",
            vk_url="https://vk.com/anna",
            crossplay=True,
            larp_experience=False,
            needs_pass=False,
        )
    )
    await engine.handle(inbound(1, GRANT_GAMEMASTER))
    await engine.handle(inbound(2, "admin:gamemaster:telegram", callback=True))
    grant_message = inbound(3, "@target_player")

    with pytest.raises(RuntimeError, match="temporary transport failure"):
        await engine.handle(grant_message)
    persisted = await users.get(Platform.TELEGRAM, 2)
    assert persisted is not None and persisted.is_gamemaster
    assert persisted.last_delivery_operation_id is None

    response = await engine.handle(grant_message)

    assert response.text == "✅ Пользователь назначен модератором в Telegram."
    assert isinstance(engine.transport, FailOnceTransport)
    assert len(engine.transport.sent) == 1
    assert engine.transport.sent[0][3] == GAMEMASTER_NOTIFICATION
    assert engine.transport.sent[0][4] == (Button(label=ADMIN_MENU, value=ADMIN_MENU),)


@pytest.mark.asyncio
async def test_gamemaster_cannot_grant_gamemaster_role(disk_store: MemoryDiskStore, event: Event) -> None:
    engine, _, _, _ = await engine_setup(disk_store, event, gamemaster=True)

    response = await engine.handle(inbound(1, GRANT_GAMEMASTER))

    assert response.text == "Недостаточно прав."


@pytest.mark.asyncio
async def test_admin_lists_and_removes_moderators_with_pagination_and_notification(
    disk_store: MemoryDiskStore, event: Event
) -> None:
    engine, users, _, _ = await engine_setup(disk_store, event, admin=True)
    for target_id in range(2, 14):
        await users.save(
            TelegramUser(
                tg_id=target_id,
                telegram_handle=f"@moderator_{target_id}",
                full_name=f"Модератор {target_id:02d}",
                vk_url=f"https://vk.com/id{target_id}",
                crossplay=True,
                larp_experience=False,
                needs_pass=False,
                is_gamemaster=True,
            )
        )

    menu = await engine.handle(inbound(1, ADMIN))
    assert MANAGE_MODERATORS in {button.value for button in menu.buttons}
    role_menu = await engine.handle(inbound(2, MANAGE_MODERATORS, callback=True))
    assert {GRANT_GAMEMASTER, REVOKE_GAMEMASTER, LIST_GAMEMASTERS} <= {button.value for button in role_menu.buttons}

    first_page = await engine.handle(inbound(3, LIST_GAMEMASTERS, callback=True))
    profile_buttons = [button for button in first_page.buttons if button.value.startswith("mod:view:")]
    assert len(profile_buttons) == PAGE_SIZE
    assert any(button.value == f"mod:list-page:{PAGE_SIZE}" for button in first_page.buttons)
    moderator_button = next(button for button in profile_buttons if button.value == "mod:view:t:2")
    profile = await engine.handle(inbound(4, moderator_button.value, callback=True))
    assert "Модератор" in profile.text
    assert "https://t.me/moderator_" in profile.text
    assert "https://vk.com/id" in profile.text

    returned = await engine.handle(inbound(5, profile.buttons[0].value, callback=True))
    await engine.handle(
        inbound(
            6, next(button.value for button in returned.buttons if button.value == MANAGE_MODERATORS), callback=True
        )
    )
    removal = await engine.handle(inbound(7, REVOKE_GAMEMASTER, callback=True))
    target_button = next(button for button in removal.buttons if button.value == "mod:remove-pick:t:2")
    warning = await engine.handle(inbound(8, target_button.value, callback=True))
    assert "Снять полномочия модератора" in warning.text
    removed = await engine.handle(inbound(9, "mod:remove-confirm", callback=True))

    target = await users.get(Platform.TELEGRAM, 2)
    assert target is not None and not target.is_gamemaster
    assert removed.text == "✅ Полномочия модератора сняты."
    assert isinstance(engine.transport, MemoryDeferredTransport)
    assert engine.transport.sent[-1][1:] == (
        2,
        "gamemaster-revoke:telegram:2:9",
        GAMEMASTER_REVOKED_NOTIFICATION,
        (),
    )


@pytest.mark.asyncio
async def test_created_game_confirmation_includes_all_table_links(disk_store: MemoryDiskStore, event: Event) -> None:
    engine, users, publisher, _ = await engine_setup(disk_store, event, admin=True)
    creator = await users.get(Platform.TELEGRAM, 1)
    assert isinstance(creator, TelegramUser)
    creator.needs_pass = True
    creator.pass_details = PassDetails(
        surname_cyrillic="Иванов",
        name_cyrillic="Иван",
        patronym_cyrillic="-",
        foreigner=False,
        mobile_phone="+7 999 123-45-67",
        email="creator@example.com",
    )
    await users.save(creator)

    prompt = await engine.handle(inbound(1, "➕ Создать игру"))
    assert prompt.text == "Введите название игры:"
    amount_prompt = await engine.handle(inbound(2, "Бал в зимнем дворце"))
    assert "DD.MM.YY" in amount_prompt.text
    assert amount_prompt.buttons[0] == Button(label="Следующая суббота", value="admin:date:next-saturday")
    invalid_date = await engine.handle(inbound(3, "31.02.26"))
    assert "Некорректная дата" in invalid_date.text
    assert invalid_date.buttons == amount_prompt.buttons
    close_prompt = await engine.handle(inbound(4, "14.11.26"))
    assert close_prompt.text.startswith("Хотите ли вы запланировать закрытие игры?")
    assert close_prompt.buttons == [
        Button(label="03:00 ночи после игры", value="create:close:next-night"),
        Button(label="Не хочу планировать закрытие", value="create:close:cancel"),
    ]
    amount_prompt = await engine.handle(inbound(40, "create:close:cancel", callback=True))
    amount_prompt = await engine.handle(inbound(4001, "rq:create:no", callback=True))
    assert amount_prompt.text == "Введите количество игроков (от 1 до 10000):"
    invalid = await engine.handle(inbound(5, "много"))
    assert invalid.text == "Введите целое количество игроков от 1 до 10000:"
    question = await engine.handle(inbound(6, "24"))
    assert question.text == CREATION_MASTER_QUESTION
    assert question.buttons == [
        Button(label=CREATE_AS_MASTER, value="create:master-self"),
        Button(label=CREATE_WITH_OTHER_MASTER, value="create:master-pick"),
        Button(label=CREATE_WITHOUT_MASTER, value="create:master-later"),
    ]
    assert [candidate.name for candidate in await engine.events.list_page(limit=10)] == [event.name]
    schedule_question = await engine.handle(inbound(7, "create:master-self", callback=True))
    assert schedule_question.text == SCHEDULE_REGISTRATION_QUESTION
    assert schedule_question.buttons == [
        Button(label="Да", value="create:schedule:yes"),
        Button(label="Нет", value="create:schedule:no"),
    ]
    confirmation_question = await engine.handle(inbound(8, "create:schedule:no", callback=True))
    assert confirmation_question.text == SCHEDULE_CONFIRMATION_QUESTION
    response = await engine.handle(inbound(80, "create:confirmation:no", callback=True))

    created_events = await engine.events.list_page(limit=10)
    created = next(candidate for candidate in created_events if candidate.name == "Бал в зимнем дворце")
    assert created.master_table_resource_path.endswith("/master_table_Бал в зимнем дворце.xlsx")
    assert created.game_date == date(2026, 11, 14)
    assert created.player_amount == 24
    assert created.registration_open_at is None
    assert created.signup_token is not None
    assert created.signup_token.startswith("Bal_v_zimnem_dvortse_14_11_2026_")
    assert len(created.signup_token.rsplit("_", 1)[1]) == 3
    assert created.telegram_post_url is None
    assert created.vk_post_url is None
    assert created.public_table_resource_path is not None
    assert created.public_table_resource_path.endswith("/public_table_Бал в зимнем дворце.xlsx")
    assert created.pass_table_resource_path == f"disk:/larp-bot/passes/{created.event_id}.xlsx"
    assert created.pass_table_public_url is not None
    for path in (created.master_table_resource_path, created.public_table_resource_path):
        workbook = load_workbook(BytesIO(disk_store.files[path]))
        try:
            assert workbook.active.cell(26, 1).value == "ЗАПАС"
        finally:
            workbook.close()
    pass_workbook = load_workbook(BytesIO(disk_store.files[created.pass_table_resource_path]))
    try:
        assert pass_workbook.active.cell(2, 1).value == "Иванов"
    finally:
        pass_workbook.close()
    assert response.text.count("https://disk.example/public/") == 3
    assert MASTER_TABLE_DISCLAIMER in response.text
    assert "Публичная таблица (без контактов Telegram и VK)" in response.text
    assert "Административная таблица" in response.text
    assert "Таблица пропусков" in response.text
    assert f"https://t.me/rolebot_test_bot?start={created.signup_token}" in response.text
    assert "VK — открыть чат с ботом:" in response.text
    assert "https://vk.me/club42" in response.text
    assert "vk.me/club42?" not in response.text
    assert "https://vk.com/write-" not in response.text
    assert response.buttons == [Button(label="⬅️ Назад", value=f"ag:manage:{created.event_id}")]
    assert await engine.events.list_leaders(created.event_id) == [
        BotIdentity(platform=Platform.TELEGRAM, platform_user_id=1)
    ]

    assert "Дата игры: 14.11.26" in response.text
    management = await engine.handle(inbound(9, response.buttons[0].value, callback=True))
    assert "Управление игрой «Бал в зимнем дворце» (14.11.26)" in management.text
    assert GAME_FILES in [button.label for button in management.buttons]
    files = await engine.handle(inbound(90, f"ag:files:{created.event_id}", callback=True))
    assert EVENT_TABLES in [button.label for button in files.buttons]
    tables = await engine.handle(inbound(10, f"ag:tables:{created.event_id}", callback=True))
    assert tables.text.count("https://disk.example/public/") == 3
    assert MASTER_TABLE_DISCLAIMER in tables.text
    assert "Публичная таблица (без контактов Telegram и VK)" in tables.text
    assert "Административная таблица" in tables.text
    assert "Таблица пропусков" in tables.text
    assert not tables.deferred and not tables.command_enqueued
    assert publisher.commands == []


@pytest.mark.asyncio
async def test_admin_can_choose_next_saturday_as_game_date(
    monkeypatch: pytest.MonkeyPatch,
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    next_saturday = date(2026, 9, 19)
    monkeypatch.setattr("larp_bot.application.conversation_admin_dialog.next_saturday_game_date", lambda: next_saturday)
    engine, users, _, _ = await engine_setup(disk_store, event, admin=True)

    await engine.handle(inbound(1, "➕ Создать игру"))
    date_prompt = await engine.handle(inbound(2, "Игра в субботу"))
    close_prompt = await engine.handle(inbound(3, date_prompt.buttons[0].value, callback=True))
    amount_prompt = await engine.handle(inbound(30, "create:close:cancel", callback=True))
    amount_prompt = await engine.handle(inbound(3001, "rq:create:no", callback=True))

    creator = await users.get(Platform.TELEGRAM, 1)
    assert creator is not None
    assert close_prompt.text.startswith("Хотите ли вы запланировать закрытие игры?")
    assert amount_prompt.text == "Введите количество игроков (от 1 до 10000):"
    assert creator.dialog_context["game_date"] == next_saturday.isoformat()


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", [Platform.TELEGRAM, Platform.VK])
@pytest.mark.parametrize(
    ("now", "registration_open_at"),
    [
        (datetime(2026, 9, 29, 8, tzinfo=UTC), datetime(2026, 10, 2, 18, tzinfo=MOSCOW_TIMEZONE)),
        (datetime(2026, 10, 2, 22, tzinfo=UTC), None),
    ],
)
async def test_standard_game_shortcut_creates_the_displayed_saturday_with_a_schedule(
    monkeypatch: pytest.MonkeyPatch,
    disk_store: MemoryDiskStore,
    event: Event,
    platform: Platform,
    now: datetime,
    registration_open_at: datetime | None,
) -> None:
    class FixedTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr("larp_bot.application.deadlines.datetime", FixedTime)
    monkeypatch.setattr("larp_bot.application.conversation_admin_creation.datetime", FixedTime)
    engine, users, _, _ = await engine_setup(disk_store, event, admin=True, vk_admin_ids={1})
    if platform is Platform.VK:
        await users.save(VkUser(vk_id=1))
    identity = BotIdentity(platform=platform, platform_user_id=1)

    async def receive(update: int, value: str, *, callback: bool = False) -> BotResponse:
        message = inbound(update, value, callback=callback).model_copy(update={"identity": identity})
        return await engine.handle(message)

    async def click(update: int, response: BotResponse, index: int) -> BotResponse:
        if platform is Platform.VK:
            keyboard = vk_keyboard(response.buttons)
            assert keyboard is not None
            action = json.loads(keyboard)["buttons"][index][0]["action"]
            assert action["label"] == response.buttons[index].label
            return await engine.handle(
                parse_vk_event(
                    {
                        "event_id": str(update),
                        "object": {"from_id": 1, "text": action["label"], "payload": action["payload"]},
                    }
                )
            )
        inline = telegram_inline_payload(response, 1)
        deferred = CloudflareTelegramEgress._message_payload(1, response.text, response.buttons)
        assert deferred["reply_markup"] == inline["reply_markup"]
        callbacks = [row[0]["callback_data"] for row in inline["reply_markup"]["inline_keyboard"]]
        assert all(1 <= len(value.encode("utf-8")) <= 64 for value in callbacks)
        return await receive(update, decode_callback(callbacks[index]), callback=True)

    await receive(1, "➕ Создать игру")
    date_prompt = await receive(2, "Кабинетка Ёлка")
    assert date_prompt.buttons[1].label.endswith(" на 10.10.26")
    retry = await receive(3, "create:standard-date:2026-10-03", callback=True)
    assert "введите дату игры ещё раз" in retry.text
    assert retry.buttons == date_prompt.buttons
    question = await click(4, retry, 1)
    assert "Добавить дополнительный вопрос" in question.text
    await receive(5, "rq:create:no", callback=True)
    await receive(6, "25")
    preview = await receive(7, "create:master-self", callback=True)
    assert "Кабинетка Ёлка" in preview.text and "10.10.26" in preview.text
    assert ("сразу после создания" in preview.text) is (registration_open_at is None)
    assert "06.10.26 18:00" in preview.text
    assert "08.10.26 19:00" in preview.text
    assert "11.10.26 03:00" in preview.text
    assert len(await engine.events.list_page(limit=10)) == 1
    await click(8, preview, 0)

    created = next(row for row in await engine.events.list_page(limit=10) if row.name == "Кабинетка Ёлка")
    assert created.game_date == date(2026, 10, 10)
    assert created.player_amount == 25
    assert created.registration_open_at == registration_open_at
    assert created.confirmation_open_at == datetime(2026, 10, 6, 18, tzinfo=MOSCOW_TIMEZONE)
    assert created.confirmation_deadline == datetime(2026, 10, 8, 19, tzinfo=MOSCOW_TIMEZONE)
    assert created.scheduled_close_at == datetime(2026, 10, 11, 3, tzinfo=MOSCOW_TIMEZONE)
    assert await engine.events.list_leaders(created.event_id) == [identity]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("closing_value", "callback", "expected"),
    [
        ("create:close:next-night", True, datetime(2040, 11, 16, 3, tzinfo=MOSCOW_TIMEZONE)),
        ("17.11.40 04:00", False, datetime(2040, 11, 17, 4, tzinfo=MOSCOW_TIMEZONE)),
    ],
)
async def test_creator_can_schedule_automatic_closing_after_the_game_date(
    closing_value: str,
    callback: bool,
    expected: datetime,
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    engine, _, _, _ = await engine_setup(disk_store, event, gamemaster=True)

    await engine.handle(inbound(1, "➕ Создать игру"))
    await engine.handle(inbound(2, "Игра с автозакрытием"))
    close_prompt = await engine.handle(inbound(3, "15.11.40"))

    assert close_prompt.text == (
        "Хотите ли вы запланировать закрытие игры? Игра будет закрыта для регистрации, добавлена в статистику "
        "посещений и архивирована сама. Можете запланировать на ночь после игры, либо выбрать удобное вам время\n\n"
        "Введите время строго в формате DD.MM.YY HH:MM. Минуты должны быть 00. Время указывается по Москве."
    )
    same_day = await engine.handle(inbound(4, "15.11.40 23:00"))
    assert "строго после даты игры" in same_day.text
    invalid = await engine.handle(inbound(5, "17.11.2040 04:30"))
    assert "Минуты должны быть 00" in invalid.text

    non_hour = await engine.handle(inbound(50, "17.11.40 04:30"))
    assert "Минуты должны быть 00" in non_hour.text

    amount = await engine.handle(inbound(6, closing_value, callback=callback))
    amount = await engine.handle(inbound(601, "rq:create:no", callback=True))
    assert amount.text == "Введите количество игроков (от 1 до 10000):"
    await engine.handle(inbound(7, "20"))
    await engine.handle(inbound(8, "create:schedule:no", callback=True))
    await engine.handle(inbound(80, "create:confirmation:no", callback=True))

    created = next(
        candidate for candidate in await engine.events.list_page(limit=10) if candidate.name == "Игра с автозакрытием"
    )
    assert created.scheduled_close_at == expected


@pytest.mark.asyncio
async def test_creator_can_schedule_confirmation_opening_and_deadline(
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    engine, _, _, _ = await engine_setup(disk_store, event, gamemaster=True)

    await engine.handle(inbound(1, "➕ Создать игру"))
    await engine.handle(inbound(2, "Игра с расписанием"))
    await engine.handle(inbound(3, "17.11.40"))
    await engine.handle(inbound(4, "create:close:next-night", callback=True))
    await engine.handle(inbound(401, "rq:create:no", callback=True))
    await engine.handle(inbound(5, "20"))
    await engine.handle(inbound(6, "create:schedule:yes", callback=True))
    confirmation_question = await engine.handle(inbound(7, "01.10.40 18:00"))

    assert confirmation_question.text == SCHEDULE_CONFIRMATION_QUESTION
    opening_prompt = await engine.handle(inbound(8, "create:confirmation:yes", callback=True))
    assert "время открытия подтверждения" in opening_prompt.text
    assert "Минуты должны быть 00" in opening_prompt.text
    assert opening_prompt.buttons[0] == Button(
        label=TUESDAY_BEFORE_GAME_18,
        value="create:confirmation:tuesday",
    )
    non_hour = await engine.handle(inbound(80, "02.10.40 18:20"))
    assert "Минуты должны быть 00" in non_hour.text
    too_early = await engine.handle(inbound(9, "01.10.40 18:00"))
    assert "строго после регистрации" in too_early.text
    deadline_prompt = await engine.handle(inbound(10, opening_prompt.buttons[0].value, callback=True))
    assert "дедлайн подтверждения" in deadline_prompt.text
    thursday_button = next(button for button in deadline_prompt.buttons if button.label == "Четверг перед игрой 19:00")
    invalid_deadline = await engine.handle(inbound(11, "13.11.40 18:00"))
    assert "строго позже открытия" in invalid_deadline.text
    assert thursday_button in invalid_deadline.buttons
    response = await engine.handle(inbound(12, thursday_button.value, callback=True))

    created = next(
        candidate for candidate in await engine.events.list_page(limit=10) if candidate.name == "Игра с расписанием"
    )
    assert created.registration_open_at == datetime(2040, 10, 1, 18, tzinfo=MOSCOW_TIMEZONE)
    assert created.confirmation_open_at == datetime(2040, 11, 13, 18, tzinfo=MOSCOW_TIMEZONE)
    assert created.confirmation_deadline == datetime(2040, 11, 15, 19, tzinfo=MOSCOW_TIMEZONE)
    assert created.scheduled_close_at == datetime(2040, 11, 18, 3, tzinfo=MOSCOW_TIMEZONE)
    assert "Открытие подтверждения участия запланировано на 13.11.40 18:00 (МСК)" in response.text
    assert "Дедлайн: 15.11.40 19:00 (МСК)" in response.text


@pytest.mark.asyncio
async def test_master_can_manage_and_change_all_scheduled_events(
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    scheduled = event.model_copy(
        update={
            "status": EventStatus.CREATED,
            "game_date": date(2040, 11, 15),
            "registration_open_at": datetime(2040, 10, 1, 18, tzinfo=MOSCOW_TIMEZONE),
            "confirmation_open_at": datetime(2040, 11, 1, 18, tzinfo=MOSCOW_TIMEZONE),
            "confirmation_deadline": datetime(2040, 11, 14, 19, tzinfo=MOSCOW_TIMEZONE),
            "scheduled_close_at": datetime(2040, 11, 16, 3, tzinfo=MOSCOW_TIMEZONE),
        }
    )
    engine, _, _, _ = await engine_setup(disk_store, scheduled, admin=True)

    management = await engine.handle(inbound(1, f"ag:manage:{scheduled.event_id}", callback=True))
    schedule_button = next(button for button in management.buttons if button.label == "Запланированные события")
    menu = await engine.handle(inbound(2, schedule_button.value, callback=True))

    assert "Открытие регистрации: 01.10.40 18:00 (МСК)" in menu.text
    assert "Открытие подтверждения: 01.11.40 18:00 (МСК); дедлайн 14.11.40 19:00 (МСК)" in menu.text
    assert "Закрытие игры: 16.11.40 03:00 (МСК)" in menu.text

    await engine.handle(inbound(3, f"ag:schedule-registration:{scheduled.event_id}", callback=True))
    registration = await engine.handle(inbound(4, "02.10.40 18:00"))
    assert "✅ Время открытия регистрации сохранено" in registration.text

    confirmation_prompt = await engine.handle(
        inbound(5, f"ag:schedule-confirmation:{scheduled.event_id}", callback=True)
    )
    tuesday_button = Button(
        label=TUESDAY_BEFORE_GAME_18,
        value=f"ag:schedule-confirmation-tuesday:{scheduled.event_id}",
    )
    assert tuesday_button in confirmation_prompt.buttons
    await engine.handle(inbound(6, tuesday_button.value, callback=True))
    confirmation = await engine.handle(inbound(7, "14.11.40 20:00"))
    assert "✅ Время открытия подтверждения и дедлайн сохранены" in confirmation.text

    close_prompt = await engine.handle(inbound(8, f"ag:schedule-close:{scheduled.event_id}", callback=True))
    assert (
        Button(
            label="03:00 ночи после игры",
            value=f"ag:schedule-close-next-night:{scheduled.event_id}",
        )
        in close_prompt.buttons
    )
    assert (
        Button(
            label="Не хочу планировать закрытие",
            value=f"ag:schedule-clear-close:{scheduled.event_id}",
        )
        in close_prompt.buttons
    )
    closing = await engine.handle(inbound(9, "17.11.40 04:30"))
    assert "Минуты должны быть 00" in closing.text
    closing = await engine.handle(inbound(90, "17.11.40 04:00"))
    assert "✅ Время закрытия сохранено" in closing.text

    stored = await engine.events.get(scheduled.event_id)
    assert stored is not None
    assert stored.registration_open_at == datetime(2040, 10, 2, 18, tzinfo=MOSCOW_TIMEZONE)
    assert stored.confirmation_open_at == datetime(2040, 11, 13, 18, tzinfo=MOSCOW_TIMEZONE)
    assert stored.confirmation_deadline == datetime(2040, 11, 14, 20, tzinfo=MOSCOW_TIMEZONE)
    assert stored.scheduled_close_at == datetime(2040, 11, 17, 4, tzinfo=MOSCOW_TIMEZONE)

    cleared = await engine.handle(inbound(10, f"ag:schedule-clear-close:{scheduled.event_id}", callback=True))
    assert "✅ Запланированное закрытие отменено" in cleared.text
    await engine.handle(inbound(11, f"ag:schedule-clear-confirmation:{scheduled.event_id}", callback=True))
    registration_cleared = await engine.handle(
        inbound(12, f"ag:schedule-clear-registration:{scheduled.event_id}", callback=True)
    )
    assert "✅ Расписание отменено; регистрация открыта" in registration_cleared.text
    stored = await engine.events.get(scheduled.event_id)
    assert stored is not None
    assert stored.registration_open_at is None
    assert stored.confirmation_open_at is None
    assert stored.confirmation_deadline is None
    assert stored.scheduled_close_at is None


@pytest.mark.asyncio
async def test_privileged_user_can_schedule_registration_with_strict_moscow_time_input(
    disk_store: MemoryDiskStore, event: Event
) -> None:
    engine, users, _, _ = await engine_setup(disk_store, event, admin=True)
    await users.save(
        TelegramUser(
            tg_id=2,
            full_name="Петров Пётр",
            vk_url="https://vk.com/id2",
            crossplay=True,
            larp_experience=False,
            needs_pass=False,
        )
    )

    await engine.handle(inbound(1, "➕ Создать игру"))
    await engine.handle(inbound(2, "Отложенная игра"))
    await engine.handle(inbound(3, "15.11.40"))
    await engine.handle(inbound(30, "create:close:cancel", callback=True))
    await engine.handle(inbound(3001, "rq:create:no", callback=True))
    await engine.handle(inbound(4, "20"))
    await engine.handle(inbound(5, "create:master-self", callback=True))
    schedule = await engine.handle(inbound(6, "create:schedule:yes", callback=True))

    assert "DD.MM.YY HH:MM" in schedule.text
    assert "Время указывается по Москве" in schedule.text
    assert schedule.buttons == [
        Button(label="Ближайшая пятница 18:00", value="create:schedule:nearest-friday"),
        Button(label="Отмена", value="Отмена"),
    ]
    invalid = await engine.handle(inbound(7, "9.09.40 18:00"))
    assert "Некорректная дата и время" in invalid.text
    non_hour = await engine.handle(inbound(70, "31.12.40 18:20"))
    assert "Минуты должны быть 00" in non_hour.text
    past = await engine.handle(inbound(8, "01.01.20 18:00"))
    assert "строго позже текущего московского времени" in past.text
    assert [candidate.name for candidate in await engine.events.list_page(limit=10)] == [event.name]

    confirmation_question = await engine.handle(inbound(9, "31.12.40 18:00"))
    assert confirmation_question.text == SCHEDULE_CONFIRMATION_QUESTION
    created_response = await engine.handle(inbound(90, "create:confirmation:no", callback=True))
    created = next(
        candidate for candidate in await engine.events.list_page(limit=10) if candidate.name == "Отложенная игра"
    )
    assert created.registration_open_at == datetime(2040, 12, 31, 18, tzinfo=MOSCOW_TIMEZONE)
    assert "Открытие регистрации запланировано на 31.12.40 18:00 (МСК)" in created_response.text
    management = await engine.handle(inbound(10, created_response.buttons[0].value, callback=True))
    assert "Открытие регистрации: 31.12.40 18:00 (МСК)" in management.text

    hidden = await engine.handle(inbound(10, ENLIST, user_id=2))
    assert not any(button.value == f"select:enlist:{created.event_id}" for button in hidden.buttons)
    stale = await engine.handle(inbound(11, f"select:enlist:{created.event_id}", callback=True, user_id=2))
    assert stale.text == "Регистрация на эту игру откроется 31.12.40 18:00 (МСК)."

    assert isinstance(engine.events, MemoryEventRepository)
    engine.events.rows[created.event_id].registration_open_at = datetime(2020, 1, 1, tzinfo=UTC)
    visible = await engine.handle(inbound(12, ENLIST, user_id=2))
    assert any(button.value == f"select:enlist:{created.event_id}" for button in visible.buttons)


@pytest.mark.asyncio
async def test_nearest_friday_button_schedules_registration_and_cancel_aborts_creation(
    monkeypatch: pytest.MonkeyPatch,
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    friday = datetime(2026, 9, 18, 18, tzinfo=MOSCOW_TIMEZONE)
    monkeypatch.setattr("larp_bot.application.conversation_admin_creation.closest_friday_18", lambda: friday)
    engine, _, _, _ = await engine_setup(disk_store, event, gamemaster=True)

    await engine.handle(inbound(1, "➕ Создать игру"))
    await engine.handle(inbound(2, "Пятничная игра"))
    await engine.handle(inbound(3, "15.11.26"))
    await engine.handle(inbound(30, "create:close:cancel", callback=True))
    await engine.handle(inbound(3001, "rq:create:no", callback=True))
    await engine.handle(inbound(4, "20"))
    await engine.handle(inbound(5, "create:schedule:yes", callback=True))
    confirmation_question = await engine.handle(inbound(6, "create:schedule:nearest-friday", callback=True))
    assert confirmation_question.text == SCHEDULE_CONFIRMATION_QUESTION
    response = await engine.handle(inbound(60, "create:confirmation:no", callback=True))

    created = next(
        candidate for candidate in await engine.events.list_page(limit=10) if candidate.name == "Пятничная игра"
    )
    assert created.registration_open_at == friday
    assert "18.09.26 18:00 (МСК)" in response.text

    await engine.handle(inbound(7, "➕ Создать игру"))
    await engine.handle(inbound(8, "Отменённая игра"))
    await engine.handle(inbound(9, "15.11.26"))
    await engine.handle(inbound(90, "create:close:cancel", callback=True))
    await engine.handle(inbound(9001, "rq:create:no", callback=True))
    await engine.handle(inbound(10, "20"))
    menu = await engine.handle(inbound(11, "create:schedule:yes", callback=True))
    cancelled = await engine.handle(inbound(12, menu.buttons[-1].value, callback=True))

    assert cancelled.text == "Действие отменено."
    assert not any(candidate.name == "Отменённая игра" for candidate in await engine.events.list_page(limit=10))


@pytest.mark.asyncio
async def test_gamemaster_created_game_seeds_only_its_creator(disk_store: MemoryDiskStore, event: Event) -> None:
    engine, _, _, _ = await engine_setup(
        disk_store,
        event,
        gamemaster=True,
        tg_admin_ids={20},
        vk_admin_ids={30},
    )

    await engine.handle(inbound(1, "➕ Создать игру"))
    await engine.handle(inbound(2, "Новая игра"))
    await engine.handle(inbound(3, "15.11.26"))
    await engine.handle(inbound(30, "create:close:cancel", callback=True))
    await engine.handle(inbound(3001, "rq:create:no", callback=True))
    question = await engine.handle(inbound(4, "20"))
    assert question.text == SCHEDULE_REGISTRATION_QUESTION
    confirmation_question = await engine.handle(inbound(5, "create:schedule:no", callback=True))
    assert confirmation_question.text == SCHEDULE_CONFIRMATION_QUESTION
    response = await engine.handle(inbound(50, "create:confirmation:no", callback=True))

    assert response.text.startswith("✅ Игра создана.")
    assert response.text.count("https://disk.example/public/") == 3
    created = next(candidate for candidate in await engine.events.list_page(limit=10) if candidate.name == "Новая игра")
    leaders = await engine.events.list_leaders(created.event_id)
    assert {(leader.platform, leader.platform_user_id) for leader in leaders} == {
        (Platform.TELEGRAM, 1),
    }


@pytest.mark.asyncio
async def test_game_creation_returns_pending_while_production_upload_runs_asynchronously(event: Event) -> None:
    disk_store = DeferredMemoryDiskStore()
    engine, _, _, _ = await engine_setup(disk_store, event, gamemaster=True)

    await engine.handle(inbound(1, "➕ Создать игру"))
    await engine.handle(inbound(2, "Новая асинхронная игра"))
    await engine.handle(inbound(3, "15.11.26"))
    await engine.handle(inbound(30, "create:close:cancel", callback=True))
    await engine.handle(inbound(3001, "rq:create:no", callback=True))
    await engine.handle(inbound(4, "20"))
    await engine.handle(inbound(5, "create:schedule:no", callback=True))
    response = await engine.handle(inbound(50, "create:confirmation:no", callback=True))

    assert response.deferred and response.silent and response.text == ""
    assert not any(candidate.name == "Новая асинхронная игра" for candidate in await engine.events.list_page(limit=10))
    assert isinstance(engine.transport, MemoryDeferredTransport)
    assert engine.transport.sent[-1][3] == "⏳ Файлы игры создаются. Бот пришлёт ссылки, когда загрузка завершится."
    files, callback = disk_store.jobs[-1]
    assert [file.role for file in files] == ["master", "public", "pass"]
    assert callback is not None and callback["kind"] == "event_created"
    assert callback["requester"] == {"platform": "telegram", "user_id": 1, "profile_user_id": 1}


@pytest.mark.asyncio
async def test_admin_creates_game_without_masters_and_assigns_one_later(
    disk_store: MemoryDiskStore, event: Event
) -> None:
    engine, users, _, _ = await engine_setup(disk_store, event, admin=True)
    await users.save(
        TelegramUser(
            tg_id=2,
            telegram_handle="@moderator_2",
            full_name="Модератор 02",
            vk_url="https://vk.com/id2",
            crossplay=True,
            larp_experience=False,
            needs_pass=False,
            is_gamemaster=True,
        )
    )

    await engine.handle(inbound(1, "➕ Создать игру"))
    await engine.handle(inbound(2, "Игра без мастеров"))
    await engine.handle(inbound(3, "15.11.26"))
    await engine.handle(inbound(30, "create:close:cancel", callback=True))
    await engine.handle(inbound(3001, "rq:create:no", callback=True))
    master_question = await engine.handle(inbound(4, "20"))
    schedule_question = await engine.handle(inbound(5, "create:master-later", callback=True))
    await engine.handle(inbound(6, "create:schedule:no", callback=True))
    response = await engine.handle(inbound(60, "create:confirmation:no", callback=True))

    assert Button(label=CREATE_WITHOUT_MASTER, value="create:master-later") in master_question.buttons
    assert schedule_question.text == SCHEDULE_REGISTRATION_QUESTION
    created = next(
        candidate for candidate in await engine.events.list_page(limit=10) if candidate.name == "Игра без мастеров"
    )
    assert await engine.events.list_leaders(created.event_id) == []
    assert "Мастера: пока не назначены" in response.text

    masters = await engine.handle(inbound(7, f"ag:masters:{created.event_id}", callback=True))
    assert ADD_EVENT_LEADER in {button.label for button in masters.buttons}
    await engine.handle(inbound(8, f"master:add:{created.event_id}", callback=True))
    added = await engine.handle(inbound(9, "master:add-pick:t:2", callback=True))

    assert added.text == "✅ Модератор добавлен мастером игры «Игра без мастеров» (15.11.26)."
    assert await engine.events.list_leaders(created.event_id) == [
        BotIdentity(platform=Platform.TELEGRAM, platform_user_id=2)
    ]


@pytest.mark.asyncio
async def test_admin_created_game_can_pick_another_moderator_or_admin_as_its_first_master(
    disk_store: MemoryDiskStore, event: Event
) -> None:
    engine, users, _, _ = await engine_setup(disk_store, event, admin=True, tg_admin_ids={20})
    for target_id in (*range(2, 8), 20):
        await users.save(
            TelegramUser(
                tg_id=target_id,
                telegram_handle=f"@privileged_{target_id}",
                full_name=f"Мастер {target_id:02d}",
                vk_url=f"https://vk.com/id{target_id}",
                crossplay=True,
                larp_experience=False,
                needs_pass=False,
                is_gamemaster=target_id != 20,
            )
        )

    await engine.handle(inbound(1, "➕ Создать игру"))
    await engine.handle(inbound(2, "Новая игра"))
    await engine.handle(inbound(3, "15.11.26"))
    await engine.handle(inbound(30, "create:close:cancel", callback=True))
    await engine.handle(inbound(3001, "rq:create:no", callback=True))
    await engine.handle(inbound(4, "20"))
    first_page = await engine.handle(inbound(5, "create:master-pick", callback=True))
    second_page = await engine.handle(inbound(6, "create:master-page:5", callback=True))

    assert first_page.text == (
        "Выберите привилегированного пользователя, который станет первым мастером игры «Новая игра» (15.11.26):"
    )
    assert [button.value for button in first_page.buttons] == [
        *(f"create:master:t:{target_id}" for target_id in range(2, 7)),
        "create:master-direct",
        "create:master-page:5",
        "create:master-choice",
    ]
    assert [button.label for button in second_page.buttons] == [
        "Мастер 07 · TG",
        "Мастер 20 · TG",
        "🔗 Ввести профиль Telegram или VK",
        PAGE_BACK,
        "Отмена",
    ]
    assert [candidate.name for candidate in await engine.events.list_page(limit=10)] == [event.name]

    schedule_question = await engine.handle(inbound(7, "create:master:t:20", callback=True))
    assert schedule_question.text == SCHEDULE_REGISTRATION_QUESTION
    await engine.handle(inbound(8, "create:schedule:no", callback=True))
    response = await engine.handle(inbound(80, "create:confirmation:no", callback=True))

    created = next(candidate for candidate in await engine.events.list_page(limit=10) if candidate.name == "Новая игра")
    assert await engine.events.list_leaders(created.event_id) == [
        BotIdentity(platform=Platform.TELEGRAM, platform_user_id=20)
    ]
    assert response.text.startswith("✅ Игра создана.")
    assert "Мастер: Мастер 20 · TG" in response.text
    assert response.text.count("https://disk.example/public/") == 3
    assert response.buttons == [Button(label=BACK, value=f"ag:manage:{created.event_id}")]
    assert isinstance(engine.transport, MemoryDeferredTransport)
    assert engine.transport.sent == [
        (
            Platform.TELEGRAM,
            20,
            f"leader-grant:{created.event_id}:telegram:20:80",
            "Вы добавлены мастером игры «Новая игра» (15.11.26).",
            (Button(label="Управление игрой", value=f"ag:manage:{created.event_id}"),),
        )
    ]


@pytest.mark.asyncio
async def test_admin_created_game_master_notification_retry_does_not_create_a_second_game(
    disk_store: MemoryDiskStore, event: Event
) -> None:
    engine, users, _, _ = await engine_setup(disk_store, event, admin=True)
    engine.transport = FailOnceTransport()
    await users.save(
        TelegramUser(
            tg_id=2,
            telegram_handle="@moderator_2",
            full_name="Петрова Анна",
            vk_url="https://vk.com/anna",
            crossplay=True,
            larp_experience=False,
            needs_pass=False,
            is_gamemaster=True,
        )
    )
    await engine.handle(inbound(1, "➕ Создать игру"))
    await engine.handle(inbound(2, "Новая игра"))
    await engine.handle(inbound(3, "15.11.26"))
    await engine.handle(inbound(30, "create:close:cancel", callback=True))
    await engine.handle(inbound(3001, "rq:create:no", callback=True))
    await engine.handle(inbound(4, "20"))
    await engine.handle(inbound(5, "create:master-pick", callback=True))
    await engine.handle(inbound(6, "create:master:t:2", callback=True))
    await engine.handle(inbound(7, "create:schedule:no", callback=True))
    create = inbound(70, "create:confirmation:no", callback=True)

    with pytest.raises(RuntimeError, match="temporary transport failure"):
        await engine.handle(create)
    response = await engine.handle(create)

    created = [candidate for candidate in await engine.events.list_page(limit=10) if candidate.name == "Новая игра"]
    assert len(created) == 1
    assert await engine.events.list_leaders(created[0].event_id) == [
        BotIdentity(platform=Platform.TELEGRAM, platform_user_id=2)
    ]
    assert response.text.startswith("✅ Игра создана.")
    assert isinstance(engine.transport, FailOnceTransport)
    assert [sent[2] for sent in engine.transport.sent] == [f"leader-grant:{created[0].event_id}:telegram:2:70"]


@pytest.mark.asyncio
async def test_admin_can_promote_profile_link_while_selecting_the_first_master(
    disk_store: MemoryDiskStore, event: Event
) -> None:
    engine, users, _, _ = await engine_setup(disk_store, event, admin=True)
    await users.save(
        TelegramUser(
            tg_id=2,
            telegram_handle="@ordinary_user",
            full_name="Петрова Анна",
            vk_url="https://vk.com/anna",
            crossplay=True,
            larp_experience=False,
            needs_pass=False,
        )
    )

    await engine.handle(inbound(1, "➕ Создать игру"))
    await engine.handle(inbound(2, "Новая игра"))
    await engine.handle(inbound(3, "15.11.26"))
    await engine.handle(inbound(30, "create:close:cancel", callback=True))
    await engine.handle(inbound(3001, "rq:create:no", callback=True))
    await engine.handle(inbound(4, "20"))
    picker = await engine.handle(inbound(5, "create:master-pick", callback=True))
    platform = await engine.handle(inbound(6, "create:master-direct", callback=True))
    profile = await engine.handle(inbound(7, "create:master-platform:telegram", callback=True))
    question = await engine.handle(inbound(8, "https://t.me/ordinary_user"))

    assert any(button.value == "create:master-direct" for button in picker.buttons)
    assert platform.text == "Выберите бот, которым пользуется будущий мастер:"
    assert "@username будущего мастера" in profile.text
    assert question.text == (
        "«Петрова Анна» пока не является модератором. Назначить этого пользователя модератором "
        "и добавить мастером игры «Новая игра» (15.11.26)?"
    )
    assert [button.value for button in question.buttons] == [
        "create:master-promote:yes",
        "create:master-promote:no",
    ]

    schedule = await engine.handle(inbound(9, "create:master-promote:yes", callback=True))
    promoted = await users.get(Platform.TELEGRAM, 2)

    assert schedule.text == SCHEDULE_REGISTRATION_QUESTION
    assert promoted is not None and promoted.is_gamemaster
    assert isinstance(engine.transport, MemoryDeferredTransport)
    assert engine.transport.sent == [
        (
            Platform.TELEGRAM,
            2,
            "gamemaster-grant:telegram:2:9",
            GAMEMASTER_NOTIFICATION,
            (Button(label=ADMIN_MENU, value=ADMIN_MENU),),
        )
    ]

    await engine.handle(inbound(10, "create:schedule:no", callback=True))
    response = await engine.handle(inbound(100, "create:confirmation:no", callback=True))
    created = next(candidate for candidate in await engine.events.list_page(limit=10) if candidate.name == "Новая игра")

    assert response.text.startswith("✅ Игра создана.")
    assert await engine.events.list_leaders(created.event_id) == [
        BotIdentity(platform=Platform.TELEGRAM, platform_user_id=2)
    ]
    assert engine.transport.sent[-1][2] == f"leader-grant:{created.event_id}:telegram:2:100"


@pytest.mark.asyncio
async def test_admin_declines_profile_promotion_and_is_prompted_to_choose_another_first_master(
    disk_store: MemoryDiskStore, event: Event
) -> None:
    engine, users, _, _ = await engine_setup(disk_store, event, admin=True)
    await users.save(
        TelegramUser(
            tg_id=2,
            telegram_handle="@ordinary_user",
            full_name="Петрова Анна",
            vk_url="https://vk.com/anna",
            crossplay=True,
            larp_experience=False,
            needs_pass=False,
        )
    )

    await engine.handle(inbound(1, "➕ Создать игру"))
    await engine.handle(inbound(2, "Новая игра"))
    await engine.handle(inbound(3, "15.11.26"))
    await engine.handle(inbound(30, "create:close:cancel", callback=True))
    await engine.handle(inbound(3001, "rq:create:no", callback=True))
    await engine.handle(inbound(4, "20"))
    await engine.handle(inbound(5, "create:master-pick", callback=True))
    await engine.handle(inbound(6, "create:master-direct", callback=True))
    await engine.handle(inbound(7, "create:master-platform:telegram", callback=True))
    await engine.handle(inbound(8, "@ordinary_user"))
    cancelled = await engine.handle(inbound(9, "create:master-promote:no", callback=True))
    target = await users.get(Platform.TELEGRAM, 2)

    assert cancelled.text.startswith("Добавление мастера отменено. Выберите другого пользователя.")
    assert any(button.value == "create:master-direct" for button in cancelled.buttons)
    assert target is not None and not target.is_gamemaster
    assert [candidate.name for candidate in await engine.events.list_page(limit=10)] == [event.name]
    assert isinstance(engine.transport, MemoryDeferredTransport)
    assert engine.transport.sent == []


@pytest.mark.asyncio
async def test_admin_creation_master_picker_returns_to_question_and_rechecks_admin_role(
    disk_store: MemoryDiskStore, event: Event
) -> None:
    engine, _, _, _ = await engine_setup(disk_store, event, admin=True)
    await engine.handle(inbound(1, "➕ Создать игру"))
    await engine.handle(inbound(2, "Новая игра"))
    await engine.handle(inbound(3, "15.11.26"))
    await engine.handle(inbound(30, "create:close:cancel", callback=True))
    await engine.handle(inbound(3001, "rq:create:no", callback=True))
    await engine.handle(inbound(4, "20"))

    empty = await engine.handle(inbound(5, "create:master-pick", callback=True))
    question = await engine.handle(inbound(6, "create:master-choice", callback=True))

    assert empty.text == (
        "Нет других привилегированных пользователей, которых можно выбрать мастером. "
        "Можно ввести Telegram- или VK-профиль напрямую."
    )
    assert empty.buttons == [
        Button(label="🔗 Ввести профиль Telegram или VK", value="create:master-direct"),
        Button(label="Отмена", value="create:master-choice"),
    ]
    assert question.text == CREATION_MASTER_QUESTION

    assert isinstance(engine.admins, StaticAdminProvider)
    engine.admins.tg_ids.clear()
    engine.admins.tg_gamemaster_ids.add(1)
    denied = await engine.handle(inbound(7, "create:master-self", callback=True))

    assert denied.text == "Недостаточно прав."
    assert [candidate.name for candidate in await engine.events.list_page(limit=10)] == [event.name]


@pytest.mark.asyncio
async def test_admin_controls_existing_game_without_becoming_its_master(
    disk_store: MemoryDiskStore, event: Event
) -> None:
    signup_token = "Lesnoi_predel_14_11_2026_A7z"
    linked_event = event.model_copy(update={"signup_token": signup_token})
    engine, _, _, _ = await engine_setup(
        disk_store,
        linked_event,
        admin=True,
        tg_admin_ids={20},
        vk_admin_ids={30},
    )

    games = await engine.handle(inbound(1, MANAGE_GAMES))
    selected = await engine.handle(inbound(2, f"ag:manage:{event.event_id}", callback=True))

    assert event.name in next(button.label for button in games.buttons if button.value.startswith("ag:manage:"))
    assert f"Управление игрой «{event.name}»" in selected.text
    assert f"Количество игроков: {event.player_amount}" in selected.text
    assert f"Ссылка для записи: https://t.me/rolebot_test_bot?start={signup_token}" in selected.text
    assert EDIT_GAME in {button.label for button in selected.buttons}
    edit_menu = await engine.handle(inbound(20, f"ag:edit:{event.event_id}", callback=True))
    assert {CHANGE_STATUS, CHANGE_GAME_DETAILS} <= {button.label for button in edit_menu.buttons}
    assert await engine.events.list_leaders(event.event_id) == []


@pytest.mark.asyncio
async def test_game_master_can_change_player_amount(disk_store: MemoryDiskStore, event: Event) -> None:
    engine, _, publisher, _ = await engine_setup(disk_store, event, gamemaster=True)
    await engine.events.add_leader(
        event.event_id,
        BotIdentity(platform=Platform.TELEGRAM, platform_user_id=1),
    )

    management = await engine.handle(inbound(1, f"ag:manage:{event.event_id}", callback=True))
    edit_menu_button = next(button for button in management.buttons if button.label == EDIT_GAME)
    edit_menu = await engine.handle(inbound(10, edit_menu_button.value, callback=True))
    amount_button = next(button for button in edit_menu.buttons if button.label == CHANGE_PLAYER_AMOUNT)
    prompt = await engine.handle(inbound(2, amount_button.value, callback=True))
    invalid = await engine.handle(inbound(3, "0"))
    accepted = await engine.handle(inbound(4, "24"))

    assert prompt.text == (
        f"Текущее количество игроков: {event.player_amount}.\n\nВведите новое количество игроков (от 1 до 10000):"
    )
    assert invalid.text == "Введите целое количество игроков от 1 до 10000:"
    assert accepted.text == "⏳ Изменение количества игроков принято в обработку."
    assert accepted.deferred and accepted.command_enqueued
    queued = publisher.commands[-1]
    assert queued.operation is Operation.UPDATE_PLAYER_AMOUNT
    assert queued.participant_key is None
    assert queued.payload == PlayerAmountPayload(player_amount=24)
    assert queued.reply_context.text_success == f"Количество игроков игры «{event.name}» изменено: 24."


@pytest.mark.asyncio
async def test_game_master_can_change_game_name_and_date(disk_store: MemoryDiskStore, event: Event) -> None:
    event.game_date = date(2026, 11, 14)
    engine, _, publisher, _ = await engine_setup(disk_store, event, gamemaster=True)
    await engine.events.add_leader(
        event.event_id,
        BotIdentity(platform=Platform.TELEGRAM, platform_user_id=1),
    )

    management = await engine.handle(inbound(1, f"ag:manage:{event.event_id}", callback=True))
    edit_menu_button = next(button for button in management.buttons if button.label == EDIT_GAME)
    edit_menu = await engine.handle(inbound(10, edit_menu_button.value, callback=True))
    details_button = next(button for button in edit_menu.buttons if button.label == CHANGE_GAME_DETAILS)
    name_prompt = await engine.handle(inbound(2, details_button.value, callback=True))
    empty_name = await engine.handle(inbound(3, " "))
    date_prompt = await engine.handle(inbound(4, "  Новый предел  "))
    invalid_date = await engine.handle(inbound(5, "21/11/26"))
    accepted = await engine.handle(inbound(6, "21.11.26"))

    assert name_prompt.text == f"Текущее название: {event.name}.\n\nВведите новое название игры:"
    assert empty_name.text == "Название игры не может быть пустым. Введите новое название:"
    assert date_prompt.text == (
        "Текущая дата игры: 14.11.26.\n\nВведите новую дату строго в формате DD.MM.YY или нажмите «Следующая суббота»."
    )
    assert invalid_date.text.startswith("Некорректная дата. Попробуйте ещё раз.")
    assert accepted.text == "⏳ Изменение названия и даты принято в обработку."
    assert accepted.deferred and accepted.command_enqueued
    queued = publisher.commands[-1]
    assert queued.operation is Operation.UPDATE_EVENT_DETAILS
    assert queued.participant_key is None
    assert queued.payload == EventDetailsPayload(name="Новый предел", game_date=date(2026, 11, 21))
    assert queued.reply_context.text_success == "Название и дата игры изменены: «Новый предел» (21.11.26)."
    assert queued.reply_context.buttons == [Button(label=BACK, value=f"ag:edit:{event.event_id}")]


@pytest.mark.asyncio
async def test_admin_can_join_and_leave_game_masters_without_losing_control_or_pass_sync(
    disk_store: MemoryDiskStore, event: Event
) -> None:
    engine, users, _, _ = await engine_setup(disk_store, event, admin=True)
    admin = await users.get(Platform.TELEGRAM, 1)
    assert isinstance(admin, TelegramUser)
    admin.needs_pass = True
    admin.pass_details = PassDetails(
        surname_cyrillic="Иванов",
        name_cyrillic="Иван",
        patronym_cyrillic="-",
        foreigner=False,
        mobile_phone="+7 999 123-45-67",
        email="admin@example.com",
    )
    await users.save(admin)

    await engine.administration.create_pass_table(event.event_id)
    stored_event = await engine.events.get(event.event_id)
    assert stored_event is not None and stored_event.pass_table_resource_path is not None
    pass_path = stored_event.pass_table_resource_path
    initial = load_workbook(BytesIO(disk_store.files[pass_path]))
    try:
        assert initial.active.max_row == 1
    finally:
        initial.close()

    management = await engine.handle(inbound(1, f"ag:manage:{event.event_id}", callback=True))
    assert EDIT_GAME in {button.label for button in management.buttons}
    masters = await engine.handle(inbound(2, f"ag:masters:{event.event_id}", callback=True))
    self_add = next(button for button in masters.buttons if button.label == ADD_SELF_EVENT_LEADER)
    added = await engine.handle(inbound(3, self_add.value, callback=True))

    assert added.text == f"✅ Администратор добавлен мастером игры «{event.name}»."
    identity = BotIdentity(platform=Platform.TELEGRAM, platform_user_id=1)
    assert identity in await engine.events.list_leaders(event.event_id)
    joined = load_workbook(BytesIO(disk_store.files[pass_path]))
    try:
        assert joined.active.max_row == 2
        assert joined.active["I2"].value == "admin@example.com"
    finally:
        joined.close()

    await engine.handle(inbound(4, f"ag:masters:{event.event_id}", callback=True))
    removal = await engine.handle(inbound(5, f"master:remove:{event.event_id}", callback=True))
    remove_self = next(button for button in removal.buttons if button.value == "master:remove-pick:t:1")
    await engine.handle(inbound(6, remove_self.value, callback=True))
    removed = await engine.handle(inbound(7, "master:remove-confirm", callback=True))

    assert removed.text == f"✅ Мастер удалён из игры «{event.name}»."
    assert identity not in await engine.events.list_leaders(event.event_id)
    left = load_workbook(BytesIO(disk_store.files[pass_path]))
    try:
        assert left.active.max_row == 1
    finally:
        left.close()

    still_admin = await engine.handle(inbound(8, f"ag:manage:{event.event_id}", callback=True))
    assert EDIT_GAME in {button.label for button in still_admin.buttons}


@pytest.mark.asyncio
async def test_event_leader_can_add_another_gamemaster_who_can_then_notify_players(
    disk_store: MemoryDiskStore, event: Event
) -> None:
    engine, users, publisher, _ = await engine_setup(disk_store, event, gamemaster=True)
    await engine.events.add_leader(
        event.event_id,
        BotIdentity(platform=Platform.TELEGRAM, platform_user_id=1),
    )
    await users.save(
        TelegramUser(
            tg_id=2,
            telegram_handle="@target_player",
            full_name="Петрова Анна",
            vk_url="https://vk.com/anna",
            crossplay=True,
            larp_experience=False,
            needs_pass=False,
            is_gamemaster=True,
        )
    )

    await engine.handle(inbound(1, MANAGE_GAMES))
    await engine.handle(inbound(2, f"ag:manage:{event.event_id}", callback=True))
    platforms = await engine.handle(inbound(3, f"ag:leader:{event.event_id}", callback=True))
    assert [button.label for button in platforms.buttons[:2]] == ["Telegram", "VK"]
    await engine.handle(inbound(4, "admin:event-leader:telegram", callback=True))
    added = await engine.handle(inbound(5, "@target_player"))

    assert added.text == f"✅ Модератор добавлен мастером игры «{event.name}»."
    assert BotIdentity(platform=Platform.TELEGRAM, platform_user_id=2) in await engine.events.list_leaders(
        event.event_id
    )

    await engine.handle(inbound(1, MANAGE_GAMES, user_id=2))
    await engine.handle(inbound(2, f"ag:manage:{event.event_id}", callback=True, user_id=2))
    await engine.handle(inbound(3, f"ag:notify:{event.event_id}", callback=True, user_id=2))
    preview = await engine.handle(inbound(4, "Сбор в 18:30", user_id=2))
    queued = await engine.handle(inbound(5, preview.buttons[0].value, callback=True, user_id=2))

    assert queued.deferred
    assert publisher.commands[-1].operation is Operation.SEND_CONFIRMED_NOTIFICATION
    assert publisher.commands[-1].platform_user_id == 2


@pytest.mark.asyncio
async def test_master_management_adds_lists_and_removes_moderator_with_notifications(
    disk_store: MemoryDiskStore, event: Event
) -> None:
    engine, users, _, _ = await engine_setup(disk_store, event, gamemaster=True)
    await engine.events.add_leader(
        event.event_id,
        BotIdentity(platform=Platform.TELEGRAM, platform_user_id=1),
    )
    for target_id in range(2, 14):
        await users.save(
            TelegramUser(
                tg_id=target_id,
                telegram_handle=f"@moderator_{target_id}",
                full_name=f"Модератор {target_id:02d}",
                vk_url=f"https://vk.com/id{target_id}",
                crossplay=True,
                larp_experience=False,
                needs_pass=False,
                is_gamemaster=True,
            )
        )

    management = await engine.handle(inbound(1, f"ag:manage:{event.event_id}", callback=True))
    masters_button = next(button for button in management.buttons if button.label == MANAGE_MASTERS)
    masters = await engine.handle(inbound(2, masters_button.value, callback=True))
    assert {ADD_EVENT_LEADER, REMOVE_EVENT_LEADER, LIST_EVENT_LEADERS} <= {button.label for button in masters.buttons}

    candidates = await engine.handle(inbound(3, f"master:add:{event.event_id}", callback=True))
    candidate_buttons = [button for button in candidates.buttons if button.value.startswith("master:add-pick:")]
    assert len(candidate_buttons) == PAGE_SIZE
    assert any(button.value == f"master:add-page:{PAGE_SIZE}" for button in candidates.buttons)
    assert any(button.value == "master:add-direct" for button in candidates.buttons)
    added = await engine.handle(inbound(4, "master:add-pick:t:2", callback=True))

    assert added.text == f"✅ Модератор добавлен мастером игры «{event.name}»."
    assert isinstance(engine.transport, MemoryDeferredTransport)
    assert engine.transport.sent[-1] == (
        Platform.TELEGRAM,
        2,
        f"leader-grant:{event.event_id}:telegram:2:4",
        f"Вы добавлены мастером игры «{event.name}».",
        (Button(label="Управление игрой", value=f"ag:manage:{event.event_id}"),),
    )

    await engine.handle(inbound(5, f"ag:masters:{event.event_id}", callback=True))
    listing = await engine.handle(inbound(6, f"master:list:{event.event_id}", callback=True))
    target_button = next(button for button in listing.buttons if button.value == "master:view:t:2")
    profile = await engine.handle(inbound(7, target_button.value, callback=True))
    assert profile.text.startswith("Мастер\n")
    assert "https://t.me/moderator_2" in profile.text
    assert "https://vk.com/id2" in profile.text

    returned = await engine.handle(inbound(8, profile.buttons[0].value, callback=True))
    await engine.handle(
        inbound(
            9,
            next(button.value for button in returned.buttons if button.value == f"ag:masters:{event.event_id}"),
            callback=True,
        )
    )
    removal = await engine.handle(inbound(10, f"master:remove:{event.event_id}", callback=True))
    remove_button = next(button for button in removal.buttons if button.value == "master:remove-pick:t:2")
    warning = await engine.handle(inbound(11, remove_button.value, callback=True))
    assert "Удалить мастера" in warning.text
    removed = await engine.handle(inbound(12, "master:remove-confirm", callback=True))

    assert removed.text == f"✅ Мастер удалён из игры «{event.name}»."
    assert BotIdentity(platform=Platform.TELEGRAM, platform_user_id=2) not in await engine.events.list_leaders(
        event.event_id
    )
    assert engine.transport.sent[-1] == (
        Platform.TELEGRAM,
        2,
        f"leader-revoke:{event.event_id}:telegram:2:12",
        f"Вы больше не являетесь мастером игры «{event.name}».",
        (),
    )


@pytest.mark.asyncio
async def test_event_leader_can_cancel_promotion_when_profile_link_is_not_a_moderator(
    disk_store: MemoryDiskStore, event: Event
) -> None:
    engine, users, _, _ = await engine_setup(disk_store, event, gamemaster=True)
    await engine.events.add_leader(
        event.event_id,
        BotIdentity(platform=Platform.TELEGRAM, platform_user_id=1),
    )
    await users.save(
        TelegramUser(
            tg_id=2,
            telegram_handle="@ordinary_user",
            full_name="Петрова Анна",
            vk_url="https://vk.com/anna",
            crossplay=True,
            larp_experience=False,
            needs_pass=False,
        )
    )

    await engine.handle(inbound(1, f"ag:leader:{event.event_id}", callback=True))
    await engine.handle(inbound(2, "admin:event-leader:telegram", callback=True))
    question = await engine.handle(inbound(3, "@ordinary_user"))
    cancelled = await engine.handle(inbound(4, "master:promote:no", callback=True))
    target = await users.get(Platform.TELEGRAM, 2)

    assert question.text == (
        "«Петрова Анна» пока не является модератором. Назначить этого пользователя модератором "
        f"и добавить мастером игры «{event.name}»?"
    )
    assert [button.value for button in question.buttons] == ["master:promote:yes", "master:promote:no"]
    assert cancelled.text.startswith("Добавление мастера отменено. Выберите другого пользователя.")
    assert any(button.value == "master:add-direct" for button in cancelled.buttons)
    assert target is not None and not target.is_gamemaster
    assert BotIdentity(platform=Platform.TELEGRAM, platform_user_id=2) not in await engine.events.list_leaders(
        event.event_id
    )


@pytest.mark.asyncio
async def test_event_leader_promotes_profile_link_and_adds_master_retry_safely(
    disk_store: MemoryDiskStore, event: Event
) -> None:
    engine, users, _, _ = await engine_setup(disk_store, event, gamemaster=True)
    engine.transport = FailOnceTransport()
    await engine.events.add_leader(
        event.event_id,
        BotIdentity(platform=Platform.TELEGRAM, platform_user_id=1),
    )
    await users.save(
        TelegramUser(
            tg_id=2,
            telegram_handle="@ordinary_user",
            full_name="Петрова Анна",
            vk_url="https://vk.com/anna",
            crossplay=True,
            larp_experience=False,
            needs_pass=False,
        )
    )

    await engine.handle(inbound(1, f"ag:leader:{event.event_id}", callback=True))
    await engine.handle(inbound(2, "admin:event-leader:telegram", callback=True))
    await engine.handle(inbound(3, "@ordinary_user"))
    confirm = inbound(4, "master:promote:yes", callback=True)

    with pytest.raises(RuntimeError, match="temporary transport failure"):
        await engine.handle(confirm)
    added = await engine.handle(confirm)
    target = await users.get(Platform.TELEGRAM, 2)

    assert added.text == f"✅ Модератор добавлен мастером игры «{event.name}»."
    assert target is not None and target.is_gamemaster
    assert target.gamemaster_grant_operation_id == "gamemaster-grant:telegram:2:4"
    assert BotIdentity(platform=Platform.TELEGRAM, platform_user_id=2) in await engine.events.list_leaders(
        event.event_id
    )
    assert isinstance(engine.transport, FailOnceTransport)
    assert engine.transport.sent == [
        (
            Platform.TELEGRAM,
            2,
            "gamemaster-grant:telegram:2:4",
            GAMEMASTER_NOTIFICATION,
            (Button(label=ADMIN_MENU, value=ADMIN_MENU),),
        ),
        (
            Platform.TELEGRAM,
            2,
            f"leader-grant:{event.event_id}:telegram:2:4",
            f"Вы добавлены мастером игры «{event.name}».",
            (Button(label="Управление игрой", value=f"ag:manage:{event.event_id}"),),
        ),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("archive_state", ["ADMIN_ARCHIVE_NAME", "ADMIN_DELETE_NAME"])
async def test_nonleader_gamemaster_cannot_archive_through_current_or_stale_actions(
    archive_state: str, disk_store: MemoryDiskStore, event: Event
) -> None:
    engine, users, publisher, _ = await engine_setup(disk_store, event, gamemaster=True)

    listing = await engine.handle(inbound(1, MANAGE_GAMES))
    assert any(button.value == f"ag:manage:{event.event_id}" for button in listing.buttons)
    current = await engine.handle(inbound(2, f"ag:archive:{event.event_id}", callback=True))
    assert current.text == "Только мастера этой игры могут изменять её данные."
    for update, value in enumerate(
        (
            f"select:admin-archive:{event.event_id}",
            f"select:admin-delete:{event.event_id}",
        ),
        start=3,
    ):
        response = await engine.handle(inbound(update, value, callback=True))
        assert response.text == "Только мастера этой игры могут изменять её данные."

    page = await engine.handle(
        inbound(
            5,
            f"page:admin-archive:{int(event.created_at.timestamp() * 1_000_000)}:{event.event_id}",
            callback=True,
        )
    )
    assert "мастера" not in page.text

    user = await users.get(Platform.TELEGRAM, 1)
    assert user is not None
    user.dialog_state = archive_state
    user.dialog_context = {"event_id": event.event_id, "event_name": event.name}
    await users.save(user)
    response = await engine.handle(inbound(10, event.name))

    assert response.text == "Только мастера этой игры могут изменять её данные."
    saved_user = await users.get(Platform.TELEGRAM, 1)
    assert saved_user is not None and saved_user.dialog_state == "IDLE"
    assert publisher.commands == []


@pytest.mark.asyncio
async def test_admin_game_buttons_are_newest_first_and_paginated(disk_store: MemoryDiskStore) -> None:
    base = datetime(2026, 1, 1, tzinfo=UTC)
    events = [
        Event(
            event_id=f"event-{index:04d}",
            name=f"Game {index}",
            disk_resource_path=f"disk:/larp-bot/events/event-{index:04d}-game.xlsx",
            public_registration_url=f"https://disk.example/{index}",
            created_at=base + timedelta(seconds=index),
            updated_at=base + timedelta(seconds=index),
        )
        for index in range(21)
    ]
    engine, _, _, _ = await engine_setup(disk_store, *events, admin=True)

    first = await engine.handle(inbound(1, MANAGE_GAMES))
    game_buttons = [button for button in first.buttons if button.value.startswith("ag:manage:")]
    next_button = next(button for button in first.buttons if button.label == PAGE_FORWARD)
    assert len(game_buttons) == PAGE_SIZE
    assert [button.label for button in game_buttons] == [f"Game {index}" for index in range(20, 15, -1)]
    assert PAGE_BACK not in {button.label for button in first.buttons}

    second = await engine.handle(inbound(2, next_button.value, callback=True))
    assert [button.label for button in second.buttons if button.value.startswith("ag:manage:")] == [
        f"Game {index}" for index in range(15, 10, -1)
    ]
    previous_button = next(button for button in second.buttons if button.label == PAGE_BACK)
    returned = await engine.handle(inbound(3, previous_button.value, callback=True))
    assert [button.label for button in returned.buttons if button.value.startswith("ag:manage:")] == [
        f"Game {index}" for index in range(20, 15, -1)
    ]
    second_next = next(button for button in second.buttons if button.label == PAGE_FORWARD)
    third = await engine.handle(inbound(4, second_next.value, callback=True))
    assert [button.label for button in third.buttons if button.value.startswith("ag:manage:")] == [
        f"Game {index}" for index in range(10, 5, -1)
    ]
    second_again = await engine.handle(
        inbound(5, next(button.value for button in third.buttons if button.label == PAGE_BACK), callback=True)
    )
    assert [button.label for button in second_again.buttons if button.value.startswith("ag:manage:")] == [
        f"Game {index}" for index in range(15, 10, -1)
    ]
    fourth = await engine.handle(
        inbound(6, next(button.value for button in third.buttons if button.label == PAGE_FORWARD), callback=True)
    )
    last = await engine.handle(
        inbound(7, next(button.value for button in fourth.buttons if button.label == PAGE_FORWARD), callback=True)
    )
    assert [button.label for button in last.buttons if button.value.startswith("ag:manage:")] == ["Game 0"]
    assert PAGE_BACK in {button.label for button in last.buttons}
    assert PAGE_FORWARD not in {button.label for button in last.buttons}
    assert last.buttons[-1] == Button(label="Отмена", value=ADMIN_MENU)


@pytest.mark.asyncio
async def test_management_and_statistics_game_buttons_include_the_game_date(
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    event.game_date = date(2026, 11, 14)
    engine, _, _, _ = await engine_setup(disk_store, event, admin=True)

    management = await engine.handle(inbound(1, MANAGE_GAMES))
    statistics = await engine.handle(inbound(2, STATS_ADD_GAME, callback=True))

    assert next(button.label for button in management.buttons if button.value.startswith("ag:manage:")) == (
        "Лесной предел (14.11.26)"
    )
    assert next(button.label for button in statistics.buttons if button.value.startswith("stats:game:")) == (
        "Лесной предел (14.11.26)"
    )


@pytest.mark.asyncio
async def test_admin_can_unarchive_game_from_archive_menu(disk_store: MemoryDiskStore, event: Event) -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    closed = Event(
        event_id="event-closed",
        name="Closed but managed",
        disk_resource_path="disk:/larp-bot/events/event-closed-game.xlsx",
        public_registration_url="https://disk.example/closed",
        status=EventStatus.CLOSED,
        created_at=now,
        updated_at=now,
    )
    archived = [
        Event.model_validate(
            event.model_dump()
            | {
                "event_id": f"event-archived-{index}",
                "name": f"Archived {index}",
                "status": EventStatus.CLOSED,
                "created_at": now + timedelta(seconds=index + 1),
                "archived_at": now,
            }
        )
        for index in range(PAGE_SIZE + 1)
    ]
    engine, _, publisher, _ = await engine_setup(disk_store, closed, *archived, admin=True)

    games = await engine.handle(inbound(1, MANAGE_GAMES))

    labels = [button.label for button in games.buttons if button.value.startswith("ag:manage:")]
    assert labels == ["Closed but managed"]
    assert ARCHIVED_GAMES in {button.label for button in games.buttons}
    assert sum(button.label == ARCHIVED_GAMES for button in games.buttons) == 1

    archive = await engine.handle(inbound(2, ARCHIVED_GAMES, callback=True))
    assert [button.label for button in archive.buttons if button.value.startswith("ag:manage:")] == [
        f"Archived {index}" for index in range(PAGE_SIZE, 0, -1)
    ]
    assert PAGE_BACK not in {button.label for button in archive.buttons}
    archive_next = next(button.value for button in archive.buttons if button.label == PAGE_FORWARD)
    assert archive.buttons[-1] == Button(label="Отмена", value=MANAGE_GAMES)

    archive_last = await engine.handle(inbound(3, archive_next, callback=True))
    assert [button.label for button in archive_last.buttons if button.value.startswith("ag:manage:")] == ["Archived 0"]
    assert PAGE_BACK in {button.label for button in archive_last.buttons}
    assert PAGE_FORWARD not in {button.label for button in archive_last.buttons}

    archived_management = await engine.handle(inbound(4, "ag:manage:event-archived-0", callback=True))
    assert "Статус: Архивирована" in archived_management.text
    assert archived_management.buttons == [
        Button(label=UNARCHIVE_GAME, value="ag:unarchive:event-archived-0"),
        Button(label=DELETE_GAME, value="ag:delete:event-archived-0"),
        Button(label="⬅️ Назад", value=ARCHIVED_GAMES),
    ]

    accepted = await engine.handle(inbound(5, "ag:unarchive:event-archived-0", callback=True))

    assert accepted.text == "⏳ Разархивация принята в обработку."
    assert accepted.deferred
    assert accepted.command_enqueued
    assert accepted.buttons == [Button(label="⬅️ Назад", value=MANAGE_GAMES)]
    assert publisher.commands[-1].operation is Operation.UNARCHIVE_EVENT
    assert publisher.commands[-1].participant_key is None
    assert publisher.commands[-1].reply_context.text_success == (
        "📤 Игра «Archived 0» разархивирована. Регистрация остаётся закрытой."
    )
    assert publisher.commands[-1].reply_context.buttons == [Button(label="⬅️ Назад", value=MANAGE_GAMES)]


@pytest.mark.asyncio
async def test_admin_deletes_archived_game_only_after_entering_its_exact_name(
    disk_store: MemoryDiskStore, event: Event
) -> None:
    archived = event.model_copy(
        update={
            "status": EventStatus.CLOSED,
            "archived_at": datetime(2026, 9, 1, tzinfo=UTC),
        }
    )
    engine, users, publisher, _ = await engine_setup(disk_store, archived, admin=True)

    management = await engine.handle(inbound(1, f"ag:manage:{event.event_id}", callback=True))
    delete_button = next(button for button in management.buttons if button.label == DELETE_GAME)
    prompt = await engine.handle(inbound(2, delete_button.value, callback=True))

    assert "Это действие необратимо" in prompt.text
    assert f"точное название:\n\n{event.name}" in prompt.text
    user = await users.get(Platform.TELEGRAM, 1)
    assert user is not None and user.dialog_state == "ADMIN_DELETE_NAME"

    wrong = await engine.handle(inbound(3, event.name.casefold()))
    assert "Название не совпало" in wrong.text
    accepted = await engine.handle(inbound(4, f"  {event.name}  "))

    assert accepted.text == "⏳ Удаление принято в обработку."
    assert accepted.deferred
    assert accepted.command_enqueued
    assert accepted.buttons == [Button(label=BACK, value=ARCHIVED_GAMES)]
    assert publisher.commands[-1].operation is Operation.DELETE_EVENT
    assert publisher.commands[-1].participant_key is None
    assert publisher.commands[-1].reply_context.text_success == (
        f"🗑 Игра «{event.name}», все записи и XLSX-таблицы удалены."
    )
    assert publisher.commands[-1].reply_context.buttons == [Button(label=BACK, value=ARCHIVED_GAMES)]


@pytest.mark.asyncio
async def test_gamemaster_cannot_list_or_open_archived_games(disk_store: MemoryDiskStore, event: Event) -> None:
    archived = Event.model_validate(
        event.model_dump()
        | {
            "status": EventStatus.CLOSED,
            "archived_at": datetime.now(UTC),
        }
    )
    engine, _, _, _ = await engine_setup(disk_store, archived, gamemaster=True)

    games = await engine.handle(inbound(1, MANAGE_GAMES))
    forged = await engine.handle(inbound(2, f"ag:manage:{event.event_id}", callback=True))
    forged_action = await engine.handle(inbound(3, f"ag:tables:{event.event_id}", callback=True))
    forged_unarchive = await engine.handle(inbound(4, f"ag:unarchive:{event.event_id}", callback=True))
    forged_delete = await engine.handle(inbound(5, f"ag:delete:{event.event_id}", callback=True))

    assert not any(button.value == f"ag:manage:{event.event_id}" for button in games.buttons)
    assert forged.text == "Игра не найдена."
    assert event.name not in forged.text
    assert forged_action.text == "Игра не найдена."
    assert event.name not in forged_action.text
    assert forged_unarchive.text == "Игра не найдена."
    assert event.name not in forged_unarchive.text
    assert forged_delete.text == "Игра не найдена."
    assert event.name not in forged_delete.text


@pytest.mark.asyncio
async def test_game_master_adds_telegram_then_vk_announcement_post_links(
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    event.game_date = date(2026, 11, 14)
    engine, users, _, _ = await engine_setup(disk_store, event, gamemaster=True)
    await engine.events.add_leader(
        event.event_id,
        BotIdentity(platform=Platform.TELEGRAM, platform_user_id=1),
    )

    management = await engine.handle(inbound(1, f"ag:manage:{event.event_id}", callback=True))
    edit_menu = await engine.handle(inbound(10, f"ag:edit:{event.event_id}", callback=True))
    links_button = next(button for button in edit_menu.buttons if button.label == ADD_POST_LINKS)
    telegram_prompt = await engine.handle(inbound(2, links_button.value, callback=True))
    invalid_telegram = await engine.handle(inbound(3, "https://example.com/post/42"))
    vk_prompt = await engine.handle(inbound(4, "t.me/rolebot_news/42"))
    invalid_vk = await engine.handle(inbound(5, "https://t.me/rolebot_news/42"))
    saved_response = await engine.handle(inbound(6, "https://m.vk.ru/wall-123_456"))

    saved_event = await engine.events.get(event.event_id)
    saved_user = await users.get(Platform.TELEGRAM, 1)
    assert "Пост в Telegram: не добавлен" in management.text
    assert "Пост во VK: не добавлен" in management.text
    assert links_button.value == f"ag:post-links:{event.event_id}"
    assert telegram_prompt.text == "Отправьте ссылку на пост об игре в Telegram:"
    assert "HTTPS-ссылка на пост в Telegram" in invalid_telegram.text
    assert vk_prompt.text == "Теперь отправьте ссылку на пост об игре во VK:"
    assert "HTTPS-ссылка на пост во VK" in invalid_vk.text
    assert saved_event is not None
    assert saved_event.telegram_post_url == "https://t.me/rolebot_news/42"
    assert saved_event.vk_post_url == "https://vk.com/wall-123_456"
    assert saved_user is not None and saved_user.dialog_state == "IDLE"
    assert saved_response.text == (
        "✅ Ссылки на посты игры «Лесной предел» (14.11.26) сохранены.\n\n"
        "Telegram: https://t.me/rolebot_news/42\n"
        "VK: https://vk.com/wall-123_456"
    )


@pytest.mark.asyncio
async def test_admin_can_choose_any_of_three_explained_statuses(disk_store: MemoryDiskStore, event: Event) -> None:
    event.status = EventStatus.CREATED
    engine, _, publisher, _ = await engine_setup(disk_store, event, admin=True)

    menu = await engine.handle(inbound(1, ADMIN))
    assert MANAGE_GAMES in [button.value for button in menu.buttons]
    games = await engine.handle(inbound(2, MANAGE_GAMES, callback=True))
    assert any(button.value == f"ag:manage:{event.event_id}" for button in games.buttons)
    management = await engine.handle(inbound(3, f"ag:manage:{event.event_id}", callback=True))
    assert EDIT_GAME in [button.label for button in management.buttons]
    edit_menu = await engine.handle(inbound(30, f"ag:edit:{event.event_id}", callback=True))
    assert CHANGE_STATUS in [button.label for button in edit_menu.buttons]
    status_prompt = await engine.handle(inbound(4, f"ag:status:{event.event_id}", callback=True))
    assert "Текущий Статус: Регистрация" in status_prompt.text
    assert "могут записываться, но ещё не могут подтверждать" in status_prompt.text
    assert "могут записываться и подтверждать" in status_prompt.text
    assert "не могут ни записываться, ни подтверждать" in status_prompt.text
    assert "Закрытую регистрацию можно открыть снова" in status_prompt.text
    assert "игровая сессия уже собрана" in status_prompt.text
    assert [button.label for button in status_prompt.buttons[:3]] == [
        STATUS_REGISTRATION,
        STATUS_CONFIRMATION,
        STATUS_CLOSED,
    ]

    expected_operations = [
        ("admin:status:registration", Operation.OPEN_REGISTRATION),
        ("admin:status:confirmation", Operation.OPEN_CONFIRMATION),
        ("admin:status:closed", Operation.CLOSE_EVENT),
    ]
    update = 5
    for callback, operation in expected_operations:
        if update > 5:
            await engine.handle(inbound(update, f"ag:manage:{event.event_id}", callback=True))
            update += 1
            await engine.handle(inbound(update, f"ag:status:{event.event_id}", callback=True))
            update += 1
        queued = await engine.handle(inbound(update, callback, callback=True))
        update += 1
        if operation is Operation.OPEN_CONFIRMATION:
            assert "DD.MM.YY HH:MM" in queued.text
            queued = await engine.handle(inbound(update, "10.09.26 19:00"))
            update += 1
        assert queued.deferred
        assert publisher.commands[-1].operation is operation
        assert queued.buttons == [Button(label="⬅️ Назад", value=f"ag:edit:{event.event_id}")]
        if operation is Operation.OPEN_CONFIRMATION:
            payload = publisher.commands[-1].payload
            assert isinstance(payload, ConfirmationDeadlinePayload)
            assert payload.deadline.strftime("%d.%m.%y %H:%M") == "10.09.26 19:00"


@pytest.mark.asyncio
async def test_event_master_sees_registration_closing_disclaimer(disk_store: MemoryDiskStore, event: Event) -> None:
    engine, _, publisher, _ = await engine_setup(disk_store, event, gamemaster=True)
    await engine.events.add_leader(
        event.event_id,
        BotIdentity(platform=Platform.TELEGRAM, platform_user_id=1),
    )

    status_prompt = await engine.handle(inbound(1, f"ag:status:{event.event_id}", callback=True))
    queued = await engine.handle(inbound(2, "admin:status:closed", callback=True))

    assert "Закрытую регистрацию можно открыть снова" in status_prompt.text
    assert "игровая сессия уже собрана" in status_prompt.text
    assert queued.deferred
    assert publisher.commands[-1].operation is Operation.CLOSE_EVENT


@pytest.mark.asyncio
async def test_admin_confirmation_deadline_retries_invalid_input_with_same_options(
    disk_store: MemoryDiskStore, event: Event
) -> None:
    event.status = EventStatus.CREATED
    engine, _, publisher, _ = await engine_setup(disk_store, event, admin=True)

    await engine.handle(inbound(1, f"ag:status:{event.event_id}", callback=True))
    prompt = await engine.handle(inbound(2, "admin:status:confirmation", callback=True))
    invalid = await engine.handle(inbound(3, "9.09.26 19:00"))

    assert "DD.MM.YY HH:MM" in prompt.text
    assert prompt.buttons[0].label == "Ближайший четверг 19:00"
    assert "Некорректная" in invalid.text
    assert invalid.buttons == prompt.buttons
    assert not publisher.commands


@pytest.mark.asyncio
async def test_admin_can_choose_nearest_thursday_deadline(
    monkeypatch: pytest.MonkeyPatch,
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    deadline = datetime(2026, 9, 3, 16, tzinfo=UTC)
    monkeypatch.setattr("larp_bot.application.conversation_admin_dialog.closest_thursday_19", lambda: deadline)
    event.status = EventStatus.CREATED
    engine, _, publisher, _ = await engine_setup(disk_store, event, admin=True)

    await engine.handle(inbound(1, f"ag:status:{event.event_id}", callback=True))
    await engine.handle(inbound(2, "admin:status:confirmation", callback=True))
    queued = await engine.handle(inbound(3, "admin:deadline:nearest-thursday", callback=True))

    assert "03.09.26 19:00" in queued.text
    payload = publisher.commands[-1].payload
    assert isinstance(payload, ConfirmationDeadlinePayload)
    assert payload.deadline == deadline


@pytest.mark.asyncio
async def test_admin_has_separate_confirmation_reminder_action(disk_store: MemoryDiskStore, event: Event) -> None:
    event.confirmation_deadline = datetime(2026, 9, 10, 16, tzinfo=UTC)
    engine, _, publisher, _ = await engine_setup(disk_store, event, admin=True)

    menu = await engine.handle(inbound(1, ADMIN))
    assert MANAGE_GAMES in [button.value for button in menu.buttons]
    management = await engine.handle(inbound(2, f"ag:manage:{event.event_id}", callback=True))
    management_labels = [button.label for button in management.buttons]
    assert MANAGE_NOTIFICATIONS in management_labels
    assert SEND_CONFIRMATION_REMINDER not in management_labels
    notifications = await engine.handle(inbound(3, f"ag:notifications:{event.event_id}", callback=True))
    assert SEND_CONFIRMATION_REMINDER in [button.label for button in notifications.buttons]
    queued = await engine.handle(inbound(4, f"ag:remind:{event.event_id}", callback=True))

    assert queued.deferred
    assert publisher.commands[-1].operation is Operation.SEND_CONFIRMATION_REMINDER


@pytest.mark.asyncio
async def test_admin_can_queue_message_for_confirmed_players(disk_store: MemoryDiskStore, event: Event) -> None:
    event.status = EventStatus.CLOSED
    engine, _, publisher, _ = await engine_setup(disk_store, event, admin=True)

    menu = await engine.handle(inbound(1, ADMIN))
    assert MANAGE_GAMES in [button.value for button in menu.buttons]
    management = await engine.handle(inbound(2, f"ag:manage:{event.event_id}", callback=True))
    management_labels = [button.label for button in management.buttons]
    assert MANAGE_NOTIFICATIONS in management_labels
    assert SEND_CONFIRMED_NOTIFICATION not in management_labels
    notifications = await engine.handle(inbound(3, f"ag:notifications:{event.event_id}", callback=True))
    assert [button.label for button in notifications.buttons[:4]] == [
        SEND_CONFIRMATION_REMINDER,
        SEND_ALL_PLAYERS_NOTIFICATION,
        SEND_CONFIRMED_LINK,
        SEND_CONFIRMED_NOTIFICATION,
    ]
    prompt = await engine.handle(inbound(4, f"ag:notify-message:{event.event_id}", callback=True))
    assert prompt.text.startswith(
        "Эта кнопка нужна для рассылки оргинформации всем подтвердившимся на игру игрокам, "
        "включая подтвердившихся в запас"
    )

    stale_button = await engine.handle(inbound(5, CHANGE_STATUS, callback=True))
    assert stale_button.text == "Произошла ошибка, введите текст сообщения ещё раз:"
    assert stale_button.buttons == prompt.buttons
    assert not publisher.commands

    preview = await engine.handle(inbound(6, "Сбор в 18:30"))
    assert "Получателей: 0" in preview.text
    assert f"Сообщение от мастеров игры «{event.name}»:\n\nСбор в 18:30" in preview.text
    queued = await engine.handle(inbound(7, "admin:notification:confirm", callback=True))
    assert queued.deferred
    command = publisher.commands[-1]
    assert command.operation is Operation.SEND_CONFIRMED_NOTIFICATION
    assert isinstance(command.payload, NotificationPayload)
    assert command.payload.text == "Сбор в 18:30"


@pytest.mark.asyncio
async def test_admin_can_queue_message_for_all_active_players(
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    engine, _, publisher, tables = await engine_setup(disk_store, event, admin=True)
    waiting_key = "w" * 43
    confirmed_key = "c" * 43
    cancelled_key = "x" * 43
    for index, key in enumerate((waiting_key, confirmed_key, cancelled_key)):
        await tables.enlist(
            event.event_id,
            operation_id=f"enlist-{index}",
            participant_key=key,
            display_name=f"Player {index}",
            wish_play="A",
        )
    await tables.confirm(
        event.event_id,
        operation_id="confirm-player",
        participant_key=confirmed_key,
        character_wish="Doctor",
    )
    await tables.cancel(
        event.event_id,
        operation_id="cancel-player",
        participant_key=cancelled_key,
    )

    notifications = await engine.handle(inbound(1, f"ag:notifications:{event.event_id}", callback=True))
    all_players_button = next(button for button in notifications.buttons if button.value.startswith("ag:notify-all:"))
    assert all_players_button.label == "Уведомить всех игроков"

    prompt = await engine.handle(inbound(2, all_players_button.value, callback=True))
    assert "ожидающим подтверждения и подтвердившим участие" in prompt.text
    preview = await engine.handle(inbound(3, "Сбор в 18:30"))
    assert "Получателей: 2" in preview.text
    assert f"Сообщение от мастеров игры «{event.name}»:\n\nСбор в 18:30" in preview.text

    queued = await engine.handle(inbound(4, "admin:notification:confirm", callback=True))
    assert queued.deferred
    command = publisher.commands[-1]
    assert command.operation is Operation.SEND_ALL_PLAYERS_NOTIFICATION
    assert isinstance(command.payload, NotificationPayload)
    assert command.payload.text == "Сбор в 18:30"


@pytest.mark.asyncio
async def test_admin_link_notification_reuses_stored_chat_link_and_previews_main_roster_count(
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    event.player_amount = 1
    event.telegram_chat_id = -100123
    event.telegram_chat_invite_link = "https://t.me/+GameChat_123"
    engine, _, publisher, tables = await engine_setup(disk_store, event, admin=True)
    for index in range(2):
        key = f"{index}" * 43
        await tables.enlist(
            event.event_id,
            operation_id=f"enlist-{index}",
            participant_key=key,
            display_name=f"Player {index}",
            wish_play="A",
        )
        await tables.confirm(
            event.event_id,
            operation_id=f"confirm-{index}",
            participant_key=key,
            character_wish="Doctor",
        )

    await engine.handle(inbound(1, f"ag:notifications:{event.event_id}", callback=True))
    preview = await engine.handle(inbound(2, f"ag:notify-link:{event.event_id}", callback=True))
    link = event.telegram_chat_invite_link
    assert "Получателей: 1" in preview.text
    assert f"Вы в основном составе игры «{event.name}». Вступите в чат: {link}" in preview.text
    assert not publisher.commands

    queued = await engine.handle(inbound(3, "admin:notification:confirm", callback=True))
    assert queued.deferred
    assert isinstance(publisher.commands[-1].payload, NotificationPayload)
    assert publisher.commands[-1].payload.text == link


@pytest.mark.asyncio
async def test_admin_chat_link_action_requires_a_tied_chat(disk_store: MemoryDiskStore, event: Event) -> None:
    engine, _, publisher, _ = await engine_setup(disk_store, event, admin=True)

    response = await engine.handle(inbound(1, f"ag:notify-link:{event.event_id}", callback=True))

    assert "/tie" in response.text
    assert not publisher.commands


@pytest.mark.asyncio
async def test_information_notification_preview_counts_confirmed_reserve_players(
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    event.player_amount = 1
    engine, _, _, tables = await engine_setup(disk_store, event, admin=True)
    for index in range(2):
        key = f"{index}" * 43
        await tables.enlist(
            event.event_id,
            operation_id=f"enlist-{index}",
            participant_key=key,
            display_name=f"Player {index}",
            wish_play="A",
        )
        await tables.confirm(
            event.event_id,
            operation_id=f"confirm-{index}",
            participant_key=key,
            character_wish="Doctor",
        )

    await engine.handle(inbound(1, f"ag:notify-message:{event.event_id}", callback=True))
    preview = await engine.handle(inbound(2, "Сбор в 18:30"))

    assert "Получателей: 2" in preview.text


@pytest.mark.asyncio
async def test_event_tables_action_queues_refresh_without_blocking_gateway(
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    engine, _, publisher, _ = await engine_setup(disk_store, event, admin=True)

    management = await engine.handle(inbound(1, f"ag:manage:{event.event_id}", callback=True))
    assert GAME_FILES in [button.label for button in management.buttons]
    files = await engine.handle(inbound(10, f"ag:files:{event.event_id}", callback=True))
    assert EVENT_TABLES in [button.label for button in files.buttons]

    tables = await engine.handle(inbound(2, f"ag:tables:{event.event_id}", callback=True))
    assert tables.text == "⏳ Таблицы обновляются. Бот пришлёт ссылки, когда загрузка завершится."
    assert tables.deferred and tables.command_enqueued
    assert tables.buttons == [Button(label="⬅️ Назад", value=f"ag:files:{event.event_id}")]
    assert len(publisher.commands) == 1
    command = publisher.commands[0]
    assert command.operation is Operation.REFRESH_EVENT_TABLES
    assert command.event_id == event.event_id
    assert isinstance(command.payload, EmptyPayload)
    assert command.reply_context.buttons == tables.buttons
    assert all(1 <= len(button.value.encode("utf-8")) <= 64 for button in tables.buttons)


@pytest.mark.asyncio
async def test_event_tables_action_returns_existing_links_without_queueing(
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    linked = event.model_copy(
        update={
            "public_table_resource_path": f"disk:/larp-bot/events/{event.event_id}-public.xlsx",
            "public_table_public_url": "https://disk.example/public-table",
            "pass_table_resource_path": f"disk:/larp-bot/passes/{event.event_id}.xlsx",
            "pass_table_public_url": "https://disk.example/pass-table",
        }
    )
    engine, _, publisher, _ = await engine_setup(disk_store, linked, admin=True)

    tables = await engine.handle(inbound(1, f"ag:tables:{linked.event_id}", callback=True))

    assert tables.text.startswith(f"Таблицы игры «{linked.name}»")
    assert "https://disk.example/public-table" in tables.text
    assert "https://disk.example/pass-table" in tables.text
    assert not tables.deferred and not tables.command_enqueued
    assert publisher.commands == []
    assert tables.buttons == [Button(label="⬅️ Назад", value=f"ag:files:{linked.event_id}")]
    assert all(1 <= len(button.value.encode("utf-8")) <= 64 for button in tables.buttons)


@pytest.mark.asyncio
async def test_event_tables_action_queues_google_backfill_for_yandex_only_links(
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    legacy = event.model_copy(
        update={
            "public_table_resource_path": f"disk:/larp-bot/events/{event.event_id}-public.xlsx",
            "public_table_public_url": "https://disk.example/public-table",
            "pass_table_resource_path": f"disk:/larp-bot/passes/{event.event_id}.xlsx",
            "pass_table_public_url": "https://disk.example/pass-table",
        }
    )
    engine, _, publisher, _ = await engine_setup(disk_store, legacy, admin=True)
    engine.administration.showcase.mirrors_google_tables = True

    tables = await engine.handle(inbound(1, f"ag:tables:{legacy.event_id}", callback=True))

    assert tables.deferred and tables.command_enqueued
    assert publisher.commands[-1].operation is Operation.REFRESH_EVENT_TABLES


@pytest.mark.asyncio
async def test_game_management_regenerates_achievements_and_reuses_the_link(
    disk_store: MemoryDiskStore,
    event: Event,
) -> None:
    template = achievement_template_bytes()
    engine, _, _, _ = await engine_setup(
        disk_store,
        event,
        admin=True,
        achievement_template=template,
    )

    management = await engine.handle(inbound(1, f"ag:manage:{event.event_id}", callback=True))
    assert GAME_FILES in [button.label for button in management.buttons]
    files = await engine.handle(inbound(10, f"ag:files:{event.event_id}", callback=True))
    assert EXPORT_ACHIEVEMENTS in [button.label for button in files.buttons]

    first = await engine.handle(inbound(2, f"ag:achievements:{event.event_id}", callback=True))
    achievement_path = f"disk:/larp-bot/achievements/{event.event_id}.pptx"
    assert first.text.endswith("https://disk.example/public/2")
    assert achievement_path in disk_store.files
    assert disk_store.files[achievement_path].startswith(b"PK")
    disk_store.files[achievement_path] = b"stale presentation"

    repeated = await engine.handle(inbound(3, f"ag:achievements:{event.event_id}", callback=True))

    assert repeated.text == first.text
    assert disk_store.files[achievement_path].startswith(b"PK")
    assert disk_store.replace_count[achievement_path] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [0, 1, 5, 6, 10, 11])
async def test_admin_pagination_uses_shared_page_size(count: int, disk_store: MemoryDiskStore) -> None:
    base = datetime(2026, 1, 1, tzinfo=UTC)
    events = [
        Event(
            event_id=f"event-{index:04d}",
            name=f"Game {index}",
            disk_resource_path=f"disk:/larp-bot/events/event-{index:04d}-game.xlsx",
            public_registration_url=f"https://disk.example/{index}",
            created_at=base + timedelta(seconds=index),
            updated_at=base + timedelta(seconds=index),
        )
        for index in range(count)
    ]
    users = MemoryUserRepository()
    await users.save(
        TelegramUser(
            tg_id=1,
            full_name="Admin",
            vk_url="vk.com/admin",
            crossplay=True,
            larp_experience=True,
            needs_pass=False,
        )
    )
    event_repository = MemoryEventRepository(events)
    tables = MemoryRegistrationRepository()
    showcase = YandexDiskShowcaseRepository(disk_store)
    catalog = RegistrationCatalog(event_repository, tables, showcase)
    engine = ConversationEngine(
        users,
        event_repository,
        RegistrationService(event_repository, catalog, MemoryCommandPublisher(), "secret"),
        EventAdministrationService(event_repository, showcase, catalog, users, "secret"),
        StaticAdminProvider(tg_ids={1}),
    )
    page = await engine.handle(inbound(1, MANAGE_GAMES))
    game_buttons = [button for button in page.buttons if button.value.startswith("ag:manage:")]
    assert len(game_buttons) == min(count, PAGE_SIZE)
    assert [button.label for button in game_buttons] == [
        f"Game {index}" for index in range(count - 1, max(count - PAGE_SIZE - 1, -1), -1)
    ]
    assert "https://disk.example/" not in page.text
    labels = {button.label for button in page.buttons}
    assert (PAGE_FORWARD in labels) is (count > PAGE_SIZE)
    assert PAGE_BACK not in labels
    assert page.buttons[-1] == Button(label="Отмена", value=ADMIN_MENU)


@pytest.mark.asyncio
async def test_profile_fanout_pages_events_and_reaches_games_past_the_first_page(
    disk_store: MemoryDiskStore,
) -> None:
    base = datetime(2026, 1, 1, tzinfo=UTC)
    events = [
        Event(
            event_id=f"event-{index:04d}",
            name=f"Game {index}",
            disk_resource_path=f"disk:/larp-bot/events/event-{index:04d}-game.xlsx",
            public_registration_url=f"https://disk.example/{index}",
            created_at=base + timedelta(seconds=index),
            updated_at=base + timedelta(seconds=index),
        )
        for index in range(MAX_EVENT_PAGE_SIZE + 2)
    ]
    event_repository = MemoryEventRepository(events)
    tables = MemoryRegistrationRepository()
    showcase = YandexDiskShowcaseRepository(disk_store)
    publisher = MemoryCommandPublisher()
    registrations = RegistrationService(
        event_repository,
        RegistrationCatalog(event_repository, tables, showcase),
        publisher,
        "secret",
    )
    last = events[-1]
    await tables.enlist(
        last.event_id,
        operation_id="enlist",
        participant_key=registrations.key(Platform.TELEGRAM, 1, last.event_id),
        display_name="Иванов Иван",
        wish_play="Без пожеланий",
    )

    queued = await registrations.enqueue_profile_updates(Platform.TELEGRAM, 1, idempotency_key="sync")

    assert queued == 1
    assert [command.operation for command in publisher.commands] == [Operation.UPDATE_PROFILE]
    assert [command.event_id for command in publisher.commands] == [last.event_id]


@pytest.mark.asyncio
async def test_signup_picker_shows_every_game_while_other_player_pickers_remain_paginated(
    disk_store: MemoryDiskStore,
) -> None:
    base = datetime(2026, 1, 1, tzinfo=UTC)
    events = [
        Event(
            event_id=f"00000000-0000-0000-0000-{index:012d}",
            name=f"Game {index}",
            disk_resource_path=f"disk:/larp-bot/events/{index:012d}/game.xlsx",
            public_registration_url=f"https://disk.example/{index}",
            status=EventStatus.CONFIRMATION_OPEN,
            registrations_migrated_at=base,
            created_at=base + timedelta(seconds=index),
            updated_at=base + timedelta(seconds=index),
        )
        for index in range(MAX_EVENT_PAGE_SIZE + 2)
    ]
    engine, _, _, registrations = await engine_setup(disk_store, *events)
    await registrations.import_missing(
        [
            Registration(
                event_id=candidate.event_id,
                participant_key=engine.registrations.key(Platform.TELEGRAM, 1, candidate.event_id),
                display_name="Иван Иванов",
                wish_play="Без пожеланий",
            )
            for candidate in events
        ]
    )

    enlist_first = await engine.handle(inbound(1, ENLIST))
    enlist_buttons = [button for button in enlist_first.buttons if button.value.startswith("select:enlist:")]
    assert len(enlist_buttons) == len(events)
    assert [button.label for button in enlist_buttons] == [f"Game {index}" for index in range(len(events))]
    assert PAGE_BACK not in {button.label for button in enlist_first.buttons}
    assert PAGE_FORWARD not in {button.label for button in enlist_first.buttons}
    assert enlist_first.buttons[-1] == Button(label=MAIN_MENU_LABEL, value="Отмена")
    callback_payloads = [encode_callback(button.value) for button in enlist_buttons]
    assert all(1 <= len(payload.encode("utf-8")) <= 64 for payload in callback_payloads)
    assert [decode_callback(payload) for payload in callback_payloads] == [button.value for button in enlist_buttons]

    registered_first = await engine.handle(inbound(2, CONFIRM))
    registered_second = await engine.handle(
        inbound(
            3,
            next(button.value for button in registered_first.buttons if button.label == PAGE_FORWARD),
            callback=True,
        )
    )
    assert (
        len([button for button in registered_second.buttons if button.value.startswith("select:confirm:")]) == PAGE_SIZE
    )
    assert PAGE_BACK in {button.label for button in registered_second.buttons}
    assert PAGE_FORWARD in {button.label for button in registered_second.buttons}
    returned = await engine.handle(
        inbound(
            4,
            next(button.value for button in registered_second.buttons if button.label == PAGE_BACK),
            callback=True,
        )
    )
    assert len([button for button in returned.buttons if button.value.startswith("select:confirm:")]) == PAGE_SIZE
    assert PAGE_BACK not in {button.label for button in returned.buttons}

    wishes_first = await engine.handle(inbound(5, GAME_WISHES))
    assert len([button for button in wishes_first.buttons if button.value.startswith("select:wishes:")]) == PAGE_SIZE
    wishes_second = await engine.handle(
        inbound(
            6,
            next(button.value for button in wishes_first.buttons if button.label == PAGE_FORWARD),
            callback=True,
        )
    )
    last_game_buttons = [button for button in wishes_second.buttons if button.value.startswith("select:wishes:")]
    assert len(last_game_buttons) == PAGE_SIZE
    assert PAGE_BACK in {button.label for button in wishes_second.buttons}
    selected = await engine.handle(inbound(7, last_game_buttons[0].value, callback=True))
    assert selected.text.startswith("Пожелания по игре «")
    assert [button.label for button in selected.buttons] == [CHARACTER_WISHES, CO_PLAYER_WISHES]

    routed = await engine.handle(inbound(8, decode_callback(callback_payloads[-1]), callback=True))
    assert routed.text == f"Вы уже записаны на игру «Game {len(events) - 1}»."


def my_games_event(index: int, **changes: object) -> Event:
    created_at = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=index)
    event_id = f"my-game-{index:04d}"
    return Event(
        event_id=event_id,
        name=f"Game {index}",
        game_date=date(2026, 10, index + 1),
        disk_resource_path=f"disk:/larp-bot/events/{event_id}/master.xlsx",
        public_registration_url=f"https://disk.example/master/{event_id}",
        public_table_resource_path=f"disk:/larp-bot/events/{event_id}/public.xlsx",
        public_table_public_url=f"https://disk.example/public/{event_id}",
        status=EventStatus.CONFIRMATION_OPEN,
        created_at=created_at,
        updated_at=created_at,
    ).model_copy(update=changes)


def my_games_registration(
    engine: ConversationEngine,
    event: Event,
    status: AttendanceStatus = AttendanceStatus.WAITING,
    *,
    user_id: int = 1,
    signup_delay: int = 0,
) -> Registration:
    return Registration(
        event_id=event.event_id,
        participant_key=engine.registrations.key(Platform.TELEGRAM, user_id, event.event_id),
        display_name="Иван Иванов",
        wish_play="Без пожеланий",
        attendance_status=status,
        created_at=event.created_at + timedelta(minutes=signup_delay),
    )


@pytest.mark.asyncio
async def test_my_games_reports_when_there_are_no_games_to_view(disk_store: MemoryDiskStore) -> None:
    cancelled = my_games_event(0)
    archived = my_games_event(1, archived_at=datetime(2026, 2, 1, tzinfo=UTC))
    foreign = my_games_event(2)
    engine, _, _, tables = await engine_setup(disk_store, cancelled, archived, foreign)
    await tables.import_missing(
        [
            my_games_registration(engine, cancelled, AttendanceStatus.CANCELLED),
            my_games_registration(engine, archived, AttendanceStatus.CONFIRMED),
            my_games_registration(engine, foreign, AttendanceStatus.CONFIRMED, user_id=2),
        ]
    )
    await engine.events.add_leader(archived.event_id, BotIdentity(platform=Platform.TELEGRAM, platform_user_id=1))

    response = await engine.handle(inbound(1, MY_GAMES))

    assert response.text == "Сейчас нет игр, доступных для просмотра."
    assert response.buttons == [Button(label=MAIN_MENU_LABEL, value=MAIN_MENU)]


@pytest.mark.asyncio
async def test_single_my_game_opens_its_page_without_a_list(disk_store: MemoryDiskStore) -> None:
    game = my_games_event(0, confirmed_notifications=["https://t.me/+gamechat"])
    engine, _, _, tables = await engine_setup(disk_store, game, my_games_event(1))
    await tables.import_missing([my_games_registration(engine, game)])

    response = await engine.handle(inbound(1, MY_GAMES))

    assert response.text == (
        "Игра: «Game 0»\n"
        "Дата: 01.10.26\n"
        "Ваш статус: Ожидает подтверждения, основной состав\n\n"
        "Таблица участников: https://disk.example/public/my-game-0000"
    )
    assert response.buttons == [Button(label=MAIN_MENU_LABEL, value=MAIN_MENU)]


@pytest.mark.asyncio
async def test_my_games_lists_player_and_master_games_with_status_and_links(disk_store: MemoryDiskStore) -> None:
    chat = "https://t.me/+gamechat"
    confirmed = my_games_event(0, confirmed_notifications=[chat, "Сбор в 18:00", chat])
    led = my_games_event(1, status=EventStatus.CLOSED, confirmed_notifications=[chat])
    reserve = my_games_event(2, player_amount=1, confirmed_notifications=[chat])
    cancelled = my_games_event(3)
    archived = my_games_event(4, archived_at=datetime(2026, 2, 1, tzinfo=UTC))
    undated = my_games_event(5, game_date=None)
    engine, _, _, tables = await engine_setup(disk_store, confirmed, led, reserve, cancelled, archived, undated)
    await tables.import_missing(
        [
            my_games_registration(engine, confirmed, AttendanceStatus.CONFIRMED),
            my_games_registration(engine, reserve, user_id=2),
            my_games_registration(engine, reserve, AttendanceStatus.CONFIRMED, signup_delay=1),
            my_games_registration(engine, cancelled, AttendanceStatus.CANCELLED),
            my_games_registration(engine, archived, AttendanceStatus.CONFIRMED),
            my_games_registration(engine, undated),
        ]
    )
    await engine.events.add_leader(led.event_id, BotIdentity(platform=Platform.TELEGRAM, platform_user_id=1))

    listing = await engine.handle(inbound(1, MY_GAMES))

    assert listing.text == "Выберите игру, чтобы посмотреть информацию о ней:"
    assert listing.buttons == [
        *(
            Button(
                label=event_name_with_date(game.name, game.game_date),
                value=f"select:mine:{game.event_id}",
            )
            for game in (confirmed, led, reserve, undated)
        ),
        Button(label=MAIN_MENU_LABEL, value="Отмена"),
    ]

    confirmed_page = await engine.handle(inbound(2, f"select:mine:{confirmed.event_id}", callback=True))
    assert confirmed_page.text == (
        "Игра: «Game 0»\n"
        "Дата: 01.10.26\n"
        "Ваш статус: Подтверждено, основной состав\n\n"
        f"Чат игры: {chat}\n"
        "Таблица участников: https://disk.example/public/my-game-0000"
    )
    assert confirmed_page.buttons == [
        Button(label=BACK, value=MY_GAMES),
        Button(label=MAIN_MENU_LABEL, value=MAIN_MENU),
    ]

    led_page = await engine.handle(inbound(3, f"select:mine:{led.event_id}", callback=True))
    assert led_page.text == (
        "Игра: «Game 1»\n"
        "Дата: 02.10.26\n"
        "Ваш статус: Мастер\n\n"
        "Мастера игры:\nИван Иванов\n\n"
        f"Чат игры: {chat}\n"
        "Таблица участников: https://disk.example/public/my-game-0001"
    )

    reserve_page = await engine.handle(inbound(4, f"select:mine:{reserve.event_id}", callback=True))
    assert reserve_page.text == (
        "Игра: «Game 2»\n"
        "Дата: 03.10.26\n"
        "Ваш статус: Подтверждено, запас\n\n"
        "Таблица участников: https://disk.example/public/my-game-0002"
    )

    undated_page = await engine.handle(inbound(5, f"select:mine:{undated.event_id}", callback=True))
    assert undated_page.text.startswith(
        "Игра: «Game 5»\nДата: не указана\nВаш статус: Ожидает подтверждения, основной состав\n\n"
    )

    returned = await engine.handle(inbound(6, MY_GAMES, callback=True))
    assert returned.buttons == listing.buttons

    no_longer_playing = await engine.handle(inbound(7, f"select:mine:{cancelled.event_id}", callback=True))
    assert no_longer_playing.text == "Вы больше не участвуете в этой игре."
    inactive = await engine.handle(inbound(8, f"select:mine:{archived.event_id}", callback=True))
    assert inactive.text == INACTIVE_GAME_RESPONSE


@pytest.mark.asyncio
async def test_my_games_pages_hold_five_games(disk_store: MemoryDiskStore) -> None:
    games = [my_games_event(index) for index in range(PAGE_SIZE + 1)]
    engine, _, _, tables = await engine_setup(disk_store, *games)
    await tables.import_missing([my_games_registration(engine, game) for game in games[::2]])
    for game in games[1::2]:
        await engine.events.add_leader(game.event_id, BotIdentity(platform=Platform.TELEGRAM, platform_user_id=1))

    first = await engine.handle(inbound(1, MY_GAMES))
    second = await engine.handle(
        inbound(2, next(button.value for button in first.buttons if button.label == PAGE_FORWARD), callback=True)
    )
    returned = await engine.handle(
        inbound(3, next(button.value for button in second.buttons if button.label == PAGE_BACK), callback=True)
    )

    def game_labels(buttons: list[Button]) -> list[str]:
        return [button.label for button in buttons if button.value.startswith("select:mine:")]

    assert game_labels(first.buttons) == [f"Game {index} ({index + 1:02d}.10.26)" for index in range(PAGE_SIZE)]
    assert PAGE_BACK not in {button.label for button in first.buttons}
    assert game_labels(second.buttons) == [f"Game {PAGE_SIZE} ({PAGE_SIZE + 1:02d}.10.26)"]
    assert PAGE_FORWARD not in {button.label for button in second.buttons}
    assert game_labels(returned.buttons) == game_labels(first.buttons)


@pytest.mark.asyncio
async def test_my_game_page_lists_master_names_and_profiles(disk_store: MemoryDiskStore) -> None:
    game = my_games_event(0)
    engine, users, _, tables = await engine_setup(disk_store, game)
    await tables.import_missing([my_games_registration(engine, game)])
    await users.save(TelegramUser(tg_id=21, full_name="Смирнова Анна Петровна", telegram_handle="@anna_master"))
    await users.save(VkUser(vk_id=42, full_name="Орлов Борис"))
    for platform, master_id in ((Platform.TELEGRAM, 21), (Platform.VK, 42)):
        await engine.events.add_leader(game.event_id, BotIdentity(platform=platform, platform_user_id=master_id))

    response = await engine.handle(inbound(1, MY_GAMES))

    assert response.text == (
        "Игра: «Game 0»\n"
        "Дата: 01.10.26\n"
        "Ваш статус: Ожидает подтверждения, основной состав\n\n"
        "Мастера игры:\n"
        "Орлов Борис — https://vk.com/id42\n"
        "Смирнова Анна — https://t.me/anna_master\n\n"
        "Таблица участников: https://disk.example/public/my-game-0000"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "archived", "scheduled", "registration_status", "has_signup", "has_registered"),
    [
        (EventStatus.CREATED, False, False, None, True, False),
        (EventStatus.CONFIRMATION_OPEN, False, False, AttendanceStatus.WAITING, False, True),
        (EventStatus.CREATED, False, False, AttendanceStatus.CONFIRMED, False, True),
        (EventStatus.CREATED, False, False, AttendanceStatus.CANCELLED, True, False),
        (EventStatus.CLOSED, False, False, None, False, False),
        (EventStatus.CLOSED, False, False, AttendanceStatus.CONFIRMED, False, True),
        (EventStatus.CREATED, True, False, AttendanceStatus.WAITING, False, False),
        (EventStatus.CREATED, False, True, None, False, False),
    ],
)
async def test_main_menu_only_offers_actions_with_matching_games(
    disk_store: MemoryDiskStore,
    event: Event,
    status: EventStatus,
    archived: bool,
    scheduled: bool,
    registration_status: AttendanceStatus | None,
    has_signup: bool,
    has_registered: bool,
) -> None:
    game = event.model_copy(
        update={
            "event_id": "12345678-1234-5678-1234-567812345678",
            "status": status,
            "archived_at": datetime.now(UTC) if archived else None,
            "registration_open_at": datetime.now(UTC) + timedelta(days=1) if scheduled else None,
        }
    )
    engine, _, _, tables = await engine_setup(disk_store, game, admin=True)
    if registration_status is not None:
        await tables.import_missing([my_games_registration(engine, game, registration_status)])

    menu = await engine.handle(inbound(1, MAIN_MENU, callback=True))
    values = [button.value for button in menu.buttons]

    assert (ENLIST in values) is has_signup
    for action in (GAME_WISHES, CANCEL, MY_GAMES):
        assert (action in values) is has_registered
    assert PROFILE in values and CONFIRM in values and ADMIN in values
    inline = telegram_inline_payload(menu, 1)
    deferred = CloudflareTelegramEgress._message_payload(1, menu.text, menu.buttons)
    for payload in (inline, deferred):
        buttons = [button for row in payload["reply_markup"]["inline_keyboard"] for button in row]
        callbacks = [button["callback_data"] for button in buttons]
        assert all(1 <= len(value.encode("utf-8")) <= 64 for value in callbacks)
        assert [decode_callback(value) for value in callbacks] == values
        assert [button["text"] for button in buttons if button["callback_data"] == "Мои игры"] == (
            ["🎭 Мои игры"] if has_registered else []
        )


@pytest.mark.asyncio
async def test_main_menu_shows_both_game_action_groups_and_hides_them_after_archive(
    disk_store: MemoryDiskStore, event: Event
) -> None:
    second = event.model_copy(
        update={"event_id": "second-game", "disk_resource_path": "disk:/larp-bot/events/second-game.xlsx"}
    )
    engine, _, _, tables = await engine_setup(disk_store, event, second)
    await tables.import_missing([my_games_registration(engine, event)])
    menu = await engine.handle(inbound(1, MAIN_MENU, callback=True))
    assert [button.value for button in menu.buttons] == [PROFILE, ENLIST, CONFIRM, GAME_WISHES, CANCEL, MY_GAMES]

    await engine.events.archive(event.event_id, datetime.now(UTC))
    await engine.events.archive(second.event_id, datetime.now(UTC))
    updated = await engine.handle(inbound(2, MAIN_MENU, callback=True))
    assert [button.value for button in updated.buttons] == [PROFILE, CONFIRM]


@pytest.mark.asyncio
@pytest.mark.parametrize("local_cancelled", [False, True])
@pytest.mark.parametrize("mutually_linked", [True, False])
@pytest.mark.parametrize("platform", [Platform.TELEGRAM, Platform.VK])
async def test_main_menu_respects_global_registration_and_requires_mutual_account_links(
    disk_store: MemoryDiskStore, event: Event, mutually_linked: bool, platform: Platform, local_cancelled: bool
) -> None:
    engine, users, _, tables = await engine_setup(disk_store, event)
    engine.registrations.users = users
    await users.save(
        TelegramUser(
            tg_id=1,
            full_name="Иванов Иван",
            vk_url="https://vk.com/id22",
            linked_vk_id=22,
            telegram_handle="@linked_player",
            crossplay=True,
            needs_pass=False,
        )
    )
    await users.save(
        VkUser(
            vk_id=22,
            full_name="Иванов Иван",
            telegram_handle="@linked_player" if mutually_linked else "@other",
            crossplay=True,
            needs_pass=False,
        )
    )
    other_platform = Platform.VK if platform is Platform.TELEGRAM else Platform.TELEGRAM
    other_id = 22 if other_platform is Platform.VK else 1
    await tables.import_missing(
        [
            Registration(
                event_id=event.event_id,
                participant_key=engine.registrations.key(other_platform, other_id, event.event_id),
                display_name="Иванов Иван",
                wish_play="Без пожеланий",
            )
        ]
    )
    identity = BotIdentity(platform=platform, platform_user_id=1 if platform is Platform.TELEGRAM else 22)
    if local_cancelled:
        await tables.import_missing(
            [
                Registration(
                    event_id=event.event_id,
                    participant_key=engine.registrations.key(platform, identity.platform_user_id, event.event_id),
                    display_name="Иванов Иван",
                    wish_play="Без пожеланий",
                    attendance_status=AttendanceStatus.CANCELLED,
                )
            ]
        )
    message = InboundMessage(identity=identity, update_id="1", text=MAIN_MENU, telegram_username="linked_player")
    menu = await engine.handle(message)
    values = [button.value for button in menu.buttons]
    assert (ENLIST in values) is not mutually_linked
    for action in (GAME_WISHES, CANCEL, MY_GAMES):
        assert (action in values) is mutually_linked


@pytest.mark.asyncio
async def test_main_menu_scans_beyond_first_event_page_without_migrating_workbooks(
    disk_store: MemoryDiskStore,
) -> None:
    games = [my_games_event(index, status=EventStatus.CLOSED) for index in range(12)]
    games[-1].status = EventStatus.CREATED
    engine, _, _, tables = await engine_setup(disk_store, games[0], *games[1:])
    await tables.import_missing([my_games_registration(engine, games[-2])])
    original_migration_dates = [(await engine.events.get(game.event_id)).registrations_migrated_at for game in games]

    menu = await engine.handle(inbound(1, MAIN_MENU, callback=True))

    assert [button.value for button in menu.buttons] == [PROFILE, ENLIST, CONFIRM, GAME_WISHES, CANCEL, MY_GAMES]
    assert [
        (await engine.events.get(game.event_id)).registrations_migrated_at for game in games
    ] == original_migration_dates


@pytest.mark.asyncio
async def test_main_menu_stops_after_finding_both_action_groups(
    disk_store: MemoryDiskStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    games = [my_games_event(index) for index in range(12)]
    engine, _, _, tables = await engine_setup(disk_store, games[0], *games[1:])
    await tables.import_missing([my_games_registration(engine, games[0])])
    list_page = AsyncMock(wraps=engine.events.list_page)
    monkeypatch.setattr(engine.events, "list_page", list_page)

    menu = await engine.handle(inbound(1, MAIN_MENU, callback=True))

    assert [button.value for button in menu.buttons] == [PROFILE, ENLIST, CONFIRM, GAME_WISHES, CANCEL, MY_GAMES]
    assert list_page.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", [Platform.TELEGRAM, Platform.VK])
@pytest.mark.parametrize(
    ("role", "admin", "leader", "allowed"),
    [
        (None, True, False, True),
        (PrivilegedRole.GAMEMASTER, False, True, True),
        (PrivilegedRole.GAMEMASTER_VIEWER, False, False, True),
        (PrivilegedRole.PASS_MANAGER, False, False, True),
        (PrivilegedRole.GAMEMASTER, False, False, False),
        (None, False, False, False),
    ],
)
async def test_game_management_shows_google_admin_roster_only_to_existing_table_viewers(
    disk_store: MemoryDiskStore,
    event: Event,
    platform: Platform,
    role: PrivilegedRole | None,
    admin: bool,
    leader: bool,
    allowed: bool,
) -> None:
    google_url = "https://drive.google.com/file/d/private-administrative-roster/view"
    game = event.model_copy(update={"master_table_google_url": google_url})
    engine, users, publisher, _ = await engine_setup(
        disk_store, game, privileged_role=role, admin=admin, vk_admin_ids={22} if admin else set()
    )
    identity = BotIdentity(platform=platform, platform_user_id=1 if platform is Platform.TELEGRAM else 22)
    if platform is Platform.VK:
        await users.save(
            VkUser(vk_id=22, full_name="Петрова Анна", privileged_role=role, is_gamemaster=role is not None)
        )
    if leader:
        await engine.events.add_leader(game.event_id, identity)

    menu = await engine.handle(
        InboundMessage(identity=identity, update_id="management-google-link", callback=f"ag:manage:{game.event_id}")
    )

    assert (google_url in menu.text) is allowed
    assert ("Административная таблица (Google Drive):" in menu.text) is allowed
    if allowed:
        assert menu.text.count(google_url) == 1
        assert MASTER_TABLE_DISCLAIMER in menu.text
        assert GAME_FILES in [button.label for button in menu.buttons]
    assert game.public_registration_url not in menu.text
    assert publisher.commands == []
    assert not menu.command_enqueued and not menu.deferred


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", [Platform.TELEGRAM, Platform.VK])
async def test_game_management_missing_google_roster_link_does_not_start_table_refresh(
    disk_store: MemoryDiskStore, event: Event, platform: Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, _, publisher, _ = await engine_setup(disk_store, event, admin=True, vk_admin_ids={22})
    engine.administration.showcase.mirrors_google_tables = True
    ensure_tables = AsyncMock(side_effect=AssertionError("opening management must not refresh tables"))
    monkeypatch.setattr(engine.administration, "ensure_event_tables", ensure_tables)
    identity = BotIdentity(platform=platform, platform_user_id=1 if platform is Platform.TELEGRAM else 22)

    menu = await engine.handle(
        InboundMessage(identity=identity, update_id="management-missing-link", callback=f"ag:manage:{event.event_id}")
    )

    assert "Административная таблица (Google Drive):\nСсылка ещё не подготовлена" in menu.text
    assert event.public_registration_url not in menu.text
    assert GAME_FILES in [button.label for button in menu.buttons]
    assert publisher.commands == []
    ensure_tables.assert_not_awaited()
    assert not menu.command_enqueued and not menu.deferred
