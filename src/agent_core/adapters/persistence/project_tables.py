"""Owner-namespaced physical PostgreSQL relations containing keyed metadata."""

import asyncio
import hashlib
import json
import logging
import re
from typing import Any

from sqlalchemy import Connection, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from agent_core.adapters.persistence.database import create_engine
from agent_core.domain.agents import Principal
from agent_core.domain.hazards import contains_secret_material
from agent_core.ports.project_tables import MAX_BATCH, MAX_PAGE, TABLE_PATTERN, ProjectTableError

_SCHEMA = "veetbot_projects"
_MAX_FIELDS_BYTES = 8192
_FIELD = re.compile(r"[a-z][a-z0-9_]{0,47}")

# PostgreSQL's canonical expression for the policy generated below.
_OWNER_PREDICATE = (
    "((tenant_id = current_setting('agent_core.tenant_id'::text, true)) AND "
    "(principal_id = current_setting('agent_core.principal_id'::text, true)))"
)


def project_catalogs_ready(conn: Connection, owner: Principal | None = None) -> bool:
    """Check the serving role's schema grants and every preserved catalog before activation."""
    return bool(
        conn.scalar(
            text("""
            WITH expected(name, type_oid, default_expr) AS (VALUES
                ('key', 'text'::regtype, NULL::text),
                ('fields', 'jsonb'::regtype, NULL),
                ('revision', 'bigint'::regtype, NULL),
                ('tenant_id', 'text'::regtype, :tenant_default),
                ('principal_id', 'text'::regtype, :principal_default)
            )
            SELECT to_regnamespace('veetbot_projects_parked') IS NULL
               AND coalesce(has_schema_privilege(to_regnamespace(:schema), 'USAGE')
                        AND has_schema_privilege(to_regnamespace(:schema), 'CREATE'), false)
               AND NOT EXISTS (
                   SELECT FROM pg_catalog.pg_class c
                   WHERE c.relnamespace = to_regnamespace(:schema) AND c.relkind IN ('r', 'p')
                     AND starts_with(c.relname::text, :prefix)
                     AND NOT (
                         c.relkind = 'r' AND c.relrowsecurity AND c.relforcerowsecurity
                         AND has_table_privilege(c.oid, 'SELECT')
                         AND has_table_privilege(c.oid, 'INSERT')
                         AND has_table_privilege(c.oid, 'UPDATE')
                         AND c.relpersistence = 'p' AND NOT c.relispartition
                         AND (SELECT count(*) = 5 AND bool_and(
                                    e.name IS NOT NULL AND a.atttypid = e.type_oid
                                    AND a.attnotnull AND a.attgenerated = '' AND a.attidentity = ''
                                    AND (a.attname != 'key' OR
                                         a.attcollation = 'pg_catalog."C"'::regcollation)
                                    AND pg_get_expr(d.adbin, d.adrelid)
                                            IS NOT DISTINCT FROM e.default_expr)
                              FROM pg_attribute a
                              LEFT JOIN expected e ON e.name = a.attname
                              LEFT JOIN pg_attrdef d
                                ON d.adrelid = a.attrelid AND d.adnum = a.attnum
                              WHERE a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped)
                         AND (SELECT count(*) = 1 AND bool_and(
                                    i.indisprimary AND i.indisvalid AND i.indisready
                                    AND i.indimmediate AND i.indnkeyatts = 1
                                    AND a.attname IS NOT DISTINCT FROM 'key')
                              FROM pg_index i LEFT JOIN pg_attribute a
                                ON a.attrelid = c.oid AND a.attnum = i.indkey[0]
                              WHERE i.indrelid = c.oid AND i.indisunique)
                         AND NOT EXISTS (SELECT FROM pg_constraint k WHERE k.conrelid = c.oid
                                         AND k.contype NOT IN ('p', 'n'))
                         AND NOT EXISTS (SELECT FROM pg_trigger t WHERE t.tgrelid = c.oid
                                         AND NOT t.tgisinternal AND t.tgenabled != 'D')
                         AND NOT EXISTS (SELECT FROM pg_rewrite r WHERE r.ev_class = c.oid)
                         AND NOT EXISTS (SELECT FROM pg_inherits h
                                         WHERE h.inhrelid = c.oid OR h.inhparent = c.oid)
                         AND (SELECT count(*) = 1 AND bool_and(
                                    p.polname = 'project_owner' AND p.polcmd = '*'
                                    AND p.polpermissive AND p.polroles = ARRAY[0::oid]
                                    AND pg_get_expr(p.polqual, c.oid)
                                            IS NOT DISTINCT FROM :predicate
                                    AND (p.polwithcheck IS NULL OR
                                         pg_get_expr(p.polwithcheck, c.oid) = :predicate))
                              FROM pg_catalog.pg_policy p WHERE p.polrelid = c.oid)
                     )
               )
        """),
            {
                "schema": _SCHEMA,
                "tenant_default": "current_setting('agent_core.tenant_id'::text)",
                "principal_default": "current_setting('agent_core.principal_id'::text)",
                "predicate": _OWNER_PREDICATE,
                "prefix": _prefix(owner) if owner else "",
            },
        )
    )


