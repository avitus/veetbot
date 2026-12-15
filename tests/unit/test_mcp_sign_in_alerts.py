"""ADR-0384: what the owner reads when a sign-in is ending, and what the model is told."""

from __future__ import annotations

from datetime import timedelta
from uuid import UUID

import pytest

from agent_core.adapters.apns_alerts import apns_alert
from agent_core.domain.mcp import MCPCallResult, MCPRemoteTool
from agent_core.domain.notifications import (
    NOTIFICATION_TITLES,
    NotificationKind,
    NotificationPayload,
    NotificationSeverity,
)
from agent_core.mcp.configuration import svp_server_configs
from agent_core.mcp.mapping import map_discovered_tools
from agent_core.mcp.runtime import MCPRuntime
from agent_core.runtime.worker import MaintenanceWorker
from tests.contract.support import memory_uow_factory


def _payload(reason_code: str) -> NotificationPayload:
    return NotificationPayload(
        kind=NotificationKind.OPS_ALERT,
        title=NOTIFICATION_TITLES[NotificationKind.OPS_ALERT],
        signal="mcp_sign_in",
        severity=NotificationSeverity.WARN,
        reason_code=reason_code,
        notification_id=UUID(int=1),
    )


@pytest.mark.parametrize(
    ("reason_code", "title", "body"),
    [
        (
            "ops.mcp_sign_in.ending.svp_read",
            "Sign-in ends soon",
            "A svp_read sign-in ends within three days. If you have not renewed it "
            "since, renew it in Settings, under MCP servers.",
        ),
        (
            "ops.mcp_sign_in.ended.svp_read",
            "Sign-in ended",
            "A svp_read sign-in has ended. If you have not signed in again since, "
            "do so in Settings, under MCP servers.",
        ),
        (
            "ops.mcp_sign_in.ended.magicpath",
            "Sign-in ended",
            "A magicpath sign-in has ended. If you have not signed in again since, "
            "do so in Settings, under MCP servers.",
        ),
    ],
)
def test_the_alert_names_the_server_and_where_to_renew(
    reason_code: str, title: str, body: str
) -> None:
    assert apns_alert(_payload(reason_code)) == {"title": title, "body": body}


def test_an_unrecognized_sign_in_reason_still_has_an_alert() -> None:
    alert = apns_alert(_payload("ops.mcp_sign_in.other"))

    assert alert["title"] == "Production alert"
    assert alert["body"]


@pytest.mark.parametrize(
    ("code", "reason", "detail"),
    [
        ("svp.credential_rejected", "tool.server_unauthorized", "Settings"),
        ("svp.provider_unavailable", "tool.server_error", None),
    ],
)
def test_an_ended_scale_vp_sign_in_is_reported_as_one(
    code: str, reason: str, detail: str | None
) -> None:
    (row,) = svp_server_configs("local")
    remote = MCPRemoteTool(
        name="call_operation",
        description="Call one operation.",
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
    )
    spec = map_discovered_tools(row, (remote,)).accepted[0].spec

    result = MCPRuntime._result(
        MCPCallResult(is_error=True, content=(code,), structured={"effect_status": "not_applied"}),
        spec,
    )

    assert result.failure is not None
    assert result.failure.reason_code == reason
    assert result.failure.retryable is False
    if detail is not None:
        assert result.failure.external_text is None
        assert "Scale VP sign-in has ended" in result.failure.detail
        assert detail in result.failure.detail


async def test_the_sign_in_sweep_runs_hourly(caplog: pytest.LogCaptureFixture) -> None:
    clock, uow_factory = await memory_uow_factory()
    rounds: list[int] = []

    async def sweep() -> int:
        rounds.append(len(rounds))
        if len(rounds) == 2:
            raise RuntimeError("outbox down")
        return 0

    worker = MaintenanceWorker(uow_factory=uow_factory, clock=clock, sweep_mcp_sign_ins=sweep)
    await worker.run_once()
    await worker.run_once()
    clock.advance(timedelta(minutes=61))
    await worker.run_once()
    clock.advance(timedelta(minutes=61))
    await worker.run_once()

    assert rounds == [0, 1, 2]
    assert "MCP sign-in sweep failed" in caplog.text
