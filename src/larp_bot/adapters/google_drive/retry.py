from __future__ import annotations

import asyncio
import logging
from asyncio import sleep
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from random import SystemRandom
from typing import Any

import requests

from .statistics import DriveResponse, GoogleDriveRestClient

LOGGER = logging.getLogger(__name__)
_RANDOM = SystemRandom()
_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
_MAX_ATTEMPTS = 3
_MAX_RETRY_DELAY_SECONDS = 5.0
_REQUEST_TIMEOUT_SECONDS = (3.05, 10.0)


def _retry_delay(error: requests.RequestException, attempt: int) -> float | None:
    delay: float = 2.0 ** (attempt - 1) + _RANDOM.uniform(0.0, 0.25)
    if not isinstance(error, requests.HTTPError):
        return delay
    response = error.response
    if response is None or response.status_code not in _RETRYABLE_STATUS_CODES:
        return None
    retry_after = response.headers.get("Retry-After")
    if retry_after is not None:
        try:
            requested_delay = float(retry_after)
        except ValueError:
            try:
                instant = parsedate_to_datetime(retry_after)
                requested_delay = (instant - datetime.now(UTC)).total_seconds()
            except (TypeError, ValueError, OverflowError):
                requested_delay = 0.0
        # A long throttle belongs to the durable queue retry, rather than
        # sleeping through the worker's invocation budget or retrying early.
        if requested_delay > _MAX_RETRY_DELAY_SECONDS:
            return None
        delay = max(delay, requested_delay)
    return delay


class RetryingGoogleDriveRestClient(GoogleDriveRestClient):
    """Recover safe AWS Drive operations without replaying uncertain creates."""

    async def _request(self, method: str, url: str, **kwargs: Any) -> DriveResponse:
        # POST can create another file/permission if the original request
        # succeeded but its response was lost. Keep its existing behavior.
        if method not in {"GET", "PATCH"}:
            return await super()._request(method, url, **kwargs)
        for attempt in range(1, _MAX_ATTEMPTS + 1):
            try:
                response = await asyncio.to_thread(
                    self.session.request,
                    method,
                    url,
                    timeout=_REQUEST_TIMEOUT_SECONDS,
                    **kwargs,
                )
                response.raise_for_status()
                return response
            except (requests.Timeout, requests.ConnectionError, requests.HTTPError) as exc:
                delay = _retry_delay(exc, attempt)
                if attempt == _MAX_ATTEMPTS or delay is None:
                    raise
                LOGGER.warning(
                    "google_drive_request_retry",
                    extra={
                        "method": method,
                        "attempt": attempt,
                        "error_type": type(exc).__name__,
                        "status_code": exc.response.status_code if exc.response is not None else None,
                    },
                )
            await sleep(delay)
        raise AssertionError("unreachable Google Drive retry loop")
