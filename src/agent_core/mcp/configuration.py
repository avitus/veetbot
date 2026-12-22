"""Fail-closed MCP configuration and child-environment construction."""

from __future__ import annotations

import re
import shlex
import sys
from collections.abc import Callable, Mapping
from urllib.parse import urlsplit

from agent_core.domain.credentials import SecretValue
from agent_core.domain.mcp import MCPAuthScheme, MCPServerConfig, MCPTransport, is_email_server_id
from agent_core.domain.policies import IdempotencyClass, RiskLevel, SideEffectClass
from agent_core.execution.environment import TIER_ZERO_NAMES, build_sandbox_environment
from agent_core.policy.scopes import validate_required_scopes

type DestinationAllowed = Callable[[str], bool]

_EMAIL_CLASSIFICATIONS = {
    "read": (
        SideEffectClass.NETWORK_READ,
        RiskLevel.LOW,
        IdempotencyClass.READ_ONLY,
    ),
    "write": (
        SideEffectClass.EXTERNAL_WRITE,
        RiskLevel.MEDIUM,
        IdempotencyClass.NON_IDEMPOTENT,
    ),
    "send": (
        SideEffectClass.EXTERNAL_MESSAGE,
        RiskLevel.HIGH,
        IdempotencyClass.NON_IDEMPOTENT,
    ),
}
_EMAIL_ACCOUNT_ID = re.compile(r"^[a-z][a-z0-9_]{0,31}$")


# ADR-0296: both read a file's bytes, so the runtime stores them instead of
# returning them. The second is the model's and always asks the owner.
EMAIL_FETCH_ATTACHMENT_TOOL = "fetch_attachment"
EMAIL_SAVE_ATTACHMENT_TOOL = "save_attachment"


def is_email_attachment_tool(server_id: str | None, remote_name: str) -> bool:
    """Whether this call on a named account's read server returns a file."""

    return (
        is_email_server_id(server_id)
        and server_id is not None
        and server_id.endswith("_read")
        and remote_name
        in {EMAIL_FETCH_ATTACHMENT_TOOL, EMAIL_SAVE_ATTACHMENT_TOOL, "stage_attachment"}
    )


def is_model_email_attachment_action(server_id: str | None, action_name: str) -> bool:
    """Whether a proposed action is the model's request to save a file."""

    return (
        is_email_attachment_tool(server_id, EMAIL_SAVE_ATTACHMENT_TOOL)
        and action_name == f"mcp.{server_id}.{EMAIL_SAVE_ATTACHMENT_TOOL}"
    )


def is_mutating_email_server_id(server_id: str | None) -> bool:
    """Keep ADR-0071's approval floor for every named Gmail account."""

    return (
        is_email_server_id(server_id)
        and server_id is not None
        and server_id.endswith(("_write", "_send"))
    )


def email_server_configs(
    tenant_id: str,
    *,
    enabled: bool = True,
    account_ids: tuple[str, ...] = (),
) -> tuple[MCPServerConfig, ...]:
    """Return the operator-owned first-party email server rows when enabled."""

    if not enabled:
        return ()
    if account_ids and (
        len(account_ids) > 8
        or len(set(account_ids)) != len(account_ids)
        or any(_EMAIL_ACCOUNT_ID.fullmatch(account_id) is None for account_id in account_ids)
    ):
        raise ValueError("Gmail account ids are invalid")
    rows: list[MCPServerConfig] = []
    accounts: tuple[str | None, ...] = account_ids or (None,)
    for account_index, account_id in enumerate(accounts):
        for mode, (side_effect, risk, idempotency) in _EMAIL_CLASSIFICATIONS.items():
            server_id = f"gmail_{mode}" if account_index == 0 else f"gmail_{account_id}_{mode}"
            command = [sys.executable, "-m", "gmail_mcp", "--mode", mode]
            if account_id is not None:
                command.extend(("--account-id", account_id))
            rows.append(
                MCPServerConfig(
                    tenant_id=tenant_id,
                    server_id=server_id,
                    transport=MCPTransport.STDIO,
                    endpoint=shlex.join(command),
                    operator_configured=True,
                    auth_scheme=MCPAuthScheme.ENV,
                    auth_name="GMAIL_MCP_CREDENTIAL",
                    credential_ref=server_id,
                    side_effect=side_effect,
                    risk=risk,
                    idempotency=idempotency,
                    required_scopes=frozenset({f"mcp.{server_id}.use"}),
                )
            )
    return tuple(rows)


