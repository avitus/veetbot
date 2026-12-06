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
    # The revision function supplies the mapping; it does not analyze footage.
    files = [
        p
        for p in sorted(worker.iterdir())
        if p.suffix in {".py", ".swift"} and p.name != "screening_revision.py"
    ]
    files.append(Path(video.__file__))
    digest = sha256()
    for path in files:
        content = path.read_bytes()
        digest.update(path.parent.name.encode() + b"/" + path.name.encode() + b"\0")
        digest.update(len(content).to_bytes(8, "big"))
        digest.update(content)
    # Only progress reporting changed since cb9b378e. Preserve its verified assessments
    # for this exact set of installed sources; any subsequent analyzer change gets a new ID.
    if digest.hexdigest() == "e78143d8bc4c4b4695f8aa13f87aea8f3f854ab3edaf09ddfda96abc83755b3d":
        return bytes.fromhex("37d0e831a17ad98d0a220da5da19807555f1f65ee2ee339f3b4aa83b306a054d")
    return digest.digest()


@cache
def screening_revision(name: str) -> str:
    return sha256(bytes.fromhex(lookup(name).revision) + _adapter_digest()).hexdigest()


@cache
def motion_revision() -> str:
    """Identify the whole-folder sweep independently of narrative and transport changes."""
    worker = Path(__file__).resolve().parent
    digest = sha256(bytes.fromhex(lookup("video.subject_sharpness").revision))
    for path in (
        worker / "coverage.py",
        worker / "motion.py",
        worker / "media.py",
        worker / "plan.py",
        Path(video.__file__),
    ):
        content = path.read_bytes()
        digest.update(len(content).to_bytes(8, "big"))
        digest.update(content)
    revision = digest.hexdigest()
    # This exact implementation measures the same windows as the pre-catalog worker.
    # Keep its existing completed range files on the first catalog run.
    if revision == "22a8441dad856a120f9284176f4762d4f61621687d3b09a09ed5bf0c3c7c2206":
        return "f1fbed6fdb1c12fe61dbf174f435aea289f8dd8e7d109f7bc2796918c4495564"
    return revision