async def serving_project_catalogs_ready(database_url: str, owner: Principal | None = None) -> bool:
    """Probe with the configured login before constructing the tool roster."""
    engine = create_engine(database_url)
    try:
        async with asyncio.timeout(30), engine.connect() as conn:
            return await conn.run_sync(project_catalogs_ready, owner)
    except TimeoutError:
        logging.getLogger(__name__).warning("project_catalog_probe_timed_out")
        return False
    except (OSError, SQLAlchemyError) as exc:
        # Only the class: a driver message can carry the database address.
        logging.getLogger(__name__).warning(
            "project_catalog_probe_failed", extra={"error_type": type(exc).__name__}
        )
        return False
    finally:
        await engine.dispose()


def require_project_catalogs(conn: Connection) -> None:
    """Refuse activation on the connection and transaction that will use the catalogs."""
    conn.execute(text("SET LOCAL statement_timeout = '30s'"))
    if not project_catalogs_ready(conn):
        raise ProjectTableError(
            "project catalog preflight failed for the serving database role; "
            "check grants, the keyed table layout and project_owner row policies"
        )


def _prefix(owner: Principal) -> str:
    identity = json.dumps([owner.tenant_id, owner.principal_id]).encode()
    return "p" + hashlib.sha256(identity).hexdigest()[:30] + "_"


def _relation(prefix: str, table: str) -> str:
    if not re.fullmatch(TABLE_PATTERN, table):
        raise ProjectTableError(
            "Use a lowercase table name of up to 30 letters, digits or underscores."
        )
    return f'{_SCHEMA}."{prefix}{table}"'


def _validate_key(key: str) -> None:
    if not 1 <= len(key) <= 160 or "\x00" in key or contains_secret_material(key):
        raise ProjectTableError("Use a stable row key of up to 160 characters without credentials.")


def _validate_fields(fields: dict[str, Any]) -> None:
    encoded = json.dumps(fields, allow_nan=False, ensure_ascii=False)
    if not fields or len(fields) > 64 or len(encoded.encode()) > _MAX_FIELDS_BYTES:
        raise ProjectTableError("Each row holds 1 to 64 fields and at most 8 KiB.")
    for name, value in fields.items():
        if not _FIELD.fullmatch(name) or not isinstance(value, str | int | float | type(None)):
            raise ProjectTableError("Use lowercase field names and scalar JSON values.")
        if "\x00" in str(value) or contains_secret_material(f"{name}={value}"):
            raise ProjectTableError("A metadata field contains a null byte or credential material.")


async def _tables(conn: AsyncConnection, prefix: str) -> list[str]:
    names = await conn.scalars(
        text(
            "SELECT tablename FROM pg_catalog.pg_tables WHERE schemaname = :schema "
            "AND starts_with(tablename::text, :prefix) ORDER BY tablename"
        ),
        {"schema": _SCHEMA, "prefix": prefix},
    )
    return [name[len(prefix) :] for name in names]


async def _identity(conn: AsyncConnection, owner: Principal) -> None:
    await conn.execute(
        text(
            "SELECT set_config('agent_core.tenant_id', :tenant, true), "
            "set_config('agent_core.principal_id', :principal, true)"
        ),
        {"tenant": owner.tenant_id, "principal": owner.principal_id},
    )


