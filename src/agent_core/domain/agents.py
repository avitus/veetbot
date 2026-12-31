"""Agent configuration and authenticated principals."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Protocol
from uuid import UUID, uuid5

from pydantic import BaseModel, Field

from agent_core.domain.runs import RunLimits
from agent_core.domain.sessions import SESSION_BROWSER_PROFILE_METADATA_KEY, Session

# ADR-0123: configured tools this agent offers through the deferred tool index
# rather than as full definitions. Listed in agent metadata so the agent's
# content-addressed version covers it.
DEFERRED_TOOLS_METADATA_KEY = "deferred_tools"
# ADR-0130: the run limits a chat bound to a website profile runs under, in
# agent metadata so the content-addressed version pins them.
BROWSER_TASK_LIMITS_METADATA_KEY = "browser_task_limits"


class AgentSpec(BaseModel):
    """A versioned agent configuration; behavior is composed, not subclassed."""

    id: UUID
    version: str
    name: str
    instructions: str
    model_policy: str
    enabled_tools: list[str]
    enabled_skills: list[str] = Field(default_factory=list)
    policy_profile: str
    limits: RunLimits
    metadata: dict[str, Any] = Field(default_factory=dict)


def run_limits_for_session(agent: AgentSpec, session: Session) -> RunLimits:
    """ADR-0130: a chat bound to a website profile runs under the overlay its
    pinned agent version carries; every other chat under the agent's limits."""

    selected_profile = session.metadata.get(SESSION_BROWSER_PROFILE_METADATA_KEY)
    overlay = agent.metadata.get(BROWSER_TASK_LIMITS_METADATA_KEY)
    if isinstance(selected_profile, str) and selected_profile and overlay is not None:
        return RunLimits.model_validate(overlay)
    return agent.limits.model_copy(deep=True)


def content_addressed_agent_version(agent: AgentSpec) -> str:
    """A version derived from everything the agent does, so it cannot drift."""

    payload = agent.model_dump(mode="json", exclude={"id", "version"})
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:12]
    return f"1.0.0+h{digest}"


def _model_id(base: UUID, model_policy: str) -> UUID:
    return uuid5(base, f"chat-model:{model_policy}")


def chat_model_variant(agent: AgentSpec, model_policy: str) -> AgentSpec:
    """The same agent on another chat model (ADR-0119).

    A variant has its own id, derived from the agent and the policy, so it
    never becomes the latest version of the agent it varies; surfaces that
    follow the deployed agent keep following it.
    """

    if model_policy == agent.model_policy:
        return agent
    variant = agent.model_copy(
        update={
            "id": _model_id(agent.id, model_policy),
            "model_policy": model_policy,
        },
        deep=True,
    )
    return variant.model_copy(update={"version": content_addressed_agent_version(variant)})


class Principal(BaseModel):
    """The identity and authority stamped onto a run at submission."""

    tenant_id: str
    principal_id: str
    roles: set[str] = Field(default_factory=set)
    scopes: set[str] = Field(default_factory=set)


CHAT_SKILL_OWNER = "chat_skill_owner"


def _skill_id(base: UUID, owner: list[str]) -> UUID:
    return uuid5(base, "chat-skills:" + json.dumps(owner))


def is_general_chat_agent(pinned: AgentSpec, deployed: AgentSpec, principal: Principal) -> bool:
    """Recognize older general chats even if the deployed default model has changed."""
    roots = {deployed.id, _model_id(deployed.id, pinned.model_policy)}
    if CHAT_SKILL_OWNER in pinned.metadata:
        owner = [principal.tenant_id, principal.principal_id]
        if pinned.metadata[CHAT_SKILL_OWNER] != owner:
            return False
        roots = {_skill_id(root, owner) for root in roots}
    return pinned.id in roots


def chat_skill_variant(agent: AgentSpec, principal: Principal, names: list[str]) -> AgentSpec:
    """Add the owner's floating references after the deployed agent's configured pins."""
    configured = {ref.partition("@")[0] for ref in agent.enabled_skills}
    additions = []
    for ref in names:
        name = ref.partition("@")[0]
        if name not in configured:
            additions.append(ref)
            configured.add(name)
    if not additions:
        return agent
    owner = [principal.tenant_id, principal.principal_id]
    variant = agent.model_copy(
        update={
            "id": _skill_id(agent.id, owner),
            "enabled_skills": [*agent.enabled_skills, *additions],
            "metadata": {**agent.metadata, CHAT_SKILL_OWNER: owner},
        }
    )
    return variant.model_copy(update={"version": content_addressed_agent_version(variant)})


class OwnedRecord(Protocol):
    """Any record stamped with the tenant and principal that own it."""

    @property
    def tenant_id(self) -> str: ...

    @property
    def principal_id(self) -> str: ...


def owned_by(record: OwnedRecord, principal: Principal) -> bool:
    """Whether a record belongs to the principal acting on it."""

    return record.tenant_id == principal.tenant_id and record.principal_id == principal.principal_id
