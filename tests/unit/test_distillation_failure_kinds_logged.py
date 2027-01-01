"""A consolidation reports the normalized failure classes its extractor fell back on.

adaptive-memory-distillation.md ("Formation decision telemetry"): "Events and
metrics carry counts, versions, and normalized failure classes only". The
extractor's audit already holds those classes (a deterministic fallback that
failed validation, a source erased mid-pass, an episode derivation conflict),
but the stored consolidation run has no column for them, so a consolidation
that used a fallback writes them to the operator log.
"""

import logging

import pytest

from agent_core.domain.agents import Principal
from agent_core.domain.events import EventEnvelope
from agent_core.domain.memory import MemoryCandidate
from agent_core.memory.distillation import DistillationAudit
from agent_core.memory.formation import GovernedMemoryService
from tests.contract.memory_fixtures import formation_stack, user_event
from tests.contract.support import SESSION_ID, principal


class _FallbackExtractor:
    name = "fallback-reporting"

    def __init__(self, failure_kinds: dict[str, str]) -> None:
        self.last_audit = DistillationAudit(provider_calls=0, failure_kinds=failure_kinds)

    async def extract(
        self, events: list[EventEnvelope], *, principal: Principal, scope: str
    ) -> list[MemoryCandidate]:
        del events, principal, scope
        return []


async def _consolidate(
    failure_kinds: dict[str, str], caplog: pytest.LogCaptureFixture
) -> list[logging.LogRecord]:
    clock, factory, baseline, _retriever = await formation_stack()
    await user_event(factory, "I keep a paper notebook for sketches.")
    service = GovernedMemoryService(
        factory, clock, baseline._ids, principal(), extractor=_FallbackExtractor(failure_kinds)
    )
    with caplog.at_level(logging.WARNING, logger="agent_core.memory.formation"):
        await service.run(trigger="session_closed", scope="general", session_id=SESSION_ID)
    return [record for record in caplog.records if record.message == "memory_extraction_fallback"]


async def test_fallback_failure_classes_reach_the_operator_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    kinds = {"deterministic_fallback": "validation", "source_admission": "source_erased"}

    (record,) = await _consolidate(kinds, caplog)

    assert getattr(record, "failure_kinds", None) == kinds
    assert getattr(record, "session_id", None) == str(SESSION_ID)
    assert "notebook" not in caplog.text, "the line carries classes, never source text"


async def test_a_clean_extraction_writes_no_fallback_line(
    caplog: pytest.LogCaptureFixture,
) -> None:
    assert await _consolidate({}, caplog) == []
