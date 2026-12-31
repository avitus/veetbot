"""PostgreSQL metadata and filesystem bytes for general run artifacts."""

from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from uuid import UUID

import pytest

from agent_core.adapters.artifacts.filesystem import FilesystemArtifactStore
from agent_core.adapters.determinism import RandomIdFactory
from agent_core.application.artifact_writer import ArtifactWriterFactory
from agent_core.bootstrap import build
from agent_core.domain.artifacts import ArtifactOrigin
from agent_core.domain.errors import NotFoundError
from agent_core.domain.policies import TrustLevel
from agent_core.domain.views import TextContentBlock
from agent_core.runtime.worker import DurableWorker
from tests.integration.m2_support import database_settings


async def _chunks(content: bytes) -> AsyncIterator[bytes]:
    for offset in range(0, len(content), 8191):
        yield content[offset : offset + 8191]


async def test_postgres_artifact_metadata_and_content_round_trip(tmp_path: Path) -> None:
    settings = replace(database_settings(), artifact_root=tmp_path)
    content = b"durable sandbox artifact\n" * 10_000
    async with build(settings=settings, storage="postgres") as composition:
        session = await composition.services.sessions.create(composition.principal, "general", {})
        submitted = await composition.services.runs.submit(
            composition.principal,
            session.id,
            [TextContentBlock(text="create a run for an artifact")],
            None,
            None,
        )
        run_id = submitted.run_id
        worker = DurableWorker(
            uow_factory=composition.uow_factory,
            executor=composition.executor,
            clock=composition.clock,
            worker_id="m6-artifact-worker",
        )
        assert await worker.run_once()
        writer = ArtifactWriterFactory(
            composition.uow_factory,
            FilesystemArtifactStore(tmp_path),
            composition.clock,
            RandomIdFactory(),
        ).for_run(
            tenant_id=composition.principal.tenant_id,
            principal_id=composition.principal.principal_id,
            session_id=session.id,
            run_id=run_id,
            origin=ArtifactOrigin.SANDBOX_EXPORT,
        )
        ref = await writer.create(
            _chunks(content),
            "result.bin",
            "application/octet-stream",
            TrustLevel.EXTERNAL_UNTRUSTED,
        )
        view = await composition.services.artifacts.get(composition.principal, ref.artifact_id)
        opened = await composition.services.artifacts.open_content(
            composition.principal, ref.artifact_id
        )
        downloaded = b"".join([chunk async for chunk in await opened.open()])
        expiry = ArtifactWriterFactory(
            composition.uow_factory,
            FilesystemArtifactStore(tmp_path),
            composition.clock,
            RandomIdFactory(),
            retention_days=0,
        )
        expired_ref = await expiry.for_run(
            tenant_id=composition.principal.tenant_id,
            principal_id=composition.principal.principal_id,
            session_id=session.id,
            run_id=run_id,
            origin=ArtifactOrigin.TOOL_OUTPUT,
        ).create(
            _chunks(b"expired"),
            "expired.bin",
            "application/octet-stream",
            TrustLevel.INTERNAL_TOOL,
        )
        assert await expiry.sweep_expired() == 1
        assert await expiry.sweep_expired() == 0
        async with composition.uow_factory() as uow:
            assert await uow.artifacts.exists(expired_ref.artifact_id) is False
            assert await uow.artifacts.exists(ref.artifact_id) is True

    assert view.sha256 == hashlib.sha256(content).hexdigest()
    assert view.size_bytes == len(content)
    assert downloaded == content


