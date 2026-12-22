"""Owner-chat tools for creating and maintaining PostgreSQL catalogs."""

import json
from typing import Any

from agent_core.application.authorization import require_scope
from agent_core.application.job_request_grants import run_allows_job_request_grant
from agent_core.domain.agents import Principal, owned_by
from agent_core.domain.messages import TextPart
from agent_core.domain.policies import IdempotencyClass, RiskLevel, SideEffectClass, TrustLevel
from agent_core.domain.tools import (
    ToolExecutionContext,
    ToolFailure,
    ToolFailureKind,
    ToolResult,
    ToolSpec,
)
from agent_core.ports.persistence import UnitOfWorkFactory
from agent_core.ports.project_tables import (
    MAX_BATCH,
    MAX_PAGE,
    TABLE_PATTERN,
    ProjectTableError,
    ProjectTables,
)

_TABLE = {"type": "string", "pattern": TABLE_PATTERN}
_KEY = {"type": "string", "minLength": 1, "maxLength": 160}
_ROW = {
    "type": "object",
    "properties": {
        "key": _KEY,
        "expected_revision": {"type": "integer", "minimum": 0},
        "fields": {
            "type": "object",
            "minProperties": 1,
            "maxProperties": 64,
            "propertyNames": {"pattern": "^[a-z][a-z0-9_]{0,47}$"},
            "additionalProperties": {"type": ["number", "string", "boolean", "null"]},
        },
    },
    "required": ["key", "fields"],
    "additionalProperties": False,
}


class ProjectTableTool:
    def __init__(
        self,
        tables: ProjectTables,
        uow_factory: UnitOfWorkFactory,
        owner: Principal,
        *,
        write: bool,
    ) -> None:
        self._tables = tables
        self._uow_factory = uow_factory
        self._owner = owner
        self._write = write
        self._scope = "records.write" if write else "records.read"
        self.spec = ToolSpec(
            name="records.write_table" if write else "records.read_table",
            version="1.0.0",
            description=(
                "Save keyed rows in a private PostgreSQL table, creating it on first write. "
                "Use stable keys. To correct a row, read its revision and send expected_revision "
                "with the changed fields. Repeating equal fields is safe. Up to 300 rows per batch."
                if write
                else "Read private PostgreSQL tables across chats. Omit table to list names, "
                "pass key for a row, or page using the returned next key as after."
            ),
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "properties": (
                    {
                        "table": _TABLE,
                        "rows": {
                            "type": "array",
                            "minItems": 1,
                            "maxItems": MAX_BATCH,
                            "items": _ROW,
                        },
                    }
                    if write
                    else {
                        "table": _TABLE,
                        "key": _KEY,
                        "after": _KEY,
                        "limit": {"type": "integer", "minimum": 1, "maximum": MAX_PAGE},
                    }
                ),
                "required": ["table", "rows"] if write else [],
            },
            output_schema={"type": "object"},
            side_effect=SideEffectClass.EXTERNAL_WRITE if write else SideEffectClass.NONE,
            risk=RiskLevel.MEDIUM if write else RiskLevel.LOW,
            idempotency=IdempotencyClass.IDEMPOTENT if write else IdempotencyClass.READ_ONLY,
            required_scopes={self._scope},
            timeout_seconds=15,
            maximum_output_bytes=256 * 1024,
            allow_parallel=not write,
            output_trust=TrustLevel.INTERNAL_TOOL if write else TrustLevel.EXTERNAL_UNTRUSTED,
        )

    async def execute(self, arguments: dict[str, Any], context: ToolExecutionContext) -> ToolResult:
        principal = context.principal
        require_scope(principal, self._scope)
        async with self._uow_factory() as uow:
            run = await uow.runs.get(context.run_id, principal)
            session = await uow.sessions.get(context.session_id, principal)
        if not owned_by(self._owner, principal) or not run_allows_job_request_grant(
            run, session, principal
        ):
            return ToolResult(
                ok=False,
                content=[],
                failure=ToolFailure(
                    kind=ToolFailureKind.PERMISSION,
                    reason_code="records.owner_chat_required",
                    detail="Open an owner chat to access project tables.",
                    retryable=False,
                ),
            )
        try:
            if self._write:
                await context.mark_effect_sent()
                result = await self._tables.write(principal, arguments["table"], arguments["rows"])
                message = (
                    f"Saved {result['saved']} rows. The table contains {result['total_rows']} rows."
                )
            else:
                result = await self._tables.read(
                    principal,
                    arguments.get("table"),
                    key=arguments.get("key"),
                    after=arguments.get("after"),
                    limit=arguments.get("limit", 8),
                )
                message = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
        except ProjectTableError as exc:
            return ToolResult(
                ok=False,
                content=[],
                failure=ToolFailure(
                    kind=ToolFailureKind.INVALID_ARGUMENTS,
                    reason_code="records.table_request_invalid",
                    detail=str(exc),
                    external_text=str(exc),
                    retryable=False,
                ),
            )
        return ToolResult(ok=True, content=[TextPart(text=message)], structured=result)
