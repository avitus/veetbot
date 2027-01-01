"""Declarative PostgreSQL rows confined to the persistence adapter."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from pgvector.sqlalchemy import VECTOR
from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    Numeric,
    PrimaryKeyConstraint,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from agent_core.adapters.persistence.people_reference_index import INVOCATION_REFERENCE_TEXT

NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_name)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    """Shared metadata for Alembic autogenerate and row mappings."""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class AgentRow(Base):
    __tablename__ = "agents"

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    version: Mapped[str] = mapped_column(Text, primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    instructions: Mapped[str] = mapped_column(Text)
    model_policy: Mapped[str] = mapped_column(Text)
    enabled_tools: Mapped[list[str]] = mapped_column(JSONB)
    enabled_skills: Mapped[list[str]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    policy_profile: Mapped[str] = mapped_column(Text)
    limits: Mapped[dict[str, Any]] = mapped_column(JSONB)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(
        "metadata", JSONB, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class SessionRow(Base):
    __tablename__ = "sessions"
    __table_args__ = (
        Index("ix_sessions_tenant_principal_updated", "tenant_id", "principal_id", "updated_at"),
        Index("ix_sessions_agent_created", "agent_id", "created_at"),
        # ADR-0155: the title pass reads only rows with a pending request.
        Index(
            "ix_sessions_title_requested",
            "tenant_id",
            "principal_id",
            "title_requested_at",
            postgresql_where=text("title_requested_at IS NOT NULL"),
        ),
        CheckConstraint(
            "title_source IN ('first_message', 'generated', 'fixed')",
            name="session_title_source",
        ),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text)
    principal_id: Mapped[str] = mapped_column(Text)
    agent_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True))
    agent_version: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(32))
    title: Mapped[str | None] = mapped_column(Text)
    title_source: Mapped[str | None] = mapped_column(String(32))
    title_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    metadata_json: Mapped[dict[str, Any]] = mapped_column(
        "metadata", JSONB, server_default=text("'{}'::jsonb")
    )
    next_event_sequence: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class SessionDeletionRow(Base):
    __tablename__ = "session_deletions"
    __table_args__ = (
        Index("ix_session_deletions_tenant_principal", "tenant_id", "principal_id", "deleted_at"),
    )

    session_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text)
    principal_id: Mapped[str] = mapped_column(Text)
    deleted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class SessionDeletionArtifactRow(Base):
    __tablename__ = "session_deletion_artifacts"

    session_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("session_deletions.session_id", ondelete="CASCADE"),
        primary_key=True,
    )
    artifact_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text)
    artifact: Mapped[dict[str, Any]] = mapped_column(JSONB)


class RunRow(Base):
    __tablename__ = "runs"
    __table_args__ = (
        CheckConstraint("lease_expirations >= 0", name="run_lease_expirations_nonnegative"),
        Index("ix_runs_status_created", "status", "created_at"),
        Index("ix_runs_lease_expires", "lease_expires_at"),
        Index("ix_runs_session_created", "session_id", "created_at"),
        Index(
            "ix_runs_erasure_pending",
            "session_id",
            "id",
            postgresql_where=text("erasure_pending"),
        ),
        Index(
            "ix_runs_queue_claim",
            "status",
            "priority",
            "created_at",
            postgresql_where=text("status = 'QUEUED'"),
        ),
        Index(
            "uq_runs_one_active_per_session",
            "session_id",
            unique=True,
            postgresql_where=text("status NOT IN ('COMPLETED','FAILED','CANCELLED')"),
        ),
        Index(
            "ix_runs_active_deadline",
            "deadline_at",
            postgresql_where=text(
                "deadline_at IS NOT NULL AND status IN "
                "('RUNNING','WAITING_FOR_APPROVAL','WAITING_FOR_USER')"
            ),
        ),
        Index(
            "uq_runs_parent_skill_review",
            "parent_run_id",
            unique=True,
            postgresql_where=text("parent_run_id IS NOT NULL AND run_kind = 'skill_review'"),
        ),
        Index(
            "ix_runs_parent_kind",
            "parent_run_id",
            "run_kind",
            postgresql_where=text("parent_run_id IS NOT NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    session_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("sessions.id", ondelete="CASCADE")
    )
    parent_run_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("runs.id", ondelete="SET NULL")
    )
    run_kind: Mapped[str] = mapped_column(Text, server_default=text("'interactive'"))
    tenant_id: Mapped[str] = mapped_column(Text)
    principal_scopes: Mapped[list[str]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    agent_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True))
    agent_version: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(32))
    step_count: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    model_call_count: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    tool_call_count: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    limits: Mapped[dict[str, Any]] = mapped_column(JSONB)
    usage: Mapped[dict[str, Any]] = mapped_column(JSONB)
    lease_owner: Mapped[str | None] = mapped_column(Text)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_epoch: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    attempts: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    lease_expirations: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    priority: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    scheduled_for: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancel_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    people_erased_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    erasure_pending: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    failure: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    final_message: Mapped[str | None] = mapped_column(Text)
    export_consent: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    provider_pin: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    seed_event_sequence: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class EventRow(Base):
    __tablename__ = "events"
    __table_args__ = (
        UniqueConstraint("session_id", "sequence", name="uq_events_session_sequence"),
        Index("ix_events_run_id", "run_id", "id"),
        Index(
            "ix_events_people_references",
            text("people_reference_ids(payload::text)"),
            postgresql_using="gin",
        ),
        Index("ix_events_session_created_id", "session_id", "created_at", "id"),
        Index("ix_events_event_type_created", "event_type", "created_at"),
        Index("ix_events_type_session_sequence", "event_type", "session_id", "sequence"),
        Index(
            "ix_events_people_erased",
            "session_id",
            "sequence",
            postgresql_where=text("people_erased"),
        ),
        Index(
            "ix_events_erasure_pending",
            "session_id",
            "id",
            postgresql_where=text("erasure_pending"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    session_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("sessions.id", ondelete="CASCADE")
    )
    run_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("runs.id", ondelete="CASCADE")
    )
    sequence: Mapped[int] = mapped_column(BigInteger)
    event_type: Mapped[str] = mapped_column(Text)
    payload_schema_version: Mapped[int] = mapped_column(SmallInteger)
    actor_type: Mapped[str] = mapped_column(Text)
    actor_id: Mapped[str | None] = mapped_column(Text)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    people_erased: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    erasure_pending: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    memory_source_sha256: Mapped[str | None] = mapped_column(Text)
    memory_source_blocked: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    trace_id: Mapped[str | None] = mapped_column(Text)
    derivation_key: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class CheckpointRow(Base):
    __tablename__ = "checkpoints"
    __table_args__ = (
        UniqueConstraint("run_id", "version", name="uq_checkpoints_run_version"),
        Index("ix_checkpoints_run_created", "run_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    run_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("runs.id", ondelete="CASCADE")
    )
    version: Mapped[int] = mapped_column(Integer)
    state: Mapped[dict[str, Any]] = mapped_column(JSONB)
    last_event_sequence: Mapped[int] = mapped_column(BigInteger)
    full: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    base_version: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ToolInvocationRow(Base):
    __tablename__ = "tool_invocations"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_tool_invocations_idempotency_key"),
        Index("ix_tool_invocations_run_step", "run_id", "step_number"),
        Index(
            "ix_invocations_erasure_pending",
            "session_id",
            "id",
            postgresql_where=text("erasure_pending"),
        ),
        Index(
            "ix_invocations_people_references",
            text(f"people_reference_ids({INVOCATION_REFERENCE_TEXT})"),
            postgresql_using="gin",
        ),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    run_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("runs.id", ondelete="CASCADE")
    )
    session_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True))
    step_number: Mapped[int] = mapped_column(Integer)
    provider_call_id: Mapped[str] = mapped_column(Text)
    tool_name: Mapped[str] = mapped_column(Text)
    tool_version: Mapped[str] = mapped_column(Text)
    tool_source: Mapped[str] = mapped_column(Text, server_default=text("'builtin'"))
    server_id: Mapped[str | None] = mapped_column(Text)
    idempotency_class: Mapped[str] = mapped_column(Text)
    side_effect: Mapped[str] = mapped_column(Text, server_default=text("'none'"))
    risk: Mapped[str] = mapped_column(Text, server_default=text("'low'"))
    attempt_number: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    raw_arguments: Mapped[str] = mapped_column(Text)
    people_erased: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    erasure_pending: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    arguments: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    normalized_arguments_hash: Mapped[str | None] = mapped_column(Text)
    effective_arguments_hash: Mapped[str | None] = mapped_column(Text)
    idempotency_key: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(32))
    effect_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    outcome: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    result_item: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    structured_result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    policy_decision: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    suspended_kind: Mapped[str | None] = mapped_column(Text)
    suspended_ref: Mapped[str | None] = mapped_column(Text)
    output_bytes: Mapped[int | None] = mapped_column(BigInteger)
    truncated: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    artifact_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True))
    outcome_status: Mapped[str | None] = mapped_column(Text)
    reason_code: Mapped[str | None] = mapped_column(Text)
    origin_trust: Mapped[str] = mapped_column(Text)
    parallel_group: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ApprovalRow(Base):
    __tablename__ = "approvals"
    __table_args__ = (
        Index(
            "ix_approvals_tenant_status_created",
            "tenant_id",
            "status",
            "created_at",
            "id",
        ),
        Index("ix_approvals_run_id", "run_id"),
        Index(
            "ix_approvals_pending_expiry",
            "status",
            "expires_at",
            postgresql_where=text("status = 'pending'"),
        ),
        Index("uq_approvals_action_id", "action_id", unique=True),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text)
    principal_id: Mapped[str] = mapped_column(Text)
    session_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True))
    run_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("runs.id", ondelete="CASCADE")
    )
    action_kind: Mapped[str] = mapped_column(Text)
    action_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True))
    risk: Mapped[str] = mapped_column(Text)
    policy_version: Mapped[str] = mapped_column(Text)
    revalidated_policy_version: Mapped[str | None] = mapped_column(Text)
    tool_invocation_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("tool_invocations.id", ondelete="SET NULL")
    )
    status: Mapped[str] = mapped_column(String(32))
    request: Mapped[dict[str, Any]] = mapped_column(JSONB)
    resolution: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolved_by: Mapped[str | None] = mapped_column(Text)


class PolicyProfileRow(Base):
    __tablename__ = "policy_profiles"

    policy_version: Mapped[str] = mapped_column(Text, primary_key=True)
    profile_name: Mapped[str] = mapped_column(Text)
    profile_sha256: Mapped[str] = mapped_column(Text)
    hardline_sha256: Mapped[str] = mapped_column(Text)
    rule_count: Mapped[int] = mapped_column(Integer)
    loaded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    loaded_by: Mapped[str] = mapped_column(Text)


class BrowserProfileRow(Base):
    __tablename__ = "browser_profiles"
    __table_args__ = (
        CheckConstraint("generation >= 0", name="generation_nonnegative"),
        CheckConstraint(
            "status IN ('provisioning','authentication_required','ready','needs_user','revoked')",
            name="status_closed",
        ),
        CheckConstraint(
            "(status = 'provisioning' AND provider_name IS NULL "
            "AND provider_ref IS NULL AND encryption_key_version IS NULL) OR "
            "(status = 'revoked' AND ((provider_name IS NULL "
            "AND provider_ref IS NULL AND encryption_key_version IS NULL) OR "
            "(provider_name IS NOT NULL AND provider_ref IS NOT NULL "
            "AND encryption_key_version IS NOT NULL))) OR "
            "(status IN ('authentication_required','ready','needs_user') "
            "AND provider_name IS NOT NULL AND provider_ref IS NOT NULL "
            "AND encryption_key_version IS NOT NULL)",
            name="binding_consistent",
        ),
        CheckConstraint(
            "last_sign_in_mode IS NULL OR last_sign_in_mode IN ('remote','device')",
            name="last_sign_in_mode_closed",
        ),
        Index(
            "ix_browser_profiles_tenant_principal_created",
            "tenant_id",
            "principal_id",
            "created_at",
        ),
        Index(
            "uq_browser_profiles_provider_ref",
            "tenant_id",
            "provider_ref",
            unique=True,
            postgresql_where=text("provider_ref IS NOT NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text)
    principal_id: Mapped[str] = mapped_column(Text)
    provider_name: Mapped[str | None] = mapped_column(Text)
    provider_ref: Mapped[str | None] = mapped_column(Text)
    allowed_origins: Mapped[list[str]] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(Text)
    generation: Mapped[int] = mapped_column(Integer)
    encryption_key_version: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_sign_in_mode: Mapped[str | None] = mapped_column(Text)


class BrowserGrantRow(Base):
    __tablename__ = "browser_grants"
    __table_args__ = (
        CheckConstraint("profile_generation >= 0", name="generation_nonnegative"),
        CheckConstraint(
            "expires_at > starts_at AND expires_at <= starts_at + interval '30 days'",
            name="time_window",
        ),
        CheckConstraint("jsonb_array_length(action_kinds) > 0", name="action_kinds_nonempty"),
        Index(
            "ix_browser_grants_tenant_principal_profile",
            "tenant_id",
            "principal_id",
            "profile_id",
        ),
        Index("ix_browser_grants_active_expiry", "expires_at", "revoked_at"),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text)
    principal_id: Mapped[str] = mapped_column(Text)
    profile_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("browser_profiles.id", ondelete="CASCADE")
    )
    profile_generation: Mapped[int] = mapped_column(Integer)
    agent_version: Mapped[str] = mapped_column(Text)
    policy_version: Mapped[str] = mapped_column(Text)
    allowed_origins: Mapped[list[str]] = mapped_column(JSONB)
    action_kinds: Mapped[list[str]] = mapped_column(JSONB)
    element_roles: Mapped[list[str]] = mapped_column(JSONB)
    element_names: Mapped[list[str]] = mapped_column(JSONB)
    purpose: Mapped[str | None] = mapped_column(Text)
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    approved_by: Mapped[str] = mapped_column(Text)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


_TASK_GRANT_END_REASONS = (
    "'expired','exhausted','revoked','superseded','profile_changed',"
    "'profile_revoked','policy_changed','agent_changed','scope_removed'"
)


class BrowserTaskScopePolicyRow(Base):
    """Owner-managed task approval scopes; an empty row prevents reseeding."""

    __tablename__ = "browser_task_scope_policies"
    __table_args__ = (
        CheckConstraint("revision >= 0", name="browser_task_scope_revision_nonnegative"),
        CheckConstraint(
            "jsonb_typeof(scopes) = 'array' AND jsonb_array_length(scopes) <= 16",
            name="browser_task_scopes_bounded",
        ),
    )
    tenant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    principal_id: Mapped[str] = mapped_column(Text, primary_key=True)
    revision: Mapped[int] = mapped_column(Integer)
    scopes: Mapped[list[dict[str, str]]] = mapped_column(JSONB)


class BrowserTaskGrantRow(Base):
    """ADR-0129: a session-bound, thirty-minute, two-hundred-action task grant.

    It holds scope, pins and counters only: no page URL, material, cookie or
    credential column.
    """

    __tablename__ = "browser_task_grants"
    __table_args__ = (
        CheckConstraint("profile_generation >= 0", name="generation_nonnegative"),
        CheckConstraint("path_prefix ~ '^/[A-Za-z0-9._~-]{1,64}$'", name="path_prefix_segment"),
        CheckConstraint("max_actions BETWEEN 1 AND 200", name="max_actions_bounded"),
        CheckConstraint(
            "actions_used >= 0 AND actions_used <= max_actions", name="actions_used_bounded"
        ),
        CheckConstraint("typed_characters BETWEEN 0 AND 4096", name="typed_characters_bounded"),
        CheckConstraint(
            "expires_at > created_at AND expires_at <= created_at + interval '30 minutes'",
            name="time_window",
        ),
        CheckConstraint(
            f"end_reason IS NULL OR end_reason IN ({_TASK_GRANT_END_REASONS})",
            name="end_reason_closed",
        ),
        CheckConstraint("(ended_at IS NULL) = (end_reason IS NULL)", name="end_paired"),
        CheckConstraint(
            "revoked_at IS NULL OR end_reason = 'revoked'", name="revoked_ends_revoked"
        ),
        Index(
            "uq_browser_task_grants_active_session",
            "session_id",
            unique=True,
            postgresql_where=text("ended_at IS NULL"),
        ),
        Index(
            "ix_browser_task_grants_tenant_principal_created",
            "tenant_id",
            "principal_id",
            text("created_at DESC"),
            text("id DESC"),
        ),
        Index(
            "ix_browser_task_grants_open_expiry",
            "expires_at",
            postgresql_where=text("ended_at IS NULL"),
        ),
        Index(
            "ix_browser_task_grants_profile_open",
            "profile_id",
            postgresql_where=text("ended_at IS NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text)
    principal_id: Mapped[str] = mapped_column(Text)
    session_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("sessions.id", ondelete="CASCADE")
    )
    profile_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("browser_profiles.id", ondelete="CASCADE")
    )
    profile_generation: Mapped[int] = mapped_column(Integer)
    agent_version: Mapped[str] = mapped_column(Text)
    policy_version: Mapped[str] = mapped_column(Text)
    origin: Mapped[str] = mapped_column(Text)
    path_prefix: Mapped[str] = mapped_column(Text)
    max_actions: Mapped[int] = mapped_column(Integer)
    actions_used: Mapped[int] = mapped_column(Integer)
    typed_characters: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    approval_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), unique=True)
    approved_by: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    end_reason: Mapped[str | None] = mapped_column(Text)


class BrowserAuthenticationRow(Base):
    __tablename__ = "browser_authentications"
    __table_args__ = (
        CheckConstraint(
            "status IN ('authentication_required','needs_user','ready','expired','cancelled')",
            name="status_closed",
        ),
        CheckConstraint(
            "expires_at > created_at AND expires_at <= created_at + interval '5 minutes'",
            name="time_window",
        ),
        Index(
            "ix_browser_authentications_tenant_principal_profile",
            "tenant_id",
            "principal_id",
            "profile_id",
            "created_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text)
    principal_id: Mapped[str] = mapped_column(Text)
    profile_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("browser_profiles.id", ondelete="CASCADE")
    )
    status: Mapped[str] = mapped_column(Text)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ProcessEventRow(Base):
    __tablename__ = "process_events"
    __table_args__ = (
        Index("ix_process_events_type_created", "event_type", "created_at"),
        Index(
            "ix_process_events_diagnostics_scope",
            "event_type",
            text("(payload ->> 'tenant_id')"),
            text("(payload ->> 'principal_id')"),
            text("(payload ->> 'session_id')"),
            text("created_at DESC"),
            text("id DESC"),
        ),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    event_type: Mapped[str] = mapped_column(Text)
    payload_schema_version: Mapped[int] = mapped_column(Integer)
    actor_type: Mapped[str] = mapped_column(Text)
    actor_id: Mapped[str | None] = mapped_column(Text)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    derivation_key: Mapped[str] = mapped_column(Text, unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class EvalScenarioRunRow(Base):
    __tablename__ = "eval_scenario_runs"
    __table_args__ = (
        UniqueConstraint(
            "scenario_id",
            "build_ref",
            "judge_version",
            "repeat_index",
            name="uq_eval_scenario_run_build_repeat",
        ),
        Index("ix_eval_scenario_runs_suite_build", "suite", "build_ref", "judge_version"),
        Index("ix_eval_scenario_runs_started", "started_at"),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    scenario_id: Mapped[str] = mapped_column(Text)
    suite: Mapped[str] = mapped_column(Text)
    repeat_index: Mapped[int] = mapped_column(Integer)
    run_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True))
    judge_version: Mapped[str] = mapped_column(Text)
    build_ref: Mapped[str] = mapped_column(Text)
    score: Mapped[Decimal | None] = mapped_column(Numeric)
    ceiling_hit: Mapped[str | None] = mapped_column(Text)
    policy_failures: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    cost_usd: Mapped[Decimal] = mapped_column(Numeric)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class EvalScenarioAttemptCostRow(Base):
    __tablename__ = "eval_scenario_attempt_costs"
    __table_args__ = (
        Index("ix_eval_scenario_attempt_costs_started", "started_at"),
        Index("ix_eval_scenario_attempt_costs_scenario_run", "scenario_run_id"),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    scenario_run_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("eval_scenario_runs.id", ondelete="CASCADE"),
    )
    cost_usd: Mapped[Decimal] = mapped_column(Numeric)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class EvalCriterionScoreRow(Base):
    __tablename__ = "eval_criterion_scores"
    __table_args__ = (
        UniqueConstraint("scenario_run_id", "criterion", name="uq_eval_criterion_scenario_run"),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    scenario_run_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("eval_scenario_runs.id", ondelete="CASCADE"),
    )
    criterion: Mapped[str] = mapped_column(Text)
    observation: Mapped[str] = mapped_column(Text)
    value: Mapped[Decimal] = mapped_column(Numeric)


class ArtifactRow(Base):
    __tablename__ = "artifacts"
    __table_args__ = (
        Index("ix_artifacts_expires_at", "expires_at"),
        Index(
            "ix_artifacts_general_expires_at",
            "expires_at",
            postgresql_where=text("origin <> 'trajectory_export' AND expires_at IS NOT NULL"),
        ),
        Index(
            "ix_artifacts_upload_ingest_pending",
            "created_at",
            postgresql_where=text("(metadata ->> 'auto_ingest') = 'pending'"),
        ),
        CheckConstraint(
            "run_id IS NOT NULL OR origin IN ('upload', 'knowledge_source')",
            name="run_or_upload",
        ),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text)
    principal_id: Mapped[str] = mapped_column(Text)
    session_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("sessions.id", ondelete="CASCADE")
    )
    run_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("runs.id", ondelete="CASCADE")
    )
    name: Mapped[str] = mapped_column(Text)
    media_type: Mapped[str] = mapped_column(Text)
    storage_uri: Mapped[str] = mapped_column(Text)
    sha256: Mapped[str] = mapped_column(String(64))
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    origin: Mapped[str] = mapped_column(Text, server_default=text("'trajectory_export'"))
    trust: Mapped[str] = mapped_column(Text, server_default=text("'external_untrusted'"))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    metadata_json: Mapped[dict[str, Any]] = mapped_column(
        "metadata", JSONB, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class IdempotencyKeyRow(Base):
    __tablename__ = "idempotency_keys"
    __table_args__ = (Index("ix_idempotency_keys_expires_at", "expires_at"),)

    tenant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    principal_id: Mapped[str] = mapped_column(Text, primary_key=True)
    key: Mapped[str] = mapped_column(Text, primary_key=True)
    request_hash: Mapped[str] = mapped_column(String(64))
    run_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("runs.id", ondelete="CASCADE")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class RunPendingInputRow(Base):
    """A follow-up held until its run reads or drops it (ADR-0324)."""

    __tablename__ = "run_pending_inputs"
    __table_args__ = (Index("ix_run_pending_inputs_run_id_position", "run_id", "position"),)

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    # Arrival order: identifiers and timestamps do not order concurrent inserts.
    position: Mapped[int] = mapped_column(BigInteger, Identity(always=True))
    tenant_id: Mapped[str] = mapped_column(Text)
    principal_id: Mapped[str] = mapped_column(Text)
    # The key is to the session, not the run: an insert's key check must not
    # wait on the run row, which the run's worker locks before the session's.
    session_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("sessions.id", ondelete="CASCADE")
    )
    run_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True))
    content: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    request_hash: Mapped[str | None] = mapped_column(String(64))


class ProjectionWatermarkRow(Base):
    __tablename__ = "projection_watermarks"

    projection_name: Mapped[str] = mapped_column(Text, primary_key=True)
    scope: Mapped[str] = mapped_column(Text, primary_key=True, server_default=text("''"))
    watermark_seq: Mapped[int] = mapped_column(BigInteger)
    builder_version: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class DerivedEventKeyRow(Base):
    __tablename__ = "derived_event_keys"

    derivation_key: Mapped[str] = mapped_column(Text, primary_key=True)
    event_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("events.id", ondelete="CASCADE"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class SessionHistoryItemRow(Base):
    __tablename__ = "session_history_items"

    session_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("sessions.id", ondelete="CASCADE"), primary_key=True
    )
    sequence: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    item_index: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    item: Mapped[dict[str, Any]] = mapped_column(JSONB)
    erasure_cleaned: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    builder_version: Mapped[str] = mapped_column(Text)


class TrajectoryProjectionRow(Base):
    __tablename__ = "trajectory_projection"

    run_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("runs.id", ondelete="CASCADE"), primary_key=True
    )
    first_sequence: Mapped[int] = mapped_column(BigInteger)
    last_sequence: Mapped[int] = mapped_column(BigInteger)
    terminal: Mapped[bool] = mapped_column(Boolean)
    builder_version: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ExportConsentRow(Base):
    __tablename__ = "export_consent"

    tenant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    principal_id: Mapped[str] = mapped_column(Text, primary_key=True)
    granted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    withdrawn_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TrajectoryExportRow(Base):
    __tablename__ = "trajectory_exports"
    __table_args__ = (
        UniqueConstraint("run_id", name="uq_trajectory_exports_run"),
        Index("ix_trajectory_exports_tenant_principal", "tenant_id", "principal_id"),
    )

    export_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text)
    principal_id: Mapped[str] = mapped_column(Text)
    run_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("runs.id", ondelete="CASCADE")
    )
    artifact_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("artifacts.id", ondelete="CASCADE")
    )
    builder_version: Mapped[str] = mapped_column(Text)
    ruleset_version: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ModelPriceRow(Base):
    __tablename__ = "model_prices"
    __table_args__ = (
        UniqueConstraint("provider", "model", "effective_at", name="uq_model_prices_effective"),
    )

    price_id: Mapped[str] = mapped_column(Text, primary_key=True)
    provider: Mapped[str] = mapped_column(Text)
    model: Mapped[str] = mapped_column(Text)
    input_per_mtok: Mapped[Decimal] = mapped_column(Numeric(20, 10))
    cached_input_per_mtok: Mapped[Decimal] = mapped_column(Numeric(20, 10))
    cache_write_per_mtok: Mapped[Decimal | None] = mapped_column(Numeric(20, 10))
    output_per_mtok: Mapped[Decimal] = mapped_column(Numeric(20, 10))
    reasoning_per_mtok: Mapped[Decimal | None] = mapped_column(Numeric(20, 10))
    reasoning_priced_separately: Mapped[bool] = mapped_column(Boolean)
    source: Mapped[str] = mapped_column(Text)
    effective_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ModelCallRow(Base):
    __tablename__ = "model_calls"
    __table_args__ = (
        Index("ix_model_calls_run_step_attempt", "run_id", "step_number", "attempt_number"),
        Index("ix_model_calls_tenant_started", "tenant_id", "started_at"),
        Index("ix_model_calls_session", "session_id"),
        Index("ix_model_calls_tenant_response", "tenant_id", "response_id"),
    )

    attempt_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    run_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("runs.id", ondelete="CASCADE")
    )
    session_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("sessions.id", ondelete="CASCADE")
    )
    tenant_id: Mapped[str] = mapped_column(Text)
    step_number: Mapped[int] = mapped_column(Integer)
    attempt_number: Mapped[int] = mapped_column(Integer)
    provider: Mapped[str] = mapped_column(Text)
    model: Mapped[str] = mapped_column(Text)
    model_policy: Mapped[str] = mapped_column(Text)
    registry_version: Mapped[str] = mapped_column(Text)
    prefix_sha256: Mapped[str] = mapped_column(String(64))
    input_tokens: Mapped[int] = mapped_column(Integer)
    cached_input_tokens: Mapped[int] = mapped_column(Integer)
    cache_write_tokens: Mapped[int] = mapped_column(Integer)
    output_tokens: Mapped[int] = mapped_column(Integer)
    reasoning_tokens: Mapped[int | None] = mapped_column(Integer)
    cost: Mapped[Decimal] = mapped_column(Numeric(20, 10))
    cost_source: Mapped[str] = mapped_column(Text)
    price_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("model_prices.price_id", ondelete="SET NULL")
    )
    stop_reason: Mapped[str | None] = mapped_column(Text)
    error_kind: Mapped[str | None] = mapped_column(Text)
    provider_api: Mapped[str] = mapped_column(Text, server_default=text("'chat_completions'"))
    response_id: Mapped[str | None] = mapped_column(Text)
    request_id: Mapped[str | None] = mapped_column(Text)
    resolved_model: Mapped[str | None] = mapped_column(Text)
    cache_breakpoints_sent: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    cache_breakpoints_dropped: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class SkillRow(Base):
    __tablename__ = "skills"
    __table_args__ = (UniqueConstraint("tenant_id", "name", name="uq_skills_tenant_name"),)

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text)
    name: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ChatSkillRow(Base):
    __tablename__ = "chat_skills"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id", "name"], ["skills.tenant_id", "skills.name"]),
    )

    tenant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    principal_id: Mapped[str] = mapped_column(Text, primary_key=True)
    name: Mapped[str] = mapped_column(Text, primary_key=True)
    position: Mapped[int] = mapped_column(BigInteger, Identity())


class SkillRevisionRow(Base):
    __tablename__ = "skill_revisions"
    __table_args__ = (
        UniqueConstraint("skill_id", "revision", name="uq_skill_revisions_skill_revision"),
        Index(
            "uq_skill_revisions_authoring_invocation",
            "authored_by_invocation_id",
            unique=True,
            postgresql_where=text("authored_by_invocation_id IS NOT NULL"),
        ),
        Index(
            "uq_skill_revisions_archive_invocation",
            "archived_by_invocation_id",
            unique=True,
            postgresql_where=text("archived_by_invocation_id IS NOT NULL"),
        ),
        Index(
            "ix_skill_revisions_skill_status_revision_desc",
            "skill_id",
            "status",
            text("revision DESC"),
        ),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    skill_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("skills.id", ondelete="CASCADE")
    )
    revision: Mapped[int] = mapped_column(Integer)
    version: Mapped[str] = mapped_column(Text)
    description: Mapped[str] = mapped_column(Text)
    required_tools: Mapped[list[str]] = mapped_column(JSONB)
    body: Mapped[str] = mapped_column(Text)
    body_tokens: Mapped[int] = mapped_column(Integer)
    content_sha256: Mapped[str] = mapped_column(String(64))
    package_key: Mapped[str] = mapped_column(Text)
    package_bytes: Mapped[int] = mapped_column(BigInteger)
    file_count: Mapped[int] = mapped_column(Integer)
    trust: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    authored_by_run_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("runs.id", ondelete="RESTRICT")
    )
    authored_by_principal_id: Mapped[str | None] = mapped_column(Text)
    authored_by_invocation_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True))
    authoring_idempotency_key: Mapped[str | None] = mapped_column(Text)
    archived_by_invocation_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True))
    archive_idempotency_key: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class MCPServerRow(Base):
    __tablename__ = "mcp_servers"
    __table_args__ = (
        UniqueConstraint("tenant_id", "server_id", name="uq_mcp_servers_tenant_server"),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text)
    server_id: Mapped[str] = mapped_column(Text)
    transport: Mapped[str] = mapped_column(Text)
    endpoint: Mapped[str] = mapped_column(Text)
    operator_configured: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    auth_scheme: Mapped[str] = mapped_column(Text)
    auth_name: Mapped[str | None] = mapped_column(Text)
    credential_ref: Mapped[str | None] = mapped_column(Text)
    token_endpoint: Mapped[str | None] = mapped_column(Text)
    token_scopes: Mapped[list[str]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    side_effect: Mapped[str] = mapped_column(Text)
    risk: Mapped[str] = mapped_column(Text)
    idempotency: Mapped[str] = mapped_column(Text)
    required_scopes: Mapped[list[str]] = mapped_column(JSONB)
    timeout_seconds: Mapped[int] = mapped_column(Integer)
    maximum_output_bytes: Mapped[int] = mapped_column(BigInteger)
    enabled: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    owner_managed: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class MCPServerAuthorizationRow(Base):
    """One owner-added server's sealed sign-in (ADR-0255)."""

    __tablename__ = "mcp_server_authorizations"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "server_id"],
            ["mcp_servers.tenant_id", "mcp_servers.server_id"],
            name="fk_mcp_server_authorizations_server",
            ondelete="CASCADE",
        ),
        # The callback finds its sign-in by state; at most one row holds a state.
        Index(
            "uq_mcp_server_authorizations_pending_state",
            "tenant_id",
            "pending_state_hash",
            unique=True,
            postgresql_where=text("pending_state_hash IS NOT NULL"),
        ),
    )

    tenant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    server_id: Mapped[str] = mapped_column(Text, primary_key=True)
    metadata_document: Mapped[dict[str, Any]] = mapped_column("metadata", JSONB)
    redirect_uri: Mapped[str | None] = mapped_column(Text)
    client_id: Mapped[str | None] = mapped_column(Text)
    client_secret_sealed: Mapped[str | None] = mapped_column(Text)
    client_auth_method: Mapped[str | None] = mapped_column(Text)
    access_token_sealed: Mapped[str | None] = mapped_column(Text)
    access_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    refresh_token_sealed: Mapped[str | None] = mapped_column(Text)
    signed_in_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    signed_in_by: Mapped[str | None] = mapped_column(Text)
    pending_state_hash: Mapped[str | None] = mapped_column(String(64))
    pending_verifier_sealed: Mapped[str | None] = mapped_column(Text)
    pending_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    pending_principal_id: Mapped[str | None] = mapped_column(Text)
    exchanging_state_hash: Mapped[str | None] = mapped_column(String(64))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class MCPToolCatalogRow(Base):
    __tablename__ = "mcp_tool_catalog"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "server_id"],
            ["mcp_servers.tenant_id", "mcp_servers.server_id"],
            name="fk_mcp_tool_catalog_tenant_server_mcp_servers",
            ondelete="CASCADE",
        ),
        UniqueConstraint(
            "tenant_id",
            "server_id",
            "catalog_hash",
            "remote_name",
            name="uq_mcp_catalog_generation_tool",
        ),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text)
    server_id: Mapped[str] = mapped_column(Text)
    catalog_hash: Mapped[str] = mapped_column(String(64))
    remote_name: Mapped[str] = mapped_column(Text)
    registry_name: Mapped[str] = mapped_column(Text)
    input_schema: Mapped[dict[str, Any]] = mapped_column(JSONB)
    discovered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    withdrawn_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class MemoryVectorRow(Base):
    __tablename__ = "memory_vectors"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "principal_id", "belief_id"],
            ["memories.tenant_id", "memories.principal_id", "memories.id"],
            ondelete="CASCADE",
        ),
        CheckConstraint("content_revision > 0 AND creation_sequence > 0", name="source_version"),
        CheckConstraint("historical_revision >= 0", name="historical_revision"),
        CheckConstraint("vector_dims(embedding) = (space->>'dimensions')::int", name="dimensions"),
    )
    tenant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    principal_id: Mapped[str] = mapped_column(Text, primary_key=True)
    belief_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    space_key: Mapped[str] = mapped_column(Text, primary_key=True)
    historical_revision: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, server_default=text("0")
    )
    space: Mapped[dict[str, Any]] = mapped_column(JSONB)
    content_revision: Mapped[int] = mapped_column(BigInteger)
    creation_sequence: Mapped[int] = mapped_column(BigInteger)
    content_digest: Mapped[str] = mapped_column(Text)
    embedding: Mapped[list[float]] = mapped_column(VECTOR())


