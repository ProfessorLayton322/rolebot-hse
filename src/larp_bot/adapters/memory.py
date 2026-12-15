from __future__ import annotations

from collections.abc import Collection, Sequence
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta

from larp_bot.domain.models import (
    MAX_EVENT_PAGE_SIZE,
    AttendanceStatus,
    BotIdentity,
    Button,
    Event,
    EventStatus,
    OrderedRegistrationCommand,
    PassReview,
    Platform,
    PrivilegedRole,
    Registration,
    RegistrationQuestion,
    ScheduledLifecycleEvent,
    TelegramUser,
    User,
    UserPassPreference,
)
from larp_bot.domain.registration_queues import queue_key


class MemoryUserRepository:
    def __init__(self) -> None:
        self.rows: dict[tuple[Platform, int], User] = {}

    async def get(self, platform: Platform, user_id: int) -> User | None:
        value = self.rows.get((platform, user_id))
        return None if value is None else deepcopy(value)

    async def find_linked(self, user: User) -> User | None:
        if isinstance(user, TelegramUser):
            if user.linked_vk_id is None or user.telegram_handle is None:
                return None
            owners = [
                profile
                for (platform, _), profile in self.rows.items()
                if platform is Platform.TELEGRAM
                and isinstance(profile, TelegramUser)
                and profile.linked_vk_id == user.linked_vk_id
                and profile.telegram_handle == user.telegram_handle
            ]
            if len(owners) != 1 or owners[0].tg_id != user.tg_id:
                return None
            linked = self.rows.get((Platform.VK, user.linked_vk_id))
            if linked is None or linked.telegram_handle != user.telegram_handle:
                return None
            return deepcopy(linked)
        if user.telegram_handle is None:
            return None
        matches = [
            profile
            for (platform, _), profile in self.rows.items()
            if platform is Platform.TELEGRAM
            and isinstance(profile, TelegramUser)
            and profile.linked_vk_id == user.vk_id
            and profile.telegram_handle == user.telegram_handle
        ]
        return deepcopy(matches[0]) if len(matches) == 1 else None

    async def find_telegram_by_handle(self, handle: str) -> TelegramUser | None:
        matches = [
            user
            for (platform, _), user in self.rows.items()
            if platform is Platform.TELEGRAM and getattr(user, "telegram_handle", None) == handle
        ]
        if len(matches) != 1:
            return None
        match = matches[0]
        assert isinstance(match, TelegramUser)
        return deepcopy(match)

    async def update_telegram_handle(self, user_id: int, handle: str) -> None:
        user = self.rows.get((Platform.TELEGRAM, user_id))
        if isinstance(user, TelegramUser):
            user.telegram_handle = handle
            user.updated_at = datetime.now(UTC)

    async def update_telegram_link(
        self,
        user_id: int,
        handle: str | None,
        linked_vk_id: int | None,
    ) -> None:
        user = self.rows.get((Platform.TELEGRAM, user_id))
        if isinstance(user, TelegramUser):
            user.telegram_handle = handle
            user.linked_vk_id = linked_vk_id
            user.updated_at = datetime.now(UTC)

    async def save(self, user: User) -> None:
        platform = Platform.TELEGRAM if hasattr(user, "tg_id") else Platform.VK
        user_id = user.tg_id if hasattr(user, "tg_id") else user.vk_id
        self.rows[(platform, user_id)] = deepcopy(user)

    async def set_larp_experience(self, platform: Platform, user_id: int, experienced: bool) -> None:
        user = self.rows.get((platform, user_id))
        if user is not None:
            user.larp_experience = experienced
            user.updated_at = datetime.now(UTC)

    async def grant_larp_experience(self, platform: Platform, user_id: int) -> None:
        user = self.rows.get((platform, user_id))
        if user is not None:
            user.larp_experience = True
            user.updated_at = datetime.now(UTC)

    async def set_privileged_role(
        self,
        platform: Platform,
        user_id: int,
        role: PrivilegedRole,
        operation_id: str,
    ) -> None:
        user = self.rows[(platform, user_id)]
        if user.effective_privileged_role is not role or user.gamemaster_grant_operation_id != operation_id:
            user.privileged_role = role
            user.is_gamemaster = True
            user.gamemaster_grant_operation_id = operation_id

    async def clear_privileged_role(self, platform: Platform, user_id: int, operation_id: str) -> None:
        user = self.rows[(platform, user_id)]
        if user.effective_privileged_role is not None:
            user.privileged_role = None
            user.is_gamemaster = False
            user.gamemaster_grant_operation_id = operation_id

    async def list_pass_preferences(self) -> Sequence[UserPassPreference]:
        return [
            UserPassPreference(
                platform=platform,
                user_id=user_id,
                needs_pass=user.needs_pass,
                telegram_handle=user.telegram_handle,
                linked_vk_id=user.linked_vk_id if isinstance(user, TelegramUser) else None,
                updated_at=user.updated_at,
            )
            for (platform, user_id), user in self.rows.items()
        ]

    async def list_all(self) -> Sequence[User]:
        return deepcopy(list(self.rows.values()))

    async def claim_delivery(
        self,
        platform: Platform,
        user_id: int,
        operation_id: str,
        buttons: Sequence[Button] = (),
    ) -> bool:
        user = self.rows.get((platform, user_id))
        if user is None:
            return True
        if user.last_delivery_operation_id == operation_id:
            return False
        user.last_delivery_operation_id = operation_id
        user.last_bot_buttons = list(buttons)
        return True


