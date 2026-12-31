"""PostgreSQL contracts for Milestone 24 device-channel persistence."""

from __future__ import annotations

from importlib import import_module
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select, text
from sqlalchemy.engine import Connection

from agent_core.adapters.determinism import FixedClock
from agent_core.adapters.device_channel import PushWakeDeviceChannel
from agent_core.adapters.persistence.sqlalchemy_models import DeviceIngestReceiptRow
from agent_core.adapters.persistence.unit_of_work import PostgresUnitOfWork
from agent_core.bootstrap import build
from agent_core.domain.devices import (
    Device,
    DeviceCapability,
    DeviceInvocationStatus,
    DeviceTriageMapping,
)
from agent_core.domain.errors import DeviceChannelUnavailable, NotFoundError
from tests.contract import test_device_ingest_store_contract as ingest_contract
from tests.contract import test_device_invocation_store_contract as invocation_contract
from tests.contract.support import (
    NOW,
    RUN_ID,
    SESSION_ID,
    TENANT,
    agent,
    principal,
    run,
    session,
)
from tests.contract.test_device_registry_contract import (
    assert_declared_capabilities_survive_the_round_trip,
    device,
)
from tests.integration.m2_support import database_settings

_DEVICE_IDS = (
    invocation_contract.DEVICE_ID,
    invocation_contract.OTHER_DEVICE_ID,
    ingest_contract.DEVICE_ID,
    ingest_contract.OTHER_DEVICE_ID,
)


class _RollbackContractError(Exception):
    pass


class _RefusingNotifier:
    async def for_device_invocation(self, uow, *, invocation, device) -> bool:  # type: ignore[no-untyped-def]
        del uow, invocation, device
        return False


async def _seed(uow: Any) -> None:
    """Create the tenant-a agent, sessions, run, and devices the contracts name."""

    await uow.session.execute(text("SELECT set_config('agent_core.tenant_id', 'tenant-a', true)"))
    await uow.agents.put(agent())
    await uow.sessions.create(session())
    await uow.sessions.create(
        session().model_copy(update={"id": ingest_contract.ROTATED_SESSION_ID})
    )
    await uow.runs.create(run())
    for index, device_id in enumerate(_DEVICE_IDS):
        await uow.devices.upsert(
            device(
                device_id=device_id,
                client_device_id=f"m24-contract-device-{index}",
                token=None,
            ),
            principal(),
        )


async def test_postgres_device_invocation_store_satisfies_shared_contracts() -> None:
    async with build(settings=database_settings(), storage="postgres") as composition:
        for contract in (
            invocation_contract.assert_invocation_creation_is_idempotent_and_device_scoped,
            invocation_contract.assert_first_result_wins_and_expired_rows_refuse_results,
            invocation_contract.assert_expiry_sweeps_only_overdue_pending_rows,
        ):
            with pytest.raises(_RollbackContractError):
                async with composition.uow_factory() as uow:
                    assert isinstance(uow, PostgresUnitOfWork)
                    await _seed(uow)
                    await contract(uow.device_invocations)
                    raise _RollbackContractError


async def test_postgres_refused_wake_rolls_back_the_pending_invocation() -> None:
    """A failed outbox enqueue cannot leave a phone polling an unwakeable row."""

    device_id = invocation_contract.DEVICE_ID
    invocation_id = invocation_contract.INVOCATION_ID
    tool_name = DeviceCapability.SMS_SEND.value
    async with build(
        settings=database_settings(),
        storage="postgres",
        principal=principal(),
    ) as composition:
        try:
            async with composition.uow_factory() as uow:
                await _seed(uow)
                await uow.devices.upsert(
                    device(
                        device_id=device_id,
                        client_device_id="m24-contract-device-0",
                        token=None,
                        capabilities=frozenset({tool_name}),
                    ),
                    principal(),
                )
            channel = PushWakeDeviceChannel(
                uow_factory=composition.uow_factory,
                notification_producer=_RefusingNotifier(),
                clock=FixedClock(NOW),
                invocation_timeout_seconds=300,
                poll_seconds=0,
            )

            with pytest.raises(DeviceChannelUnavailable) as refused:
                await channel.invoke(
                    device_id=device_id,
                    run_id=RUN_ID,
                    invocation_id=invocation_id,
                    tool_name=tool_name,
                    arguments={"recipient": "contract-recipient", "body": "contract body"},
                    principal=principal(),
                )

            assert refused.value.reason == "device.wake_not_enqueued"
            async with composition.uow_factory() as uow:
                with pytest.raises(NotFoundError):
                    await uow.device_invocations.get(invocation_id)
        finally:
            async with composition.uow_factory() as uow:
                assert isinstance(uow, PostgresUnitOfWork)
                await uow.session.execute(
                    text("DELETE FROM devices WHERE id = ANY(:ids)"),
                    {"ids": list(_DEVICE_IDS)},
                )
                await uow.session.execute(text("DELETE FROM runs WHERE id = :id"), {"id": RUN_ID})
                await uow.session.execute(
                    text("DELETE FROM sessions WHERE id = ANY(:ids)"),
                    {"ids": [SESSION_ID, ingest_contract.ROTATED_SESSION_ID]},
                )


