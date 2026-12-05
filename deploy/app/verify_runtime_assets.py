"""Verify that the Cockpit can serve every asset named by the candidate manifest."""

import json
import re
import sys
from pathlib import Path


def verify(manifest: Path, directory: Path) -> None:
    document = json.loads(manifest.read_text(encoding="utf-8"))
    names = set()
    for asset in document["assets"].values():
        name = asset["name"]
        if not re.fullmatch(r"[0-9a-f]{64}\.(?:html|css|js)", name):
            raise ValueError("Invalid Cockpit runtime asset name")
        if name.split(".", 1)[0] != asset["sha256"]:
            raise ValueError("Cockpit runtime asset name and digest differ")
        path = directory / name
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"Missing Cockpit runtime asset {name}")
        names.add(name)
    if document["entry"] not in names:
        raise ValueError("The Cockpit runtime entry is missing from its asset list")


if __name__ == "__main__":
    try:
        verify(Path(sys.argv[1]), Path(sys.argv[2]))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        sys.exit(f"Invalid Cockpit runtime asset manifest: {error}")
