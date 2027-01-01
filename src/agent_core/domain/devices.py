"""Device identity domain values."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from hashlib import sha256
from typing import Any
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    SecretStr,
    field_validator,
    model_validator,
)

from agent_core.domain.instants import aware_utc
from agent_core.domain.notifications import NotificationKind


class DeviceKind(StrEnum):
    MOBILE = "mobile"
    LAPTOP = "laptop"
    DESKTOP = "desktop"
    WEB = "web"
    CLI = "cli"
    SURFACE = "surface"


class PushProvider(StrEnum):
    APNS = "apns"
    TELEGRAM = "telegram"
    WHATSAPP = "whatsapp"


class PushEnvironment(StrEnum):
    SANDBOX = "sandbox"
    PRODUCTION = "production"


class DeviceStatus(StrEnum):
    ACTIVE = "active"
    REVOKED = "revoked"


class DeviceCapability(StrEnum):
    """Closed vocabulary of capabilities a client may declare at registration."""

    SMS_SEND = "device.sms.send"


KNOWN_DEVICE_CAPABILITIES: frozenset[str] = frozenset(
    capability.value for capability in DeviceCapability
)


FOLDER_WRITE_NAME = "device.folder.write"
FOLDER_READ_NAME = "device.folder.read"
FOLDER_ADMIN_NAME = "device.folder.admin"
FOLDER_PERMISSIONS = (FOLDER_READ_NAME, FOLDER_WRITE_NAME, FOLDER_ADMIN_NAME)
MAX_FOLDER_CAPABILITIES = 24
_FOLDER_CAPABILITY = re.compile(r"device\.folder\.(write|read|save|admin)_[a-f0-9]{32}")


def folder_permission(name: str) -> str | None:
    """Map only exact device grants to the corresponding agent permission."""
    match = _FOLDER_CAPABILITY.fullmatch(name)
    if match is None:
        return None
    if match[1] in {"write", "save"}:
        return FOLDER_WRITE_NAME
    return FOLDER_READ_NAME if match[1] == "read" else FOLDER_ADMIN_NAME


def is_folder_capability(name: str) -> bool:
    return folder_permission(name) is not None


class DeviceInvocationStatus(StrEnum):
    PENDING = "pending"
    SENT = "sent"
    CANCELLED = "cancelled"
    FAILED = "failed"
    EXPIRED = "expired"


TERMINAL_DEVICE_INVOCATION_STATUSES: frozenset[DeviceInvocationStatus] = frozenset(
    {
        DeviceInvocationStatus.SENT,
        DeviceInvocationStatus.CANCELLED,
        DeviceInvocationStatus.FAILED,
        DeviceInvocationStatus.EXPIRED,
    }
)


@dataclass(frozen=True)
class DeviceRoutingIssue:
    """One shared device rule violation with an API-stable reason code."""

    reason_code: str
    message: str


def device_routing_issue(
    *,
    kind: DeviceKind,
    provider: PushProvider | None,
    token_present: bool,
    environment: PushEnvironment | None,
    app_bundle_id_present: bool,
) -> DeviceRoutingIssue | None:
    """Validate routing consistently for API input and durable device rows."""

    if (provider is None) != (not token_present):
        return DeviceRoutingIssue(
            "device.push_routing_incomplete",
            "push provider and token must be present together",
        )
    if provider is PushProvider.APNS:
        if environment is None or not app_bundle_id_present:
            return DeviceRoutingIssue(
                "device.apns_configuration_incomplete",
                "APNs registration requires environment and bundle identifier",
            )
    elif environment is not None:
        return DeviceRoutingIssue(
            "device.push_environment_without_apns",
            "only APNs registration accepts a push environment",
        )
    if (
        provider in {PushProvider.TELEGRAM, PushProvider.WHATSAPP}
        and kind is not DeviceKind.SURFACE
    ):
        return DeviceRoutingIssue(
            f"device.{provider.value}_kind_invalid",
            f"{provider.value.title()} registration requires a surface device",
        )
    if (
        kind is DeviceKind.SURFACE
        and provider is not None
        and provider not in {PushProvider.TELEGRAM, PushProvider.WHATSAPP}
    ):
        return DeviceRoutingIssue(
            "device.surface_routing_incomplete",
            "surface registration accepts only surface-provider routing",
        )
    return None


def device_capability_issue(
    *,
    kind: DeviceKind,
    capabilities: frozenset[str],
    platform: str = "",
) -> DeviceRoutingIssue | None:
    """Validate declared capabilities consistently for API input and durable rows."""

    if 0 < len(capabilities) <= MAX_FOLDER_CAPABILITIES and all(
        map(is_folder_capability, capabilities)
    ):
        if len({name[-32:] for name in capabilities}) > 8:
            return DeviceRoutingIssue("device.folder_limit", "Choose up to eight folders per Mac.")
        if kind in {DeviceKind.DESKTOP, DeviceKind.LAPTOP} and platform == "macos":
            return None
        return DeviceRoutingIssue("device.folder_requires_mac", "folder access requires a Mac")
    if not capabilities <= KNOWN_DEVICE_CAPABILITIES:
        return DeviceRoutingIssue(
            "device.capability_unknown",
            "device capability is not recognized",
        )
    if kind is DeviceKind.SURFACE and capabilities:
        return DeviceRoutingIssue(
            "device.surface_capability_unsupported",
            "surface registration cannot declare capabilities",
        )
    return None


class DeviceRegistration(BaseModel):
    """Validated registration material before server-owned lifecycle fields exist."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    client_device_id: str = Field(min_length=1, max_length=255)
    name: str = Field(min_length=1, max_length=255)
    kind: DeviceKind
    platform: str = Field(min_length=1, max_length=64)
    app_bundle_id: str | None = Field(default=None, min_length=1, max_length=255)
    push_provider: PushProvider | None = None
    push_token: SecretStr | None = None
    push_environment: PushEnvironment | None = None
    muted_kinds: frozenset[NotificationKind] = frozenset()
    capabilities: frozenset[str] = frozenset()

    @model_validator(mode="after")
    def capabilities_are_declarable(self) -> DeviceRegistration:
        issue = device_capability_issue(
            kind=self.kind, capabilities=self.capabilities, platform=self.platform
        )
        if issue is not None:
            raise ValueError(issue.message)
        return self