async def lock_project_owner(conn: AsyncConnection, owner: Principal) -> None:
    await _identity(conn, owner)
    # Serialize discovery, first creation, quota and revisions for this owner.
    await conn.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:owner, 0))"), {"owner": _prefix(owner)}
    )


async def lookup_project_rows(
    conn: AsyncConnection, owner: Principal, table: str, keys: list[str]
) -> dict[str, dict[str, Any]]:
    """Look up one bounded worker batch by its exact keys in the owner's catalog."""
    if not keys or len(keys) > MAX_BATCH:
        raise ProjectTableError("Choose a bounded batch of row keys.")
    for key in keys:
        _validate_key(key)
    prefix = _prefix(owner)
    relation = _relation(prefix, table)
    await _identity(conn, owner)
    if table not in await _tables(conn, prefix):
        return {}
    rows = await conn.execute(
        text(f"SELECT key, fields FROM {relation} WHERE key = ANY(CAST(:keys AS text[]))"),
        {"keys": keys},
    )
    return {row.key: row.fields for row in rows}


async def write_project_rows(
    conn: AsyncConnection,
    owner: Principal,
    table: str,
    rows: list[dict[str, Any]],
    *,
    from_footage_receiver: bool = False,
) -> dict[str, Any]:
    """Create or patch a catalog within the caller's transaction."""
    prefix = _prefix(owner)
    relation = _relation(prefix, table)
    if not 1 <= len(rows) <= MAX_BATCH or len({r["key"] for r in rows}) != len(rows):
        raise ProjectTableError("Send one batch of up to 300 rows with distinct keys.")
    edit_table = table in {"footage_cuts", "footage_edits"}
    verified_field = "verified_by_paired_mac"
    if edit_table and any(verified_field in row["fields"] for row in rows):
        raise ProjectTableError("Only the footage receiver may mark a verified edit record.")
    seal_edit = edit_table and from_footage_receiver
    if seal_edit:
        rows = [{**row, "fields": {**row["fields"], verified_field: True}} for row in rows]
    for row in rows:
        _validate_key(row["key"])
        _validate_fields(row["fields"])
    await lock_project_owner(conn, owner)
    tables = await _tables(conn, prefix)
    if table not in tables:
        if table == "footage_local_samples" or "footage_local_samples" in tables:
            required = {
                "footage_sources",
                "footage_motion",
                "footage_quality",
                "footage_scenes",
                "footage_edits",
                "footage_cuts",
            }
            if table not in required and len(tables) + len(required.difference(tables)) >= 128:
                raise ProjectTableError(
                    "The remaining project table slots are reserved for the footage catalog."
                )
        if len(tables) >= 128:
            raise ProjectTableError("An owner can keep up to 128 project tables.")
        await conn.execute(
            text(f"""
            CREATE TABLE {relation} (
                key text COLLATE "C" PRIMARY KEY, fields jsonb NOT NULL,
                revision bigint NOT NULL,
                tenant_id text NOT NULL DEFAULT current_setting('agent_core.tenant_id'),
                principal_id text NOT NULL DEFAULT current_setting('agent_core.principal_id')
            )""")
        )
        await conn.execute(text(f"ALTER TABLE {relation} ENABLE ROW LEVEL SECURITY"))
        await conn.execute(text(f"ALTER TABLE {relation} FORCE ROW LEVEL SECURITY"))
        await conn.execute(
            text(f"CREATE POLICY project_owner ON {relation} USING {_OWNER_PREDICATE}")
        )
    patches = {"patches": json.dumps({row["key"]: row["fields"] for row in rows})}
    if seal_edit:
        # A trusted replay attests a legacy row only when every original field matches.
        # Install the marker without changing the revision of the already committed cut.
        await conn.execute(
            text(
                f"UPDATE {relation} AS r SET fields = patch.value "
                "FROM jsonb_each(CAST(:patches AS jsonb)) AS patch "
                "WHERE r.key = patch.key AND r.fields = (patch.value - 'verified_by_paired_mac')"
            ),
            patches,
        )
    # Published edit rows must replay exactly. Owner patches may supply a subset.
    comparison = "=" if seal_edit else "@>"
    current = {
        r.key: r
        for r in await conn.execute(
            text(
                "SELECT r.key, r.fields, r.revision, "
                f"r.fields {comparison} patch.value AS unchanged "
                f"FROM {relation} AS r JOIN jsonb_each(CAST(:patches AS jsonb)) AS patch "
                "ON patch.key = r.key FOR UPDATE OF r"
            ),
            patches,
        )
    }
    changes = []
    for row in rows:
        key, fields = row["key"], row["fields"]
        previous = current.get(key)
        # Compare the incoming fields in PostgreSQL, where JSONB numeric equality
        # includes exponent notation and keeps booleans distinct from numbers.
        if previous and ((from_footage_receiver and not edit_table) or previous.unchanged):
            continue
        if previous:
            if edit_table and previous.fields.get(verified_field) is True:
                raise ProjectTableError(
                    "A verified edit record is read-only. Save a separate note."
                )
            _validate_fields({**previous.fields, **fields})
        revision = previous.revision if previous else 0
        if row.get("expected_revision", 0) != revision:
            raise ProjectTableError(f"Read row {key!r} and send its current expected_revision.")
        if previous is not None and revision < 1:
            raise ProjectTableError(f"Repair the imported revision of row {key!r} before editing.")
        changes.append({"key": key, "fields": fields, "revision": revision + 1})
    count = int(await conn.scalar(text(f"SELECT count(*) FROM {relation}")) or 0)
    count += len(rows) - len(current)
    if count > 50000:
        raise ProjectTableError("A project table can keep up to 50,000 rows.")
    if changes:
        # Revision one is insert-only, even if an independent importer claimed
        # a previously absent key after discovery. Refuse the whole batch on conflict.
        saved = await conn.scalars(
            text(
                f"INSERT INTO {relation} AS stored (key, fields, revision) "
                "SELECT key, fields, revision FROM jsonb_to_recordset(CAST(:batch AS jsonb)) "
                "AS incoming(key text, fields jsonb, revision bigint) "
                "ON CONFLICT (key) DO UPDATE SET fields = stored.fields || excluded.fields, "
                "revision = excluded.revision WHERE excluded.revision > 1 "
                "AND stored.revision = excluded.revision - 1 RETURNING stored.key"
            ),
            {"batch": json.dumps(changes)},
        )
        if len(saved.all()) != len(changes):
            raise ProjectTableError("A row changed during the import. Read its current revision.")
    return {"table": table, "saved": len(rows), "total_rows": count}