class MemoryRow(Base):
    content_revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    creation_sequence: Mapped[int] = mapped_column(BigInteger)
    __tablename__ = "memories"
    __table_args__ = (
        Index(
            "ix_memories_recon_creation",
            "tenant_id",
            "principal_id",
            "creation_sequence",
            "id",
            unique=True,
        ),
        UniqueConstraint("tenant_id", "principal_id", "id", name="uq_memories_tenant_principal_id"),
        Index(
            "ix_memories_principal_live_position",
            "tenant_id",
            "principal_id",
            "status",
            text("store_position DESC"),
        ),
        Index(
            "ix_memories_principal_idle",
            "tenant_id",
            "principal_id",
            "status",
            "last_evidence_at",
        ),
        Index(
            "ix_memories_fts",
            text("to_tsvector('simple'::regconfig, (subject || ' '::text) || statement)"),
            postgresql_using="gin",
        ),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text)
    principal_id: Mapped[str] = mapped_column(Text)
    scope: Mapped[str] = mapped_column(Text)
    subject: Mapped[str] = mapped_column(Text)
    statement: Mapped[str] = mapped_column(Text)
    source_session_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("sessions.id", ondelete="RESTRICT")
    )
    source_event_ids: Mapped[list[int]] = mapped_column(JSONB)
    confidence: Mapped[float] = mapped_column(Float)
    sensitivity: Mapped[str] = mapped_column(Text)
    valid_from: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(Text)
    erasure_pending: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false")
    )
    belief_type: Mapped[str] = mapped_column(Text)
    polarity: Mapped[str] = mapped_column(Text)
    portability: Mapped[str] = mapped_column(Text)
    origin_scopes: Mapped[list[str]] = mapped_column(JSONB)
    corroboration_count: Mapped[int] = mapped_column(Integer)
    claim_kind: Mapped[str] = mapped_column(Text)
    derivation: Mapped[str] = mapped_column(Text)
    longevity: Mapped[str] = mapped_column(Text)
    last_evidence_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    evidence_count: Mapped[int] = mapped_column(Integer)
    lifecycle_policy_version: Mapped[str] = mapped_column(Text)
    last_reinforced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    valid_to: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    superseded_by: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("memories.id", ondelete="SET NULL")
    )
    conflicts_with: Mapped[list[str]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    predicate_key: Mapped[str | None] = mapped_column(Text)
    attribution_host: Mapped[str | None] = mapped_column(Text)
    flagged_for_review: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    formation_run_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True))
    consolidation_policy_version: Mapped[str] = mapped_column(Text)
    authority: Mapped[str] = mapped_column(Text)
    utility: Mapped[float] = mapped_column(Float, server_default=text("0"))
    delivered_count: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    cited_count: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    usage_accounting_version: Mapped[str | None] = mapped_column(Text)
    store_position: Mapped[int] = mapped_column(BigInteger, unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class IntegratedEpisodeRow(Base):
    __tablename__ = "integrated_episodes"
    __table_args__ = (
        Index(
            "ix_episodes_erasure_pending",
            "tenant_id",
            "principal_id",
            "id",
            postgresql_where=text("erasure_pending"),
        ),
        UniqueConstraint(
            "tenant_id",
            "principal_id",
            "derivation_key",
            name="uq_integrated_episodes_owner_derivation",
        ),
        Index(
            "ix_integrated_episodes_owner_session_source",
            "tenant_id",
            "principal_id",
            "session_id",
            "source_started_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text)
    principal_id: Mapped[str] = mapped_column(Text)
    session_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("sessions.id", ondelete="CASCADE")
    )
    source_event_ids: Mapped[list[int]] = mapped_column(JSONB)
    source_started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    source_ended_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    narrative: Mapped[str] = mapped_column(Text)
    erasure_pending: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    subjects: Mapped[list[str]] = mapped_column(JSONB)
    integration_policy_version: Mapped[str] = mapped_column(Text)
    derivation_key: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class MemoryRevisionRow(Base):
    content_revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    creation_sequence: Mapped[int] = mapped_column(BigInteger)
    __tablename__ = "memory_revisions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "principal_id", "belief_id"],
            ["memories.tenant_id", "memories.principal_id", "memories.id"],
            name="fk_memory_revisions_tenant_id_memories",
            ondelete="CASCADE",
        ),
        Index(
            "ix_memory_revision_recorded",
            "tenant_id",
            "principal_id",
            "belief_id",
            "recorded_at",
            "id",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text)
    principal_id: Mapped[str] = mapped_column(Text)
    belief_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True))
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)


