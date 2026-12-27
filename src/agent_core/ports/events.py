"""Append-only event repository port."""

from __future__ import annotations

import builtins
from collections.abc import Sequence
from datetime import datetime
from typing import Any, Protocol
from uuid import UUID

from agent_core.domain.agents import Principal
from agent_core.domain.events import EventEnvelope, NewEvent, ProcessEvent
from agent_core.domain.memory import Sensitivity
from agent_core.domain.memory_sources import OwnerSourceExcerpt
from agent_core.domain.persistence import ProjectionCursor, WorkerLease


class EventRepository(Protocol):
    async def dreaming_cutover_event_id(self) -> int:
        """Fence event insertion before acquiring the owner/People guards."""
        ...

    async def memory_source(
        self,
        session_id: UUID,
        sequence: int,
        principal: Principal,
        *,
        surface_id: str,
        ceiling: Sensitivity,
    ) -> OwnerSourceExcerpt | None:
        """Read one ingestion-admitted source; missing authority or a fence withholds it."""
        ...

    async def list_window(
        self,
        principal: Principal,
        *,
        session_ids: Sequence[UUID],
        since: datetime,
        until: datetime,
        after: tuple[datetime, int] | None = None,
        limit: int = 256,
    ) -> list[EventEnvelope]:
        """Read owned sessions ordered by (created_at, globally unique event ID).

        ``after`` holds that same pair, never the session-local sequence.
        """
        ...

    async def append(
        self, event: NewEvent, *, lease: WorkerLease | None = None
    ) -> EventEnvelope: ...

    async def list_after(
        self,
        session_id: UUID,
        sequence: int,
        principal: Principal,
        *,
        run_id: UUID | None = None,
        created_at_or_after: datetime | None = None,
        created_before: datetime | None = None,
        limit: int | None = None,
    ) -> list[EventEnvelope]: ...

    async def latest_before(
        self,
        session_id: UUID,
        sequence: int,
        event_type: str,
        principal: Principal,
        *,
        run_id: UUID | None = None,
    ) -> EventEnvelope | None:
        """Return the newest matching event below the cursor, optionally within one run."""
        ...

    async def list_conversation_after(
        self,
        session_id: UUID,
        sequence: int,
        principal: Principal,
        *,
        limit: int,
    ) -> list[EventEnvelope]: ...

    async def existing_sequences(
        self,
        session_id: UUID,
        sequences: set[int],
        principal: Principal,
        *,
        require_unerased: bool = False,
    ) -> set[int]:
        """Resolve session-local references, optionally requiring retained source content."""
        ...

    async def get_by_derivation(
        self, derivation_key: str, principal: Principal
    ) -> EventEnvelope | None: ...


class ProcessEventRepository(Protocol):
    async def append(self, event: ProcessEvent) -> ProcessEvent: ...

    async def get_by_derivation(self, derivation_key: str) -> ProcessEvent | None: ...

    async def list(self, event_type: str | None = None) -> list[ProcessEvent]: ...

    async def unfinished(
        self, principal: Principal, event_type: str
    ) -> builtins.list[ProcessEvent]: ...

    async def list_filtered(
        self,
        *,
        tenant_id: str,
        principal_id: str,
        session_id: UUID | None,
        event_types: frozenset[str],
        limit: int,
    ) -> builtins.list[ProcessEvent]: ...


class Upcaster(Protocol):
    event_type: str
    from_version: int
    to_version: int

    def upcast(self, payload: dict[str, Any]) -> dict[str, Any]: ...


class Projection(Protocol):
    name: str
    builder_version: str

    async def apply(
        self, events: Sequence[EventEnvelope], cursor: ProjectionCursor
    ) -> ProjectionCursor: ...

    async def rebuild(self, scope: str) -> ProjectionCursor: ...
