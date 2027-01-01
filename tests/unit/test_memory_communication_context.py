"""The communication wrapper keeps what the extractor it wraps reports.

people-and-relationships.md ("Formation@11 statements preserve the ...
referent"): the final stage may cite earlier owner context alongside a current
observation, and commit rereads that context. The owner extractor names the
context it offered on its result; composition always wraps that extractor in
`AttributedCommunicationCandidateExtractor`, so a wrapper that rebuilds the
result without the field leaves the service unable to admit the earlier
message and the belief is refused.
"""

from __future__ import annotations

import json

from agent_core.adapters.models.fake import FakeModelProvider
from agent_core.domain.agents import Principal
from agent_core.domain.events import EventEnvelope
from agent_core.domain.memory import (
    MemoryCandidate,
    MemoryExtractionResult,
    ProviderExtractionFailure,
)
from agent_core.domain.messages import FakeModelScript, ResolvedModel, ScriptedTurn
from agent_core.memory.communication_sources import AttributedCommunicationCandidateExtractor
from agent_core.memory.formation import GovernedMemoryService
from agent_core.memory.people_owner_formation import OwnerPeopleCandidateExtractor
from tests.contract.memory_fixtures import session_events, user_event
from tests.contract.support import SESSION_ID, ids, memory_uow_factory, principal


async def test_wrapped_result_keeps_context_failure_and_interactions() -> None:
    failure = ProviderExtractionFailure(
        error_class="ModelProtocolError", failure_kind="protocol", retryable=True
    )

    class Delegate:
        name = "delegate"

        async def extract(
            self, events: list[EventEnvelope], *, principal: Principal, scope: str
        ) -> list[MemoryCandidate] | MemoryExtractionResult:
            del events, principal, scope
            return MemoryExtractionResult([], provider_failure=failure, context_event_ids=[3, 5])

    _clock, factory = await memory_uow_factory()
    await user_event(factory, "Setting a timer now takes almost 18 seconds.")

    result = await AttributedCommunicationCandidateExtractor(Delegate()).extract(
        await session_events(factory), principal=principal(), scope="user"
    )

    assert isinstance(result, MemoryExtractionResult)
    assert result.context_event_ids == (3, 5)
    assert result.provider_failure is failure
    assert result.people_interactions == []


async def test_composed_owner_extractor_forms_a_belief_citing_earlier_context() -> None:
    """The extractor as composition wraps it, across an ordinary watermark."""
    clock, factory = await memory_uow_factory()
    context = "What do you think of the new Aurora assistant?"
    observation = "Setting a timer now takes almost 18 seconds."
    first = await user_event(factory, context)
    current = await user_event(factory, observation)
    statement = "User reports that Aurora takes almost 18 seconds to set a timer."
    responses = [
        {
            "episodes": [
                {
                    "narrative": f"[e:{current}] {observation}",
                    "subjects": [],
                    "source_event_ids": [current],
                }
            ]
        },
        {"predictions": []},
        {
            "candidates": [
                {
                    "subject": "Aurora timer delay",
                    "statement": statement,
                    "source_event_ids": [first, current],
                    "sensitivity_guess": "internal",
                    "claim_kind": "recurring_state",
                    "derivation": "direct",
                    "polarity": "assert",
                    "people": None,
                    "context_anchors": [{"source_event_id": first, "text": "Aurora"}],
                    "evidence_spans": [
                        {"source_event_id": first, "text": context},
                        {"source_event_id": current, "text": observation},
                    ],
                }
            ],
            "interactions": [],
            "coverage": [
                {
                    "coverage_unit_id": f"{current}:1",
                    "decision": "formed",
                    "candidate_indexes": [0],
                    "prediction_indexes": [],
                }
            ],
        },
    ]
    provider = FakeModelProvider(
        FakeModelScript(turns=[ScriptedTurn(text=json.dumps(reply)) for reply in responses]), clock
    )
    extractor = AttributedCommunicationCandidateExtractor(
        OwnerPeopleCandidateExtractor(
            provider=provider,
            resolved_model=ResolvedModel(
                provider="fake", model="scripted", resolved_at=clock.now()
            ),
            uow_factory=factory,
            clock=clock,
            ids=ids(),
        )
    )
    service = GovernedMemoryService(
        factory,
        clock,
        ids(),
        principal(),
        extractor=extractor,
        policy_version="formation@11",
        people_enabled=True,
    )

    result = await service.run(
        trigger="idle", scope="user", session_id=SESSION_ID, since_watermark=first
    )

    assert len(provider.requests) == 3
    assert [belief.statement for belief in result.beliefs] == [statement]
    assert result.beliefs[0].source_event_ids == [first, current]
