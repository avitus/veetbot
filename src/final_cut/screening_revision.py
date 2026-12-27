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
    # Only sample storage, reporting, editorial retries or folder consent changed.
    # Reuse their verified assessments. Any subsequent analyzer change gets a new ID.
    if digest.hexdigest() in {
        "e7e3bad7c503470d23c35bf433f0e5992c1dc55cf2a7d27bed10638da50cc8e9",
        "a3573adf08a762696031b5d9b88d854754e03aa96373885fd49009c8db382a0e",
        "eb16be12051d6d7632592be4be80eb23e00d4b5dfce37ec004d797e7e2618bf2",
        "3769992b7a758e2ee68dc27695600a59914fa566f8c6ca3ed3fd42c13e709ae9",
    }:
        return bytes.fromhex("37d0e831a17ad98d0a220da5da19807555f1f65ee2ee339f3b4aa83b306a054d")
    return digest.digest()


def _measurement_package(name: str) -> bytes:
    revision = lookup(name).revision
    # Extracting the focus sample-to-span function preserved the measured values.
    if revision == "00455bd3982d8ecb330bcc20818f7601ca300689b5e6468ccb9d3b4a33f85084":
        revision = "aa19915c19d7042b3ca3949987cdce72333f0f4943aec76c0e4dc8c0b5d6804a"
    return bytes.fromhex(revision)


@cache
def screening_revision(name: str) -> str:
    return sha256(_measurement_package(name) + _adapter_digest()).hexdigest()


@cache
def motion_revision() -> str:
    """Identify the whole-folder sweep independently of narrative and transport changes."""
    worker = Path(__file__).resolve().parent
    digest = sha256(_measurement_package("video.subject_sharpness"))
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
    if revision == "a180927a0e0467419722d85220dd48073762fec4048e542999244c976b5aba42":
        return "f1fbed6fdb1c12fe61dbf174f435aea289f8dd8e7d109f7bc2796918c4495564"
    return revision
