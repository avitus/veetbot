"""Deployment settings and validation for the composition boundary."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import stat
import struct
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from math import isfinite
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal
from urllib.parse import urlsplit
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from dotenv import dotenv_values
from pydantic import SecretStr, ValidationError

from agent_core.domain.browser import normalize_browser_origin
from agent_core.domain.browser_task_grants import BrowserTaskGrantScope, parse_task_grant_scopes
from agent_core.domain.calls import CallConfiguration
from agent_core.domain.email import EmailTriageMode
from agent_core.domain.email_junk import EmailJunkMode
from agent_core.domain.memory import (
    MemoryDistillationEvidence,
    ProviderExtractionEvaluationEvidence,
)
from agent_core.domain.people_evidence import PeopleFormationEvidence
from agent_core.policy.scopes import PLATFORM_SCOPES

PRODUCTION_MODEL_POLICY = "astra"


class ConfigurationError(ValueError):
    """Raised when deployment configuration is incomplete or unsafe."""


class DeploymentMode(StrEnum):
    DEVELOPMENT = "development"
    PRODUCTION = "production"


class AuthMode(StrEnum):
    DEV = "dev"
    TOKEN = "token"


class SandboxMechanism(StrEnum):
    MICROVM = "microvm"
    GVISOR = "gvisor"
    DOCKER = "docker"
    FAKE = "fake"


class WebProviderKind(StrEnum):
    DISABLED = "disabled"
    TAVILY = "tavily"
    FIRECRAWL = "firecrawl"
    KEENABLE = "keenable"


class JudgmentProviderKind(StrEnum):
    DISABLED = "disabled"
    TYPESAFE = "typesafe"


@dataclass(frozen=True, slots=True)
class WebProviderAllocation:
    provider: WebProviderKind
    weight: int


class MemoryProviderExtractionMode(StrEnum):
    AUTO = "auto"
    OFF = "off"
    REQUIRED = "required"


class MemoryFormationPolicyPin(StrEnum):
    """An operator's choice between the evidenced provider formation policies.

    Automatic selection prefers ``formation@9``, then the repaired
    provider-assisted ``formation@10``, then the frozen ``formation@8``
    control, whichever artifact matches first. A pin lets a deploy hold or
    roll back to exactly one policy without deleting an artifact; a pin to a
    policy whose evidence is missing falls back to deterministic formation.
    """

    PROVIDER_ASSISTED = "formation@8"
    DISTILLATION = "formation@9"
    REPAIRED_PROVIDER_ASSISTED = "formation@10"
    PEOPLE = "formation@11"


class BrowserProviderKind(StrEnum):
    DISABLED = "disabled"
    PLAYWRIGHT = "playwright"
    HOSTED = "hosted"


class PushProviderKind(StrEnum):
    DISABLED = "disabled"
    APNS = "apns"


@dataclass(frozen=True, slots=True)
class Settings:
    """Environment-layer settings; tuning values remain in versioned YAML."""

    database_url: str
    deployment_mode: DeploymentMode
    auth_mode: AuthMode
    auth_token: SecretStr | None
    sandbox: SandboxMechanism
    config_dir: Path | None
    credentials: Mapping[str, SecretStr]
    interpolation: Mapping[str, str]
    trajectory_export_enabled: bool = False
    # ADR-0324: a follow-up joins the working run instead of a 409.
    run_steering_enabled: bool = False
    managed_skills_root: Path | None = None
    skill_authoring_enabled: bool = False
    skill_background_review_enabled: bool = False
    # Observe-only: the advisor is consulted and recorded and no decision changes,
    # so this is not a policy value and does not move `policy_version`.
    policy_advisory_observe_enabled: bool = False
    memory_provider_extraction_mode: MemoryProviderExtractionMode = (
        MemoryProviderExtractionMode.AUTO
    )
    memory_provider_extraction_evidence: Path | None = None
    memory_formation_policy_pin: MemoryFormationPolicyPin | None = None
    schedule_api_enabled: bool = False
    # ADR-0225 part B: on with the schedule API; AGENT_SCHEDULE_DRAFTS_ENABLED=0 removes it.
    schedule_drafts_enabled: bool = True
    schedule_worker_enabled: bool = False
    notification_api_enabled: bool = False
    notification_dispatch_enabled: bool = False
    memory_api_enabled: bool = False
    memory_reconsolidation_api_enabled: bool = False
    memory_dreaming_review_enabled: bool = False
    # ADR-0339: the owner's recall question page and its routes; off by default.
    recall_questions_enabled: bool = False
    memory_semantic_index_enabled: bool = False
    memory_semantic_index_evidence: Path | None = None
    memory_semantic_index_manifest: Path | None = None
    # The knowledge semantic arm (ADR-0289): default off; needs the composed
    # semantic index's embedding provider, so it never turns on alone.
    knowledge_semantic_enabled: bool = False
    knowledge_semantic_channel: Literal["hybrid", "dense"] = "dense"
    # Whose vectors: the memory index's admitted provider, or OpenAI's embedding
    # model on the arm's own credential (ADR-0290); the local encoder measured
    # no paraphrase lift on gate 13.
    knowledge_semantic_provider: Literal["index", "openai"] = "index"
    memory_reconsolidation_enabled: bool = False
    memory_reconsolidation_evidence: Path | None = None
    memory_reconsolidation_residency_provider: str | None = None
    people_enabled: bool = True
    persona_api_enabled: bool = False
    thread_folders_api_enabled: bool = False
    delegation_enabled: bool = False
    records_enabled: bool = False
    integration_secrets_enabled: bool = False
    integration_secrets_key: SecretStr | None = None
    jobs_enabled: bool = False
    code_mode_enabled: bool = False
    # ADR-0342 decision 13: a schedule's setup approval covers its scripts.
    schedule_scripts_enabled: bool = False
    jobs_allowed_hosts: frozenset[str] | None = None
    jobs_github_app_id: int | None = None
    jobs_github_installation_id: int | None = None
    jobs_github_key_file: Path | None = None
    cockpit_enabled: bool = False
    device_channel_enabled: bool = False
    device_folder_enabled: bool = False
    device_sms_enabled: bool = False
    surface_api_enabled: bool = False
    surface_worker_enabled: bool = False
    surface_whatsapp_enabled: bool = False
    surface_telegram_token: SecretStr | None = None
    surface_whatsapp_token: SecretStr | None = None
    surface_whatsapp_app_secret: SecretStr | None = None
    surface_whatsapp_verify_token: SecretStr | None = None
    surface_whatsapp_phone_number_id: str | None = None
    surface_whatsapp_graph_api_version: str | None = None
    surface_whatsapp_template_name: str = "veetbot_update_available"
    surface_whatsapp_template_language: str = "en_US"
    call_enabled: bool = False
    call_ingress_enabled: bool = False
    call_notifications_enabled: bool = False
    # ADR-0213: the owner's own call request needs no confirmation card.
    call_owner_requests_enabled: bool = True
    # ADR-0325: Chat reports a finished call in the conversation that placed it.
    call_result_follow_up_enabled: bool = True
    call_configuration: CallConfiguration | None = None
    call_webhook_secret: SecretStr | None = None
    final_cut_socket: str | None = None
    calendar_enabled: bool = False
    svp_enabled: bool = False
    # ADR-0255: owner-added MCP servers, the key sealing their tokens, and the
    # absolute URL of their sign-in callback.
    mcp_servers_enabled: bool = False
    mcp_authorization_key: SecretStr | None = None
    mcp_oauth_callback_url: str | None = None
    email_enabled: bool = False
    email_mode_enabled: bool = False
    email_triage_mode: EmailTriageMode = EmailTriageMode.OFF
    email_junk_filter_mode: EmailJunkMode = EmailJunkMode.OFF
    email_junk_filter_evidence: Path | None = None
    email_unsubscribe_enabled: bool = False
    # Server checks for new mail while Email is closed (ADR-0286).
    email_background_checks_enabled: bool = False
    # The window in which a one-press send can still be undone (ADR-0279).
    email_send_undo_seconds: int = 10
    email_owner_timezone: str | None = None
    attachment_uploads_enabled: bool = False
    email_semantic_evidence: Path | None = None
    email_account_ids: tuple[str, ...] = ()
    push_provider: PushProviderKind = PushProviderKind.DISABLED
    apns_key_file: Path | None = None
    apns_key_id: str | None = None
    apns_team_id: str | None = None
    apns_topic: str | None = None
    artifact_root: Path = Path(".agent/artifacts")
    auth_tenant_id: str = ""
    auth_principal_id: str = ""
    auth_roles: frozenset[str] = frozenset()
    auth_scopes: frozenset[str] = frozenset()
    sandbox_image: str = "agent-core-sandbox:dev"
    cockpit_builder_image: str = "veetbot-cockpit-builder:dev"
    code_tools_enabled: bool = False
    code_source_root: Path | None = None
    code_sandbox_image: str = "veetbot-code-sandbox:dev"
    code_proposals_enabled: bool = False
    # The GitHub App that commits widgets; only the maintenance role sets the key file.
    cockpit_github_repository: str | None = None
    cockpit_github_branch: str = "cockpit/widgets"
    cockpit_github_app_id: int | None = None
    cockpit_github_installation_id: int | None = None
    cockpit_github_key_file: Path | None = None
    sandbox_passthrough: tuple[str, ...] = ()
    execution_service_socket: Path | None = None
    release_id: str | None = None
    web_search_providers: tuple[WebProviderAllocation, ...] = ()
    web_fetch_providers: tuple[WebProviderAllocation, ...] = ()
    browser_provider: BrowserProviderKind = BrowserProviderKind.DISABLED
    judgment_provider: JudgmentProviderKind = JudgmentProviderKind.DISABLED
    browser_allowed_origins: tuple[str, ...] = ()
    # ADR-0129: task grants from the browser.act approval card, and the exact
    # site scopes an owner may allow; environment-layer deployment controls.
    browser_research_enabled: bool = True
    browser_task_grants_enabled: bool = False
    browser_feed_workflow_enabled: bool = False
    browser_task_grant_scopes: tuple[BrowserTaskGrantScope, ...] = ()
    browser_profile_service_url: str | None = None
    browser_profile_id: UUID | None = None
    browser_grant_id: UUID | None = None
    browser_run_purpose: str | None = None


PACKAGE_ROOT = Path(__file__).resolve().parent
PROVIDER_EXTRACTION_RELEASE_EVIDENCE_ROOT = PACKAGE_ROOT / "memory" / "release_evidence"
# A release is a checkout, so the evaluation corpora ship beside the package
# and activation can bind an artifact to the corpus this tree actually holds.
REPOSITORY_ROOT = PACKAGE_ROOT.parents[1]
MEMORY_FORMATION_CORPUS_PATH = Path("evals/capability/memory-formation.v2.json")
MEMORY_DISTILLATION_CORPUS_PATH = Path("evals/capability/memory-formation.v3.json")
# The frozen holdout: authored before its first run and never edited after,
# with its digest recorded beside it and bound into every artifact.
MEMORY_DISTILLATION_HOLDOUT_PATH = Path("evals/capability/memory-formation.v3-holdout.json")
MEMORY_DISTILLATION_HOLDOUT_DIGEST_PATH = Path(
    "evals/capability/memory-formation.v3-holdout.sha256"
)


def shipped_corpus_sha256(relative_path: Path) -> str | None:
    """The digest of an evaluation corpus shipped with this tree, or nothing."""

    try:
        return hashlib.sha256((REPOSITORY_ROOT / relative_path).read_bytes()).hexdigest()
    except OSError:
        return None


SHIPPED_CONFIGS = (
    "policy/hardline.yaml",
    "policy/default.yaml",
    "models/policies.yaml",
    "models/catalog.yaml",
    "models/providers/openai.yaml",
    "models/providers/anthropic.yaml",
    "models/providers/ollama.yaml",
    "context/plan.yaml",
    "tools/limits.yaml",
    "runtime/limits.yaml",
    "runtime/browser-workflows.yaml",
    "sandbox/limits.yaml",
    "memory/profiles.yaml",
    "memory/semantic-index.yaml",
    "folders/profiles.yaml",
    "titles/profiles.yaml",
    "cockpit/profiles.yaml",
)
# The design corpus declares 224 operator-reviewable knobs. Metadata such as
# schema versions, rule identifiers, catalog records, and frozen hardline
# predicates are intentionally not counted as knobs.
SHIPPED_KNOB_PATHS: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "policy/default.yaml": (
            "rules.none.decision",
            "rules.workspace_read.decision",
            "rules.workspace_write.decision",
            "rules.network_read.decision",
            "rules.code_execution.decision",
            "rules.package_install.decision",
            "rules.sandbox_network.decision",
            "rules.external_message.decision",
            "rules.external_write.decision",
            "rules.external_delete.decision",
            "rules.financial.decision",
            "rules.publication.decision",
            "rules.credential_access.decision",
            "rules.host_access.decision",
            "rules.privileged.decision",
            "unknown_tool.decision",
            "trust_overlay.external_untrusted_requires_approval",
            "approval_expiry_seconds.low",
            "approval_expiry_seconds.medium",
            "approval_expiry_seconds.high",
            "approval_expiry_seconds.critical",
            "self_approval.enabled",
            "advisory.enabled",
        ),
        "models/policies.yaml": (
            "request_defaults.timeout_seconds",
            "request_defaults.stream_idle_seconds",
            "request_defaults.max_internal_attempts",
            "cache.expected_hit_ratio_floor",
        ),
        "context/plan.yaml": (
            "prefix.ceiling_tokens",
            "classes.platform_policy.max_tokens",
            "classes.agent_instructions.max_tokens",
            "classes.persona.max_items",
            "classes.persona.max_tokens",
            "classes.tool_definitions.max_items",
            "classes.tool_definitions.max_tokens",
            "classes.deferred_tool_index.max_items",
            "classes.deferred_tool_index.max_tokens",
            "classes.owner_tool_index.max_items",
            "classes.owner_tool_index.max_tokens",
            "classes.owner_tool_names.max_items",
            "classes.owner_tool_names.max_tokens",
            "classes.skill_catalog.max_items",
            "classes.skill_catalog.max_tokens",
            "classes.memory_snapshot.max_items",
            "classes.memory_snapshot.max_tokens",
            "classes.memory_snapshot.max_window_ratio",
            "classes.skill_bodies.max_items",
            "classes.skill_bodies.max_tokens",
            "classes.working_state.max_tokens",
            "classes.knowledge_passages.max_items",
            "classes.knowledge_passages.max_tokens",
            "classes.in_turn_recall.max_tokens",
            "classes.records_catalog.max_items",
            "classes.records_catalog.max_tokens",
            "classes.knowledge_catalog.max_items",
            "classes.knowledge_catalog.max_tokens",
            "classes.tool_results.max_body_ratio",
            "classes.history.floor_tokens",
            "output.reserve_tokens",
            "estimator.safety_margin_ratio",
            "summary.max_depth",
            "working_state.max_constraints",
            "working_state.max_open_tasks",
            "working_state.max_established_facts",
            "working_state.max_open_questions",
            "working_state.block_ceiling_tokens",
        ),
        "tools/limits.yaml": (
            "output.global_maximum_bytes",
            "output.inline_maximum_bytes",
            "output.hard_ceiling_multiplier",
            "output.excerpt_head_ratio",
            "output.excerpt_tail_ratio",
            "circuit_breaker.identical_denied_threshold",
            "circuit_breaker.identical_call_threshold",
            "circuit_breaker.uncertain_threshold",
            "parallel.maximum_calls",
            "capture.step_maximum_reads",
            "capture.run_maximum_reads",
            "mcp.connect_timeout_seconds",
            "mcp.request_timeout_seconds",
            "mcp.idle_timeout_seconds",
            "mcp.discovery_reuse_seconds",
            "mcp.warmup_connect_timeout_seconds",
            "mcp.warmup_retry_seconds",
            "mcp.warmup_attempts",
            "mcp.description_maximum_bytes",
            "mcp.schema_maximum_depth",
            "mcp.schema_maximum_bytes",
            "mcp.default_side_effect",
            "mcp.default_risk",
            "mcp.default_idempotency",
            "mcp.allow_parallel",
            "bridge.approval_hold_seconds",
            "bridge.maximum_underlying_calls_per_turn",
        ),
        "runtime/limits.yaml": (
            "queue.poll_interval_seconds",
            "queue.max_attempts",
            "queue.priorities.interactive",
            "queue.priorities.async",
            "queue.priorities.maintenance",
            "worker.lease_seconds",
            "worker.heartbeat_divisor",
            "worker.reserved_interactive_slots",
            "worker.reserved_async_slots",
            "sweeps.reclaim_expired_seconds",
            "sweeps.approval_reaper_seconds",
            "sweeps.checkpoint_prune_seconds",
            "sweeps.projection_catch_up_seconds",
            "model.max_internal_attempts",
            "context.max_compactions_per_step",
            "run_defaults.max_steps",
            "run_defaults.max_model_calls",
            "run_defaults.max_tool_calls",
            "run_defaults.synthesis_reserve_model_calls",
            "run_defaults.synthesis_reserve_tool_calls",
            "browser_task.max_steps",
            "browser_task.max_model_calls",
            "browser_task.max_tool_calls",
            "browser_task.max_cost",
            "browser_task.synthesis_reserve_cost",
            "email.daily_cost",
            "email.monthly_cost",
            "email.unsubscribe_grace_days",
            "scheduling.scan_batch",
            "scheduling.fallback_poll_seconds",
            "scheduling.admission_backoff_seconds",
            "scheduling.max_run_timeout_seconds",
            "scheduling.max_misfire_grace_seconds",
            "scheduling.max_steps_per_run",
            "scheduling.max_model_calls_per_run",
            "scheduling.max_tool_calls_per_run",
            "scheduling.max_cost_per_run",
            "scheduling.max_active_runs_per_tenant",
            "scheduling.max_materializations_per_minute",
            "scheduling.daily_cost",
            "scheduling.monthly_cost",
            "scheduling.terminal_retention_days",
            "scheduling.terminal_purge_interval_seconds",
            "scheduling.terminal_purge_batch",
            "notifications.claim_batch",
            "notifications.lease_seconds",
            "notifications.fallback_poll_seconds",
            "notifications.retry_delays_seconds",
            "notifications.terminal_expiry_seconds",
            "delegation.max_children_per_call",
            "delegation.max_live_children_per_parent",
            "delegation.max_depth",
            "delegation.max_live_delegated_runs_per_tenant",
            "delegation.child_max_steps",
            "delegation.child_max_model_calls",
            "delegation.child_max_tool_calls",
            "delegation.child_max_cost",
            "delegation.child_wall_seconds",
            "delegation.synthesis_reserve_steps",
            "delegation.synthesis_reserve_model_calls",
            "delegation.synthesis_reserve_cost",
            "delegation.summary_max_bytes",
            "device.invocation_timeout_seconds",
            "device.ingest_daily_cap",
            "device.invocation_poll_seconds",
        ),
        "memory/profiles.yaml": (
            "retrieval.candidate_selection",
            "formation.model_policy",
            "formation.session_boundary_enabled",
            "formation.scheduled_enabled",
            "formation.scheduled_interval_seconds",
            "formation.established_facts_enabled",
            "formation.decay.floor_confidence",
            "formation.decay.step",
            "formation.decay.max_per_sweep",
            "formation.decay.min_unused_deliveries",
            "formation.persona_nomination.min_confidence",
            "formation.persona_nomination.min_corroboration",
            "formation.persona_nomination.max_open",
            "retrieval.semantic_enabled",
            "retrieval.semantic_channel",
            "retrieval.semantic_fusion_weight",
            "retrieval.reranking",
            "retrieval.query_planning",
            "retrieval.source_recovery_enabled",
            "retrieval.reciprocal_rank_fusion_k",
            "retrieval.durable_item_share",
            "retrieval.ranking_weights.match",
            "retrieval.ranking_weights.confidence",
            "retrieval.ranking_weights.reinforce",
            "retrieval.ranking_weights.authority",
            "retrieval.ranking_weights.scope",
            "retrieval.ranking_weights.utility",
            "retrieval.lifecycle_weights.active",
            "retrieval.lifecycle_weights.provisional",
            "retrieval.decay_tau_days.fact",
            "retrieval.decay_tau_days.preference",
            "retrieval.decay_tau_days.relationship",
            "retrieval.decay_tau_days.user_model_attr",
            "retrieval.decay_tau_days.procedure_pointer",
            "retrieval.stale_penalty",
            "retrieval.near_duplicate_penalty",
            "retrieval.flagged_penalty",
            "retrieval.attention_penalty",
            "retrieval.usage.cited_utility_delta",
            "retrieval.usage.uncited_utility_delta",
            "snapshots.async.max_items",
            "snapshots.async.max_tokens",
            "snapshots.async.max_window_ratio",
            "snapshots.child.max_items",
            "snapshots.child.max_tokens",
            "snapshots.child.max_window_ratio",
            "traces.operator_retention_days",
        ),
        "folders/profiles.yaml": (
            "proposals.enabled",
            "proposals.threshold",
            "proposals.max_open",
            "proposals.interval_seconds",
            "proposals.model_policy",
            "proposals.similarity_threshold",
            "proposals.max_members",
            "proposals.judgment_matching_enabled",
            "proposals.judgment_match_threshold",
        ),
        "titles/profiles.yaml": (
            "generation.enabled",
            "generation.model_policy",
            "generation.batch_size",
            "generation.recent_messages",
            "generation.message_chars",
        ),
        "cockpit/profiles.yaml": (
            "publication.commits_per_widget_per_hour",
            "publication.commits_per_principal_per_hour",
            "publication.import_interval_seconds",
            "publication.commit_wait_seconds",
            "stream.max_seconds",
            "stream.event_retention_seconds",
            "feeds.history_max",
            "feeds.history_days",
            "feeds.projection_interval_seconds",
            "feeds.refresh_seconds",
        ),
    }
)
FROZEN_CONFIG = "policy/hardline.yaml"
INTERPOLATION = re.compile(r"\$\{([A-Z][A-Z0-9_]*)\}")
RELEASE_ID_PATTERN = re.compile(r"[0-9]{8}-[0-9]{6}-[0-9a-f]{7,40}")
MINIMUM_CONFIG_VALUES: Mapping[str, float] = MappingProxyType(
    {
        "runtime/limits.yaml:model.max_internal_attempts": 1,
        "tools/limits.yaml:output.inline_maximum_bytes": 1024,
        "tools/limits.yaml:capture.step_maximum_reads": 1,
        "tools/limits.yaml:capture.run_maximum_reads": 1,
        "tools/limits.yaml:mcp.warmup_connect_timeout_seconds": 1,
        "tools/limits.yaml:mcp.warmup_retry_seconds": 1,
        "tools/limits.yaml:mcp.warmup_attempts": 1,
        "runtime/limits.yaml:queue.max_attempts": 1,
        "runtime/limits.yaml:run_defaults.max_steps": 1,
        "runtime/limits.yaml:run_defaults.max_model_calls": 1,
        "runtime/limits.yaml:run_defaults.max_tool_calls": 1,
        "runtime/limits.yaml:run_defaults.synthesis_reserve_model_calls": 0,
        "runtime/limits.yaml:run_defaults.synthesis_reserve_tool_calls": 0,
        "runtime/limits.yaml:browser_task.max_steps": 1,
        "runtime/limits.yaml:browser_task.max_model_calls": 1,
        "runtime/limits.yaml:browser_task.max_tool_calls": 1,
        "runtime/limits.yaml:browser_task.max_cost": 0.01,
        "runtime/limits.yaml:browser_task.synthesis_reserve_cost": 0,
        "runtime/limits.yaml:email.daily_cost": 0.01,
        "runtime/limits.yaml:email.monthly_cost": 0.01,
        "runtime/limits.yaml:email.unsubscribe_grace_days": 2,
        "runtime/limits.yaml:worker.heartbeat_divisor": 2,
        "runtime/limits.yaml:worker.lease_seconds": 1,
        "runtime/limits.yaml:worker.reserved_interactive_slots": 1,
        "runtime/limits.yaml:worker.reserved_async_slots": 1,
        "runtime/limits.yaml:scheduling.scan_batch": 1,
        "runtime/limits.yaml:scheduling.fallback_poll_seconds": 1,
        "runtime/limits.yaml:scheduling.admission_backoff_seconds": 1,
        "runtime/limits.yaml:scheduling.max_run_timeout_seconds": 1,
        "runtime/limits.yaml:scheduling.max_misfire_grace_seconds": 1,
        "runtime/limits.yaml:scheduling.max_steps_per_run": 1,
        "runtime/limits.yaml:scheduling.max_model_calls_per_run": 1,
        "runtime/limits.yaml:scheduling.max_tool_calls_per_run": 1,
        "runtime/limits.yaml:scheduling.max_cost_per_run": 0.01,
        "runtime/limits.yaml:scheduling.max_active_runs_per_tenant": 1,
        "runtime/limits.yaml:scheduling.max_materializations_per_minute": 1,
        "runtime/limits.yaml:scheduling.daily_cost": 0.01,
        "runtime/limits.yaml:scheduling.monthly_cost": 0.01,
        "runtime/limits.yaml:scheduling.terminal_retention_days": 1,
        "runtime/limits.yaml:scheduling.terminal_purge_interval_seconds": 1,
        "runtime/limits.yaml:scheduling.terminal_purge_batch": 1,
        "runtime/limits.yaml:notifications.claim_batch": 1,
        "runtime/limits.yaml:notifications.lease_seconds": 1,
        "runtime/limits.yaml:notifications.fallback_poll_seconds": 1,
        "runtime/limits.yaml:notifications.terminal_expiry_seconds": 1,
        "runtime/limits.yaml:surfaces.poll_timeout_seconds": 1,
        "runtime/limits.yaml:surfaces.session_idle_seconds": 1,
        "runtime/limits.yaml:surfaces.code_expiry_seconds": 1,
        "runtime/limits.yaml:surfaces.code_max_attempts": 1,
        "runtime/limits.yaml:surfaces.lockout_seconds": 1,
        "runtime/limits.yaml:surfaces.per_sender_messages_per_minute": 1,
        "runtime/limits.yaml:surfaces.max_active_runs_per_tenant": 1,
        "runtime/limits.yaml:surfaces.daily_cost": 0.01,
        "runtime/limits.yaml:surfaces.monthly_cost": 0.01,
        "runtime/limits.yaml:surfaces.inbound_text_max_chars": 1,
        "runtime/limits.yaml:surfaces.chunk_size": 1,
        "runtime/limits.yaml:surfaces.claim_batch": 1,
        "runtime/limits.yaml:surfaces.lease_seconds": 1,
        "runtime/limits.yaml:surfaces.fallback_poll_seconds": 0.01,
        "runtime/limits.yaml:delegation.max_children_per_call": 1,
        "runtime/limits.yaml:delegation.max_live_children_per_parent": 1,
        "runtime/limits.yaml:delegation.max_depth": 1,
        "runtime/limits.yaml:delegation.max_live_delegated_runs_per_tenant": 1,
        "runtime/limits.yaml:delegation.child_max_steps": 1,
        "runtime/limits.yaml:delegation.child_max_model_calls": 1,
        "runtime/limits.yaml:delegation.child_max_tool_calls": 1,
        "runtime/limits.yaml:delegation.child_max_cost": 0.01,
        "runtime/limits.yaml:device.invocation_timeout_seconds": 1,
        "runtime/limits.yaml:device.ingest_daily_cap": 1,
        "runtime/limits.yaml:device.invocation_poll_seconds": 1,
        "runtime/limits.yaml:delegation.child_wall_seconds": 1,
        "runtime/limits.yaml:delegation.synthesis_reserve_steps": 1,
        "runtime/limits.yaml:delegation.synthesis_reserve_model_calls": 1,
        "runtime/limits.yaml:delegation.synthesis_reserve_cost": 0.01,
        "runtime/limits.yaml:delegation.summary_max_bytes": 1,
        "memory/profiles.yaml:formation.scheduled_interval_seconds": 1,
        "memory/profiles.yaml:formation.decay.max_per_sweep": 1,
        "memory/profiles.yaml:formation.decay.min_unused_deliveries": 1,
        "memory/profiles.yaml:retrieval.reciprocal_rank_fusion_k": 1,
        "memory/profiles.yaml:retrieval.decay_tau_days.fact": 1,
        "memory/profiles.yaml:retrieval.decay_tau_days.preference": 1,
        "memory/profiles.yaml:retrieval.decay_tau_days.relationship": 1,
        "memory/profiles.yaml:retrieval.decay_tau_days.user_model_attr": 1,
        "memory/profiles.yaml:retrieval.decay_tau_days.procedure_pointer": 1,
        "memory/profiles.yaml:snapshots.async.max_items": 1,
        "memory/profiles.yaml:snapshots.async.max_tokens": 1,
        "memory/profiles.yaml:snapshots.child.max_items": 1,
        "memory/profiles.yaml:snapshots.child.max_tokens": 1,
        "memory/profiles.yaml:traces.operator_retention_days": 1,
        "tools/limits.yaml:circuit_breaker.identical_call_threshold": 2,
        "tools/limits.yaml:circuit_breaker.identical_denied_threshold": 1,
        "tools/limits.yaml:circuit_breaker.uncertain_threshold": 1,
        "tools/limits.yaml:parallel.maximum_calls": 1,
        "context/plan.yaml:classes.tool_definitions.max_items": 1,
    }
)


_PROVIDER_CREDENTIAL_VARIABLES = frozenset(
    {
        "VEETBOT_OPENAI_KEY",
        "BROWSER_PROFILE_CONTROL_PLANE_CREDENTIAL_FILE",
        "BLAND_API_KEY_FILE",
        "SVP_CREDENTIAL_FILE",
    }
)


def _environment(environ: Mapping[str, str] | None) -> dict[str, str]:
    if environ is not None:
        return dict(environ)
    from_file = {key: value or "" for key, value in dotenv_values(".env").items()}
    from_file.update(os.environ)
    return from_file


def _required(values: Mapping[str, str], name: str) -> str:
    value = values.get(name, "").strip()
    if not value:
        raise ConfigurationError(f"required environment variable {name} is missing")
    return value


def _parse_enum[T: StrEnum](enum_type: type[T], value: str, name: str) -> T:
    try:
        return enum_type(value)
    except ValueError as exc:
        choices = ", ".join(member.value for member in enum_type)
        raise ConfigurationError(f"{name} must be one of: {choices}") from exc


def _parse_web_provider_allocations(
    values: Mapping[str, str],
    *,
    singular_name: str,
    plural_name: str,
) -> tuple[WebProviderAllocation, ...]:
    plural = values.get(plural_name, "").strip()
    singular = values.get(singular_name, "disabled").strip()
    if not plural:
        provider = _parse_enum(WebProviderKind, singular, singular_name)
        return (
            () if provider is WebProviderKind.DISABLED else (WebProviderAllocation(provider, 100),)
        )
    if singular not in {"", WebProviderKind.DISABLED.value}:
        raise ConfigurationError(f"{plural_name} cannot be combined with enabled {singular_name}")
    if plural == WebProviderKind.DISABLED.value:
        return ()

    allocations: list[WebProviderAllocation] = []
    for entry in plural.split(","):
        provider_name, separator, raw_weight = entry.strip().partition(":")
        if not separator or not provider_name or not raw_weight:
            raise ConfigurationError(f"{plural_name} entries must use provider:percentage")
        provider = _parse_enum(WebProviderKind, provider_name, plural_name)
        if provider is WebProviderKind.DISABLED:
            raise ConfigurationError(f"{plural_name} cannot weight the disabled provider")
        try:
            weight = int(raw_weight)
        except ValueError as exc:
            raise ConfigurationError(f"{plural_name} percentages must be integers") from exc
        if weight <= 0:
            raise ConfigurationError(f"{plural_name} percentages must be positive")
        allocations.append(WebProviderAllocation(provider=provider, weight=weight))
    provider_kinds = [allocation.provider for allocation in allocations]
    if len(set(provider_kinds)) != len(provider_kinds):
        raise ConfigurationError(f"{plural_name} cannot contain duplicate providers")
    if sum(allocation.weight for allocation in allocations) != 100:
        raise ConfigurationError(f"{plural_name} percentages must sum to 100")
    return tuple(allocations)


def _job_hosts(values: Mapping[str, str]) -> frozenset[str] | None:
    """Parse the optional operator superset as validated exact public hostnames."""
    from agent_core.domain.jobs import JobAccess

    raw = values.get("AGENT_JOBS_ALLOWED_HOSTS", "").strip()
    if not raw:
        return None
    hosts = frozenset(host.strip() for host in raw.split(","))
    try:
        JobAccess({}, dict.fromkeys(hosts))
    except ValueError as exc:
        raise ConfigurationError(
            "AGENT_JOBS_ALLOWED_HOSTS needs exact public DNS hostnames"
        ) from exc
    return hosts


def _parse_flag(values: Mapping[str, str], name: str, *, default: bool = False) -> bool:
    """Parse a strict deployment boolean, preserving the feature-specific default."""
    raw = values.get(name, "1" if default else "0").strip()
    if raw not in {"0", "1"}:
        raise ConfigurationError(f"{name} must be 0 or 1")
    return raw == "1"


def _parse_knowledge_semantic_channel(values: Mapping[str, str]) -> Literal["hybrid", "dense"]:
    raw = values.get("AGENT_KNOWLEDGE_SEMANTIC_CHANNEL", "").strip().lower() or "dense"
    if raw not in ("hybrid", "dense"):
        raise ConfigurationError("AGENT_KNOWLEDGE_SEMANTIC_CHANNEL must be 'hybrid' or 'dense'")
    return "hybrid" if raw == "hybrid" else "dense"


def _parse_knowledge_semantic_provider(values: Mapping[str, str]) -> Literal["index", "openai"]:
    raw = values.get("AGENT_KNOWLEDGE_SEMANTIC_PROVIDER", "").strip().lower() or "index"
    if raw not in ("index", "openai"):
        raise ConfigurationError("AGENT_KNOWLEDGE_SEMANTIC_PROVIDER must be 'index' or 'openai'")
    return "openai" if raw == "openai" else "index"


def _optional_uuid(values: Mapping[str, str], name: str) -> UUID | None:
    raw = values.get(name, "").strip()
    if not raw:
        return None
    try:
        return UUID(raw)
    except ValueError as exc:
        raise ConfigurationError(f"{name} must be a UUID") from exc


def _read_private_credential_file(raw_path: str) -> str:
    path = Path(raw_path)
    if not path.is_absolute() or path.is_symlink():
        raise ConfigurationError("browser control-plane credential file is invalid")
    try:
        metadata = path.stat()
        payload = path.read_bytes()
    except OSError as exc:
        raise ConfigurationError("browser control-plane credential file is unavailable") from exc
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o077 or metadata.st_size > 4096:
        raise ConfigurationError("browser control-plane credential file is invalid")
    try:
        value = payload.decode("ascii").removesuffix("\n").removesuffix("\r")
    except UnicodeDecodeError as exc:
        raise ConfigurationError("browser control-plane credential file is invalid") from exc
    if not 32 <= len(value) <= 512 or any(character.isspace() for character in value):
        raise ConfigurationError("browser control-plane credential file is invalid")
    return value


def _read_private_surface_secret_file(raw_path: str, name: str) -> str:
    path = Path(raw_path)
    if not path.is_absolute() or path.is_symlink():
        raise ConfigurationError(f"{name} must be an absolute private regular file")
    try:
        metadata = path.stat()
        payload = path.read_bytes()
    except OSError as exc:
        raise ConfigurationError(f"{name} is unavailable") from exc
    if (
        not stat.S_ISREG(metadata.st_mode)
        or stat.S_IMODE(metadata.st_mode) != 0o600
        or not 16 <= metadata.st_size <= 4096
    ):
        raise ConfigurationError(f"{name} must be a 0600 regular file from 16 bytes to 4 KiB")
    try:
        value = payload.decode("ascii").removesuffix("\n").removesuffix("\r")
    except UnicodeDecodeError as exc:
        raise ConfigurationError(f"{name} must contain one ASCII secret") from exc
    if not 16 <= len(value) <= 4096 or any(character.isspace() for character in value):
        raise ConfigurationError(f"{name} must contain one non-whitespace ASCII secret")
    return value


MCP_OAUTH_CALLBACK_PATH = "/v1/mcp-oauth/callback"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _private_integration_key(
    fd: int, metadata: os.stat_result, path: Path, credentials_directory: str
) -> bool:
    """Recognize a private owner file or systemd's root-and-unit-reader copy."""
    mode = stat.S_IMODE(metadata.st_mode)
    uid = os.geteuid()
    if metadata.st_uid == uid and mode in {0o400, 0o600}:
        return True
    if (
        metadata.st_uid != 0
        or mode != 0o440
        or not credentials_directory
        or path != Path(credentials_directory) / "integration-secrets"
    ):
        return False
    getxattr = getattr(os, "getxattr", None)
    if getxattr is None:
        return False
    # Linux POSIX ACL xattr v2, in canonical kernel order. Match the complete
    # ACL on the opened file so an extra reader, group or malformed entry fails.
    undefined = 0xFFFFFFFF
    entries = (
        (0x01, 4, undefined),  # Owner (root) can read.
        (0x02, 4, uid),  # This unit's user can read.
        (0x04, 0, undefined),  # Owning group has no access.
        (0x10, 4, undefined),  # Group-class mask permits read.
        (0x20, 0, undefined),  # Others have no access.
    )
    expected = struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *entry) for entry in entries)
    acl: bytes = getxattr(fd, "system.posix_acl_access")
    return acl == expected


