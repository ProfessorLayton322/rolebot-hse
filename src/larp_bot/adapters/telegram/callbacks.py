"""Keep callbacks within Telegram's 64-byte limit."""

from base64 import urlsafe_b64decode, urlsafe_b64encode
from binascii import Error
from uuid import UUID

from larp_bot.application.navigation import PASS_REVIEW_PREFIX


def encode_callback(value: str) -> str:
    if value.startswith("ag:schedule-"):
        return "ag:sc-" + value.removeprefix("ag:schedule-")
    if value.startswith(PASS_REVIEW_PREFIX):
        action, event_id, request_id = value.removeprefix(PASS_REVIEW_PREFIX).split(":", 2)
        request = UUID(request_id)
        try:
            event = UUID(event_id)
        except ValueError:
            token = urlsafe_b64encode(request.bytes).decode("ascii").rstrip("=")
            return f"pr:{action}:{token}:{event_id}"
        token = urlsafe_b64encode(event.bytes + request.bytes).decode("ascii").rstrip("=")
        return f"pr:{action}:{token}"
    return value


def decode_callback(value: str) -> str:
    if value.startswith("ag:sc-"):
        return "ag:schedule-" + value.removeprefix("ag:sc-")
    if value.startswith(("pr:a:", "pr:r:", "pr:v:")):
        _, action, token, *event_parts = value.split(":", 3)
        try:
            raw = urlsafe_b64decode(token + "=" * (-len(token) % 4))
            if len(raw) == 32 and not event_parts:
                return f"{PASS_REVIEW_PREFIX}{action}:{UUID(bytes=raw[:16])}:{UUID(bytes=raw[16:])}"
            if len(raw) == 16 and event_parts:
                return f"{PASS_REVIEW_PREFIX}{action}:{event_parts[0]}:{UUID(bytes=raw)}"
        except (ValueError, Error):
            pass
    # Previously sent keyboards and canonical application callbacks remain valid.
    return value