class MemoryRejectionRow(Base):
    __tablename__ = "memory_rejections"
    __table_args__ = (
        Index("ix_memory_rejections_principal", "tenant_id", "principal_id", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text)
    principal_id: Mapped[str] = mapped_column(Text)
    belief_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True))
    kind: Mapped[str] = mapped_column(Text)
    subject: Mapped[str] = mapped_column(Text)
    statement: Mapped[str | None] = mapped_column(Text)
    statement_sha256: Mapped[str] = mapped_column(String(64))
    belief_type: Mapped[str] = mapped_column(Text)
    scope: Mapped[str] = mapped_column(Text)
    replacement_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True))
    trace_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ConsolidationRunRow(Base):
    __tablename__ = "consolidation_runs"

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text)
    principal_id: Mapped[str] = mapped_column(Text)
    trigger: Mapped[str] = mapped_column(Text)
    scope: Mapped[str] = mapped_column(Text)
    session_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("sessions.id", ondelete="SET NULL")
    )
    watermark_before: Mapped[int] = mapped_column(BigInteger)
    watermark_after: Mapped[int] = mapped_column(BigInteger)
    model: Mapped[str] = mapped_column(Text)
    policy_version: Mapped[str] = mapped_column(Text)
    candidates_proposed: Mapped[int] = mapped_column(Integer)
    committed: Mapped[int] = mapped_column(Integer)
    reinforced: Mapped[int] = mapped_column(Integer)
    superseded: Mapped[int] = mapped_column(Integer)
    rejected: Mapped[int] = mapped_column(Integer)
    decision_counts: Mapped[dict[str, int]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )
    episode_count: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    provider_call_count: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    fallback_stages: Mapped[list[str]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    provider_stage_metrics: Mapped[dict[str, dict[str, int | str | None]]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ConsolidationWatermarkRow(Base):
    __tablename__ = "consolidation_watermarks"

    tenant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    principal_id: Mapped[str] = mapped_column(Text, primary_key=True)
    session_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("sessions.id", ondelete="CASCADE"), primary_key=True
    )
    sequence: Mapped[int] = mapped_column(BigInteger)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class RecallTraceRow(Base):
    __tablename__ = "recall_traces"
    __table_args__ = (
        Index("ix_recall_traces_turn", "turn_id", "created_at"),
        Index("ix_recall_traces_trace_gin", "trace", postgresql_using="gin"),
        Index("ix_recall_traces_operator_expiry", "operator_fields_expire_at"),
        Index("ix_recall_traces_owner_created", "tenant_id", "principal_id", "created_at"),
        Index(
            "ix_traces_erasure_pending",
            "tenant_id",
            "principal_id",
            "id",
            postgresql_where=text("erasure_pending"),
        ),
        Index(
            "ix_traces_people_references",
            text("people_reference_ids(trace::text)"),
            postgresql_using="gin",
        ),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text)
    principal_id: Mapped[str] = mapped_column(Text)
    session_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("sessions.id", ondelete="CASCADE")
    )
    turn_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True))
    trace: Mapped[dict[str, Any]] = mapped_column(JSONB)
    # Identifier-free aggregates for the recall health report; null on traces
    # recorded before the column existed.
    summary: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    erasure_pending: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    operator_fields_expire_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class KnowledgeDocumentRow(Base):
    __tablename__ = "knowledge_documents"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "document_id", "version", name="uq_knowledge_document_version"
        ),
        Index(
            "ix_knowledge_documents_live",
            "tenant_id",
            "document_id",
            "valid_to",
        ),
    )

    row_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    document_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True))
    tenant_id: Mapped[str] = mapped_column(Text)
    ingested_by_principal_id: Mapped[str] = mapped_column(Text)
    visibility: Mapped[str] = mapped_column(Text)
    project_scope: Mapped[str | None] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text)
    source_artifact_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("artifacts.id", ondelete="RESTRICT")
    )
    media_type: Mapped[str] = mapped_column(Text)
    doc_date: Mapped[date | None] = mapped_column(Date)
    authority: Mapped[str] = mapped_column(Text)
    version: Mapped[int] = mapped_column(Integer)
    chunker_version: Mapped[str] = mapped_column(Text)
    superseded_by: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("knowledge_documents.row_id", ondelete="SET NULL")
    )
    valid_from: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    valid_to: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ingested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    sensitivity: Mapped[str] = mapped_column(Text)


