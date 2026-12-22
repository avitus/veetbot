"""Discover and run reviewed task packages installed with this release."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from functools import cache
from importlib import import_module
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class Task:
    name: str
    inputs: str
    outputs: str
    description: str
    revision: str

    def run(self, inputs: Any) -> Any:
        return import_module(f"task_library.{self.name}.task").run(inputs)


@cache
def catalogue() -> tuple[Task, ...]:
    root = Path(__file__).resolve().parent
    tasks = []
    for path in sorted(root.glob("*/*/manifest.json")):
        domain, name = path.parent.relative_to(root).parts
        if not all(re.fullmatch("[a-z][a-z0-9_]*", part) for part in (domain, name)):
            raise ValueError("Invalid installed task name.")
        manifest = json.loads(path.read_bytes())
        digest = hashlib.sha256()
        for content in (path.read_bytes(), (path.parent / "task.py").read_bytes()):
            digest.update(len(content).to_bytes(8, "big"))
            digest.update(content)
        tasks.append(Task(f"{domain}.{name}", revision=digest.hexdigest(), **manifest))
    return tuple(tasks)


def lookup(name: str) -> Task:
    for task in catalogue():
        if task.name == name:
            return task
    raise ValueError("Unknown installed task.")
