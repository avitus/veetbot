"""The grant as one private file: read, refreshed and replaced under an exclusive lock."""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import secrets
import stat
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

import httpx

from svp_mcp import oauth
from svp_mcp.constants import EXPIRY_SKEW_SECONDS, MAXIMUM_STATE_BYTES
from svp_mcp.errors import SvpError, SvpSignInEndedError

_KEYS = frozenset({"version", "client_id", "refresh_token", "access_token", "expires_at"})
# Only a confidential client registered before 2026-11-06 has a secret.
_OPTIONAL_KEYS = frozenset({"client_secret"})


def _validated(state: object) -> dict[str, Any]:
    if not isinstance(state, dict) or not _KEYS <= set(state) <= _KEYS | _OPTIONAL_KEYS:
        raise SvpError("svp.credential_invalid")
    expires_at = state["expires_at"]
    if (
        isinstance(state["version"], bool)
        or state["version"] != 1
        or any(
            not isinstance(state[key], str) or not state[key]
            for key in ("client_id", "refresh_token")
        )
        or (
            "client_secret" in state
            and (not isinstance(state["client_secret"], str) or not state["client_secret"])
        )
        or not isinstance(state["access_token"], str)
        or isinstance(expires_at, bool)
        or not isinstance(expires_at, int | float)
        or not math.isfinite(expires_at)
        or expires_at < 0
    ):
        raise SvpError("svp.credential_invalid")
    return dict(state)


def read_state(path: Path) -> dict[str, Any]:
    """Read the owner-only state file without following a link."""

    if not path.is_absolute():
        raise SvpError("svp.credential_invalid")
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
            metadata = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_mode & 0o077
                or metadata.st_size > MAXIMUM_STATE_BYTES
            ):
                raise SvpError("svp.credential_invalid")
            raw = stream.read(MAXIMUM_STATE_BYTES + 1)
        return _validated(json.loads(raw))
    except (OSError, ValueError, UnicodeError):
        raise SvpError("svp.credential_invalid") from None


def _write(descriptor: int, state: Mapping[str, Any]) -> None:
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(json.dumps(dict(state), sort_keys=True).encode("utf-8"))
        stream.flush()
        os.fsync(stream.fileno())


def create_state_file(path: Path, state: Mapping[str, Any]) -> None:
    """Publish a new owner-only state file; an existing path is never replaced."""

    document = _validated(dict(state))
    if not path.is_absolute():
        raise SvpError("svp.credential_invalid")
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except OSError:
        raise SvpError("svp.credential_invalid") from None
    try:
        _write(descriptor, document)
    except BaseException:
        with suppress(OSError):
            path.unlink()
        raise


@contextmanager
def exclusive(path: Path) -> Iterator[None]:
    """Hold the grant's advisory lock; every holder waits here and re-reads the file after."""

    # Another server process may hold the same grant; a rotation is only
    # safe while every holder waits here and re-reads the file afterwards.
    if not path.is_absolute():
        raise SvpError("svp.credential_invalid")
    lock = path.with_name(path.name + ".lock")
    try:
        descriptor = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except OSError:
        raise SvpError("svp.credential_invalid") from None
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


@contextmanager
def replacement(path: Path) -> Iterator[Callable[[Mapping[str, Any]], None]]:
    """Reserve the file that will replace the grant before anything single-use is spent.

    The caller publishes a state through the yielded function; a block that
    ends without publishing leaves the grant as it was.
    """

    temporary = path.with_name(f"{path.name}.{secrets.token_hex(8)}.tmp")
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except OSError:
        raise SvpError("svp.credential_invalid") from None
    pending = [descriptor]
    published = False

    def publish(state: Mapping[str, Any]) -> None:
        nonlocal published
        document = _validated(dict(state))
        try:
            _write(pending.pop(), document)
            os.replace(temporary, path)
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        except OSError:
            raise SvpError("svp.credential_invalid") from None
        published = True

    try:
        yield publish
    finally:
        for unused in pending:
            os.close(unused)
        if not published:
            with suppress(OSError):
                os.unlink(temporary)


_MAXIMUM_RECEIPT_BYTES = 4096
_DIGEST = frozenset("0123456789abcdef")


def grant_mark(state: Mapping[str, Any]) -> str:
    """Name a grant without holding it: one digest of its refresh and access tokens.

    Both, because a service may hand back a refresh token it issued before; a
    new sign-in or a rotation still brings a new access token.
    """

    return hashlib.sha256(f"{state['refresh_token']}\n{state['access_token']}".encode()).hexdigest()


def _receipt_path(path: Path) -> Path:
    return path.with_name(path.name + ".renewal")


def _receipt_entry(entry: object) -> dict[str, Any] | None:
    if not isinstance(entry, dict) or set(entry) != {"attempt", "renewed_at", "grants"}:
        return None
    attempt, renewed_at, grants = entry["attempt"], entry["renewed_at"], entry["grants"]
    if (
        not isinstance(attempt, str)
        or not 1 <= len(attempt) <= 128
        or not attempt.isascii()
        or not attempt.isprintable()
        or " " in attempt
        or isinstance(renewed_at, bool)
        or not isinstance(renewed_at, int | float)
        or not math.isfinite(renewed_at)
        or renewed_at < 0
        or not isinstance(grants, list)
        or not 1 <= len(grants) <= 2
        or any(
            not isinstance(mark, str) or len(mark) != 64 or not set(mark) <= _DIGEST
            for mark in grants
        )
    ):
        return None
    return {"attempt": attempt, "renewed_at": renewed_at, "grants": list(grants)}


