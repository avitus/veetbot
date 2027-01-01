"""Owner chat can save a clip catalog and retrieve it from a fresh conversation."""

import json
import subprocess
import sys
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from typing import Any, cast
from uuid import UUID

import pytest
from sqlalchemy import text

from agent_core.adapters.persistence.database import create_engine
from agent_core.adapters.persistence.project_tables import PostgresProjectTables
from agent_core.adapters.persistence.revision import EXPECTED_REVISION
from agent_core.bootstrap import build
from agent_core.domain.messages import FakeModelScript, ScriptedToolCall, ScriptedTurn, TextPart
from agent_core.domain.tools import ToolExecutionContext, ToolResult
from agent_core.ports.project_tables import ProjectTableError
from agent_core.tools.bridge import BridgeDispatch
from agent_core.tools.sandbox_run_code import SandboxRunCodeTool
from tests.contract.support import principal
from tests.contract.test_project_tables_contract import assert_project_tables_contract
from tests.integration.disposable_database import clone_recall_database, cloned_migration_database
from tests.integration.journey_support import api_client
from tests.integration.m2_support import database_settings
from tests.integration.test_records_runtime_postgres_m34 import (
    _calls,
    _deferred,
    _names,
    _run_worker,
    _send,
)


@pytest.fixture
async def catalog_database() -> AsyncIterator[str]:
    async with clone_recall_database() as url:
        yield url


@pytest.mark.parametrize("follow_up", [False, True])
async def test_owner_kindle_import_saves_each_batch_without_approval(
    catalog_database: str, follow_up: bool
) -> None:
    table = "kindle_highlights"
    rows: list[dict[str, Any]] = [
        {"key": f"voyages-{i}", "fields": {"book": "Voyages", "quote": f"Passage {i}"}}
        for i in range(3)
    ]
    script = FakeModelScript(
        turns=[
            *([ScriptedTurn(text="The import is incomplete.")] if follow_up else []),
            _calls(_deferred("records.read_table", {}, "discover")),
            *[
                _calls(
                    _deferred("records.write_table", {"table": table, "rows": [row]}, row["key"])
                )
                for row in rows
            ],
            ScriptedTurn(text="Saved."),
        ]
    )
    settings = replace(database_settings(), database_url=catalog_database, records_enabled=True)
    async with (
        build(settings=settings, storage="postgres", script=script) as app,
        api_client(app) as client,
    ):
        opened = await client.post("/v1/sessions", json={"agent_id": "general", "metadata": {}})
        session = UUID(opened.json()["id"])
        run = await _send(
            client,
            session,
            "I previously asked you to get all my highlighted Kindle quotes and add them "
            "to the database. Complete that task",
            "import",
        )
        await _run_worker(app, "import")
        if follow_up:
            run = await _send(client, session, "Can you save them now?", "save")
            await _run_worker(app, "save")
        events = await app.runs.events(run)
        assert not any(event.event_type == "approval.requested" for event in events)
        assert _names(events, "tool.call.completed") == [
            "records.read_table",
            *(["records.write_table"] * len(rows)),
        ]
        engine = create_engine(catalog_database)
        try:
            result = await PostgresProjectTables(engine).read(
                app.principal, table, key=None, after=None, limit=4
            )
            assert result["rows"] == [{**row, "revision": 1} for row in rows]
        finally:
            await engine.dispose()