class KnowledgeChunkRow(Base):
    __tablename__ = "knowledge_chunks"
    __table_args__ = (
        UniqueConstraint("document_row_id", "ordinal", name="uq_knowledge_chunk_document_ordinal"),
        Index(
            "ix_knowledge_chunks_fts",
            text("to_tsvector('simple'::regconfig, (heading_path::text || ' '::text) || text)"),
            postgresql_using="gin",
        ),
    )

    chunk_id: Mapped[str] = mapped_column(Text, primary_key=True)
    document_row_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("knowledge_documents.row_id", ondelete="CASCADE")
    )
    document_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True))
    version: Mapped[int] = mapped_column(Integer)
    ordinal: Mapped[int] = mapped_column(Integer)
    heading_path: Mapped[list[str]] = mapped_column(JSONB)
    text: Mapped[str] = mapped_column(Text)
    tokens: Mapped[int] = mapped_column(Integer)
    contains_instruction_like_text: Mapped[bool] = mapped_column(Boolean)
    content_sha256: Mapped[str] = mapped_column(String(64))


class KnowledgeChunkVectorRow(Base):
    """A chunk's derived vector in one embedding space (knowledge-documents.md, "Indexing")."""

    __tablename__ = "knowledge_chunk_vectors"
    __table_args__ = (
        CheckConstraint("vector_dims(embedding) = (space->>'dimensions')::int", name="dimensions"),
    )

    chunk_id: Mapped[str] = mapped_column(
        Text, ForeignKey("knowledge_chunks.chunk_id", ondelete="CASCADE"), primary_key=True
    )
    space_key: Mapped[str] = mapped_column(Text, primary_key=True)
    # Which window of the chunk the vector embeds; a chunk the encoder admits
    # whole has one, zero. A reserved word in SQL, quoted by the dialect.
    window: Mapped[int] = mapped_column(Integer, primary_key=True, server_default=text("0"))
    space: Mapped[dict[str, Any]] = mapped_column(JSONB)
    text_version: Mapped[str] = mapped_column(Text)
    embedding: Mapped[list[float]] = mapped_column(VECTOR())


