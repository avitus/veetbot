"""Private, durable project catalogs keyed by the owner and a stable row ID."""

from typing import Any, Protocol

from agent_core.domain.agents import Principal

TABLE_PATTERN = "^[a-z][a-z0-9_]{0,29}$"
MAX_BATCH = 300
MAX_PAGE = 16


class ProjectTableError(ValueError):
    """A request the owner can correct without changing any stored rows."""


class ProjectTables(Protocol):
    async def write(
        self, owner: Principal, table: str, rows: list[dict[str, Any]]
    ) -> dict[str, Any]: ...

    async def read(
        self, owner: Principal, table: str | None, *, key: str | None, after: str | None, limit: int
    ) -> dict[str, Any]: ...