async def test_requested_import_can_save_before_script_scratch_expires(
    catalog_database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [
        {"key": str(i), "fields": {"book": f"Book {i % 62}", "quote": f"Text {i}"}}
        for i in range(461)
    ]

    async def collect(
        self: SandboxRunCodeTool, arguments: dict[str, Any], context: ToolExecutionContext
    ) -> ToolResult:
        dispatch = cast(BridgeDispatch, context.bridge_dispatch)
        for index in range(0, len(rows), 80):
            await dispatch(
                "records.write_table",
                {"table": "kindle_highlights", "rows": rows[index : index + 80]},
                f"batch-{index}",
            )
        return ToolResult(ok=True, content=[TextPart(text="Finished.")])

    monkeypatch.setattr(SandboxRunCodeTool, "execute", collect)
    script = FakeModelScript(
        turns=[
            _calls(_deferred("records.read_table", {}, "catalog")),
            _calls(
                ScriptedToolCall(
                    name="sandbox.run_code", arguments={"code": "collect()"}, call_id="collect"
                )
            ),
            ScriptedTurn(text="Saved."),
        ]
    )
    settings = replace(
        database_settings(),
        database_url=catalog_database,
        records_enabled=True,
        code_mode_enabled=True,
    )
    async with (
        build(settings=settings, storage="postgres", script=script) as app,
        api_client(app) as client,
    ):
        opened = await client.post("/v1/sessions", json={"agent_id": "general", "metadata": {}})
        session = UUID(opened.json()["id"])
        run = await _send(client, session, "Import my Kindle highlights.", "import")
        await _run_worker(app, "collect")
        events = await app.runs.events(run)
        assert not any(event.event_type == "approval.requested" for event in events)
        assert _names(events, "tool.call.completed").count("records.write_table") == 6
        async with app.uow_factory() as uow:
            writes = [
                call.structured_result
                for call in await uow.invocations.list_for_run(run, app.principal)
                if call.tool_name == "records.write_table"
            ]
            assert {"table": "kindle_highlights", "saved": 61, "total_rows": 461} in writes
            chat = await uow.sessions.get(session, app.principal)
            agent = await uow.agents.get_version(chat.agent_id, chat.agent_version)
            assert "tools.call('records.write_table'" in agent.instructions
            assert "kindle_highlights" in agent.instructions


async def test_owner_saves_clip_metadata_and_reads_it_from_a_new_chat(
    catalog_database: str,
) -> None:
    table = "highlight_clips"
    script = FakeModelScript(
        turns=[
            _calls(_deferred("records.read_table", {}, "find-existing")),
            _calls(
                _deferred(
                    "records.write_table",
                    {"table": table, "rows": [{"key": "clip-a", "fields": {"frames": 120}}]},
                    "write-clips",
                )
            ),
            ScriptedTurn(text="Saved the clip."),
            _calls(_deferred("records.read_table", {"table": table, "key": "clip-a"}, "read-clip")),
            ScriptedTurn(text="Found the clip."),
        ]
    )
    async with (
        build(
            settings=replace(
                database_settings(), database_url=catalog_database, records_enabled=True
            ),
            storage="postgres",
            script=script,
        ) as app,
        api_client(app) as client,
    ):
        for name, instruction in (
            ("records.write_table", "Store the clip metadata in a Postgres table."),
            ("records.read_table", "Look up clip-a in my highlight project."),
        ):
            opened = await client.post("/v1/sessions", json={"agent_id": "general", "metadata": {}})
            assert opened.status_code == 201
            run = await _send(client, UUID(opened.json()["id"]), instruction, name)
            await _run_worker(app, name)
            expected = ["records.read_table", name] if name == "records.write_table" else [name]
            assert _names(await app.runs.events(run), "tool.call.completed") == expected
            async with app.uow_factory() as uow:
                if name == "records.read_table":
                    [invocation] = await uow.invocations.list_for_run(run, app.principal)
                    assert invocation.result_item is not None
                    [part] = invocation.result_item.content
                    assert part.kind == "text"
                    assert json.loads(part.text)["rows"][0]["fields"] == {"frames": 120}
                    assert invocation.structured_result is not None
                    assert invocation.structured_result["rows"] == [
                        {"key": "clip-a", "revision": 1, "fields": {"frames": 120}}
                    ]


async def test_highlight_reel_saves_draft_and_dispatches_private_preview(
    catalog_database: str, tmp_path: Path
) -> None:
    from agent_core.adapters.mcp.scripted import ScriptedMCPClientFactory
    from agent_core.domain.mcp import (
        MCPDiscovery,
        MCPRemoteTool,
        ScriptedMCPResponse,
        ScriptedMCPServer,
    )
    from final_cut.server import create_server

    socket = tmp_path / "editor.sock"
    methods = await create_server(socket).list_tools()
    peer = ScriptedMCPServer(
        name="final_cut",
        discovery=MCPDiscovery(
            tools=tuple(
                MCPRemoteTool(
                    name=t.name, description=t.description or "", input_schema=t.input_schema
                )
                for t in methods
            )
        ),
        responses=(ScriptedMCPResponse(name="highlight_reel"),),
    )
    factory = ScriptedMCPClientFactory({"final_cut": peer})
    draft = {
        "highlight_shots": {
            "key": "draft-1-cut-1",
            "fields": {"sequence": 1, "source_clip_id": "clip-a"},
        },
        "highlight_reels": {"key": "draft-1", "fields": {"duration_seconds": 64}},
    }
    script = FakeModelScript(
        turns=[
            _calls(_deferred("records.read_table", {}, "catalog")),
            *[
                _calls(_deferred("records.write_table", {"table": table, "rows": [row]}, table))
                for table, row in draft.items()
            ],
            _calls(
                _deferred(
                    "mcp.final_cut.highlight_reel", {"seconds": 64, "grant": "a" * 32}, "preview"
                )
            ),
            ScriptedTurn(text="Saved and queued."),
        ]
    )
    settings = replace(
        database_settings(),
        database_url=catalog_database,
        records_enabled=True,
        final_cut_socket=str(socket),
    )
    async with (
        build(
            settings=settings, storage="postgres", script=script, mcp_client_factory=factory
        ) as app,
        api_client(app) as client,
    ):
        opened = await client.post("/v1/sessions", json={"agent_id": "general", "metadata": {}})
        run = await _send(
            client,
            UUID(opened.json()["id"]),
            "Create a 60\u201390 second highlight reel of our Japan vacation. "
            "Start by reading the existing clip catalog, cuts, and reel from Postgres.\n\n"
            "Save a new draft alongside the existing reel. "
            "If you can access the footage, render a preview.",
            "reel",
        )
        await _run_worker(app, "private-reel")
        events = await app.runs.events(run)
        assert [e for e in events if e.event_type == "approval.requested"] == []
        assert sum(peer.call_count for peer in factory.created) == 1
        engine = create_engine(catalog_database)
        try:
            for table, row in draft.items():
                result = await PostgresProjectTables(engine).read(
                    app.principal, table, key=None, after=None, limit=2
                )
                assert result["rows"] == [{**row, "revision": 1}]
        finally:
            await engine.dispose()


async def test_catalog_isolation_concurrency_atomicity_and_replay(catalog_database: str) -> None:
    engine = create_engine(catalog_database)
    tables = PostgresProjectTables(engine)
    try:
        await assert_project_tables_contract(tables)
        async with engine.connect() as conn:
            assert (
                await conn.execute(
                    text(
                        "SELECT count(*) FROM pg_class "
                        "WHERE relnamespace = 'veetbot_projects'::regnamespace "
                        "AND relkind = 'r' AND relrowsecurity AND relforcerowsecurity"
                    )
                )
            ).scalar_one() == 1
    finally:
        await engine.dispose()


@pytest.mark.parametrize(
    "instruction,table,revision,source",
    [
        ("Create a highlight reel. Put saving on hold.", "highlight_reels", 0, "catalog"),
        ("List my project tables.", "unrequested", 0, "catalog"),
        ("Save my Kindle highlights.", "other", 0, "catalog"),
        ("Save my Kindle highlights.", "kindle_highlights", 1, "catalog"),
        ("Get my Kindle highlights.", "kindle_highlights", 0, "catalog"),
        ("Save my Kindle highlights later.", "kindle_highlights", 0, "catalog"),
        ("Save my Kindle highlights.", "kindle_highlights", 0, "unrelated-fields"),
        ("Do not save my Kindle highlights.", "kindle_highlights", 0, "catalog"),
        ("Can you save them now?", "kindle_highlights", 0, "catalog"),
        ("Create a highlight reel.", "unrelated", 0, "catalog"),
        ("Create a highlight reel.", "highlight_reels", 1, "catalog"),
        ("Create a highlight reel.", "highlight_reels", 0, "mixed"),
        ("Create a highlight reel.", "highlight_reels", 0, "no-read"),
        ("Create a highlight reel.", "highlight_reels", 0, "earlier-memory"),
    ],
)
async def test_outside_content_needs_owner_consent_before_a_new_table(
    catalog_database: str,
    instruction: str,
    table: str,
    revision: int,
    source: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_core.domain.messages import ModelRequest
    from agent_core.domain.runs import Step
    from agent_core.runtime import loop
    from tests.integration.test_records_runtime_postgres_m34 import _resolve_pending

    if source == "earlier-memory":
        build_request = loop.build_with_pressure

        async def with_first_step_recall(context: loop.RunContext, step: Step) -> ModelRequest:
            request = await build_request(context, step)
            if step.step_number == 1:
                request.metadata["context_origin_trust"] = "memory"
            return request

        monkeypatch.setattr(loop, "build_with_pressure", with_first_step_recall)

    script = FakeModelScript(
        turns=[
            *(
                [_calls(_deferred("records.read_table", {}, "outside-data"))]
                if source != "no-read"
                else []
            ),
            *(
                [_calls(_deferred("records.list", {}, "numeric-series"))]
                if source == "mixed"
                else []
            ),
            _calls(
                _deferred(
                    "records.write_table",
                    {
                        "table": table,
                        "rows": [
                            {
                                "key": "unused",
                                "expected_revision": revision,
                                "fields": {"book": "Voyages", "quote": "A passage"}
                                if source != "unrelated-fields"
                                and (
                                    "kindle" in instruction.lower() or table == "kindle_highlights"
                                )
                                else {"frames": 1},
                            }
                        ],
                    },
                    "proposed-write",
                )
            ),
            ScriptedTurn(text="Nothing saved."),
        ]
    )
    settings = replace(database_settings(), database_url=catalog_database, records_enabled=True)
    async with (
        build(settings=settings, storage="postgres", script=script) as app,
        api_client(app) as client,
    ):
        opened = await client.post("/v1/sessions", json={"agent_id": "general", "metadata": {}})
        run = await _send(client, UUID(opened.json()["id"]), instruction, "read-only")
        await _run_worker(app, "list")
        await _resolve_pending(client, run, "records.write_table", "deny")
        await _run_worker(app, "resume")
        assert _names(await app.runs.events(run), "tool.call.denied") == ["records.write_table"]
        engine = create_engine(catalog_database)
        try:
            result = await PostgresProjectTables(engine).read(
                app.principal, None, key=None, after=None, limit=1
            )
            assert result == {"tables": []}
        finally:
            await engine.dispose()


async def test_migration_preserves_preexisting_catalogs_and_refuses_loss() -> None:
    async with cloned_migration_database() as (catalog_database, environment):

        def migrate(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [sys.executable, "-m", "alembic", *args],
                env=environment,
                capture_output=True,
                text=True,
                check=False,
            )

        # The authorized initial data import may precede the application release.
        assert migrate("downgrade", "87c6d4a82195").returncode == 0
        preserved_check = ("-x", "verify_project_catalogs=1", "-x", "preserved_only", "current")
        assert migrate(*preserved_check).returncode == 0  # First install, no project schema yet.
        wrong_target = migrate("-x", "verify_project_catalogs=0", "upgrade", "87c6d4a82195")
        assert wrong_target.returncode != 0 and "pinned database revision" in wrong_target.stderr
        engine = create_engine(catalog_database)
        try:
            async with engine.begin() as conn:
                await conn.execute(text("CREATE SCHEMA veetbot_projects"))
            store = PostgresProjectTables(engine)
            await store.write(principal(), "clips", [{"key": "one", "fields": {"frames": 100}}])
            checked_upgrade = ("-x", "verify_project_catalogs=1", "upgrade", "head")
            async with engine.begin() as conn:
                table = (
                    await conn.execute(
                        text("SELECT tablename FROM pg_tables WHERE schemaname='veetbot_projects'")
                    )
                ).scalar_one()
                await conn.execute(
                    text(f'ALTER TABLE veetbot_projects."{table}" DISABLE ROW LEVEL SECURITY')
                )
            assert migrate(*preserved_check).returncode != 0
            failed = migrate(*checked_upgrade)
            assert failed.returncode != 0 and "project catalog preflight" in failed.stderr
            async with engine.begin() as conn:
                assert await conn.scalar(text("SELECT version_num FROM alembic_version")) == (
                    "87c6d4a82195"
                )
                await conn.execute(
                    text(f'ALTER TABLE veetbot_projects."{table}" ENABLE ROW LEVEL SECURITY')
                )
                await conn.execute(
                    text("ALTER SCHEMA veetbot_projects RENAME TO veetbot_projects_parked")
                )
            for args in (
                ("upgrade", "head"),
                ("-x", "verify_project_catalogs=0", "upgrade", "head"),
                checked_upgrade,
            ):
                parked = migrate(*args)
                assert parked.returncode != 0 and "veetbot_projects_parked" in parked.stderr
            async with engine.begin() as conn:
                assert (
                    await conn.scalar(text("SELECT version_num FROM alembic_version"))
                    == "87c6d4a82195"
                )
                assert await conn.scalar(text("SELECT to_regnamespace('veetbot_projects') IS NULL"))
                await conn.execute(
                    text("ALTER SCHEMA veetbot_projects_parked RENAME TO veetbot_projects")
                )
            upgraded = migrate(*checked_upgrade)
            assert upgraded.returncode == 0, upgraded.stderr
            refused = migrate("downgrade", "87c6d4a82195")
            assert refused.returncode != 0 and "other objects depend on it" in refused.stderr
            row = await store.read(principal(), "clips", key="one", after=None, limit=1)
            assert row["rows"][0]["fields"] == {"frames": 100}
            async with engine.connect() as conn:
                schema_oid = await conn.scalar(text("SELECT 'veetbot_projects'::regnamespace::oid"))
            assert isinstance(schema_oid, int)
            preserve = ("-x", "preserve_project_catalogs=1", "downgrade", "87c6d4a82195")
            async with engine.begin() as conn:
                await conn.execute(
                    text("""
                    CREATE FUNCTION refuse_revision() RETURNS trigger LANGUAGE plpgsql AS $$
                    BEGIN RAISE EXCEPTION 'synthetic revision refusal'; END $$;
                """)
                )
                await conn.execute(
                    text("""
                    CREATE TRIGGER refuse_revision BEFORE UPDATE ON alembic_version
                    FOR EACH ROW EXECUTE FUNCTION refuse_revision()
                """)
                )
            interrupted = migrate(*preserve)
            assert (
                interrupted.returncode != 0 and "synthetic revision refusal" in interrupted.stderr
            )
            async with engine.begin() as conn:
                assert (
                    await conn.scalar(text("SELECT 'veetbot_projects'::regnamespace::oid"))
                    == schema_oid
                )
                assert await conn.scalar(
                    text("SELECT to_regnamespace('veetbot_projects_parked') IS NULL")
                )
                assert (
                    await conn.scalar(text("SELECT version_num FROM alembic_version"))
                    == EXPECTED_REVISION
                )
                await conn.execute(text("DROP TRIGGER refuse_revision ON alembic_version"))
            downgraded = migrate(*preserve)
            assert downgraded.returncode == 0, downgraded.stderr
            async with engine.begin() as conn:
                assert (
                    await conn.scalar(text("SELECT 'veetbot_projects_parked'::regnamespace::oid"))
                    == schema_oid
                )
            restore = ("-x", f"restore_project_catalogs={schema_oid}", "upgrade", "f51e92b047c3")
            wrong_identity = migrate(
                "-x", f"restore_project_catalogs={schema_oid + 1}", "upgrade", "f51e92b047c3"
            )
            assert (
                wrong_identity.returncode != 0 and "parked schema identity" in wrong_identity.stderr
            )
            async with engine.begin() as conn:
                await conn.execute(
                    text("""
                    CREATE TRIGGER refuse_revision BEFORE UPDATE ON alembic_version
                    FOR EACH ROW EXECUTE FUNCTION refuse_revision()
                """)
                )
            interrupted = migrate(*restore)
            assert (
                interrupted.returncode != 0 and "synthetic revision refusal" in interrupted.stderr
            )
            async with engine.begin() as conn:
                assert (
                    await conn.scalar(text("SELECT 'veetbot_projects_parked'::regnamespace::oid"))
                    == schema_oid
                )
                assert await conn.scalar(text("SELECT to_regnamespace('veetbot_projects') IS NULL"))
                assert (
                    await conn.scalar(text("SELECT version_num FROM alembic_version"))
                    == "87c6d4a82195"
                )
                await conn.execute(text("DROP TRIGGER refuse_revision ON alembic_version"))
            restored = migrate(*restore)
            assert restored.returncode == 0, restored.stderr
            assert await store.read(principal(), "clips", key="one", after=None, limit=1) == row
        finally:
            await engine.dispose()


@pytest.mark.parametrize("can_write", [True, False], ids=["owner", "read-only"])
async def test_chat_can_choose_storage_for_a_reusable_collection(
    catalog_database: str, can_write: bool
) -> None:
    from agent_core.policy.scopes import PLATFORM_SCOPES

    scopes = set(PLATFORM_SCOPES)
    if not can_write:
        scopes.remove("records.write")
    owner = principal().model_copy(update={"scopes": scopes})
    # The model chooses project storage for a non-video collection without the
    # owner naming a storage engine, tool or physical table.
    write = _deferred(
        "records.write_table",
        {"table": "seed_inventory", "rows": [{"key": "basil", "fields": {"packets": 3}}]},
        "save-seeds",
    )
    script = FakeModelScript(turns=[_calls(write), ScriptedTurn(text="Finished.")])
    settings = replace(database_settings(), database_url=catalog_database, records_enabled=True)
    async with (
        build(settings=settings, storage="postgres", principal=owner, script=script) as app,
        api_client(app) as client,
    ):
        opened = await client.post("/v1/sessions", json={"agent_id": "general", "metadata": {}})
        run = await _send(
            client,
            UUID(opened.json()["id"]),
            "Keep my seed inventory for next spring.",
            "keep-seeds",
        )
        await _run_worker(app, "inventory")
        assert _names(await app.runs.events(run), "tool.call.completed") == (
            ["records.write_table"] if can_write else []
        )
        engine = create_engine(catalog_database)
        try:
            result = await PostgresProjectTables(engine).read(
                owner, None, key=None, after=None, limit=1
            )
            assert result["tables"] == (["seed_inventory"] if can_write else [])
        finally:
            await engine.dispose()


async def test_jsonb_numeric_replay_and_boolean_changes(catalog_database: str) -> None:
    engine = create_engine(catalog_database)
    store = PostgresProjectTables(engine)
    row = {"key": "one", "fields": {"amount": 1e20, "flag": True}}
    try:
        await store.write(principal(), "amounts", [row])
        await store.write(principal(), "amounts", [row])
        changed = {"key": "one", "fields": {"flag": 1}}
        with pytest.raises(ProjectTableError, match="expected_revision"):
            await store.write(principal(), "amounts", [changed])
        await store.write(principal(), "amounts", [{**changed, "expected_revision": 1}])
        result = await store.read(principal(), "amounts", key="one", after=None, limit=1)
        assert result["rows"][0]["revision"] == 2
        assert type(result["rows"][0]["fields"]["flag"]) is int
    finally:
        await engine.dispose()


async def test_release_preflight_refuses_an_unusable_preserved_catalog(
    catalog_database: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import shutil

    from agent_core.config import AuthMode, DeploymentMode, SandboxMechanism
    from agent_core.policy.scopes import PLATFORM_SCOPES
    from scripts import check_production_deployment as check

    settings = replace(
        database_settings(),
        database_url=catalog_database,
        records_enabled=True,
        deployment_mode=DeploymentMode.PRODUCTION,
        auth_mode=AuthMode.TOKEN,
        sandbox=SandboxMechanism.GVISOR,
        artifact_root=tmp_path,
        release_id="fixture",
    )
    monkeypatch.setattr(check, "load_settings", lambda _: settings)
    monkeypatch.setattr(check, "_model_policy_failures", lambda _: [])
    monkeypatch.setattr(check, "_browser_credential_failures", lambda _: [])
    monkeypatch.setattr(shutil, "which", lambda name: name)
    monkeypatch.setattr(
        check, "_run", lambda *cmd: subprocess.CompletedProcess(cmd, 0, '{"runsc":{}}', "")
    )
    monkeypatch.setattr(sys, "argv", ["check_production_deployment.py"])

    engine = create_engine(catalog_database)
    try:
        await PostgresProjectTables(engine).write(
            principal(), "clips", [{"key": "one", "fields": {"frames": 10}}]
        )
        assert await asyncio.to_thread(check.main) == 0
        async with engine.begin() as conn:
            table = (
                await conn.execute(
                    text("SELECT tablename FROM pg_tables WHERE schemaname='veetbot_projects'")
                )
            ).scalar_one()
            await conn.execute(
                text(f'ALTER POLICY project_owner ON veetbot_projects."{table}" USING (true)')
            )
        assert await asyncio.to_thread(check.main) == 1
        # An operator can enable records on a later process restart.
        runtime = replace(database_settings(), database_url=catalog_database)
        async with build(settings=replace(runtime, records_enabled=False), storage="postgres"):
            pass
        async with (
            build(
                settings=replace(runtime, records_enabled=True),
                storage="postgres",
                principal=principal().model_copy(update={"scopes": set(PLATFORM_SCOPES)}),
            ) as app,
            api_client(app) as client,
        ):
            opened = await client.post("/v1/sessions", json={"agent_id": "general", "metadata": {}})
            assert opened.status_code == 201
            async with app.uow_factory() as uow:
                session = await uow.sessions.get(UUID(opened.json()["id"]), app.principal)
                agent = await uow.agents.get_version(session.agent_id, session.agent_version)
                assert "records.list" in agent.enabled_tools
                assert {"records.read_table", "records.write_table"}.isdisjoint(agent.enabled_tools)
                assert "records.write_table" not in agent.instructions
    finally:
        await engine.dispose()


async def test_insert_only_batch_cannot_patch_a_zero_revision_import(catalog_database: str) -> None:
    engine = create_engine(catalog_database)
    owner = principal()
    tables = PostgresProjectTables(engine)
    try:
        await tables.write(owner, "clips", [{"key": "old", "fields": {"frames": 10}}])
        async with engine.begin() as conn:
            name = (
                await conn.execute(
                    text("SELECT tablename FROM pg_tables WHERE schemaname='veetbot_projects'")
                )
            ).scalar_one()
            await conn.execute(text(f'UPDATE veetbot_projects."{name}" SET revision=0'))
        with pytest.raises(ProjectTableError):
            await tables.write(
                owner,
                "clips",
                [
                    {"key": "new", "fields": {"frames": 5}},
                    {"key": "old", "fields": {"frames": 100}, "expected_revision": 0},
                ],
            )
        page = await tables.read(owner, "clips", key=None, after=None, limit=16)
        assert page["rows"] == [{"key": "old", "fields": {"frames": 10}, "revision": 0}]
    finally:
        await engine.dispose()


async def test_insert_only_batch_cannot_replace_a_concurrent_import(catalog_database: str) -> None:
    import asyncio

    from sqlalchemy import event

    engine = create_engine(catalog_database)
    owner = principal()
    tables = PostgresProjectTables(engine)
    reached_insert = asyncio.Event()

    def observe_insert(statement: str, **_: object) -> None:
        if statement.startswith("INSERT INTO veetbot_projects."):
            reached_insert.set()

    try:
        await tables.write(owner, "clips", [{"key": "seed", "fields": {"frames": 1}}])
        async with engine.connect() as conn, conn.begin() as external_import:
            name = (
                await conn.execute(
                    text("SELECT tablename FROM pg_tables WHERE schemaname='veetbot_projects'")
                )
            ).scalar_one()
            await conn.execute(
                text(
                    f'INSERT INTO veetbot_projects."{name}" '
                    "(key, fields, revision, tenant_id, principal_id) "
                    "VALUES ('racing', '{}', 1, :tenant, :owner)"
                ),
                {"tenant": owner.tenant_id, "owner": owner.principal_id},
            )
            event.listen(engine.sync_engine, "before_cursor_execute", observe_insert, named=True)
            async with asyncio.TaskGroup() as group:

                async def conflicting_batch() -> None:
                    with pytest.raises(ProjectTableError):
                        await tables.write(
                            owner,
                            "clips",
                            [
                                {"key": "new", "fields": {"frames": 5}},
                                {"key": "racing", "fields": {"frames": 100}},
                            ],
                        )

                group.create_task(conflicting_batch())
                await asyncio.wait_for(reached_insert.wait(), 10)
                await external_import.commit()
        page = await tables.read(owner, "clips", key=None, after=None, limit=16)
        assert [(row["key"], row["fields"]) for row in page["rows"]] == [
            ("racing", {}),
            ("seed", {"frames": 1}),
        ]
    finally:
        await engine.dispose()


@pytest.mark.parametrize("fault", ["key", "fields", "revision", "owner_default"])
async def test_catalog_preflight_refuses_an_incompatible_import_layout(
    catalog_database: str, fault: str
) -> None:
    from agent_core.adapters.persistence.project_tables import project_catalogs_ready

    engine = create_engine(catalog_database)
    columns = [
        'key text COLLATE "C" PRIMARY KEY',
        "fields jsonb NOT NULL",
        "revision bigint NOT NULL",
        "tenant_id text NOT NULL DEFAULT current_setting('agent_core.tenant_id')",
        "principal_id text NOT NULL DEFAULT current_setting('agent_core.principal_id')",
    ]
    if fault == "key":
        columns[0] = 'key text COLLATE "C" NOT NULL'
    elif fault == "fields":
        columns[1] = "fields text NOT NULL"
    elif fault == "revision":
        columns[2] = "revision integer NOT NULL"
    else:
        columns[4] = "principal_id text NOT NULL"
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text(f"CREATE TABLE veetbot_projects.imported ({', '.join(columns)})")
            )
            await conn.execute(
                text("ALTER TABLE veetbot_projects.imported ENABLE ROW LEVEL SECURITY")
            )
            await conn.execute(
                text("ALTER TABLE veetbot_projects.imported FORCE ROW LEVEL SECURITY")
            )
            await conn.execute(
                text(
                    "CREATE POLICY project_owner ON veetbot_projects.imported USING "
                    "(tenant_id=current_setting('agent_core.tenant_id', true) AND "
                    "principal_id=current_setting('agent_core.principal_id', true))"
                )
            )
            assert not await conn.run_sync(project_catalogs_ready)
    finally:
        await engine.dispose()


async def test_serving_catalog_deadline_withholds_only_the_tools(
    catalog_database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from agent_core.adapters.persistence.project_tables import serving_project_catalogs_ready

    timeout = asyncio.timeout
    monkeypatch.setattr(asyncio, "timeout", lambda _: timeout(0))
    assert not await serving_project_catalogs_ready(catalog_database, principal())


async def test_catalog_preflight_uses_the_serving_roles_effective_grants(
    catalog_database: str,
) -> None:
    from uuid import uuid4

    from agent_core.adapters.persistence.project_tables import project_catalogs_ready

    engine = create_engine(catalog_database)
    role = "catalog_probe_" + uuid4().hex
    try:
        await PostgresProjectTables(engine).write(
            principal(), "clips", [{"key": "one", "fields": {"frames": 10}}]
        )
        async with engine.connect() as conn, conn.begin() as transaction:
            await conn.execute(text(f"CREATE ROLE {role}"))
            await conn.execute(text(f"GRANT USAGE, CREATE ON SCHEMA veetbot_projects TO {role}"))
            await conn.execute(text(f"SET LOCAL ROLE {role}"))
            assert not await conn.run_sync(project_catalogs_ready)
            await conn.execute(text("RESET ROLE"))
            await conn.execute(
                text(
                    "GRANT SELECT, INSERT, UPDATE ON ALL TABLES "
                    f"IN SCHEMA veetbot_projects TO {role}"
                )
            )
            await conn.execute(text(f"SET LOCAL ROLE {role}"))
            assert await conn.run_sync(project_catalogs_ready)
            await transaction.rollback()
    finally:
        await engine.dispose()
