"""Edit decisions are exact: a revision either applies whole or is refused.

ADR-0359: the agent revises a named parent with only the requested shot edits,
in source-relative integer frames, on one editing frame rate, and the editor
refuses a plan it cannot render rather than repairing it. These are the pure
rules in `final_cut.plan`; the worker and delivery tests cover the rest.
"""

from __future__ import annotations

from fractions import Fraction
from typing import Any

import pytest
from pydantic import ValidationError

from final_cut.plan import Change, Clip, Shot, revised, timecode_frames, validate

A = "a" * 32
B = "b" * 32
NTSC = Fraction(30000, 1001)


def _shot(first: int, clip: str = A) -> Shot:
    return Shot(clip=clip, first=first, end=first + 10)


def _clip(cid: str = A, *, fps: str = "24", frames: int = 100_000) -> Clip:
    return Clip(
        id=cid,
        name=f"{cid[:4]}.mov",
        fingerprint="f",
        fps=fps,
        frames=frames,
        origin=0,
        width=1920,
        height=1080,
        channels=2,
    )


PARENT = [_shot(0), _shot(100), _shot(200)]


@pytest.mark.parametrize(
    ("changes", "firsts"),
    [
        ([Change(index=0, action="insert", shot=_shot(900))], [900, 0, 100, 200]),
        # Inserting at the length appends; it is the only edit allowed at that index.
        ([Change(index=3, action="insert", shot=_shot(900))], [0, 100, 200, 900]),
        ([Change(index=1, action="remove")], [0, 200]),
        ([Change(index=0, action="move", destination=2)], [100, 200, 0]),
        ([Change(index=2, action="move", destination=0)], [200, 0, 100]),
        ([Change(index=1, action="move", destination=1)], [0, 100, 200]),
        ([Change(index=2, action="replace", shot=_shot(900))], [0, 100, 900]),
        # Each change addresses the timeline the previous change left behind.
        (
            [Change(index=0, action="remove"), Change(index=0, action="remove")],
            [200],
        ),
        (
            [
                Change(index=3, action="insert", shot=_shot(900)),
                Change(index=3, action="move", destination=0),
            ],
            [900, 0, 100, 200],
        ),
    ],
)
def test_a_revision_applies_its_edits_in_order(changes: list[Change], firsts: list[int]) -> None:
    parent = list(PARENT)

    assert [shot.first for shot in revised(parent, changes)] == firsts
    assert parent == PARENT, "the parent version is never edited in place"


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (Change(index=4, action="insert", shot=_shot(900)), "Shot index exceeds the timeline"),
        (Change(index=3, action="remove"), "Shot index exceeds the timeline"),
        (Change(index=3, action="replace", shot=_shot(900)), "Shot index exceeds the timeline"),
        (Change(index=3, action="move", destination=0), "Shot index exceeds the timeline"),
        (Change(index=0, action="move", destination=3), "Destination exceeds the timeline"),
    ],
)
def test_an_edit_outside_the_timeline_is_refused(change: Change, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        revised(list(PARENT), [change])


def test_a_refused_edit_leaves_no_partial_revision() -> None:
    parent = list(PARENT)

    with pytest.raises(ValueError, match="Shot index exceeds the timeline"):
        revised(parent, [Change(index=0, action="remove"), Change(index=9, action="remove")])

    assert parent == PARENT


@pytest.mark.parametrize(
    "fields",
    [
        {"index": 0, "action": "replace"},
        {"index": 0, "action": "insert"},
        {"index": 0, "action": "remove", "shot": _shot(0)},
        {"index": 0, "action": "move"},
        {"index": 0, "action": "move", "destination": 1, "shot": _shot(0)},
        {"index": 0, "action": "remove", "destination": 1},
        {"index": 64, "action": "remove"},
        {"index": -1, "action": "remove"},
        {"index": 0, "action": "duplicate"},
        {"index": 0, "action": "remove", "note": "extra"},
    ],
)
def test_a_change_carries_exactly_what_its_action_needs(fields: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        Change(**fields)


@pytest.mark.parametrize(
    "fields",
    [
        {"first": 10, "end": 10},
        {"first": 11, "end": 10},
        {"first": -1, "end": 10},
        {"first": 0, "end": 10, "fade_in": 6, "fade_out": 5},
        {"first": 0, "end": 10, "gain_db": 6.5},
        {"first": 0, "end": 10, "gain_db": -97.0},
        {"first": 0.0, "end": 10},
        {"first": 0, "end": 100_000_001},
    ],
)
def test_a_shot_is_a_forward_integer_range_with_fades_inside_it(fields: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        Shot(clip=A, **fields)


def test_fades_may_fill_a_shot_exactly() -> None:
    shot = Shot(clip=A, first=0, end=10, fade_in=5, fade_out=5, gain_db=6.0)

    assert shot.fade_in + shot.fade_out == shot.end - shot.first


def test_a_valid_plan_reports_its_single_frame_rate() -> None:
    clips = {A: _clip(A, fps="30000/1001"), B: _clip(B, fps="30000/1001")}

    assert validate([_shot(0, A), _shot(0, B)], clips) == NTSC


@pytest.mark.parametrize(
    ("shots", "clips", "message"),
    [
        ([], {A: _clip()}, "Use one to 64 shots"),
        ([_shot(index * 10) for index in range(65)], {A: _clip()}, "Use one to 64 shots"),
        ([_shot(0, B)], {A: _clip()}, "A clip is missing or a trim exceeds the source"),
        (
            [Shot(clip=A, first=95, end=101)],
            {A: _clip(frames=100)},
            "A clip is missing or a trim exceeds the source",
        ),
        (
            [_shot(0, A), _shot(0, B)],
            {A: _clip(A, fps="24"), B: _clip(B, fps="25")},
            "one editing frame rate per timeline",
        ),
        ([Shot(clip=A, first=0, end=14_401)], {A: _clip()}, "The edit exceeds ten minutes"),
    ],
)
def test_a_plan_the_editor_cannot_render_is_refused(
    shots: list[Shot], clips: dict[str, Clip], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        validate(shots, clips)


def test_the_plan_bounds_are_inclusive() -> None:
    clips = {A: _clip(frames=14_400)}

    # Ten minutes exactly, a trim ending on the last source frame, and 64 shots.
    assert validate([Shot(clip=A, first=0, end=14_400)], clips) == 24
    assert validate([_shot(index * 10) for index in range(64)], clips) == 24


@pytest.mark.parametrize(
    ("label", "fps", "frames"),
    [
        ("00:00:01:00", Fraction(24), 24),
        ("23:59:59:23", Fraction(24), 24 * 86_400 - 1),
        # Drop-frame skips two labels a minute except every tenth minute.
        ("00:00:59;29", NTSC, 1_799),
        ("00:01:00;02", NTSC, 1_800),
        ("00:10:00;00", NTSC, 17_982),
        ("00:01:00;04", Fraction(60000, 1001), 3_600),
        # A non-drop label on an NTSC rate counts at the nominal rate.
        ("00:01:00:00", NTSC, 1_800),
    ],
)
def test_source_timecode_converts_to_frames(label: str, fps: Fraction, frames: int) -> None:
    assert timecode_frames(label, fps) == frames


@pytest.mark.parametrize(
    ("label", "fps", "message"),
    [
        ("1:00:00:00", Fraction(24), "Unsupported source timecode"),
        ("00:00:00.00", Fraction(24), "Unsupported source timecode"),
        ("00:00:00:00 ", Fraction(24), "Unsupported source timecode"),
        ("24:00:00:00", Fraction(24), "Invalid source timecode"),
        ("00:60:00:00", Fraction(24), "Invalid source timecode"),
        ("00:00:60:00", Fraction(24), "Invalid source timecode"),
        ("00:00:00:24", Fraction(24), "Invalid source timecode"),
        ("00:00:00;00", Fraction(24), "Unsupported drop-frame timecode"),
        ("00:01:00;00", NTSC, "dropped frame label"),
        ("00:01:00;01", NTSC, "dropped frame label"),
        ("00:01:00;03", Fraction(60000, 1001), "dropped frame label"),
    ],
)
def test_source_timecode_that_names_no_frame_is_refused(
    label: str, fps: Fraction, message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        timecode_frames(label, fps)