class MemoryEventRepository:
    def __init__(self, events: Sequence[Event] = ()) -> None:
        self.rows = {event.event_id: deepcopy(event) for event in events}
        self.leaders: dict[str, set[tuple[Platform, int]]] = {event.event_id: set() for event in events}

    async def get(self, event_id: str) -> Event | None:
        event = self.rows.get(event_id)
        return None if event is None else deepcopy(event)

    async def get_by_signup_token(self, signup_token: str) -> Event | None:
        matches = [event for event in self.rows.values() if event.signup_token == signup_token]
        if len(matches) > 1:
            raise RuntimeError("duplicate game signup token")
        return None if not matches else deepcopy(matches[0])

    async def get_by_telegram_chat_id(self, chat_id: int) -> Event | None:
        matches = [event for event in self.rows.values() if event.telegram_chat_id == chat_id]
        if len(matches) > 1:
            raise RuntimeError("duplicate Telegram chat binding")
        return None if not matches else deepcopy(matches[0])

    async def create(self, event: Event, leaders: Sequence[BotIdentity] = ()) -> None:
        if event.event_id in self.rows:
            raise ValueError("event exists")
        self.rows[event.event_id] = deepcopy(event)
        self.leaders[event.event_id] = {(leader.platform, leader.platform_user_id) for leader in leaders}

    async def add_leader(self, event_id: str, leader: BotIdentity) -> bool:
        if event_id not in self.rows:
            return False
        identity = (leader.platform, leader.platform_user_id)
        event_leaders = self.leaders.setdefault(event_id, set())
        if identity in event_leaders:
            return False
        event_leaders.add(identity)
        return True

    async def remove_leader(self, event_id: str, leader: BotIdentity) -> bool:
        identity = (leader.platform, leader.platform_user_id)
        event_leaders = self.leaders.get(event_id)
        if event_leaders is None or identity not in event_leaders:
            return False
        event_leaders.remove(identity)
        return True

    async def list_leaders(self, event_id: str) -> Sequence[BotIdentity]:
        return [
            BotIdentity(platform=platform, platform_user_id=user_id)
            for platform, user_id in sorted(
                self.leaders.get(event_id, set()), key=lambda item: (item[0].value, item[1])
            )
        ]

    async def set_status(self, event_id: str, status: EventStatus) -> bool:
        event = self.rows.get(event_id)
        if event is None:
            return False
        changed = event.status is not status
        event.status = status
        event.updated_at = datetime.now(event.updated_at.tzinfo)
        return changed

    async def set_registration_open_at(self, event_id: str, opens_at: datetime | None) -> bool:
        event = self.rows.get(event_id)
        if event is None or event.registration_open_at == opens_at:
            return False
        event.registration_open_at = opens_at
        event.registration_open_notified_recipients = []
        event.registration_open_notification_completed_at = None
        event.updated_at = datetime.now(event.updated_at.tzinfo)
        return True

    async def list_due_lifecycle_events(
        self,
        due_by: datetime,
        *,
        limit: int = 300,
    ) -> Sequence[ScheduledLifecycleEvent]:
        values = [
            event
            for event in self.rows.values()
            if (
                event.registration_open_at is not None
                and event.registration_open_at <= due_by
                and event.registration_open_notification_completed_at is None
                and event.archived_at is None
                and event.status is not EventStatus.CLOSED
            )
            or (
                event.confirmation_open_at is not None
                and event.confirmation_open_at <= due_by
                and event.confirmation_deadline is not None
                and event.archived_at is None
                and event.status is EventStatus.CREATED
            )
            or (
                event.scheduled_close_at is not None
                and event.scheduled_close_at <= due_by
                and event.scheduled_close_completed_at is None
                and (event.archived_at is None or event.scheduled_close_operation_id is not None)
            )
        ]
        values.sort(key=lambda event: event.event_id)
        return [
            ScheduledLifecycleEvent(
                event_id=event.event_id,
                name=event.name,
                game_date=event.game_date,
                status=event.status,
                registration_open_at=event.registration_open_at,
                registration_open_notified_recipients=event.registration_open_notified_recipients,
                registration_open_notification_completed_at=event.registration_open_notification_completed_at,
                confirmation_open_at=event.confirmation_open_at,
                confirmation_deadline=event.confirmation_deadline,
                scheduled_close_at=event.scheduled_close_at,
                scheduled_close_operation_id=event.scheduled_close_operation_id,
                scheduled_close_completed_at=event.scheduled_close_completed_at,
                archived_at=event.archived_at,
            )
            for event in values[:limit]
        ]

    async def list_due_registration_notifications(
        self,
        opened_by: datetime,
        *,
        limit: int = 100,
    ) -> Sequence[Event]:
        values = [
            event
            for event in self.rows.values()
            if event.registration_open_at is not None
            and event.registration_open_at <= opened_by
            and event.registration_open_notification_completed_at is None
            and event.archived_at is None
            and event.status is not EventStatus.CLOSED
        ]
        values.sort(key=lambda event: (event.registration_open_at or opened_by, event.event_id))
        return deepcopy(values[:limit])

    async def mark_registration_open_notification_delivered(self, event_id: str, recipient: str) -> None:
        event = self.rows[event_id]
        if recipient not in event.registration_open_notified_recipients:
            event.registration_open_notified_recipients.append(recipient)
            event.updated_at = datetime.now(event.updated_at.tzinfo)

    async def complete_registration_open_notification(self, event_id: str, completed_at: datetime) -> None:
        event = self.rows[event_id]
        if event.registration_open_notification_completed_at is None:
            event.registration_open_notification_completed_at = completed_at
            event.updated_at = completed_at

    async def set_confirmation_schedule(
        self,
        event_id: str,
        opens_at: datetime | None,
        deadline: datetime | None,
    ) -> bool:
        if (opens_at is None) != (deadline is None):
            raise ValueError("confirmation opening and deadline must be set together")
        event = self.rows.get(event_id)
        if event is None or (event.confirmation_open_at == opens_at and event.confirmation_deadline == deadline):
            return False
        event.confirmation_open_at = opens_at
        event.confirmation_deadline = deadline
        event.updated_at = datetime.now(event.updated_at.tzinfo)
        return True

    async def list_due_confirmation_openings(
        self,
        opened_by: datetime,
        *,
        limit: int = 100,
    ) -> Sequence[Event]:
        values = [
            event
            for event in self.rows.values()
            if event.confirmation_open_at is not None
            and event.confirmation_open_at <= opened_by
            and event.confirmation_deadline is not None
            and event.archived_at is None
            and event.status is EventStatus.CREATED
        ]
        values.sort(key=lambda event: (event.confirmation_open_at or opened_by, event.event_id))
        return deepcopy(values[:limit])

    async def open_scheduled_confirmation(
        self,
        event_id: str,
        opens_at: datetime,
        deadline: datetime,
    ) -> bool:
        event = self.rows.get(event_id)
        if (
            event is None
            or event.archived_at is not None
            or event.status is not EventStatus.CREATED
            or event.confirmation_open_at != opens_at
            or event.confirmation_deadline != deadline
        ):
            return False
        event.status = EventStatus.CONFIRMATION_OPEN
        event.confirmation_open_at = None
        event.updated_at = datetime.now(event.updated_at.tzinfo)
        return True

    async def set_scheduled_close_at(self, event_id: str, closes_at: datetime | None) -> bool:
        event = self.rows.get(event_id)
        if event is None or event.scheduled_close_operation_id is not None:
            return False
        if event.scheduled_close_at == closes_at:
            return False
        event.scheduled_close_at = closes_at
        event.scheduled_close_notified_recipients = []
        event.scheduled_close_completed_at = None
        event.updated_at = datetime.now(event.updated_at.tzinfo)
        return True

    async def list_due_scheduled_closings(
        self,
        closed_by: datetime,
        *,
        limit: int = 100,
    ) -> Sequence[Event]:
        values = [
            event
            for event in self.rows.values()
            if event.scheduled_close_at is not None
            and event.scheduled_close_at <= closed_by
            and event.scheduled_close_completed_at is None
            and (event.archived_at is None or event.scheduled_close_operation_id is not None)
        ]
        values.sort(key=lambda event: (event.scheduled_close_at or closed_by, event.event_id))
        return deepcopy(values[:limit])

    async def complete_scheduled_close_actions(
        self,
        event_id: str,
        operation_id: str,
        completed_at: datetime,
    ) -> bool:
        event = self.rows.get(event_id)
        if event is None:
            return False
        if event.scheduled_close_operation_id != operation_id:
            return False
        if event.archived_at is not None:
            return True
        event.status = EventStatus.CLOSED
        event.archived_at = completed_at
        event.updated_at = completed_at
        return True

    async def start_scheduled_close(
        self,
        event_id: str,
        operation_id: str,
        started_at: datetime,
    ) -> bool:
        event = self.rows.get(event_id)
        if event is None:
            return False
        if event.scheduled_close_operation_id == operation_id:
            return True
        if event.archived_at is not None or event.scheduled_close_operation_id is not None:
            return False
        event.status = EventStatus.CLOSED
        event.scheduled_close_operation_id = operation_id
        event.updated_at = started_at
        return True

    async def mark_scheduled_close_notification_delivered(
        self,
        event_id: str,
        operation_id: str,
        recipient: str,
    ) -> None:
        event = self.rows[event_id]
        if (
            event.scheduled_close_operation_id == operation_id
            and recipient not in event.scheduled_close_notified_recipients
        ):
            event.scheduled_close_notified_recipients.append(recipient)
            event.updated_at = datetime.now(event.updated_at.tzinfo)

    async def complete_scheduled_close_notifications(
        self,
        event_id: str,
        operation_id: str,
        completed_at: datetime,
    ) -> None:
        event = self.rows[event_id]
        if event.scheduled_close_operation_id == operation_id and event.scheduled_close_completed_at is None:
            event.scheduled_close_completed_at = completed_at
            event.updated_at = completed_at

    async def set_player_amount(self, event_id: str, player_amount: int) -> bool:
        event = self.rows.get(event_id)
        if event is None:
            return False
        changed = event.player_amount != player_amount
        event.player_amount = player_amount
        event.updated_at = datetime.now(event.updated_at.tzinfo)
        return changed

    async def set_registration_question(self, event_id: str, question: RegistrationQuestion) -> None:
        event = self.rows[event_id]
        event.registration_question = question.model_copy(deep=True)
        event.player_amount = sum(option.player_amount for option in question.options)
        event.updated_at = datetime.now(UTC)

    async def set_details(self, event_id: str, name: str, game_date: date) -> bool:
        event = self.rows.get(event_id)
        if event is None:
            return False
        changed = event.name != name or event.game_date != game_date
        if not changed:
            return False
        event.name = name
        event.game_date = game_date
        event.updated_at = datetime.now(event.updated_at.tzinfo)
        return True

    async def set_post_links(self, event_id: str, telegram_post_url: str, vk_post_url: str) -> bool:
        event = self.rows.get(event_id)
        if event is None:
            return False
        changed = event.telegram_post_url != telegram_post_url or event.vk_post_url != vk_post_url
        event.telegram_post_url = telegram_post_url
        event.vk_post_url = vk_post_url
        event.updated_at = datetime.now(event.updated_at.tzinfo)
        return changed

    async def bind_telegram_chat(self, event_id: str, chat_id: int) -> bool:
        event = self.rows.get(event_id)
        if event is None or event.archived_at is not None:
            return False
        if event.telegram_chat_id is not None:
            return event.telegram_chat_id == chat_id
        if any(other.telegram_chat_id == chat_id for other in self.rows.values()):
            return False
        event.telegram_chat_id = chat_id
        event.updated_at = datetime.now(event.updated_at.tzinfo)
        return True

    async def set_telegram_chat_invite_link(self, event_id: str, chat_id: int, invite_link: str) -> bool:
        event = self.rows.get(event_id)
        if event is None or event.telegram_chat_id != chat_id or event.telegram_chat_invite_link is not None:
            return False
        event.telegram_chat_invite_link = invite_link
        event.updated_at = datetime.now(event.updated_at.tzinfo)
        return True

    async def open_confirmation(self, event_id: str, deadline: datetime) -> bool:
        event = self.rows.get(event_id)
        if event is None:
            return False
        changed = event.status is not EventStatus.CONFIRMATION_OPEN or event.confirmation_deadline != deadline
        event.status = EventStatus.CONFIRMATION_OPEN
        event.confirmation_open_at = None
        event.confirmation_deadline = deadline
        event.updated_at = datetime.now(event.updated_at.tzinfo)
        return changed

    async def mark_registrations_migrated(self, event_id: str, migrated_at: datetime) -> None:
        event = self.rows[event_id]
        event.registrations_migrated_at = migrated_at
        event.updated_at = migrated_at

    async def set_public_table(
        self,
        event_id: str,
        resource_path: str,
        public_url: str,
        google_url: str | None = None,
    ) -> bool:
        event = self.rows.get(event_id)
        if event is None or event.public_table_public_url is not None:
            return False
        self.rows[event_id] = Event.model_validate(
            event.model_dump()
            | {
                "public_table_resource_path": resource_path,
                "public_table_public_url": public_url,
                "public_table_google_url": google_url,
                "updated_at": datetime.now(event.updated_at.tzinfo),
            }
        )
        return True

    async def archive(self, event_id: str, archived_at: datetime) -> bool:
        event = self.rows.get(event_id)
        if event is None or event.archived_at is not None:
            return False
        self.rows[event_id] = Event.model_validate(
            event.model_dump()
            | {
                "status": EventStatus.CLOSED,
                "archived_at": archived_at,
                "updated_at": archived_at,
            }
        )
        return True

    async def unarchive(self, event_id: str, updated_at: datetime) -> bool:
        event = self.rows.get(event_id)
        if event is None or event.archived_at is None:
            return False
        self.rows[event_id] = Event.model_validate(
            event.model_dump()
            | {
                "archived_at": None,
                "updated_at": updated_at,
            }
        )
        return True

    async def set_pass_table(
        self,
        event_id: str,
        resource_path: str,
        public_url: str,
        google_url: str | None = None,
    ) -> bool:
        event = self.rows.get(event_id)
        if event is None or event.pass_table_public_url is not None:
            return False
        self.rows[event_id] = Event.model_validate(
            event.model_dump()
            | {
                "pass_table_resource_path": resource_path,
                "pass_table_public_url": public_url,
                "pass_table_google_url": google_url,
                "updated_at": datetime.now(event.updated_at.tzinfo),
            }
        )
        return True

    async def set_google_table_links(
        self,
        event_id: str,
        *,
        master_url: str | None = None,
        public_url: str | None = None,
        pass_url: str | None = None,
    ) -> bool:
        event = self.rows.get(event_id)
        if event is None:
            return False
        self.rows[event_id] = Event.model_validate(
            event.model_dump()
            | {
                "master_table_google_url": master_url or event.master_table_google_url,
                "public_table_google_url": public_url or event.public_table_google_url,
                "pass_table_google_url": pass_url or event.pass_table_google_url,
                "updated_at": datetime.now(event.updated_at.tzinfo),
            }
        )
        return True

    async def set_yandex_table_links(
        self,
        event_id: str,
        *,
        master_url: str | None = None,
        public_url: str | None = None,
        pass_url: str | None = None,
    ) -> bool:
        event = self.rows.get(event_id)
        if event is None:
            return False
        self.rows[event_id] = Event.model_validate(
            event.model_dump()
            | {
                "public_registration_url": master_url or event.public_registration_url,
                "public_table_public_url": public_url or event.public_table_public_url,
                "pass_table_public_url": pass_url or event.pass_table_public_url,
                "updated_at": datetime.now(event.updated_at.tzinfo),
            }
        )
        return True

    async def set_achievement(self, event_id: str, resource_path: str, public_url: str) -> bool:
        event = self.rows.get(event_id)
        if event is None or event.achievement_public_url is not None:
            return False
        self.rows[event_id] = Event.model_validate(
            event.model_dump()
            | {
                "achievement_resource_path": resource_path,
                "achievement_public_url": public_url,
                "updated_at": datetime.now(event.updated_at.tzinfo),
            }
        )
        return True

    async def append_confirmed_notification(self, event_id: str, text: str, operation_id: str) -> bool:
        event = self.rows.get(event_id)
        if event is None:
            return False
        if event.last_confirmed_notification_operation_id == operation_id:
            return False
        event.confirmed_notifications.append(text)
        event.last_confirmed_notification_operation_id = operation_id
        event.updated_at = datetime.now(event.updated_at.tzinfo)
        return True

    async def set_reserve_promotion(
        self,
        event_id: str,
        operation_id: str,
        participant_key: str | None,
    ) -> None:
        event = self.rows[event_id]
        event.last_reserve_promotion_operation_id = operation_id
        event.last_reserve_promotion_participant_key = participant_key
        event.updated_at = datetime.now(event.updated_at.tzinfo)

    async def mark_reserve_promotion_delivered(self, event_id: str, operation_id: str) -> None:
        event = self.rows[event_id]
        event.last_reserve_promotion_delivered_operation_id = operation_id
        event.updated_at = datetime.now(event.updated_at.tzinfo)

    async def set_confirmed_link_promotion(
        self,
        event_id: str,
        operation_id: str,
        participant_key: str | None,
    ) -> None:
        event = self.rows[event_id]
        event.last_confirmed_link_promotion_operation_id = operation_id
        event.last_confirmed_link_promotion_participant_key = participant_key
        event.updated_at = datetime.now(event.updated_at.tzinfo)

    async def mark_confirmed_link_promotion_delivered(self, event_id: str, operation_id: str) -> None:
        event = self.rows[event_id]
        event.last_confirmed_link_promotion_delivered_operation_id = operation_id
        event.updated_at = datetime.now(event.updated_at.tzinfo)

    async def set_participant_removal(
        self,
        event_id: str,
        operation_id: str,
        participant_keys: Sequence[str],
    ) -> None:
        event = self.rows[event_id]
        if event.last_participant_removal_operation_id == operation_id:
            return
        event.last_participant_removal_operation_id = operation_id
        event.participant_removal_keys = list(participant_keys)
        event.participant_removal_notified_keys = []
        event.updated_at = datetime.now(event.updated_at.tzinfo)

    async def add_participant_removal_keys(
        self,
        event_id: str,
        operation_id: str,
        participant_keys: Sequence[str],
    ) -> None:
        event = self.rows[event_id]
        if event.last_participant_removal_operation_id != operation_id:
            return
        added = [key for key in dict.fromkeys(participant_keys) if key not in event.participant_removal_keys]
        if added:
            event.participant_removal_keys.extend(added)
            event.updated_at = datetime.now(event.updated_at.tzinfo)

    async def mark_participant_removal_delivered(
        self,
        event_id: str,
        operation_id: str,
        participant_key: str,
    ) -> None:
        event = self.rows[event_id]
        if (
            event.last_participant_removal_operation_id == operation_id
            and participant_key not in event.participant_removal_notified_keys
        ):
            event.participant_removal_notified_keys.append(participant_key)
            event.updated_at = datetime.now(event.updated_at.tzinfo)

    async def delete(self, event_id: str) -> bool:
        self.leaders.pop(event_id, None)
        return self.rows.pop(event_id, None) is not None

    async def list_page(
        self,
        *,
        statuses: Collection[EventStatus] | None = None,
        after: tuple[datetime, str] | None = None,
        before: tuple[datetime, str] | None = None,
        archived: bool | None = None,
        registration_opened: bool | None = None,
        newest_first: bool = False,
        limit: int = 10,
    ) -> Sequence[Event]:
        # Mirror the storage cap so tests catch callers asking for a page that
        # the YDB repository would reject at runtime.
        if limit < 1 or limit > MAX_EVENT_PAGE_SIZE:
            raise ValueError(f"event page size must be between 1 and {MAX_EVENT_PAGE_SIZE}")
        if after is not None and before is not None:
            raise ValueError("only one event-page cursor may be supplied")
        values = sorted(
            self.rows.values(),
            key=lambda event: (event.created_at, event.event_id),
            reverse=newest_first,
        )
        if statuses is not None:
            accepted = set(statuses)
            values = [event for event in values if event.status in accepted]
        if archived is not None:
            values = [event for event in values if (event.archived_at is not None) is archived]
        if registration_opened is not None:
            current = datetime.now(UTC)
            values = [event for event in values if event.registration_is_open(current) is registration_opened]
        if after is not None:
            if newest_first:
                values = [event for event in values if (event.created_at, event.event_id) < after]
            else:
                values = [event for event in values if (event.created_at, event.event_id) > after]
        if before is not None:
            if newest_first:
                values = [event for event in values if (event.created_at, event.event_id) > before]
            else:
                values = [event for event in values if (event.created_at, event.event_id) < before]
            values = values[-limit:]
        return deepcopy(values[:limit])


