"""Isolated retrieval experiment. Applied to eligible ranked beliefs before packing."""

import re
from collections.abc import Sequence
from uuid import UUID

from agent_core.domain.memory import RecalledBelief


def same_payload(left: RecalledBelief, right: RecalledBelief) -> bool:
    """Only subject labels may differ before a shared, substantial verbatim suffix."""

    def words(text: str) -> list[str]:
        return re.findall(r"\w+|[^\w\s]", text.casefold())

    a, b = words(left.statement), words(right.statement)
    shared = 0
    for x, y in zip(reversed(a), reversed(b), strict=False):
        if x != y:
            break
        shared += 1
    if shared < 4 or 2 * shared < max(len(a), len(b)):
        return False
    a = a[: len(a) - shared]
    b = b[: len(b) - shared]
    common = 0
    for x, y in zip(a, b, strict=False):
        if x != y:
            break
        common += 1

    def is_label_span(span: list[str], subject: str) -> bool:
        label = words(subject)
        return any(label[i : i + len(span)] == span for i in range(len(label) + 1))

    return is_label_span(a[common:], left.subject) and is_label_span(b[common:], right.subject)


def diversify(
    rows: list[RecalledBelief], *, budget: int, dense_ids: Sequence[UUID]
) -> list[RecalledBelief]:
    if budget < 3 or len(rows) <= budget or not dense_ids:
        return rows
    window = rows[:budget]
    last = window[-1]
    if any(row.blocked or row.conflict_with for row in window):
        return rows
    if not all(same_payload(last, row) for row in window[:-1]):
        return rows

    # A complete list that fits in the window keeps every named subject.
    overflow = rows[budget:]
    repeated = {row.belief_id for row in overflow if same_payload(last, row)}
    if not repeated:
        return rows
    positions = {row.belief_id: i for i, row in enumerate(overflow, budget)}
    for key in dense_ids:
        if key not in positions or key in repeated:
            continue
        offset = positions[key]
        candidate = rows[offset]
        if candidate.review_reason is not None or candidate.blocked or candidate.conflict_with:
            continue
        return [*rows[: budget - 1], candidate, *rows[budget - 1 : offset], *rows[offset + 1 :]]
    return rows
