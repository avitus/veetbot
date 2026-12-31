"""Artifact metadata carried across the streaming storage boundary."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any
from uuid import UUID

from agent_core.domain.messages import FileReferencePart
from agent_core.domain.policies import TrustLevel
from agent_core.domain.trajectory import ArtifactRef


class ArtifactOrigin(StrEnum):
    SANDBOX_EXPORT = "sandbox_export"
    TOOL_OUTPUT = "tool_output"
    MODEL_OUTPUT = "model_output"
    UPLOAD = "upload"
    TRAJECTORY_EXPORT = "trajectory_export"
    KNOWLEDGE_SOURCE = "knowledge_source"
    # ADR-0296: a file saved from an email; the owner's press or approval admits it.
    EMAIL_ATTACHMENT = "email_attachment"
    EMAIL_DRAFT_ATTACHMENT = "email_draft_attachment"


GENERATED_ORIGINS = frozenset(
    {ArtifactOrigin.MODEL_OUTPUT.value, ArtifactOrigin.SANDBOX_EXPORT.value}
)
ARTIFACT_ATTACH = "artifact.attach"
ARTIFACT_REUSE_TOOLS = ("artifact.list", "artifact.read", "artifact.reuse", ARTIFACT_ATTACH)
ARTIFACT_INSTRUCTIONS = (
    " For files generated earlier in this chat, use tool.call: artifact.list {} newest first "
    "(follow next_offset with offset), then artifact.read {artifact_id, offset?} for UTF-8, "
    "artifact.reuse {artifact_id, path} to stage exact bytes in the disposable workspace, "
    "or artifact.attach {artifact_id} once per original to resend. A successful attach counts as "
    "delivery. Compare IDs, dates, sizes and "
    "contents for repeated names. Never reconstruct from memory. If unavailable, say so."
)


def generated_in_chat(artifact: ArtifactRef, session_id: UUID) -> bool:
    """Only durable generated replies. Never admit temporary or erased exports."""
    return (
        artifact.session_id == session_id
        and artifact.run_id is not None
        and artifact.origin in GENERATED_ORIGINS
        and artifact.expires_at is None
    )


# ADR-0277: deletes files Chat generated in a chat; an unindexed deferral that
# the default instructions name.
ARTIFACT_DELETE_TOOL_NAME = "artifact.delete"

# ADR-0122: every file a run exports rides on its final reply. Tool-output
# captures and the owner's own uploads are never re-attached. ADR-0296: so does
# an email attachment the run saved.
REPLY_ATTACHMENT_ORIGINS = frozenset(
    {
        ArtifactOrigin.SANDBOX_EXPORT.value,
        ArtifactOrigin.MODEL_OUTPUT.value,
        ArtifactOrigin.EMAIL_ATTACHMENT.value,
    }
)


def reply_attachments(artifacts: list[ArtifactRef], *, now: datetime) -> list[ArtifactRef]:
    """Choose a run's exported files in creation order, once per name and content.

    Copies saved from different emails stay separate, because each follows its own
    email through erasure (ADR-0296).

    A file already expired, such as one `artifact.delete` removed earlier in the
    run (ADR-0277), is left off: attaching it would clear the expiry.
    """

    chosen: list[ArtifactRef] = []
    seen: set[tuple[str, str, str | None]] = set()
    for artifact in sorted(artifacts, key=lambda item: (item.created_at, item.id)):
        key = (artifact.name, artifact.sha256, saved_from(artifact.metadata))
        expired = artifact.expires_at is not None and artifact.expires_at <= now
        if artifact.origin not in REPLY_ATTACHMENT_ORIGINS or key in seen or expired:
            continue
        seen.add(key)
        chosen.append(artifact)
    return chosen


def reply_file_reference(artifact: ArtifactRef) -> FileReferencePart:
    return FileReferencePart(
        artifact_id=artifact.id,
        media_type=artifact.media_type,
        filename=artifact.name,
        size_bytes=artifact.size_bytes,
    )


@dataclass(frozen=True, slots=True)
class ArtifactMetadata:
    artifact_id: UUID
    tenant_id: str
    principal_id: str
    session_id: UUID
    run_id: UUID | None
    origin: ArtifactOrigin
    filename: str
    media_type: str
    size_bytes: int
    sha256: str
    trust: TrustLevel
    created_at: datetime
    expires_at: datetime | None


@dataclass(frozen=True, slots=True)
class StoredArtifactRef:
    artifact_id: UUID
    sha256: str
    size_bytes: int
    media_type: str


# ADR-0120 chat attachments. The metadata keys below are the only upload facts
# kept on the artifact row, and every one of them is visible in ArtifactView.
ATTACHMENT_METADATA_KEY = "attachment"
AUTO_INGEST_KEY = "auto_ingest"
EMAIL_SOURCE_METADATA_KEY = "email_source"
AUTO_INGEST_REASON_KEY = "auto_ingest_reason"
AUTO_INGEST_ATTEMPTS_KEY = "auto_ingest_attempts"
AUTO_INGEST_PENDING = "pending"
AUTO_INGEST_INGESTED = "ingested"
AUTO_INGEST_REFUSED = "refused"
AUTO_INGEST_FAILED = "failed"
# When the next ingestion attempt may run; a failed attempt backs off (ADR-0284).
AUTO_INGEST_NOT_BEFORE_KEY = "auto_ingest_not_before"
UPLOAD_UNCLAIMED_TTL = timedelta(hours=24)


class KnowledgeState(StrEnum):
    """How far an owner-sent document has reached knowledge, for its marker."""

    PENDING = AUTO_INGEST_PENDING
    INGESTED = AUTO_INGEST_INGESTED
    REFUSED = AUTO_INGEST_REFUSED
    FAILED = AUTO_INGEST_FAILED


def claimed_upload(artifact: ArtifactRef, *, run_id: UUID, auto_ingest: bool) -> ArtifactRef:
    """Apply the claim rule: first claim binds the run and ends the expiry."""

    update: dict[str, Any] = {}
    if artifact.run_id is None:
        update["run_id"] = run_id
        if artifact.origin == ArtifactOrigin.UPLOAD.value:
            update["expires_at"] = None
    if auto_ingest and AUTO_INGEST_KEY not in artifact.metadata:
        update["metadata"] = {**artifact.metadata, AUTO_INGEST_KEY: AUTO_INGEST_PENDING}
    return artifact.model_copy(update=update, deep=True)


# The origins a principal's press or approval admits to knowledge (ADRs 0120, 0293).
AUTO_INGEST_ORIGINS = frozenset(
    {ArtifactOrigin.UPLOAD.value, ArtifactOrigin.EMAIL_ATTACHMENT.value}
)


def retry_refusal(artifact: ArtifactRef) -> str | None:
    """Why `knowledge retry` must not reopen this artifact, or None when it may.

    Only a chat upload or saved email attachment whose automatic ingestion failed
    or was refused goes back to pending; anything else would send another kind of
    file to the knowledge service or re-extract a document already in knowledge
    (ADR-0284).
    """

    if artifact.origin not in AUTO_INGEST_ORIGINS:
        return "only a chat upload can be retried"
    state = artifact.metadata.get(AUTO_INGEST_KEY)
    if state in {AUTO_INGEST_FAILED, AUTO_INGEST_REFUSED}:
        return None
    if state == AUTO_INGEST_INGESTED:
        return "the upload is already in knowledge"
    return "the upload is still pending ingestion"


def auto_ingest_due(metadata: dict[str, Any], now: datetime) -> bool:
    """Whether a pending upload's backoff, if any, has elapsed (ADR-0284)."""

    recorded = metadata.get(AUTO_INGEST_NOT_BEFORE_KEY)
    if not isinstance(recorded, str):
        return True
    try:
        return datetime.fromisoformat(recorded) <= now
    except ValueError:
        return True


