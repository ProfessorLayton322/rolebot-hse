from __future__ import annotations

from larp_bot.domain.models import Button

MAIN_MENU = "Главное меню"
MAIN_MENU_LABEL = "В главное меню"
ADMIN_MENU = "Администрирование"
CONFIRM_PARTICIPATION = "✅ Подтвердить участие"
CANCEL_FROM_NOTIFICATION_PREFIX = "cancel:game:"
PASS_REVIEW_PREFIX = "ag:pass-review:"
LATE_PASS_REVIEWS_PREFIX = "ag:late-passes:"


def late_pass_reviews_button(event_id: str, *, label: str = "Опоздавшие без пропуска") -> Button:
    return Button(label=label, value=f"{LATE_PASS_REVIEWS_PREFIX}{event_id}")


def pass_review_decision_buttons(
    event_id: str, request_id: str, *, reject_label: str = "Исключить из игры"
) -> list[Button]:
    return [
        Button(label=label, value=f"{PASS_REVIEW_PREFIX}{action}:{event_id}:{request_id}")
        for label, action in (("Допустить до игры", "a"), (reject_label, "r"))
    ]


def main_menu_button() -> Button:
    return Button(label=MAIN_MENU_LABEL, value=MAIN_MENU)


def admin_menu_button() -> Button:
    return Button(label=ADMIN_MENU, value=ADMIN_MENU)


def confirmation_button(event_id: str) -> Button:
    return Button(label=CONFIRM_PARTICIPATION, value=f"select:confirm:{event_id}")


def cancellation_button(event_id: str) -> Button:
    return Button(label="Отменить участие", value=f"{CANCEL_FROM_NOTIFICATION_PREFIX}{event_id}")
