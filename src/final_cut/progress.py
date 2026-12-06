"""Human-readable work counts for the Mac job receipt and Activity panel."""

from collections.abc import Callable, Sequence
from contextvars import ContextVar

from final_cut.plan import Shot

# Bound to the receipt only while its reel is running on the queue consumer.
STEP_RECORDER: ContextVar[Callable[[str, str], None] | None] = ContextVar(
    "edit_step_recorder", default=None
)


# Recovery tracks completed work independently of the text and units shown in Activity.
WORK_CHECKPOINT: ContextVar[Callable[[str, str, int], None] | None] = ContextVar(
    "edit_work_checkpoint", default=None
)


def checkpoint(phase: str, scope: str, done: int) -> None:
    record = WORK_CHECKPOINT.get()
    if record is not None:
        record(phase, scope, done)


def completed(title: str, detail: str) -> None:
    record = STEP_RECORDER.get()
    if record is not None:
        record(title, detail)


def quantity(count: int, unit: str) -> str:
    return f"{count} {unit if count == 1 else unit + 's'}"


def shot_counts(shots: Sequence[Shot], unit: str = "shot") -> str:
    return (
        f"{quantity(len(shots), unit)} from {quantity(len({shot.clip for shot in shots}), 'clip')}"
    )
