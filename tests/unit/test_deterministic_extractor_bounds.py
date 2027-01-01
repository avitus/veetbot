"""One over-long clause must not cost the deterministic extractor its valid siblings.

adaptive-memory-distillation.md (gate 6): "an invalid candidate is rejected and
counted without discarding valid siblings". The deterministic extractor is the
fallback behind every provider stage, and for the frozen deterministic policies
it is the whole extraction, so a candidate whose rendering exceeds the
`MemoryCandidate` bounds is dropped on its own.
"""

import logging
from datetime import UTC, datetime
from uuid import UUID

import pytest

from agent_core.domain.events import EventEnvelope
from agent_core.domain.memory import MEMORY_SUBJECT_MAX_LENGTH
from agent_core.memory.formation import (
    DeterministicCandidateExtractor,
    HighRecallCandidateExtractor,
)
from tests.contract.support import PRINCIPAL_ID, principal

_SESSION = UUID(int=20)
_NOW = datetime(2026, 7, 25, 13, 3, tzinfo=UTC)
# Words without a clause boundary, so the whole run stays one clause.
_LONG_OBJECT = " ".join(["quartz"] * 200)
_LONG_VALUE = " ".join(["brief"] * 1500)


def _message(sequence: int, text: str) -> EventEnvelope:
    return EventEnvelope(
        id=sequence,
        session_id=_SESSION,
        run_id=None,
        sequence=sequence,
        event_type="user.message.created",
        payload_schema_version=1,
        actor_type="principal",
        actor_id=PRINCIPAL_ID,
        payload={"content": text},
        trace_id=None,
        created_at=_NOW,
    )


@pytest.mark.parametrize(
    "oversized",
    [
        pytest.param(f"I own {_LONG_OBJECT}", id="subject_over_bound"),
        pytest.param(f"I prefer {_LONG_VALUE}", id="statement_over_bound"),
        pytest.param(f"Remember that {_LONG_VALUE}", id="remembered_statement_over_bound"),
    ],
)
async def test_an_oversized_clause_is_dropped_and_its_siblings_form(
    oversized: str, caplog: pytest.LogCaptureFixture
) -> None:
    assert len(_LONG_OBJECT) > MEMORY_SUBJECT_MAX_LENGTH
    assert len(_LONG_VALUE) > 8192
    events = [_message(1, "I prefer tea"), _message(2, oversized), _message(3, "I live in Lisbon")]

    with caplog.at_level(logging.WARNING, logger="agent_core.memory.formation"):
        candidates = await DeterministicCandidateExtractor().extract(
            events, principal=principal(), scope="general"
        )

    assert [candidate.statement for candidate in candidates] == [
        "User prefers tea.",
        "User lives in Lisbon.",
    ]
    dropped = [
        record for record in caplog.records if record.message == "memory_candidate_out_of_bounds"
    ]
    assert len(dropped) == 1, "the dropped candidate is recorded for operators"
    assert getattr(dropped[0], "source_event_id", None) == 2
    # Content-free: the operator line names the event, never the user's words.
    assert "quartz" not in dropped[0].getMessage() and "brief" not in dropped[0].getMessage()


async def test_the_high_recall_fallback_keeps_siblings_of_an_oversized_clause() -> None:
    events = [_message(1, "I prefer tea"), _message(2, f"I own {_LONG_OBJECT}")]

    candidates = await HighRecallCandidateExtractor().extract(
        events, principal=principal(), scope="general"
    )

    assert "User prefers tea." in [candidate.statement for candidate in candidates]


async def test_an_oversized_relationship_value_still_records_the_relationship() -> None:
    # The named form cannot be rendered within bounds; the bounded mention can.
    events = [_message(1, f"My daughter is {_LONG_VALUE.replace('brief', 'Brief')}")]

    candidates = await DeterministicCandidateExtractor().extract(
        events, principal=principal(), scope="general"
    )

    assert [candidate.statement for candidate in candidates] == ["User has at least one daughter."]
