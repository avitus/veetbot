"""Synthetic subject tracks with known focus transitions and independently sharp backgrounds."""

from fractions import Fraction

import numpy as np
from PIL import Image, ImageFilter

from task_library.video import Samples, Span, analyze


def verify() -> None:
    tile = np.indices((96, 160)).sum(axis=0) // 13 % 2 * 220 + 15
    sharp = tile.astype(np.uint8)
    soft = np.asarray(Image.fromarray(sharp).filter(ImageFilter.GaussianBlur(3)))
    box = (88, 24, 152, 88)
    x, y, r, b = box
    missed = sharp.copy()
    missed[y:b, x:r] = soft[y:b, x:r]
    acquired = soft.copy()
    acquired[y:b, x:r] = sharp[y:b, x:r]
    frames = np.stack([missed] * 6 + [acquired] * 6)
    result = analyze(
        "video.subject_sharpness",
        Samples(frames, 100, 148, Fraction(24), Fraction(6), (box,) * len(frames)),
    )
    assert result == [Span(100, 124, "excluded"), Span(124, 148, "usable")]
    flat = np.full_like(frames, 127)
    assert analyze(
        "video.subject_sharpness", Samples(flat, 100, 148, Fraction(24), Fraction(6))
    ) == [Span(100, 148, "uncertain")]