def _integration_secrets_key(values: Mapping[str, str], enabled_role: bool) -> SecretStr | None:
    if not enabled_role:
        if values.get("INTEGRATION_SECRETS_KEY_FILE", "").strip():
            raise ConfigurationError("This role must not receive INTEGRATION_SECRETS_KEY_FILE")
        return None
    if not _parse_flag(values, "AGENT_INTEGRATION_SECRETS_ENABLED"):
        return None
    path = Path(values.get("INTEGRATION_SECRETS_KEY_FILE", ""))
    try:
        if not path.is_absolute():
            raise ValueError
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as stream:
            metadata = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_size != 32
                or not _private_integration_key(
                    stream.fileno(), metadata, path, values.get("CREDENTIALS_DIRECTORY", "")
                )
            ):
                raise ValueError
            key = stream.read(33)
            if len(key) != 32:
                raise ValueError
    except (OSError, ValueError):
        raise ConfigurationError(
            "Integration keys require a private owner-held 32-byte key file"
        ) from None
    return SecretStr(base64.urlsafe_b64encode(key).decode("ascii"))


def _mcp_servers_settings(
    values: Mapping[str, str],
) -> tuple[bool, SecretStr | None, str | None]:
    """Owner-added MCP servers fail closed without their key and callback (ADR-0255)."""

    enabled = _parse_flag(values, "AGENT_MCP_SERVERS_ENABLED")
    raw_key = values.get("MCP_AUTHORIZATION_KEY", "").strip()
    raw_callback = values.get("MCP_OAUTH_CALLBACK_URL", "").strip()
    if not enabled:
        if raw_key or raw_callback:
            raise ConfigurationError(
                "MCP_AUTHORIZATION_KEY and MCP_OAUTH_CALLBACK_URL require "
                "AGENT_MCP_SERVERS_ENABLED=1"
            )
        return False, None, None
    if not raw_key:
        raise ConfigurationError("AGENT_MCP_SERVERS_ENABLED=1 requires MCP_AUTHORIZATION_KEY")
    try:
        decoded = base64.urlsafe_b64decode(raw_key + "=" * (-len(raw_key) % 4))
    except (ValueError, binascii.Error) as exc:
        raise ConfigurationError("MCP_AUTHORIZATION_KEY must be base64url") from exc
    if len(decoded) != 32:
        raise ConfigurationError("MCP_AUTHORIZATION_KEY must encode exactly 32 bytes")
    if not raw_callback:
        raise ConfigurationError("AGENT_MCP_SERVERS_ENABLED=1 requires MCP_OAUTH_CALLBACK_URL")
    callback = urlsplit(raw_callback)
    secure = callback.scheme == "https" or (
        callback.scheme == "http" and callback.hostname in _LOOPBACK_HOSTS
    )
    if (
        not secure
        or callback.hostname is None
        or callback.username is not None
        or callback.path != MCP_OAUTH_CALLBACK_PATH
        or callback.query
        or callback.fragment
    ):
        raise ConfigurationError(
            "MCP_OAUTH_CALLBACK_URL must be an HTTPS (or loopback HTTP) URL ending in "
            f"{MCP_OAUTH_CALLBACK_PATH}"
        )
    return True, SecretStr(raw_key), raw_callback


