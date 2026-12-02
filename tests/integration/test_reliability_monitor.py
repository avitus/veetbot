"""Operational alerts are atomic, scoped, deduplicated and recoverable."""

import asyncio
import json
from dataclasses import replace
from typing import Any

import pytest
from sqlalchemy import text

from agent_core.adapters.persistence.database import create_engine
from agent_core.bootstrap import build
from agent_core.domain.messages import FakeModelScript, ScriptedTurn
from agent_core.observability.reliability import ReliabilityThresholds
from tests.integration.m2_support import database_settings
from tests.integration.test_chat_latency_report import _complete

pytestmark = pytest.mark.integration


async def test_reliability_monitor_deduplicates_concurrent_checks_and_records_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify that reliability monitor deduplicates concurrent checks and records recovery."""
    settings = replace(
        database_settings(), notification_api_enabled=True, notification_dispatch_enabled=True
    )
    async with build(
        settings=settings,
        storage="postgres",
        script=FakeModelScript(turns=[ScriptedTurn(text="Done")]),
    ) as app:
        check = getattr(app, "reliability_check", None)
        assert check is not None, "Reliability checks need a durable, opt-in alarm path."
        await _complete(app, "Synthetic task")
        thresholds = ReliabilityThresholds(minimum_outcomes=1, internal_errors=1)
        engine = create_engine(settings.database_url)
        try:

            async def status(value: str) -> None:
                """Change the fixture run outcome to test one monitor transition."""
                async with engine.begin() as connection:
                    await connection.execute(
                        text("update runs set status=:status, failure=cast(:failure as jsonb)"),
                        {
                            "status": value,
                            "failure": json.dumps(
                                {"reason": "internal_error", "error_class": "RuntimeError"}
                            ),
                        },
                    )

            async def kinds() -> list[str]:
                """Read the notification kinds emitted by the monitor fixture."""
                async with engine.connect() as connection:
                    return list(
                        (
                            await connection.execute(
                                text(
                                    "select kind from notification_outbox "
                                    "where kind in ('ops_alert','ops_recovered')"
                                )
                            )
                        ).scalars()
                    )

            await status("FAILED")
            from agent_core.adapters.persistence.repositories import PostgresProcessEventRepository

            async def broken_append(*_args: Any, **_kwargs: Any) -> None:
                """Fail event persistence to verify that its notification is rolled back
                atomically.
                """
                raise RuntimeError("Synthetic transaction failure")

            with monkeypatch.context() as patch:
                patch.setattr(PostgresProcessEventRepository, "append", broken_append)
                with pytest.raises(RuntimeError, match="Synthetic transaction failure"):
                    await check(1, thresholds)
            assert await kinds() == [], "A failed transition must roll back its notification."
            await asyncio.gather(check(1, thresholds), check(1, thresholds))
            assert (await kinds()).count("ops_alert") == 2
            await status("CANCELLED")
            await check(1, thresholds)
            assert (await kinds()).count("ops_recovered") == 0
            await status("COMPLETED")
            await asyncio.gather(check(1, thresholds), check(1, thresholds))
            assert (await kinds()).count("ops_recovered") == 2
            await status("FAILED")
            await check(1, thresholds)
            assert (await kinds()).count("ops_alert") == 4
            async with app.uow_factory() as uow:
                events = await uow.process_events.list("ops.reliability.transition")
            assert len(events) == 6
            assert all("Synthetic" not in event.model_dump_json() for event in events)
        finally:
            await engine.dispose()


async def test_incident_delivery_failure_preserves_database_alarm_and_retries_atomically(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_core.adapters.persistence.notifications import PostgresNotificationOutbox
    from agent_core.domain.notifications import NewNotification
    from agent_core.observability.journal import JournalFailure

    settings = replace(
        database_settings(), notification_api_enabled=True, notification_dispatch_enabled=True
    )
    async with build(
        settings=settings,
        storage="postgres",
        script=FakeModelScript(turns=[ScriptedTurn(text="Ok")]),
    ) as app:
        await _complete(app, "Synthetic task")
        check = getattr(app, "reliability_check", None)
        assert check is not None
        engine = create_engine(settings.database_url)
        try:
            async with engine.begin() as connection:
                run_id = (
                    await connection.execute(text("update runs set status='FAILED' returning id"))
                ).scalar_one()
            failure = JournalFailure(
                run_id,
                "20261202-120000-abcdef1",
                "a" * 64,
                "service_error",
                "RuntimeError",
                None,
                None,
                (),
            )
            thresholds = ReliabilityThresholds(minimum_outcomes=1)
            enqueue = PostgresNotificationOutbox.enqueue

            async def interrupt(
                outbox: PostgresNotificationOutbox, notification: NewNotification
            ) -> Any:
                if notification.payload.signal == "recurring_error":
                    raise RuntimeError("Synthetic incident delivery failure")
                return await enqueue(outbox, notification)

            with monkeypatch.context() as patch:
                patch.setattr(PostgresNotificationOutbox, "enqueue", interrupt)
                with pytest.raises(RuntimeError, match="Synthetic incident"):
                    await check(1, thresholds, journal=[failure, failure])

            async with app.uow_factory() as uow:
                assert len(await uow.process_events.list("ops.reliability.transition")) == 1
                assert await uow.process_events.list("ops.incident.investigated") == []
            await check(1, thresholds, journal=[failure, failure])
            await check(1, thresholds, journal=[failure, failure])
            async with app.uow_factory() as uow:
                assert len(await uow.process_events.list("ops.incident.investigated")) == 1
            async with engine.connect() as connection:
                assert (
                    await connection.execute(
                        text("select count(*) from notification_outbox where kind='ops_alert'")
                    )
                ).scalar_one() == 2
        finally:
            await engine.dispose()
