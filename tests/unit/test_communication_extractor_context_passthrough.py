"""The production extractor wrapper keeps the earlier context a delegate cited.

people-and-relationships.md ("Formation@11 statements ..."): the final stage
may cite bounded earlier owner context, and "Commit rereads original context
and rechecks source suppression, preserving every cited dependency". The
composition root always wraps the owner extractor in
`AttributedCommunicationCandidateExtractor`, so the wrapper has to carry the
delegate's context event ids through to the consolidation that rereads them.
"""

from agent_core.domain.agents import Principal
from agent_core.domain.events import EventEnvelope
from agent_core.domain.memory import MemoryCandidate, MemoryExtractionResult
from agent_core.memory.communication_sources import AttributedCommunicationCandidateExtractor
from tests.contract.support import principal


class _ContextCitingDelegate:
    name = "context-citing"

    async def extract(
        self, events: list[EventEnvelope], *, principal: Principal, scope: str
    ) -> list[MemoryCandidate] | MemoryExtractionResult:
        del events, principal, scope
        return MemoryExtractionResult([], context_event_ids=(3, 5))


async def test_wrapper_preserves_the_delegates_context_event_ids() -> None:
    extractor = AttributedCommunicationCandidateExtractor(_ContextCitingDelegate())

    result = await extractor.extract([], principal=principal(), scope="general")

    assert isinstance(result, MemoryExtractionResult)
    assert result.context_event_ids == (3, 5)