def _svp_credential_path(raw_path: str) -> str:
    """Validate where the Scale VP grant lives without reading the grant (ADR-0153)."""

    if not raw_path:
        raise ConfigurationError("AGENT_SVP_ENABLED=1 requires SVP_CREDENTIAL_FILE")
    path = Path(raw_path)
    if not path.is_absolute() or path.is_symlink():
        raise ConfigurationError("SVP_CREDENTIAL_FILE must be an absolute private regular file")
    try:
        metadata = path.stat()
    except OSError as exc:
        raise ConfigurationError("SVP_CREDENTIAL_FILE is unavailable") from exc
    if not stat.S_ISREG(metadata.st_mode) or stat.S_IMODE(metadata.st_mode) != 0o600:
        raise ConfigurationError("SVP_CREDENTIAL_FILE must be a 0600 regular file")
    # The bridge reads the grant, rewrites it beside a lock file and syncs its
    # directory, so a grant this service cannot read or replace fails here
    # rather than in the child at its first refresh.
    if not os.access(path, os.R_OK) or not os.access(path.parent, os.R_OK | os.W_OK | os.X_OK):
        raise ConfigurationError(
            "SVP_CREDENTIAL_FILE must be readable, in a directory this service can read and write"
        )
    return str(path)


_GMAIL_CREDENTIAL_FILES = {
    "gmail_read": (
        "GMAIL_READ_CREDENTIAL_FILE",
        "https://www.googleapis.com/auth/gmail.readonly",
    ),
    "gmail_write": (
        "GMAIL_WRITE_CREDENTIAL_FILE",
        "https://www.googleapis.com/auth/gmail.modify",
    ),
    "gmail_send": (
        "GMAIL_SEND_CREDENTIAL_FILE",
        "https://www.googleapis.com/auth/gmail.send",
    ),
}
_GMAIL_ACCOUNT_ID = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_GMAIL_ACCOUNT_LIMIT = 8
_GMAIL_MANIFEST_FIELDS = frozenset({"version", "default_account", "accounts"})
_GMAIL_ACCOUNT_FIELDS = frozenset(
    {
        "account_id",
        "read_credential_file",
        "write_credential_file",
        "send_credential_file",
    }
)
_GMAIL_NAMED_CREDENTIAL = re.compile(r"^gmail_[a-z][a-z0-9_]{0,31}_(?:read|write|send)$")


