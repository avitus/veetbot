"""Owner chat can save a clip catalog and retrieve it from a fresh conversation."""

import asyncio
import json
import subprocess
import sys
from collections.abc import AsyncIterator
from dataclasses import replace
from uuid import UUID

import pytest
from sqlalchemy import text

from agent_core.adapters.persistence.database import create_engine
from agent_core.adapters.persistence.project_tables import PostgresProjectTables
from agent_core.bootstrap import build
from agent_core.domain.messages import FakeModelScript, ScriptedTurn
from agent_core.ports.project_tables import ProjectTableError
from tests.contract.support import principal
from tests.integration.disposable_database import clone_recall_database
from tests.integration.m2_support import database_settings
from tests.integration.test_records_runtime_postgres_m34 import (
    _calls,
    _client,
    _deferred,
    _names,
    _run_worker,
    _send,
)


@pytest.fixture
async def catalog_database() -> AsyncIterator[str]:
    async with clone_recall_database() as url:
        yield url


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
        _client(app) as client,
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


async def test_catalog_isolation_concurrency_atomicity_and_replay(catalog_database: str) -> None:
    engine = create_engine(catalog_database)
    tables = PostgresProjectTables(engine)
    owner = principal()
    rows = [{"key": f"clip-{i:03}", "fields": {"frames": i, "notes": None}} for i in range(281)]
    try:
        await asyncio.gather(
            tables.write(owner, "clips", rows[:140]), tables.write(owner, "clips", rows[140:])
        )
        assert await tables.write(owner, "clips", rows) == {
            "saved": 281,
            "table": "clips",
            "total_rows": 281,
        }
        page = await tables.read(owner, "clips", key=None, after=None, limit=16)
        assert len(page["rows"]) == 16 and page["next"] == "clip-015"
        more = await tables.read(owner, "clips", key=None, after=page["next"], limit=1)
        assert more["rows"][0]["key"] == "clip-016"
        for other in (
            owner.model_copy(update={"principal_id": "other"}),
            owner.model_copy(update={"tenant_id": "other"}),
        ):
            assert await tables.read(other, None, key=None, after=None, limit=1) == {"tables": []}
            with pytest.raises(ProjectTableError, match="Unknown project table"):
                await tables.read(other, "clips", key="clip-000", after=None, limit=1)
        patch = {"key": "clip-000", "fields": {"notes": "Opening shot"}, "expected_revision": 1}
        await tables.write(owner, "clips", [patch])
        await tables.write(owner, "clips", [patch])
        with pytest.raises(ProjectTableError, match="expected_revision"):
            await tables.write(owner, "clips", [rows[1] | {"key": "new"}, rows[0]])
        saved = await tables.read(owner, "clips", key="clip-000", after=None, limit=1)
        assert saved["rows"] == [
            {"key": "clip-000", "revision": 2, "fields": {"frames": 0, "notes": "Opening shot"}}
        ]
        assert (await tables.read(owner, "clips", key="new", after=None, limit=1))["rows"] == []
        with pytest.raises(ProjectTableError, match="credential"):
            await tables.write(
                owner, "invalid_catalog", [{"key": "a", "fields": {"password": "hidden"}}]
            )
        with pytest.raises(ProjectTableError, match="lowercase table name"):
            await tables.write(owner, "public.sessions", rows[:1])
        assert (await tables.read(owner, None, key=None, after=None, limit=1))["tables"] == [
            "clips"
        ]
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


async def test_outside_content_needs_owner_consent_before_a_new_table(
    catalog_database: str,
) -> None:
    from tests.integration.test_records_runtime_postgres_m34 import _resolve_pending

    script = FakeModelScript(
        turns=[
            _calls(_deferred("records.read_table", {}, "outside-data")),
            _calls(
                _deferred(
                    "records.write_table",
                    {"table": "unrequested", "rows": [{"key": "unused", "fields": {"frames": 1}}]},
                    "proposed-write",
                )
            ),
            ScriptedTurn(text="Nothing saved."),
        ]
    )
    settings = replace(database_settings(), database_url=catalog_database, records_enabled=True)
    async with (
        build(settings=settings, storage="postgres", script=script) as app,
        _client(app) as client,
    ):
        opened = await client.post("/v1/sessions", json={"agent_id": "general", "metadata": {}})
        run = await _send(client, UUID(opened.json()["id"]), "List my project tables.", "read-only")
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


async def test_migration_preserves_preexisting_catalogs_and_refuses_loss(
    catalog_database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATABASE_URL", catalog_database)

    def migrate(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "alembic", *args], capture_output=True, text=True, check=False
        )

    # The authorized initial data import may precede the application release.
    assert migrate("downgrade", "-1").returncode == 0
    engine = create_engine(catalog_database)
    try:
        async with engine.begin() as conn:
            await conn.execute(text("CREATE SCHEMA veetbot_projects"))
        store = PostgresProjectTables(engine)
        await store.write(principal(), "clips", [{"key": "one", "fields": {"frames": 100}}])
        upgraded = migrate("upgrade", "head")
        assert upgraded.returncode == 0, upgraded.stderr
        refused = migrate("downgrade", "-1")
        assert refused.returncode != 0 and "other objects depend on it" in refused.stderr
        row = await store.read(principal(), "clips", key="one", after=None, limit=1)
        assert row["rows"][0]["fields"] == {"frames": 100}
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
        _client(app) as client,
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
