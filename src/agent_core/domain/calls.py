"""Principal-bound telephone correspondence and dispatch ledger values."""

import hashlib
import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from agent_core.domain.security import contains_credential

MAX_CALLBACK_BYTES = 262_144
OWNER_CALL_AUTHORIZATION_KIND = "owner_call_request"
CALL_CREDENTIAL_REJECTED = "bland.credential_rejected"
CALL_PREVIOUS_UNCERTAIN = "bland.previous_call_uncertain"
CALL_PREFLIGHT_FAILURES = (CALL_CREDENTIAL_REJECTED, "bland.history_unavailable")
CALL_DISPATCH_INTERRUPTED = "bland.dispatch_interrupted"
CALL_AWAITING_ADMISSION = "awaiting_admission"
CALL_SUPERSEDED = "bland.owner_request_superseded"
CALL_CONSENT_EXPIRED = "bland.owner_request_expired"
EXPLICIT_CALL_CONSENT_WINDOW = timedelta(minutes=30)


def owner_dial_number(value: str) -> str | None:
    """Normalize an explicit international number or the deployment's national form."""
    compact = re.sub(r"[\s().-]", "", value)
    if re.fullmatch(r"\+[1-9][0-9]{7,14}", compact):
        return compact
    if re.fullmatch(r"[2-9][0-9]{9}", compact):
        return f"+1{compact}"
    if re.fullmatch(r"1[2-9][0-9]{9}", compact):
        return f"+{compact}"
    return None


def same_phone_number(dialed: str, given: str) -> bool:
    number = owner_dial_number(dialed)
    return number is not None and number == owner_dial_number(given)


def owner_call_arguments(arguments: dict[str, Any], instruction: str) -> dict[str, Any]:
    """Only the owner's current words may reach the recipient on this authorization."""
    return {
        "phone_number": arguments["phone_number"],
        "from_number": arguments["from_number"],
        "config_revision": arguments["config_revision"],
        "record": False,
        "max_duration_minutes": min(arguments.get("max_duration_minutes", 5), 5),
        "brief": instruction,
        "disclosed_facts": "",
    }


