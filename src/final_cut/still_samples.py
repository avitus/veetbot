"""Private, bounded reuse of decoded stills. Only grant-local copies have playback URLs."""

from __future__ import annotations

import hashlib
import io
import json
import re
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager, suppress
from pathlib import Path
from typing import Any, BinaryIO

from PIL import Image

MAX_SHEET_BYTES = 512 * 1024
# Change the namespace when frame selection, labeling, or sheet encoding changes.
_DATABASE = "still-samples-v1.sqlite3"


def recorded_digest(project: Path, cid: str) -> str | None:
    try:
        digest, _, _ = json.loads((project / "source-digests" / cid).read_bytes())
        if isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest):
            return digest
    except (OSError, TypeError, ValueError):
        pass
    return None


def source_digest(source: BinaryIO, check: Callable[[], None]) -> str:
    digest = hashlib.sha256()
    while block := source.read(4 * 1024 * 1024):
        check()
        digest.update(block)
    source.seek(0)
    return digest.hexdigest()


@contextmanager
def open_cache(state: Path) -> Iterator[sqlite3.Connection | None]:
    try:
        db = sqlite3.connect(state / _DATABASE, timeout=0)
    except sqlite3.Error:
        yield None
        return
    with closing(db):
        try:
            db.execute("""CREATE TABLE IF NOT EXISTS samples (
                digest TEXT PRIMARY KEY, metadata TEXT NOT NULL, jpeg BLOB NOT NULL,
                checksum BLOB NOT NULL, last_used INTEGER NOT NULL)""")
        except sqlite3.Error:
            yield None
            return
        yield db


def restore(db: sqlite3.Connection | None, digest: str, sheet: Path) -> dict[str, Any] | None:
    if db is not None:
        with suppress(sqlite3.Error):
            row = db.execute(
                "SELECT metadata,jpeg,checksum FROM samples WHERE digest=?", (digest,)
            ).fetchone()
            if row and hashlib.sha256(row[0].encode() + row[1]).digest() == row[2]:
                metadata: dict[str, Any] = json.loads(row[0])
                sheet.write_bytes(row[1])
                with suppress(sqlite3.Error), db:
                    db.execute(
                        "UPDATE samples SET last_used=? WHERE digest=?", (time.time_ns(), digest)
                    )
                return metadata
    return None


def remember(
    db: sqlite3.Connection | None,
    digest: str,
    row: dict[str, Any],
    sheet: Path,
    *,
    legacy: bool = False,
) -> None:
    from final_cut.editor import MAX_FOLDER_CLIPS

    if db is None:
        return
    with suppress(sqlite3.Error, OSError, Image.DecompressionBombError), db:
        with sheet.open("rb") as stream:
            jpeg = stream.read(MAX_SHEET_BYTES + 1)
        if not 0 < len(jpeg) <= MAX_SHEET_BYTES:
            return
        if legacy:
            # A legacy report has no sheet checksum. Decode its bounded JPEG before adoption.
            count = len(row["source_frames"])
            columns = min(count, 4)
            with Image.open(io.BytesIO(jpeg), formats=["JPEG"]) as image:
                if image.size != (columns * 160, ((count + columns - 1) // columns) * 108):
                    return
                image.load()
        metadata = json.dumps(
            {k: row[k] for k in ("source_frames", "timestamps_us", "source_frame_count")}
        )
        checksum = hashlib.sha256(metadata.encode() + jpeg).digest()
        db.execute(
            "INSERT OR REPLACE INTO samples VALUES (?,?,?,?,?)",
            (digest, metadata, jpeg, checksum, time.time_ns()),
        )
        db.execute(
            "DELETE FROM samples WHERE digest IN (SELECT digest FROM samples "
            "ORDER BY last_used DESC LIMIT -1 OFFSET ?)",
            (MAX_FOLDER_CLIPS,),
        )
