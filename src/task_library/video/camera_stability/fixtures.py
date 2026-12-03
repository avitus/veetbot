"""A measurable camera jolt followed by a steady ending."""

from fractions import Fraction

import numpy as np

from task_library.video import Samples, analyze


def verify() -> None:
    still = np.random.default_rng(12).integers(0, 256, (96, 160), dtype=np.uint8)
    frames = np.stack(
        [np.roll(still, 8 if i % 2 else -8, axis=1) if i < 15 else still for i in range(50)]
    )
    result = analyze("video.camera_stability", Samples(frames, 50, 100, Fraction(20), Fraction(20)))
    assert result[0].state == "excluded"
    assert result[-1].state == "usable" and 65 <= result[-1].first <= 72
    flat = np.zeros((8, 96, 160), dtype=np.uint8)
    flat[::2] = 40
    unknown = analyze("video.camera_stability", Samples(flat, 0, 8, Fraction(20), Fraction(20)))
    assert len(unknown) == 1 and unknown[0].state == "uncertain"