def _read_calendar_credential_file(raw_path: str) -> str:
    """Load an owner-only grant while preserving actionable setup errors."""
    name = "CALENDAR_READ_CREDENTIAL_FILE"
    path = Path(raw_path)
    if not path.is_absolute() or path.is_symlink():
        raise ConfigurationError(f"{name} must be an absolute private regular file")
    try:
        metadata = path.stat()
    except OSError as exc:
        raise ConfigurationError(f"{name} is unavailable") from exc
    if (
        not stat.S_ISREG(metadata.st_mode)
        or stat.S_IMODE(metadata.st_mode) != 0o600
        or not 1 <= metadata.st_size <= 16384
    ):
        raise ConfigurationError(f"{name} must be a 0600 regular file under 16 KiB")
    try:
        loaded = json.loads(path.read_bytes())
    except (OSError, ValueError, UnicodeError) as exc:
        raise ConfigurationError(f"{name} is unavailable or invalid") from exc
    fields = {"client_id", "client_secret", "refresh_token", "scope", "calendar_ids"}
    if not isinstance(loaded, dict) or set(loaded) != fields:
        raise ConfigurationError(f"{name} has an invalid credential shape")
    if any(
        not isinstance(loaded[key], str) or not loaded[key].strip() or len(loaded[key]) > 4096
        for key in ("client_id", "client_secret", "refresh_token")
    ):
        raise ConfigurationError(f"{name} has invalid credentials")
    expected = {
        "https://www.googleapis.com/auth/calendar.calendarlist.readonly",
        "https://www.googleapis.com/auth/calendar.events.readonly",
    }
    if not isinstance(loaded["scope"], str) or set(loaded["scope"].split()) != expected:
        raise ConfigurationError(f"{name} requires the exact read-only scopes")
    ids = loaded["calendar_ids"]
    if (
        not isinstance(ids, list)
        or not 1 <= len(ids) <= 16
        or any(
            not isinstance(value, str)
            or not value.strip()
            or len(value) > 1024
            or any(ord(c) < 32 for c in value)
            for value in ids
        )
    ):
        raise ConfigurationError(f"{name} requires selected calendar IDs")
    if len(set(ids)) != len(ids):
        raise ConfigurationError(f"{name} has duplicate calendar IDs")
    return json.dumps(loaded, sort_keys=True, separators=(",", ":"))


def _read_gmail_credential_file(
    raw_path: str,
    name: str,
    expected_scope: str,
    *,
    expected_account_id: str | None = None,
) -> str:
    path = Path(raw_path)
    if not path.is_absolute() or path.is_symlink():
        raise ConfigurationError(f"{name} must be an absolute private regular file")
    try:
        metadata = path.stat()
        payload = path.read_bytes()
    except OSError as exc:
        raise ConfigurationError(f"{name} is unavailable") from exc
    if (
        not stat.S_ISREG(metadata.st_mode)
        or stat.S_IMODE(metadata.st_mode) != 0o600
        or not 1 <= metadata.st_size <= 16_384
    ):
        raise ConfigurationError(f"{name} must be a 0600 regular file under 16 KiB")
    try:
        loaded: object = json.loads(payload)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ConfigurationError(f"{name} is not a valid credential document") from exc
    expected_fields = {
        "client_id",
        "client_secret",
        "refresh_token",
        "scope",
    }
    if expected_account_id is not None:
        expected_fields.add("account_id")
    if not isinstance(loaded, dict) or set(loaded) != expected_fields:
        raise ConfigurationError(f"{name} has an invalid credential shape")
    for field in ("client_id", "client_secret", "refresh_token"):
        value = loaded.get(field)
        if not isinstance(value, str) or not value or len(value) > 4096:
            raise ConfigurationError(f"{name} has an invalid credential shape")
    if loaded.get("scope") != expected_scope:
        raise ConfigurationError(f"{name} does not carry its exact Google scope")
    if expected_account_id is not None and loaded.get("account_id") != expected_account_id:
        raise ConfigurationError(f"{name} does not carry its configured account id")
    return json.dumps(loaded, sort_keys=True, separators=(",", ":"))


def _gmail_server_id(account_id: str, mode: str, *, is_default: bool) -> str:
    return f"gmail_{mode}" if is_default else f"gmail_{account_id}_{mode}"


def _read_gmail_accounts_file(
    raw_path: str,
    *,
    load_credentials: bool = True,
) -> tuple[tuple[str, ...], dict[str, str]]:
    path = Path(raw_path)
    if not path.is_absolute() or path.is_symlink():
        raise ConfigurationError("GMAIL_ACCOUNTS_FILE must be an absolute regular file")
    try:
        metadata = path.stat()
        payload = path.read_bytes()
    except OSError as exc:
        raise ConfigurationError("GMAIL_ACCOUNTS_FILE is unavailable") from exc
    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_mode & 0o022
        or not 1 <= metadata.st_size <= 65_536
    ):
        raise ConfigurationError("GMAIL_ACCOUNTS_FILE is invalid")
    try:
        loaded: object = json.loads(payload)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ConfigurationError("GMAIL_ACCOUNTS_FILE is invalid") from exc
    if not isinstance(loaded, dict) or set(loaded) != _GMAIL_MANIFEST_FIELDS:
        raise ConfigurationError("GMAIL_ACCOUNTS_FILE has an invalid shape")
    version = loaded.get("version")
    default_account = loaded.get("default_account")
    accounts = loaded.get("accounts")
    if type(version) is not int or version != 1:
        raise ConfigurationError("GMAIL_ACCOUNTS_FILE has an unsupported version")
    if not isinstance(default_account, str) or _GMAIL_ACCOUNT_ID.fullmatch(default_account) is None:
        raise ConfigurationError("GMAIL_ACCOUNTS_FILE has an invalid default account")
    if not isinstance(accounts, list) or not 1 <= len(accounts) <= _GMAIL_ACCOUNT_LIMIT:
        raise ConfigurationError("GMAIL_ACCOUNTS_FILE must declare one through eight accounts")

    by_id: dict[str, dict[str, object]] = {}
    for account in accounts:
        if not isinstance(account, dict) or set(account) != _GMAIL_ACCOUNT_FIELDS:
            raise ConfigurationError("GMAIL_ACCOUNTS_FILE has an invalid account shape")
        account_id = account.get("account_id")
        if not isinstance(account_id, str) or _GMAIL_ACCOUNT_ID.fullmatch(account_id) is None:
            raise ConfigurationError("GMAIL_ACCOUNTS_FILE has an invalid account id")
        if account_id in by_id:
            raise ConfigurationError("GMAIL_ACCOUNTS_FILE has a duplicate account id")
        by_id[account_id] = account
    if default_account not in by_id:
        raise ConfigurationError("GMAIL_ACCOUNTS_FILE default account is not declared")

    account_ids = (default_account, *sorted(set(by_id) - {default_account}))
    credentials: dict[str, str] = {}
    for index, account_id in enumerate(account_ids):
        account = by_id[account_id]
        for credential_name, (_legacy_variable, scope) in _GMAIL_CREDENTIAL_FILES.items():
            mode = credential_name.removeprefix("gmail_")
            field = f"{mode}_credential_file"
            raw_credential_path = account.get(field)
            if (
                not isinstance(raw_credential_path, str)
                or not raw_credential_path
                or not Path(raw_credential_path).is_absolute()
            ):
                raise ConfigurationError("GMAIL_ACCOUNTS_FILE has an invalid account shape")
            if not load_credentials:
                continue
            server_id = _gmail_server_id(account_id, mode, is_default=index == 0)
            credentials[server_id] = _read_gmail_credential_file(
                raw_credential_path,
                f"GMAIL_ACCOUNTS_FILE account {account_id} {mode}",
                scope,
                expected_account_id=account_id,
            )
    return account_ids, credentials


_GITHUB_REPOSITORY = re.compile(r"^[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}$")
_COCKPIT_BRANCH = re.compile(r"^cockpit/[a-z0-9][a-z0-9-]{0,62}$")


def _optional_positive_int(values: Mapping[str, str], name: str) -> int | None:
    raw = values.get(name, "").strip()
    if not raw:
        return None
    if not raw.isdigit() or int(raw) <= 0:
        raise ConfigurationError(f"{name} must be a positive integer")
    return int(raw)


def _validate_private_regular_file(path: Path, name: str) -> None:
    if not path.is_absolute() or path.is_symlink():
        raise ConfigurationError(f"{name} must be an absolute private regular file")
    try:
        metadata = path.stat()
    except OSError as exc:
        raise ConfigurationError(f"{name} is unavailable") from exc
    if not stat.S_ISREG(metadata.st_mode) or stat.S_IMODE(metadata.st_mode) != 0o600:
        raise ConfigurationError(f"{name} must be a regular file with mode 0600")


def _read_yaml(path: Path) -> dict[str, Any]:
    try:
        loaded: object = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigurationError(f"cannot load configuration file {path}") from exc
    if not isinstance(loaded, dict):
        raise ConfigurationError(f"configuration file {path} must contain a mapping")
    return {str(key): value for key, value in loaded.items()}


def _merge_mappings(base: Mapping[str, Any], overlay: Mapping[str, Any]) -> dict[str, Any]:
    """Recursively overlay mappings while retaining untouched shipped siblings."""

    merged = {str(key): value for key, value in base.items()}
    for key, value in overlay.items():
        normalized_key = str(key)
        current = merged.get(normalized_key)
        if isinstance(current, Mapping) and isinstance(value, Mapping):
            merged[normalized_key] = _merge_mappings(current, value)
        else:
            merged[normalized_key] = value
    return merged


def _validate_document_value(
    relative: str,
    path: str,
    value: object,
    shipped: object,
) -> None:
    location = f"{relative}:{path}"
    if isinstance(shipped, Mapping):
        if not isinstance(value, Mapping):
            raise ConfigurationError(f"{location} must be a mapping")
        for key, shipped_value in shipped.items():
            normalized_key = str(key)
            if normalized_key not in value:
                raise ConfigurationError(f"{location}.{normalized_key} is required")
            child_path = f"{path}.{normalized_key}" if path else normalized_key
            _validate_document_value(
                relative,
                child_path,
                value[normalized_key],
                shipped_value,
            )
        return
    if isinstance(shipped, bool):
        valid_type = isinstance(value, bool)
        expected = "a boolean"
    elif isinstance(shipped, int):
        valid_type = isinstance(value, int) and not isinstance(value, bool)
        expected = "an integer"
    elif isinstance(shipped, float):
        valid_type = isinstance(value, (int, float)) and not isinstance(value, bool)
        expected = "a number"
    else:
        valid_type = isinstance(value, type(shipped))
        expected = f"a {type(shipped).__name__}"
    if not valid_type:
        raise ConfigurationError(f"{location} must be {expected}")
    minimum = MINIMUM_CONFIG_VALUES.get(location)
    if (
        minimum is not None
        and isinstance(value, (int, float))
        and ((isinstance(value, float) and not isfinite(value)) or value < minimum)
    ):
        raise ConfigurationError(f"{location} must be at least {minimum}")


def _validate_config_document(
    relative: str,
    merged: Mapping[str, Any],
    shipped: Mapping[str, Any],
    interpolation: Mapping[str, str],
) -> None:
    _validate_document_value(relative, "", merged, shipped)
    if relative == "runtime/browser-workflows.yaml":
        from agent_core.domain.browser_workflows import BrowserWorkflowCatalog

        try:
            BrowserWorkflowCatalog.model_validate(merged)
        except ValueError as exc:
            raise ConfigurationError("invalid reviewed browser workflow catalog") from exc
    if relative == "runtime/limits.yaml":
        retry_delays = merged["notifications"]["retry_delays_seconds"]
        if (
            not isinstance(retry_delays, list)
            or not retry_delays
            or any(
                not isinstance(value, (int, float))
                or isinstance(value, bool)
                or not isfinite(value)
                or value <= 0
                for value in retry_delays
            )
        ):
            raise ConfigurationError(
                "runtime/limits.yaml:notifications.retry_delays_seconds "
                "must contain positive numbers"
            )
        surface_retry_delays = merged["surfaces"]["retry_delays_seconds"]
        if (
            not isinstance(surface_retry_delays, list)
            or not surface_retry_delays
            or any(
                not isinstance(value, (int, float))
                or isinstance(value, bool)
                or not isfinite(value)
                or value <= 0
                for value in surface_retry_delays
            )
        ):
            raise ConfigurationError(
                "runtime/limits.yaml:surfaces.retry_delays_seconds must contain positive numbers"
            )
    if relative == "sandbox/limits.yaml":
        resources = merged["resources"]
        for name, value in resources.items():
            if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                raise ConfigurationError(
                    f"sandbox/limits.yaml:resources.{name} must be a positive integer"
                )
        artifacts = merged["artifacts"]
        for name, value in artifacts.items():
            if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                raise ConfigurationError(
                    f"sandbox/limits.yaml:artifacts.{name} must be a positive integer"
                )
        egress = merged["egress"]
        if egress["mode"] not in {"deny", "allowlist"}:
            raise ConfigurationError("sandbox/limits.yaml:egress.mode must be deny or allowlist")
        destinations = egress["destinations"]
        if not isinstance(destinations, list):
            raise ConfigurationError("sandbox/limits.yaml:egress.destinations must be a list")
        from agent_core.execution.egress_core import validate_host_and_ports

        for index, destination in enumerate(destinations):
            if not isinstance(destination, Mapping):
                raise ConfigurationError(
                    f"sandbox/limits.yaml:egress.destinations.{index} must be a mapping"
                )
            try:
                host = destination["host"]
                ports = destination["ports"]
                if (
                    not isinstance(host, str)
                    or not isinstance(ports, list)
                    or any(not isinstance(port, int) or isinstance(port, bool) for port in ports)
                ):
                    raise TypeError
                validate_host_and_ports(host, frozenset(ports))
            except (KeyError, TypeError, ValueError) as exc:
                raise ConfigurationError(
                    f"sandbox/limits.yaml:egress.destinations.{index} is invalid"
                ) from exc
    _validate_interpolation(relative, merged, interpolation)


def _validate_interpolation(
    relative: str,
    document: Mapping[str, Any],
    interpolation: Mapping[str, str],
) -> None:
    serialized = yaml.safe_dump(dict(document), sort_keys=True)
    referenced = set(INTERPOLATION.findall(serialized))
    if relative.startswith("policy/") and referenced:
        raise ConfigurationError(
            f"{relative} cannot use policy-semantic interpolation; policy hashes must cover "
            "the effective rules"
        )
    missing = sorted(referenced - interpolation.keys())
    if missing:
        names = ", ".join(missing)
        raise ConfigurationError(f"{relative} references unavailable interpolation: {names}")