async def test_postgres_device_ingest_store_satisfies_shared_contracts() -> None:
    async with build(settings=database_settings(), storage="postgres") as composition:
        for contract in (
            ingest_contract.assert_receipts_are_stored_once_and_routed_after_the_fact,
            ingest_contract.assert_receipt_counting_is_per_device_channel_and_utc_day,
            ingest_contract.assert_triage_mapping_is_created_then_replaced,
        ):
            with pytest.raises(_RollbackContractError):
                async with composition.uow_factory() as uow:
                    assert isinstance(uow, PostgresUnitOfWork)
                    await _seed(uow)
                    await contract(uow.device_ingest)
                    raise _RollbackContractError


async def test_postgres_attach_routing_pins_the_session_and_run_on_the_receipt() -> None:
    async with build(settings=database_settings(), storage="postgres") as composition:
        with pytest.raises(_RollbackContractError):
            async with composition.uow_factory() as uow:
                assert isinstance(uow, PostgresUnitOfWork)
                await _seed(uow)
                await uow.device_ingest.record(ingest_contract.receipt())
                await uow.device_ingest.attach_routing(
                    device_id=ingest_contract.DEVICE_ID,
                    channel=ingest_contract.CHANNEL,
                    digest=ingest_contract.DIGEST_A,
                    session_id=SESSION_ID,
                    run_id=RUN_ID,
                )
                row = (
                    await uow.session.scalars(
                        select(DeviceIngestReceiptRow).where(
                            DeviceIngestReceiptRow.device_id == ingest_contract.DEVICE_ID,
                            DeviceIngestReceiptRow.channel == ingest_contract.CHANNEL,
                            DeviceIngestReceiptRow.digest == ingest_contract.DIGEST_A,
                        )
                    )
                ).one()
                assert row.session_id == SESSION_ID
                assert row.run_id == RUN_ID
                assert row.received_at == NOW
                assert row.accepted_at == NOW
                raise _RollbackContractError


async def test_postgres_device_row_round_trips_declared_capabilities() -> None:
    async with build(settings=database_settings(), storage="postgres") as composition:
        with pytest.raises(_RollbackContractError):
            async with composition.uow_factory() as uow:
                assert isinstance(uow, PostgresUnitOfWork)
                await uow.session.execute(
                    text("SELECT set_config('agent_core.tenant_id', 'tenant-a', true)")
                )
                await assert_declared_capabilities_survive_the_round_trip(uow.devices)
                raise _RollbackContractError


