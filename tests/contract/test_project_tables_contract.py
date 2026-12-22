"""Project catalog behavior shared by adapters and exercised on real PostgreSQL."""

import asyncio
from unittest.mock import create_autospec

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from agent_core.adapters.persistence.project_tables import PostgresProjectTables
from agent_core.ports.project_tables import ProjectTableError, ProjectTables
from tests.contract.support import principal


async def assert_project_tables_contract(tables: ProjectTables) -> None:
    owner = principal()
    rows = [{"key": f"clip-{i:03}", "fields": {"frames": i, "notes": None}} for i in range(281)]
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
    assert (await tables.read(owner, None, key=None, after=None, limit=1))["tables"] == ["clips"]


@pytest.mark.parametrize(
    ("key", "after", "limit"), [(None, None, 0), (None, None, 17), ("a", "b", 1)]
)
async def test_postgres_rejects_invalid_page_before_reading_storage(
    key: str | None, after: str | None, limit: int
) -> None:
    engine = create_autospec(AsyncEngine, instance=True)
    tables: ProjectTables = PostgresProjectTables(engine)
    with pytest.raises(ProjectTableError, match="Choose a key or a page cursor"):
        await tables.read(principal(), "clips", key=key, after=after, limit=limit)
    engine.begin.assert_not_called()