async def test_postgres_reply_retention_matches_the_repository_contract(tmp_path: Path) -> None:
    """ADR-0122: a run's exports outlive the retention window; nothing else does."""
    settings = replace(database_settings(), artifact_root=tmp_path)
    async with build(settings=settings, storage="postgres") as composition:
        session = await composition.services.sessions.create(composition.principal, "general", {})
        submitted = await composition.services.runs.submit(
            composition.principal,
            session.id,
            [TextContentBlock(text="create a run for reply files")],
            None,
            None,
        )
        run_id = submitted.run_id
        factory = ArtifactWriterFactory(
            composition.uow_factory,
            FilesystemArtifactStore(tmp_path),
            composition.clock,
            RandomIdFactory(),
        )

        async def create(origin: ArtifactOrigin, name: str) -> UUID:
            ref = await factory.for_run(
                tenant_id=composition.principal.tenant_id,
                principal_id=composition.principal.principal_id,
                session_id=session.id,
                run_id=run_id,
                origin=origin,
            ).create(_chunks(name.encode()), name, "text/plain", TrustLevel.EXTERNAL_UNTRUSTED)
            return ref.artifact_id

        exported = await create(ArtifactOrigin.SANDBOX_EXPORT, "chart.txt")
        written = await create(ArtifactOrigin.MODEL_OUTPUT, "notes.txt")
        captured = await create(ArtifactOrigin.TOOL_OUTPUT, "capture.json")
        pending = await create(ArtifactOrigin.SANDBOX_EXPORT, "pending.txt")

        async with composition.uow_factory() as uow:
            retained = await uow.artifacts.retain_for_reply(
                [written, exported, written], composition.principal, run_id=run_id
            )
        with pytest.raises(NotFoundError):
            async with composition.uow_factory() as uow:
                await uow.artifacts.retain_for_reply(
                    [pending, captured], composition.principal, run_id=run_id
                )
        async with composition.uow_factory() as uow:
            stored = {
                artifact.id: artifact
                for artifact in await uow.artifacts.list_for_run(run_id, composition.principal)
            }

        async with composition.uow_factory() as uow:
            listed = await uow.artifacts.list_generated(
                session.id, composition.principal, offset=0, limit=8
            )
            assert {a.id for a in listed} == {written, exported}
            assert (
                await uow.artifacts.list_generated(
                    session.id, composition.principal, offset=1, limit=1
                )
                == listed[1:]
            )
            assert not await uow.artifacts.list_generated(
                session.id,
                composition.principal.model_copy(update={"principal_id": "foreign"}),
                offset=0,
                limit=8,
            )
            await uow.artifacts.expire(written, composition.principal, composition.clock.now())
            assert [
                a.id
                for a in await uow.artifacts.list_generated(
                    session.id, composition.principal, offset=0, limit=8
                )
            ] == [exported]
    assert [artifact.id for artifact in retained] == [written, exported]
    assert stored[exported].expires_at is None
    assert stored[written].expires_at is None
    assert stored[captured].expires_at is not None
    # A refused request retains nothing, not even the eligible export it named.
    assert stored[pending].expires_at is not None


async def test_postgres_draft_retention_binds_target_and_never_revives_erased_files(
    tmp_path: Path,
) -> None:
    from uuid import uuid4

    settings = replace(database_settings(), artifact_root=tmp_path)
    async with build(settings=settings, storage="postgres") as app:
        principal = app.principal
        session = await app.services.sessions.create(principal, "general", {})
        destination = await app.services.sessions.create(principal, "general", {})
        submitted = await app.services.runs.submit(
            principal,
            session.id,
            [TextContentBlock(text="Prepare synthetic draft files")],
            None,
            None,
        )
        target = uuid4()
        writer = ArtifactWriterFactory(
            app.uow_factory, FilesystemArtifactStore(tmp_path), app.clock, RandomIdFactory()
        ).for_run(
            tenant_id=principal.tenant_id,
            principal_id=principal.principal_id,
            session_id=session.id,
            run_id=submitted.run_id,
            origin=ArtifactOrigin.EMAIL_DRAFT_ATTACHMENT,
        )
        ref = await writer.create(
            _chunks(b"board"),
            "board.txt",
            "text/plain",
            TrustLevel.EXTERNAL_UNTRUSTED,
            metadata={"email_draft_thread": str(target)},
        )
        with pytest.raises(NotFoundError):
            async with app.uow_factory() as uow:
                await uow.artifacts.retain_for_email_draft(
                    [ref.artifact_id],
                    principal,
                    run_id=submitted.run_id,
                    session_id=destination.id,
                    thread_id=uuid4(),
                    now=app.clock.now(),
                )
        async with app.uow_factory() as uow:
            [retained] = await uow.artifacts.retain_for_email_draft(
                [ref.artifact_id],
                principal,
                run_id=submitted.run_id,
                session_id=destination.id,
                thread_id=target,
                now=app.clock.now(),
            )
        assert retained.session_id == destination.id and retained.expires_at is None
        async with app.uow_factory() as uow:
            await uow.artifacts.expire(ref.artifact_id, principal, app.clock.now())
        with pytest.raises(NotFoundError):
            async with app.uow_factory() as uow:
                await uow.artifacts.retain_for_email_draft(
                    [ref.artifact_id],
                    principal,
                    run_id=submitted.run_id,
                    session_id=destination.id,
                    thread_id=target,
                    now=app.clock.now(),
                )


