"""Which response an approved export click may keep, without a real browser.

docs/plan/browser-automation.md, "Individually approved text-file download":
"ADR-0300 also admits one same-origin main-frame CSV response fetched by that
page during the individually approved act. The observer does not make a
request. Its Chromium buffer and decoded byte budget are both 2 MiB." Every
other response is ignored, and a response that fails, is empty or is too large
is a named refusal. The real-Chromium partition covers the wiring; these cases
drive the observer with the protocol events themselves.
"""

from __future__ import annotations

import asyncio
import base64
from typing import Any, cast

import pytest
from playwright.async_api import CDPSession
from playwright.async_api import Error as PlaywrightError

from agent_core.adapters.browser.csv_export import CsvExportObserver, observe_csv_export
from agent_core.domain.browser_download import MAX_BROWSER_DOWNLOAD_BYTES, BrowserDownload

ORIGIN = "https://secure.example.org"
PAGE = f"{ORIGIN}/activity"
EXPORT = f"{ORIGIN}/api/export"
CSV = "date,amount\n2024-11-06,54.97\n"


class Session:
    """The protocol session: listeners it was given and commands it was sent."""

    def __init__(self, body: dict[str, Any] | None = None, error: Exception | None = None) -> None:
        self.body = {"body": CSV, "base64Encoded": False} if body is None else body
        self.error = error
        self.listeners: dict[str, Any] = {}
        self.sent: list[tuple[str, dict[str, Any] | None]] = []

    def on(self, event: str, listener: Any) -> None:
        self.listeners[event] = listener

    async def send(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self.sent.append((method, params))
        if self.error is not None:
            raise self.error
        return self.body


def watching(
    session: Session | None = None, *, reserve: bool = True, armed: bool = True
) -> tuple[CsvExportObserver, list[asyncio.Task[BrowserDownload]], Session]:
    session = session or Session()
    tasks: list[asyncio.Task[BrowserDownload]] = []

    def keep(task: asyncio.Task[BrowserDownload]) -> bool:
        tasks.append(task)
        return reserve

    observer = observe_csv_export(cast(CDPSession, session), "main", ORIGIN, keep)
    observer.armed = armed
    return observer, tasks, session


def requested(observer: CsvExportObserver, key: str = "r1", **update: Any) -> None:
    event: dict[str, Any] = {
        "requestId": key,
        "frameId": "main",
        "type": "Fetch",
        "documentURL": PAGE,
        "request": {"url": EXPORT},
    }
    observer.request(event | update)


def responded(
    observer: CsvExportObserver, key: str = "r1", *, frame: str = "main", **update: Any
) -> None:
    response: dict[str, Any] = {"status": 200, "url": EXPORT, "mimeType": "text/csv"}
    observer.response({"requestId": key, "frameId": frame, "response": response | update})


def finished(observer: CsvExportObserver, key: str = "r1", size: int = len(CSV)) -> None:
    observer.data({"requestId": key, "dataLength": size})
    observer.complete({"requestId": key})


async def test_the_pages_own_csv_response_is_saved_without_a_second_request() -> None:
    observer, tasks, session = watching()

    requested(observer)
    responded(observer)
    finished(observer)
    [saved] = await asyncio.gather(*tasks)

    assert (saved.status, saved.filename, saved.media_type) == ("saved", "export.csv", "text/csv")
    assert saved.text() == CSV
    assert session.sent == [("Network.getResponseBody", {"requestId": "r1"})]


async def test_an_attachment_named_csv_is_kept_under_its_cleaned_name() -> None:
    observer, tasks, _session = watching(
        Session({"body": base64.b64encode(CSV.encode()).decode(), "base64Encoded": True})
    )

    requested(observer, type="XHR")
    responded(
        observer,
        mimeType="application/octet-stream",
        headers={"content-disposition": 'attachment; filename="Card Activity 2024.CSV"'},
    )
    finished(observer)
    [saved] = await asyncio.gather(*tasks)

    assert (saved.status, saved.filename) == ("saved", "Card_Activity_2024.CSV")
    assert saved.text() == CSV


async def test_the_observer_bounds_chromiums_buffers_and_keeps_no_request_bodies() -> None:
    observer, _tasks, session = watching()

    await observer.start()

    assert set(session.listeners) == {
        "Network.requestWillBeSent",
        "Network.responseReceived",
        "Network.dataReceived",
        "Network.loadingFinished",
        "Network.loadingFailed",
    }
    assert session.sent == [
        (
            "Network.enable",
            {
                "maxTotalBufferSize": MAX_BROWSER_DOWNLOAD_BYTES,
                "maxResourceBufferSize": MAX_BROWSER_DOWNLOAD_BYTES,
                "maxPostDataSize": 0,
            },
        )
    ]


IGNORED: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {
    "a_child_frames_request": ({"frameId": "child"}, {}),
    "a_document_navigation": ({"type": "Document"}, {}),
    "a_request_to_another_origin": ({"request": {"url": "https://cdn.example.net/export"}}, {}),
    "a_page_on_another_origin": ({"documentURL": "https://other.example.net/activity"}, {}),
    "a_page_with_no_origin": ({"documentURL": "about:blank"}, {}),
    "a_response_in_a_child_frame": ({}, {"frame": "child"}),
    "a_refused_response": ({}, {"status": 403}),
    "a_partial_response": ({}, {"status": 206}),
    "a_response_from_another_origin": ({}, {"url": "https://cdn.example.net/export"}),
    "json": ({}, {"mimeType": "application/json"}),
    "an_attached_pdf": (
        {},
        {
            "mimeType": "application/pdf",
            "headers": {"Content-Disposition": 'attachment; filename="statement.pdf"'},
        },
    ),
    "an_inline_file_named_csv": (
        {},
        {
            "mimeType": "text/html",
            "headers": {"Content-Disposition": 'inline; filename="export.csv"'},
        },
    ),
}


@pytest.mark.parametrize("case", sorted(IGNORED))
async def test_every_other_response_is_ignored(case: str) -> None:
    request, response = IGNORED[case]
    observer, tasks, session = watching()

    requested(observer, **request)
    responded(observer, **response)
    finished(observer)

    assert (observer.selected, tasks, session.sent) == (None, [], [])


async def test_nothing_is_watched_outside_the_approved_act() -> None:
    observer, tasks, _session = watching(armed=False)

    requested(observer)
    responded(observer)

    assert (observer.requests, observer.selected, tasks) == (set(), None, [])


async def test_a_redirected_or_finished_request_is_no_longer_a_candidate() -> None:
    observer, tasks, _session = watching()

    requested(observer, "redirected")
    requested(observer, "redirected", redirectResponse={"status": 302})
    responded(observer, "redirected")
    requested(observer, "finished")
    observer.complete({"requestId": "finished"})
    responded(observer, "finished")
    requested(observer, "failed")
    observer.failure({"requestId": "failed"})
    responded(observer, "failed")

    assert (observer.requests, observer.selected, tasks) == (set(), None, [])


async def test_only_the_first_32_requests_are_candidates_and_one_response_is_kept() -> None:
    observer, tasks, _session = watching()

    for index in range(33):
        requested(observer, f"r{index}")
    responded(observer, "r32")
    assert (len(observer.requests), observer.selected) == (32, None)

    responded(observer, "r7")
    responded(observer, "r8")
    finished(observer, "r8")
    assert not tasks[0].done()
    finished(observer, "r7")
    [saved] = await asyncio.gather(*tasks)

    assert (observer.selected, saved.status) == ("r7", "saved")


@pytest.mark.parametrize(
    ("ending", "reason"),
    [
        ("loading_failed", "failed"),
        ("empty", "failed"),
        ("over_the_limit", "too_large"),
        ("body_unreadable", "failed"),
        ("body_not_base64", "failed"),
        ("body_not_text", "unsupported_type"),
    ],
)
async def test_a_response_that_cannot_be_kept_is_a_named_refusal(ending: str, reason: str) -> None:
    session = Session()
    if ending == "body_unreadable":
        session = Session(error=PlaywrightError("No resource with given identifier found"))
    if ending == "body_not_base64":
        session = Session({"body": "not base64!", "base64Encoded": True})
    if ending == "body_not_text":
        session = Session({"body": base64.b64encode(b"\x00\x01").decode(), "base64Encoded": True})
    observer, tasks, _session = watching(session)

    requested(observer)
    responded(observer)
    if ending == "loading_failed":
        observer.data({"requestId": "r1", "dataLength": 10})
        observer.failure({"requestId": "r1"})
    elif ending == "empty":
        observer.complete({"requestId": "r1"})
    elif ending == "over_the_limit":
        # Decided as soon as the count passes the limit, before the load ends.
        observer.data({"requestId": "r1", "dataLength": MAX_BROWSER_DOWNLOAD_BYTES})
        observer.data({"requestId": "r1", "dataLength": 1})
    else:
        finished(observer)
    [refused] = await asyncio.gather(*tasks)

    assert (refused.status, refused.reason, refused.data_base64) == ("refused", reason, None)
    if ending in {"loading_failed", "empty", "over_the_limit"}:
        assert session.sent == []


async def test_a_file_the_act_cannot_take_is_not_read() -> None:
    observer, tasks, session = watching(reserve=False)

    requested(observer)
    responded(observer)
    finished(observer)
    await asyncio.gather(*tasks, return_exceptions=True)

    assert tasks[0].cancelled()
    assert session.sent == []