def validate_mcp_config(
    config: MCPServerConfig,
    *,
    destination_allowed: DestinationAllowed,
) -> MCPServerConfig:
    """Validate policy-dependent rules before a server configuration is stored."""

    if config.auth_scheme is MCPAuthScheme.ENV and config.auth_name in TIER_ZERO_NAMES:
        raise ValueError("MCP env authentication may not name a tier-0 variable")
    if config.transport is MCPTransport.HTTP and config.auth_scheme in {
        MCPAuthScheme.BEARER,
        MCPAuthScheme.HEADER,
        MCPAuthScheme.OAUTH2_CLIENT,
    }:
        endpoint = urlsplit(config.endpoint)
        if endpoint.scheme != "https" or endpoint.hostname is None:
            raise ValueError("authenticated MCP endpoints require HTTPS")
    if config.auth_scheme is MCPAuthScheme.OAUTH2_CLIENT:
        token_endpoint = urlsplit(config.token_endpoint or "")
        if token_endpoint.scheme != "https" or token_endpoint.hostname is None:
            raise ValueError("MCP OAuth token endpoints require HTTPS")
    validate_required_scopes(set(config.required_scopes), mcp_server_id=config.server_id)
    if is_email_server_id(config.server_id) and config.required_scopes != {
        f"mcp.{config.server_id}.use"
    }:
        raise ValueError("a Gmail MCP server requires exactly its use scope")
    # An owner-added server reaches the network through the owner MCP transport,
    # whose rule is public HTTPS; the sandbox allowlist governs every other row
    # (ADR-0255 decision 7).
    if (
        config.transport is MCPTransport.HTTP
        and not config.owner_managed
        and not destination_allowed(config.endpoint)
    ):
        raise ValueError("MCP endpoint is not permitted by the egress policy")
    if (
        config.auth_scheme is MCPAuthScheme.OAUTH2_CLIENT
        and config.token_endpoint is not None
        and not destination_allowed(config.token_endpoint)
    ):
        raise ValueError("MCP token endpoint is not permitted by the egress policy")
    return config


