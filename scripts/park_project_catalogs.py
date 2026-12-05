"""Park the admitted project catalog in the database used by the release."""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine


async def park_project_catalogs(engine: AsyncEngine) -> None:
    async with engine.begin() as connection:
        revision = (
            await connection.execute(text("SELECT version_num FROM alembic_version FOR UPDATE"))
        ).scalar_one()
        if revision != "f51e92b047c3":
            raise RuntimeError("Parking requires the project-table database revision")
        await connection.execute(
            text("ALTER SCHEMA veetbot_projects RENAME TO veetbot_projects_parked")
        )
        await connection.execute(text("CREATE SCHEMA veetbot_projects"))
