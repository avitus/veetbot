from __future__ import annotations

import asyncio
from logging.config import fileConfig
from os import environ

from alembic import context
from sqlalchemy import Connection, pool, text
from sqlalchemy.ext.asyncio import async_engine_from_config

from agent_core.adapters.persistence.project_tables import require_project_catalogs
from agent_core.adapters.persistence.revision import EXPECTED_REVISION
from agent_core.adapters.persistence.sqlalchemy_models import Base

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

database_url = environ.get("DATABASE_URL")
if database_url:
    config.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    arguments = context.get_x_argument(as_dictionary=True)
    release_check = arguments.get("verify_project_catalogs")
    verify_catalogs = release_check is not None and release_check.strip() == "1"
    if release_check is not None:
        # Older upgrades can contain an autocommit step. Check any imported
        # catalogs before running those migrations as well.
        with connection.begin():
            if connection.scalar(
                text("SELECT to_regnamespace('veetbot_projects_parked') IS NOT NULL")
            ):
                raise RuntimeError("Restore veetbot_projects_parked before promoting a release")
            if verify_catalogs and connection.scalar(
                text("SELECT to_regnamespace('veetbot_projects') IS NOT NULL")
            ):
                require_project_catalogs(connection)
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()
        if release_check is not None and "preserved_only" not in arguments:
            if context.get_context().get_current_heads() != (EXPECTED_REVISION,):
                raise RuntimeError(
                    "Migration did not reach the application's pinned database revision"
                )
            if verify_catalogs:
                require_project_catalogs(connection)


async def run_async_migrations() -> None:
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