def read_receipt(path: Path) -> list[dict[str, Any]]:
    """Read the renewals recorded beside the grant; none if the file cannot be trusted.

    At most two are kept: the one whose grant is in place, and one being installed.
    """

    try:
        with os.fdopen(os.open(_receipt_path(path), os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
            metadata = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_mode & 0o077
                or metadata.st_size > _MAXIMUM_RECEIPT_BYTES
            ):
                return []
            receipt = json.loads(stream.read(_MAXIMUM_RECEIPT_BYTES + 1))
    except (OSError, ValueError, UnicodeError):
        return []
    if not isinstance(receipt, dict) or set(receipt) != {"renewals"}:
        return []
    renewals = receipt["renewals"]
    if not isinstance(renewals, list) or not 1 <= len(renewals) <= 2:
        return []
    entries = [_receipt_entry(entry) for entry in renewals]
    return [] if any(entry is None for entry in entries) else [e for e in entries if e]


def renewal_of(path: Path, state: Mapping[str, Any]) -> dict[str, Any] | None:
    """The recorded renewal that names this grant, or a rotation of it."""

    mark = grant_mark(state)
    return next((entry for entry in read_receipt(path) if mark in entry["grants"]), None)


def write_receipt(path: Path, renewals: Sequence[Mapping[str, Any]]) -> bool:
    """Replace the receipt atomically; a receipt that cannot be written is only missing."""

    target = _receipt_path(path)
    temporary = target.with_name(f"{target.name}.{secrets.token_hex(8)}.tmp")
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        _write(descriptor, {"renewals": [dict(renewal) for renewal in renewals]})
        os.replace(temporary, target)
    except OSError:
        with suppress(OSError):
            os.unlink(temporary)
        return False
    return True


def _generation(path: Path) -> tuple[int, int, int, int] | None:
    """Identify the file now at the grant's path; a replacement is always a new file."""

    try:
        found = os.stat(path, follow_symlinks=False)
    except OSError:
        return None
    return found.st_dev, found.st_ino, found.st_mtime_ns, found.st_size


class CredentialStore:
    """Hand out a live access token, refreshing at use and keeping any rotation durable."""

    def __init__(
        self,
        path: Path,
        *,
        http: httpx.Client | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._path = path
        self._http = http or httpx.Client(
            timeout=httpx.Timeout(20, connect=5), follow_redirects=False, trust_env=False
        )
        self._owns_http = http is None
        self._clock = clock
        self._guard = threading.Lock()
        self._token = ""
        self._expires_at = 0.0
        # Which file the cached token was read from; a renewal replaces it (ADR-0384).
        self._generation: tuple[int, int, int, int] | None = None

    def close(self) -> None:
        if self._owns_http:
            self._http.close()

    def _usable(self, token: str, expires_at: float, rejected: str | None) -> bool:
        return (
            bool(token) and token != rejected and expires_at - self._clock() > EXPIRY_SKEW_SECONDS
        )

    def _refreshed(self, state: dict[str, Any]) -> dict[str, Any]:
        # The replacement file is reserved before the refresh is spent: a
        # rotated token that could not be saved would end the grant.
        with replacement(self._path) as publish:
            try:
                grant = oauth.refresh(
                    self._http,
                    oauth.Client(state["client_id"], state.get("client_secret")),
                    state["refresh_token"],
                )
            except SvpError as exc:
                if exc.code != "svp.credential_rejected":
                    raise
                # The service refused the grant itself, not one request: no retry
                # reads again, only a new sign-in does (ADR-0384). The failure
                # names the renewal behind the refused grant, so the platform
                # holds the refusal against that sign-in and no other.
                renewal = renewal_of(self._path, state)
                raise SvpSignInEndedError(
                    None if renewal is None else float(renewal["renewed_at"])
                ) from None
            updated = {
                **state,
                "access_token": grant.access_token,
                "expires_at": self._clock() + grant.expires_in,
                "refresh_token": grant.refresh_token or state["refresh_token"],
            }
            # A renewal's receipt names its grant by the refresh token, which has
            # just rotated. The receipt learns the new name before the new grant
            # is in place, so it describes whichever of the two is there.
            renewal = renewal_of(self._path, state)
            if renewal is not None:
                write_receipt(
                    self._path,
                    [{**renewal, "grants": [grant_mark(state), grant_mark(updated)]}],
                )
            publish(updated)
        return updated

    def access_token(self, *, rejected: str | None = None) -> str:
        """Return a token good for at least the skew, never the one just rejected."""

        with self._guard:
            # A live cached token is still dropped once its grant's file has been
            # replaced: one `stat` per read, and no file read while nothing changed.
            if (
                not self._usable(self._token, self._expires_at, rejected)
                or _generation(self._path) != self._generation
            ):
                with exclusive(self._path):
                    state = read_state(self._path)
                    if not self._usable(state["access_token"], state["expires_at"], rejected):
                        state = self._refreshed(state)
                    # Read under the lock, where no other holder can replace the file.
                    generation = _generation(self._path)
                self._token = state["access_token"]
                self._expires_at = float(state["expires_at"])
                self._generation = generation
            return self._token
