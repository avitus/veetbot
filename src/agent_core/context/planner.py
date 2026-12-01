"""Durable context plans represented by idempotent session events."""

from __future__ import annotations

import asyncio
import hashlib
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from typing import Literal
from uuid import UUID
from weakref import WeakValueDictionary

from agent_core.context.budget import ContextBudgetAllocator
from agent_core.context.estimator import canonical_json_bytes
from agent_core.context.rendering import (
    build_prefix,
    deferred_index_items,
    envelope_items,
    is_unindexed_deferred,
    prefix_bytes,
)
from agent_core.domain.agents import DEFERRED_TOOLS_METADATA_KEY, AgentSpec, Principal
from agent_core.domain.context import ContextPlan
from agent_core.domain.errors import (
    ConflictError,
    ContextOverflow,
    NotFoundError,
    RunCancelledError,
)
from agent_core.domain.events import NewEvent
from agent_core.domain.hazards import contains_injection_pattern
from agent_core.domain.memory import RecallMoment, RecallProfile, RecallQuery, Sensitivity
from agent_core.domain.messages import (
    CacheBreakpoint,
    CacheTtl,
    ResolvedModel,
)
from agent_core.domain.persona import render_persona, rendered_entry_count
from agent_core.domain.policies import SideEffectClass
from agent_core.domain.runs import RunKind
from agent_core.domain.sessions import (
    SESSION_EMAIL_OPERATIONAL_METADATA_KEY,
    SESSION_RUN_KIND_METADATA_KEY,
    SESSION_SCHEDULE_ID_METADATA_KEY,
    SESSION_SCHEDULE_MCP_SERVERS_METADATA_KEY,
    Session,
    project_scope,
)
from agent_core.domain.tools import ToolKind, ToolSource, ToolSpec
from agent_core.memory.profiles import SnapshotProfile, SnapshotProfiles
from agent_core.ports.context import TokenEstimator
from agent_core.ports.determinism import Clock
from agent_core.ports.memory import MemoryRetriever
from agent_core.ports.persistence import UnitOfWorkFactory
from agent_core.ports.skills import SkillCatalog
from agent_core.ports.tools import ToolRegistry

BUILDER_VERSION = "context-builder@17"
PLAN_EVENT_TYPES = frozenset({"context.plan.created", "context.epoch.rotated"})
# In priority order: the adapter keeps the earliest a model's breakpoint budget
# allows. The history window is placed per request by the builder (Section 10.1).
CACHE_BREAKPOINTS = (
    CacheBreakpoint(boundary="after_system"),
    CacheBreakpoint(boundary="after_tools"),
    CacheBreakpoint(boundary="after_history_prefix"),
)
_PREFIX_BOUNDARIES = frozenset({"after_system", "after_tools"})
LATEST_EVENT_BOUNDARY = (1 << 63) - 1
MAX_PLAN_APPEND_ATTEMPTS = 16
_SKILL_LOAD_TOOL_NAME = "skill.load"
_SKILL_REVIEW_RUN_KIND = "skill_review"
_TOOL_CALL_TOOL_NAME = "tool.call"
_READ_SIDE_EFFECTS = frozenset(
    {SideEffectClass.NONE, SideEffectClass.WORKSPACE_READ, SideEffectClass.NETWORK_READ}
)

_BROWSER_NAVIGATE_TOOL_NAME = "browser.navigate"
# A profile holds at most 64 origins (domain/browser.py).
_MAXIMUM_BROWSER_ORIGINS = 64
type SessionToolFilter = Callable[[Session, Sequence[ToolSpec]], list[ToolSpec]]
# ADR-0130: tool names a session must define in full, ranked ahead of every
# configured tool and never deferred.
type SessionRequiredTools = Callable[[Session], frozenset[str]]
# ADR-0130: the origins browser.navigate accepts in a session.
type SessionBrowserOrigins = Callable[[Session, Principal], Awaitable[tuple[str, ...]]]
type DeviceToolAttach = Callable[[UUID, Principal], Awaitable[None]]


def _authority_scope_hashes(principal: Principal) -> tuple[str, ...]:
    """Identify scope grants without copying scope names into plan events."""
    return tuple(
        sorted(hashlib.sha256(scope.encode("utf-8")).hexdigest() for scope in principal.scopes)
    )


def _builder_is_current(version: str) -> bool:
    return version == BUILDER_VERSION


def _with_history_window(plan: ContextPlan) -> ContextPlan:
    """Give a plan persisted before the history window its breakpoint, in place.

    A breakpoint is a provider cache marker, not prompt text: adding one changes
    neither ``prefix_sha256`` nor a byte the model reads, so the plan keeps its
    epoch instead of rotating and re-caching its whole prefix for nothing.
    """
    if any(item.boundary == "after_history_prefix" for item in plan.cache_breakpoints):
        return plan
    return plan.model_copy(
        update={
            "cache_breakpoints": (
                *plan.cache_breakpoints,
                CacheBreakpoint(boundary="after_history_prefix"),
            )
        }
    )


def _tool_schema_sha256(tools: Sequence[ToolSpec]) -> str:
    return hashlib.sha256(
        canonical_json_bytes([tool.model_dump(mode="json") for tool in tools])
    ).hexdigest()