def build_stdio_environment(
    config: MCPServerConfig,
    credential: SecretValue | None,
    *,
    synthesized: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build a child environment without consulting the worker environment."""

    if config.transport is not MCPTransport.STDIO:
        raise ValueError("a stdio environment requires the stdio transport")
    environment = build_sandbox_environment({})
    supplied = dict(synthesized or {})
    overridden = sorted(set(supplied) & TIER_ZERO_NAMES)
    if overridden:
        raise ValueError(f"synthesized environment may not name tier-0 variables: {overridden}")
    environment.update(supplied)
    if config.auth_scheme is MCPAuthScheme.ENV:
        if config.auth_name is None or credential is None:
            raise ValueError("stdio env authentication requires a name and credential")
        if config.auth_name in TIER_ZERO_NAMES:
            raise ValueError("MCP env authentication may not name a tier-0 variable")
        environment[config.auth_name] = credential.reveal()
    elif credential is not None:
        raise ValueError("credential supplied to an unauthenticated stdio server")
    return environment


def calling_server_configs(tenant_id: str, *, enabled: bool = True) -> tuple[MCPServerConfig, ...]:
    """Compose exactly the isolated Bland read and approved-call modes."""
    if not enabled:
        return ()
    return tuple(
        MCPServerConfig(
            tenant_id=tenant_id,
            server_id=f"bland_{mode}",
            transport=MCPTransport.STDIO,
            endpoint=shlex.join([sys.executable, "-m", "bland_mcp", "--mode", mode]),
            operator_configured=True,
            auth_scheme=MCPAuthScheme.ENV,
            auth_name="BLAND_MCP_CREDENTIAL",
            credential_ref=f"bland_{mode}",
            side_effect=SideEffectClass.NETWORK_READ
            if mode == "read"
            else SideEffectClass.EXTERNAL_MESSAGE,
            risk=RiskLevel.LOW if mode == "read" else RiskLevel.HIGH,
            idempotency=IdempotencyClass.READ_ONLY
            if mode == "read"
            else IdempotencyClass.NON_IDEMPOTENT,
            required_scopes=frozenset({f"mcp.bland_{mode}.use"}),
        )
        for mode in ("read", "call")
    )


def svp_server_configs(tenant_id: str, *, enabled: bool = True) -> tuple[MCPServerConfig, ...]:
    """Compose the one read-only Scale VP row; its credential is a file path (ADR-0153)."""
    if not enabled:
        return ()
    return (
        MCPServerConfig(
            tenant_id=tenant_id,
            server_id="svp_read",
            transport=MCPTransport.STDIO,
            endpoint=shlex.join([sys.executable, "-m", "svp_mcp", "--mode", "read"]),
            operator_configured=True,
            auth_scheme=MCPAuthScheme.ENV,
            auth_name="SVP_MCP_CREDENTIAL_FILE",
            credential_ref="svp_read",
            side_effect=SideEffectClass.NETWORK_READ,
            risk=RiskLevel.LOW,
            idempotency=IdempotencyClass.READ_ONLY,
            required_scopes=frozenset({"mcp.svp_read.use"}),
        ),
    )


def calendar_server_configs(tenant_id: str, *, enabled: bool = True) -> tuple[MCPServerConfig, ...]:
    """Compose the one read-only Calendar row (ADR-0305)."""
    if not enabled:
        return ()
    return (
        MCPServerConfig(
            tenant_id=tenant_id,
            server_id="calendar_read",
            transport=MCPTransport.STDIO,
            endpoint=shlex.join([sys.executable, "-m", "calendar_mcp"]),
            operator_configured=True,
            auth_scheme=MCPAuthScheme.ENV,
            auth_name="CALENDAR_MCP_CREDENTIAL",
            credential_ref="calendar_read",
            side_effect=SideEffectClass.NETWORK_READ,
            risk=RiskLevel.LOW,
            idempotency=IdempotencyClass.READ_ONLY,
            required_scopes=frozenset({"mcp.calendar_read.use"}),
        ),
    )


# These exact methods are advertised together by the operator editing skill.
# A larger shared tool index must not be able to strand a partially pinned workflow.
FINAL_CUT_SKILL_TOOLS = tuple(
    f"mcp.final_cut.{name}"
    for name in (
        "inventory",
        "select_folder",
        "highlight_reel",
        "catalog_folder",
        "list_analyzers",
        "analyze_range",
        "review_excerpts",
        "excerpt",
        "job_status",
        "recommend",
        "rough_cut",
        "revise",
        "deliver",
        "reconcile",
    )
)


def final_cut_config(tenant_id: str, socket_path: str) -> MCPServerConfig:
    """Only the operator supplies the socket connected to the owner's Mac."""
    return MCPServerConfig(
        tenant_id=tenant_id,
        server_id="final_cut",
        transport=MCPTransport.STDIO,
        endpoint=shlex.join([sys.executable, "-m", "final_cut.server", socket_path]),
        operator_configured=True,
        required_scopes=frozenset({"mcp.final_cut.use"}),
        side_effect=SideEffectClass.EXTERNAL_WRITE,
        risk=RiskLevel.HIGH,
        idempotency=IdempotencyClass.CONDITIONALLY_IDEMPOTENT,
        timeout_seconds=310,
        maximum_output_bytes=32768,
    )


def is_paired_final_cut(config: MCPServerConfig, socket_path: str | None) -> bool:
    return (
        config.server_id == "final_cut"
        and socket_path is not None
        and config == final_cut_config(config.tenant_id, socket_path)
    )
