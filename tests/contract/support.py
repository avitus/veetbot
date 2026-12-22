"""Shared domain factories for port contract suites."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from uuid import UUID

import yaml

from agent_core.adapters.determinism import FixedClock, SequenceIdFactory
from agent_core.adapters.persistence.memory import (
    InMemoryAgentRepository,
    InMemoryEventRepository,
    InMemoryRunRepository,
    InMemorySessionRepository,
    InMemoryToolInvocationRepository,
)
from agent_core.adapters.persistence.unit_of_work import MemoryUnitOfWorkFactory
from agent_core.bootstrap import _memory_uow_repositories
from agent_core.config import PACKAGE_ROOT
from agent_core.domain.agents import AgentSpec, Principal
from agent_core.domain.policies import ExecutionTarget, TrustLevel
from agent_core.domain.runs import Run, RunLimits, RunStatus
from agent_core.domain.sessions import Session, SessionStatus
from agent_core.domain.tools import ToolExecutionContext

NOW = datetime(2026, 7, 25, 13, 3, 11, 482913, tzinfo=UTC)
TENANT = "tenant-a"
PRINCIPAL_ID = "principal-a"
AGENT_ID = UUID("00000000-0000-0000-0000-000000000010")
SESSION_ID = UUID("00000000-0000-0000-0000-000000000020")
RUN_ID = UUID("00000000-0000-0000-0000-000000000030")

# The device timeout is an operator knob rather than a module constant, so a
# test that asserts the shipped default reads the shipped document.
_RUNTIME_LIMITS = cast(
    dict[str, Any],
    yaml.safe_load((PACKAGE_ROOT / "runtime/limits.yaml").read_text(encoding="utf-8")),
)
SHIPPED_DEVICE_LIMITS: dict[str, Any] = _RUNTIME_LIMITS["device"]
SHIPPED_INVOCATION_TIMEOUT_SECONDS = int(SHIPPED_DEVICE_LIMITS["invocation_timeout_seconds"])


def principal() -> Principal:
    return Principal(
        tenant_id=TENANT,
        principal_id=PRINCIPAL_ID,
        roles={"user"},
        scopes=set(),
    )


def agent(*, max_steps: int = 4) -> AgentSpec:
    return AgentSpec(
        id=AGENT_ID,
        version="1.0.0",
        name="contract agent",
        instructions="Be deterministic.",
        model_policy="fake",
        enabled_tools=["math.calculate", "system.current_time"],
        policy_profile="default",
        limits=RunLimits(max_steps=max_steps, max_model_calls=4, max_tool_calls=4),
    )


def session() -> Session:
    return Session(
        id=SESSION_ID,
        tenant_id=TENANT,
        principal_id=PRINCIPAL_ID,
        agent_id=AGENT_ID,
        agent_version="1.0.0",
        status=SessionStatus.ACTIVE,
        created_at=NOW,
        updated_at=NOW,
    )


def run(*, status: RunStatus = RunStatus.QUEUED, max_steps: int = 4) -> Run:
    return Run(
        id=RUN_ID,
        session_id=SESSION_ID,
        tenant_id=TENANT,
        agent_id=AGENT_ID,
        agent_version="1.0.0",
        status=status,
        limits=RunLimits(max_steps=max_steps, max_model_calls=4, max_tool_calls=4),
        scheduled_for=NOW,
        created_at=NOW,
        updated_at=NOW,
    )


async def memory_stack() -> tuple[
    FixedClock,
    InMemorySessionRepository,
    InMemoryRunRepository,
    InMemoryEventRepository,
]:
    clock = FixedClock(NOW)
    sessions = InMemorySessionRepository()
    runs = InMemoryRunRepository(sessions, clock)
    events = InMemoryEventRepository(sessions, clock)
    await sessions.create(session())
    return clock, sessions, runs, events


async def memory_uow_factory() -> tuple[FixedClock, MemoryUnitOfWorkFactory]:
    """Build the shared in-memory unit of work used by contract suites."""

    clock, sessions, runs, events = await memory_stack()
    return (
        clock,
        MemoryUnitOfWorkFactory(
            _memory_uow_repositories(
                agents=InMemoryAgentRepository(),
                sessions=sessions,
                runs=runs,
                events=events,
                invocations=InMemoryToolInvocationRepository(runs),
                clock=clock,
            )
        ),
    )


class NeverCancelled:
    reason = None

    def raise_if_cancelled(self) -> None:
        return

    async def wait(self) -> object:
        raise RuntimeError("never-cancelled token cannot finish wait()")


async def no_effect() -> None:
    return


def tool_context() -> ToolExecutionContext:
    return ToolExecutionContext(
        invocation_id=UUID(int=70),
        call_id="call-contract",
        run_id=RUN_ID,
        session_id=SESSION_ID,
        tenant_id=TENANT,
        principal=principal(),
        step_number=1,
        attempt_number=1,
        lease_epoch=0,
        idempotency_key="contract-key",
        deadline_at=NOW,
        timeout_seconds=2,
        maximum_output_bytes=4096,
        target=ExecutionTarget(kind="in_process", isolated=False, network_enabled=False),
        workspace=None,
        artifacts=object(),
        credentials=object(),
        bridge_dispatch=None,
        working_state={},
        origin_trust=TrustLevel.USER,
        cancellation=NeverCancelled(),
        mark_effect_sent=no_effect,
    )


def ids() -> SequenceIdFactory:
    return SequenceIdFactory()


def networked_sandbox(tmp_path: Path) -> Path:
    """Operator configuration that lets the sandbox reach one public host."""
    document = tmp_path / "configuration" / "sandbox" / "limits.yaml"
    document.parent.mkdir(parents=True)
    document.write_text(
        "egress:\n  mode: allowlist\n  destinations:\n    - {host: example.com, ports: [443]}\n"
    )
    return document.parents[1]
