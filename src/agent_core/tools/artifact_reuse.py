"""Read, stage and resend generated files retained by this conversation."""

from __future__ import annotations

import hashlib
import json
from typing import Any
from uuid import UUID

from agent_core.domain.artifacts import ARTIFACT_ATTACH, StoredArtifactRef, generated_in_chat
from agent_core.domain.errors import ArtifactIntegrityError, NotFoundError, WorkspaceEscape
from agent_core.domain.messages import TextPart
from agent_core.domain.policies import IdempotencyClass, RiskLevel, SideEffectClass, TrustLevel
from agent_core.domain.tools import ToolExecutionContext, ToolFailureKind, ToolResult, ToolSpec
from agent_core.domain.trajectory import ArtifactRef
from agent_core.ports.artifacts import ArtifactStore
from agent_core.ports.persistence import UnitOfWorkFactory
from agent_core.tools.workspace.common import failure, workspace_operation

# Seven full export names and media types fit even when JSON double-escapes controls.
_PAGE = 7
_TEXT_CHARS = 8192
_MAX_STAGE = 32 * 1024 * 1024
_ID = {
    "type": "string",
    "pattern": r"^(artifact:)?[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$",
}
_OFFSET = {"type": "integer", "minimum": 0, "maximum": 2**31 - 1}
_DESCRIPTIONS = {
    "artifact.list": "List generated files in this chat newest first. Use next_offset to continue.",
    "artifact.read": "Read UTF-8 by character offset from zero. Continue at next_offset.",
    "artifact.reuse": "Copy up to 32 MiB unchanged into a disposable workspace path.",
    ARTIFACT_ATTACH: "Attach the original file to this reply by ID, without rewriting it.",
}


def _spec(name: str) -> ToolSpec:
    properties: dict[str, Any] = {}
    required = []
    scopes = {"artifact.read"}
    if name != "artifact.list":
        properties["artifact_id"] = _ID
        required.append("artifact_id")
    if name in {"artifact.list", "artifact.read"}:
        properties["offset"] = _OFFSET
    stage = name == "artifact.reuse"
    if stage:
        properties["path"] = {"type": "string", "minLength": 1, "maxLength": 1024}
        required.append("path")
        scopes.add("workspace.write")
    if name == ARTIFACT_ATTACH:
        scopes.add("artifact.write")
    outputs: dict[str, Any] = {
        "artifact_id": {"type": "string"},
        "size_bytes": {"type": "integer"},
        "sha256": {"type": "string"},
    }
    cursor = {"type": ["integer", "null"]}
    if name == "artifact.list":
        outputs = {
            "artifacts": {"type": "array", "items": {"type": "object"}},
            "next_offset": cursor,
        }
    elif name == "artifact.read":
        outputs.update(text={"type": "string"}, next_offset=cursor)
    elif stage:
        outputs["path"] = {"type": "string"}
    else:
        outputs["attached_to_reply"] = {"type": "boolean"}
    return ToolSpec(
        name=name,
        version="1.0.0",
        description=_DESCRIPTIONS[name],
        input_schema={
            "type": "object",
            "properties": properties,
            "required": required,
            "additionalProperties": False,
        },
        output_schema={
            "type": "object",
            "properties": outputs,
            "required": list(outputs),
            "additionalProperties": False,
        },
        side_effect=SideEffectClass.WORKSPACE_WRITE if stage else SideEffectClass.NONE,
        risk=RiskLevel.MEDIUM if stage else RiskLevel.LOW,
        idempotency=IdempotencyClass.IDEMPOTENT
        if stage or name == ARTIFACT_ATTACH
        else IdempotencyClass.READ_ONLY,
        required_scopes=scopes,
        timeout_seconds=30,
        maximum_output_bytes=65536,
        allow_parallel=False,
        output_trust=TrustLevel.EXTERNAL_UNTRUSTED,
    )