def _discovered_rank(tool: ToolSpec) -> tuple[int, str, str]:
    """Reads before anything that changes the world, then server or device, then name.

    A deferred tool costs at most one extra model step, and a read is usually the
    first step of a request, so reads keep their definitions (ADR-0123).
    """
    return (
        0 if tool.side_effect in _READ_SIDE_EFFECTS else 1,
        tool.server_id or tool.device_id or "",
        tool.name,
    )


def _by_server(tools: Sequence[ToolSpec]) -> list[list[ToolSpec]]:
    """Owner-added tools grouped by server, servers by name, each keeping its order."""
    servers: dict[str, list[ToolSpec]] = {}
    for tool in tools:
        servers.setdefault(tool.server_id or "", []).append(tool)
    return [servers[server_id] for server_id in sorted(servers)]


def _take_in_turn(
    groups: Sequence[Sequence[ToolSpec]], admit: Callable[[ToolSpec], bool]
) -> list[ToolSpec]:
    """Offer each group's next tool in turn (ADR-0321); return what ``admit`` refused.

    A refused tool does not end its group's turns: a shorter one behind it may
    still fit.
    """
    queues = [deque(group) for group in groups]
    refused: list[ToolSpec] = []
    while any(queues):
        for queue in queues:
            if queue:
                tool = queue.popleft()
                if not admit(tool):
                    refused.append(tool)
    return refused


def _cache_ttl(session: Session) -> CacheTtl:
    """A scheduled occurrence is the long agentic loop that caches for an hour (ADR-0132).

    A read refreshes a five-minute entry for free, so the one-hour write pays only
    across a gap of five to sixty minutes between calls. An occurrence is one
    autonomous run whose calls wait on children, slow tools and the async queue.
    A delegated child is a short loop in a session that ends with it, and an
    interactive session takes the default (Section 10.1).
    """
    if session.metadata.get(SESSION_RUN_KIND_METADATA_KEY) == RunKind.DELEGATED.value:
        return "default"
    return "1h" if SESSION_SCHEDULE_ID_METADATA_KEY in session.metadata else "default"


def _cache_breakpoints(session: Session) -> tuple[CacheBreakpoint, ...]:
    """The frozen prefix takes the session's TTL; the history window keeps the default.

    One TTL across the prefix, and the default after it, keeps every longer-lived
    entry ahead of every shorter one. The window moves every step, so a one-hour
    write there would pay the premium on each call.
    """
    ttl = _cache_ttl(session)
    return tuple(
        item.model_copy(update={"ttl": ttl} if item.boundary in _PREFIX_BOUNDARIES else {})
        for item in CACHE_BREAKPOINTS
    )


def _named_owner_tools(session: Session, tools: Sequence[ToolSpec]) -> list[ToolSpec]:
    """ADR-0291: scheduled work is offered only the owner-added servers it names."""
    metadata = session.metadata
    named = metadata.get(SESSION_SCHEDULE_MCP_SERVERS_METADATA_KEY)
    if SESSION_SCHEDULE_ID_METADATA_KEY not in metadata and named is None:
        return list(tools)
    servers = frozenset(named) if isinstance(named, list) else frozenset()
    return [tool for tool in tools if tool.server_id in servers]


def _has_tool_surface(session: Session) -> bool:
    """Operational Email sessions pin no tools or skills and start no server (ADR-0104)."""
    return session.metadata.get(SESSION_EMAIL_OPERATIONAL_METADATA_KEY) is not True