def _validate_documents(config_dir: Path | None, interpolation: Mapping[str, str]) -> None:
    overlay_files: dict[str, Path] = {}
    if config_dir is not None:
        if not config_dir.is_dir():
            raise ConfigurationError(f"AGENT_CONFIG_DIR is not a directory: {config_dir}")
        for path in config_dir.rglob("*"):
            if not path.is_file():
                continue
            relative = path.relative_to(config_dir).as_posix()
            is_provider_profile = relative.startswith("models/providers/") and relative.endswith(
                ".yaml"
            )
            if relative not in SHIPPED_CONFIGS and not is_provider_profile:
                raise ConfigurationError(f"overlay has no shipped counterpart: {relative}")
            if relative == FROZEN_CONFIG:
                raise ConfigurationError("policy/hardline.yaml cannot be overlaid")
            if relative in SHIPPED_CONFIGS:
                overlay_files[relative] = path
            elif is_provider_profile:
                _validate_interpolation(relative, _read_yaml(path), interpolation)

    for relative in SHIPPED_CONFIGS:
        shipped = _read_yaml(PACKAGE_ROOT / relative)
        overlay_path = overlay_files.get(relative)
        merged = shipped
        if overlay_path is not None:
            merged = _merge_mappings(shipped, _read_yaml(overlay_path))
        _validate_config_document(relative, merged, shipped, interpolation)


def load_config_document(settings: Settings, relative: str) -> dict[str, Any]:
    """Load one validated versioned document with its recursive operator overlay."""

    if relative not in SHIPPED_CONFIGS:
        raise ConfigurationError(f"unknown shipped configuration document: {relative}")
    shipped = _read_yaml(PACKAGE_ROOT / relative)
    if relative == "policy/default.yaml" and settings.device_folder_enabled:
        # The additional rule changes the policy identity only in deployments
        # that enable Mac folder writes. Operator overlays still apply below.
        shipped["tool_rules"]["device.folder.write"] = {"decision": "allow"}
    merged = shipped
    if settings.config_dir is not None and relative != FROZEN_CONFIG:
        overlay = settings.config_dir / relative
        if overlay.is_file():
            merged = _merge_mappings(shipped, _read_yaml(overlay))
    _validate_config_document(relative, merged, shipped, settings.interpolation)
    return merged


def _validate_release_id(release_id: str | None) -> None:
    if release_id is not None and RELEASE_ID_PATTERN.fullmatch(release_id) is None:
        raise ConfigurationError(
            "VEETBOT_RELEASE_ID must be YYYYMMDD-HHMMSS followed by a 7-40 character "
            "lowercase hexadecimal revision"
        )


def shipped_policy_version(policy_profile: str = "default") -> str:
    """The compiled policy version the shipped documents produce for a profile.

    Release evidence binds to this value, so a change to the shipped policy
    documents invalidates every bundled artifact; the bundle test compares each
    artifact against it. Operator overlays under ``AGENT_CONFIG_DIR`` are not
    part of the shipped tree and are deliberately outside this computation.
    """

    from agent_core.policy.loader import load_ruleset_documents

    profile = _read_yaml(PACKAGE_ROOT / "policy" / "default.yaml")
    hardline = _read_yaml(PACKAGE_ROOT / "policy" / "hardline.yaml")
    ruleset = load_ruleset_documents(profile, hardline)
    if ruleset.profile_name != policy_profile:
        raise ConfigurationError(
            f"no shipped policy profile named {policy_profile!r}; "
            f"the shipped profile is {ruleset.profile_name!r}"
        )
    return ruleset.policy_version


def load_provider_extraction_evidence(
    path: Path,
) -> ProviderExtractionEvaluationEvidence:
    """Load a reviewable activation artifact and reject incomplete or failed evidence."""

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return ProviderExtractionEvaluationEvidence.model_validate(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValidationError) as exc:
        raise ConfigurationError(
            "provider-backed memory extraction evaluation evidence did not pass"
        ) from exc


def load_memory_distillation_evidence(path: Path) -> MemoryDistillationEvidence:
    """Load a passing formation@9 comparative-evaluation artifact."""

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return MemoryDistillationEvidence.model_validate(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValidationError) as exc:
        raise ConfigurationError(
            "adaptive memory distillation evaluation evidence did not pass"
        ) from exc


def load_people_formation_evidence(path: Path) -> PeopleFormationEvidence:
    """Validate the new policy independently; old artifacts cannot activate it."""
    try:
        return PeopleFormationEvidence.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise ConfigurationError("People formation evaluation evidence did not pass") from exc


def load_memory_release_evidence(
    path: Path,
) -> ProviderExtractionEvaluationEvidence | MemoryDistillationEvidence:
    """Load either supported provider-memory activation artifact."""

    try:
        return load_memory_distillation_evidence(path)
    except ConfigurationError:
        try:
            return load_provider_extraction_evidence(path)
        except ConfigurationError as exc:
            raise ConfigurationError("provider memory release evidence did not pass") from exc


def provider_extraction_evidence_paths(settings: Settings) -> tuple[Path, ...]:
    """Return operator evidence first, followed by immutable release-bundled evidence."""

    paths: list[Path] = []
    if settings.memory_provider_extraction_evidence is not None:
        paths.append(settings.memory_provider_extraction_evidence)
    if PROVIDER_EXTRACTION_RELEASE_EVIDENCE_ROOT.is_dir():
        paths.extend(sorted(PROVIDER_EXTRACTION_RELEASE_EVIDENCE_ROOT.glob("*.json")))
    return tuple(dict.fromkeys(paths))


def _provider_extraction_evidence_is_valid(
    path: Path, *, policy_pin: MemoryFormationPolicyPin | None = None, people_enabled: bool = False
) -> bool:
    """Whether an artifact can satisfy required mode under the operator's pin.

    Composition skips distillation evidence under a provider-assisted pin and
    provider-assisted evidence when pinned to ``formation@9``, and a pin to
    ``formation@8`` or ``formation@10`` accepts only that policy's artifact, so
    startup must judge the same evidence or it approves a configuration that
    then fails one layer later.
    """

    try:
        if policy_pin is None and people_enabled:
            try:
                load_people_formation_evidence(path)
                return True
            except ConfigurationError:
                pass
        if policy_pin is MemoryFormationPolicyPin.PEOPLE:
            load_people_formation_evidence(path)
            return True
        if policy_pin in (
            MemoryFormationPolicyPin.PROVIDER_ASSISTED,
            MemoryFormationPolicyPin.REPAIRED_PROVIDER_ASSISTED,
        ):
            evidence = load_provider_extraction_evidence(path)
            return evidence.formation_policy_version == policy_pin.value
        if policy_pin is MemoryFormationPolicyPin.DISTILLATION:
            load_memory_distillation_evidence(path)
        else:
            load_memory_release_evidence(path)
    except ConfigurationError:
        return False
    return True


def validate_settings(
    settings: Settings,
    *,
    require_auth_token: bool = True,
    require_execution_environment: bool = True,
    require_email_credentials: bool = True,
    require_surface_credentials: bool = False,
    require_call_credentials: bool = True,
    require_owner_scopes: bool = True,
) -> None:
    """Refuse unsafe deployment identities before constructing resources."""

    _validate_release_id(settings.release_id)
    if (
        settings.memory_formation_policy_pin is MemoryFormationPolicyPin.PEOPLE
        and not settings.people_enabled
    ):
        raise ConfigurationError("formation@11 requires AGENT_PEOPLE_ENABLED")
    if settings.memory_provider_extraction_mode is MemoryProviderExtractionMode.REQUIRED and not (
        settings.people_enabled
        and settings.memory_formation_policy_pin in (None, MemoryFormationPolicyPin.PEOPLE)
    ):
        evidence_paths = provider_extraction_evidence_paths(settings)
        if not evidence_paths:
            raise ConfigurationError(
                "provider-backed memory extraction requires evaluation evidence"
            )
        required_paths = (
            (settings.memory_provider_extraction_evidence,)
            if settings.memory_provider_extraction_evidence is not None
            else evidence_paths
        )
        if not any(
            _provider_extraction_evidence_is_valid(
                path,
                policy_pin=settings.memory_formation_policy_pin,
                people_enabled=settings.people_enabled,
            )
            for path in required_paths
        ):
            raise ConfigurationError(
                "provider-backed memory extraction evaluation evidence did not pass"
            )
    if settings.skill_background_review_enabled and not settings.skill_authoring_enabled:
        raise ConfigurationError("skill background review requires skill authoring to be enabled")
    if settings.notification_api_enabled != settings.notification_dispatch_enabled:
        raise ConfigurationError(
            "notification API and dispatch flags must be enabled or disabled together"
        )
    if settings.device_channel_enabled != (
        settings.device_sms_enabled or settings.device_folder_enabled
    ):
        raise ConfigurationError(
            "device channel and SMS or Mac folder flags must be enabled together"
        )
    if settings.surface_api_enabled != settings.surface_worker_enabled:
        raise ConfigurationError(
            "surface API and worker flags must be enabled or disabled together"
        )
    if settings.surface_whatsapp_enabled and not (
        settings.surface_api_enabled and settings.surface_worker_enabled
    ):
        raise ConfigurationError("WhatsApp requires surface API and worker enablement")
    surface_secret_values = {
        "AGENT_SURFACE_TELEGRAM_TOKEN_FILE": settings.surface_telegram_token,
        "AGENT_SURFACE_WHATSAPP_TOKEN_FILE": settings.surface_whatsapp_token,
        "AGENT_SURFACE_WHATSAPP_APP_SECRET_FILE": settings.surface_whatsapp_app_secret,
        "AGENT_SURFACE_WHATSAPP_VERIFY_TOKEN_FILE": settings.surface_whatsapp_verify_token,
    }
    if require_surface_credentials and settings.surface_worker_enabled:
        if settings.surface_telegram_token is None:
            raise ConfigurationError(
                "surface worker enablement requires AGENT_SURFACE_TELEGRAM_TOKEN_FILE"
            )
        if settings.surface_whatsapp_enabled:
            required_whatsapp: dict[str, object | None] = {
                **{
                    name: value
                    for name, value in surface_secret_values.items()
                    if name != "AGENT_SURFACE_TELEGRAM_TOKEN_FILE"
                },
                "AGENT_SURFACE_WHATSAPP_PHONE_NUMBER_ID": (
                    settings.surface_whatsapp_phone_number_id
                ),
                "AGENT_SURFACE_WHATSAPP_GRAPH_API_VERSION": (
                    settings.surface_whatsapp_graph_api_version
                ),
            }
            missing_whatsapp = [name for name, value in required_whatsapp.items() if value is None]
            if missing_whatsapp:
                raise ConfigurationError(
                    "WhatsApp enablement requires " + ", ".join(missing_whatsapp)
                )
    if not require_surface_credentials and any(surface_secret_values.values()):
        raise ConfigurationError("surface secrets may be loaded only by the surface worker")
    if settings.email_account_ids and (
        not 1 <= len(settings.email_account_ids) <= _GMAIL_ACCOUNT_LIMIT
        or len(set(settings.email_account_ids)) != len(settings.email_account_ids)
        or any(
            _GMAIL_ACCOUNT_ID.fullmatch(account_id) is None
            for account_id in settings.email_account_ids
        )
    ):
        raise ConfigurationError("Gmail account ids are invalid")
    if settings.email_account_ids:
        expected_gmail_credentials = {
            _gmail_server_id(account_id, mode, is_default=index == 0)
            for index, account_id in enumerate(settings.email_account_ids)
            for mode in ("read", "write", "send")
        }
    else:
        expected_gmail_credentials = set(_GMAIL_CREDENTIAL_FILES)
    configured_gmail_credentials = {
        name
        for name in settings.credentials
        if name in _GMAIL_CREDENTIAL_FILES or _GMAIL_NAMED_CREDENTIAL.fullmatch(name)
    }
    if (
        require_email_credentials
        and settings.email_enabled
        and configured_gmail_credentials != expected_gmail_credentials
    ):
        raise ConfigurationError("email enablement requires every configured Gmail credential")
    if not settings.email_enabled and configured_gmail_credentials:
        raise ConfigurationError("Gmail credentials require AGENT_EMAIL_ENABLED=1")
    if not settings.email_enabled and settings.email_account_ids:
        raise ConfigurationError("Gmail accounts require AGENT_EMAIL_ENABLED=1")
    if settings.call_enabled and settings.call_configuration is None:
        raise ConfigurationError("calling requires BLAND_CONFIGURATION_FILE")
    if (
        settings.call_ingress_enabled or settings.call_notifications_enabled
    ) and not settings.call_enabled:
        raise ConfigurationError("calling ingress and notifications require AGENT_CALL_ENABLED=1")
    call_credentials = set(settings.credentials) & {"bland_read", "bland_call"}
    if (
        require_call_credentials
        and settings.call_enabled
        and call_credentials != {"bland_read", "bland_call"}
    ):
        raise ConfigurationError("calling requires BLAND_API_KEY_FILE")
    if call_credentials and not settings.call_enabled:
        raise ConfigurationError("Bland credentials require AGENT_CALL_ENABLED=1")
    if settings.call_notifications_enabled and not settings.notification_api_enabled:
        raise ConfigurationError("call notifications require the notification service")
    apns_values = {
        "APNS_KEY_FILE": settings.apns_key_file,
        "APNS_KEY_ID": settings.apns_key_id,
        "APNS_TEAM_ID": settings.apns_team_id,
        "APNS_TOPIC": settings.apns_topic,
    }
    configured_apns = [name for name, value in apns_values.items() if value is not None]
    if settings.push_provider is PushProviderKind.APNS:
        missing_apns = [name for name, value in apns_values.items() if value is None]
        if missing_apns:
            raise ConfigurationError("PUSH_PROVIDER=apns requires " + ", ".join(missing_apns))
        if not settings.notification_dispatch_enabled:
            raise ConfigurationError(
                "PUSH_PROVIDER=apns requires notification dispatch to be enabled"
            )
        assert settings.apns_key_file is not None
        _validate_private_regular_file(settings.apns_key_file, "APNS_KEY_FILE")
    elif configured_apns:
        raise ConfigurationError(", ".join(configured_apns) + " require PUSH_PROVIDER=apns")
    if require_auth_token and settings.auth_mode is AuthMode.TOKEN and settings.auth_token is None:
        raise ConfigurationError("AUTH_TOKEN is required when AUTH_MODE=token")
    if (
        require_execution_environment
        and settings.sandbox in {SandboxMechanism.DOCKER, SandboxMechanism.FAKE}
        and (
            settings.deployment_mode is DeploymentMode.PRODUCTION
            or settings.auth_mode is not AuthMode.DEV
        )
    ):
        raise ConfigurationError(
            "unsafe sandbox configuration: "
            f"DEPLOYMENT_MODE={settings.deployment_mode.value}, "
            f"AUTH_MODE={settings.auth_mode.value}, "
            f"SANDBOX_MECHANISM={settings.sandbox.value}; "
            "startup refuses docker and fake unless DEPLOYMENT_MODE=development "
            "and AUTH_MODE=dev"
        )
    if (
        require_execution_environment
        and settings.deployment_mode is DeploymentMode.PRODUCTION
        and settings.sandbox in {SandboxMechanism.GVISOR, SandboxMechanism.MICROVM}
        and settings.execution_service_socket is None
    ):
        raise ConfigurationError(
            "production sandboxing requires AGENT_EXECUTION_SERVICE_SOCKET so application "
            "processes never access the container runtime"
        )
    if settings.deployment_mode is DeploymentMode.PRODUCTION and settings.auth_mode is AuthMode.DEV:
        raise ConfigurationError(
            "unsafe authentication configuration: DEPLOYMENT_MODE=production refuses AUTH_MODE=dev"
        )
    if settings.auth_mode is AuthMode.TOKEN:
        required_identity: dict[str, object] = {
            "AUTH_TENANT_ID": settings.auth_tenant_id,
            "AUTH_PRINCIPAL_ID": settings.auth_principal_id,
        }
        # Calling roles act for the owner principal but hold none of its scopes.
        if require_owner_scopes:
            required_identity["AUTH_SCOPES"] = settings.auth_scopes
        missing = [name for name, value in required_identity.items() if not value]
        if missing:
            raise ConfigurationError(
                "token authentication requires a configured principal: " + ", ".join(missing)
            )
    if (
        settings.browser_provider is BrowserProviderKind.PLAYWRIGHT
        and not settings.browser_allowed_origins
    ):
        raise ConfigurationError(
            "BROWSER_ALLOWED_ORIGINS is required when BROWSER_PROVIDER=playwright"
        )
    if settings.browser_provider is BrowserProviderKind.HOSTED:
        if settings.browser_profile_service_url is None:
            raise ConfigurationError(
                "BROWSER_PROFILE_SERVICE_URL is required when BROWSER_PROVIDER=hosted"
            )
        if settings.browser_profile_id is None and settings.browser_allowed_origins:
            raise ConfigurationError(
                "BROWSER_PROFILE_ID is required when hosted origins are configured"
            )
        if settings.browser_profile_id is not None and not settings.browser_allowed_origins:
            raise ConfigurationError(
                "BROWSER_ALLOWED_ORIGINS is required for a pinned hosted browser profile"
            )
        if "browser_profile_control_plane" not in settings.credentials:
            raise ConfigurationError(
                "a browser profile control-plane credential is required when "
                "BROWSER_PROVIDER=hosted"
            )
    elif settings.browser_profile_id is not None:
        raise ConfigurationError("BROWSER_PROFILE_ID requires BROWSER_PROVIDER=hosted")
    if (
        settings.browser_grant_id is not None
        and settings.browser_provider is not BrowserProviderKind.HOSTED
    ):
        raise ConfigurationError("BROWSER_GRANT_ID requires BROWSER_PROVIDER=hosted")
    if settings.browser_grant_id is not None and settings.browser_profile_id is None:
        raise ConfigurationError("BROWSER_GRANT_ID requires BROWSER_PROFILE_ID")
    if settings.browser_run_purpose is not None and settings.browser_grant_id is None:
        raise ConfigurationError("BROWSER_RUN_PURPOSE requires BROWSER_GRANT_ID")
    if (
        settings.browser_task_grants_enabled
        and settings.browser_provider is not BrowserProviderKind.HOSTED
    ):
        raise ConfigurationError("BROWSER_TASK_GRANTS_ENABLED requires BROWSER_PROVIDER=hosted")
    if settings.browser_task_grant_scopes and not settings.browser_task_grants_enabled:
        raise ConfigurationError("BROWSER_TASK_GRANT_SCOPES requires BROWSER_TASK_GRANTS_ENABLED=1")