def _success(fields: dict[str, Any]) -> ToolResult:
    # Keep even a page of supplementary Unicode characters within the bridge limit.
    text = json.dumps(fields, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return ToolResult(
        ok=True,
        content=[TextPart(text=text)],
        structured=fields,
        output_trust=TrustLevel.EXTERNAL_UNTRUSTED,
    )


def _unavailable() -> ToolResult:
    return failure(ToolFailureKind.NOT_FOUND, "artifact.unavailable", "Generated file unavailable")


class GeneratedArtifactTool:
    def __init__(self, name: str, factory: UnitOfWorkFactory, store: ArtifactStore) -> None:
        self.spec = _spec(name)
        self._factory = factory
        self._store = store

    async def execute(self, arguments: dict[str, Any], context: ToolExecutionContext) -> ToolResult:
        if not self.spec.required_scopes.issubset(context.principal.scopes):
            return _unavailable()
        name = self.spec.name
        offset = int(arguments.get("offset", 0))
        async with self._factory() as uow:
            if name == "artifact.list":
                page = await uow.artifacts.list_generated(
                    context.session_id, context.principal, offset=offset, limit=_PAGE + 1
                )
                return _success(
                    {
                        "artifacts": [
                            {
                                "artifact_id": str(a.id),
                                "filename": a.name[:1024],
                                "media_type": a.media_type[:255],
                                "size_bytes": a.size_bytes,
                                "sha256": a.sha256,
                                "created_at": a.created_at.isoformat(),
                            }
                            for a in page[:_PAGE]
                        ],
                        "next_offset": offset + _PAGE if len(page) > _PAGE else None,
                    }
                )
            try:
                artifact_id = UUID(str(arguments["artifact_id"]).removeprefix("artifact:"))
                artifact = await uow.artifacts.get(artifact_id, context.principal)
            except (NotFoundError, ValueError):
                return _unavailable()
        if not generated_in_chat(artifact, context.session_id):
            return _unavailable()
        if name != ARTIFACT_ATTACH and artifact.size_bytes > _MAX_STAGE:
            return failure(
                ToolFailureKind.OUTPUT_TOO_LARGE, "artifact.too_large", "File exceeds 32 MiB"
            )
        try:
            data = await self._verified(artifact, collect=name != ARTIFACT_ATTACH)
        except (ArtifactIntegrityError, OSError):
            return _unavailable()
        info = {
            "artifact_id": str(artifact.id),
            "sha256": artifact.sha256,
            "size_bytes": artifact.size_bytes,
        }
        if name == ARTIFACT_ATTACH:
            return _success({**info, "attached_to_reply": True})
        if name == "artifact.read":
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                text = None
            # PostgreSQL JSONB cannot persist embedded NULs in a tool result.
            if text is None or "\x00" in text:
                return failure(
                    ToolFailureKind.INVALID_ARGUMENTS, "artifact.not_text", "Expected UTF-8 text"
                )
            if offset > len(text):
                return failure(
                    ToolFailureKind.INVALID_ARGUMENTS, "tool.arguments_invalid", "Offset beyond end"
                )
            end = offset + _TEXT_CHARS
            return _success(
                {**info, "text": text[offset:end], "next_offset": end if end < len(text) else None}
            )
        path = str(arguments["path"])
        try:
            async with workspace_operation(context) as workspace:
                await workspace.write(path, bytes(data))
        except (WorkspaceEscape, OSError):
            return failure(
                ToolFailureKind.INVALID_ARGUMENTS,
                "tool.arguments_invalid",
                "Invalid workspace destination",
            )
        return _success({**info, "path": path})

    async def _verified(self, artifact: ArtifactRef, *, collect: bool) -> bytearray:
        ref = StoredArtifactRef(
            artifact_id=artifact.id,
            sha256=artifact.sha256,
            size_bytes=artifact.size_bytes,
            media_type=artifact.media_type,
        )
        stream = await self._store.open_verified(ref, tenant_id=artifact.tenant_id)
        data = bytearray()
        digest = hashlib.sha256()
        size = 0
        try:
            async for chunk in stream:
                size += len(chunk)
                if size > artifact.size_bytes:
                    raise ArtifactIntegrityError("Generated file grew")
                digest.update(chunk)
                if collect:
                    data.extend(chunk)
        finally:
            close = getattr(stream, "aclose", None)
            if close is not None:
                await close()
        if size != artifact.size_bytes or digest.hexdigest() != artifact.sha256:
            raise ArtifactIntegrityError("Generated file changed")
        return data
