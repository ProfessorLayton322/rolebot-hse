from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest
import requests

from larp_bot.adapters.google_drive import retry
from larp_bot.adapters.google_drive.retry import RetryingGoogleDriveRestClient
from larp_bot.adapters.google_drive.statistics import DRIVE_API, XLSX_MIME_TYPE, GoogleDriveRestClient
from larp_bot.adapters.google_drive.tables import GoogleDriveMirroredUploader, GoogleDriveTableStorage
from larp_bot.adapters.yandex_disk.repository import DiskUpload
from tests.unit.test_google_drive_tables import MemoryTableDrive, RecordingUploader


def drive_response(payload: object = None, status: int = 200, *, retry_after: str | None = None) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response.url = f"{DRIVE_API}/files"
    response._content = json.dumps(payload).encode()
    if retry_after is not None:
        response.headers["Retry-After"] = retry_after
    return response


class ScriptedDriveSession:
    def __init__(self, outcomes: list[requests.Response | requests.RequestException]) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    def request(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        self.calls.append((method, url, kwargs))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, requests.RequestException):
            raise outcome
        return outcome


@pytest.fixture
def retry_sleep(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    sleeper = AsyncMock()
    monkeypatch.setattr(retry, "sleep", sleeper)
    return sleeper


@pytest.mark.parametrize("error_type", [requests.ReadTimeout, requests.ConnectTimeout, requests.ConnectionError])
async def test_drive_lookup_recovers_from_transient_network_failure(
    error_type: type[requests.RequestException], retry_sleep: AsyncMock
) -> None:
    session = ScriptedDriveSession([error_type("temporary outage"), drive_response({"files": []})])

    assert await RetryingGoogleDriveRestClient("unused", session).find_named_files("folder", "table.xlsx") == []

    assert len(session.calls) == 2
    assert session.calls[0] == session.calls[1]
    assert session.calls[0][2]["timeout"] == (3.05, 10.0)
    retry_sleep.assert_awaited_once()
    assert 1.0 <= retry_sleep.await_args.args[0] <= 1.25


@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
async def test_drive_lookup_recovers_from_transient_http_failure(status: int, retry_sleep: AsyncMock) -> None:
    session = ScriptedDriveSession([drive_response(status=status), drive_response({"files": []})])

    assert await RetryingGoogleDriveRestClient("unused", session).find_named_files("folder", "table.xlsx") == []

    assert len(session.calls) == 2
    retry_sleep.assert_awaited_once()


@pytest.mark.parametrize("status", [400, 401, 403, 404])
async def test_drive_permanent_http_errors_fail_without_retry(status: int, retry_sleep: AsyncMock) -> None:
    session = ScriptedDriveSession([drive_response(status=status)])

    with pytest.raises(requests.HTTPError):
        await RetryingGoogleDriveRestClient("unused", session).find_named_files("folder", "table.xlsx")

    assert len(session.calls) == 1
    retry_sleep.assert_not_awaited()


@pytest.mark.parametrize("failure", [requests.ReadTimeout("unavailable"), drive_response(status=503)])
async def test_drive_retry_exhaustion_stays_a_failure(
    failure: requests.Response | requests.RequestException, retry_sleep: AsyncMock
) -> None:
    session = ScriptedDriveSession([failure, failure, failure])

    with pytest.raises(requests.RequestException):
        await RetryingGoogleDriveRestClient("unused", session).find_named_files("folder", "table.xlsx")

    assert len(session.calls) == 3
    assert retry_sleep.await_count == 2
    assert 2.0 <= retry_sleep.await_args.args[0] <= 2.25


async def test_drive_retries_identical_bytes_on_the_same_file_after_a_lost_write_response(
    retry_sleep: AsyncMock,
) -> None:
    session = ScriptedDriveSession([requests.ReadTimeout("response lost after write"), drive_response()])
    payload = "Игроки: содержимое таблицы".encode()

    await RetryingGoogleDriveRestClient("unused", session).replace("permanent/id", payload)

    assert len(session.calls) == 2
    assert session.calls[0] == session.calls[1]
    assert session.calls[0][0:2] == (
        "PATCH",
        "https://www.googleapis.com/upload/drive/v3/files/permanent%2Fid",
    )
    assert session.calls[0][2]["data"] == payload
    retry_sleep.assert_awaited_once()


@pytest.mark.parametrize("path", ["files", "files/permanent-id/permissions"])
async def test_drive_uncertain_creates_are_never_blindly_retried(path: str, retry_sleep: AsyncMock) -> None:
    session = ScriptedDriveSession([requests.ReadTimeout("create may have succeeded")])

    with pytest.raises(requests.ReadTimeout):
        await RetryingGoogleDriveRestClient("unused", session)._request("POST", f"{DRIVE_API}/{path}", json={})

    assert len(session.calls) == 1
    assert session.calls[0][2]["timeout"] == 30
    retry_sleep.assert_not_awaited()


async def test_drive_honors_a_short_retry_after(retry_sleep: AsyncMock) -> None:
    session = ScriptedDriveSession([drive_response(status=429, retry_after="4"), drive_response({"files": []})])

    assert await RetryingGoogleDriveRestClient("unused", session).find_named_files("folder", "table.xlsx") == []

    retry_sleep.assert_awaited_once_with(4.0)


@pytest.mark.parametrize("retry_after", ["120", format_datetime(datetime.now(UTC) + timedelta(minutes=5))])
async def test_drive_long_throttles_return_to_durable_queue_retry(retry_after: str, retry_sleep: AsyncMock) -> None:
    session = ScriptedDriveSession([drive_response(status=429, retry_after=retry_after)])

    with pytest.raises(requests.HTTPError):
        await RetryingGoogleDriveRestClient("unused", session).find_named_files("folder", "table.xlsx")

    assert len(session.calls) == 1
    retry_sleep.assert_not_awaited()


async def test_drive_retry_backoff_can_be_cancelled(monkeypatch: pytest.MonkeyPatch) -> None:
    backing_off = asyncio.Event()

    async def backoff(delay: float) -> None:
        backing_off.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(retry, "sleep", backoff)
    session = ScriptedDriveSession([requests.ReadTimeout("temporary outage")])
    task = asyncio.create_task(
        RetryingGoogleDriveRestClient("unused", session).find_named_files("folder", "table.xlsx")
    )
    await asyncio.wait_for(backing_off.wait(), timeout=1)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert len(session.calls) == 1


async def test_legacy_drive_client_keeps_its_existing_retry_behavior(retry_sleep: AsyncMock) -> None:
    session = ScriptedDriveSession([requests.ReadTimeout("temporary outage")])

    with pytest.raises(requests.ReadTimeout):
        await GoogleDriveRestClient("unused", session).find_named_files("folder", "table.xlsx")

    assert len(session.calls) == 1
    assert session.calls[0][2]["timeout"] == 30
    retry_sleep.assert_not_awaited()


@pytest.mark.parametrize("table_name", ["master.xlsx", "public.xlsx", "passes.xlsx"])
async def test_mirrored_table_timeout_recovers_before_yandex_staging_and_preserves_its_link(
    table_name: str, retry_sleep: AsyncMock
) -> None:
    event_id = "1d8b2736-9fef-45e3-b335-74949620186c"
    name = f"events — {event_id} — {table_name}"
    url = "https://drive.google.com/file/d/permanent-id/view"
    session = ScriptedDriveSession(
        [
            requests.ReadTimeout("Google lookup stalled"),
            drive_response(
                {"files": [{"id": "permanent-id", "name": name, "mimeType": XLSX_MIME_TYPE, "webViewLink": url}]}
            ),
            drive_response(),
        ]
    )
    owner = MemoryTableDrive()
    storage = GoogleDriveTableStorage(RetryingGoogleDriveRestClient("unused", session), owner)
    yandex = RecordingUploader()
    uploader = GoogleDriveMirroredUploader(yandex, storage, "folder")
    upload = DiskUpload("table", f"disk:/larp-bot/events/{event_id}/{table_name}", b"xlsx", XLSX_MIME_TYPE, True, True)

    result = await uploader.submit([upload])

    assert result == {"google:table": url, "table": url}
    assert len(yandex.files) == 1
    assert yandex.files[0].google_url == url
    assert yandex.files[0].content == b"xlsx"
    assert owner.contents == {}
    assert [call[0] for call in session.calls] == ["GET", "GET", "PATCH"]
    assert owner.published == ["permanent-id"]
    assert session.outcomes == []
    retry_sleep.assert_awaited_once()


async def test_drive_retry_logs_exclude_credentials_and_request_data(retry_sleep: AsyncMock, caplog: Any) -> None:
    session = ScriptedDriveSession([requests.ReadTimeout("secret-url-and-token"), drive_response({"files": []})])

    await RetryingGoogleDriveRestClient("unused", session).find_named_files("private-folder", "private-table.xlsx")

    assert "google_drive_request_retry" in caplog.text
    assert "secret-url-and-token" not in caplog.text
    assert "private-folder" not in caplog.text
    assert "private-table" not in caplog.text