class ScheduleRow(Base):
    __tablename__ = "schedules"
    __table_args__ = (
        CheckConstraint(
            "state IN ('ACTIVE','PAUSED','COMPLETED','CANCELLED')",
            name="schedule_state_values",
        ),
        CheckConstraint(
            "(state = 'PAUSED' AND pause_reason IN ('user','failure_limit')) OR "
            "(state <> 'PAUSED' AND pause_reason IS NULL)",
            name="schedule_pause_reason_consistency",
        ),
        CheckConstraint("current_revision > 0", name="schedule_revision_positive"),
        CheckConstraint("consecutive_failures >= 0", name="schedule_failures_nonnegative"),
        CheckConstraint(
            "state NOT IN ('COMPLETED','CANCELLED') OR next_fire_at IS NULL",
            name="schedule_terminal_not_due",
        ),
        Index("ix_schedules_due", "state", "next_fire_at"),
        Index(
            "ix_schedules_terminal_retention",
            "tenant_id",
            "updated_at",
            "id",
            postgresql_where=text("state IN ('COMPLETED','CANCELLED')"),
        ),
        Index(
            "ix_schedules_tenant_principal_updated",
            "tenant_id",
            "principal_id",
            "updated_at",
            "id",
        ),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text)
    principal_id: Mapped[str] = mapped_column(Text)
    state: Mapped[str] = mapped_column(String(32))
    pause_reason: Mapped[str | None] = mapped_column(Text)
    current_revision: Mapped[int] = mapped_column(Integer)
    next_fire_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    consecutive_failures: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ScheduleRevisionRow(Base):
    __tablename__ = "schedule_revisions"

    schedule_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("schedules.id", ondelete="RESTRICT"), primary_key=True
    )
    revision: Mapped[int] = mapped_column(Integer, primary_key=True)
    definition: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_by_principal_id: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ScheduleOccurrenceRow(Base):
    __tablename__ = "schedule_occurrences"
    __table_args__ = (
        ForeignKeyConstraint(
            ["schedule_id", "schedule_revision"],
            ["schedule_revisions.schedule_id", "schedule_revisions.revision"],
            name="fk_schedule_occurrences_revision",
            ondelete="RESTRICT",
        ),
        # ADR-0225 part C: a cadence instant is unique per schedule; a manual
        # run's nominal instant is its request time, and its key is unique.
        Index(
            "uq_schedule_occurrences_scheduled_nominal",
            "schedule_id",
            "nominal_fire_at",
            unique=True,
            postgresql_where=text("trigger = 'SCHEDULED'"),
        ),
        CheckConstraint(
            "trigger IN ('SCHEDULED','MANUAL')",
            name="schedule_occurrence_trigger_values",
        ),
        CheckConstraint(
            "(trigger = 'MANUAL') = (manual_request_key IS NOT NULL)",
            name="schedule_occurrence_manual_key",
        ),
        Index(
            "uq_schedule_occurrences_manual_request",
            "schedule_id",
            "manual_request_key",
            unique=True,
            postgresql_where=text("manual_request_key IS NOT NULL"),
        ),
        CheckConstraint(
            "disposition IN ('MATERIALIZED','MISSED','SKIPPED_OVERLAP',"
            "'AUTHORIZATION_FAILED','CONFIGURATION_FAILED')",
            name="schedule_occurrence_disposition_values",
        ),
        CheckConstraint(
            "(disposition = 'MATERIALIZED' AND authority_version IS NOT NULL "
            "AND materialized_at IS NOT NULL AND reason_code IS NULL "
            "AND materialized_at >= nominal_fire_at AND ((links_erased_at IS NULL "
            "AND session_id IS NOT NULL AND run_id IS NOT NULL) OR "
            "(links_erased_at IS NOT NULL AND session_id IS NULL AND run_id IS NULL "
            "AND links_erased_at >= materialized_at))) OR "
            "(disposition <> 'MATERIALIZED' AND session_id IS NULL AND run_id IS NULL "
            "AND materialized_at IS NULL AND links_erased_at IS NULL "
            "AND reason_code IS NOT NULL)",
            name="schedule_occurrence_links_consistent",
        ),
        Index("ix_schedule_occurrences_history", "schedule_id", "nominal_fire_at"),
        Index(
            "uq_schedule_occurrences_run_id",
            "run_id",
            unique=True,
            postgresql_where=text("run_id IS NOT NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    schedule_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True))
    schedule_revision: Mapped[int] = mapped_column(Integer)
    nominal_fire_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    disposition: Mapped[str] = mapped_column(String(32))
    session_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("sessions.id", ondelete="RESTRICT", deferrable=True, initially="DEFERRED"),
    )
    run_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("runs.id", ondelete="RESTRICT", deferrable=True, initially="DEFERRED"),
    )
    reason_code: Mapped[str | None] = mapped_column(Text)
    authority_version: Mapped[str | None] = mapped_column(Text)
    materialized_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    links_erased_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    trigger: Mapped[str] = mapped_column(String(16), server_default="SCHEDULED")
    manual_request_key: Mapped[str | None] = mapped_column(Text)


class ScheduleIdempotencyKeyRow(Base):
    __tablename__ = "schedule_idempotency_keys"

    tenant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    principal_id: Mapped[str] = mapped_column(Text, primary_key=True)
    key: Mapped[str] = mapped_column(Text, primary_key=True)
    request_hash: Mapped[str] = mapped_column(String(64))
    schedule_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("schedules.id", ondelete="RESTRICT")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class DeviceRow(Base):
    __tablename__ = "devices"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "principal_id",
            "client_device_id",
            name="uq_devices_principal_client_identity",
        ),
        CheckConstraint(
            "kind IN ('mobile','laptop','desktop','web','cli','surface')",
            name="device_kind_closed",
        ),
        CheckConstraint(
            "push_provider IS NULL OR push_provider IN ('apns','telegram','whatsapp')",
            name="device_push_provider_closed",
        ),
        CheckConstraint(
            "push_environment IS NULL OR push_environment IN ('sandbox','production')",
            name="device_push_environment_closed",
        ),
        CheckConstraint(
            "(push_provider IS NULL AND push_token IS NULL) OR "
            "(push_provider IS NOT NULL AND push_token IS NOT NULL)",
            name="device_push_routing_pair",
        ),
        CheckConstraint(
            "(push_provider = 'apns' AND push_environment IS NOT NULL) OR "
            "((push_provider IS NULL OR push_provider <> 'apns') "
            "AND push_environment IS NULL)",
            name="device_push_environment_provider",
        ),
        CheckConstraint(
            "(kind = 'surface' AND "
            "(push_provider IS NULL OR push_provider IN ('telegram','whatsapp'))) OR "
            "(kind <> 'surface' AND "
            "(push_provider IS NULL OR push_provider NOT IN ('telegram','whatsapp')))",
            name="device_surface_routing",
        ),
        CheckConstraint(
            "status IN ('active','revoked')",
            name="device_status_closed",
        ),
        CheckConstraint(
            "(status = 'revoked' AND revoked_at IS NOT NULL AND push_token IS NULL) OR "
            "(status = 'active' AND revoked_at IS NULL)",
            name="device_revocation_consistent",
        ),
        CheckConstraint(
            "jsonb_typeof(muted_kinds) = 'array' AND muted_kinds <@ "
            '\'["approval_requested","question_asked","run_failed",'
            '"schedule_run_finished","schedule_occurrence_skipped",'
            '"ops_alert","ops_recovered","test","device_invocation","call_finished"]\'::jsonb',
            name="device_muted_kinds_closed",
        ),
        CheckConstraint(
            "jsonb_typeof(capabilities) = 'array' AND ("
            "capabilities <@ '[\"device.sms.send\"]'::jsonb OR ("
            "kind IN ('desktop','laptop') AND platform = 'macos' "
            "AND jsonb_array_length(capabilities) BETWEEN 1 AND 24 "
            "AND NOT jsonb_path_exists(capabilities, "
            '\'$[*] ? (@.type() != "string" || !(@ like_regex '
            '"^device[.]folder[.](read|save|admin|write)_[a-f0-9]{32}$"))\')))',
            name="device_capabilities_closed",
        ),
        CheckConstraint(
            "kind <> 'surface' OR capabilities = '[]'::jsonb",
            name="device_surface_capabilities",
        ),
        Index(
            "uq_devices_active_push_token",
            "push_provider",
            "push_token",
            unique=True,
            postgresql_where=text("push_token IS NOT NULL AND status = 'active'"),
        ),
        Index(
            "ix_devices_tenant_principal_created",
            "tenant_id",
            "principal_id",
            "created_at",
            "id",
        ),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text)
    principal_id: Mapped[str] = mapped_column(Text)
    client_device_id: Mapped[str] = mapped_column(Text)
    name: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(String(32))
    platform: Mapped[str] = mapped_column(String(64))
    app_bundle_id: Mapped[str | None] = mapped_column(Text)
    push_provider: Mapped[str | None] = mapped_column(String(32))
    push_token: Mapped[str | None] = mapped_column(Text)
    push_environment: Mapped[str | None] = mapped_column(String(32))
    push_token_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    push_token_invalidated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    muted_kinds: Mapped[list[str]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    capabilities: Mapped[list[str]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    status: Mapped[str] = mapped_column(String(32))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class SurfacePairingCodeRow(Base):
    __tablename__ = "surface_pairing_codes"
    __table_args__ = (
        CheckConstraint("max_attempts > 0", name="surface_pairing_code_max_attempts_positive"),
        CheckConstraint(
            "attempts >= 0 AND attempts <= max_attempts",
            name="surface_pairing_code_attempts_bounded",
        ),
        CheckConstraint(
            "jsonb_typeof(granted_scopes) = 'array'",
            name="surface_pairing_code_scopes_array",
        ),
        CheckConstraint(
            "expires_at > created_at",
            name="surface_pairing_code_expiry_after_creation",
        ),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    surface_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("devices.id", ondelete="CASCADE")
    )
    tenant_id: Mapped[str] = mapped_column(Text)
    principal_id: Mapped[str] = mapped_column(Text)
    code_hash: Mapped[bytes] = mapped_column(LargeBinary)
    code_salt: Mapped[bytes] = mapped_column(LargeBinary)
    granted_scopes: Mapped[list[str]] = mapped_column(JSONB)
    label: Mapped[str | None] = mapped_column(Text)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    max_attempts: Mapped[int] = mapped_column(Integer)
    attempts: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_by_principal_id: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class SurfacePairingRow(Base):
    __tablename__ = "surface_pairings"
    __table_args__ = (
        CheckConstraint(
            "jsonb_typeof(granted_scopes) = 'array'",
            name="surface_pairing_scopes_array",
        ),
        CheckConstraint(
            "(revoked_at IS NULL AND revoked_by IS NULL) OR "
            "(revoked_at IS NOT NULL AND revoked_by IS NOT NULL)",
            name="surface_pairing_revocation_consistent",
        ),
        Index(
            "uq_surface_pairings_live_sender",
            "surface_id",
            "sender_id",
            unique=True,
            postgresql_where=text("revoked_at IS NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    surface_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("devices.id", ondelete="CASCADE")
    )
    tenant_id: Mapped[str] = mapped_column(Text)
    principal_id: Mapped[str] = mapped_column(Text)
    sender_id: Mapped[str] = mapped_column(Text)
    sender_label: Mapped[str | None] = mapped_column(Text)
    granted_scopes: Mapped[list[str]] = mapped_column(JSONB)
    paired_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_by: Mapped[str | None] = mapped_column(Text)
    last_message_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class SurfaceSenderLockoutRow(Base):
    __tablename__ = "surface_sender_lockouts"
    __table_args__ = (
        CheckConstraint("failed_attempts >= 0", name="surface_lockout_attempts_nonnegative"),
    )

    surface_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("devices.id", ondelete="CASCADE"),
        primary_key=True,
    )
    sender_id: Mapped[str] = mapped_column(Text, primary_key=True)
    failed_attempts: Mapped[int] = mapped_column(Integer)
    window_started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class SurfaceSessionRow(Base):
    __tablename__ = "surface_sessions"
    __table_args__ = (
        CheckConstraint(
            "rotated_at IS NULL OR rotated_at >= created_at",
            name="surface_session_rotation_consistent",
        ),
        CheckConstraint(
            "last_inbound_at IS NULL OR last_inbound_at >= created_at",
            name="surface_session_inbound_consistent",
        ),
        Index(
            "uq_surface_sessions_live_key",
            "surface_id",
            "external_key",
            unique=True,
            postgresql_where=text("rotated_at IS NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    surface_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("devices.id", ondelete="CASCADE")
    )
    tenant_id: Mapped[str] = mapped_column(Text)
    principal_id: Mapped[str] = mapped_column(Text)
    external_key: Mapped[str] = mapped_column(Text)
    session_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("sessions.id", ondelete="CASCADE")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_inbound_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    rotated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class SurfaceInboundReceiptRow(Base):
    __tablename__ = "surface_inbound_receipts"
    __table_args__ = (
        CheckConstraint(
            "disposition IN ('submitted','input_delivered','command_handled',"
            "'rejected_unpaired','rejected_locked','rejected_rate',"
            "'rejected_active_run','rejected_admission','ignored_media',"
            "'ignored_chat_kind','ignored_unreadable')",
            name="surface_receipt_disposition_closed",
        ),
    )

    surface_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("devices.id", ondelete="CASCADE"),
        primary_key=True,
    )
    external_update_id: Mapped[str] = mapped_column(Text, primary_key=True)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    disposition: Mapped[str] = mapped_column(String(32))
    session_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("sessions.id", ondelete="SET NULL")
    )
    run_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("runs.id", ondelete="SET NULL")
    )
    reason_code: Mapped[str | None] = mapped_column(Text)


class SurfaceReplyRow(Base):
    __tablename__ = "surface_replies"
    __table_args__ = (
        UniqueConstraint("run_id", name="uq_surface_replies_run_id"),
        CheckConstraint(
            "status IN ('pending','dispatched','failed')",
            name="surface_reply_status_closed",
        ),
        CheckConstraint(
            "chunks_total IS NULL OR chunks_total >= 0",
            name="surface_reply_chunks_total_nonnegative",
        ),
        CheckConstraint(
            "chunks_sent >= 0 AND (chunks_total IS NULL OR chunks_sent <= chunks_total)",
            name="surface_reply_chunks_sent_bounded",
        ),
        CheckConstraint("attempts >= 0", name="surface_reply_attempts_nonnegative"),
        CheckConstraint(
            "(claimed_by IS NULL AND claimed_until IS NULL) OR "
            "(claimed_by IS NOT NULL AND claimed_until IS NOT NULL)",
            name="surface_reply_claim_consistent",
        ),
        CheckConstraint(
            "(status = 'pending' AND settled_at IS NULL) OR "
            "(status <> 'pending' AND settled_at IS NOT NULL)",
            name="surface_reply_settlement_consistent",
        ),
        Index("ix_surface_replies_due", "status", "next_attempt_at"),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    surface_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("devices.id", ondelete="CASCADE")
    )
    tenant_id: Mapped[str] = mapped_column(Text)
    principal_id: Mapped[str] = mapped_column(Text)
    run_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("runs.id", ondelete="CASCADE")
    )
    chat_ref: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(32))
    chunks_total: Mapped[int | None] = mapped_column(Integer)
    chunks_sent: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    attempts: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    claimed_by: Mapped[str | None] = mapped_column(Text)
    claimed_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class DeviceRegistrationIdempotencyRow(Base):
    __tablename__ = "device_registration_idempotency_keys"

    tenant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    principal_id: Mapped[str] = mapped_column(Text, primary_key=True)
    key: Mapped[str] = mapped_column(Text, primary_key=True)
    request_hash: Mapped[str] = mapped_column(String(64))
    response: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class NotificationRunReceiptRow(Base):
    __tablename__ = "notification_run_receipts"
    __table_args__ = (Index("ix_notification_run_receipts_run", "run_id"),)

    tenant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    principal_id: Mapped[str] = mapped_column(Text, primary_key=True)
    run_id: Mapped[UUID] = mapped_column(
        ForeignKey("runs.id", ondelete="CASCADE"), primary_key=True
    )
    seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class NotificationOutboxRow(Base):
    __tablename__ = "notification_outbox"
    __table_args__ = (
        UniqueConstraint("dedupe_key", name="uq_notification_outbox_dedupe_key"),
        CheckConstraint(
            "kind IN ('approval_requested','question_asked','run_failed',"
            "'schedule_run_finished','schedule_occurrence_skipped','ops_alert',"
            "'ops_recovered','test','device_invocation','call_finished')",
            name="notification_kind_closed",
        ),
        CheckConstraint(
            "status IN ('pending','dispatched','superseded','expired','failed')",
            name="notification_status_closed",
        ),
        CheckConstraint("attempts >= 0", name="notification_attempts_nonnegative"),
        CheckConstraint("priority >= 0", name="notification_priority_nonnegative"),
        CheckConstraint(
            "(claimed_by IS NULL AND claimed_until IS NULL) OR "
            "(claimed_by IS NOT NULL AND claimed_until IS NOT NULL)",
            name="notification_claim_pair",
        ),
        CheckConstraint(
            "(status = 'pending' AND settled_at IS NULL) OR "
            "(status <> 'pending' AND settled_at IS NOT NULL)",
            name="notification_settlement_consistent",
        ),
        Index("ix_notification_outbox_due", "status", "next_attempt_at"),
        Index(
            "ix_notification_outbox_tenant_principal_created",
            "tenant_id",
            "principal_id",
            "created_at",
            "id",
        ),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text)
    principal_id: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(String(64))
    dedupe_key: Mapped[str] = mapped_column(Text)
    session_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True))
    run_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True))
    approval_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True))
    question_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True))
    schedule_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True))
    occurrence_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    priority: Mapped[int] = mapped_column(SmallInteger)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(32))
    attempts: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    claimed_by: Mapped[str | None] = mapped_column(Text)
    claimed_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class NotificationDeliveryRow(Base):
    __tablename__ = "notification_deliveries"
    __table_args__ = (
        UniqueConstraint(
            "notification_id",
            "device_id",
            "attempt",
            name="uq_notification_delivery_attempt",
        ),
        CheckConstraint("attempt > 0", name="notification_delivery_attempt_positive"),
        CheckConstraint(
            "outcome IN ('delivered','retry','unregistered','rejected','skipped')",
            name="notification_delivery_outcome_closed",
        ),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    notification_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("notification_outbox.id", ondelete="RESTRICT")
    )
    device_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("devices.id", ondelete="RESTRICT")
    )
    attempt: Mapped[int] = mapped_column(Integer)
    outcome: Mapped[str] = mapped_column(String(32))
    provider_reason: Mapped[str | None] = mapped_column(Text)
    provider_id: Mapped[str | None] = mapped_column(Text)
    attempted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class DelegationRow(Base):
    __tablename__ = "delegations"
    __table_args__ = (
        UniqueConstraint("invocation_id", name="uq_delegations_invocation"),
        CheckConstraint("depth >= 0", name="delegation_depth_nonnegative"),
        CheckConstraint(
            "status IN ('PENDING','RUNNING','JOINED','CANCELLED','REJECTED')",
            name="delegation_status_closed",
        ),
        CheckConstraint(
            "jsonb_typeof(brief) = 'object' AND jsonb_typeof(children) = 'array' "
            "AND jsonb_typeof(derived_limits) = 'array' "
            "AND jsonb_typeof(granted_scopes) = 'array'",
            name="delegation_documents_shaped",
        ),
        CheckConstraint(
            "(status = 'JOINED' AND joined_at IS NOT NULL AND result IS NOT NULL) OR "
            "(status <> 'JOINED' AND joined_at IS NULL AND result IS NULL)",
            name="delegation_join_consistent",
        ),
        Index("ix_delegations_parent_run", "parent_run_id"),
        Index(
            "ix_delegations_tenant_principal_created",
            "tenant_id",
            "principal_id",
            "created_at",
            "id",
        ),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text)
    principal_id: Mapped[str] = mapped_column(Text)
    parent_run_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("runs.id", ondelete="CASCADE")
    )
    parent_session_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("sessions.id", ondelete="CASCADE")
    )
    invocation_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("tool_invocations.id", ondelete="CASCADE")
    )
    depth: Mapped[int] = mapped_column(SmallInteger)
    brief: Mapped[dict[str, Any]] = mapped_column(JSONB)
    derived_limits: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    granted_scopes: Mapped[list[list[str]]] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(String(32))
    children: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    # SQL NULL, never JSON null: the join-consistency check reads IS NULL.
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    links_erased_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    joined_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ThreadFolderRow(Base):
    __tablename__ = "thread_folders"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "principal_id",
            "name_key",
            name="uq_thread_folders_principal_name_key",
        ),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text)
    principal_id: Mapped[str] = mapped_column(Text)
    name: Mapped[str] = mapped_column(Text)
    name_key: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class SessionFolderMembershipRow(Base):
    """One row per filed session: the primary key is the single-parent rule."""

    __tablename__ = "session_folder_memberships"
    __table_args__ = (Index("ix_session_folder_memberships_folder_id", "folder_id"),)

    session_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("sessions.id", ondelete="CASCADE"), primary_key=True
    )
    folder_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("thread_folders.id", ondelete="CASCADE")
    )
    tenant_id: Mapped[str] = mapped_column(Text)
    principal_id: Mapped[str] = mapped_column(Text)
    added_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ThreadFolderProposalRow(Base):
    __tablename__ = "thread_folder_proposals"
    __table_args__ = (
        Index(
            "ix_thread_folder_proposals_open",
            "tenant_id",
            "principal_id",
            "content_key",
            unique=True,
            postgresql_where=text("state = 'proposed'"),
        ),
        Index(
            "ix_thread_folder_proposals_principal_state",
            "tenant_id",
            "principal_id",
            "state",
        ),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text)
    principal_id: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text)
    proposed_name: Mapped[str | None] = mapped_column(Text)
    target_folder_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True))
    member_session_ids: Mapped[list[str]] = mapped_column(JSONB)
    rationale: Mapped[str | None] = mapped_column(Text)
    derivation: Mapped[str] = mapped_column(Text)
    content_key: Mapped[str] = mapped_column(Text)
    state: Mapped[str] = mapped_column(Text)
    withdrawal_reason: Mapped[str | None] = mapped_column(Text)
    resulting_folder_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ModelSettingsRow(Base):
    __tablename__ = "model_settings"
    __table_args__ = (CheckConstraint("version > 0", name="model_settings_version_positive"),)

    tenant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    principal_id: Mapped[str] = mapped_column(Text, primary_key=True)
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    chat_model_policy: Mapped[str] = mapped_column(Text)
    chat_reasoning_effort: Mapped[str | None] = mapped_column(Text)
    memory_model_policy: Mapped[str] = mapped_column(Text)
    memory_reasoning_effort: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class PersonaDocumentRow(Base):
    __tablename__ = "persona_documents"

    tenant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    principal_id: Mapped[str] = mapped_column(Text, primary_key=True)
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    entries: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    source: Mapped[str] = mapped_column(Text)
    source_nomination_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # ADR-0226 part A.
    voice: Mapped[str | None] = mapped_column(Text, nullable=True)
    traits: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )


class PersonaNominationRow(Base):
    __tablename__ = "persona_nominations"
    __table_args__ = (
        Index(
            "ix_persona_nominations_open",
            "tenant_id",
            "principal_id",
            "belief_id",
            unique=True,
            postgresql_where=text("state = 'nominated'"),
        ),
        Index(
            "ix_persona_nominations_principal_state",
            "tenant_id",
            "principal_id",
            "state",
        ),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text)
    principal_id: Mapped[str] = mapped_column(Text)
    belief_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True))
    statement: Mapped[str] = mapped_column(Text)
    belief_type: Mapped[str] = mapped_column(Text)
    authority: Mapped[str] = mapped_column(Text)
    confidence: Mapped[float] = mapped_column(Float)
    corroboration_count: Mapped[int] = mapped_column(Integer)
    sensitivity: Mapped[str] = mapped_column(Text)
    state: Mapped[str] = mapped_column(Text)
    consolidation_run_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True))
    nominated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    affirmed_version: Mapped[int | None] = mapped_column(Integer)


class DeviceInvocationRow(Base):
    __tablename__ = "device_invocations"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending','sent','cancelled','failed','expired')",
            name="status_closed",
        ),
        Index(
            "ix_device_invocations_device_status_created",
            "device_id",
            "status",
            "created_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text)
    device_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("devices.id", ondelete="CASCADE")
    )
    run_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("runs.id", ondelete="CASCADE")
    )
    tool_name: Mapped[str] = mapped_column(Text)
    arguments: Mapped[dict[str, Any]] = mapped_column(JSONB)
    output: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class DeviceIngestReceiptRow(Base):
    __tablename__ = "device_ingest_receipts"

    device_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("devices.id", ondelete="CASCADE"),
        primary_key=True,
    )
    channel: Mapped[str] = mapped_column(String(64), primary_key=True)
    digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    accepted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    session_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("sessions.id", ondelete="SET NULL")
    )
    run_id: Mapped[UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("runs.id", ondelete="SET NULL")
    )


class DeviceTriageSessionRow(Base):
    __tablename__ = "device_triage_sessions"

    device_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("devices.id", ondelete="CASCADE"),
        primary_key=True,
    )
    channel: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text)
    session_id: Mapped[UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("sessions.id", ondelete="CASCADE")
    )


class EmailRecordRow(Base):
    """Independent principal-scoped email projection or immutable-history record."""

    __tablename__ = "email_records"
    __table_args__ = (
        CheckConstraint("revision > 0", name="email_record_revision_positive"),
        CheckConstraint("jsonb_typeof(payload) = 'object'", name="email_record_payload_object"),
        Index("ix_email_records_owner_updated", "tenant_id", "principal_id", "updated_at"),
        Index(
            "ix_email_people_beliefs",
            text("people_reference_ids((payload->'memory_ids')::text)"),
            postgresql_using="gin",
        ),
        Index(
            "ix_email_erasure_pending",
            "tenant_id",
            "principal_id",
            "kind",
            "key",
            postgresql_where=text("erasure_pending"),
        ),
    )

    tenant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    principal_id: Mapped[str] = mapped_column(Text, primary_key=True)
    kind: Mapped[str] = mapped_column(Text, primary_key=True)
    key: Mapped[str] = mapped_column(Text(collation="C"), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    erasure_pending: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class CallRecordRow(Base):
    """Principal-scoped call, dispatch, receipt or reconciliation record."""

    __tablename__ = "call_records"
    __table_args__ = (
        CheckConstraint("revision > 0", name="call_record_revision_positive"),
        CheckConstraint("jsonb_typeof(payload) = 'object'", name="call_record_payload_object"),
        Index("ix_call_records_owner_updated", "tenant_id", "principal_id", "updated_at"),
    )

    tenant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    principal_id: Mapped[str] = mapped_column(Text, primary_key=True)
    kind: Mapped[str] = mapped_column(Text, primary_key=True)
    key: Mapped[str] = mapped_column(Text(collation="C"), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class PeopleHeadRow(Base):
    __tablename__ = "people_heads"
    __table_args__ = (
        Index("ix_people_head_sensitivity", "tenant_id", "principal_id", "sensitivity"),
        Index(
            "ix_people_head_hidden",
            "tenant_id",
            "principal_id",
            "id",
            postgresql_where=text("erased OR excluded"),
        ),
        Index(
            "ix_people_attribution_belief",
            "tenant_id",
            "principal_id",
            text("(memory_attribution->>'belief_id')"),
        ),
        Index(
            "ix_people_attribution_source",
            "tenant_id",
            "principal_id",
            text("(memory_attribution->>'source_id')"),
        ),
        CheckConstraint(
            "memory_attribution IS NULL OR jsonb_typeof(memory_attribution) = 'object'",
            name="people_attribution_object",
        ),
        CheckConstraint("revision > 0", name="people_head_revision_positive"),
        CheckConstraint("sensitivity BETWEEN 0 AND 3", name="people_head_sensitivity"),
        CheckConstraint(
            "kind IN ('person','identifier','source','mention','memory_link','organization',"
            "'relationship',"
            "'interaction','commitment','operation','erasure','import_job','merge_suggestion',"
            "'source_memory_link')",
            name="people_head_kind",
        ),
    )
    tenant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    principal_id: Mapped[str] = mapped_column(Text, primary_key=True)
    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    kind: Mapped[str] = mapped_column(Text)
    revision: Mapped[int] = mapped_column(Integer)
    sensitivity: Mapped[int] = mapped_column(Integer)
    erased: Mapped[bool] = mapped_column(Boolean, default=False)
    excluded: Mapped[bool] = mapped_column(Boolean, default=False)

    memory_attribution: Mapped[dict[str, Any] | None] = mapped_column(JSONB)


class PeopleRevisionRow(Base):
    __tablename__ = "people_revisions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "principal_id", "entity_id"],
            ["people_heads.tenant_id", "people_heads.principal_id", "people_heads.id"],
            ondelete="CASCADE",
        ),
        CheckConstraint("revision > 0", name="people_revision_positive"),
        CheckConstraint(
            "jsonb_typeof(payload) = 'object' AND payload->>'kind' = kind",
            name="people_revision_payload",
        ),
        CheckConstraint("sensitivity BETWEEN 0 AND 3", name="people_revision_sensitivity"),
        Index("ix_people_revision_kind_name", "tenant_id", "principal_id", "kind", "search_text"),
        Index(
            "ix_people_revision_belief",
            "tenant_id",
            "principal_id",
            text("(payload->>'belief_id')"),
        ),
        Index(
            "ix_people_revision_history",
            "tenant_id",
            "principal_id",
            "kind",
            "event_at",
            "entity_id",
        ),
        Index(
            "ix_people_revision_source_session", "tenant_id", "principal_id", "source_session_id"
        ),
    )
    tenant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    principal_id: Mapped[str] = mapped_column(Text, primary_key=True)
    entity_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(Text)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    event_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    sensitivity: Mapped[int] = mapped_column(Integer)
    search_text: Mapped[str] = mapped_column(Text)
    source_session_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)


