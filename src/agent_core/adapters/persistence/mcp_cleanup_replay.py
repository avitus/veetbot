"""Replay a reviewed MCP lifecycle test once per matching owner investigation."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from importlib.resources import files

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent_core.domain.agents import Principal
from agent_core.domain.code import CodeCheck, CodeCheckKind, CodeCheckResult
from agent_core.domain.events import ProcessEvent
from agent_core.ports.code import CodeChecker
from agent_core.ports.determinism import Clock, IdFactory
from agent_core.ports.events import ProcessEventRepository

TEST_PATH = "tests/unit/test_mcp_http_cleanup_diagnosis.py"
FIXTURE_NAME = "fixtures/mcp_http_cleanup.py.fixture"
FIXTURE_SHA256 = "aca0851c25b58d0b76eae971a121d52bb785b7a358629417bfaac1e6c361e2a9"

_PENDING = text("""
    SELECT p.id, p.payload->'incident'->>'fingerprint' AS fingerprint
    FROM process_events p
    WHERE p.event_type = 'ops.incident.investigated'
      AND p.payload->>'tenant_id' = :tenant AND p.payload->>'principal_id' = :owner
      AND p.payload->'incident'->>'release_id' = :release
      AND p.payload->'incident'->>'event' = 'mcp_connection_close_failed'
      AND p.payload->'incident'->>'fingerprint' ~ '^[0-9a-f]{64}$'
      AND p.payload->'incident'->'causes' = '["MCPTransportError","CancelledError"]'::jsonb
      AND (coalesce(p.payload->'incident'->'mcp_transports','[]'::jsonb) = '[]'::jsonb
           OR (p.payload->'incident'->'mcp_transports') ? 'http')
      AND NOT EXISTS (
          SELECT 1 FROM process_events r
          WHERE r.derivation_key = 'ops.incident.replay:' || p.id::text
      )
    ORDER BY p.created_at, p.id LIMIT 1
""")


def _verdict(check: CodeCheckResult, fingerprint: str) -> str:
    if check.timed_out:
        return "inconclusive"
    lines = check.output.splitlines()
    if (
        check.passed
        and check.exit_code == 0
        and re.search(r"(?m)^3 passed(?:, \d+ warnings?)? in ", check.output)
    ):
        return "not_reproduced"
    if (
        not check.passed
        and check.exit_code == 1
        and "background cleanup fingerprint: " + fingerprint in lines
        and "cleanup classes: MCPTransportError -> CancelledError" in lines
        and any(
            line.startswith("pre-release cancel callers: anyio.") and ".task_done:" in line
            for line in lines
        )
        and any(
            line.startswith(f"FAILED {TEST_PATH}::test_ready_http_release[http-read-failure]")
            for line in lines
        )
        and re.search(r"(?m)^1 failed, 2 passed(?:, \d+ warnings?)? in ", check.output)
    ):
        return "reproduced"
    return "inconclusive"


async def replay_pending_cleanup(
    sessions: async_sessionmaker[AsyncSession],
    *,
    events_factory: Callable[[AsyncSession], ProcessEventRepository],
    principal: Principal,
    release: str,
    checker: CodeChecker,
    clock: Clock,
    ids: IdFactory,
) -> str:
    """An independent transaction serializes companion ticks and leaves monitor alarms untouched."""
    scope = {"tenant": principal.tenant_id, "owner": principal.principal_id, "release": release}
    async with sessions() as session, session.begin():
        locked = await session.scalar(
            text("select pg_try_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"mcp-cleanup-replay/{principal.tenant_id}/{principal.principal_id}/{release}"},
        )
        if not locked:
            return "busy"
        case = (await session.execute(_PENDING, scope)).one_or_none()
        if case is None:
            return "idle"
        specimen = files("agent_core.observability").joinpath(FIXTURE_NAME).read_bytes()
        if hashlib.sha256(specimen).hexdigest() != FIXTURE_SHA256:
            raise ValueError("The installed MCP cleanup specimen differs from its reviewed digest")
        check = await checker.run(
            tenant_id=principal.tenant_id,
            run_id=case.id,
            lease_epoch=0,
            files={TEST_PATH: specimen.decode("utf-8")},
            check=CodeCheck(kind=CodeCheckKind.PYTEST, targets=(TEST_PATH,)),
        )
        verdict = _verdict(check, case.fingerprint)
        await events_factory(session).append(
            ProcessEvent(
                id=ids.new_id(),
                created_at=clock.now(),
                actor_type="operator",
                actor_id=principal.principal_id,
                event_type="ops.incident.replayed",
                derivation_key=f"ops.incident.replay:{case.id}",
                payload={
                    "tenant_id": principal.tenant_id,
                    "principal_id": principal.principal_id,
                    "verdict": verdict,
                    "release_id": release,
                    "fingerprint": case.fingerprint,
                    "test_sha256": FIXTURE_SHA256,
                },
            )
        )
        return verdict