class EventContextPlanner:
    def __init__(
        self,
        uow_factory: UnitOfWorkFactory,
        registry: ToolRegistry,
        estimator: TokenEstimator,
        clock: Clock,
        principal: Principal,
        config: Mapping[str, object],
        *,
        policy_version: str,
        skill_catalogs: SkillCatalog | None = None,
        memory_retriever: MemoryRetriever | None = None,
        session_tool_filter: SessionToolFilter | None = None,
        session_required_tools: SessionRequiredTools | None = None,
        session_browser_origins: SessionBrowserOrigins | None = None,
        attach_device_tools: DeviceToolAttach | None = None,
        snapshot_profiles: SnapshotProfiles | None = None,
        memory_candidate_selection: Literal["recent", "relevance"] = "recent",
        cache_capacity: int = 1_024,
        owner_server_ids: Callable[[UUID], frozenset[str]] | None = None,
    ) -> None:
        if cache_capacity <= 0:
            raise ValueError("context-plan cache capacity must be positive")
        self._uow_factory = uow_factory
        self._registry = registry
        self._estimator = estimator
        self._clock = clock
        self._principal = principal
        self._config = config
        self._policy_version = policy_version
        self._skill_catalogs = skill_catalogs
        self._memory_retriever = memory_retriever
        self._memory_candidate_selection = memory_candidate_selection
        self._session_tool_filter = session_tool_filter
        self._session_required_tools = session_required_tools
        self._session_browser_origins = session_browser_origins
        self._attach_device_tools = attach_device_tools
        # ADR-0255: the session's owner-added servers, whose tools take their own index.
        self._owner_server_ids = owner_server_ids
        self._snapshot_profiles = (
            SnapshotProfiles() if snapshot_profiles is None else snapshot_profiles
        )
        self._allocator = ContextBudgetAllocator(config)
        self._cache_capacity = cache_capacity
        self._cache: OrderedDict[UUID, ContextPlan] = OrderedDict()
        self._locks: WeakValueDictionary[UUID, asyncio.Lock] = WeakValueDictionary()

    def _session_lock(self, session_id: UUID) -> asyncio.Lock:
        lock = self._locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[session_id] = lock
        return lock

    def _remember(self, plan: ContextPlan) -> None:
        self._cache[plan.session_id] = plan.model_copy(deep=True)
        self._cache.move_to_end(plan.session_id)
        if len(self._cache) > self._cache_capacity:
            self._cache.popitem(last=False)

    async def current(self, session_id: UUID) -> ContextPlan | None:
        cached = self._cache.get(session_id)
        if cached is not None and cached.memory_snapshot and cached.snapshot_id is not None:
            async with self._uow_factory() as uow:
                try:
                    await uow.traces.get(cached.snapshot_id, self._principal)
                except NotFoundError:
                    # The durable plan event supplies its sanitized predecessor
                    # and epoch; a cache cannot outlive source erasure.
                    self._cache.pop(session_id, None)
                    cached = None
        if cached is not None:
            self._cache.move_to_end(session_id)
            return cached.model_copy(deep=True)
        async with self._uow_factory() as uow:
            events = [
                event
                for event_type in sorted(PLAN_EVENT_TYPES)
                if (
                    event := await uow.events.latest_before(
                        session_id,
                        LATEST_EVENT_BOUNDARY,
                        event_type,
                        self._principal,
                    )
                )
                is not None
            ]
        plans = [
            ContextPlan.model_validate(event.payload.get("plan"))
            for event in events
            if isinstance(event.payload.get("plan"), dict)
        ]
        if not plans:
            return None
        plan = _with_history_window(max(plans, key=lambda candidate: candidate.epoch))
        if plan.memory_snapshot and plan.snapshot_id is not None:
            async with self._uow_factory() as uow:
                try:
                    await uow.traces.get(plan.snapshot_id, self._principal)
                except NotFoundError:
                    # Keep the recorded hash and epoch so plan() rotates the
                    # prefix instead of reusing an untraceable snapshot.
                    plan = plan.model_copy(update={"memory_snapshot": "", "snapshot_id": None})
        self._remember(plan)
        return plan.model_copy(deep=True)

    def _pinned_contracts_available(self, plan: ContextPlan, principal: Principal) -> bool:
        """An unfinished run may retain only exact contracts still registered for its owner."""
        for spec in plan.pinned_tool_specs:
            try:
                current = self._registry.get(
                    spec.name,
                    spec.version,
                    tenant_id=principal.tenant_id,
                    principal_id=principal.principal_id,
                    source=spec.source,
                    server_id=spec.server_id,
                    device_id=spec.device_id,
                )
            except NotFoundError:
                return False
            if current.spec != spec:
                return False
        return True

    async def plan(
        self,
        session: Session,
        agent: AgentSpec,
        principal: Principal,
        model: ResolvedModel,
        *,
        refresh_authorization: bool = False,
        preserve_tool_pins: bool = False,
        prepare_surface: bool = True,
    ) -> ContextPlan:
        async with self._session_lock(session.id):
            (
                persona_text,
                persona_version,
                persona_affirmed,
                persona_items,
            ) = await self._active_persona(principal)
            current = await self.current(session.id)
            model_id = f"{model.provider}:{model.model}"
            if current is not None:
                authority_changed = refresh_authorization and (
                    current.authority_scope_hashes is None
                    or not set(_authority_scope_hashes(principal)).issubset(
                        current.authority_scope_hashes
                    )
                )
                browser_changed = refresh_authorization and (
                    current.browser_profile_id != session.metadata.get("browser_profile_id")
                )
                # Typed Email work prepares only the MCP servers its task calls,
                # so it does not reopen the session's catalog or devices.
                if prepare_surface and _has_tool_surface(session):
                    if self._attach_device_tools is not None:
                        await self._attach_device_tools(session.id, principal)
                    if self._skill_catalogs is not None:
                        await self._skill_catalogs.open(session.id, agent, principal)
                current_prefix = build_prefix(
                    agent,
                    current.tool_specs,
                    current.skill_catalog,
                    current.memory_snapshot,
                    persona=current.persona_text,
                    deferred_tools=current.deferred_tool_specs,
                    listed_tools=current.listed_tool_names,
                )
                current_prefix_sha256 = hashlib.sha256(
                    prefix_bytes(current_prefix, current.tool_specs, current.deferred_tool_specs)
                ).hexdigest()
                unchanged = (
                    current.model_id == model_id
                    and current.policy_version == self._policy_version
                    and (
                        _builder_is_current(current.builder_version)
                        or (
                            preserve_tool_pins
                            and not refresh_authorization
                            and self._pinned_contracts_available(current, principal)
                        )
                    )
                    and current.persona_text == persona_text
                    and current.persona_version == persona_version
                    and not authority_changed
                    and not browser_changed
                )
                if unchanged and current.prefix_sha256 == current_prefix_sha256:
                    return current
                return await self._create(
                    session,
                    agent,
                    principal,
                    model,
                    epoch=current.epoch + 1,
                    event_type="context.epoch.rotated",
                    reason=(
                        "browser_profile_changed"
                        if browser_changed
                        else "run_authority_changed"
                        if authority_changed
                        else "model_changed"
                        if current.model_id != model_id
                        else "policy_version_changed"
                        if current.policy_version != self._policy_version
                        else "builder_version_changed"
                        if not _builder_is_current(current.builder_version)
                        else "persona_changed"
                        if current.persona_text != persona_text
                        or current.persona_version != persona_version
                        else "agent_prefix_changed"
                    ),
                    persona_text=persona_text,
                    persona_version=persona_version,
                    persona_affirmed=persona_affirmed,
                    persona_items=persona_items,
                )
            return await self._create(
                session,
                agent,
                principal,
                model,
                epoch=1,
                event_type="context.plan.created",
                reason="session_first_model_request",
                persona_text=persona_text,
                persona_version=persona_version,
                persona_affirmed=persona_affirmed,
                persona_items=persona_items,
            )

    async def rotate(self, session_id: UUID, reason: str) -> ContextPlan:
        async with self._session_lock(session_id):
            current = await self.current(session_id)
            if current is None:
                raise ConflictError("cannot rotate a context plan that does not exist")
            rotated = current.model_copy(
                update={"epoch": current.epoch + 1, "created_at": self._clock.now()},
                deep=True,
            )
            return await self._append(rotated, "context.epoch.rotated", reason)

    async def _active_persona(self, principal: Principal) -> tuple[str, int, tuple[UUID, ...], int]:
        """The rendered persona row and its pinned version for this principal.

        Rendering filters entries above the session surface's sensitivity
        ceiling exactly once, here, so the row is byte-stable for the life of
        the epoch. Rotation compares rendered text rather than versions: a
        version bump that changes no visible byte changes no prefix.
        """

        async with self._uow_factory() as uow:
            document = await uow.personas.active(principal)
        if document is None:
            return "", 0, (), 0
        # The load-time injection scan is the guarantee (the write surfaces
        # scan too, but only this pass covers text stored before a pattern
        # existed). A poisoned entry renders as a placeholder, never as
        # instruction text.
        screened = document.model_copy(
            update={
                "entries": tuple(
                    entry.model_copy(update={"text": "[BLOCKED]"})
                    if contains_injection_pattern(entry.text)
                    else entry
                    for entry in document.entries
                ),
                "voice": "[BLOCKED]"
                if document.voice is not None and contains_injection_pattern(document.voice)
                else document.voice,
            }
        )
        rendered = render_persona(screened, ceiling=Sensitivity.RESTRICTED)
        return (
            rendered,
            document.version,
            # A switched-off entry is not a standing instruction (ADR-0226), so
            # its belief takes its place in the snapshot again.
            document.rendered_belief_ids,
            rendered_entry_count(screened, ceiling=Sensitivity.RESTRICTED),
        )

    async def _create(
        self,
        session: Session,
        agent: AgentSpec,
        principal: Principal,
        model: ResolvedModel,
        *,
        epoch: int,
        event_type: str,
        reason: str,
        persona_text: str = "",
        persona_version: int = 0,
        persona_affirmed: tuple[UUID, ...] = (),
        persona_items: int = 0,
    ) -> ContextPlan:
        """Select authorized tools, enforce prefix bounds, and persist a new epoch."""
        classes = self._config.get("classes")
        if not isinstance(classes, dict):
            raise ValueError("context classes configuration must be a mapping")
        tool_config = classes.get("tool_definitions")
        if not isinstance(tool_config, dict):
            raise ValueError("tool-definition context configuration must be a mapping")
        maximum_tools = int(tool_config["max_items"])
        # A session that renders a tool surface pins it here even for typed
        # work, because later runs in the session reuse this plan.
        surface = _has_tool_surface(session)
        # Opening the catalog also performs MCP discovery. It must happen before
        # tool advertisement so the same frozen plan pins both surfaces.
        catalog = (
            None
            if self._skill_catalogs is None or not surface
            else await self._skill_catalogs.open(session.id, agent, principal)
        )
        # Device attach reconciles capability-derived registrations against the
        # devices present now, for the same reason and at the same point.
        if surface and self._attach_device_tools is not None:
            await self._attach_device_tools(session.id, principal)
        tools = (
            self._registry.specs_for_session(
                agent,
                principal,
                profile=self._policy_version,
                environment="runtime",
            )
            if surface
            else []
        )
        if self._session_tool_filter is not None:
            tools = self._session_tool_filter(session, tools)
        # Application orchestration retains registered tools without spending
        # model context on transport pagination and synchronization protocols.
        tools = [tool for tool in tools if tool.model_visible]
        # ADR-0255: owner-added servers' tools never take a definition; they fill
        # their own index below, so adding a server moves no existing tool.
        owner_servers = (
            frozenset()
            if self._owner_server_ids is None or not surface
            else self._owner_server_ids(session.id)
        )
        owner_tools = sorted(
            (
                tool
                for tool in tools
                if tool.source is ToolSource.MCP and tool.server_id in owner_servers
            ),
            key=_discovered_rank,
        )
        if owner_tools:
            tools = [tool for tool in tools if tool not in owner_tools]
            owner_tools = _named_owner_tools(session, owner_tools)
        # ADR-0261: an unindexed deferral never competes for a definition or an
        # index entry; it is pinned behind tool.call or recorded as skipped.
        editing_wrapper = _TOOL_CALL_TOOL_NAME in agent.enabled_tools and any(
            tool.name == _TOOL_CALL_TOOL_NAME for tool in tools
        )
        unindexed = [
            tool
            for tool in tools
            if is_unindexed_deferred(tool) and (tool.server_id != "final_cut" or editing_wrapper)
        ]
        if unindexed:
            tools = [tool for tool in tools if tool not in unindexed]
        if (
            catalog is not None
            and not catalog.entries
            and agent.metadata.get("run_kind") != _SKILL_REVIEW_RUN_KIND
        ):
            tools = [tool for tool in tools if tool.name != _SKILL_LOAD_TOOL_NAME]
        # Explicit agent capabilities take precedence over discovered tools when
        # the item cap binds. Alphabetical truncation lets a growing MCP catalog
        # silently evict enabled capabilities such as web.fetch and workspace.*.
        configured_order = {
            name: index for index, name in enumerate(dict.fromkeys(agent.enabled_tools))
        }
        # ADR-0123: an agent that enables tool.call offers what does not fit as
        # deferred index entries instead of dropping it, and defers the tools its
        # configuration names. Without tool.call, item-cap overflow and discovered
        # tools past the token cap are skipped and recorded, while configured tools
        # past the token cap stay selected and the final plan check rejects them
        # with ContextOverflow (ADR-0253).
        control = (
            next((tool for tool in tools if tool.name == _TOOL_CALL_TOOL_NAME), None)
            if _TOOL_CALL_TOOL_NAME in configured_order
            else None
        )
        requested_deferred = (
            frozenset(agent.metadata.get(DEFERRED_TOOLS_METADATA_KEY) or ())
            if control is not None
            else frozenset()
        )
        configured = sorted(
            (
                tool
                for tool in tools
                if tool.name in configured_order and tool.name != _TOOL_CALL_TOOL_NAME
            ),
            key=lambda tool: configured_order[tool.name],
        )
        # ADR-0130: tools the session requires rank first, by name, and are
        # never deferred, whatever the configuration names.
        required_names = (
            frozenset()
            if self._session_required_tools is None
            else self._session_required_tools(session)
            & {tool.name for tool in tools if tool.name != _TOOL_CALL_TOOL_NAME}
        )
        required = sorted(
            (tool for tool in tools if tool.name in required_names), key=lambda tool: tool.name
        )
        explicitly_deferred = [
            tool
            for tool in configured
            if tool.name in requested_deferred
            and tool.kind is not ToolKind.CONTROL
            and tool.name not in required_names
        ]
        ranked = [
            *required,
            *(
                tool
                for tool in configured
                if tool not in explicitly_deferred and tool.name not in required_names
            ),
            *sorted(
                (
                    tool
                    for tool in tools
                    if tool.name not in configured_order and tool.name not in required_names
                ),
                key=_discovered_rank,
            ),
        ]
        model_id = f"{model.provider}:{model.model}"
        maximum_tool_tokens = int(tool_config["max_tokens"])

        def select(reserved: list[ToolSpec]) -> tuple[list[ToolSpec], list[ToolSpec]]:
            selected_tools = list(reserved)
            overflow: list[ToolSpec] = []
            for tool in ranked:
                if len(selected_tools) >= maximum_tools:
                    overflow.append(tool)
                    continue
                # With tool.call, a configured definition past the token cap waits
                # in the index like one past the item cap, so one more enabled
                # tool cannot fail every chat. Required tools never move.
                token_checked = tool.name not in configured_order or (
                    control is not None and tool.name not in required_names
                )
                if token_checked:
                    proposed = sorted([*selected_tools, tool], key=lambda item: item.name)
                    proposed_prefix = build_prefix(agent, proposed)
                    token_count = self._estimator.estimate(
                        proposed_prefix[2:], model_id
                    ) + self._estimator.estimate_tools(proposed, model_id)
                    if token_count > maximum_tool_tokens:
                        overflow.append(tool)
                        continue
                # Without tool.call, explicit capabilities still fail at plan time
                # if they cannot fit, as do required ones. Discovery fills only the
                # remaining item and token capacity.
                selected_tools.append(tool)
            return selected_tools, overflow

        selected_tools, overflow = select([])
        # tool.call refuses control targets, so control overflow is skipped and
        # never reserves a tool.call slot of its own.
        deferring = control is not None and bool(
            explicitly_deferred
            or any(tool.kind is not ToolKind.CONTROL for tool in overflow)
            or owner_tools
            or unindexed
        )
        if deferring:
            assert control is not None
            # tool.call takes a definition slot only when something is deferred.
            selected_tools, overflow = select([control])
        missing_required = required_names - {tool.name for tool in selected_tools}
        if missing_required:
            # Explicit capabilities still fail at plan time (ADR-0130).
            raise ValueError(
                "required session tools do not fit the tool-definition cap: "
                + ", ".join(sorted(missing_required))
            )
        index_candidates = (
            [
                *explicitly_deferred,
                *(tool for tool in overflow if tool.kind is not ToolKind.CONTROL),
            ]
            if deferring
            else []
        )
        skipped_tools: list[ToolSpec] = (
            [tool for tool in overflow if tool.kind is ToolKind.CONTROL]
            if deferring
            else list(overflow)
        )
        deferred_tools: list[ToolSpec] = []
        index_config = classes.get("deferred_tool_index")
        if index_candidates:
            if not isinstance(index_config, dict):
                raise ValueError("deferred-tool-index context configuration must be a mapping")
            for tool in index_candidates:
                proposed_index = [*deferred_tools, tool]
                if len(proposed_index) > int(index_config["max_items"]) or self._estimator.estimate(
                    envelope_items(deferred_index_items(proposed_index)), model_id
                ) > int(index_config["max_tokens"]):
                    skipped_tools.append(tool)
                    continue
                deferred_tools.append(tool)
        shared_index_tools = list(deferred_tools)
        owner_index_config = classes.get("owner_tool_index")

        def index_tokens_of(entries: Sequence[ToolSpec], listed: Collection[str] = ()) -> int:
            return (
                self._estimator.estimate(
                    envelope_items(deferred_index_items(entries, listed)), model_id
                )
                if entries
                else 0
            )

        owner_index: list[ToolSpec] = []
        owner_named: list[ToolSpec] = []
        if owner_tools and not deferring:
            # Without tool.call there is no index to hold them.
            skipped_tools.extend(owner_tools)
        elif owner_tools:
            names_config = classes.get("owner_tool_names")
            if not isinstance(owner_index_config, dict):
                raise ValueError("owner-tool-index context configuration must be a mapping")
            if not isinstance(names_config, dict):
                raise ValueError("owner-tool-names context configuration must be a mapping")
            shared_tokens = index_tokens_of(shared_index_tools)

            def admit_entry(tool: ToolSpec) -> bool:
                proposed_owner = [*owner_index, tool]
                # An owner entry costs what it adds to the rendered index, the
                # measure the cap check below applies to the finished plan.
                if len(proposed_owner) > int(owner_index_config["max_items"]) or (
                    index_tokens_of([*shared_index_tools, *proposed_owner]) - shared_tokens
                    > int(owner_index_config["max_tokens"])
                ):
                    return False
                owner_index.append(tool)
                return True

            # ADR-0321: servers take entries in turn, so one server's reads
            # cannot fill the index before another server's first tool.
            past_index = _take_in_turn(_by_server(owner_tools), admit_entry)
            entry_tokens = index_tokens_of([*shared_index_tools, *owner_index])

            def admit_name(tool: ToolSpec) -> bool:
                proposed_named = [*owner_named, tool]
                if len(proposed_named) > int(names_config["max_items"]) or (
                    index_tokens_of(
                        [*shared_index_tools, *owner_index, *proposed_named],
                        {named.name for named in proposed_named},
                    )
                    - entry_tokens
                    > int(names_config["max_tokens"])
                ):
                    return False
                owner_named.append(tool)
                return True

            # What misses an entry is named, in the same turns; only what
            # misses both is skipped.
            skipped_tools.extend(_take_in_turn(_by_server(past_index), admit_name))
            rank = {tool.name: position for position, tool in enumerate(owner_tools)}

            def server_order(tool: ToolSpec) -> tuple[str, int]:
                return (tool.server_id or "", rank[tool.name])

            owner_index.sort(key=server_order)
            owner_named.sort(key=server_order)
            deferred_tools.extend([*owner_index, *owner_named])
        listed_names = frozenset(tool.name for tool in owner_named)
        if deferring:
            deferred_tools.extend(unindexed)
        else:
            skipped_tools.extend(unindexed)
        owner_indexed = bool(owner_index or owner_named)
        tools = sorted(selected_tools, key=lambda tool: tool.name)
        catalog_metadata = (
            () if catalog is None else tuple(entry.metadata for entry in catalog.entries)
        )
        base_prefix = build_prefix(agent, tools)
        persona_prefix = build_prefix(agent, tools, persona=persona_text)
        index_prefix = build_prefix(
            agent,
            tools,
            persona=persona_text,
            deferred_tools=deferred_tools,
            listed_tools=listed_names,
        )
        catalog_prefix = build_prefix(
            agent,
            tools,
            catalog_metadata,
            persona=persona_text,
            deferred_tools=deferred_tools,
            listed_tools=listed_names,
        )
        memory_config = classes.get("memory_snapshot")
        if self._memory_retriever is not None and not isinstance(memory_config, dict):
            raise ValueError("memory-snapshot context configuration must be a mapping")
        if self._memory_retriever is None:
            snapshot = None
            memory_token_cap = 0
        else:
            assert isinstance(memory_config, dict)
            snapshot_profile = self._snapshot_profile(session, memory_config)
            memory_token_cap = min(
                snapshot_profile.max_tokens,
                max(
                    1,
                    int(model.limits.context_window_tokens * snapshot_profile.max_window_ratio),
                ),
            )

            def measure_memory_tokens(rendered: str) -> int:
                candidate_prefix = build_prefix(
                    agent,
                    tools,
                    catalog_metadata,
                    rendered,
                    persona=persona_text,
                    deferred_tools=deferred_tools,
                    listed_tools=listed_names,
                )
                return self._estimator.estimate(candidate_prefix[len(catalog_prefix) :], model_id)

            snapshot = await self._memory_retriever.recall(
                RecallQuery(
                    tenant_id=principal.tenant_id,
                    principal_id=principal.principal_id,
                    current_scope=project_scope(session.metadata),
                    profile=RecallProfile.CORE,
                    budget_tokens=memory_token_cap,
                    candidate_selection=self._memory_candidate_selection,
                    max_items=snapshot_profile.max_items,
                    min_score=0.1,
                    sensitivity_ceiling=Sensitivity.RESTRICTED,
                    # Beliefs the persona row already carries never occupy a
                    # snapshot slot (persona-surface.md).
                    exclude_ids=persona_affirmed,
                ),
                session_id=session.id,
                moment=RecallMoment.SNAPSHOT.value,
                measure_rendered_tokens=measure_memory_tokens,
            )
        memory_snapshot = (
            "" if snapshot is None or not (snapshot.items or snapshot.people) else snapshot.rendered
        )
        prefix = build_prefix(
            agent,
            tools,
            catalog_metadata,
            memory_snapshot,
            persona=persona_text,
            deferred_tools=deferred_tools,
            listed_tools=listed_names,
        )
        framing_tokens = self._estimator.estimate(prefix[:1], model_id)
        agent_tokens = self._estimator.estimate(prefix[1:2], model_id)
        # The persona row sits at index 2 of the full prefix when present;
        # base_prefix never carries it, so the tool slice below is unshifted.
        persona_prefix_items = len(persona_prefix) - len(base_prefix)
        persona_tokens = (
            self._estimator.estimate(prefix[2 : 2 + persona_prefix_items], model_id)
            if persona_prefix_items
            else 0
        )
        tool_tokens = self._estimator.estimate(
            base_prefix[2:], model_id
        ) + self._estimator.estimate_tools(tools, model_id)
        index_tokens = self._estimator.estimate(index_prefix[len(persona_prefix) :], model_id)
        # The owner index renders inside the shared one; each part keeps its own cap.
        shared_index_tokens = (
            index_tokens
            if not owner_indexed
            else self._estimator.estimate(
                build_prefix(agent, tools, persona=persona_text, deferred_tools=shared_index_tools)[
                    len(persona_prefix) :
                ],
                model_id,
            )
        )
        owner_entry_tokens = (
            index_tokens_of([*shared_index_tools, *owner_index]) if owner_indexed else 0
        )
        owner_index_tokens = (
            0 if not owner_index else owner_entry_tokens - index_tokens_of(shared_index_tools)
        )
        owner_names_tokens = (
            0
            if not owner_named
            else index_tokens_of(deferred_tools, listed_names) - owner_entry_tokens
        )
        skill_catalog_tokens = self._estimator.estimate(
            catalog_prefix[len(index_prefix) :], model_id
        )
        memory_tokens = self._estimator.estimate(prefix[len(catalog_prefix) :], model_id)
        if framing_tokens > int(classes["platform_policy"]["max_tokens"]):
            raise ContextOverflow("context prefix class platform_policy exceeds its cap")
        if agent_tokens > int(classes["agent_instructions"]["max_tokens"]):
            raise ContextOverflow("context prefix class agent_instructions exceeds its cap")
        if persona_tokens:
            persona_config = classes.get("persona")
            if not isinstance(persona_config, dict):
                raise ValueError("persona context configuration must be a mapping")
            maximum_entries = int(persona_config["max_items"])
            if maximum_entries < 1:
                raise ValueError("persona max_items must be at least 1")
            if persona_items > maximum_entries:
                raise ContextOverflow("context prefix class persona exceeds its cap")
            if persona_tokens > int(persona_config["max_tokens"]):
                raise ContextOverflow("context prefix class persona exceeds its cap")
        if tool_tokens > int(tool_config["max_tokens"]):
            raise ContextOverflow("context prefix class tool_definitions exceeds its cap")
        if shared_index_tokens and (
            not isinstance(index_config, dict)
            or shared_index_tokens > int(index_config["max_tokens"])
        ):
            raise ContextOverflow("context prefix class deferred_tool_index exceeds its cap")
        if owner_index_tokens > 0 and (
            not isinstance(owner_index_config, dict)
            or owner_index_tokens > int(owner_index_config["max_tokens"])
        ):
            raise ContextOverflow("context prefix class owner_tool_index exceeds its cap")
        if owner_names_tokens > 0 and (
            not isinstance(classes.get("owner_tool_names"), dict)
            or owner_names_tokens > int(classes["owner_tool_names"]["max_tokens"])
        ):
            raise ContextOverflow("context prefix class owner_tool_names exceeds its cap")
        skill_config = classes.get("skill_catalog")
        if not isinstance(skill_config, dict):
            raise ValueError("skill-catalog context configuration must be a mapping")
        if skill_catalog_tokens > int(skill_config["max_tokens"]):
            raise ContextOverflow("context prefix class skill_catalog exceeds its cap")
        if isinstance(memory_config, dict) and memory_tokens > memory_token_cap:
            raise ContextOverflow("context prefix class memory_snapshot exceeds its cap")
        encoded_prefix = prefix_bytes(prefix, tools, deferred_tools)
        prefix_tokens = (
            framing_tokens
            + agent_tokens
            + persona_tokens
            + tool_tokens
            + index_tokens
            + skill_catalog_tokens
            + memory_tokens
        )
        prefix_config = self._config.get("prefix")
        if not isinstance(prefix_config, dict):
            raise ValueError("context prefix configuration must be a mapping")
        if prefix_tokens > int(prefix_config["ceiling_tokens"]):
            raise ContextOverflow("context frozen prefix exceeds its aggregate cap")
        budget = self._allocator.allocate(
            model,
            prefix_tokens=prefix_tokens,
            memory_snapshot_tokens=memory_token_cap,
        )
        # ADR-0130: tell the model which origins browser.navigate accepts. The
        # row is outside the prefix, so this never rotates a plan's cache.
        offers_navigation = any(
            tool.name == _BROWSER_NAVIGATE_TOOL_NAME for tool in (*tools, *deferred_tools)
        )
        browser_origins = (
            tuple(dict.fromkeys(await self._session_browser_origins(session, principal)))[
                :_MAXIMUM_BROWSER_ORIGINS
            ]
            if offers_navigation and self._session_browser_origins is not None
            else ()
        )
        plan = ContextPlan(
            session_id=session.id,
            epoch=epoch,
            prefix_sha256=hashlib.sha256(encoded_prefix).hexdigest(),
            prefix_tokens=prefix_tokens,
            model_id=model_id,
            tool_names=tuple(tool.name for tool in tools),
            tool_specs=tuple(tool.model_copy(deep=True) for tool in tools),
            tool_schema_sha256=_tool_schema_sha256(tools),
            authority_scope_hashes=_authority_scope_hashes(principal),
            snapshot_id=None if snapshot is None else snapshot.trace_id,
            snapshot_watermark=0 if snapshot is None else snapshot.watermark,
            memory_snapshot=memory_snapshot,
            persona_text=persona_text,
            persona_version=persona_version,
            skill_pins=() if catalog is None else catalog.pins,
            skill_catalog=catalog_metadata,
            cache_breakpoints=_cache_breakpoints(session),
            policy_version=self._policy_version,
            builder_version=BUILDER_VERSION,
            budget=budget,
            created_at=self._clock.now(),
            deferred_tool_names=tuple(tool.name for tool in deferred_tools),
            deferred_tool_specs=tuple(tool.model_copy(deep=True) for tool in deferred_tools),
            skipped_tool_names=tuple(tool.name for tool in skipped_tools),
            listed_tool_names=tuple(tool.name for tool in owner_named),
            browser_origins=browser_origins,
            browser_profile_id=session.metadata.get("browser_profile_id"),
        )
        return await self._append(plan, event_type, reason)

    def _snapshot_profile(
        self,
        session: Session,
        interactive_config: Mapping[str, object],
    ) -> SnapshotProfile:
        if session.metadata.get(SESSION_RUN_KIND_METADATA_KEY) == RunKind.DELEGATED.value:
            return self._snapshot_profiles.child
        if SESSION_SCHEDULE_ID_METADATA_KEY in session.metadata:
            return self._snapshot_profiles.async_
        return SnapshotProfile.model_validate(
            {
                "max_items": interactive_config["max_items"],
                "max_tokens": interactive_config["max_tokens"],
                "max_window_ratio": interactive_config["max_window_ratio"],
            }
        )

    async def _append(self, plan: ContextPlan, event_type: str, reason: str) -> ContextPlan:
        candidate = plan
        candidate_event_type = event_type
        candidate_reason = reason
        for _attempt in range(MAX_PLAN_APPEND_ATTEMPTS):
            derivation_key = f"context.plan:{candidate.session_id}:{candidate.epoch}"
            async with self._uow_factory() as uow, uow.people.lock(self._principal):
                if candidate.memory_snapshot and candidate.snapshot_id is not None:
                    try:
                        await uow.traces.get(candidate.snapshot_id, self._principal)
                    except NotFoundError as exc:
                        raise RunCancelledError(
                            "memory snapshot was erased before plan persistence"
                        ) from exc
                event = await uow.events.append(
                    NewEvent(
                        session_id=candidate.session_id,
                        run_id=None,
                        event_type=candidate_event_type,
                        actor_type="runtime",
                        payload={
                            "plan": candidate.model_dump(mode="json"),
                            "reason": candidate_reason,
                        },
                        derivation_key=derivation_key,
                    )
                )
            persisted = ContextPlan.model_validate(event.payload.get("plan"))
            if persisted.session_id != candidate.session_id or persisted.epoch != candidate.epoch:
                raise ConflictError("context-plan derivation resolved to a different plan")
            requested_identity = (
                candidate.model_id,
                candidate.policy_version,
                candidate.builder_version,
                candidate.prefix_sha256,
                candidate.tool_schema_sha256,
                candidate.authority_scope_hashes,
            )
            persisted_identity = (
                persisted.model_id,
                persisted.policy_version,
                persisted.builder_version,
                persisted.prefix_sha256,
                persisted.tool_schema_sha256,
                persisted.authority_scope_hashes,
            )
            if persisted_identity == requested_identity:
                self._remember(persisted)
                return persisted.model_copy(deep=True)
            candidate = candidate.model_copy(
                update={"epoch": candidate.epoch + 1, "created_at": self._clock.now()},
                deep=True,
            )
            candidate_event_type = "context.epoch.rotated"
            candidate_reason = "idempotent_plan_identity_conflict"
        raise ConflictError("context-plan identity contention exceeded the retry limit")