async def test_postgres_preserves_a_mac_folder_grant_across_refused_downgrade(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    migration = import_module("migrations.versions.b4e8c1a7d924_mac_folder_capability")

    def downgrade(connection: Connection) -> None:
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
        migration.downgrade()

    grant = "device.folder.write_0123456789abcdef0123456789abcdef"
    mac = Device.model_validate(
        device().model_dump() | {"kind": "desktop", "platform": "macos", "capabilities": [grant]}
    )
    async with build(settings=database_settings(), storage="postgres") as composition:
        with pytest.raises(_RollbackContractError):
            async with composition.uow_factory() as uow:
                registered = await uow.devices.upsert(mac, principal())
                assert isinstance(uow, PostgresUnitOfWork)
                connection = await uow.session.connection()
                with pytest.raises(RuntimeError, match="folder grants"):
                    await connection.run_sync(downgrade)
                assert (await uow.devices.get(registered.id, principal())).capabilities == {grant}
                raise _RollbackContractError


async def test_postgres_device_deletion_purges_its_device_channel_rows() -> None:
    """Deleting a device succeeds and leaves no device-channel row behind.

    The registry's delete is a bare ``DELETE FROM devices``; it enumerates no
    dependent table. ON DELETE CASCADE is therefore what keeps deletion from
    either failing permanently or orphaning rows.
    """

    tables = ("device_invocations", "device_ingest_receipts", "device_triage_sessions")
    async with build(settings=database_settings(), storage="postgres") as composition:
        with pytest.raises(_RollbackContractError):
            async with composition.uow_factory() as uow:
                assert isinstance(uow, PostgresUnitOfWork)
                await _seed(uow)
                await uow.device_invocations.create(invocation_contract.invocation())
                await uow.device_ingest.record(ingest_contract.receipt())
                await uow.device_ingest.set_triage_mapping(
                    DeviceTriageMapping(
                        device_id=ingest_contract.DEVICE_ID,
                        tenant_id=TENANT,
                        channel=ingest_contract.CHANNEL,
                        session_id=SESSION_ID,
                    )
                )
                assert [
                    await uow.session.scalar(text(f"SELECT count(*) FROM {table}"))  # noqa: S608
                    for table in tables
                ] == [1, 1, 1]

                await uow.devices.delete(invocation_contract.DEVICE_ID, principal())
                await uow.devices.delete(ingest_contract.DEVICE_ID, principal())

                with pytest.raises(NotFoundError):
                    await uow.devices.get(invocation_contract.DEVICE_ID, principal())
                assert [
                    await uow.session.scalar(text(f"SELECT count(*) FROM {table}"))  # noqa: S608
                    for table in tables
                ] == [0, 0, 0]
                raise _RollbackContractError


async def test_postgres_device_channel_rows_are_tenant_isolated_and_rls_forced() -> None:
    tables = ["device_invocations", "device_ingest_receipts", "device_triage_sessions"]
    async with build(settings=database_settings(), storage="postgres") as composition:
        with pytest.raises(_RollbackContractError):
            async with composition.uow_factory() as uow:
                assert isinstance(uow, PostgresUnitOfWork)
                await _seed(uow)
                await uow.device_invocations.create(invocation_contract.invocation())
                await uow.device_ingest.record(ingest_contract.receipt())
                await uow.device_ingest.set_triage_mapping(
                    DeviceTriageMapping(
                        device_id=ingest_contract.DEVICE_ID,
                        tenant_id=TENANT,
                        channel=ingest_contract.CHANNEL,
                        session_id=SESSION_ID,
                    )
                )

                is_superuser = bool(
                    await uow.session.scalar(
                        text("SELECT rolsuper FROM pg_roles WHERE rolname = current_user")
                    )
                )
                if is_superuser:
                    await uow.session.execute(
                        text("CREATE ROLE veetbot_device_channel_rls_probe NOLOGIN NOSUPERUSER")
                    )
                    await uow.session.execute(
                        text(
                            "GRANT SELECT ON device_invocations, device_ingest_receipts, "
                            "device_triage_sessions TO veetbot_device_channel_rls_probe"
                        )
                    )
                    await uow.session.execute(
                        text("SET LOCAL ROLE veetbot_device_channel_rls_probe")
                    )
                await uow.session.execute(
                    text("SELECT set_config('agent_core.tenant_id', 'another-tenant', true)")
                )
                counts = [
                    await uow.session.scalar(text(f"SELECT count(*) FROM {table}"))  # noqa: S608
                    for table in tables
                ]
                assert counts == [0, 0, 0]

                rows = (
                    await uow.session.execute(
                        text(
                            "SELECT relname, relrowsecurity, relforcerowsecurity "
                            "FROM pg_class WHERE relname = ANY(:tables)"
                        ),
                        {"tables": tables},
                    )
                ).all()
                assert {row.relname for row in rows} == set(tables)
                assert all(row.relrowsecurity and row.relforcerowsecurity for row in rows)
                if is_superuser:
                    await uow.session.execute(text("RESET ROLE"))
                    await uow.session.execute(
                        text(
                            "REVOKE SELECT ON device_invocations, device_ingest_receipts, "
                            "device_triage_sessions FROM veetbot_device_channel_rls_probe"
                        )
                    )
                    await uow.session.execute(text("DROP ROLE veetbot_device_channel_rls_probe"))
                raise _RollbackContractError


async def test_postgres_round_trips_mac_grants_and_first_read_output() -> None:
    read = "device.folder.read_" + "a" * 32
    grants = {
        read,
        "device.folder.admin_" + "a" * 32,
        "device.folder.save_" + "a" * 32,
        "device.folder.read_" + "b" * 32,
    }
    mac = Device.model_validate(
        device(token=None).model_dump()
        | {"kind": "desktop", "platform": "macos", "capabilities": grants}
    )
    async with build(settings=database_settings(), storage="postgres") as composition:
        with pytest.raises(_RollbackContractError):
            async with composition.uow_factory() as uow:
                await _seed(uow)
                stored = await uow.devices.upsert(mac, principal())
                assert (await uow.devices.get(stored.id, principal())).capabilities == grants
                invocation = invocation_contract.invocation(tool_name=read, device_id=stored.id)
                await uow.device_invocations.create(invocation)
                for output in ("First", "Later"):
                    await uow.device_invocations.record_result(
                        invocation.id,
                        device_id=stored.id,
                        status=DeviceInvocationStatus.SENT,
                        output=output,
                        at=NOW,
                    )
                assert (await uow.device_invocations.get(invocation.id)).output == "First"
                raise _RollbackContractError