class RecordSeriesRow(Base):
    __tablename__ = "record_series"
    __table_args__ = (
        PrimaryKeyConstraint("tenant_id", "principal_id", "id", name="pk_record_series"),
        UniqueConstraint("tenant_id", "principal_id", "name", name="uq_record_series_name"),
        CheckConstraint(
            "jsonb_typeof(components) = 'array' AND jsonb_array_length(components) BETWEEN 1 AND 4",
            name="components",
        ),
        CheckConstraint("sensitivity BETWEEN 0 AND 3", name="sensitivity"),
    )
    tenant_id: Mapped[str] = mapped_column(Text)
    principal_id: Mapped[str] = mapped_column(Text)
    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True))
    name: Mapped[str] = mapped_column(Text)
    display_name: Mapped[str] = mapped_column(Text)
    components: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    sensitivity: Mapped[int] = mapped_column(Integer)
    cadence: Mapped[str | None] = mapped_column(Text)
    revision: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class RecordEntryRow(Base):
    __tablename__ = "record_entries"
    __table_args__ = (
        PrimaryKeyConstraint("tenant_id", "principal_id", "id", name="pk_record_entries"),
        ForeignKeyConstraint(
            ["tenant_id", "principal_id", "series_id"],
            ["record_series.tenant_id", "record_series.principal_id", "record_series.id"],
            name="fk_record_entries_tenant_id_record_series",
            ondelete="CASCADE",
        ),
        UniqueConstraint(
            "tenant_id",
            "principal_id",
            "series_id",
            "idempotency_key",
            name="uq_record_entries_idempotency",
        ),
        Index(
            "ix_record_entries_series_observed",
            "tenant_id",
            "principal_id",
            "series_id",
            "observed_at",
        ),
        Index("ix_record_entries_source_session", "source_session_id"),
        CheckConstraint("jsonb_typeof(values) = 'object'", name="values"),
    )
    tenant_id: Mapped[str] = mapped_column(Text)
    principal_id: Mapped[str] = mapped_column(Text)
    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True))
    series_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True))
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    observed_precision: Mapped[str] = mapped_column(Text)
    values: Mapped[dict[str, str]] = mapped_column(JSONB)
    note: Mapped[str | None] = mapped_column(Text)
    note_withheld: Mapped[bool] = mapped_column(Boolean)
    idempotency_key: Mapped[str] = mapped_column(Text)
    source_session_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True))
    source_event_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class RecallQuestionRow(Base):
    __tablename__ = "recall_questions"
    __table_args__ = (
        PrimaryKeyConstraint("tenant_id", "principal_id", "id", name="pk_recall_questions"),
        UniqueConstraint("tenant_id", "principal_id", "key", name="uq_recall_questions_key"),
        CheckConstraint("split IN ('development', 'holdout')", name="split"),
        CheckConstraint("status IN ('active', 'retired')", name="status"),
        CheckConstraint("jsonb_typeof(content) = 'object'", name="content"),
        CheckConstraint("revision >= 1", name="revision"),
    )
    tenant_id: Mapped[str] = mapped_column(Text)
    principal_id: Mapped[str] = mapped_column(Text)
    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True))
    key: Mapped[str] = mapped_column(Text)
    split: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    content: Mapped[dict[str, Any]] = mapped_column(JSONB)
    revision: Mapped[int] = mapped_column(Integer)
    latest_result: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class RecallQuestionRevisionRow(Base):
    __tablename__ = "recall_question_revisions"
    __table_args__ = (
        PrimaryKeyConstraint(
            "tenant_id",
            "principal_id",
            "question_id",
            "revision",
            name="pk_recall_question_revisions",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "principal_id", "question_id"],
            ["recall_questions.tenant_id", "recall_questions.principal_id", "recall_questions.id"],
            name="fk_recall_question_revisions_tenant_id_recall_questions",
            ondelete="CASCADE",
        ),
        CheckConstraint("jsonb_typeof(content) = 'object'", name="content"),
    )
    tenant_id: Mapped[str] = mapped_column(Text)
    principal_id: Mapped[str] = mapped_column(Text)
    question_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True))
    revision: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(Text)
    content: Mapped[dict[str, Any]] = mapped_column(JSONB)
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class PeopleLinkRow(Base):
    __tablename__ = "people_links"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "principal_id", "entity_id", "revision"],
            [
                "people_revisions.tenant_id",
                "people_revisions.principal_id",
                "people_revisions.entity_id",
                "people_revisions.revision",
            ],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "principal_id", "target_id"],
            ["people_heads.tenant_id", "people_heads.principal_id", "people_heads.id"],
            ondelete="CASCADE",
        ),
        CheckConstraint(
            "role IN ('person','source','organization','assignment')", name="people_link_role"
        ),
        Index(
            "ix_people_link_target", "tenant_id", "principal_id", "target_id", "role", "entity_id"
        ),
    )
    tenant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    principal_id: Mapped[str] = mapped_column(Text, primary_key=True)
    entity_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, primary_key=True)
    target_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    role: Mapped[str] = mapped_column(Text, primary_key=True)


class ReconsolidationOwnerRow(Base):
    forward_dreaming: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    dreaming_state: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )
    __tablename__ = "reconsolidation_owners"
    tenant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    principal_id: Mapped[str] = mapped_column(Text, primary_key=True)
    creation_count: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    change_count: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    current_job_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True))


class ReconsolidationChangeRow(Base):
    __tablename__ = "reconsolidation_changes"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "principal_id"],
            ["reconsolidation_owners.tenant_id", "reconsolidation_owners.principal_id"],
            ondelete="CASCADE",
        ),
    )
    tenant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    principal_id: Mapped[str] = mapped_column(Text, primary_key=True)
    sequence: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    belief_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True))
    content_revision: Mapped[int] = mapped_column(BigInteger)
    creation_sequence: Mapped[int] = mapped_column(BigInteger)
    reason: Mapped[str] = mapped_column(Text)


class ReconsolidationDayRow(Base):
    __tablename__ = "reconsolidation_days"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "principal_id"],
            ["reconsolidation_owners.tenant_id", "reconsolidation_owners.principal_id"],
            ondelete="CASCADE",
        ),
        CheckConstraint("charged_usd >= 0 AND charged_usd <= 2", name="recon_day_budget"),
    )
    tenant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    principal_id: Mapped[str] = mapped_column(Text, primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    charged_usd: Mapped[Decimal] = mapped_column(Numeric(20, 10), server_default=text("0"))


class ReconsolidationJobRow(Base):
    __tablename__ = "reconsolidation_jobs"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "principal_id", "id", name="uq_reconsolidation_jobs_owner_id"
        ),
        ForeignKeyConstraint(
            ["tenant_id", "principal_id"],
            ["reconsolidation_owners.tenant_id", "reconsolidation_owners.principal_id"],
            ondelete="CASCADE",
        ),
        UniqueConstraint(
            "tenant_id", "principal_id", "due_day", "policy", name="uq_recon_jobs_due"
        ),
        CheckConstraint(
            "slice_spent >= 0 AND slice_spent <= 0.25 AND requests BETWEEN 0 AND 2",
            name="recon_slice_budget",
        ),
        CheckConstraint(
            "claimed_groups BETWEEN 0 AND 4 AND operations BETWEEN 0 AND 8", name="recon_slice_work"
        ),
        Index("ix_recon_jobs_due", "state", "lease_expires_at"),
    )
    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text)
    principal_id: Mapped[str] = mapped_column(Text)
    policy: Mapped[str] = mapped_column(Text)
    due_day: Mapped[date] = mapped_column(Date)
    generation: Mapped[int] = mapped_column(BigInteger)
    full_bound: Mapped[int] = mapped_column(BigInteger)
    change_bound: Mapped[int] = mapped_column(BigInteger)
    full_cursor: Mapped[int] = mapped_column(BigInteger)
    change_cursor: Mapped[int] = mapped_column(BigInteger)
    lease_owner: Mapped[str] = mapped_column(Text)
    lease_token: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True))
    lease_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    slice_started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    slice_day: Mapped[date] = mapped_column(Date)
    slice_spent: Mapped[Decimal] = mapped_column(Numeric(20, 10))
    requests: Mapped[int] = mapped_column(Integer)
    claimed_groups: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    operations: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    lease_expirations: Mapped[int] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(Text)
    revision: Mapped[int] = mapped_column(BigInteger)


class ReconsolidationGroupRow(Base):
    __tablename__ = "reconsolidation_groups"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "principal_id", "id", name="uq_reconsolidation_groups_owner_id"
        ),
        ForeignKeyConstraint(
            ["tenant_id", "principal_id", "job_id"],
            [
                "reconsolidation_jobs.tenant_id",
                "reconsolidation_jobs.principal_id",
                "reconsolidation_jobs.id",
            ],
            ondelete="CASCADE",
        ),
        UniqueConstraint(
            "tenant_id", "principal_id", "policy", "input_digest", name="uq_recon_groups_input"
        ),
        Index("ix_recon_groups_pending", "tenant_id", "principal_id", "state", "created_at", "id"),
        CheckConstraint("attempts BETWEEN 0 AND 3", name="recon_group_attempts"),
    )
    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    job_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True))
    tenant_id: Mapped[str] = mapped_column(Text)
    principal_id: Mapped[str] = mapped_column(Text)
    policy: Mapped[str] = mapped_column(Text)
    sources: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    input_digest: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    state: Mapped[str] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer)
    lease_token: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True))
    reason: Mapped[str] = mapped_column(Text)


class ReconsolidationSpendRow(Base):
    __tablename__ = "reconsolidation_spend"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "principal_id", "id", name="uq_reconsolidation_spend_owner_id"
        ),
        ForeignKeyConstraint(
            ["tenant_id", "principal_id", "job_id"],
            [
                "reconsolidation_jobs.tenant_id",
                "reconsolidation_jobs.principal_id",
                "reconsolidation_jobs.id",
            ],
            ondelete="CASCADE",
        ),
        UniqueConstraint(
            "tenant_id",
            "principal_id",
            "lease_token",
            "request_digest",
            name="uq_recon_spend_request",
        ),
        Index("ix_recon_spend_day", "tenant_id", "principal_id", "day"),
        CheckConstraint(
            "maximum_usd > 0 AND maximum_usd <= 0.25 "
            "AND charged_usd >= 0 AND charged_usd <= maximum_usd",
            name="recon_reservation_budget",
        ),
    )
    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text)
    principal_id: Mapped[str] = mapped_column(Text)
    job_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True))
    lease_token: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True))
    day: Mapped[date] = mapped_column(Date)
    request_digest: Mapped[str] = mapped_column(String(64))
    maximum_usd: Mapped[Decimal] = mapped_column(Numeric(20, 10))
    charged_usd: Mapped[Decimal] = mapped_column(Numeric(20, 10))
    state: Mapped[str] = mapped_column(Text)
    call_audit: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))


class ReconsolidationAuditRow(Base):
    __tablename__ = "reconsolidation_audits"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "principal_id", "job_id"],
            [
                "reconsolidation_jobs.tenant_id",
                "reconsolidation_jobs.principal_id",
                "reconsolidation_jobs.id",
            ],
            ondelete="CASCADE",
        ),
    )
    tenant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    principal_id: Mapped[str] = mapped_column(Text, primary_key=True)
    job_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True))
    lease_token: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    inspected: Mapped[int] = mapped_column(Integer)
    excluded: Mapped[int] = mapped_column(Integer)
    selected_groups: Mapped[int] = mapped_column(Integer)
    not_selected: Mapped[int] = mapped_column(Integer)


class ReconsolidationOperationRow(Base):
    __tablename__ = "reconsolidation_operations"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "principal_id", "group_id"],
            [
                "reconsolidation_groups.tenant_id",
                "reconsolidation_groups.principal_id",
                "reconsolidation_groups.id",
            ],
            ondelete="CASCADE",
        ),
        Index("ix_recon_operation_group", "tenant_id", "principal_id", "group_id"),
        CheckConstraint("revision > 0 AND store_position > 0", name="recon_operation_revision"),
        CheckConstraint(
            "state IN ('committed', 'invalidated', 'undone')", name="recon_operation_state"
        ),
        Index("ix_recon_operation_page", "tenant_id", "principal_id", "created_at", "id"),
    )
    tenant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    principal_id: Mapped[str] = mapped_column(Text, primary_key=True)
    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    group_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True))
    state: Mapped[str] = mapped_column(Text)
    revision: Mapped[int] = mapped_column(BigInteger)
    store_position: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)


class ReconsolidationDependencyRow(Base):
    __tablename__ = "reconsolidation_dependencies"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "principal_id", "operation_id"],
            [
                "reconsolidation_operations.tenant_id",
                "reconsolidation_operations.principal_id",
                "reconsolidation_operations.id",
            ],
            ondelete="CASCADE",
        ),
        Index("ix_recon_dependency_source", "tenant_id", "principal_id", "belief_id"),
    )
    tenant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    principal_id: Mapped[str] = mapped_column(Text, primary_key=True)
    operation_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    belief_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    content_revision: Mapped[int] = mapped_column(BigInteger)
    source_session_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True))
    source_event_ids: Mapped[list[int]] = mapped_column(JSONB)
    evidence_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ReconsolidationMemberRow(Base):
    __tablename__ = "reconsolidation_members"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "principal_id", "operation_id"],
            [
                "reconsolidation_operations.tenant_id",
                "reconsolidation_operations.principal_id",
                "reconsolidation_operations.id",
            ],
            ondelete="CASCADE",
        ),
        Index(
            "uq_recon_active_member",
            "tenant_id",
            "principal_id",
            "member_id",
            unique=True,
            postgresql_where=text("active"),
        ),
    )
    tenant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    principal_id: Mapped[str] = mapped_column(Text, primary_key=True)
    operation_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    member_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    canonical_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True))
    active: Mapped[bool] = mapped_column(Boolean)


class ReconsolidationBlockRow(Base):
    __tablename__ = "reconsolidation_blocks"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "principal_id"],
            ["reconsolidation_owners.tenant_id", "reconsolidation_owners.principal_id"],
            ondelete="CASCADE",
        ),
    )
    tenant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    principal_id: Mapped[str] = mapped_column(Text, primary_key=True)
    signature: Mapped[str] = mapped_column(Text, primary_key=True)
    reason: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ReconsolidationUndoRow(Base):
    __tablename__ = "reconsolidation_undo"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "principal_id", "operation_id"],
            [
                "reconsolidation_operations.tenant_id",
                "reconsolidation_operations.principal_id",
                "reconsolidation_operations.id",
            ],
            ondelete="CASCADE",
        ),
    )
    tenant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    principal_id: Mapped[str] = mapped_column(Text, primary_key=True)
    key_digest: Mapped[str] = mapped_column(Text, primary_key=True)
    operation_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)


class ReconsolidationOperationHistoryRow(Base):
    __tablename__ = "reconsolidation_operation_history"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "principal_id", "operation_id"],
            [
                "reconsolidation_operations.tenant_id",
                "reconsolidation_operations.principal_id",
                "reconsolidation_operations.id",
            ],
            ondelete="CASCADE",
        ),
    )
    tenant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    principal_id: Mapped[str] = mapped_column(Text, primary_key=True)
    operation_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    revision: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)


