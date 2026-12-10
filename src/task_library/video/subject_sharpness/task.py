"""Measure resolved edge detail inside the subject, relative to local contrast."""

from __future__ import annotations

import math
from fractions import Fraction

import numpy as np
from numpy.typing import NDArray

from task_library.video import Box, Samples, Span, State, append_span


def detail(image: NDArray[np.uint8]) -> State:
    if min(image.shape) < 8:
        return "uncertain"
    a = image.astype(np.float32)
    if np.percentile(a, 95) - np.percentile(a, 5) < 16:
        return "uncertain"
    # Compare a one-pixel gradient with the contrast across four pixels at the same edge.
    # A broad defocused transition spreads contrast over many pixels. Use the strongest
    # resolved edges so flat skin or sky around a small subject does not dominate.
    ratios = []
    for plane in (a, a.T):
        near = np.abs(plane[:, 2:-2] - plane[:, 1:-3])
        far = np.abs(plane[:, 4:] - plane[:, :-4])
        mask = far >= max(12.0, float(np.percentile(far, 85)))
        if mask.sum() >= 8:
            ratios.append(float(np.percentile(near[mask] / far[mask], 90)))
    if not ratios:
        return "uncertain"
    score = max(ratios)
    if score >= 0.51:
        return "usable"
    return "excluded" if score <= 0.39 else "uncertain"


def classify(frame: NDArray[np.uint8], face: Box | None) -> State:
    h, w = frame.shape
    if face is not None:
        x, y, right, bottom = face
        # The inner face avoids sharp hair or background along the detection box.
        dx, dy = (right - x) // 8, (bottom - y) // 8
        return detail(frame[y + dy : bottom - dy, x + dx : right - dx])
    center = detail(frame[h // 4 : 3 * h // 4, w // 4 : 3 * w // 4])
    if center == "usable":
        return center
    # With no located subject, a crisp off-centre region may be the intended subject.
    # An untextured centre against sharp scenery remains inconclusive.
    surrounding = [
        detail(frame[y : y + h // 3, x : x + w // 3])
        for y in (h // 8, h - h // 8 - h // 3)
        for x in (w // 8, w - w // 8 - w // 3)
    ]
    if "usable" in surrounding:
        return "uncertain"
    if center == "excluded" or surrounding.count("excluded") >= 3:
        return "excluded"
    return "uncertain"


def run(samples: Samples) -> list[Span]:
    values = [
        classify(frame, samples.faces[i] if samples.faces else None)
        for i, frame in enumerate(samples.frames)
    ]
    return sample_spans(values, samples.first, samples.end, samples.fps, samples.hz)


def sample_spans(
    values: list[State], start: int, stop: int, fps: Fraction, hz: Fraction, *, smooth: bool = True
) -> list[Span]:
    spans: list[Span] = []
    for i, value in enumerate(values):
        if (
            smooth
            and value == "excluded"
            and not (
                (i > 0 and values[i - 1] == value)
                or (i + 1 < len(values) and values[i + 1] == value)
            )
        ):
            value = "uncertain"
        first = start + math.floor(i * fps / hz)
        end = min(stop, start + math.floor((i + 1) * fps / hz))
        append_span(spans, first, end, value)
    return spans
