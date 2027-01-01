"""The worker bounds and validates a hosted browser progress stream.

docs/plan/browser-automation.md, "Live browser phase progress (ADR-0306)":
each newline-delimited record is "either ``progress`` with the validated record
or one final ``result`` with the original status and JSON body", and "stream
parsing bounds bytes and record count and requires the terminal result; missing
or malformed results follow existing provider failure and uncertain-effect
rules". Progress "cannot supply task results": a stream that breaks the shape
is one non-retryable ``tool.browser.output_invalid``, never a partial result.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from agent_core.adapters.browser.progress import read_progress_response
from agent_core.domain.browser import BrowserProviderError
from agent_core.domain.browser_diagnostics import (
    MAX_PROGRESS_UPDATES,
    BrowserProgress,
    collect_browser_diagnostics,
)


def record(**fields: Any) -> bytes:
    return json.dumps(fields, separators=(",", ":")).encode() + b"\n"


PROGRESS = record(
    type="progress",
    progress={"version": 1, "phase": "navigation", "placement": "runtime", "elapsed_ms": 10},
)
RESULT = record(type="result", status=200, body={"ok": True})


async def read(payload: bytes, *, maximum_body_bytes: int = 1024) -> tuple[int, bytes]:
    return await read_progress_response(
        httpx.Response(200, content=payload), maximum_body_bytes=maximum_body_bytes
    )


async def test_the_result_keeps_its_status_and_body_after_the_most_progress_allowed() -> None:
    updates: list[BrowserProgress] = []
    with collect_browser_diagnostics(clock=lambda: 0.0, on_progress=updates.append):
        status, body = await read(PROGRESS * MAX_PROGRESS_UPDATES + RESULT)

    assert (status, json.loads(body)) == (200, {"ok": True})
    assert len(updates) == MAX_PROGRESS_UPDATES
    assert {update.phase for update in updates} == {"navigation"}


@pytest.mark.parametrize("status", [200, 409, 599])
async def test_a_refusal_result_passes_through_with_its_status(status: int) -> None:
    refusal = {"error": {"code": "tool.browser.page_changed"}}

    assert await read(record(type="result", status=status, body=refusal)) == (
        status,
        json.dumps(refusal, separators=(",", ":")).encode(),
    )


@pytest.mark.parametrize(
    "progress",
    [
        record(type="progress", progress={"version": 1, "phase": "made-up"}),
        record(type="progress", progress="navigation"),
        record(type="progress", progress=PROGRESS.decode(), result={"ok": False}),
        record(type="progress"),
    ],
    ids=["unknown_phase", "not_an_object", "extra_key", "no_payload"],
)
async def test_an_invalid_progress_record_is_dropped_and_never_reaches_the_owner(
    progress: bytes,
) -> None:
    updates: list[BrowserProgress] = []
    with collect_browser_diagnostics(clock=lambda: 0.0, on_progress=updates.append):
        status, body = await read(progress + RESULT)

    assert (status, json.loads(body), updates) == (200, {"ok": True}, [])


BROKEN_STREAMS = {
    "no_result": PROGRESS,
    "empty": b"",
    "result_without_newline": RESULT.rstrip(b"\n"),
    "two_results": RESULT + RESULT,
    "progress_after_the_result": RESULT + PROGRESS,
    "too_many_progress_records": PROGRESS * (MAX_PROGRESS_UPDATES + 1) + RESULT,
    "progress_record_too_long": record(type="progress", progress={"padding": "x" * 512}) + RESULT,
    "not_json": b"{not json}\n" + RESULT,
    "record_is_a_list": b"[]\n" + RESULT,
    "record_is_a_number": b"5\n" + RESULT,
    "unknown_record_type": record(type="status", status=200) + RESULT,
    "status_is_text": record(type="result", status="200", body={}),
    "status_is_a_boolean": record(type="result", status=True, body={}),
    "status_below_range": record(type="result", status=199, body={}),
    "status_above_range": record(type="result", status=600, body={}),
    "body_is_a_list": record(type="result", status=200, body=[]),
    "body_is_missing": record(type="result", status=200),
    "extra_result_key": record(type="result", status=200, body={}, progress={}),
    "body_over_the_limit": record(type="result", status=200, body={"text": "x" * 2048}),
    "stream_over_the_limit": b"x" * (1024 + MAX_PROGRESS_UPDATES * 512 + 257),
}


@pytest.mark.parametrize("case", sorted(BROKEN_STREAMS))
async def test_a_stream_outside_the_contract_is_one_invalid_output(case: str) -> None:
    with pytest.raises(BrowserProviderError) as refused:
        await read(BROKEN_STREAMS[case])

    assert refused.value.reason_code == "tool.browser.output_invalid"
    assert not refused.value.retryable