class DeviceRegistrationIdempotencyRecord(BaseModel):
    """Principal-scoped exact request and safe response snapshot."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tenant_id: str = Field(min_length=1, max_length=255)
    principal_id: str = Field(min_length=1, max_length=255)
    key: str = Field(min_length=1, max_length=255)
    request_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    response: dict[str, JsonValue]
    created_at: datetime

    @field_validator("created_at")
    @classmethod
    def created_at_is_aware_utc(cls, value: datetime) -> datetime:
        return aware_utc(value, "device idempotency created_at")


class Device(BaseModel):
    """Principal-scoped device identity with secret push routing material."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: UUID
    tenant_id: str = Field(min_length=1, max_length=255)
    principal_id: str = Field(min_length=1, max_length=255)
    client_device_id: str = Field(min_length=1, max_length=255)
    name: str = Field(min_length=1, max_length=255)
    kind: DeviceKind
    platform: str = Field(min_length=1, max_length=64)
    app_bundle_id: str | None = Field(default=None, min_length=1, max_length=255)
    push_provider: PushProvider | None = None
    push_token: SecretStr | None = None
    push_environment: PushEnvironment | None = None
    push_token_updated_at: datetime | None = None
    push_token_invalidated_at: datetime | None = None
    muted_kinds: frozenset[NotificationKind]
    capabilities: frozenset[str] = frozenset()
    status: DeviceStatus
    revoked_at: datetime | None = None
    last_seen_at: datetime
    created_at: datetime
    updated_at: datetime

    @field_validator(
        "push_token_updated_at",
        "push_token_invalidated_at",
        "revoked_at",
        "last_seen_at",
        "created_at",
        "updated_at",
    )
    @classmethod
    def instants_are_aware_utc(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        return aware_utc(value, "device instants")

    @field_validator("push_token")
    @classmethod
    def push_token_is_not_blank(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and not value.get_secret_value():
            raise ValueError("push token cannot be empty")
        return value

    @model_validator(mode="after")
    def push_and_status_are_consistent(self) -> Device:
        issue = device_routing_issue(
            kind=self.kind,
            provider=self.push_provider,
            token_present=self.push_token is not None,
            environment=self.push_environment,
            app_bundle_id_present=self.app_bundle_id is not None,
        )
        if issue is not None:
            raise ValueError(issue.message)
        capability_issue = device_capability_issue(
            kind=self.kind,
            platform=self.platform,
            capabilities=self.capabilities,
        )
        if capability_issue is not None:
            raise ValueError(capability_issue.message)

        if self.status is DeviceStatus.REVOKED:
            if self.revoked_at is None:
                raise ValueError("revoked device requires revoked_at")
            if self.push_token is not None or self.push_provider is not None:
                raise ValueError("revoked device cannot retain push routing")
        elif self.revoked_at is not None:
            raise ValueError("active device cannot carry revoked_at")

        if self.updated_at < self.created_at:
            raise ValueError("device updated_at precedes created_at")
        if self.last_seen_at < self.created_at:
            raise ValueError("device last_seen_at precedes created_at")
        for instant in (
            self.push_token_updated_at,
            self.push_token_invalidated_at,
            self.revoked_at,
        ):
            if instant is not None and instant < self.created_at:
                raise ValueError("device lifecycle instant precedes creation")
        return self

    def with_surface_route(
        self,
        provider: PushProvider,
        token: str,
        at: datetime,
    ) -> Device:
        """Return this active surface with one current provider delivery route."""

        if self.kind is not DeviceKind.SURFACE:
            raise ValueError("only surface devices accept a surface delivery route")
        # model_copy skips the validators, so the revoked-routing rule is checked here.
        if self.status is not DeviceStatus.ACTIVE:
            raise ValueError("only an active surface accepts a surface delivery route")
        if provider not in {PushProvider.TELEGRAM, PushProvider.WHATSAPP}:
            raise ValueError("surface delivery route requires a surface provider")
        instant = aware_utc(at, "surface route update")
        return self.model_copy(
            update={
                "platform": provider.value,
                "push_provider": provider,
                "push_token": SecretStr(token),
                "push_environment": None,
                "push_token_updated_at": instant,
                "push_token_invalidated_at": None,
                "last_seen_at": instant,
                "updated_at": instant,
            }
        )

    def without_push_route(self, at: datetime) -> Device:
        """Return this device with its secret delivery route invalidated."""

        instant = aware_utc(at, "push route invalidation")
        return self.model_copy(
            update={
                "push_provider": None,
                "push_token": None,
                "push_environment": None,
                "push_token_invalidated_at": instant,
                "updated_at": instant,
            }
        )


class DeviceCursor(BaseModel):
    """Stable descending device-list cursor."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    created_at: datetime
    id: UUID

    @field_validator("created_at")
    @classmethod
    def created_at_is_aware_utc(cls, value: datetime) -> datetime:
        return aware_utc(value, "device cursor created_at")


class DeviceInvocation(BaseModel):
    """One device-scoped tool call awaiting exactly one device-posted result."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: UUID
    tenant_id: str = Field(min_length=1, max_length=255)
    device_id: UUID
    run_id: UUID
    tool_name: str = Field(min_length=1, max_length=255)
    arguments: dict[str, Any]
    status: DeviceInvocationStatus
    output: str | None = Field(default=None, max_length=65536, repr=False)
    created_at: datetime
    resolved_at: datetime | None = None

    @field_validator("created_at", "resolved_at")
    @classmethod
    def instants_are_aware_utc(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        return aware_utc(value, "device invocation instants")


class DeviceIngestReceipt(BaseModel):
    """Content-free proof that one ingested device message was already accepted."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    device_id: UUID
    tenant_id: str = Field(min_length=1, max_length=255)
    channel: str = Field(min_length=1, max_length=64)
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    received_at: datetime
    accepted_at: datetime
    session_id: UUID | None = None
    run_id: UUID | None = None

    @field_validator("received_at", "accepted_at")
    @classmethod
    def received_at_is_aware_utc(cls, value: datetime) -> datetime:
        return aware_utc(value, "device ingest instant")


class DeviceTriageMapping(BaseModel):
    """The standing triage session pinned to one device channel."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    device_id: UUID
    tenant_id: str = Field(min_length=1, max_length=255)
    channel: str = Field(min_length=1, max_length=64)
    session_id: UUID


class PushTarget(BaseModel):
    """Secret-bearing routing value passed only to a push transport."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    device_id: UUID
    provider: PushProvider
    token: SecretStr
    environment: PushEnvironment | None = None
    app_bundle_id: str | None = Field(default=None, min_length=1, max_length=255)

    @field_validator("token")
    @classmethod
    def token_is_not_blank(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value():
            raise ValueError("push target token cannot be empty")
        return value

    @model_validator(mode="after")
    def provider_fields_are_consistent(self) -> PushTarget:
        if self.provider is PushProvider.APNS:
            if self.environment is None or self.app_bundle_id is None:
                raise ValueError("APNs push target requires environment and bundle identifier")
        elif self.environment is not None:
            raise ValueError("only APNs push target may carry an environment")
        return self


def push_token_fingerprint(token: str) -> str:
    if not token:
        raise ValueError("push token fingerprint requires a token")
    return sha256(token.encode("utf-8")).hexdigest()[:6]
