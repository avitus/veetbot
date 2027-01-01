"""One record the email retention sweep cannot handle must not stop the sweep.

docs/plan/email-experience.md, section 8: cached bodies and sent or discarded
drafts leave after thirty days, and an empty check leaves after seven. The
sweep reads its records in key order on every pass, so a record it cannot read
or erase would otherwise end every pass at the same place, and nothing behind
it would ever expire.
"""

import logging
from datetime import timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest

from agent_core.adapters.persistence.session_deletions import InMemorySessionDeletionRepository
from agent_core.application.email import read_value, save_value
from agent_core.bootstrap import Composition
from agent_core.domain.email import EmailDraft, EmailDraftStatus, EmailTask, EmailThread
from agent_core.domain.errors import ConflictError
from tests.gates.test_email_experience_m26 import email_client, seed_mail


async def _rewrite(app: Composition, kind: str, key: str, payload: dict[str, Any]) -> None:
    async with app.uow_factory() as uow:
        row = await uow.email.get(app.principal, kind, key)
        assert row is not None
        await uow.email.put(
            row.model_copy(update={"revision": row.revision + 1, "payload": payload}),
            expected_revision=row.revision,
        )


async def test_an_unreadable_record_does_not_stop_body_retention(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async with email_client() as (app, _):
        unreadable, unreadable_draft = await seed_mail(app)
        expired, expired_draft = await seed_mail(app)
        old = app.clock.now() - timedelta(days=31)
        # Records an earlier release wrote in a shape this one no longer reads.
        await _rewrite(
            app, "thread", str(unreadable.id), {"id": str(unreadable.id), "subject": "Board"}
        )
        await _rewrite(
            app, "draft", str(unreadable_draft.id), {"id": str(unreadable_draft.id), "body": "Hi"}
        )
        await _rewrite(
            app,
            "thread",
            str(expired.id),
            expired.model_copy(update={"last_accessed_at": old}).model_dump(mode="json"),
        )
        await _rewrite(
            app,
            "draft",
            str(expired_draft.id),
            expired_draft.model_copy(
                update={"status": EmailDraftStatus.SENT, "updated_at": old}
            ).model_dump(mode="json"),
        )
        caplog.set_level(logging.WARNING, logger="agent_core.application.email")

        assert await app.services.email.expire_cache(app.principal) == 2

        async with app.uow_factory() as uow:
            thread = await read_value(
                uow.email, app.principal, "thread", str(expired.id), EmailThread
            )
            draft = await read_value(
                uow.email, app.principal, "draft", str(expired_draft.id), EmailDraft
            )
        assert thread is not None and [message.body for message in thread.messages] == [""]
        assert draft is not None and draft.body == ""
        deferred = [
            record
            for record in caplog.records
            if record.getMessage() == "email_cache_retention_deferred"
        ]
        assert sorted(getattr(record, "record_kind", "") for record in deferred) == [
            "draft",
            "thread",
        ]
        assert {getattr(record, "error_class", "") for record in deferred} == {"ValidationError"}
        # A validation error quotes the value it refused; the log names only its class.
        assert "Board" not in caplog.text


def _empty_check(created: Any) -> EmailTask:
    return EmailTask(
        id=uuid4(),
        run_id=uuid4(),
        session_id=uuid4(),
        kind="refresh",
        account_ids=["work"],
        created_at=created,
        settled_cost=Decimal("0"),
        empty_check=True,
    )


async def test_an_empty_check_that_cannot_be_removed_does_not_hold_back_the_next(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async with email_client() as (app, _):
        created = app.clock.now() - timedelta(days=8)
        held, removable = _empty_check(created), _empty_check(created)
        async with app.uow_factory() as uow:
            for task in (held, removable):
                await save_value(uow.email, app.principal, "task", str(task.run_id), task, created)
        original = InMemorySessionDeletionRepository.delete

        async def busy(self: Any, session_id: UUID, *rest: Any) -> bool:
            if session_id == held.session_id:
                raise ConflictError("An active run must be stopped before deleting.")
            return await original(self, session_id, *rest)

        monkeypatch.setattr(InMemorySessionDeletionRepository, "delete", busy)
        caplog.set_level(logging.WARNING, logger="agent_core.application.email")

        assert await app.services.email.prune_empty_checks(app.principal) == 1

        async with app.uow_factory() as uow:
            kept = await uow.email.get(app.principal, "task", str(held.run_id))
            gone = await uow.email.get(app.principal, "task", str(removable.run_id))
        assert kept is not None and gone is None
        deferred = [
            record
            for record in caplog.records
            if record.getMessage() == "email_empty_check_removal_deferred"
        ]
        assert [getattr(record, "error_class", "") for record in deferred] == ["ConflictError"]