class MemoryRegistrationRepository:
    def __init__(self, registrations: Sequence[Registration] = ()) -> None:
        self.participation_deliveries: set[tuple[str, str, str]] = set()
        self.rows = {
            (registration.event_id, registration.participant_key): deepcopy(registration)
            for registration in registrations
        }

    async def participation_notification_delivered(self, event_id: str, participant_key: str, request_id: str) -> bool:
        return (event_id, participant_key, request_id) in self.participation_deliveries

    async def mark_participation_notification_delivered(
        self, event_id: str, participant_key: str, request_id: str
    ) -> None:
        self.participation_deliveries.add((event_id, participant_key, request_id))

    async def get(self, event_id: str, participant_key: str) -> Registration | None:
        value = self.rows.get((event_id, participant_key))
        return None if value is None else deepcopy(value)

    async def find_by_telegram_profile(self, profile: str) -> Sequence[Registration]:
        values = [registration for registration in self.rows.values() if registration.telegram_profile == profile]
        return deepcopy(sorted(values, key=lambda item: (item.event_id, item.participant_key)))

    async def list_for_event(self, event_id: str) -> Sequence[Registration]:
        values = [value for (stored_event_id, _), value in self.rows.items() if stored_event_id == event_id]
        return deepcopy(sorted(values, key=lambda item: (item.created_at, item.participant_key)))

    async def list_page_for_event(
        self,
        event_id: str,
        *,
        statuses: Collection[AttendanceStatus] | None = None,
        after: tuple[datetime, str] | None = None,
        before: tuple[datetime, str] | None = None,
        limit: int = 10,
    ) -> Sequence[Registration]:
        if after is not None and before is not None:
            raise ValueError("only one registration-page cursor may be supplied")
        values = [value for (stored_event_id, _), value in self.rows.items() if stored_event_id == event_id]
        if statuses is not None:
            accepted = set(statuses)
            values = [registration for registration in values if registration.attendance_status in accepted]
        values.sort(key=lambda registration: (registration.created_at, registration.participant_key))
        if after is not None:
            values = [registration for registration in values if self._registration_cursor(registration) > after]
        if before is not None:
            values = [registration for registration in values if self._registration_cursor(registration) < before]
            values = values[-limit:]
        return deepcopy(values[:limit])

    @staticmethod
    def _registration_cursor(registration: Registration) -> tuple[datetime, str]:
        return registration.created_at, registration.participant_key

    async def import_missing(self, registrations: Sequence[Registration]) -> None:
        for registration in registrations:
            self.rows.setdefault(
                (registration.event_id, registration.participant_key),
                deepcopy(registration),
            )

    async def enlist(
        self,
        event_id: str,
        *,
        operation_id: str,
        participant_key: str,
        display_name: str,
        nickname: str | None = None,
        wish_play: str,
        larp_experience: bool | None = None,
        crossplay: bool | None = None,
        vk_profile: str = "",
        telegram_profile: str | None = None,
        answer_id: str | None = None,
    ) -> bool:
        key = (event_id, participant_key)
        registration = self.rows.get(key)
        if registration is not None and registration.last_operation_id == operation_id:
            return False
        queue_time = datetime.now(UTC)
        if registration is None or registration.attendance_status is AttendanceStatus.CANCELLED:
            latest = max(
                (
                    queue_key(row)[0]
                    for (stored_event_id, _), row in self.rows.items()
                    if stored_event_id == event_id and row.attendance_status is not AttendanceStatus.CANCELLED
                ),
                default=None,
            )
            if latest is not None:
                queue_time = max(queue_time, latest + timedelta(microseconds=1))
        if registration is None:
            registration = Registration(
                created_at=queue_time,
                event_id=event_id,
                participant_key=participant_key,
                display_name=display_name,
                nickname=nickname,
                wish_play=wish_play,
                larp_experience=larp_experience,
                crossplay=crossplay,
                vk_profile=vk_profile,
                telegram_profile=telegram_profile,
            )
            self.rows[key] = registration
        else:
            registration.display_name = display_name
            registration.nickname = nickname
            registration.wish_play = wish_play
            registration.larp_experience = larp_experience
            registration.crossplay = crossplay
            registration.vk_profile = vk_profile
            registration.telegram_profile = telegram_profile
            if registration.attendance_status is AttendanceStatus.CANCELLED:
                registration.attendance_status = AttendanceStatus.WAITING
                registration.created_at = queue_time
                registration.pass_review = None
        registration.answer_id = answer_id
        registration.answer_queue_at = queue_time if answer_id is not None else None
        registration.last_operation_id = operation_id
        registration.updated_at = datetime.now(UTC)
        return True

    async def update_answer(
        self,
        event_id: str,
        *,
        operation_id: str,
        participant_keys: Sequence[str],
        answer_id: str,
    ) -> bool:
        rows = [self.rows[(event_id, key)] for key in participant_keys if (event_id, key) in self.rows]
        if not rows or all(row.last_operation_id == operation_id for row in rows):
            return False
        if all(row.answer_id == answer_id for row in rows):
            return False
        latest = max(
            (
                queue_key(row)[0]
                for (stored, _), row in self.rows.items()
                if stored == event_id
                and row.answer_id == answer_id
                and row.attendance_status is not AttendanceStatus.CANCELLED
            ),
            default=datetime.now(UTC),
        )
        queue_time = max(datetime.now(UTC), latest + timedelta(microseconds=1))
        for row in rows:
            row.answer_id = answer_id
            row.answer_queue_at = queue_time
            row.last_operation_id = operation_id
            row.updated_at = datetime.now(UTC)
        return True

    async def update_profile(
        self,
        event_id: str,
        *,
        operation_id: str,
        participant_key: str,
        display_name: str,
        nickname: str | None,
        larp_experience: bool,
        crossplay: bool,
        vk_profile: str,
        telegram_profile: str | None,
    ) -> bool:
        registration = self.rows.get((event_id, participant_key))
        if registration is None or registration.last_operation_id == operation_id:
            return False
        registration.display_name = display_name
        registration.nickname = nickname
        registration.larp_experience = larp_experience
        registration.crossplay = crossplay
        registration.vk_profile = vk_profile
        registration.telegram_profile = telegram_profile
        registration.last_operation_id = operation_id
        registration.updated_at = datetime.now(UTC)
        return True

    async def request_pass_review(
        self,
        event_id: str,
        *,
        participant_keys: Sequence[str],
        review: PassReview,
        character_wish: str,
    ) -> bool:
        rows = [self.rows[(event_id, key)] for key in participant_keys if (event_id, key) in self.rows]
        waiting = [row for row in rows if row.attendance_status is AttendanceStatus.WAITING]
        if (
            not waiting
            or any(row.attendance_status is AttendanceStatus.CONFIRMED for row in rows)
            or any(row.pass_review is not None for row in waiting)
        ):
            return False
        now = datetime.now(UTC)
        for row in waiting:
            row.pass_review = review
            row.character_wish = character_wish
            row.last_operation_id = review.request_id
            row.updated_at = now
        return True

    async def resolve_pass_review(
        self,
        event_id: str,
        *,
        operation_id: str,
        participant_keys: Sequence[str],
        review: PassReview,
        admit: bool,
        character_wish: str,
        linked: bool,
        replaced_event_id: str | None = None,
        replaced_participant_keys: Sequence[str] = (),
    ) -> bool:
        rows = [self.rows[(event_id, key)] for key in participant_keys if (event_id, key) in self.rows]
        if any(row.pass_review == review and row.last_operation_id == operation_id for row in rows):
            return True
        if not any(row.pass_review == review and row.attendance_status is AttendanceStatus.WAITING for row in rows):
            return False
        if any(
            row.attendance_status is AttendanceStatus.CONFIRMED
            or (
                row.attendance_status is AttendanceStatus.WAITING
                and row.pass_review is not None
                and row.pass_review != review
            )
            for row in rows
        ):
            return False
        if admit and linked:
            await self.confirm_linked(
                event_id,
                operation_id=operation_id,
                participant_keys=participant_keys,
                character_wish=character_wish,
                replaced_event_id=replaced_event_id,
                replaced_participant_keys=replaced_participant_keys,
            )
        elif admit:
            await self.confirm(
                event_id,
                operation_id=operation_id,
                participant_key=participant_keys[0],
                character_wish=character_wish,
                replaced_event_id=replaced_event_id,
                replaced_participant_key=next(iter(replaced_participant_keys), None),
            )
        else:
            await self.cancel_linked(event_id, operation_id=operation_id, participant_keys=participant_keys)
        for row in rows:
            row.pass_review = review
        return True

    async def confirm(
        self,
        event_id: str,
        *,
        operation_id: str,
        participant_key: str,
        character_wish: str,
        replaced_event_id: str | None = None,
        replaced_participant_key: str | None = None,
    ) -> bool:
        if (replaced_event_id is None) != (replaced_participant_key is None):
            raise ValueError("replacement event and participant key must be supplied together")
        if replaced_event_id == event_id:
            raise ValueError("replacement event must differ from the confirmed event")
        registration = self.rows[(event_id, participant_key)]
        already_applied = registration.last_operation_id == operation_id
        if replaced_event_id is not None and replaced_participant_key is not None:
            self.rows.pop((replaced_event_id, replaced_participant_key), None)
        if already_applied:
            return False
        registration.character_wish = character_wish
        registration.attendance_status = AttendanceStatus.CONFIRMED
        registration.pass_review = None
        registration.last_operation_id = operation_id
        registration.updated_at = datetime.now(registration.updated_at.tzinfo)
        return True

    async def confirm_linked(
        self,
        event_id: str,
        *,
        operation_id: str,
        participant_keys: Sequence[str],
        character_wish: str,
        replaced_event_id: str | None = None,
        replaced_participant_keys: Sequence[str] = (),
    ) -> bool:
        if (replaced_event_id is None) != (not replaced_participant_keys):
            raise ValueError("replacement event and participant keys must be supplied together")
        if replaced_event_id == event_id:
            raise ValueError("replacement event must differ from the confirmed event")
        changed = False
        now = datetime.now(UTC)
        if replaced_event_id is not None:
            for participant_key in replaced_participant_keys:
                replaced = self.rows.get((replaced_event_id, participant_key))
                if replaced is not None and replaced.last_operation_id != operation_id:
                    replaced.attendance_status = AttendanceStatus.CANCELLED
                    replaced.pass_review = None
                    replaced.last_operation_id = operation_id
                    replaced.updated_at = now
                    changed = True
        for participant_key in participant_keys:
            registration = self.rows.get((event_id, participant_key))
            if registration is not None and registration.last_operation_id != operation_id:
                registration.character_wish = character_wish
                registration.attendance_status = AttendanceStatus.CONFIRMED
                registration.pass_review = None
                registration.last_operation_id = operation_id
                registration.updated_at = now
                changed = True
        return changed

    async def update_character_wish(
        self,
        event_id: str,
        *,
        operation_id: str,
        participant_key: str,
        character_wish: str,
    ) -> bool:
        registration = self.rows[(event_id, participant_key)]
        if registration.last_operation_id == operation_id:
            return False
        registration.character_wish = character_wish
        registration.last_operation_id = operation_id
        registration.updated_at = datetime.now(registration.updated_at.tzinfo)
        return True

    async def update_linked_character_wish(
        self,
        event_id: str,
        *,
        operation_id: str,
        participant_keys: Sequence[str],
        character_wish: str,
    ) -> bool:
        changed = False
        for participant_key in participant_keys:
            registration = self.rows.get((event_id, participant_key))
            if registration is not None and registration.last_operation_id != operation_id:
                registration.character_wish = character_wish
                registration.last_operation_id = operation_id
                registration.updated_at = datetime.now(registration.updated_at.tzinfo)
                changed = True
        return changed

    async def update_co_player_wish(
        self,
        event_id: str,
        *,
        operation_id: str,
        participant_key: str,
        wish_play: str,
    ) -> bool:
        registration = self.rows[(event_id, participant_key)]
        if registration.last_operation_id == operation_id:
            return False
        registration.wish_play = wish_play
        registration.last_operation_id = operation_id
        registration.updated_at = datetime.now(registration.updated_at.tzinfo)
        return True

    async def update_linked_co_player_wish(
        self,
        event_id: str,
        *,
        operation_id: str,
        participant_keys: Sequence[str],
        wish_play: str,
    ) -> bool:
        changed = False
        for participant_key in participant_keys:
            registration = self.rows.get((event_id, participant_key))
            if registration is not None and registration.last_operation_id != operation_id:
                registration.wish_play = wish_play
                registration.last_operation_id = operation_id
                registration.updated_at = datetime.now(registration.updated_at.tzinfo)
                changed = True
        return changed

    async def cancel(self, event_id: str, *, operation_id: str, participant_key: str) -> bool:
        registration = self.rows[(event_id, participant_key)]
        if registration.last_operation_id == operation_id:
            return False
        registration.attendance_status = AttendanceStatus.CANCELLED
        registration.pass_review = None
        registration.last_operation_id = operation_id
        registration.updated_at = datetime.now(registration.updated_at.tzinfo)
        return True

    async def cancel_linked(
        self,
        event_id: str,
        *,
        operation_id: str,
        participant_keys: Sequence[str],
    ) -> bool:
        changed = False
        for participant_key in participant_keys:
            registration = self.rows.get((event_id, participant_key))
            if registration is not None and registration.last_operation_id != operation_id:
                registration.attendance_status = AttendanceStatus.CANCELLED
                registration.pass_review = None
                registration.last_operation_id = operation_id
                registration.updated_at = datetime.now(registration.updated_at.tzinfo)
                changed = True
        return changed

    async def sift_waiting_to_end(self, event_id: str) -> None:
        active = [
            registration
            for (stored_event_id, _), registration in self.rows.items()
            if stored_event_id == event_id and registration.attendance_status is not AttendanceStatus.CANCELLED
        ]
        if not active:
            return
        created_times = [queue_key(registration)[0] for registration in active]
        shift = max(created_times) - min(created_times) + timedelta(microseconds=1)
        for registration in active:
            if registration.attendance_status is AttendanceStatus.WAITING:
                if registration.answer_id is not None:
                    registration.answer_queue_at = queue_key(registration)[0] + shift
                else:
                    registration.created_at += shift

    async def swap_queue_positions(
        self,
        event_id: str,
        *,
        operation_id: str,
        promoted_participant_key: str,
        promoted_created_at: datetime,
        demoted_participant_key: str,
        demoted_created_at: datetime,
    ) -> bool:
        promoted = self.rows.get((event_id, promoted_participant_key))
        demoted = self.rows.get((event_id, demoted_participant_key))
        if promoted is None or demoted is None:
            return False
        if promoted.last_operation_id == operation_id and demoted.last_operation_id == operation_id:
            return False
        now = datetime.now(UTC)
        if promoted.answer_id is not None:
            promoted.answer_queue_at = demoted_created_at
        else:
            promoted.created_at = demoted_created_at
        promoted.last_operation_id = operation_id
        promoted.updated_at = now
        if demoted.answer_id is not None:
            demoted.answer_queue_at = promoted_created_at
        else:
            demoted.created_at = promoted_created_at
        demoted.last_operation_id = operation_id
        demoted.updated_at = now
        return True

    async def remove(self, event_id: str, *, participant_key: str) -> bool:
        return self.rows.pop((event_id, participant_key), None) is not None

    async def remove_many(self, event_id: str, *, participant_keys: Sequence[str]) -> None:
        for participant_key in participant_keys:
            self.rows.pop((event_id, participant_key), None)

    async def delete_for_event(self, event_id: str) -> None:
        for key in [key for key in self.rows if key[0] == event_id]:
            del self.rows[key]