class CallConfiguration(BaseModel):
    """Only owner-reviewed public material; provider credentials live elsewhere."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    version: Literal[1] = 1
    account_id: str = Field(pattern=r"^[a-zA-Z0-9_.-]{1,64}$")
    phone_number: str = Field(pattern=r"^\+[1-9][0-9]{7,14}$")
    public_name: str = Field(min_length=1, max_length=128)
    assistant_name: str = Field(default="Veetbot", min_length=1, max_length=128)
    public_profile: str = Field(min_length=1, max_length=4000, repr=False)
    voice: str = Field(default="maya", min_length=1, max_length=128)
    max_duration_minutes: int = Field(default=5, ge=1, le=15)
    webhook_url: str = Field(max_length=2048)
    # ADR-0319: outbound calls may run one reviewed provider agent version, never a moving pin.
    agent_id: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$"
    )
    agent_version: str | None = Field(
        default=None, pattern=r"^(0|[1-9][0-9]{0,5})(\.(0|[1-9][0-9]{0,5})){2}$"
    )

    @model_validator(mode="after")
    def complete_agent_pin(self) -> "CallConfiguration":
        if (self.agent_id is None) != (self.agent_version is None):
            raise ValueError("calling agent requires both agent_id and agent_version")
        return self

    @field_validator("public_name", "assistant_name", "public_profile", "voice")
    @classmethod
    def public_material(cls, value: str) -> str:
        if not value.strip() or contains_credential(value):
            raise ValueError("calling configuration contains invalid public material")
        return value

    @field_validator("webhook_url")
    @classmethod
    def public_callback(cls, value: str) -> str:
        target = urlsplit(value)
        if (
            target.scheme != "https"
            or not target.hostname
            or target.username
            or target.password
            or target.query
            or target.fragment
            or target.port not in {None, 443}
            or target.path != "/webhooks/bland"
        ):
            raise ValueError("calling webhook must be an HTTPS /webhooks/bland URL")
        return value

    def provider_configuration(self) -> dict[str, object]:
        """The reviewed material; an absent agent pin leaves earlier revisions unchanged."""
        return self.model_dump(exclude_none=True)

    @property
    def revision(self) -> str:
        return hashlib.sha256(
            json.dumps(
                self.provider_configuration(), sort_keys=True, separators=(",", ":")
            ).encode()
        ).hexdigest()


class CallRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    tenant_id: str = Field(min_length=1)
    principal_id: str = Field(min_length=1)
    kind: str = Field(pattern=r"^(call|dispatch|receipt|cursor)$")
    key: str = Field(min_length=1, max_length=128)
    revision: int = Field(ge=1)
    payload: dict[str, object] = Field(repr=False)
    created_at: datetime
    updated_at: datetime

    @property
    def undispatched_reason(self) -> str | None:
        if self.kind != "dispatch" or self.payload.get("status") != "not_dispatched":
            return None
        reason = self.payload.get("reason")
        if reason in ("owner_request_superseded", CALL_SUPERSEDED):
            return CALL_SUPERSEDED
        if reason == CALL_CONSENT_EXPIRED:
            return CALL_CONSENT_EXPIRED
        if reason == CALL_PREVIOUS_UNCERTAIN:
            return CALL_PREVIOUS_UNCERTAIN
        if isinstance(reason, str) and reason in CALL_PREFLIGHT_FAILURES:
            return reason
        if reason == CALL_DISPATCH_INTERRUPTED:
            return CALL_DISPATCH_INTERRUPTED
        return "bland.busy" if reason == "bland.busy" else "bland.dispatch_rejected"

    @field_validator("payload")
    @classmethod
    def validate_retry_time(cls, value: dict[str, object]) -> dict[str, object]:
        retry_at = value.get("retry_at")
        if retry_at is None:
            return value
        try:
            if not isinstance(retry_at, str):
                raise ValueError
            parsed = datetime.fromisoformat(retry_at)
            if parsed.utcoffset() is None:
                raise ValueError
        except ValueError:
            raise ValueError("call record retry time requires an offset-aware timestamp") from None
        return {**value, "retry_at": parsed.astimezone(UTC).isoformat()}

    @field_validator("created_at", "updated_at")
    @classmethod
    def require_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("call record time requires an offset")
        return value


def call_identifier(value: object) -> str:
    if not isinstance(value, str) or len(value) != 36:
        raise ValueError("invalid call identifier")
    return str(UUID(value))


class ProviderCall(BaseModel):
    """A second closed boundary before a provider result becomes durable correspondence."""

    model_config = ConfigDict(extra="forbid", strict=True)
    provider_call_id: str
    request_id: str | None
    number: str
    counterparty: str = Field(max_length=64)
    direction: Literal["inbound", "outbound"]
    status: Literal["active", "completed", "no_answer", "busy", "voicemail", "failed"]
    created_at: str
    duration_minutes: float = Field(ge=0, allow_inf_nan=False)
    summary: str = Field(max_length=4096)
    summary_complete: bool
    transcript: str = Field(max_length=16384)
    transcript_complete: bool

    @field_validator("provider_call_id", "request_id")
    @classmethod
    def valid_id(cls, value: str | None) -> str | None:
        return None if value is None else call_identifier(value)

    @field_validator("created_at")
    @classmethod
    def aware_date(cls, value: str) -> str:
        parsed = datetime.fromisoformat(value)
        if parsed.utcoffset() is None:
            raise ValueError("provider call time must be aware")
        return parsed.astimezone(UTC).isoformat()


# ADR-0325: a call identifier spelled in letters, so a platform note can name
# one call without a digit run the owner-request number check could read.
_REFERENCE_ALPHABET = "ghijklmnopqrstuv"


def call_reference(call_id: str) -> str:
    return "".join(_REFERENCE_ALPHABET[int(digit, 16)] for digit in UUID(call_id).hex)


def call_identifier_from(value: object) -> str:
    """Accept a call identifier or the lettered reference to one."""
    if isinstance(value, str) and len(value) == 32 and set(value) <= set(_REFERENCE_ALPHABET):
        return str(UUID(hex="".join(f"{_REFERENCE_ALPHABET.index(letter):x}" for letter in value)))
    return call_identifier(value)
