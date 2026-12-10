"""One bounded catalog exchange over the operator's paired SSH connection."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field, StringConstraints

from final_cut.plan import Strict

Table = Literal[
    "footage_sources",
    "footage_motion",
    "footage_quality",
    "footage_local_samples",
    "footage_scenes",
    "footage_edits",
    "footage_cuts",
]
Key = Annotated[str, StringConstraints(pattern="^[a-f0-9]{32,64}$")]
LIMIT = 32


def key(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


class Row(Strict):
    key: Key
    fields: dict[str, str | int | float | bool | None]


class Exchange(Strict):
    table: Table
    compare_samples: bool = Field(default=False, exclude_if=lambda value: not value)
    lookup: Annotated[list[Key], Field(max_length=LIMIT)] = Field(default_factory=list)
    insert: Annotated[list[Row], Field(max_length=LIMIT)] = Field(default_factory=list)


class CatalogSamplesChangedError(Exception):
    def __init__(self, keys: list[str]) -> None:
        super().__init__("Saved local samples changed during confirmation.")
        self.keys = keys


class CatalogRejectedError(Exception):
    pass


class CatalogUnavailableError(Exception):
    pass


def exchange(
    host: str,
    request: Exchange,
    authorize: Callable[[], AbstractContextManager[None]] = contextlib.nullcontext,
) -> dict[str, dict[str, Any]]:
    """Dispatch under the folder grant; wait for the committed reply outside its lock."""
    command = ["ssh", "-T", "-oBatchMode=yes", "-oConnectTimeout=8", "--", host, "footage-catalog"]
    try:
        with tempfile.TemporaryFile() as payload:
            payload.write(request.model_dump_json().encode())
            payload.seek(0)
            with authorize():
                child = subprocess.Popen(
                    command, stdin=payload, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
                )
            with child:
                try:
                    output, _ = child.communicate(timeout=90)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.communicate()
                    raise
                if child.returncode == 76 and request.table == "footage_quality" and request.insert:
                    changed = json.loads(output)
                    submitted = {r.key for r in request.insert}
                    if (
                        not isinstance(changed, list)
                        or not changed
                        or not all(isinstance(k, str) and k in submitted for k in changed)
                    ):
                        raise CatalogUnavailableError("Invalid sample conflict acknowledgement.")
                    raise CatalogSamplesChangedError(changed)
                if child.returncode:
                    raise subprocess.CalledProcessError(child.returncode, command)
        result = json.loads(output)
        if not isinstance(result, dict) or not set(result) <= set(request.lookup):
            raise ValueError("Invalid catalog acknowledgement.")
        return result
    except subprocess.CalledProcessError as exc:
        if exc.returncode not in (75, 255):
            raise CatalogRejectedError from exc
        raise CatalogUnavailableError from exc
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
        raise CatalogUnavailableError from exc


async def receive(raw: bytes) -> dict[str, dict[str, Any]]:
    from agent_core.adapters.persistence.database import create_engine
    from agent_core.adapters.persistence.project_tables import (
        lock_project_owner,
        lookup_project_rows,
        project_catalogs_ready,
        write_project_rows,
    )
    from agent_core.domain.agents import Principal

    request = Exchange.model_validate_json(raw)
    if os.environ.get("AGENT_RECORDS_ENABLED", "").strip() != "1":
        raise ValueError("Enable owner project records before starting the catalog receiver.")
    tenant = os.environ.get("AUTH_TENANT_ID", "").strip()
    principal = os.environ.get("AUTH_PRINCIPAL_ID", "").strip()
    if not tenant or not principal:
        raise ValueError("Configure the project catalog owner on the server.")
    owner = Principal(tenant_id=tenant, principal_id=principal)
    engine = create_engine(os.environ["DATABASE_URL"])
    try:
        async with engine.begin() as conn:
            if not await conn.run_sync(project_catalogs_ready, owner):
                raise ValueError("Project catalogs are unavailable.")
            if request.compare_samples and (
                request.table != "footage_quality" or not request.insert
            ):
                raise ValueError("Sample comparison requires a quality upload.")
            if request.table == "footage_quality" and request.insert:
                # Hold the same transaction lock as owner corrections through the insert.
                await lock_project_owner(conn, owner)
                snapshots = {r.key: r.fields.get("local_sample_hash") for r in request.insert}
                existing = await lookup_project_rows(
                    conn, owner, "footage_quality", list(snapshots)
                )
                missing = {
                    identity: key("local-samples-v1", identity)
                    for identity in snapshots
                    if identity not in existing
                }
                if missing:
                    current = await lookup_project_rows(
                        conn, owner, "footage_local_samples", list(missing.values())
                    )
                    changed = [
                        identity
                        for identity, sample in missing.items()
                        if (sample in current or snapshots[identity] is not None)
                        and key(current.get(sample)) != snapshots[identity]
                    ]
                    if changed:
                        raise CatalogSamplesChangedError(changed)
            if request.insert:
                await write_project_rows(
                    conn,
                    owner,
                    request.table,
                    [r.model_dump() for r in request.insert],
                    from_footage_receiver=True,
                )
            if request.lookup:
                return await lookup_project_rows(conn, owner, request.table, request.lookup)
            return {}
    finally:
        await engine.dispose()


def main() -> None:
    from dotenv import dotenv_values
    from sqlalchemy.exc import InterfaceError, OperationalError

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path)
    args = parser.parse_args()
    if args.env_file:
        settings = dotenv_values(args.env_file, interpolate=False)
        for name in (
            "DATABASE_URL",
            "AGENT_RECORDS_ENABLED",
            "AUTH_TENANT_ID",
            "AUTH_PRINCIPAL_ID",
        ):
            os.environ[name] = settings.get(name) or ""
    raw = sys.stdin.buffer.read(524289)
    if len(raw) > 524288:
        raise SystemExit("Catalog batch exceeds its size limit.")
    try:
        print(json.dumps(asyncio.run(receive(raw))))
    except CatalogSamplesChangedError as exc:
        print(json.dumps(exc.keys))
        sys.exit(76)
    except (InterfaceError, OperationalError, TimeoutError, OSError):
        sys.exit(75)
    except (KeyError, ValueError):
        sys.exit("Invalid footage catalog request or receiver configuration.")


if __name__ == "__main__":
    main()
