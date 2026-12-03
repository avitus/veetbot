"""Track camera motion across separated regions of a video frame."""

import math
from fractions import Fraction

import numpy as np
from PIL import Image

from task_library.video import Samples, Span, append_span


def run(samples: Samples) -> list[Span]:
    frames = samples.frames
    if frames.shape[1:] != (96, 160):
        frames = np.stack(
            [
                np.asarray(Image.fromarray(frame).resize((160, 96), Image.Resampling.BOX))
                for frame in frames
            ]
        )
    fps, hz = samples.fps, samples.hz
    if len(frames) < 2:
        return [Span(samples.first, samples.end, "excluded")]
    # Spatially separated crops limit the influence of a subject moving across the center.
    window = np.outer(np.hanning(64), np.hanning(64))
    tiles = np.stack([frames[:, y : y + 64, x : x + 64] for y in (0, 32) for x in (0, 96)], axis=1)
    spectra = np.fft.rfft2((tiles - tiles.mean(axis=(-1, -2), keepdims=True)) * window)
    cross = spectra[1:] * spectra[:-1].conj()
    corr = np.fft.irfft2(cross / np.maximum(abs(cross), 1e-8), s=(64, 64), axes=(-2, -1))
    flat = corr.reshape((len(frames) - 1, 4, 4096))
    peaks = flat.argmax(axis=2)
    shifts = np.stack((peaks % 64, peaks // 64), axis=2)
    shifts = ((shifts + 32) % 64 - 32) / np.array([160, 96])
    confidence = flat.max(axis=2)
    excluded = []
    last = None
    for i, (vectors, scores) in enumerate(zip(shifts, confidence, strict=True), 1):
        good = vectors[scores >= 0.15]
        displacement = np.median(good, axis=0) if len(good) >= 2 else None
        if displacement is None:
            # Very low texture can be genuinely static. Moving, untrackable frames are uncertain.
            bad = np.abs(frames[i].astype(float) - frames[i - 1]).mean() > 3.0
        else:
            # Speeds are fractions of the image per second. A smooth pan has little acceleration.
            speed = float(hz) * np.linalg.norm(displacement)
            spread = float(hz) * np.median(np.linalg.norm(good - displacement, axis=1))
            jump = 0 if last is None else float(hz) * np.linalg.norm(displacement - last)
            bad = speed > 0.72 or jump > 0.30 or spread > 0.42
        if bad:
            # Leave room on either side of the unstable frame pair for the camera to settle.
            excluded.append(
                (
                    samples.first + math.floor(((i - 1) / hz - Fraction(1, 5)) * fps),
                    samples.first + math.ceil((i / hz + Fraction(1, 5)) * fps),
                )
            )
        last = displacement
    cursor = samples.first
    spans: list[Span] = []
    for first, end in sorted(excluded):
        first, end = max(cursor, first), min(end, samples.end)
        append_span(spans, cursor, first, "usable")
        append_span(spans, first, end, "excluded")
        cursor = max(cursor, end)
    append_span(spans, cursor, samples.end, "usable")
    return spans
