"""Hold a generated skill command until its complete package can be checked."""

from __future__ import annotations

import re
from collections.abc import Callable

from agent_core.domain.errors import SkillValidationError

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


class SkillDraftText:
    def __init__(self, prepare: Callable[[str, str], str]) -> None:
        self.prepare = prepare
        self.fence = ""
        self.header = ""
        self.name = ""
        self.body: list[str] = []
        self.pending = ""
        self.mid_line = False

    def _emit(self, text: str) -> str:
        if self.header:
            self.body.append(text)
            return ""
        return text

    def _review(self) -> str:
        try:
            return self.header + self.prepare(self.name, "".join(self.body))
        except SkillValidationError as exc:
            return f"The draft needs a revision before review ({exc}).\n"
        finally:
            self.header = ""
            self.body.clear()

    def _line(self, line: str) -> str:
        marker = _FENCE.fullmatch(line)
        if marker:
            fence, info = marker.groups()
            if self.fence and fence.startswith(self.fence) and not info.strip():
                self.fence = ""
                return (self._review() if self.header else "") + line
            valid_opener = fence.startswith("~") or "`" not in info
            if not self.fence and not self.header and valid_opener:
                self.fence = fence
        command = draft_header(line)
        if command and not self.header:
            self.header = line
            self.name = command[0]
            return ""
        return self._emit(line)

    def feed(self, text: str) -> str:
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
                output.append(self._line(line))
                continue
            start = line.lstrip(" \t")
            if not start or start.startswith(("`", "~", "/skill")) or "/skill".startswith(start):
                self.pending = line
            else:
                output.append(self._emit(line))
                self.mid_line = True
        return "".join(output)

    def finish(self) -> str:
        tail = self._line(self.pending) if self.pending else ""
        if self.header:
            if self.fence:
                tail += "The draft ended before its closing code fence. Please regenerate it.\n"
            else:
                tail += self._review()
        self.pending = self.header = self.fence = ""
        self.mid_line = False
        self.body.clear()
        return tail
