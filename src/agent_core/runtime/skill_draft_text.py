"""Hold a generated skill command until its complete package can be checked."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable

from agent_core.domain.errors import SkillValidationError
from agent_core.domain.skills import SkillPin
from agent_core.ports.persistence import UnitOfWorkFactory
from agent_core.ports.skills import update_base_problem

type PrepareDraft = Callable[[str, int | None, str], Awaitable[str]]

_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})([^\r\n]*)\r?\n?")
_COMMAND = re.compile(
    r"[ \t]*/skill[ \t]+(create|update)[ \t]+(\S+)(?:[ \t]+([1-9][0-9]{0,9}))?[ \t]*"
)


def draft_header(line: str) -> tuple[str, int | None] | None:
    match = _COMMAND.fullmatch(line.rstrip("\r\n"))
    if not match:
        return None
    operation, name, digits = match.groups()
    if (operation == "update") != (digits is not None):
        return None
    revision = int(digits) if digits else None
    if revision is not None and revision > 2**31 - 1:
        return None
    return name, revision


def draft_preparer(
    prepare: Callable[[str, str], str] | None,
    uow_factory: UnitOfWorkFactory,
    tenant_id: str,
    pins: tuple[SkillPin, ...],
) -> PrepareDraft | None:
    if prepare is None:
        return None

    pinned = {pin.name: pin.revision for pin in pins}
    # The live stream and its terminal message must use the same answer for this attempt.
    problems: dict[str, str | None] = {}

    async def review(name: str, revision: int | None, markdown: str) -> str:
        if revision is not None:
            if pinned.get(name) != revision:
                raise SkillValidationError(
                    "draft.revision",
                    f"The draft must use the revision of {name} pinned in this chat. "
                    "Open a new general chat and request the update again.",
                )
            if name not in problems:
                problems[name] = await update_base_problem(uow_factory, tenant_id, name, revision)
            if problem := problems[name]:
                raise SkillValidationError("draft.revision", problem)
        return prepare(name, markdown)

    return review


class SkillDraftText:
    def __init__(self, prepare: PrepareDraft) -> None:
        self.prepare = prepare
        self.fence = ""
        self.header = ""
        self.name = ""
        self.revision: int | None = None
        self.body: list[str] = []
        self.pending = ""
        self.mid_line = False

    def _emit(self, text: str) -> str:
        if self.header:
            self.body.append(text)
            return ""
        return text

    async def _review(self) -> str:
        try:
            return self.header + await self.prepare(self.name, self.revision, "".join(self.body))
        except SkillValidationError as exc:
            if exc.rule == "draft.revision":
                return f"{exc}\n"
            return f"The draft needs a revision before review ({exc}).\n"
        finally:
            self.header = ""
            self.body.clear()

    async def _line(self, line: str) -> str:
        marker = _FENCE.fullmatch(line)
        if marker:
            fence, info = marker.groups()
            if self.fence and fence.startswith(self.fence) and not info.strip():
                self.fence = ""
                return (await self._review() if self.header else "") + line
            valid_opener = fence.startswith("~") or "`" not in info
            if not self.fence and not self.header and valid_opener:
                self.fence = fence
        command = draft_header(line)
        if command and not self.header:
            self.header = line
            self.name, self.revision = command
            return ""
        return self._emit(line)

    async def feed(self, text: str) -> str:
        output = []
        for fragment in text.splitlines(keepends=True):
            complete = fragment.endswith("\n")
            if self.mid_line:
                output.append(self._emit(fragment))
                self.mid_line = not complete
                continue
            line = self.pending + fragment
            self.pending = ""
            if complete:
                output.append(await self._line(line))
                continue
            start = line.lstrip(" \t")
            if not start or start.startswith(("`", "~", "/skill")) or "/skill".startswith(start):
                self.pending = line
            else:
                output.append(self._emit(line))
                self.mid_line = True
        return "".join(output)

    async def finish(self) -> str:
        tail = await self._line(self.pending) if self.pending else ""
        if self.header:
            if self.fence:
                tail += "The draft ended before its closing code fence. Please regenerate it.\n"
            else:
                tail += await self._review()
        self.pending = self.header = self.fence = ""
        self.mid_line = False
        self.body.clear()
        return tail