def validate_runtime_identity(
    settings: Settings, *, tenant_id: str, principal_id: str, policy_profile: str
) -> None:
    """Keep evaluation identities and profiles out of production compositions."""

    if settings.deployment_mode is not DeploymentMode.PRODUCTION:
        return
    if (
        tenant_id.startswith("tenant_eval")
        or principal_id.startswith("eval.")
        or policy_profile.startswith("eval.")
    ):
        raise ConfigurationError(
            "production refuses evaluation identity: tenant_id, principal_id, and "
            "policy_profile must not use evaluation namespaces"
        )


@dataclass(frozen=True, repr=False)
class ReliabilitySettings:
    database_url: str
    tenant_id: str
    principal_id: str
    notification_dispatch_enabled: bool
    release_id: str | None


def load_reliability_settings(environ: Mapping[str, str] | None = None) -> ReliabilitySettings:
    """Validate only the database report's identity and notification configuration."""
    values = _environment(environ)
    deployment = _parse_enum(
        DeploymentMode, _required(values, "DEPLOYMENT_MODE"), "DEPLOYMENT_MODE"
    )
    mode = _parse_enum(AuthMode, values.get("AUTH_MODE", "dev"), "AUTH_MODE")
    if deployment is DeploymentMode.PRODUCTION and mode is AuthMode.DEV:
        raise ConfigurationError("Production reliability checks require an owner identity")
    tenant, owner = "local", "local-user"
    if mode is AuthMode.TOKEN:
        tenant, owner = _required(values, "AUTH_TENANT_ID"), _required(values, "AUTH_PRINCIPAL_ID")
    release = values.get("VEETBOT_RELEASE_ID", "").strip() or None
    _validate_release_id(release)
    return ReliabilitySettings(
        _required(values, "DATABASE_URL"),
        tenant,
        owner,
        _parse_flag(values, "AGENT_NOTIFICATION_DISPATCH_ENABLED"),
        release,
    )


def load_settings(environ: Mapping[str, str] | None = None) -> Settings:
    """Load and validate the environment layer before constructing resources."""

    return _load_settings(
        environ,
        require_auth_token=True,
        require_execution_environment=True,
        load_email_credentials=True,
        load_provider_credentials=True,
        load_surface_credentials=False,
    )


def load_schedule_worker_settings(
    environ: Mapping[str, str] | None = None,
) -> Settings:
    """Load the credential-minimized environment for the scheduler-only role."""

    return _load_settings(
        environ,
        require_auth_token=False,
        require_execution_environment=False,
        load_email_credentials=False,
        load_provider_credentials=True,
        load_surface_credentials=False,
        # ADR-0291: this role mirrors the flag to vouch for the scope, never the grant.
        requires_svp_credential=False,
    )


def load_notification_worker_settings(
    environ: Mapping[str, str] | None = None,
) -> Settings:
    """Load the credential-minimized environment for the notify-only role."""

    return _load_settings(
        environ,
        require_auth_token=False,
        require_execution_environment=False,
        load_email_credentials=True,
        load_provider_credentials=True,
        load_surface_credentials=False,
    )


def load_surface_worker_settings(
    environ: Mapping[str, str] | None = None,
) -> Settings:
    """Load the credential-minimized environment for inbound surface delivery."""

    return _load_settings(
        environ,
        require_auth_token=False,
        require_execution_environment=False,
        load_email_credentials=False,
        load_provider_credentials=False,
        load_surface_credentials=True,
        refuse_provider_credentials=True,
    )