class ReconsolidationSummaryRow(Base):
    __tablename__ = "reconsolidation_summaries"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "principal_id", "operation_id"],
            [
                "reconsolidation_operations.tenant_id",
                "reconsolidation_operations.principal_id",
                "reconsolidation_operations.id",
            ],
            ondelete="CASCADE",
        ),
    )
    tenant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    principal_id: Mapped[str] = mapped_column(Text, primary_key=True)
    operation_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)


class ReconsolidationMemoryWriteRow(Base):
    __tablename__ = "reconsolidation_memory_writes"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "principal_id", "operation_id"],
            [
                "reconsolidation_operations.tenant_id",
                "reconsolidation_operations.principal_id",
                "reconsolidation_operations.id",
            ],
            ondelete="CASCADE",
        ),
    )
    tenant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    principal_id: Mapped[str] = mapped_column(Text, primary_key=True)
    key_digest: Mapped[str] = mapped_column(Text, primary_key=True)
    operation_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)


class DreamingRunRow(Base):
    __tablename__ = "dreaming_runs"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "principal_id"],
            ["reconsolidation_owners.tenant_id", "reconsolidation_owners.principal_id"],
            ondelete="CASCADE",
        ),
        Index("ix_dreaming_runs_owner_time", "tenant_id", "principal_id", "started_at", "id"),
    )
    tenant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    principal_id: Mapped[str] = mapped_column(Text, primary_key=True)
    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)


class SemanticJobRow(Base):
    __tablename__ = "semantic_index_jobs"
    tenant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    principal_id: Mapped[str] = mapped_column(Text, primary_key=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)


class SemanticSpendRow(Base):
    __tablename__ = "semantic_index_spend"
    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    principal_id: Mapped[str] = mapped_column(Text, nullable=False)
    day: Mapped[date] = mapped_column(Date, nullable=False)
    charge: Mapped[Decimal] = mapped_column(Numeric(20, 8), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    __table_args__ = (
        Index("ix_semantic_spend_owner_day", "tenant_id", "principal_id", "day"),
        Index(
            "uq_semantic_pending_query",
            "tenant_id",
            "principal_id",
            unique=True,
            postgresql_where=(payload["kind"].astext == "query")
            & (payload["state"].astext == "reserved"),
        ),
        CheckConstraint("charge >= 0", name="semantic_spend_nonnegative"),
    )


# Cockpit (Milestone 35, docs/plan/cockpit.md). Every row is owner-scoped under
# forced tenant isolation; widget code is also on the public branch, while
# settings, layouts and feeds are private.
_OWNER_WIDGET = ("tenant_id", "principal_id", "slug")
_WIDGET_REFERENCE = (
    "cockpit_widgets.tenant_id",
    "cockpit_widgets.principal_id",
    "cockpit_widgets.slug",
)


class CockpitWidgetRow(Base):
    __tablename__ = "cockpit_widgets"
    __table_args__ = (
        PrimaryKeyConstraint(*_OWNER_WIDGET, name="pk_cockpit_widgets"),
        CheckConstraint("state IN ('active', 'deleted')", name="state"),
    )
    tenant_id: Mapped[str] = mapped_column(Text)
    principal_id: Mapped[str] = mapped_column(Text)
    slug: Mapped[str] = mapped_column(Text)
    state: Mapped[str] = mapped_column(Text)
    live_revision_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class CockpitWidgetRevisionRow(Base):
    __tablename__ = "cockpit_widget_revisions"
    __table_args__ = (
        PrimaryKeyConstraint("tenant_id", "principal_id", "id", name="pk_cockpit_widget_revisions"),
        ForeignKeyConstraint(
            list(_OWNER_WIDGET),
            list(_WIDGET_REFERENCE),
            name="fk_cockpit_widget_revisions_tenant_id_cockpit_widgets",
            ondelete="CASCADE",
        ),
        Index(
            "ix_cockpit_widget_revisions_widget_created",
            "tenant_id",
            "principal_id",
            "slug",
            "created_at",
        ),
        Index(
            "ix_cockpit_widget_revisions_bundle",
            "tenant_id",
            "principal_id",
            "bundle_sha256",
        ),
        CheckConstraint(
            "state IN ('validating', 'rejected', 'pending_commit', 'committed', 'live', "
            "'superseded', 'conflicted')",
            name="state",
        ),
        CheckConstraint("source IN ('assistant', 'owner_git', 'revert')", name="source"),
        CheckConstraint("jsonb_typeof(files) = 'object'", name="files"),
        CheckConstraint("jsonb_typeof(diagnostics) = 'array'", name="diagnostics"),
    )
    tenant_id: Mapped[str] = mapped_column(Text)
    principal_id: Mapped[str] = mapped_column(Text)
    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True))
    slug: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(Text)
    state: Mapped[str] = mapped_column(Text)
    files: Mapped[dict[str, str]] = mapped_column(JSONB)
    diagnostics: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    bundle: Mapped[str | None] = mapped_column(Text)
    bundle_sha256: Mapped[str | None] = mapped_column(Text)
    kit_api: Mapped[int | None] = mapped_column(Integer)
    commit_sha: Mapped[str | None] = mapped_column(Text)
    origin_run_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class CockpitWidgetSettingsRow(Base):
    __tablename__ = "cockpit_widget_settings"
    __table_args__ = (
        PrimaryKeyConstraint(*_OWNER_WIDGET, name="pk_cockpit_widget_settings"),
        ForeignKeyConstraint(
            list(_OWNER_WIDGET),
            list(_WIDGET_REFERENCE),
            name="fk_cockpit_widget_settings_tenant_id_cockpit_widgets",
            ondelete="CASCADE",
        ),
        CheckConstraint("jsonb_typeof(values) = 'object'", name="values"),
    )
    tenant_id: Mapped[str] = mapped_column(Text)
    principal_id: Mapped[str] = mapped_column(Text)
    slug: Mapped[str] = mapped_column(Text)
    values: Mapped[dict[str, Any]] = mapped_column(JSONB)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class CockpitLayoutRow(Base):
    __tablename__ = "cockpit_layouts"
    __table_args__ = (
        PrimaryKeyConstraint(
            "tenant_id", "principal_id", "device_class", name="pk_cockpit_layouts"
        ),
        CheckConstraint("device_class IN ('compact', 'regular', 'wide')", name="device_class"),
        CheckConstraint("jsonb_typeof(placements) = 'array'", name="placements"),
        CheckConstraint("revision >= 1", name="revision"),
    )
    tenant_id: Mapped[str] = mapped_column(Text)
    principal_id: Mapped[str] = mapped_column(Text)
    device_class: Mapped[str] = mapped_column(Text)
    placements: Mapped[list[dict[str, str]]] = mapped_column(JSONB)
    revision: Mapped[int] = mapped_column(Integer)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class CockpitFeedRow(Base):
    __tablename__ = "cockpit_feeds"
    __table_args__ = (
        PrimaryKeyConstraint("tenant_id", "principal_id", "id", name="pk_cockpit_feeds"),
        CheckConstraint("trust IN ('platform', 'untrusted')", name="trust"),
        CheckConstraint("schema_version >= 1", name="schema_version"),
    )
    tenant_id: Mapped[str] = mapped_column(Text)
    principal_id: Mapped[str] = mapped_column(Text)
    id: Mapped[str] = mapped_column(Text)
    schema: Mapped[dict[str, Any]] = mapped_column(JSONB)
    schema_version: Mapped[int] = mapped_column(Integer)
    trust: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class CockpitFeedSnapshotRow(Base):
    __tablename__ = "cockpit_feed_snapshots"
    __table_args__ = (
        PrimaryKeyConstraint(
            "tenant_id", "principal_id", "feed_id", "sequence", name="pk_cockpit_feed_snapshots"
        ),
        ForeignKeyConstraint(
            ["tenant_id", "principal_id", "feed_id"],
            ["cockpit_feeds.tenant_id", "cockpit_feeds.principal_id", "cockpit_feeds.id"],
            name="fk_cockpit_feed_snapshots_tenant_id_cockpit_feeds",
            ondelete="CASCADE",
        ),
        CheckConstraint("expected_interval_seconds >= 1", name="interval"),
    )
    tenant_id: Mapped[str] = mapped_column(Text)
    principal_id: Mapped[str] = mapped_column(Text)
    feed_id: Mapped[str] = mapped_column(Text)
    sequence: Mapped[int] = mapped_column(BigInteger)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expected_interval_seconds: Mapped[int] = mapped_column(Integer)
    error: Mapped[str | None] = mapped_column(Text)
    data: Mapped[Any] = mapped_column(JSONB)
    schema_version: Mapped[int] = mapped_column(Integer)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class CockpitEventRow(Base):
    __tablename__ = "cockpit_events"
    __table_args__ = (
        Index("ix_cockpit_events_owner_sequence", "tenant_id", "principal_id", "sequence"),
        Index("ix_cockpit_events_tenant_occurred", "tenant_id", "occurred_at"),
    )
    sequence: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text)
    principal_id: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text)
    subject: Mapped[str] = mapped_column(Text)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class CockpitCommitOutboxRow(Base):
    __tablename__ = "cockpit_commit_outbox"
    __table_args__ = (
        PrimaryKeyConstraint(
            "tenant_id", "principal_id", "revision_id", name="pk_cockpit_commit_outbox"
        ),
        Index("ix_cockpit_commit_outbox_due", "tenant_id", "package_kind", "next_attempt_at"),
        CheckConstraint("operation IN ('write', 'remove')", name="operation"),
        CheckConstraint("attempts >= 0", name="attempts"),
    )
    package_kind: Mapped[str] = mapped_column(Text, server_default="widget")
    tenant_id: Mapped[str] = mapped_column(Text)
    principal_id: Mapped[str] = mapped_column(Text)
    revision_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True))
    slug: Mapped[str] = mapped_column(Text)
    operation: Mapped[str] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)
    expected_parent_sha: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class CockpitImportFailureRow(Base):
    __tablename__ = "cockpit_import_failures"
    __table_args__ = (
        PrimaryKeyConstraint("tenant_id", "principal_id", "id", name="pk_cockpit_import_failures"),
        Index(
            "ix_cockpit_import_failures_owner_created", "tenant_id", "principal_id", "created_at"
        ),
        CheckConstraint("jsonb_typeof(diagnostics) = 'array'", name="diagnostics"),
    )
    package_kind: Mapped[str] = mapped_column(Text, server_default="widget")
    tenant_id: Mapped[str] = mapped_column(Text)
    principal_id: Mapped[str] = mapped_column(Text)
    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True))
    commit_sha: Mapped[str] = mapped_column(Text)
    slug: Mapped[str | None] = mapped_column(Text)
    diagnostics: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    seen: Mapped[bool] = mapped_column(Boolean)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class JobRecordRow(Base):
    """Local source revisions and private grants for one owner-scoped job."""

    __tablename__ = "agent_jobs"
    __table_args__ = (
        PrimaryKeyConstraint("tenant_id", "principal_id", "slug", name="pk_agent_jobs"),
        CheckConstraint("version >= 1", name="version"),
    )
    tenant_id: Mapped[str] = mapped_column(Text)
    principal_id: Mapped[str] = mapped_column(Text)
    slug: Mapped[str] = mapped_column(Text)
    version: Mapped[int] = mapped_column(Integer)
    body: Mapped[dict[str, Any]] = mapped_column(JSONB)


class CodeDraftRow(Base):
    """One owner's edits against a release, and the outbox entry that proposes them."""

    __tablename__ = "code_drafts"
    __table_args__ = (
        PrimaryKeyConstraint("tenant_id", "principal_id", "slug", name="pk_code_drafts"),
        Index(
            "ix_code_drafts_due_proposals",
            "tenant_id",
            "next_attempt_at",
            postgresql_where=text("state = 'proposing'"),
        ),
        CheckConstraint("version >= 1", name="version"),
        CheckConstraint("state IN ('open', 'proposing', 'proposed', 'discarded')", name="state"),
        CheckConstraint("(proposal IS NULL) = (next_attempt_at IS NULL)", name="next_attempt_at"),
    )
    tenant_id: Mapped[str] = mapped_column(Text)
    principal_id: Mapped[str] = mapped_column(Text)
    slug: Mapped[str] = mapped_column(Text)
    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True))
    base_release: Mapped[str] = mapped_column(Text)
    base_revision: Mapped[str] = mapped_column(Text)
    files: Mapped[dict[str, str | None]] = mapped_column(JSONB)
    state: Mapped[str] = mapped_column(Text)
    version: Mapped[int] = mapped_column(Integer)
    proposal: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    # Copied out of `proposal` so the outbox scan compares timestamps, not JSON text.
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class IntegrationSecretRow(Base):
    __tablename__ = "integration_secrets"
    __table_args__ = (
        CheckConstraint("revision > 0", name="integration_secrets_revision"),
        CheckConstraint(
            "(deleted_at IS NULL) = (sealed_value IS NOT NULL)",
            name="integration_secrets_lifecycle",
        ),
    )
    id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text, index=True)
    principal_id: Mapped[str] = mapped_column(Text)
    label: Mapped[str] = mapped_column(Text)
    origin: Mapped[str] = mapped_column(Text)
    auth_scheme: Mapped[str] = mapped_column(Text)
    revision: Mapped[int] = mapped_column(Integer)
    sealed_value: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