class PostgresProjectTables:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def write(
        self, owner: Principal, table: str, rows: list[dict[str, Any]]
    ) -> dict[str, Any]:
        async with self._engine.begin() as conn:
            return await write_project_rows(conn, owner, table, rows)

    async def read(
        self, owner: Principal, table: str | None, *, key: str | None, after: str | None, limit: int
    ) -> dict[str, Any]:
        prefix = _prefix(owner)
        for cursor in (key, after):
            if cursor is not None:
                _validate_key(cursor)
        if not 1 <= limit <= MAX_PAGE or (key is not None and after is not None):
            raise ProjectTableError("Choose a key or a page cursor and a limit from 1 to 16.")
        async with self._engine.begin() as conn:
            await _identity(conn, owner)
            if table is None:
                if key is not None or after is not None:
                    raise ProjectTableError("Choose a table before looking up its rows.")
                return {"tables": await _tables(conn, prefix)}
            relation = _relation(prefix, table)
            if table not in await _tables(conn, prefix):
                raise ProjectTableError(
                    "Unknown project table. Read without a table name to list them."
                )
            predicate = "key = :key" if key is not None else "key > :key"
            result = await conn.execute(
                text(
                    f"SELECT key, fields, revision FROM {relation} "
                    f"WHERE {predicate} ORDER BY key LIMIT :limit"
                ),
                {"key": key if key is not None else after or "", "limit": limit + 1},
            )
            rows = [dict(r) for r in result.mappings()]
        return {
            "table": table,
            "rows": rows[:limit],
            "next": rows[limit - 1]["key"] if len(rows) > limit else None,
        }