def _load_settings(
    environ: Mapping[str, str] | None,
    *,
    require_auth_token: bool,
    require_execution_environment: bool,
    load_email_credentials: bool,
    load_provider_credentials: bool,
    requires_svp_credential: bool = True,
    load_surface_credentials: bool,
    load_call_credentials: bool | None = None,
    load_call_webhook_secret: bool = False,
    require_owner_scopes: bool = True,
    refuse_provider_credentials: bool = False,
) -> Settings:
    """Validate environment settings and load credentials allowed for this service role."""
    if load_call_credentials is None:
        load_call_credentials = require_execution_environment
    values = _environment(environ)
    database_url = _required(values, "DATABASE_URL")
    deployment_mode = _parse_enum(
        DeploymentMode, _required(values, "DEPLOYMENT_MODE"), "DEPLOYMENT_MODE"
    )
    auth_mode = _parse_enum(AuthMode, values.get("AUTH_MODE", "dev"), "AUTH_MODE")
    sandbox = _parse_enum(
        SandboxMechanism, values.get("SANDBOX_MECHANISM", "docker"), "SANDBOX_MECHANISM"
    )
    raw_token = values.get("AUTH_TOKEN", "").strip()
    auth_token = SecretStr(raw_token) if raw_token else None

    if require_auth_token and auth_mode is AuthMode.TOKEN and auth_token is None:
        raise ConfigurationError("AUTH_TOKEN is required when AUTH_MODE=token")
    raw_dir = values.get("AGENT_CONFIG_DIR", "").strip()
    config_dir = Path(raw_dir).expanduser().resolve() if raw_dir else None
    if refuse_provider_credentials:
        # The surface and call roles refuse to start with a provider credential
        # they do not load, rather than leaving it there unread (inbound-surfaces.md).
        misplaced = sorted(
            name
            for name, value in values.items()
            if value.strip()
            and (
                (name.endswith("_API_KEY") and name != "BLAND_API_KEY")
                or name in _PROVIDER_CREDENTIAL_VARIABLES
            )
            and not (load_call_credentials and name == "BLAND_API_KEY_FILE")
        )
        if misplaced:
            raise ConfigurationError(
                "this role does not load these provider credentials; remove " + ", ".join(misplaced)
            )
    credentials = (
        {
            name.removesuffix("_API_KEY").lower(): SecretStr(value)
            for name, value in values.items()
            if name.endswith("_API_KEY") and name != "VEETBOT_OPENAI_KEY" and value.strip()
        }
        if load_provider_credentials
        else {}
    )
    browser_credential_file = values.get(
        "BROWSER_PROFILE_CONTROL_PLANE_CREDENTIAL_FILE",
        "",
    ).strip()
    if browser_credential_file and load_provider_credentials:
        if "browser_profile_control_plane" in credentials:
            raise ConfigurationError(
                "configure exactly one browser control-plane credential source"
            )
        credentials["browser_profile_control_plane"] = SecretStr(
            _read_private_credential_file(browser_credential_file)
        )
    veetbot_openai_key = values.get("VEETBOT_OPENAI_KEY", "").strip()
    if veetbot_openai_key and load_provider_credentials:
        credentials["openai"] = SecretStr(veetbot_openai_key)
    interpolation = {"OPENAI_MODEL": values.get("OPENAI_MODEL", "")}
    trajectory_export_enabled = _parse_flag(values, "AGENT_TRAJECTORY_EXPORT_ENABLED")
    run_steering_enabled = _parse_flag(values, "AGENT_RUN_STEERING_ENABLED")
    skill_authoring_enabled = _parse_flag(values, "AGENT_SKILL_AUTHORING_ENABLED")
    skill_background_review_enabled = _parse_flag(values, "AGENT_SKILL_BACKGROUND_REVIEW_ENABLED")
    policy_advisory_observe_enabled = _parse_flag(values, "AGENT_POLICY_ADVISORY_OBSERVE_ENABLED")
    if values.get("AGENT_MEMORY_PROVIDER_EXTRACTION_ENABLED", "").strip():
        raise ConfigurationError(
            "AGENT_MEMORY_PROVIDER_EXTRACTION_ENABLED is retired; "
            "set AGENT_MEMORY_PROVIDER_EXTRACTION_MODE explicitly"
        )
    raw_memory_mode = values.get("AGENT_MEMORY_PROVIDER_EXTRACTION_MODE", "").strip()
    memory_provider_extraction_mode = _parse_enum(
        MemoryProviderExtractionMode,
        raw_memory_mode or MemoryProviderExtractionMode.AUTO.value,
        "AGENT_MEMORY_PROVIDER_EXTRACTION_MODE",
    )
    raw_memory_evidence = values.get("AGENT_MEMORY_PROVIDER_EXTRACTION_EVIDENCE", "").strip()
    memory_provider_extraction_evidence = (
        Path(raw_memory_evidence).expanduser().resolve() if raw_memory_evidence else None
    )
    raw_memory_pin = values.get("AGENT_MEMORY_FORMATION_POLICY_PIN", "").strip()
    memory_formation_policy_pin = (
        _parse_enum(MemoryFormationPolicyPin, raw_memory_pin, "AGENT_MEMORY_FORMATION_POLICY_PIN")
        if raw_memory_pin
        else None
    )
    schedule_api_enabled = _parse_flag(values, "AGENT_SCHEDULE_API_ENABLED")
    schedule_drafts_enabled = _parse_flag(values, "AGENT_SCHEDULE_DRAFTS_ENABLED", default=True)
    schedule_worker_enabled = _parse_flag(values, "AGENT_SCHEDULE_WORKER_ENABLED")
    notification_api_enabled = _parse_flag(values, "AGENT_NOTIFICATION_API_ENABLED")
    notification_dispatch_enabled = _parse_flag(values, "AGENT_NOTIFICATION_DISPATCH_ENABLED")
    memory_api_enabled = _parse_flag(values, "AGENT_MEMORY_API_ENABLED")
    people_enabled = _parse_flag({"AGENT_PEOPLE_ENABLED": "1", **values}, "AGENT_PEOPLE_ENABLED")
    persona_api_enabled = _parse_flag(values, "AGENT_PERSONA_API_ENABLED")
    thread_folders_api_enabled = _parse_flag(values, "AGENT_THREAD_FOLDERS_API_ENABLED")
    delegation_enabled = _parse_flag(values, "AGENT_DELEGATION_ENABLED")
    records_enabled = _parse_flag(values, "AGENT_RECORDS_ENABLED")
    cockpit_enabled = _parse_flag(values, "AGENT_COCKPIT_ENABLED")
    device_channel_enabled = _parse_flag(values, "AGENT_DEVICE_CHANNEL_ENABLED")
    device_sms_enabled = _parse_flag(values, "AGENT_DEVICE_SMS_ENABLED")
    surface_api_enabled = _parse_flag(values, "AGENT_SURFACE_API_ENABLED")
    surface_worker_enabled = _parse_flag(values, "AGENT_SURFACE_WORKER_ENABLED")
    surface_whatsapp_enabled = _parse_flag(values, "AGENT_SURFACE_WHATSAPP_ENABLED")
    surface_secret_files = {
        "surface_telegram_token": "AGENT_SURFACE_TELEGRAM_TOKEN_FILE",
        "surface_whatsapp_token": "AGENT_SURFACE_WHATSAPP_TOKEN_FILE",
        "surface_whatsapp_app_secret": "AGENT_SURFACE_WHATSAPP_APP_SECRET_FILE",
        "surface_whatsapp_verify_token": "AGENT_SURFACE_WHATSAPP_VERIFY_TOKEN_FILE",
    }
    surface_secrets: dict[str, SecretStr | None] = dict.fromkeys(surface_secret_files)
    if not load_surface_credentials:
        misplaced = [
            variable
            for variable in surface_secret_files.values()
            if values.get(variable, "").strip()
        ]
        if misplaced:
            raise ConfigurationError(
                ", ".join(misplaced) + " may be set only in the surface worker's environment"
            )
    if load_surface_credentials:
        for field, variable in surface_secret_files.items():
            raw_path = values.get(variable, "").strip()
            if raw_path:
                surface_secrets[field] = SecretStr(
                    _read_private_surface_secret_file(raw_path, variable)
                )
    surface_whatsapp_phone_number_id = (
        values.get("AGENT_SURFACE_WHATSAPP_PHONE_NUMBER_ID", "").strip() or None
    )
    surface_whatsapp_graph_api_version = (
        values.get("AGENT_SURFACE_WHATSAPP_GRAPH_API_VERSION", "").strip() or None
    )
    surface_whatsapp_template_name = values.get(
        "AGENT_SURFACE_WHATSAPP_TEMPLATE_NAME", "veetbot_update_available"
    ).strip()
    surface_whatsapp_template_language = values.get(
        "AGENT_SURFACE_WHATSAPP_TEMPLATE_LANGUAGE", "en_US"
    ).strip()
    call_enabled = _parse_flag(values, "AGENT_CALL_ENABLED")
    call_ingress_enabled = _parse_flag(values, "AGENT_CALL_INGRESS_ENABLED")
    call_notifications_enabled = _parse_flag(values, "AGENT_CALL_NOTIFICATIONS_ENABLED")
    call_configuration = None
    call_webhook_secret = None
    raw_call_configuration = values.get("BLAND_CONFIGURATION_FILE", "").strip()
    if values.get("BLAND_API_KEY", "").strip():
        raise ConfigurationError("Bland credentials must use BLAND_API_KEY_FILE")
    if call_enabled:
        call_path = Path(raw_call_configuration)
        try:
            if (
                not call_path.is_absolute()
                or call_path.is_symlink()
                or not 1 <= call_path.stat().st_size <= 16384
            ):
                raise ValueError("invalid file")
            call_configuration = CallConfiguration.model_validate_json(call_path.read_bytes())
        except (OSError, ValueError) as exc:
            raise ConfigurationError("BLAND_CONFIGURATION_FILE is invalid or unavailable") from exc
        if load_call_credentials:
            call_key_path = values.get("BLAND_API_KEY_FILE", "").strip()
            if not call_key_path:
                raise ConfigurationError("calling requires BLAND_API_KEY_FILE")
            call_key = _read_private_surface_secret_file(call_key_path, "BLAND_API_KEY_FILE")
            credential_json = json.dumps(
                {
                    "api_key": call_key,
                    "configuration": call_configuration.provider_configuration(),
                },
                sort_keys=True,
            )
            for server_id in ("bland_read", "bland_call"):
                if server_id in credentials:
                    raise ConfigurationError("duplicate Bland credential source")
                credentials[server_id] = SecretStr(credential_json)
        if load_call_webhook_secret and call_ingress_enabled:
            secret_path = values.get("BLAND_WEBHOOK_SECRET_FILE", "").strip()
            if not secret_path:
                raise ConfigurationError("calling ingress requires BLAND_WEBHOOK_SECRET_FILE")
            call_webhook_secret = SecretStr(
                _read_private_surface_secret_file(secret_path, "BLAND_WEBHOOK_SECRET_FILE")
            )
    elif (
        raw_call_configuration
        or values.get("BLAND_API_KEY_FILE")
        or values.get("BLAND_WEBHOOK_SECRET_FILE")
    ):
        raise ConfigurationError("Bland configuration requires AGENT_CALL_ENABLED=1")
    final_cut_socket = values.get("AGENT_FINAL_CUT_SOCKET", "").strip() or None
    if final_cut_socket and not Path(final_cut_socket).is_absolute():
        raise ConfigurationError("AGENT_FINAL_CUT_SOCKET requires an absolute socket path")
    calendar_enabled = _parse_flag(values, "AGENT_CALENDAR_ENABLED")
    calendar_file = values.get("CALENDAR_READ_CREDENTIAL_FILE", "").strip()
    if calendar_file and not calendar_enabled:
        raise ConfigurationError("CALENDAR_READ_CREDENTIAL_FILE requires AGENT_CALENDAR_ENABLED=1")
    if calendar_file and (not load_email_credentials or not load_provider_credentials):
        raise ConfigurationError("This role must not hold CALENDAR_READ_CREDENTIAL_FILE")
    if calendar_enabled and load_email_credentials and load_provider_credentials:
        if "calendar_read" in credentials:
            raise ConfigurationError("Duplicate Calendar credential source")
        credentials["calendar_read"] = SecretStr(_read_calendar_credential_file(calendar_file))
    elif "calendar_read" in credentials:
        raise ConfigurationError("Calendar credentials require the enabled credential-bearing role")
    svp_enabled = _parse_flag(values, "AGENT_SVP_ENABLED")
    raw_svp_credential_file = values.get("SVP_CREDENTIAL_FILE", "").strip()
    if (
        svp_enabled
        and load_provider_credentials
        and (requires_svp_credential or raw_svp_credential_file)
    ):
        # The platform holds the grant's path; only the bridge reads or rewrites
        # the rotating grant itself (ADR-0153).
        if "svp_read" in credentials:
            raise ConfigurationError("duplicate Scale VP credential source")
        credentials["svp_read"] = SecretStr(_svp_credential_path(raw_svp_credential_file))
    elif raw_svp_credential_file and not svp_enabled:
        raise ConfigurationError("SVP_CREDENTIAL_FILE requires AGENT_SVP_ENABLED=1")
    mcp_servers_enabled, mcp_authorization_key, mcp_oauth_callback_url = _mcp_servers_settings(
        values
    )
    email_enabled = _parse_flag(values, "AGENT_EMAIL_ENABLED")
    email_mode_enabled = _parse_flag(values, "AGENT_EMAIL_MODE_ENABLED")
    email_junk_filter_mode = _parse_enum(
        EmailJunkMode,
        values.get("AGENT_EMAIL_JUNK_FILTER_MODE", "off").strip(),
        "AGENT_EMAIL_JUNK_FILTER_MODE",
    )
    junk_evidence = values.get("AGENT_EMAIL_JUNK_FILTER_EVIDENCE", "").strip()
    email_junk_filter_evidence = (
        Path(junk_evidence).expanduser().resolve() if junk_evidence else None
    )
    email_unsubscribe_enabled = _parse_flag(values, "AGENT_EMAIL_UNSUBSCRIBE_ENABLED")
    if email_unsubscribe_enabled and not (email_enabled and email_mode_enabled):
        raise ConfigurationError(
            "AGENT_EMAIL_UNSUBSCRIBE_ENABLED=1 requires AGENT_EMAIL_ENABLED=1 "
            "and AGENT_EMAIL_MODE_ENABLED=1"
        )
    email_background_checks_enabled = _parse_flag(values, "AGENT_EMAIL_BACKGROUND_CHECKS_ENABLED")
    if email_background_checks_enabled and not (email_enabled and email_mode_enabled):
        raise ConfigurationError(
            "AGENT_EMAIL_BACKGROUND_CHECKS_ENABLED=1 requires AGENT_EMAIL_ENABLED=1 "
            "and AGENT_EMAIL_MODE_ENABLED=1"
        )
    undo_text = values.get("AGENT_EMAIL_SEND_UNDO_SECONDS", "").strip()
    try:
        email_send_undo_seconds = int(undo_text) if undo_text else 10
    except ValueError as exc:
        raise ConfigurationError("AGENT_EMAIL_SEND_UNDO_SECONDS must be an integer") from exc
    if not 0 <= email_send_undo_seconds <= 60:
        raise ConfigurationError("AGENT_EMAIL_SEND_UNDO_SECONDS must be between 0 and 60")
    email_owner_timezone = values.get("AGENT_EMAIL_OWNER_TIMEZONE", "").strip() or None
    if email_owner_timezone is not None:
        try:
            ZoneInfo(email_owner_timezone)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise ConfigurationError("AGENT_EMAIL_OWNER_TIMEZONE must be an IANA timezone") from exc
    attachment_uploads_enabled = _parse_flag(values, "AGENT_ATTACHMENT_UPLOADS_ENABLED")
    raw_email_semantic_evidence = values.get("AGENT_EMAIL_SEMANTIC_EVIDENCE", "").strip()
    email_semantic_evidence = (
        Path(raw_email_semantic_evidence).expanduser().resolve()
        if raw_email_semantic_evidence
        else None
    )
    gmail_accounts_file = values.get("GMAIL_ACCOUNTS_FILE", "").strip()
    configured_gmail_files = {
        credential_name: (variable, values.get(variable, "").strip(), scope)
        for credential_name, (variable, scope) in _GMAIL_CREDENTIAL_FILES.items()
        if values.get(variable, "").strip()
    }
    if (configured_gmail_files or gmail_accounts_file) and not email_enabled:
        raise ConfigurationError("Gmail credential files require AGENT_EMAIL_ENABLED=1")
    if configured_gmail_files and gmail_accounts_file:
        raise ConfigurationError(
            "GMAIL_ACCOUNTS_FILE and legacy Gmail credential files are mutually exclusive"
        )
    if configured_gmail_files and not load_email_credentials:
        raise ConfigurationError(
            "schedule worker Gmail configuration must not include credential files"
        )
    email_account_ids: tuple[str, ...] = ()
    if email_enabled:
        if gmail_accounts_file:
            email_account_ids, account_credentials = _read_gmail_accounts_file(
                gmail_accounts_file,
                load_credentials=load_email_credentials,
            )
            for credential_name, credential in account_credentials.items():
                if credential_name in credentials:
                    raise ConfigurationError(f"duplicate credential source for {credential_name}")
                credentials[credential_name] = SecretStr(credential)
        elif load_email_credentials:
            missing_gmail_files = [
                variable
                for credential_name, (variable, _scope) in _GMAIL_CREDENTIAL_FILES.items()
                if credential_name not in configured_gmail_files
            ]
            if missing_gmail_files:
                raise ConfigurationError(
                    "AGENT_EMAIL_ENABLED=1 requires " + ", ".join(missing_gmail_files)
                )
            for credential_name, (variable, raw_path, scope) in configured_gmail_files.items():
                if credential_name in credentials:
                    raise ConfigurationError(f"duplicate credential source for {credential_name}")
                credentials[credential_name] = SecretStr(
                    _read_gmail_credential_file(raw_path, variable, scope)
                )
    push_provider = _parse_enum(
        PushProviderKind,
        values.get("PUSH_PROVIDER", PushProviderKind.DISABLED.value).strip(),
        "PUSH_PROVIDER",
    )
    raw_apns_key_file = values.get("APNS_KEY_FILE", "").strip()
    apns_key_file = Path(raw_apns_key_file).expanduser() if raw_apns_key_file else None
    apns_key_id = values.get("APNS_KEY_ID", "").strip() or None
    apns_team_id = values.get("APNS_TEAM_ID", "").strip() or None
    apns_topic = values.get("APNS_TOPIC", "").strip() or None
    skills_directory = values.get("AGENT_MANAGED_SKILLS_ROOT", "").strip()
    managed_skills_root = Path(skills_directory) if skills_directory else None
    if managed_skills_root is not None and not managed_skills_root.is_absolute():
        raise ConfigurationError("AGENT_MANAGED_SKILLS_ROOT requires an absolute directory path")
    artifact_root = Path(values.get("AGENT_ARTIFACT_ROOT", ".agent/artifacts")).expanduser()
    auth_tenant_id = values.get("AUTH_TENANT_ID", "").strip()
    auth_principal_id = values.get("AUTH_PRINCIPAL_ID", "").strip()
    auth_roles = frozenset(
        value.strip() for value in values.get("AUTH_ROLES", "").split(",") if value.strip()
    )
    raw_auth_scopes = values.get("AUTH_SCOPES", "").strip()
    auth_scopes = (
        frozenset(value.strip() for value in raw_auth_scopes.split(",") if value.strip())
        if raw_auth_scopes
        else frozenset()
    )
    sandbox_image = values.get("AGENT_SANDBOX_IMAGE", "agent-core-sandbox:dev").strip()
    if not sandbox_image:
        raise ConfigurationError("AGENT_SANDBOX_IMAGE must not be empty")
    code_tools_enabled = _parse_flag(values, "AGENT_CODE_TOOLS_ENABLED")
    code_source_root = (
        Path(values["AGENT_CODE_SOURCE_ROOT"]) if values.get("AGENT_CODE_SOURCE_ROOT") else None
    )
    if code_tools_enabled and code_source_root is None:
        raise ConfigurationError("AGENT_CODE_TOOLS_ENABLED requires AGENT_CODE_SOURCE_ROOT")
    code_sandbox_image = values.get("AGENT_CODE_SANDBOX_IMAGE", "veetbot-code-sandbox:dev").strip()
    if not code_sandbox_image:
        raise ConfigurationError("AGENT_CODE_SANDBOX_IMAGE must not be empty")
    if _parse_flag(values, "AGENT_CODE_PROPOSALS_ENABLED") and not (
        code_tools_enabled and cockpit_enabled
    ):
        # The Cockpit's maintenance sweep holds the GitHub key that opens the pull request.
        raise ConfigurationError(
            "AGENT_CODE_PROPOSALS_ENABLED requires AGENT_CODE_TOOLS_ENABLED and "
            "AGENT_COCKPIT_ENABLED"
        )
    cockpit_builder_image = values.get(
        "AGENT_COCKPIT_BUILDER_IMAGE", "veetbot-cockpit-builder:dev"
    ).strip()
    if not cockpit_builder_image:
        raise ConfigurationError("AGENT_COCKPIT_BUILDER_IMAGE must not be empty")
    cockpit_github_repository = values.get("AGENT_COCKPIT_GITHUB_REPOSITORY", "").strip() or None
    if cockpit_github_repository is not None and not _GITHUB_REPOSITORY.fullmatch(
        cockpit_github_repository
    ):
        raise ConfigurationError("AGENT_COCKPIT_GITHUB_REPOSITORY must be owner/name")
    cockpit_github_branch = values.get("AGENT_COCKPIT_GITHUB_BRANCH", "cockpit/widgets").strip()
    if not _COCKPIT_BRANCH.fullmatch(cockpit_github_branch):
        raise ConfigurationError("AGENT_COCKPIT_GITHUB_BRANCH must be a branch under cockpit/")
    cockpit_github_app_id = _optional_positive_int(values, "AGENT_COCKPIT_GITHUB_APP_ID")
    cockpit_github_installation_id = _optional_positive_int(
        values, "AGENT_COCKPIT_GITHUB_INSTALLATION_ID"
    )
    raw_cockpit_key_file = values.get("AGENT_COCKPIT_GITHUB_KEY_FILE", "").strip()
    cockpit_github_key_file = Path(raw_cockpit_key_file) if raw_cockpit_key_file else None
    if cockpit_github_key_file is not None and not cockpit_github_key_file.is_absolute():
        raise ConfigurationError("AGENT_COCKPIT_GITHUB_KEY_FILE must be an absolute path")
    sandbox_passthrough = tuple(
        name.strip()
        for name in values.get("AGENT_SANDBOX_PASSTHROUGH", "").split(",")
        if name.strip()
    )
    raw_execution_socket = values.get("AGENT_EXECUTION_SERVICE_SOCKET", "").strip()
    execution_service_socket = Path(raw_execution_socket) if raw_execution_socket else None
    if execution_service_socket is not None and not execution_service_socket.is_absolute():
        raise ConfigurationError("AGENT_EXECUTION_SERVICE_SOCKET must be an absolute path")
    release_id = values.get("VEETBOT_RELEASE_ID", "").strip() or None
    web_search_providers = _parse_web_provider_allocations(
        values,
        singular_name="WEB_SEARCH_PROVIDER",
        plural_name="WEB_SEARCH_PROVIDERS",
    )
    web_fetch_providers = _parse_web_provider_allocations(
        values,
        singular_name="WEB_FETCH_PROVIDER",
        plural_name="WEB_FETCH_PROVIDERS",
    )
    browser_provider = _parse_enum(
        BrowserProviderKind,
        values.get("BROWSER_PROVIDER", "disabled").strip(),
        "BROWSER_PROVIDER",
    )
    # The selector is the only switch: TYPESAFE_API_KEY alone enables nothing.
    judgment_provider = _parse_enum(
        JudgmentProviderKind,
        values.get("JUDGMENT_PROVIDER", "disabled").strip(),
        "JUDGMENT_PROVIDER",
    )
    # ADR-0129: task grants from the approval card, off by default; each scope
    # an exact public-HTTPS origin and one path segment.
    browser_task_grants_enabled = _parse_flag(values, "BROWSER_TASK_GRANTS_ENABLED")
    try:
        browser_task_grant_scopes = parse_task_grant_scopes(
            values.get("BROWSER_TASK_GRANT_SCOPES", "")
        )
    except ValueError as exc:
        raise ConfigurationError(f"BROWSER_TASK_GRANT_SCOPES {exc}") from None
    raw_browser_origins = tuple(
        value.strip()
        for value in values.get("BROWSER_ALLOWED_ORIGINS", "").split(",")
        if value.strip()
    )
    try:
        browser_allowed_origins = tuple(
            normalize_browser_origin(value) for value in raw_browser_origins
        )
    except ValueError as exc:
        raise ConfigurationError("BROWSER_ALLOWED_ORIGINS contains an invalid origin") from exc
    if len(set(browser_allowed_origins)) != len(browser_allowed_origins):
        raise ConfigurationError("BROWSER_ALLOWED_ORIGINS contains duplicate origins")
    browser_profile_service_url = values.get("BROWSER_PROFILE_SERVICE_URL", "").strip() or None
    if browser_profile_service_url is not None:
        parsed_profile_service = urlsplit(browser_profile_service_url)
        if (
            parsed_profile_service.scheme != "https"
            or parsed_profile_service.hostname is None
            or parsed_profile_service.username is not None
            or parsed_profile_service.password is not None
            or parsed_profile_service.path not in {"", "/"}
            or parsed_profile_service.query
            or parsed_profile_service.fragment
        ):
            raise ConfigurationError("BROWSER_PROFILE_SERVICE_URL must be one HTTPS origin")
        browser_profile_service_url = browser_profile_service_url.rstrip("/")
        if "browser_profile_control_plane" not in credentials:
            raise ConfigurationError(
                "a browser profile control-plane credential is required when "
                "BROWSER_PROFILE_SERVICE_URL is configured"
            )
    browser_profile_id = _optional_uuid(values, "BROWSER_PROFILE_ID")
    browser_grant_id = _optional_uuid(values, "BROWSER_GRANT_ID")
    browser_run_purpose = values.get("BROWSER_RUN_PURPOSE", "").strip() or None
    if browser_run_purpose is not None and len(browser_run_purpose) > 255:
        raise ConfigurationError("BROWSER_RUN_PURPOSE must not exceed 255 characters")
    _validate_release_id(release_id)
    if auth_mode is AuthMode.DEV:
        auth_tenant_id = "local"
        auth_principal_id = "local-user"
        auth_roles = frozenset({"user"})
        auth_scopes = PLATFORM_SCOPES
    _validate_documents(config_dir, interpolation)

    settings = Settings(
        database_url=database_url,
        deployment_mode=deployment_mode,
        auth_mode=auth_mode,
        auth_token=auth_token,
        sandbox=sandbox,
        config_dir=config_dir,
        credentials=MappingProxyType(credentials),
        interpolation=MappingProxyType(interpolation),
        trajectory_export_enabled=trajectory_export_enabled,
        run_steering_enabled=run_steering_enabled,
        managed_skills_root=managed_skills_root,
        skill_authoring_enabled=skill_authoring_enabled,
        skill_background_review_enabled=skill_background_review_enabled,
        policy_advisory_observe_enabled=policy_advisory_observe_enabled,
        memory_provider_extraction_mode=memory_provider_extraction_mode,
        memory_provider_extraction_evidence=memory_provider_extraction_evidence,
        memory_formation_policy_pin=memory_formation_policy_pin,
        schedule_api_enabled=schedule_api_enabled,
        schedule_drafts_enabled=schedule_drafts_enabled,
        schedule_worker_enabled=schedule_worker_enabled,
        notification_api_enabled=notification_api_enabled,
        notification_dispatch_enabled=notification_dispatch_enabled,
        memory_api_enabled=memory_api_enabled,
        memory_reconsolidation_api_enabled=_parse_flag(
            values, "AGENT_MEMORY_RECONSOLIDATION_API_ENABLED"
        ),
        memory_dreaming_review_enabled=_parse_flag(values, "AGENT_MEMORY_DREAMING_REVIEW_ENABLED"),
        recall_questions_enabled=_parse_flag(values, "AGENT_RECALL_QUESTIONS_ENABLED"),
        memory_semantic_index_enabled=_parse_flag(values, "AGENT_MEMORY_SEMANTIC_INDEX_ENABLED"),
        memory_semantic_index_evidence=(
            Path(values["AGENT_MEMORY_SEMANTIC_INDEX_EVIDENCE"]).expanduser()
            if values.get("AGENT_MEMORY_SEMANTIC_INDEX_EVIDENCE", "").strip()
            else None
        ),
        memory_semantic_index_manifest=(
            Path(values["AGENT_MEMORY_SEMANTIC_INDEX_MANIFEST"]).expanduser()
            if values.get("AGENT_MEMORY_SEMANTIC_INDEX_MANIFEST", "").strip()
            else None
        ),
        knowledge_semantic_enabled=_parse_flag(values, "AGENT_KNOWLEDGE_SEMANTIC_ENABLED"),
        knowledge_semantic_channel=_parse_knowledge_semantic_channel(values),
        knowledge_semantic_provider=_parse_knowledge_semantic_provider(values),
        memory_reconsolidation_enabled=_parse_flag(values, "AGENT_MEMORY_RECONSOLIDATION_ENABLED"),
        memory_reconsolidation_evidence=(
            Path(values["AGENT_MEMORY_RECONSOLIDATION_EVIDENCE"]).expanduser()
            if values.get("AGENT_MEMORY_RECONSOLIDATION_EVIDENCE", "").strip()
            else None
        ),
        memory_reconsolidation_residency_provider=values.get(
            "AGENT_MEMORY_RECONSOLIDATION_RESIDENCY_PROVIDER", ""
        ).strip()
        or None,
        people_enabled=people_enabled,
        persona_api_enabled=persona_api_enabled,
        thread_folders_api_enabled=thread_folders_api_enabled,
        delegation_enabled=delegation_enabled,
        records_enabled=records_enabled,
        integration_secrets_enabled=_parse_flag(values, "AGENT_INTEGRATION_SECRETS_ENABLED")
        and require_execution_environment,
        integration_secrets_key=_integration_secrets_key(values, require_execution_environment),
        jobs_enabled=_parse_flag(values, "AGENT_JOBS_ENABLED"),
        code_mode_enabled=_parse_flag(values, "AGENT_CODE_MODE_ENABLED"),
        schedule_scripts_enabled=_parse_flag(values, "AGENT_SCHEDULE_SCRIPTS_ENABLED"),
        jobs_allowed_hosts=_job_hosts(values),
        jobs_github_app_id=_optional_positive_int(values, "AGENT_JOBS_GITHUB_APP_ID"),
        jobs_github_installation_id=_optional_positive_int(
            values, "AGENT_JOBS_GITHUB_INSTALLATION_ID"
        ),
        jobs_github_key_file=Path(values["AGENT_JOBS_GITHUB_KEY_FILE"])
        if values.get("AGENT_JOBS_GITHUB_KEY_FILE")
        else None,
        cockpit_enabled=cockpit_enabled,
        device_channel_enabled=device_channel_enabled,
        device_sms_enabled=device_sms_enabled,
        device_folder_enabled=_parse_flag(values, "AGENT_DEVICE_FOLDER_ENABLED"),
        surface_api_enabled=surface_api_enabled,
        surface_worker_enabled=surface_worker_enabled,
        surface_whatsapp_enabled=surface_whatsapp_enabled,
        surface_telegram_token=surface_secrets["surface_telegram_token"],
        surface_whatsapp_token=surface_secrets["surface_whatsapp_token"],
        surface_whatsapp_app_secret=surface_secrets["surface_whatsapp_app_secret"],
        surface_whatsapp_verify_token=surface_secrets["surface_whatsapp_verify_token"],
        surface_whatsapp_phone_number_id=surface_whatsapp_phone_number_id,
        surface_whatsapp_graph_api_version=surface_whatsapp_graph_api_version,
        surface_whatsapp_template_name=surface_whatsapp_template_name,
        surface_whatsapp_template_language=surface_whatsapp_template_language,
        call_enabled=call_enabled,
        call_ingress_enabled=call_ingress_enabled,
        call_notifications_enabled=call_notifications_enabled,
        call_owner_requests_enabled=_parse_flag(
            values, "AGENT_CALL_OWNER_REQUESTS_ENABLED", default=True
        ),
        call_result_follow_up_enabled=_parse_flag(
            values, "AGENT_CALL_RESULT_FOLLOW_UP_ENABLED", default=True
        ),
        call_configuration=call_configuration,
        call_webhook_secret=call_webhook_secret,
        final_cut_socket=final_cut_socket,
        calendar_enabled=calendar_enabled,
        svp_enabled=svp_enabled,
        mcp_servers_enabled=mcp_servers_enabled,
        mcp_authorization_key=mcp_authorization_key,
        mcp_oauth_callback_url=mcp_oauth_callback_url,
        email_enabled=email_enabled,
        email_mode_enabled=email_mode_enabled,
        email_triage_mode=_parse_enum(
            EmailTriageMode,
            values.get("AGENT_EMAIL_TRIAGE_MODE", "off").strip(),
            "AGENT_EMAIL_TRIAGE_MODE",
        ),
        email_junk_filter_mode=email_junk_filter_mode,
        email_junk_filter_evidence=email_junk_filter_evidence,
        email_unsubscribe_enabled=email_unsubscribe_enabled,
        email_background_checks_enabled=email_background_checks_enabled,
        email_send_undo_seconds=email_send_undo_seconds,
        email_owner_timezone=email_owner_timezone,
        attachment_uploads_enabled=attachment_uploads_enabled,
        email_semantic_evidence=email_semantic_evidence,
        email_account_ids=email_account_ids,
        push_provider=push_provider,
        apns_key_file=apns_key_file,
        apns_key_id=apns_key_id,
        apns_team_id=apns_team_id,
        apns_topic=apns_topic,
        artifact_root=artifact_root,
        auth_tenant_id=auth_tenant_id,
        auth_principal_id=auth_principal_id,
        auth_roles=auth_roles,
        auth_scopes=auth_scopes,
        sandbox_image=sandbox_image,
        cockpit_builder_image=cockpit_builder_image,
        code_tools_enabled=code_tools_enabled,
        code_source_root=code_source_root,
        code_sandbox_image=code_sandbox_image,
        code_proposals_enabled=code_tools_enabled
        and _parse_flag(values, "AGENT_CODE_PROPOSALS_ENABLED"),
        cockpit_github_repository=cockpit_github_repository,
        cockpit_github_branch=cockpit_github_branch,
        cockpit_github_app_id=cockpit_github_app_id,
        cockpit_github_installation_id=cockpit_github_installation_id,
        cockpit_github_key_file=cockpit_github_key_file,
        sandbox_passthrough=sandbox_passthrough,
        execution_service_socket=execution_service_socket,
        release_id=release_id,
        web_search_providers=web_search_providers,
        web_fetch_providers=web_fetch_providers,
        browser_provider=browser_provider,
        judgment_provider=judgment_provider,
        browser_allowed_origins=browser_allowed_origins,
        browser_research_enabled=_parse_flag(values, "BROWSER_RESEARCH_ENABLED", default=True),
        browser_task_grants_enabled=browser_task_grants_enabled,
        browser_feed_workflow_enabled=_parse_flag(values, "BROWSER_FEED_WORKFLOW_ENABLED"),
        browser_task_grant_scopes=browser_task_grant_scopes,
        browser_profile_service_url=browser_profile_service_url,
        browser_profile_id=browser_profile_id,
        browser_grant_id=browser_grant_id,
        browser_run_purpose=browser_run_purpose,
    )
    validate_settings(
        settings,
        require_auth_token=require_auth_token,
        require_execution_environment=require_execution_environment,
        require_email_credentials=load_email_credentials,
        require_surface_credentials=load_surface_credentials,
        require_call_credentials=load_call_credentials,
        require_owner_scopes=require_owner_scopes,
    )
    return settings


def load_call_worker_settings(
    environ: Mapping[str, str] | None = None, *, ingress: bool = False
) -> Settings:
    """Load only the call role's provider key or its separate ingress signing secret."""
    return _load_settings(
        environ,
        require_auth_token=False,
        require_execution_environment=False,
        load_email_credentials=False,
        load_provider_credentials=False,
        load_surface_credentials=False,
        load_call_credentials=not ingress,
        load_call_webhook_secret=ingress,
        require_owner_scopes=False,
        refuse_provider_credentials=True,
    )