async def test_script_resends_six_originals_through_public_chat(tmp_path: Path) -> None:
    """Select the newer same-name versions from storage without seeing a transcript."""
    from agent_core.domain.messages import FakeModelScript, ScriptedTurn
    from agent_core.evals.code_mode import ScriptExecutionEnvironment
    from tests.integration.journey_support import api_client, run_worker_once
    from tests.integration.test_code_mode_postgres_adr0342 import _script_turn
    from tests.unit.test_artifact_reuse import _pre_upgrade
    from tests.unit.test_reply_attachments import _export

    done = ScriptedTurn(text="Done.")
    turns: list[ScriptedTurn] = []
    for version in ("v0.1", "v0.2"):
        turns.extend(
            _export(f"{version} original {i}", call_id=f"save-{version}-{i}", filename=f"{i}.md")
            for i in range(6)
        )
        turns.append(done)
    turns.extend(
        [
            _script_turn(
                "resend",
                """
files=tools.call("artifact.list",{})["artifacts"]
for f in files[:6]:
    args={"artifact_id":f["artifact_id"]}
    assert tools.call("artifact.read",args)["text"].startswith("v0.2")
    tools.call("artifact.attach",args)
tools.call("artifact.attach",args)
print("Resent.")
""",
            ),
            done,
        ]
    )
    settings = replace(database_settings(), artifact_root=tmp_path, code_mode_enabled=True)
    async with (
        build(
            settings=settings,
            storage="postgres",
            script=FakeModelScript(turns=turns),
            fake_environment_factory=ScriptExecutionEnvironment,
        ) as app,
        api_client(app) as client,
    ):
        deployed = app.sessions._default_agent
        legacy = _pre_upgrade(deployed)
        async with app.uow_factory() as uow:
            await uow.agents.put(legacy)
        app.sessions._default_agent = legacy
        session_id = await app.sessions.create()
        replies = []
        for i in range(3):
            if i == 2:
                # The old chat gets the new tools on its next owner turn.
                app.sessions._default_agent = deployed
            response = await client.post(
                f"/v1/sessions/{session_id}/messages",
                json={
                    "content": [
                        {
                            "type": "text",
                            "text": ("Write v0.1.", "Write v0.2.", "Resend all six v0.2 files.")[i],
                        }
                    ]
                },
            )
            assert response.status_code == 202, response.text
            assert await run_worker_once(app, f"artifacts-{i}")
            run_id = UUID(response.json()["run_id"])
            events = await app.runs.events(run_id)
            [reply] = [
                e.payload["message"]
                for e in events
                if e.event_type == "assistant.message.completed"
            ]
            replies.append([p["artifact_id"] for p in reply["content"] if p["kind"] == "file"])
        assert len(replies[0]) == len(replies[1]) == 6
        assert set(replies[0]).isdisjoint(replies[1])
        assert sorted(replies[2]) == sorted(replies[1])
        contents = set()
        for artifact_id in replies[2]:
            download = await client.get(f"/v1/artifacts/{artifact_id}/content")
            assert download.status_code == 200
            contents.add(download.content)
        assert contents == {f"v0.2 original {i}".encode() for i in range(6)}