def auto_ingest_metadata(
    metadata: dict[str, Any],
    *,
    state: str,
    reason: str | None,
    attempts: int,
    not_before: str | None = None,
) -> dict[str, Any]:
    recorded = {
        key: value
        for key, value in metadata.items()
        if key not in {AUTO_INGEST_REASON_KEY, AUTO_INGEST_ATTEMPTS_KEY, AUTO_INGEST_NOT_BEFORE_KEY}
    }
    recorded[AUTO_INGEST_KEY] = state
    if reason is not None:
        recorded[AUTO_INGEST_REASON_KEY] = reason
    if attempts:
        recorded[AUTO_INGEST_ATTEMPTS_KEY] = attempts
    if not_before is not None:
        recorded[AUTO_INGEST_NOT_BEFORE_KEY] = not_before
    return recorded


@dataclass(frozen=True, slots=True)
class AttachmentFacts:
    """What inspection learned from an upload's bytes; never from its claims."""

    media_type: str
    kind: str
    page_count: int | None = None

    def metadata(self) -> dict[str, Any]:
        facts: dict[str, Any] = {"kind": self.kind}
        if self.page_count is not None:
            facts["page_count"] = self.page_count
        return facts


@dataclass(frozen=True, slots=True)
class AttachmentRead:
    """One bounded read a model adapter asks the attachment resolver for."""

    artifact_id: UUID
    max_bytes: int
    inspection_call: str | None = None


@dataclass(frozen=True, slots=True)
class AttachmentContent:
    """Bytes the resolver released for one attachment; never persisted."""

    artifact_id: UUID
    data: bytes
    truncated: bool = False


def saved_from(metadata: Mapping[str, Any]) -> str | None:
    """The message a saved file was copied from, when its record can say."""

    source = metadata.get(EMAIL_SOURCE_METADATA_KEY)
    message_id = source.get("message_id") if isinstance(source, Mapping) else None
    return message_id if isinstance(message_id, str) and message_id else None


def outlives_source_erasure(metadata: Mapping[str, Any], message_ids: frozenset[str]) -> bool:
    """A saved file copies its own email, whatever else its run read (ADR-0296).

    Its bytes come from Gmail, so erasing a different source in the same run
    leaves it alone, before or after knowledge takes it over. A source nobody
    can read is treated as the one being erased.
    """

    message_id = saved_from(metadata)
    return message_id is not None and message_id not in message_ids
