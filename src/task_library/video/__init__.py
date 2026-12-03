"""Video task ABI 1. Positions use source-relative frames and exclusive ends."""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from typing import Literal

import numpy as np
from numpy.typing import NDArray

from task_library import lookup

Box = tuple[int, int, int, int]
State = Literal["usable", "excluded", "uncertain"]


@dataclass(frozen=True)
class Samples:
    frames: NDArray[np.uint8]
    first: int
    end: int
    fps: Fraction
    hz: Fraction
    faces: tuple[Box | None, ...] = ()


@dataclass(frozen=True)
class Span:
    first: int
    end: int
    state: State


def append_span(spans: list[Span], first: int, end: int, state: State) -> None:
    if end <= first:
        return
    if spans and spans[-1].end == first and spans[-1].state == state:
        spans[-1] = Span(spans[-1].first, end, state)
    else:
        spans.append(Span(first, end, state))


def analyze(name: str, samples: Samples) -> list[Span]:
    task = lookup(name)
    if task.inputs != "video.gray8.v1":
        raise ValueError("Task does not accept sampled video.")
    return checked_spans(task.run(samples), samples.first, samples.end)


def checked_spans(spans: list[Span], first: int, end: int) -> list[Span]:
    """Check that an analyzer or a persisted report covers the requested source exactly."""
    cursor = first
    if not isinstance(spans, list):
        raise ValueError("Invalid video task output.")
    for span in spans:
        if (
            not isinstance(span, Span)
            or span.state not in {"usable", "uncertain", "excluded"}
            or type(span.first) is not int
            or type(span.end) is not int
            or span.first != cursor
            or not cursor < span.end <= end
        ):
            raise ValueError("Invalid video task interval.")
        cursor = span.end
    if cursor != end:
        raise ValueError("Incomplete video task output.")
    return spans