class MemoryCommandPublisher:
    def __init__(self) -> None:
        self.commands: list[OrderedRegistrationCommand] = []

    async def publish(self, command: OrderedRegistrationCommand) -> None:
        if all(existing.operation_id != command.operation_id for existing in self.commands):
            self.commands.append(deepcopy(command))


class StaticAdminProvider:
    def __init__(
        self,
        tg_ids: set[int] | None = None,
        vk_ids: set[int] | None = None,
        tg_gamemaster_ids: set[int] | None = None,
        vk_gamemaster_ids: set[int] | None = None,
        secrets: dict[str, str] | None = None,
    ) -> None:
        self.tg_ids = tg_ids or set()
        self.vk_ids = vk_ids or set()
        self.tg_gamemaster_ids = tg_gamemaster_ids or set()
        self.vk_gamemaster_ids = vk_gamemaster_ids or set()
        self.secrets = secrets or {}

    async def list_admins(self) -> Sequence[BotIdentity]:
        return [
            *(BotIdentity(platform=Platform.TELEGRAM, platform_user_id=user_id) for user_id in sorted(self.tg_ids)),
            *(BotIdentity(platform=Platform.VK, platform_user_id=user_id) for user_id in sorted(self.vk_ids)),
        ]

    async def list_gamemasters(self) -> Sequence[BotIdentity]:
        return [
            *(
                BotIdentity(platform=Platform.TELEGRAM, platform_user_id=user_id)
                for user_id in sorted(self.tg_gamemaster_ids)
            ),
            *(
                BotIdentity(platform=Platform.VK, platform_user_id=user_id)
                for user_id in sorted(self.vk_gamemaster_ids)
            ),
        ]

    async def is_admin(self, platform: Platform, user_id: int) -> bool:
        return user_id in (self.tg_ids if platform is Platform.TELEGRAM else self.vk_ids)

    async def is_gamemaster(self, platform: Platform, user_id: int) -> bool:
        ids = self.tg_gamemaster_ids if platform is Platform.TELEGRAM else self.vk_gamemaster_ids
        return user_id in ids

    async def get_secret(self, key: str) -> str:
        return self.secrets[key]


