"""The owner judges and handles a refreshed conversation over HTTP, on PostgreSQL.

Guards docs/plan/email-experience.md "Thread, feedback, and reply" (Important
and Less important, with Undo), the collection rules ("Handled contains Inbox
threads whose dismissed revision equals their source revision"; dismissal is
not Archive and teaches nothing) and the `/v1/email/feedback`,
`/v1/email/learning` and `/dismiss` rows of its route table. The in-memory
gates cover each route over seeded records. This journey starts from a real
refresh: the mail arrives through the refresh route, the durable worker and
the assessment on PostgreSQL, and every later step is a public route acting
on what that refresh stored, with a restart before the end.

- Less important lowers the conversation and Undo restores its grounded
  rating; a retried request returns the same feedback and changes nothing
  twice;
- Important, with the owner's explanation, moves it into the priority
  selection;
- handling names the revision the owner saw: a stale one is a conflict that
  handles nothing; a handled conversation leaves the priority selection,
  stays in the Inbox, and returns with its importance when reopened; the
  command's own answer carries the owner's judgment, as every list does;
- a learning pause, the judgment and the handled state survive a restart;
- a caller without `email.write` cannot judge, handle or pause, and another
  principal finds no such conversation.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from agent_core.domain.agents import Principal
from tests.integration.journey_support import api_client
from tests.integration.test_email_known_sender_postgres import _build, _refresh

pytestmark = pytest.mark.integration

EXPLANATION = "Board decisions always matter to me."


async def _view(client: httpx.AsyncClient, view: str) -> dict[str, Any]:
    listed = await client.get("/v1/email/threads", params={"view": view})
    assert listed.status_code == 200, listed.text
    assert listed.headers["cache-control"] == "private, no-store"
    body: dict[str, Any] = listed.json()
    return body


async def _ids(client: httpx.AsyncClient, view: str) -> list[str]:
    return [item["id"] for item in (await _view(client, view))["items"]]


async def _judge(
    client: httpx.AsyncClient, thread_id: str, judgment: str, key: str, explanation: str | None
) -> httpx.Response:
    return await client.post(
        "/v1/email/feedback",
        json={
            "thread_id": thread_id,
            "target": "thread",
            "judgment": judgment,
            "explanation": explanation,
        },
        headers={"Idempotency-Key": key},
    )


async def _handle(
    client: httpx.AsyncClient, thread_id: str, revision: int, *, handled: bool = True
) -> httpx.Response:
    return await client.post(
        f"/v1/email/threads/{thread_id}/dismiss",
        json={"expected_revision": revision, "dismissed": handled},
    )


async def _learning(client: httpx.AsyncClient) -> dict[str, Any]:
    state = await client.get("/v1/email/learning")
    assert state.status_code == 200, state.text
    body: dict[str, Any] = state.json()
    return body


async def test_a_refreshed_conversation_is_judged_handled_and_reopened_across_a_restart() -> None:
    async with await _build("pass") as app, api_client(app) as client:
        await _refresh(app, client)
        [thread] = (await _view(client, "inbox"))["items"]
        thread_id, revision, grounded = thread["id"], thread["revision"], thread["priority"]
        # The assessment alone leaves it in Other mail, below the priority selection.
        assert 0 < grounded < 1
        assert await _ids(client, "priority") == []
        assert await _ids(client, "other") == [thread_id]

        # Less important, then Undo: the grounded rating and its reason come back.
        lowered = await _judge(client, thread_id, "less_important", "judgment-1", None)
        assert lowered.status_code == 200, lowered.text
        feedback_id = lowered.json()["feedback_id"]
        assert lowered.json()["thread"]["priority"] == 0
        after_first = await _learning(client)
        retried = await _judge(client, thread_id, "less_important", "judgment-1", None)
        assert retried.status_code == 200, retried.text
        assert retried.json()["feedback_id"] == feedback_id
        assert await _learning(client) == after_first
        undone = await client.delete(f"/v1/email/feedback/{feedback_id}")
        assert undone.status_code == 200, undone.text
        assert (undone.json()["priority"], undone.json()["reason"]) == (
            grounded,
            thread["reason"],
        )

        # Important, in the owner's words: it joins the priority selection.
        raised = await _judge(client, thread_id, "important", "judgment-2", EXPLANATION)
        assert raised.status_code == 200, raised.text
        assert raised.json()["thread"]["priority"] == 1
        assert raised.json()["thread"]["reason"] == EXPLANATION
        assert await _ids(client, "priority") == [thread_id]
        assert await _ids(client, "other") == []
        unknown_judgment = await _judge(client, thread_id, "urgent", "judgment-3", None)
        assert unknown_judgment.status_code == 400, unknown_judgment.text

        # Handling is bound to the revision the owner saw.
        stale = await _handle(client, thread_id, revision + 5)
        assert stale.status_code == 409, stale.text
        assert (await _view(client, "handled"))["collection_counts"]["handled"] == 0
        handled = await _handle(client, thread_id, revision)
        assert handled.status_code == 200, handled.text
        assert handled.json()["dismissed_revision"] == revision
        again = await _handle(client, thread_id, revision)
        assert again.status_code == 200, again.text
        # Handling changes no importance feedback, and its answer says so: the
        # conversation it returns is the one every list shows.
        for answer in (handled, again):
            assert (answer.json()["priority"], answer.json()["reason"]) == (1, EXPLANATION)
        counts = (await _view(client, "handled"))["collection_counts"]
        assert (counts["handled"], counts["inbox"], counts["priority"]) == (1, 1, 0)
        assert await _ids(client, "handled") == [thread_id]
        assert await _ids(client, "priority") == []
        # Handled is not Archive: the conversation is still in the Inbox.
        [kept] = (await _view(client, "inbox"))["items"]
        assert kept["id"] == thread_id and kept["in_inbox"] is True

        paused = await client.put("/v1/email/learning", json={"paused": True})
        assert paused.status_code == 200, paused.text
        assert paused.json()["paused"] is True
        bad_scope = await client.post("/v1/email/learning/reset", json={"scope": "everything"})
        assert bad_scope.status_code == 400, bad_scope.text
        assert (await _learning(client))["paused"] is True

        # Scope and ownership hold on every triage command.
        reader = Principal(
            tenant_id=app.principal.tenant_id,
            principal_id=app.principal.principal_id,
            roles={"user"},
            scopes={"email.read"},
        )
        async with api_client(app, principal=reader) as read_only:
            for denied in (
                await _judge(read_only, thread_id, "less_important", "denied", None),
                await read_only.delete(f"/v1/email/feedback/{raised.json()['feedback_id']}"),
                await _handle(read_only, thread_id, revision, handled=False),
                await read_only.put("/v1/email/learning", json={"paused": False}),
                await read_only.post("/v1/email/learning/reset", json={"scope": "all"}),
            ):
                assert denied.status_code == 403, denied.text
        stranger = Principal(
            tenant_id="other-tenant",
            principal_id="other-user",
            roles={"user"},
            scopes=set(app.principal.scopes),
        )
        async with api_client(app, principal=stranger) as foreign:
            assert await _ids(foreign, "inbox") == []
            for hidden in (
                await foreign.get(f"/v1/email/threads/{thread_id}"),
                await _judge(foreign, thread_id, "less_important", "foreign", None),
                await _handle(foreign, thread_id, revision, handled=False),
            ):
                assert hidden.status_code == 404, hidden.text
            assert (await _learning(foreign))["paused"] is False
        assert await _ids(client, "handled") == [thread_id]
        before_restart = await _learning(client)

    async with await _build("pass") as restarted, api_client(restarted) as client:
        assert await _learning(client) == before_restart
        assert await _ids(client, "handled") == [thread_id]
        assert await _ids(client, "priority") == []
        # Reopened, it returns with the importance the owner gave it.
        reopened = await _handle(client, thread_id, revision, handled=False)
        assert reopened.status_code == 200, reopened.text
        assert reopened.json()["dismissed_revision"] is None
        assert (reopened.json()["priority"], reopened.json()["reason"]) == (1, EXPLANATION)
        assert await _ids(client, "handled") == []
        [important] = (await _view(client, "priority"))["items"]
        assert (important["id"], important["priority"], important["reason"]) == (
            thread_id,
            1,
            EXPLANATION,
        )
        resumed = await client.put("/v1/email/learning", json={"paused": False})
        assert resumed.status_code == 200, resumed.text
        assert resumed.json()["paused"] is False
