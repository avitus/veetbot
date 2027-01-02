"""A failed semantic index slice or query preparation leaves an operator trace.

The semantic arm is optional: indexing and query preparation answer a failure
with a typed reason and recall continues sparse (memory-retrieval-and-ranking.md).
The reason alone cannot tell a provider outage from a defect, and the worker
discards it, so each failure also writes one content-free warning naming the
exception class. An admission withdrawal is ordinary control flow and stays quiet.
"""

import logging

import pytest

from agent_core.adapters.determinism import FixedClock
from agent_core.domain.embeddings import EmbeddingRequest, EmbeddingResponse
from agent_core.domain.memory import RecallQuery, Sensitivity
from agent_core.memory.semantic_indexing import SemanticIndexingPass
from agent_core.memory.semantic_queries import SemanticQueryContext, SemanticQueryPreparation
from tests.contract.memory_fixtures import formation_stack, memory, recall_query
from tests.contract.semantic_indexing_cases import INDEX_CONFIG, Provider, worker
from tests.contract.support import NOW, principal

_PROVIDER_DETAIL = "private provider detail"
_CONTEXT = SemanticQueryContext(
    policy_version="policy@1",
    retrieval_policy="retrieval@1",
    surface_id="owner-chat",
    task_sha256="a" * 64,
    sensitivity_floor=Sensitivity.INTERNAL,
)


def _query() -> RecallQuery:
    return recall_query(text="Suggest breakfast options").model_copy(
        update={"candidate_selection": "relevance"}
    )


def _records(caplog: pytest.LogCaptureFixture, message: str) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.message == message]


async def test_a_failed_index_slice_is_logged_without_provider_content(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clock, factory, _service, _retriever = await formation_stack()
    async with factory() as uow:
        await uow.memories.upsert_belief(memory())
    provider = Provider(factory)

    async def fail(request: EmbeddingRequest) -> EmbeddingResponse:
        del request
        raise RuntimeError(_PROVIDER_DETAIL)

    monkeypatch.setattr(provider, "embed", fail)

    with caplog.at_level(logging.WARNING, logger="agent_core.memory.semantic_indexing"):
        result = await worker(factory, provider).run_slice()

    assert result.reason == "provider_failed"
    (record,) = _records(caplog, "semantic_index_slice_failed")
    assert getattr(record, "reason", None) == "provider_failed"
    assert getattr(record, "error", None) == "RuntimeError"
    assert _PROVIDER_DETAIL not in caplog.text


async def test_a_withdrawn_index_admission_is_not_logged_as_a_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    _clock, factory, _service, _retriever = await formation_stack()
    async with factory() as uow:
        await uow.memories.upsert_belief(memory())
    answers = [True]  # Admitted at entry, withdrawn at the first fence.
    indexing = SemanticIndexingPass(
        factory,
        FixedClock(NOW),
        principal(),
        Provider(factory),
        INDEX_CONFIG,
        admitted=lambda: bool(answers and answers.pop()),
    )

    with caplog.at_level(logging.WARNING, logger="agent_core.memory.semantic_indexing"):
        result = await indexing.run_slice()

    assert result.reason == "admission_failed"
    assert _records(caplog, "semantic_index_slice_failed") == []


async def test_a_failed_query_preparation_is_logged_without_provider_content(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock, factory, _service, _retriever = await formation_stack()
    provider = Provider(factory)
    lookup = SemanticQueryPreparation(
        factory,
        clock,
        principal(),
        provider,
        INDEX_CONFIG,
        admitted=lambda: True,
        context=lambda: _CONTEXT,
    )

    async def fail(request: EmbeddingRequest) -> EmbeddingResponse:
        del request
        raise RuntimeError(_PROVIDER_DETAIL)

    monkeypatch.setattr(provider, "embed", fail)

    with caplog.at_level(logging.WARNING, logger="agent_core.memory.semantic_queries"):
        result = await lookup.prepare([_query()])

    assert result.reason == "provider_failed" and result.prepared == 0
    (record,) = _records(caplog, "semantic_query_preparation_failed")
    assert getattr(record, "reason", None) == "provider_failed"
    assert getattr(record, "error", None) == "RuntimeError"
    assert _PROVIDER_DETAIL not in caplog.text
    assert "breakfast" not in caplog.text


async def test_a_withdrawn_query_admission_is_not_logged_as_a_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock, factory, _service, _retriever = await formation_stack()
    lookup = SemanticQueryPreparation(
        factory,
        clock,
        principal(),
        Provider(factory),
        INDEX_CONFIG,
        admitted=lambda: False,
        context=lambda: _CONTEXT,
    )

    with caplog.at_level(logging.WARNING, logger="agent_core.memory.semantic_queries"):
        result = await lookup.prepare([_query()])

    assert result.reason == "admission_failed"
    assert _records(caplog, "semantic_query_preparation_failed") == []
