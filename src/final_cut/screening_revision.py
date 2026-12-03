"""Identify the installed code that turns selected source frames into assessments."""

from functools import cache
from hashlib import sha256
from pathlib import Path

from task_library import lookup, video


@cache
def _adapter_digest() -> bytes:
    # The Mac and its shared video ABI supply the decode, timing and native controls.
    # Hash the installed sources once per worker so a new release cannot reuse an
    # old screening decision under a changed helper or sampling rule.
    worker = Path(__file__).resolve().parent
    files = [p for p in sorted(worker.iterdir()) if p.suffix in {".py", ".swift"}]
    files.append(Path(video.__file__))
    digest = sha256()
    for path in files:
        content = path.read_bytes()
        digest.update(path.parent.name.encode() + b"/" + path.name.encode() + b"\0")
        digest.update(len(content).to_bytes(8, "big"))
        digest.update(content)
    return digest.digest()


@cache
def screening_revision(name: str) -> str:
    return sha256(bytes.fromhex(lookup(name).revision) + _adapter_digest()).hexdigest()
