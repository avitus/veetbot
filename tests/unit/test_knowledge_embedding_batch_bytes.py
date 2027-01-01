"""Knowledge embedding batches respect the request's byte bound as well as its count.

`EmbeddingRequest` admits at most 32 texts and at most 65,536 bytes a call
(one byte a text counted on top of its UTF-8 length), and one knowledge window
may be 4,096 bytes. A document whose windows run long therefore fills the byte
bound before the count, and the batch has to close there: building an
over-bound request fails the ingest with an error no retry can clear
(knowledge-documents.md, "Indexing").
"""

from agent_core.domain.embeddings import EmbeddingRequest, EmbeddingResponse
from agent_core.domain.knowledge import KNOWLEDGE_EMBEDDING_TEXT_BYTES
from agent_core.domain.semantic_memory import EmbeddingSpace
from agent_core.knowledge.embedding import EMBEDDING_BATCH, KnowledgeEmbedder

SPACE = EmbeddingSpace(provider="fixture", model="semantic", revision="v1", dimensions=3)


class _Provider:
    def __init__(self) -> None:
        self.calls: list[EmbeddingRequest] = []

    async def embed(self, request: EmbeddingRequest) -> EmbeddingResponse:
        self.calls.append(request)
        offset = sum(len(call.texts) for call in self.calls[:-1])
        return EmbeddingResponse(
            request_digest=request.digest,
            vectors=tuple((1.0, float(offset + index), 0.0) for index in range(len(request.texts))),
            input_tokens=len(request.texts),
        )


async def test_long_windows_close_a_batch_at_the_byte_bound() -> None:
    provider = _Provider()
    embedder = KnowledgeEmbedder(provider, SPACE)
    # Thirty-two windows of 3,000 bytes are 96,032 counted bytes: one count-sized
    # batch would exceed what a request admits.
    texts = [f"{index:04d} " + "x" * 2995 for index in range(EMBEDDING_BATCH)]

    vectors = await embedder.embed_texts(texts)

    assert len(provider.calls) == 2
    assert [text for call in provider.calls for text in call.texts] == texts
    assert all(call.maximum_tokens <= 65536 for call in provider.calls)
    assert len(vectors) == len(texts)
    # Order is preserved across the byte-closed batches: each vector is the
    # unit-normalized (1, position, 0), so its slope names its position.
    assert [round(vector[1] / vector[0]) for vector in vectors] == list(range(len(texts)))


async def test_full_size_windows_never_build_an_over_bound_request() -> None:
    provider = _Provider()
    embedder = KnowledgeEmbedder(provider, SPACE)
    texts = ["y" * KNOWLEDGE_EMBEDDING_TEXT_BYTES for _ in range(40)]

    vectors = await embedder.embed_texts(texts)

    assert len(vectors) == 40
    assert sum(len(call.texts) for call in provider.calls) == 40
    assert all(call.maximum_tokens <= 65536 for call in provider.calls)


async def test_short_texts_still_fill_a_batch_by_count() -> None:
    provider = _Provider()
    embedder = KnowledgeEmbedder(provider, SPACE)

    await embedder.embed_texts([f"text {index}" for index in range(EMBEDDING_BATCH + 3)])

    assert [len(call.texts) for call in provider.calls] == [EMBEDDING_BATCH, 3]
