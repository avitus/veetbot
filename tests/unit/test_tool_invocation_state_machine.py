"""A tool invocation moves only along the documented pipeline.

tool-system.md, "The pipeline": policy evaluates a proposed call (step 6), an
approval pause re-enters policy (step 7), intent is persisted `AUTHORIZED`
(step 8), the claim makes it `RUNNING` (step 9) and the result makes the row
terminal (step 13). A call refused before execution ends `DENIED`. The effect
watermark rewrites a `RUNNING` row in place, which is the one self-edge.
"An outcome is by definition the end of the call", so a terminal row has no
exits. The table is written from that text, not copied from the
implementation, so an edge added or dropped in code fails here.
"""

from __future__ import annotations

import itertools
from uuid import UUID

import pytest

from agent_core.adapters.persistence.memory import InMemoryToolInvocationRepository
from agent_core.domain.errors import ConflictError
from agent_core.domain.policies import RiskLevel, SideEffectClass
from agent_core.domain.tools import ToolInvocation, ToolInvocationStatus
from tests.contract.support import NOW, RUN_ID, SESSION_ID, memory_stack, principal, run

P = ToolInvocationStatus.PROPOSED
A = ToolInvocationStatus.AUTHORIZED
W = ToolInvocationStatus.WAITING_FOR_APPROVAL
R = ToolInvocationStatus.RUNNING
S = ToolInvocationStatus.SUCCEEDED
F = ToolInvocationStatus.FAILED
D = ToolInvocationStatus.DENIED
U = ToolInvocationStatus.UNCERTAIN

DOCUMENTED_EDGES = {
    (P, A),
    (P, W),
    (P, D),
    (A, R),
    (A, W),
    (W, A),
    (W, D),
    (R, R),
    (R, S),
    (R, F),
    (R, U),
}
ALL_PAIRS = list(itertools.product(ToolInvocationStatus, repeat=2))
INVOCATION_ID = UUID(int=91)


async def _stored(
    status: ToolInvocationStatus,
) -> tuple[InMemoryToolInvocationRepository, ToolInvocation]:
    _clock, _sessions, runs, _events = await memory_stack()
    await runs.create(run())
    repository = InMemoryToolInvocationRepository(runs)
    invocation = await repository.create(
        ToolInvocation(
            id=INVOCATION_ID,
            run_id=RUN_ID,
            session_id=SESSION_ID,
            step_number=1,
            call_id="call-1",
            tool_name="math.calculate",
            tool_version="1.0.0",
            side_effect=SideEffectClass.NONE,
            risk=RiskLevel.LOW,
            status=status,
            raw_arguments='{"expression":"1+1"}',
            idempotency_key="state-machine",
            created_at=NOW,
            updated_at=NOW,
        )
    )
    return repository, invocation


@pytest.mark.parametrize(
    ("current", "requested"),
    [pair for pair in ALL_PAIRS if pair in DOCUMENTED_EDGES],
    ids=lambda status: status.value,
)
async def test_documented_edges_are_admitted(
    current: ToolInvocationStatus, requested: ToolInvocationStatus
) -> None:
    repository, invocation = await _stored(current)

    moved = await repository.transition(
        INVOCATION_ID, current, invocation.model_copy(update={"status": requested})
    )

    assert moved.status is requested


@pytest.mark.parametrize(
    ("current", "requested"),
    [pair for pair in ALL_PAIRS if pair not in DOCUMENTED_EDGES],
    ids=lambda status: status.value,
)
async def test_every_other_edge_is_a_conflict(
    current: ToolInvocationStatus, requested: ToolInvocationStatus
) -> None:
    repository, invocation = await _stored(current)

    with pytest.raises(ConflictError, match=f"{current.value}->{requested.value}"):
        await repository.transition(
            INVOCATION_ID, current, invocation.model_copy(update={"status": requested})
        )

    [kept] = await repository.list_for_run(RUN_ID, principal())
    assert kept.status is current


async def test_a_stale_expectation_never_moves_the_row() -> None:
    """Two workers racing for one claim: the loser's compare-and-set is refused."""
    repository, invocation = await _stored(A)
    running = invocation.model_copy(update={"status": R})
    await repository.transition(INVOCATION_ID, A, running)

    with pytest.raises(ConflictError, match="expected AUTHORIZED, found RUNNING"):
        await repository.transition(INVOCATION_ID, A, running)