class MemoryDeferredTransport:
    def __init__(self) -> None:
        self.sent: list[tuple[Platform, int, str, str, tuple[Button, ...]]] = []

    async def send(
        self,
        *,
        platform: Platform,
        user_id: int,
        request_id: str,
        text: str,
        buttons: Sequence[Button] = (),
    ) -> None:
        self.sent.append((platform, user_id, request_id, text, tuple(buttons)))


class MemoryTelegramChatGateway:
    def __init__(self) -> None:
        self.members: dict[tuple[int, int], dict[str, object]] = {}
        self.primary_invite_links: dict[int, str] = {}
        self.sent: list[tuple[int, str, str, tuple[Button, ...], int]] = []
        self.edited: list[tuple[int, int, str, str, tuple[Button, ...]]] = []
        self.deleted: list[tuple[int, int, str]] = []
        self.answered: list[tuple[str, str, str]] = []
        self.promoted: list[tuple[int, int, str]] = []
        self.titles: list[tuple[int, int, str, str]] = []
        self.tags: list[tuple[int, int, str, str]] = []
        self.kicked: list[tuple[int, int, str]] = []
        self.export_count = 0

    async def send_message(
        self,
        *,
        chat_id: int,
        request_id: str,
        text: str,
        buttons: Sequence[Button] = (),
    ) -> int:
        message_id = len(self.sent) + 1
        self.sent.append((chat_id, request_id, text, tuple(buttons), message_id))
        return message_id

    async def edit_message(
        self,
        *,
        chat_id: int,
        message_id: int,
        request_id: str,
        text: str,
        buttons: Sequence[Button] = (),
    ) -> None:
        self.edited.append((chat_id, message_id, request_id, text, tuple(buttons)))

    async def delete_message(self, *, chat_id: int, message_id: int, request_id: str) -> None:
        self.deleted.append((chat_id, message_id, request_id))

    async def answer_callback(self, *, callback_query_id: str, request_id: str, text: str = "") -> None:
        self.answered.append((callback_query_id, request_id, text))

    async def get_chat_member(
        self,
        *,
        chat_id: int,
        user_id: int,
        request_id: str,
    ) -> dict[str, object] | None:
        del request_id
        member = self.members.get((chat_id, user_id))
        return None if member is None else deepcopy(member)

    async def ensure_primary_invite_link(self, *, chat_id: int, request_id: str) -> str:
        del request_id
        link = self.primary_invite_links.get(chat_id)
        if link is None:
            self.export_count += 1
            link = f"https://t.me/+chat{abs(chat_id)}"
            self.primary_invite_links[chat_id] = link
        return link

    async def promote_title_only_admin(self, *, chat_id: int, user_id: int, request_id: str) -> None:
        self.promoted.append((chat_id, user_id, request_id))
        self.members[(chat_id, user_id)] = {
            "status": "administrator",
            "can_manage_chat": True,
            "can_be_edited": True,
        }

    async def set_administrator_title(
        self,
        *,
        chat_id: int,
        user_id: int,
        title: str,
        request_id: str,
    ) -> None:
        self.titles.append((chat_id, user_id, title, request_id))
        self.members.setdefault((chat_id, user_id), {})["custom_title"] = title

    async def set_member_tag(self, *, chat_id: int, user_id: int, tag: str, request_id: str) -> None:
        self.tags.append((chat_id, user_id, tag, request_id))
        self.members.setdefault((chat_id, user_id), {})["tag"] = tag

    async def kick_member(self, *, chat_id: int, user_id: int, request_id: str) -> bool:
        member = self.members.get((chat_id, user_id))
        if member is None or member.get("status") in {"left", "creator"}:
            return False
        self.kicked.append((chat_id, user_id, request_id))
        self.members[(chat_id, user_id)] = {"status": "left"}
        return True


class MemoryVkUserIdResolver:
    def __init__(self, ids: dict[str, int] | None = None) -> None:
        self.ids = ids or {}

    async def resolve_user_id(self, profile: str) -> int | None:
        return self.ids.get(profile)
