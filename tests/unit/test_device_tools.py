"""Milestone 24: capability-derived registration and the device.sms.send tool.

Covers the registration lifecycle a declared capability drives, the terminal
statuses the compose sheet can produce, the offline outcome an unreachable
phone surfaces, the execution target the policy input carries, and the
default-off refusal that keeps the whole surface dark behind its two flags.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any
from uuid import UUID

import pytest

from agent_core.adapters.determinism import FixedClock, SequenceIdFactory
from agent_core.adapters.device_channel import FakeDeviceChannel
from agent_core.adapters.persistence.unit_of_work import MemoryUnitOfWorkFactory
from agent_core.bootstrap import Composition, build
from agent_core.config import Settings
from agent_core.domain.agents import Principal
from agent_core.domain.approvals import ApprovalResolutionType
from agent_core.domain.devices import (
    Device,
    DeviceCapability,
    DeviceInvocation,
    DeviceInvocationStatus,
)
from agent_core.domain.errors import (
    DeviceChannelUnavailable,
    NotFoundError,
    ToolValidationError,
)
from agent_core.domain.messages import (
    FakeModelScript,
    ScriptedToolCall,
    ScriptedTurn,
)
from agent_core.domain.policies import (
    ActionKind,
    ExecutionTarget,
    IdempotencyClass,
    PolicyDecision,
    PolicyDecisionType,
    ProposedAction,
    RiskLevel,
    SideEffectClass,
    TrustLevel,
)
from agent_core.domain.runs import Run
from agent_core.domain.tools import (
    ToolExecutionContext,
    ToolFailureKind,
    ToolResult,
    ToolSource,
    ToolSpec,
)
from agent_core.policy.engine import DeterministicPolicyEngine
from agent_core.policy.loader import DEFAULT_RULESET
from agent_core.ports.policies import PolicyEngine
from agent_core.tools.device_tools import (
    DEVICE_SMS_SEND_TOOL_NAME,
    DeviceSmsSendTool,
    DeviceToolRuntime,
    device_sms_send_spec,
)
from agent_core.tools.registry import StaticToolRegistry, validate_registration
from agent_core.tools.validation import validate_and_normalize
from tests.contract.support import (
    NOW,
    RUN_ID,
    SESSION_ID,
    SHIPPED_INVOCATION_TIMEOUT_SECONDS,
    agent,
    memory_uow_factory,
    principal,
    tool_context,
)
from tests.contract.support import run as contract_run
from tests.contract.test_device_channel_contract import DEVICE_ID
from tests.contract.test_device_registry_contract import device
from tests.integration.m2_support import PRINCIPAL, memory_settings

SECOND_DEVICE_ID = UUID("00000000-0000-0000-0000-0000000002b0")
OTHER_SESSION_ID = UUID("00000000-0000-0000-0000-0000000002b2")
INVOCATION_ID = UUID("00000000-0000-0000-0000-0000000002b1")
TOOL_NAME = DeviceCapability.SMS_SEND.value
ARGUMENTS: dict[str, Any] = {"recipient": "+15555550123", "body": "Feeding Marzipan at six."}
CREDENTIAL_BODY = "api_key=sk-live-9f2c4a"  # noqa: S105 - hardline near-miss fixture


def _device_principal() -> Principal:
    return principal().model_copy(update={"scopes": {"device.write"}}, deep=True)


def _clock() -> FixedClock:
    return FixedClock(NOW)


async def _runtime_stack(
    *,
    capabilities: frozenset[str] = frozenset({TOOL_NAME}),
    channel: FakeDeviceChannel | None = None,
) -> tuple[MemoryUnitOfWorkFactory, StaticToolRegistry, DeviceToolRuntime]:
    _fixed, factory = await memory_uow_factory()
    async with factory() as uow:
        await uow.devices.upsert(
            device(device_id=DEVICE_ID, capabilities=capabilities),
            _device_principal(),
        )
    registry = StaticToolRegistry()
    clock = _clock()
    runtime = DeviceToolRuntime(
        factory,
        registry,
        channel
        or FakeDeviceChannel(
            clock=clock,
            capabilities={DEVICE_ID: capabilities},
            owners={DEVICE_ID: _device_principal()},
        ),
        clock,
        SequenceIdFactory(),
        invocation_timeout_seconds=SHIPPED_INVOCATION_TIMEOUT_SECONDS,
    )
    return factory, registry, runtime


def _advertised(registry: StaticToolRegistry) -> list[ToolSpec]:
    return registry.specs_for_session(
        agent(),
        _device_principal(),
        profile="default",
        environment="runtime",
    )


# --- (a) capability-derived registration honours the device lifecycle -------


async def test_a_declared_capability_registers_the_device_tool_for_the_session() -> None:
    _factory, registry, runtime = await _runtime_stack()

    await runtime.prepare(SESSION_ID, _device_principal())

    [spec] = _advertised(registry)
    assert spec.name == DEVICE_SMS_SEND_TOOL_NAME
    assert spec.source is ToolSource.DEVICE
    assert spec.target_kind == "device"
    assert spec.device_id == str(DEVICE_ID)
    assert spec.output_trust is TrustLevel.EXTERNAL_UNTRUSTED
    assert spec.required_scopes == {"device.write"}
    assert spec.timeout_seconds == SHIPPED_INVOCATION_TIMEOUT_SECONDS + 15


async def test_revoking_the_declaring_device_withdraws_the_tool_at_the_next_attach() -> None:
    factory, registry, runtime = await _runtime_stack()
    await runtime.prepare(SESSION_ID, _device_principal())
    assert _advertised(registry)

    async with factory() as uow:
        await uow.devices.revoke(DEVICE_ID, _device_principal(), NOW)
    await runtime.prepare(SESSION_ID, _device_principal())

    assert _advertised(registry) == []


async def test_a_device_without_the_capability_registers_nothing() -> None:
    _factory, registry, runtime = await _runtime_stack(capabilities=frozenset())

    await runtime.prepare(SESSION_ID, _device_principal())

    assert _advertised(registry) == []


async def test_closing_the_last_owning_session_unregisters_the_device_tool() -> None:
    _factory, registry, runtime = await _runtime_stack()
    await runtime.prepare(SESSION_ID, _device_principal())

    await runtime.close_session(SESSION_ID)

    assert _advertised(registry) == []


async def test_another_principals_attach_leaves_the_owners_registration_standing() -> None:
    """Registrations are principal-scoped: a co-tenant's empty read withdraws nothing.

    The device read is scoped to one principal, so a tenant-scoped registration
    key would let any other principal in the tenant reconcile the owner's tool
    out of the registry.
    """

    _factory, registry, runtime = await _runtime_stack()
    await runtime.prepare(SESSION_ID, _device_principal())
    other = _device_principal().model_copy(update={"principal_id": "principal-b"}, deep=True)

    await runtime.prepare(OTHER_SESSION_ID, other)

    assert [spec.device_id for spec in _advertised(registry)] == [str(DEVICE_ID)]
    assert registry.get(
        DEVICE_SMS_SEND_TOOL_NAME,
        tenant_id=_device_principal().tenant_id,
        principal_id=_device_principal().principal_id,
    ).spec.device_id == str(DEVICE_ID)


async def test_a_second_declaring_device_is_refused_with_a_process_event() -> None:
    factory, registry, runtime = await _runtime_stack()
    async with factory() as uow:
        await uow.devices.upsert(
            device(
                device_id=SECOND_DEVICE_ID,
                client_device_id="client-device-b",
                capabilities=frozenset({TOOL_NAME}),
            ),
            _device_principal(),
        )

    await runtime.prepare(SESSION_ID, _device_principal())

    [spec] = _advertised(registry)
    assert spec.device_id in {str(DEVICE_ID), str(SECOND_DEVICE_ID)}
    async with factory() as uow:
        events = await uow.process_events.list()
    assert [event.event_type for event in events] == ["device.tool.registration_conflict"]
    assert "recipient" not in str(events[0].payload)


# --- registration validation ------------------------------------------------


async def test_device_discovery_may_register_dynamically_but_other_sources_may_not() -> None:
    registry = StaticToolRegistry()
    tool = DeviceSmsSendTool(
        FakeDeviceChannel(
            clock=_clock(),
            capabilities={DEVICE_ID: frozenset({TOOL_NAME})},
            owners={DEVICE_ID: _device_principal()},
        ),
        DEVICE_ID,
        SequenceIdFactory(),
        invocation_timeout_seconds=SHIPPED_INVOCATION_TIMEOUT_SECONDS,
    )

    registry.register_dynamic(
        tool,
        tenant_id=principal().tenant_id,
        principal_id=principal().principal_id,
    )

    sandboxed = tool.spec.model_copy(
        update={
            "source": ToolSource.SANDBOX,
            "name": "external.other",
            "target_kind": "sandbox",
            "device_id": None,
        }
    )
    with pytest.raises(ToolValidationError):
        registry.register_dynamic(_Stub(sandboxed), tenant_id=principal().tenant_id)


async def test_a_device_tool_requires_a_device_target_and_a_device_identifier() -> None:
    spec = device_sms_send_spec(
        DEVICE_ID,
        invocation_timeout_seconds=SHIPPED_INVOCATION_TIMEOUT_SECONDS,
    )

    with pytest.raises(ToolValidationError):
        validate_registration(spec.model_copy(update={"device_id": None}))
    with pytest.raises(ToolValidationError):
        validate_registration(spec.model_copy(update={"target_kind": "in_process"}))


def test_dynamic_lookup_requires_the_pinned_device_identifier() -> None:
    registry = StaticToolRegistry()
    first = DeviceSmsSendTool(
        FakeDeviceChannel(
            clock=_clock(),
            capabilities={DEVICE_ID: frozenset({TOOL_NAME})},
            owners={DEVICE_ID: _device_principal()},
        ),
        DEVICE_ID,
        SequenceIdFactory(),
        invocation_timeout_seconds=SHIPPED_INVOCATION_TIMEOUT_SECONDS,
    )
    replacement = DeviceSmsSendTool(
        FakeDeviceChannel(
            clock=_clock(),
            capabilities={SECOND_DEVICE_ID: frozenset({TOOL_NAME})},
            owners={SECOND_DEVICE_ID: _device_principal()},
        ),
        SECOND_DEVICE_ID,
        SequenceIdFactory(),
        invocation_timeout_seconds=SHIPPED_INVOCATION_TIMEOUT_SECONDS,
    )
    tenant_id = _device_principal().tenant_id
    principal_id = _device_principal().principal_id
    registry.register_dynamic(first, tenant_id=tenant_id, principal_id=principal_id)
    registry.unregister_dynamic(
        first.spec.name,
        first.spec.version,
        tenant_id=tenant_id,
        principal_id=principal_id,
    )
    registry.register_dynamic(replacement, tenant_id=tenant_id, principal_id=principal_id)

    with pytest.raises(NotFoundError):
        registry.get(
            first.spec.name,
            first.spec.version,
            tenant_id=tenant_id,
            principal_id=principal_id,
            source=ToolSource.DEVICE,
            device_id=str(DEVICE_ID),
        )


def test_dynamic_device_tools_are_isolated_between_principals_in_one_tenant() -> None:
    registry = StaticToolRegistry()
    first_owner = _device_principal()
    second_owner = first_owner.model_copy(update={"principal_id": "principal-b"}, deep=True)
    first = DeviceSmsSendTool(
        FakeDeviceChannel(
            clock=_clock(),
            capabilities={DEVICE_ID: frozenset({TOOL_NAME})},
            owners={DEVICE_ID: first_owner},
        ),
        DEVICE_ID,
        SequenceIdFactory(),
        invocation_timeout_seconds=SHIPPED_INVOCATION_TIMEOUT_SECONDS,
    )
    second = DeviceSmsSendTool(
        FakeDeviceChannel(
            clock=_clock(),
            capabilities={SECOND_DEVICE_ID: frozenset({TOOL_NAME})},
            owners={SECOND_DEVICE_ID: second_owner},
        ),
        SECOND_DEVICE_ID,
        SequenceIdFactory(),
        invocation_timeout_seconds=SHIPPED_INVOCATION_TIMEOUT_SECONDS,
    )

    registry.register_dynamic(
        first,
        tenant_id=first_owner.tenant_id,
        principal_id=first_owner.principal_id,
    )
    registry.register_dynamic(
        second,
        tenant_id=second_owner.tenant_id,
        principal_id=second_owner.principal_id,
    )

    assert [spec.device_id for spec in _advertised(registry)] == [str(DEVICE_ID)]
    assert [
        spec.device_id
        for spec in registry.specs_for_session(
            agent(),
            second_owner,
            profile="default",
            environment="runtime",
        )
    ] == [str(SECOND_DEVICE_ID)]
    with pytest.raises(NotFoundError):
        registry.get(
            DEVICE_SMS_SEND_TOOL_NAME,
            tenant_id=second_owner.tenant_id,
            principal_id=second_owner.principal_id,
            source=ToolSource.DEVICE,
            device_id=str(DEVICE_ID),
        )


class _Stub:
    def __init__(self, spec: ToolSpec) -> None:
        self.spec = spec

    async def execute(
        self,
        arguments: dict[str, Any],
        context: ToolExecutionContext,
    ) -> ToolResult:  # pragma: no cover - registration is refused before execution
        raise NotImplementedError


# --- terminal statuses ------------------------------------------------------


def _tool(*, status: DeviceInvocationStatus) -> tuple[DeviceSmsSendTool, FakeDeviceChannel]:
    channel = FakeDeviceChannel(
        clock=_clock(),
        capabilities={DEVICE_ID: frozenset({TOOL_NAME})},
        owners={DEVICE_ID: _device_principal()},
        default_status=status,
    )
    return (
        DeviceSmsSendTool(
            channel,
            DEVICE_ID,
            SequenceIdFactory(),
            invocation_timeout_seconds=SHIPPED_INVOCATION_TIMEOUT_SECONDS,
        ),
        channel,
    )


async def test_a_sent_message_returns_a_content_free_confirmation() -> None:
    tool, channel = _tool(status=DeviceInvocationStatus.SENT)

    result = await tool.execute(dict(ARGUMENTS), tool_context())

    assert result.ok is True
    assert result.structured is not None
    assert result.structured["status"] == "sent"
    assert result.structured["invocation_id"] == str(channel.invocations[0].id)
    rendered = result.model_dump_json()
    assert ARGUMENTS["recipient"] not in rendered
    assert ARGUMENTS["body"] not in rendered


async def test_a_cancelled_message_is_the_owners_choice_not_an_error() -> None:
    tool, _channel = _tool(status=DeviceInvocationStatus.CANCELLED)

    result = await tool.execute(dict(ARGUMENTS), tool_context())

    assert result.ok is True
    assert result.structured == {"status": "cancelled"}


async def test_a_failed_send_is_an_execution_failure() -> None:
    tool, _channel = _tool(status=DeviceInvocationStatus.FAILED)

    result = await tool.execute(dict(ARGUMENTS), tool_context())

    assert result.ok is False
    assert result.failure is not None
    assert result.failure.kind is ToolFailureKind.UPSTREAM_ERROR


# --- (d) the offline outcome ------------------------------------------------


async def test_an_expired_invocation_reports_the_device_offline() -> None:
    tool, _channel = _tool(status=DeviceInvocationStatus.EXPIRED)

    result = await tool.execute(dict(ARGUMENTS), tool_context())

    assert result.ok is False
    assert result.failure is not None
    assert result.failure.kind is ToolFailureKind.TRANSPORT
    assert result.failure.reason_code == "tool.device_offline"


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(DeviceChannelUnavailable(reason, "unavailable"), id=reason)
        for reason in (
            "device.not_found",
            "device.revoked",
            "device.capability_absent",
            "device.invocation_not_owned",
        )
    ]
    + [pytest.param(NotFoundError("device invocation not found"), id="vanished_invocation_row")],
)
async def test_every_unavailable_channel_reports_the_device_offline(error: Exception) -> None:
    tool = DeviceSmsSendTool(
        _RaisingChannel(error),
        DEVICE_ID,
        SequenceIdFactory(),
        invocation_timeout_seconds=SHIPPED_INVOCATION_TIMEOUT_SECONDS,
    )

    result = await tool.execute(dict(ARGUMENTS), tool_context())

    assert result.ok is False
    assert result.failure is not None
    assert result.failure.kind is ToolFailureKind.TRANSPORT
    assert result.failure.reason_code == "tool.device_offline"


class _RaisingChannel:
    """A channel whose every invocation raises the error under test."""

    def __init__(self, error: Exception) -> None:
        self._error = error

    async def invoke(
        self,
        *,
        device_id: UUID,
        run_id: UUID,
        invocation_id: UUID,
        tool_name: str,
        arguments: dict[str, Any],
        principal: Principal,
    ) -> DeviceInvocation:
        del device_id, run_id, invocation_id, tool_name, arguments, principal
        raise self._error


# --- (b), (c), (e) through the composed pipeline ----------------------------


def _device_settings() -> Settings:
    return replace(
        memory_settings(),
        device_channel_enabled=True,
        device_sms_enabled=True,
    )


class _RecordingPolicy:
    """Capture the policy input the pipeline builds, then defer to the real engine."""

    def __init__(self, inner: PolicyEngine) -> None:
        self._inner = inner
        self.actions: list[ProposedAction] = []

    async def evaluate(
        self, action: ProposedAction, principal_: Principal, run: Run
    ) -> PolicyDecision:
        self.actions.append(action)
        return await self._inner.evaluate(action, principal_, run)


async def _seed_device(composition: Composition) -> None:
    async with composition.uow_factory() as uow:
        await uow.devices.upsert(
            device(device_id=DEVICE_ID, capabilities=frozenset({TOOL_NAME})).model_copy(
                update={
                    "tenant_id": composition.principal.tenant_id,
                    "principal_id": composition.principal.principal_id,
                }
            ),
            composition.principal,
        )


def _script(body: str) -> FakeModelScript:
    return FakeModelScript(
        turns=[
            ScriptedTurn(
                tool_calls=[
                    ScriptedToolCall(
                        name=DEVICE_SMS_SEND_TOOL_NAME,
                        arguments={"recipient": ARGUMENTS["recipient"], "body": body},
                        call_id="send-sms",
                    )
                ]
            ),
            ScriptedTurn(text="Done."),
        ]
    )


async def test_the_execution_target_names_the_declaring_device() -> None:
    channel = FakeDeviceChannel(
        clock=_clock(),
        capabilities={DEVICE_ID: frozenset({TOOL_NAME})},
        owners={DEVICE_ID: PRINCIPAL},
    )
    async with build(
        settings=_device_settings(),
        script=_script(str(ARGUMENTS["body"])),
        fixed_clock_at=NOW,
        sequential_ids=True,
        device_channel_override=channel,
    ) as composition:
        await _seed_device(composition)
        recording = _RecordingPolicy(composition.tool_pipeline._policy)
        composition.tool_pipeline._policy = recording
        run_id = await composition.runs.submit("Text the sitter.")
        completed = await composition.runs.wait_terminal(run_id)

    assert completed.final_message == "Done."
    [action] = [item for item in recording.actions if item.name == DEVICE_SMS_SEND_TOOL_NAME]
    assert action.target.kind == "device"
    assert action.target.device_id == str(DEVICE_ID)
    assert len(channel.invocations) == 1


async def test_a_credential_shaped_body_is_denied_before_the_tool_rule_is_consulted() -> None:
    """The hardline runs first, so the owner-confirmed entry cannot carry a secret out.

    The denial lands in the pipeline before any execution, so no invocation row
    and no push ever exist for the refused call.
    """

    engine = DeterministicPolicyEngine(DEFAULT_RULESET)

    denied = await engine.evaluate(
        _device_action(body=CREDENTIAL_BODY), principal(), contract_run()
    )
    allowed = await engine.evaluate(
        _device_action(body=str(ARGUMENTS["body"])), principal(), contract_run()
    )

    assert denied.decision is PolicyDecisionType.DENY
    assert denied.reason_code == "policy.hardline.secret_exfiltration"
    assert allowed.decision is PolicyDecisionType.ALLOW


# --- the policy stance ------------------------------------------------------


def _device_action(
    *,
    body: str,
    origin_trust: TrustLevel = TrustLevel.USER,
) -> ProposedAction:
    """Build the policy input the pipeline constructs for one device send."""

    arguments = {"recipient": ARGUMENTS["recipient"], "body": body}
    return ProposedAction(
        kind=ActionKind.TOOL_CALL,
        action_id=INVOCATION_ID,
        tenant_id=principal().tenant_id,
        session_id=SESSION_ID,
        run_id=RUN_ID,
        step_number=1,
        name=DEVICE_SMS_SEND_TOOL_NAME,
        version="1.0.0",
        summary="Compose a text on the paired device.",
        side_effect=SideEffectClass.EXTERNAL_MESSAGE,
        risk=RiskLevel.HIGH,
        idempotency=IdempotencyClass.NON_IDEMPOTENT,
        arguments=arguments,
        normalized_arguments_hash="hash",
        # Model-authored arguments, exactly as the pipeline classifies them.
        argument_trust=dict.fromkeys(arguments, TrustLevel.EXTERNAL_UNTRUSTED),
        origin_trust=origin_trust,
        target=ExecutionTarget(
            kind="device",
            isolated=False,
            network_enabled=False,
            device_id=str(DEVICE_ID),
        ),
        evaluated_at=NOW,
    )


async def test_the_owner_confirmed_device_send_is_allowed_without_a_second_approval() -> None:
    channel = FakeDeviceChannel(
        clock=_clock(),
        capabilities={DEVICE_ID: frozenset({TOOL_NAME})},
        owners={DEVICE_ID: PRINCIPAL},
    )
    async with build(
        settings=_device_settings(),
        script=_script(str(ARGUMENTS["body"])),
        fixed_clock_at=NOW,
        sequential_ids=True,
        device_channel_override=channel,
    ) as composition:
        await _seed_device(composition)
        recording = _RecordingPolicy(composition.tool_pipeline._policy)
        composition.tool_pipeline._policy = recording
        run_id = await composition.runs.submit("Text the sitter.")
        await composition.runs.wait_terminal(run_id)
        pending = await composition.approvals.list_pending(run_id=run_id)
        decision = await composition.tool_pipeline._policy.evaluate(
            next(item for item in recording.actions if item.name == DEVICE_SMS_SEND_TOOL_NAME),
            composition.principal,
            await composition.runs.get(run_id),
        )

    assert pending == []
    assert decision.decision is PolicyDecisionType.ALLOW


def test_the_external_message_matrix_row_still_requires_approval() -> None:
    [rule] = [
        item
        for item in DEFAULT_RULESET.rules
        if item.side_effect is SideEffectClass.EXTERNAL_MESSAGE
    ]

    assert rule.decision is PolicyDecisionType.REQUIRE_APPROVAL
    assert rule.condition is None


async def test_another_external_message_tool_still_requires_approval() -> None:
    action = _device_action(body=str(ARGUMENTS["body"])).model_copy(
        update={"name": "demo.external_write"},
        deep=True,
    )

    decision = await DeterministicPolicyEngine(DEFAULT_RULESET).evaluate(
        action,
        principal(),
        contract_run(),
    )

    assert decision.decision is PolicyDecisionType.REQUIRE_APPROVAL
    assert decision.reason_code == "policy.matrix.external_message"


def test_only_the_device_send_carries_an_owner_confirmed_tool_rule() -> None:
    confirmed = [rule for rule in DEFAULT_RULESET.tool_rules if rule.human_confirms_arguments]
    assert [rule.tool_name for rule in confirmed] == [DEVICE_SMS_SEND_TOOL_NAME]
    assert confirmed[0].decision is PolicyDecisionType.ALLOW
    assert confirmed[0].human_confirms_arguments is True


@pytest.mark.parametrize(
    "origin",
    [TrustLevel.EXTERNAL_UNTRUSTED, TrustLevel.MEMORY, TrustLevel.KNOWLEDGE],
)
async def test_a_non_authorizing_origin_still_requires_approval_for_the_device_send(
    origin: TrustLevel,
) -> None:
    """Follow the trust table's May-authorize column, not one label's identity."""

    decision = await DeterministicPolicyEngine(DEFAULT_RULESET).evaluate(
        _device_action(body=str(ARGUMENTS["body"]), origin_trust=origin),
        principal(),
        contract_run(),
    )

    assert decision.decision is PolicyDecisionType.REQUIRE_APPROVAL


async def test_owner_chat_writes_only_to_the_named_mac_grant_without_sms() -> None:
    grants = {
        DEVICE_ID: "device.folder.write_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        SECOND_DEVICE_ID: "device.folder.write_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
    }
    name = grants[SECOND_DEVICE_ID]
    channel = FakeDeviceChannel(
        clock=_clock(),
        capabilities={key: frozenset({value}) for key, value in grants.items()},
        owners=dict.fromkeys(grants, PRINCIPAL),
    )
    script = FakeModelScript(
        turns=[
            ScriptedTurn(
                tool_calls=[
                    ScriptedToolCall(
                        name=name,
                        arguments={"filename": "note.txt", "content": "Hello."},
                        call_id="save-file",
                    )
                ]
            ),
            ScriptedTurn(text="Saved."),
        ]
    )
    async with build(
        settings=replace(_device_settings(), device_sms_enabled=False, device_folder_enabled=True),
        script=script,
        fixed_clock_at=NOW,
        sequential_ids=True,
        device_channel_override=channel,
    ) as composition:
        async with composition.uow_factory() as uow:
            for key, grant in grants.items():
                mac = device(device_id=key, client_device_id=str(key)).model_dump()
                mac.update(
                    tenant_id=composition.principal.tenant_id,
                    principal_id=composition.principal.principal_id,
                    kind="desktop",
                    platform="macos",
                    name=f"Mac {key}",
                    capabilities=[grant],
                )
                await uow.devices.upsert(Device.model_validate(mac), composition.principal)
        run_id = await composition.runs.submit("Write a greeting on my second Mac.")
        completed = await composition.runs.wait_terminal(run_id)
        action = _device_action(
            body="report", origin_trust=TrustLevel.EXTERNAL_UNTRUSTED
        ).model_copy(update={"name": name, "side_effect": SideEffectClass.EXTERNAL_WRITE})
        decision = await composition.tool_pipeline._policy.evaluate(
            action, composition.principal, completed
        )
        assert decision.decision is PolicyDecisionType.REQUIRE_APPROVAL
        assert completed.final_message == "Saved.", completed.failure
        assert not await composition.approvals.list_pending(run_id=run_id)
        assert [(call.device_id, call.tool_name) for call in channel.invocations] == [
            (SECOND_DEVICE_ID, name)
        ]


async def test_folder_tools_split_read_write_and_destructive_authority() -> None:
    names = {kind: f"device.folder.{kind}_" + "a" * 32 for kind in ("read", "save", "admin")}
    grants = frozenset(names.values())
    owner = _device_principal().model_copy(update={"scopes": {"device.read", "device.write"}})
    _, factory = await memory_uow_factory()
    mac = Device.model_validate(
        device(device_id=DEVICE_ID).model_dump()
        | {
            "kind": "desktop",
            "platform": "macos",
            "capabilities": grants,
        }
    )
    async with factory() as uow:
        await uow.devices.upsert(mac, owner)
    registry = StaticToolRegistry()
    channel = FakeDeviceChannel(
        clock=_clock(), capabilities={DEVICE_ID: grants}, owners={DEVICE_ID: owner}
    )
    runtime = DeviceToolRuntime(
        factory,
        registry,
        channel,
        _clock(),
        SequenceIdFactory(),
        invocation_timeout_seconds=60,
        folder_enabled=True,
    )
    await runtime.prepare(SESSION_ID, owner)
    write_only = agent().model_copy(update={"enabled_tools": ["device.folder.write"]})
    assert [
        spec.name for spec in registry.specs_for_session(write_only, owner, "default", "runtime")
    ] == [names["save"]]
    enabled = agent().model_copy(
        update={
            "enabled_tools": ["device.folder.write", "device.folder.read", "device.folder.admin"]
        }
    )
    specs = {
        spec.name: spec for spec in registry.specs_for_session(enabled, owner, "default", "runtime")
    }
    assert specs[names["read"]].required_scopes == {"device.read"}
    assert specs[names["read"]].idempotency is IdempotencyClass.READ_ONLY
    assert specs[names["save"]].side_effect is SideEffectClass.EXTERNAL_WRITE
    assert specs[names["admin"]].side_effect is SideEffectClass.EXTERNAL_DELETE
    assert all(spec.output_trust is TrustLevel.EXTERNAL_UNTRUSTED for spec in specs.values())
    for path in ["../escape", "/outside", "sub/.hidden", "link/../other", "dir//file"]:
        with pytest.raises(ToolValidationError):
            validate_and_normalize({"filename": path}, specs[names["read"]].input_schema)
    admin_schema = specs[names["admin"]].input_schema
    move = {"operation": "move", "filename": "sub/note"}
    for invalid in [move, move | {"destination": "../outside"}, move | {"operation": "execute"}]:
        with pytest.raises(ToolValidationError):
            validate_and_normalize(invalid, admin_schema)
    validate_and_normalize(move | {"destination": "archive/note"}, admin_schema)
    read = registry.get(names["read"], tenant_id=owner.tenant_id, principal_id=owner.principal_id)
    context = tool_context()
    assert not (await read.execute({"filename": "a"}, context)).ok


@pytest.mark.parametrize("kind", ["read", "save", "admin"])
async def test_owner_chat_routes_each_permission_through_policy(kind: str) -> None:
    name = f"device.folder.{kind}_" + "c" * 32
    grants = frozenset(
        "device.folder." + level + "_" + "c" * 32 for level in ("read", "save", "admin")
    )
    channel = FakeDeviceChannel(
        clock=_clock(), capabilities={DEVICE_ID: grants}, owners={DEVICE_ID: PRINCIPAL}
    )
    args = {"filename": "work/note"}
    if kind == "save":
        args["content"] = "Hello"
    elif kind == "admin":
        args["operation"] = "delete"
    script = FakeModelScript(
        turns=[
            ScriptedTurn(
                tool_calls=[ScriptedToolCall(name=name, arguments=args, call_id="folder")]
            ),
            ScriptedTurn(text="Done."),
        ]
    )
    async with build(
        settings=replace(_device_settings(), device_sms_enabled=False, device_folder_enabled=True),
        script=script,
        fixed_clock_at=NOW,
        sequential_ids=True,
        device_channel_override=channel,
    ) as composition:
        mac = Device.model_validate(
            device(device_id=DEVICE_ID).model_dump()
            | {
                "tenant_id": composition.principal.tenant_id,
                "principal_id": composition.principal.principal_id,
                "kind": "desktop",
                "platform": "macos",
                "capabilities": grants,
            }
        )
        async with composition.uow_factory() as uow:
            await uow.devices.upsert(mac, composition.principal)
        run_id = await composition.runs.submit(f"Please {kind} my note.")
        if kind == "admin":
            [approval] = await composition.approvals.list_pending(run_id=run_id)
            assert approval.arguments["filename"] == "work/note"
            assert approval.arguments["operation"] == "delete"
            assert not channel.invocations
            await composition.approvals.resolve(approval.id, ApprovalResolutionType.APPROVE_ONCE)
        assert [call.tool_name for call in channel.invocations] == [name]
