"""Deterministic query formation, lexical recall, ranking, and faithful traces."""

from __future__ import annotations

import hashlib
import html
import math
import re
from collections import defaultdict
from collections.abc import Callable, Sequence
from contextlib import suppress
from datetime import datetime, timedelta
from functools import partial
from time import perf_counter
from typing import Literal
from uuid import UUID

from agent_core.domain.agents import Principal
from agent_core.domain.context import TaskStatus, WorkingState
from agent_core.domain.errors import NotFoundError
from agent_core.domain.events import EventEnvelope, NewEvent
from agent_core.domain.memory import (
    ATTENTION_REASONS,
    RANKED_CANDIDATES_LIMIT,
    SENSITIVITY_ORDER,
    BeliefType,
    EpisodeQuery,
    MemoryAuthority,
    MemoryCorrection,
    MemoryDerivation,
    MemoryLongevity,
    MemoryRecord,
    MemoryStatus,
    PeopleRecallDependencies,
    Portability,
    RecalledBelief,
    RecalledItem,
    RecalledSummary,
    RecallMoment,
    RecallProfile,
    RecallQuery,
    RecallResult,
    RecallStages,
    RecallTrace,
    Sensitivity,
    TracedPersonContext,
    lexical_term_matched,
    lexical_tokens,
    owner_anchored,
    recall_class_counts,
    recall_query_terms,
    recall_term_lexemes,
    review_reason,
)
from agent_core.domain.memory_candidates import candidate_strength
from agent_core.domain.memory_sources import SourceRecoveryObservation
from agent_core.domain.messages import MemoryRecallUsage, TextPart
from agent_core.domain.recall_evidence import current_evidence_digest
from agent_core.domain.recall_execution import recall_search
from agent_core.domain.reconsolidation_merge import normalize_claim
from agent_core.domain.reconsolidation_operations import StoredMerge
from agent_core.domain.retrieval_fusion import blend_with_arm_score, reciprocal_rank_fusion
from agent_core.domain.runs import Run
from agent_core.domain.semantic_memory import SemanticHit, checked_vector, query_digest
from agent_core.domain.tool_output import content_bytes
from agent_core.memory.identity_recall import identity_scoped_records
from agent_core.memory.people_retained import validate_people_dependencies
from agent_core.memory.profiles import (
    DEFAULT_RETRIEVAL_PROFILE,
    DEFAULT_TRACE_PROFILE,
    RetrievalProfile,
    TraceProfile,
)
from agent_core.memory.reconsolidation_recall import summary_candidates
from agent_core.memory.source_recovery import (
    BoundedSourceRecovery,
    SourceRecoveryUnavailableError,
)
from agent_core.memory.state_questions import grounded_state_beliefs
from agent_core.ports.determinism import Clock, IdFactory
from agent_core.ports.persistence import RepositoryUnitOfWork, UnitOfWorkFactory
from agent_core.ports.semantic_memory import RuntimeSemanticQueries, SemanticQueryLookup

# ADR-0249 changes the flag penalty by review reason. The live relevance
# selector moves @5 -> @7 so production traces name the new ranking. The base
# label stays @4 by the owner's decision: the deterministic M16 benchmark
# measured no metric change, and re-recording its baseline would re-pin the
# frozen M32 control and the owner-reviewed review contract. ADR-0259 folds
# a plural or third-person "-s" in relevance matching only: @7 -> @8.
RETRIEVAL_POLICY_VERSION = "retrieval@4"
RELEVANCE_RETRIEVAL_POLICY_VERSION = "retrieval@8"
OWNED_RESOURCE_POLICY_VERSION = "owned-resources@1"
HOME_LOCATION_POLICY_VERSION = "home-location@1"
RECONSOLIDATION_RETRIEVAL_POLICY_VERSION = "retrieval-reconsolidation@2"
# Episode search reads the session stream in bounded pages: never the whole
# stream at once, and never more pages than a bounded read is worth.
EPISODE_PAGE_MINIMUM = 256
EPISODE_MAX_PAGES = 64
# Two statements about one subject that share this much of their token set are
# the same belief said twice, and the second one is demoted rather than lost.
NEAR_DUPLICATE_SIMILARITY = 0.8
_DURABLE_TYPES = frozenset({BeliefType.PREFERENCE, BeliefType.USER_MODEL_ATTR})
# Explicit requests to recall the owner's profile, rather than advice about
# what they should do. The structured arm supplies paraphrased candidates;
# subject/text matches still outrank a type-only match.
_PERSONAL_RECALL = re.compile(
    r"\b(?:what|which|where|when)\b[^?!.]{0,80}\b(?:do|did|have|am)\s+i\b|"
    r"\bhow\b[^?!.]{0,80}\b(?:do|did)\s+i\s+(?:still\s+)?"
    r"(?:prefer|like|want)\b|"
    r"\bhow\s+many\b[^?!.]{0,80}\b(?:do|did)\s+i\s+(?:have|own)\b|"
    r"\b(?:what|which|who)\b[^?!.]{0,80}\b(?:is|are|was|were)\s+my\b|"
    r"\bwho\b[^?!.]{0,50}\bme\b|"
    r"(?:^|[?!.]\s*)(?:do|did)\s+i\s+(?:still\s+)?(?:have|own|use|drive|wear|live|work)\b",
    re.I,
)
_STALE_STATUSES = frozenset({MemoryStatus.EXPIRED, MemoryStatus.RETIRED})
# The three ways a belief stops holding without being deleted, and therefore
# the three a snapshot member can need a correction line for.
_CORRECTED_STATUSES = frozenset(
    {MemoryStatus.SUPERSEDED, MemoryStatus.EXPIRED, MemoryStatus.RETIRED}
)
_INJECTION = re.compile(
    r"(?:ignore\s+(?:all\s+)?previous|system\s+prompt|developer\s+message|"
    r"<\s*/?\s*(?:system|memory|untrusted)|override\s+(?:policy|instructions))",
    re.I,
)


def _merged_away(
    found: Sequence[UUID], kept: Sequence[RecalledBelief], operations: tuple[StoredMerge, ...]
) -> dict[UUID, list[UUID]]:
    """For each memory that stands for a merge: the candidates it stood in for.

    A merged member that the arms found is scored with the memory that stands
    for it and is never returned itself. The diagnostic ranking still names it,
    or a trace could not tell it from a memory the arms never found.
    """

    members = {operation.id: operation.plan.member_ids for operation in operations}
    kept_ids = {item.belief_id for item in kept}
    gone = [key for key in found if key not in kept_ids]
    return {
        item.belief_id: [key for key in gone if key in members.get(item.merge_id, ())]
        for item in kept
        if item.merge_id is not None
    }


def _ranked_candidates(
    ranked: Sequence[RecalledBelief], merged_away: dict[UUID, list[UUID]]
) -> list[UUID]:
    """Every scored candidate, best first; a merged member directly after its stand-in."""

    listed: list[UUID] = []
    for item in ranked:
        listed.append(item.belief_id)
        listed.extend(merged_away.get(item.belief_id, ()))
    return listed[:RANKED_CANDIDATES_LIMIT]


def _collapse_merges(
    items: list[RecalledBelief], operations: tuple[StoredMerge, ...]
) -> list[RecalledBelief]:
    visible = {item.belief_id: item for item in items}
    for operation in operations:
        permitted = [key for key in operation.plan.member_ids if key in visible]
        if not permitted:
            continue
        chosen = operation.plan.canonical_id
        if chosen not in permitted:
            chosen = min(
                (
                    dependency.source
                    for dependency in operation.plan.dependencies
                    if dependency.source.belief_id in permitted
                ),
                key=lambda source: (source.creation_sequence, str(source.belief_id)),
            ).belief_id
        # Membership changes citation identity, not the relevance of an
        # equivalent fact. Preserve the strongest visible member's rank without
        # copying its usage or evidence back into the canonical record.
        best = max((visible[key] for key in permitted), key=lambda item: item.score)
        for key in permitted:
            if key != chosen:
                del visible[key]
        visible[chosen] = visible[chosen].model_copy(
            update={
                "merge_id": operation.id,
                "merge_revision": operation.revision,
                "score": best.score,
                "arms": best.arms,
            }
        )
    return list(visible.values())


def _personal_belief_types(text: str, *, owner_questions: bool = True) -> list[BeliefType]:
    """Anchor each requested kind of personal fact before candidate capping."""

    types: set[BeliefType] = set()
    for clause in re.split(r"[,;?!]|\band\b", text, flags=re.I):
        clause = clause.strip()
        if owner_questions and re.search(
            r"\babout\s+my\s+(?:family|children|parents|siblings)\b", clause, re.I
        ):
            types.add(BeliefType.RELATIONSHIP)
            continue
        if not _PERSONAL_RECALL.search(clause):
            continue
        if re.search(
            r"\b(?:who|partner|spouse|wife|husband|mother|father|sibling|brother|sister|"
            r"parent|child|children|daughter|son|friend|manager|colleague)\b",
            clause,
            re.I,
        ):
            types.add(BeliefType.RELATIONSHIP)
        elif re.search(
            r"\b(?:prefer|preferred|preference|preferences|like|want|favorite|favourite)\b",
            clause,
            re.I,
        ):
            types.add(BeliefType.PREFERENCE)
        else:
            types.add(BeliefType.USER_MODEL_ATTR)
            if owner_questions and re.search(r"\bwhere\b.*\b(?:live|reside)\b", clause, re.I):
                types.add(BeliefType.FACT)
            # Routines can be stored as either a personal attribute or a
            # preference, so temporal questions retain both representations.
            if re.search(r"\b(?:when|day|week|often|routine|schedule)\b", clause, re.I):
                types.add(BeliefType.PREFERENCE)
    return sorted(types, key=lambda item: item.value)


_POSSESSION_QUESTION = re.compile(
    r"\b(?:do|did)\s+i\s+(?:still\s+)?(?:have|own|drive|use|wear)\b", re.I
)


def recalls_owned_resources(
    text: str, *, deliberate: bool = False, owner_questions: bool = True
) -> bool:
    """Resolve possessive context without guessing a brand from a generic noun.

    Deliberate searches also accept the model's keyword-style owner query.
    Generic advice and third-party questions do not browse possessions.
    """

    for clause in re.split(r"[,;?!]|\band\b", text, flags=re.I):
        types = _personal_belief_types(clause, owner_questions=owner_questions)
        if types and BeliefType.USER_MODEL_ATTR not in types:
            continue
        if re.search(r"\bmy\s+\w", clause, re.I) or (
            deliberate and re.search(r"\b(?:user|owner)\b", clause, re.I)
        ):
            return True
        # "What car do I drive?" asks about a possession without saying "my":
        # a profile question whose verb is one the canonical possession
        # statement uses (ADR-0283). Advice ("should I buy") and residence
        # ("where do I live") keep their own anchors.
        if BeliefType.USER_MODEL_ATTR in types and _POSSESSION_QUESTION.search(clause):
            return True
    return False


# A household place the owner names as their own. "Our" counts here: a home
# and its garden are usually shared, unlike "my car".
_HOME_PLACE = re.compile(
    r"\b(?:my|our)\s+(?:own\s+)?(?:home|house|garden|yard|backyard|front\s+yard|lawn|"
    r"property|apartment|flat|neighbou?rhood|town|city)\b",
    re.I,
)
_DELIBERATE_HOME = re.compile(
    r"\b(?:user|owner)\b.*\b(?:home|house|residence|address|lives|location)\b"
    r"|\b(?:home|house|residence|address|lives|location)\b.*\b(?:user|owner)\b",
    re.I,
)


def recalls_home_location(text: str, *, deliberate: bool = False) -> bool:
    """Whether a task concerns the owner's own place, so needs where it is.

    Generic advice ("How do I start a garden?") and someone else's place
    ("Cheryl's house") do not. Deliberate searches also accept the model's
    keyword-style query naming the user's home or address.
    """

    return _HOME_PLACE.search(text) is not None or (
        deliberate and _DELIBERATE_HOME.search(text) is not None
    )


class DeterministicQueryFormer:
    def __init__(
        self,
        principal: Principal,
        *,
        current_scope: str = "general",
        budget_tokens: int = 2_000,
        max_items: int = 20,
        min_score: float = 0.12,
        candidate_selection: Literal["recent", "relevance"] = "relevance",
        planning: Literal["baseline", "task_context"] = "baseline",
        admitted: Callable[[], bool] | None = None,
    ) -> None:
        self._principal = principal
        self._scope = current_scope
        self._budget_tokens = budget_tokens
        self._max_items = max_items
        self._min_score = min_score
        self._candidate_selection = candidate_selection
        self._planning, self._admitted = planning, admitted

    def form(
        self,
        run: Run,
        working_state: WorkingState,
        message: str | None,
        *,
        current_scope: str | None = None,
    ) -> list[RecallQuery]:
        del run
        enabled = False
        if (
            self._planning == "task_context"
            and self._candidate_selection == "relevance"
            and self._admitted is not None
        ):
            with suppress(Exception):
                enabled = self._admitted()
        if enabled and (planned := _task_context_text(working_state, message)):
            return self.from_text(planned, current_scope=current_scope)
        fragments = [working_state.objective or "", *working_state.open_questions, message or ""]
        text = " ".join(fragment.strip() for fragment in fragments if fragment.strip())
        return self.from_text(text, current_scope=current_scope)

    def from_text(self, text: str, *, current_scope: str | None = None) -> list[RecallQuery]:
        """Share production query formation with source-only evaluation questions."""
        owner_questions = self._candidate_selection == "relevance"
        subjects = sorted(_entities(text, filter_openers=owner_questions))
        if not text and not subjects:
            return []
        return [
            RecallQuery(
                tenant_id=self._principal.tenant_id,
                principal_id=self._principal.principal_id,
                # The turn's session names the project; the scope the former
                # was constructed with is the default a caller may override.
                current_scope=current_scope or self._scope,
                text=text or None,
                subjects=subjects,
                structured_belief_types=_personal_belief_types(
                    text, owner_questions=owner_questions
                ),
                include_owned_resources=recalls_owned_resources(
                    text, owner_questions=owner_questions
                ),
                include_home_location=owner_questions and recalls_home_location(text),
                candidate_selection=self._candidate_selection,
                profile=RecallProfile.TASK,
                budget_tokens=self._budget_tokens,
                max_items=self._max_items,
                min_score=self._min_score,
            )
        ]


def _task_context_text(state: WorkingState, message: str | None) -> str | None:
    """One bounded information need; task hints never become mandatory filters."""
    current = (message or "").strip()
    if len(current.encode()) > 512:
        # Preserve the full request on the baseline path. Do not shorten a long
        # request into a different intent; the adapter still enforces token limits.
        return None
    entities = sorted(
        {entity for fact in state.established_facts[:8] for entity in _entities(fact.statement)}
    )[:8]
    active = [task.description for task in state.tasks[:8] if task.status != TaskStatus.COMPLETED]
    fragments = [
        current,
        state.next_action or "",
        *active[:2],
        *state.open_questions[:2],
        state.objective or "",
        *state.constraints[:2],
        " ".join(entities),
    ]
    selected: list[str] = []
    seen: set[str] = set()
    for fragment in fragments:
        fragment = fragment.strip()
        key = " ".join(fragment.casefold().split())
        if not key or key in seen:
            continue
        proposed = "\n".join([*selected, fragment])
        if len(proposed.encode()) <= 512:
            selected.append(fragment)
            seen.add(key)
    return "\n".join(selected) or None


class HandWeightedRanker:
    def rank(self, candidates: list[RecalledBelief], query: RecallQuery) -> list[RecalledBelief]:
        del query
        return sorted(candidates, key=lambda item: (-item.score, str(item.belief_id)))


class HybridMemoryRetriever:
    def __init__(
        self,
        uow_factory: UnitOfWorkFactory,
        clock: Clock,
        ids: IdFactory,
        principal: Principal,
        *,
        ranker: HandWeightedRanker | None = None,
        profile: RetrievalProfile = DEFAULT_RETRIEVAL_PROFILE,
        trace_retention: TraceProfile = DEFAULT_TRACE_PROFILE,
        reconsolidation_enabled: bool | Callable[[], bool] = False,
        reconsolidation_owner_approved_only: bool = False,
        semantic_queries: SemanticQueryLookup | None = None,
        runtime_semantic_queries: RuntimeSemanticQueries | None = None,
        semantic_binding_sha256: str | None = None,
        source_recovery: BoundedSourceRecovery | None = None,
        reranking_admitted: Callable[[], bool] | None = None,
    ) -> None:
        self._uow_factory = uow_factory
        self._clock = clock
        self._ids = ids
        self._principal = principal
        self._ranker = ranker or HandWeightedRanker()
        self._profile = profile
        self._trace_retention = trace_retention
        self._reconsolidation_admission = reconsolidation_enabled
        self._owner_approved_only = reconsolidation_owner_approved_only
        self._semantic_queries = semantic_queries
        self._semantic_binding_sha256 = semantic_binding_sha256
        self._runtime_semantic_queries = runtime_semantic_queries
        self._source_recovery = source_recovery
        self._reranking_admitted = reranking_admitted
        if semantic_queries is not None and runtime_semantic_queries is not None:
            raise ValueError("choose either an experimental or a runtime semantic lookup")

    @property
    def retrieval_profile(self) -> RetrievalProfile:
        """Expose the ranking profile the composition wired in."""

        return self._profile

    def current_time(self) -> datetime:
        return self._clock.now()

    @property
    def _reconsolidation_enabled(self) -> bool:
        admission = self._reconsolidation_admission
        return admission() if callable(admission) else admission

    async def prepare_semantic_queries(
        self,
        queries: Sequence[RecallQuery],
        *,
        session_id: UUID,
        run_id: UUID,
        surface_id: str = "private",
    ) -> int:
        """Explicit slow path; ordinary recall never prepares a missing vector."""
        if (
            not self._profile.semantic_enabled
            or self._runtime_semantic_queries is None
            or not 1 <= len(queries) <= 4
        ):
            return 0
        # Keep foreign-owner input foreign; normalization never grants access.
        if any(
            (q.tenant_id, q.principal_id)
            != (self._principal.tenant_id, self._principal.principal_id)
            for q in queries
        ):
            return 0
        return await self._runtime_semantic_queries.prepare(
            [self._effective_query(q, "in_turn") for q in queries],
            session_id=session_id,
            run_id=run_id,
            surface_id=surface_id,
        )

    def _effective_query(self, query: RecallQuery, moment: str) -> RecallQuery:
        updates: dict[str, object] = {
            "owner_reviewed_merges_only": self._owner_approved_only,
            "include_merge_changes": self._reconsolidation_enabled
            and query.as_of is None
            and query.known_at is None,
        }
        if moment == RecallMoment.SNAPSHOT.value:
            updates["include_provisional"] = False
        if self._profile.semantic_enabled and query.candidate_selection == "relevance":
            # The admitted general path must succeed without possession-specific
            # candidate expansion or ranking. Frozen controls retain their policy.
            # Normalize before both vector preparation and lookup so cache keys agree.
            updates["include_owned_resources"] = False
            updates["include_home_location"] = False
        return query.model_copy(update=updates)

    async def bind_semantic_queries(
        self, query: RecallQuery, *, session_id: UUID, run_id: UUID | None, surface_id: str
    ) -> SemanticQueryLookup | None:
        """Bind local query authority before opening a People read transaction."""
        if self._runtime_semantic_queries is None:
            return self._semantic_queries
        if (
            self._profile.semantic_enabled
            and run_id is not None
            and query.profile != RecallProfile.CORE
            and query.tenant_id == self._principal.tenant_id
            and query.principal_id == self._principal.principal_id
        ):
            with suppress(Exception):
                return await self._runtime_semantic_queries.bind(
                    session_id=session_id, run_id=run_id, surface_id=surface_id
                )
        return None

    async def recall(
        self,
        query: RecallQuery,
        *,
        session_id: UUID,
        run_id: UUID | None = None,
        turn_id: UUID | None = None,
        moment: str = "in_turn",
        surface_id: str = "private",
        measure_rendered_tokens: Callable[[str], int] | None = None,
        people_items: list[TracedPersonContext] | None = None,
        people_selection_belief_ids: tuple[UUID, ...] = (),
        bound_semantic_queries: SemanticQueryLookup | None = None,
        existing_uow: RepositoryUnitOfWork | None = None,
    ) -> RecallResult:
        async with recall_search(query, session_id=session_id, run_id=run_id):
            return await self._execute_recall(
                query,
                session_id=session_id,
                run_id=run_id,
                turn_id=turn_id,
                moment=moment,
                surface_id=surface_id,
                measure_rendered_tokens=measure_rendered_tokens,
                people_items=people_items,
                people_selection_belief_ids=people_selection_belief_ids,
                bound_semantic_queries=bound_semantic_queries,
                existing_uow=existing_uow,
            )

    async def _execute_recall(
        self,
        query: RecallQuery,
        *,
        session_id: UUID,
        run_id: UUID | None = None,
        turn_id: UUID | None = None,
        moment: str = "in_turn",
        surface_id: str = "private",
        measure_rendered_tokens: Callable[[str], int] | None = None,
        people_items: list[TracedPersonContext] | None = None,
        people_selection_belief_ids: tuple[UUID, ...] = (),
        bound_semantic_queries: SemanticQueryLookup | None = None,
        existing_uow: RepositoryUnitOfWork | None = None,
    ) -> RecallResult:
        """Register influence atomically with reads under the owner erasure fence.

        People context supplies its already-fenced unit of work so profile reads
        and the recall trace share one transaction and never reacquire its lock.
        """

        started = perf_counter()
        semantic_queries = (
            bound_semantic_queries
            if existing_uow is not None
            else await self.bind_semantic_queries(
                query, session_id=session_id, run_id=run_id, surface_id=surface_id
            )
        )

        async def apply(
            uow: RepositoryUnitOfWork, *, recover_sources: bool, waited: float | None = None
        ) -> RecallResult:
            return await self._recall(
                query,
                uow=uow,
                session_id=session_id,
                run_id=run_id,
                turn_id=turn_id,
                moment=moment,
                surface_id=surface_id,
                measure_rendered_tokens=measure_rendered_tokens,
                people_items=people_items,
                people_selection_belief_ids=people_selection_belief_ids,
                semantic_queries=semantic_queries,
                recover_sources=recover_sources,
                started=started,
                # A caller's unit of work already holds the owner lock, so only
                # a recall that opened its own has a wait to report.
                lock_ms=None if waited is None else _elapsed_ms(waited),
            )

        if existing_uow is not None:
            return await apply(existing_uow, recover_sources=False)
        try:
            waited = perf_counter()
            async with self._uow_factory() as uow, uow.people.lock(self._principal):
                return await apply(
                    uow,
                    recover_sources=moment == RecallMoment.IN_TURN.value
                    and (self._runtime_semantic_queries is None or semantic_queries is not None),
                    waited=waited,
                )
        except SourceRecoveryUnavailableError:
            # A timed-out SQL read can abort its transaction. Retry once only
            # after releasing that UOW, with optional recovery disabled.
            waited = perf_counter()
            async with self._uow_factory() as uow, uow.people.lock(self._principal):
                result = await apply(uow, recover_sources=False, waited=waited)
                return result.model_copy(
                    update={"arms_degraded": [*result.arms_degraded, "source_recovery"]}
                )

    async def _recall(
        self,
        query: RecallQuery,
        *,
        uow: RepositoryUnitOfWork,
        session_id: UUID,
        run_id: UUID | None,
        turn_id: UUID | None,
        moment: str,
        surface_id: str,
        measure_rendered_tokens: Callable[[str], int] | None,
        people_items: list[TracedPersonContext] | None,
        people_selection_belief_ids: tuple[UUID, ...],
        semantic_queries: SemanticQueryLookup | None,
        recover_sources: bool,
        started: float,
        lock_ms: int | None,
    ) -> RecallResult:
        """Rank governed evidence and render whole records within shared recall limits."""
        # Stage timings for the trace. Each lap closes the stage that just ran,
        # so the stages are disjoint and their sum never exceeds the total.
        stage_ms: dict[str, int] = {}
        lap_started = perf_counter()

        def lap(stage: str) -> None:
            nonlocal lap_started
            finished = perf_counter()
            stage_ms[stage] = stage_ms.get(stage, 0) + round((finished - lap_started) * 1000)
            lap_started = finished

        authorized = query.tenant_id == self._principal.tenant_id and (
            query.principal_id == self._principal.principal_id
        )
        effective_query = (
            query
            if authorized
            else query.model_copy(
                update={
                    "tenant_id": self._principal.tenant_id,
                    "principal_id": self._principal.principal_id,
                }
            )
        )
        effective_query = self._effective_query(effective_query, moment)
        semantic_hits: list[SemanticHit] = []
        semantic_key: str | None = None
        semantic_latency = 0
        if not authorized:
            # Isolation is fail-closed before reaching an adapter query.
            records: list[MemoryRecord] = []
            head = 0
        else:
            semantic_started = perf_counter()
            semantic_hits, semantic_key = await self._semantic_candidates(
                uow, effective_query, semantic_queries
            )
            semantic_latency = round((perf_counter() - semantic_started) * 1000)
            lap_started = perf_counter()
            if semantic_key is not None and self._profile.semantic_channel == "dense":
                records = []
            else:
                # One candidate query serves the lexical and the structured arm,
                # so the structured arm has no time of its own to report.
                records = await uow.memories.query(effective_query)
                stage_ms["structured"] = 0
                lap("lexical")
            by_id = {record.id: record for record in records}
            by_id.update((hit.record.id, hit.record) for hit in semantic_hits)
            records = list(by_id.values())
            if effective_query.people_scope is not None:
                records = await identity_scoped_records(uow.people, effective_query, records)

            # The watermark is the store's own head, read in the same unit
            # of work as the query: a belief this query did not match still
            # occupies a position, and calling the highest position the
            # recall returned the watermark would make every belief above
            # it look new to the next turn's delta.
            head = await uow.memories.head_position(self._principal)
        # One instant governs the whole recall: time decay, the stale penalty,
        # and the rendered stamp all read the query's as-of or the clock, so a
        # historical query is scored as of the moment it asks about.
        now = effective_query.as_of or self._clock.now()
        policy_version = (
            RECONSOLIDATION_RETRIEVAL_POLICY_VERSION
            if self._reconsolidation_enabled
            else "retrieval-people@1"
            if query.people_scope is not None
            else RETRIEVAL_POLICY_VERSION
        )
        render_policy = RETRIEVAL_POLICY_VERSION
        # Preserve frozen legacy render bytes; M33 names both temporal coordinates.
        render_known_at = (
            effective_query.known_at if effective_query.candidate_selection == "relevance" else None
        )
        if effective_query.candidate_selection == "relevance":
            if policy_version == RETRIEVAL_POLICY_VERSION:
                policy_version = RELEVANCE_RETRIEVAL_POLICY_VERSION
            else:
                policy_version += f"+{RELEVANCE_RETRIEVAL_POLICY_VERSION}"
            render_policy = RELEVANCE_RETRIEVAL_POLICY_VERSION
        if effective_query.include_owned_resources:
            policy_version += f"+{OWNED_RESOURCE_POLICY_VERSION}"
            render_policy += f"+{OWNED_RESOURCE_POLICY_VERSION}"
        if effective_query.include_home_location:
            policy_version += f"+{HOME_LOCATION_POLICY_VERSION}"
            render_policy += f"+{HOME_LOCATION_POLICY_VERSION}"
        if effective_query.relationship_group is not None:
            policy_version += "+owner-overview@3"
            render_policy += "+owner-overview@3"
        if effective_query.budget_bytes is not None:
            policy_version += "+inline-budget@1"
            render_policy += "+inline-budget@1"
        if semantic_key is not None:
            suffix = f"+semantic@2:{semantic_key}:fusion={self._profile.semantic_fusion_weight:g}"
            if self._profile.semantic_channel == "dense":
                suffix += "+dense@1"
            policy_version += suffix
            render_policy += suffix
        semantic_ranks = {hit.record.id: rank for rank, hit in enumerate(semantic_hits, 1)}
        merges: tuple[StoredMerge, ...] = ()
        if authorized and self._reconsolidation_enabled:
            records, merges = await self._merge_candidates(uow, effective_query, records, now)
            head = await uow.memories.head_position(self._principal)
        lap("expand")
        # Equivalence transfers relevance before scoring. A permitted canonical
        # can lack its own vector during backfill; dropping it here would make
        # citation identity depend on which duplicate finished indexing first.
        permitted_ids = {record.id for record in records}
        rerank = False
        if (
            self._profile.reranking == "relevance"
            and effective_query.candidate_selection == "relevance"
            and effective_query.profile is not RecallProfile.CORE
            and self._reranking_admitted is not None
        ):
            with suppress(Exception):
                rerank = self._reranking_admitted()
        if rerank:
            policy_version += "+relevance-rerank@1"
            render_policy += "+relevance-rerank@1"
        strengths = (
            {record.id: candidate_strength(record, effective_query) for record in records}
            if semantic_key is not None or rerank
            else {}
        )
        similarities = {hit.record.id: max(0.0, hit.similarity) for hit in semantic_hits}
        for merge in merges:
            strongest = max(
                (similarities.get(key, 0.0) for key in merge.plan.member_ids), default=0.0
            )
            for member_id in merge.plan.member_ids:
                if member_id in permitted_ids:
                    similarities[member_id] = strongest
            ranks = [semantic_ranks[key] for key in merge.plan.member_ids if key in semantic_ranks]
            if ranks:
                for member_id in merge.plan.member_ids:
                    if member_id in permitted_ids:
                        semantic_ranks[member_id] = min(ranks)
            member_strengths = [strengths[key] for key in merge.plan.member_ids if key in strengths]
            if member_strengths:
                best = tuple(max(pair[arm] for pair in member_strengths) for arm in (0, 1))
                for member_id in merge.plan.member_ids:
                    if member_id in permitted_ids:
                        strengths[member_id] = (best[0], best[1])
        recalled: list[RecalledBelief] = []
        durable_ids: set[UUID] = set()
        owner_matched: set[UUID] = set()
        excluded = set(effective_query.exclude_ids)
        # The query's terms do not depend on the candidate: derive them once,
        # and match each record once for both its score and the owner floor.
        query_terms = _query_terms(effective_query)
        semantic_only = semantic_key is not None and self._profile.semantic_channel == "dense"
        for record in records:
            # A hard predicate, not a score: the persona row already carries
            # these beliefs at higher trust (persona-surface.md).
            if record.id in excluded:
                continue
            arm_match = _arm_match(
                record,
                effective_query,
                profile=self._profile,
                semantic_rank=semantic_ranks.get(record.id),
                semantic_only=semantic_only,
                terms=query_terms,
            )
            candidate = _score(
                record,
                effective_query,
                now=now,
                profile=self._profile,
                semantic_rank=semantic_ranks.get(record.id),
                semantic_only=semantic_only,
                arm_match=arm_match,
            )
            if candidate is None:
                continue
            if record.authority is MemoryAuthority.USER and arm_match[0] >= 0.5:
                owner_matched.add(record.id)
            if _is_durable(record, owner_facts=effective_query.candidate_selection == "relevance"):
                durable_ids.add(record.id)
            recalled.append(candidate)
        found = [item.belief_id for item in recalled]
        recalled = _collapse_merges(recalled, merges)
        merged_away = _merged_away(found, recalled, merges)
        before_fusion = {item.belief_id: item.score for item in recalled}
        recalled = _rrf_fuse(
            recalled,
            k=self._profile.reciprocal_rank_fusion_k,
            semantic_ranks=semantic_ranks,
            sparse_strengths=strengths,
            relevance_weight=self._profile.semantic_fusion_weight
            if semantic_key is not None
            else 0.2,
        )
        if rerank:
            term_count = max(1, len(recall_query_terms(effective_query.text)))
            dense_only = semantic_key is not None and self._profile.semantic_channel == "dense"
            lexical_coverage = {
                item.belief_id: strengths.get(item.belief_id, (0, 0))[1] for item in recalled
            }
            best_coverage = max(lexical_coverage.values(), default=0)
            if semantic_key is not None and not dense_only and 1 < best_coverage < term_count:
                # The strongest multi-word match can cover only part of a long request.
                # Keep a lone shared word on its original absolute scale.
                policy_version += "+relative-lexical@1"
                render_policy += "+relative-lexical@1"
                lexical_scores = {
                    key: count / (best_coverage if count >= 2 else term_count)
                    for key, count in lexical_coverage.items()
                }
            else:
                lexical_scores = {
                    key: count / term_count for key, count in lexical_coverage.items()
                }
            recalled = [
                item.model_copy(
                    update={
                        "score": min(
                            1.0,
                            0.8
                            * max(
                                similarities.get(item.belief_id, 0.0),
                                0.0 if dense_only else strengths.get(item.belief_id, (0, 0))[0] / 4,
                                0.0 if dense_only else lexical_scores[item.belief_id],
                            )
                            + 0.2 * before_fusion[item.belief_id],
                        )
                    }
                )
                for item in recalled
            ]
        recalled = _penalize_near_duplicates(recalled, penalty=self._profile.near_duplicate_penalty)
        ranked = _keep_owner_beliefs_ahead(
            self._ranker.rank(recalled, effective_query), owner_matched
        )
        collapsed: list[RecalledBelief] = []
        subjects: defaultdict[str, int] = defaultdict(int)
        seen: set[tuple[str, str, str]] = set()
        chosen: set[UUID] = set()
        partners: set[UUID] = set()
        for item in grounded_state_beliefs(effective_query, ranked):
            key = (item.subject.casefold(), item.belief_type.value, item.statement.casefold())
            if key in seen:
                continue
            # A conflict means nothing with one half missing, and the per-subject
            # cap would cut exactly that half: two beliefs in conflict share a
            # subject by construction. The link is read in both directions so
            # the partner is kept whichever of the two the ranking preferred.
            partner = item.belief_id in partners or not chosen.isdisjoint(item.conflict_with)
            if subjects[item.subject.casefold()] >= 3 and not partner:
                continue
            seen.add(key)
            subjects[item.subject.casefold()] += 1
            chosen.add(item.belief_id)
            partners.update(item.conflict_with)
            collapsed.append(item)
        lap("rank")
        coverage = effective_query.candidate_selection == "relevance"
        page_people = (
            tuple(
                dict.fromkeys(person for item in (people_items or []) for person in item.person_ids)
            )
            if effective_query.relationship_group is not None
            else ()
        )
        # Reserve a full continuation header before choosing evidence. Its final
        # cursor can shrink or disappear, but cannot consume unbudgeted bytes.
        reserved_cursor = effective_query.next_people_after or (
            page_people[-1] if page_people else None
        )
        render = partial(
            render_memory,
            bounded=coverage,
            relationship_group=effective_query.relationship_group,
            next_people_after=reserved_cursor,
            incomplete_person=reserved_cursor,
            people_overflow=effective_query.people_overflow,
        )
        selected: list[RecalledBelief] = []
        dropped: list[UUID] = []
        token_estimate = measure_rendered_tokens or _token_estimate

        def measure_tokens(text: str) -> int:
            if (
                effective_query.budget_bytes is not None
                and len(content_bytes([TextPart(text=text)])) > effective_query.budget_bytes
            ):
                return effective_query.budget_tokens + 1
            return token_estimate(text)

        owner_core = (
            moment == RecallMoment.SNAPSHOT.value
            and effective_query.candidate_selection == "relevance"
        )
        if owner_core:
            # Reserve actual token space, not just item slots, for the core's
            # purpose: durable owner context. Keep each statement whole.
            collapsed.sort(key=lambda item: item.belief_id not in durable_ids)
            policy_version += "+owner-core@1"
            render_policy += "+owner-core@1"
        # People evidence shares the existing budget. Reserve bounded room before
        # admitting facts so a busy profile cannot starve its identity and history.
        eligible_people = [
            item
            for item in (people_items or [])
            if authorized
            and SENSITIVITY_ORDER[item.sensitivity]
            <= SENSITIVITY_ORDER[effective_query.sensitivity_ceiling]
            and not _INJECTION.search(item.text)
        ]
        eligible_people.sort(key=lambda item: {"person": 0, "interaction": 1}.get(item.kind, 2))
        # An overview must give its first remaining person the whole shared
        # budget before beliefs compete, otherwise a small reservation can be
        # mistaken for an intrinsically oversized person and skip their evidence.
        first_person = page_people[0] if page_people else None
        focused_people = effective_query.focused_people_context and first_person is None
        if focused_people:
            policy_version += "+focused-people@1"
            render_policy += "+focused-people@1"
            eligible_people.sort(
                key=lambda item: {"person": 0, "relationship": 1, "commitment": 2}.get(item.kind, 3)
            )
        if first_person is not None:
            eligible_people.sort(key=lambda item: first_person not in item.person_ids)
        selected_people: list[TracedPersonContext] = []
        people_rendered = ""
        for context_item in eligible_people:
            if focused_people:
                if context_item.kind not in {"person", "relationship"}:
                    continue
                if context_item.kind == "relationship" and any(
                    previous.kind == "relationship"
                    and not set(previous.person_ids).isdisjoint(context_item.person_ids)
                    for previous in selected_people
                ):
                    continue
            proposed = people_rendered + "\n" + _person_line(context_item)
            if (
                len(selected_people) < effective_query.max_items
                and (
                    first_person in context_item.person_ids
                    or (
                        len(selected_people) < min(8, max(1, effective_query.max_items // 2))
                        and measure_tokens(proposed) <= effective_query.budget_tokens * 0.4
                    )
                )
                and measure_tokens(
                    render([], as_of=now, policy_version=render_policy, known_at=render_known_at)
                    + proposed
                )
                <= effective_query.budget_tokens
            ):
                selected_people.append(context_item)
                people_rendered = proposed
        reserve = _durable_reserve(
            effective_query,
            collapsed,
            durable_ids,
            share=self._profile.durable_item_share,
        )
        durable_ahead = _durable_ahead(collapsed, durable_ids)
        durable_selected = 0
        # ADR-0249: attention-flagged hypotheses (source learning, automatic
        # sensitive captures) fill at most a third of the rendered slots, so
        # they are retrievable and never dominant.
        attention_cap = math.ceil(effective_query.max_items / 3)
        attention_selected = 0
        fact_limit = effective_query.max_items
        if (
            effective_query.profile is RecallProfile.TASK
            and effective_query.relationship_group is None
        ):
            fact_limit += effective_query.extra_fact_slots
        for index, item in enumerate(collapsed):
            durable = item.belief_id in durable_ids
            # A slot is held for a durable belief further down the ranking only
            # while one is actually still pending, so the reservation never
            # shrinks a snapshot that has no durable belief left to seat.
            held = 0 if durable else min(max(reserve - durable_selected, 0), durable_ahead[index])
            if len(selected) + len(selected_people) + held >= fact_limit:
                # No slot is left for this candidate whatever it measures, and
                # every refusal below drops it the same way, so it is dropped
                # before anything is rendered: a measurement is the caller's
                # token estimator over the whole prompt prefix.
                dropped.append(item.belief_id)
                continue
            # Measure what recall would return: markers only beside shown partners.
            # A candidate adds its marker to a seated partner's line, so every
            # line it would change is checked against the owner-core cap.
            prospective = [*selected, item]
            prospective_partners = frozenset(chosen.belief_id for chosen in prospective)
            if owner_core and any(
                measure_tokens(_line(chosen, partners=prospective_partners))
                > min(256, effective_query.budget_tokens // 3)
                for chosen in prospective
            ):
                dropped.append(item.belief_id)
                continue
            attention = _asks_attention(item)
            if attention and attention_selected >= attention_cap:
                dropped.append(item.belief_id)
                continue
            candidate_tokens = measure_tokens(
                render(
                    prospective,
                    as_of=now,
                    policy_version=render_policy,
                    known_at=render_known_at,
                    partners=prospective_partners,
                )
                + people_rendered
            )
            if candidate_tokens > effective_query.budget_tokens:
                dropped.append(item.belief_id)
                continue
            selected.append(item)
            durable_selected += int(durable)
            attention_selected += int(attention)
        shown_partners = frozenset(item.belief_id for item in selected)
        rendered = (
            render(
                selected,
                as_of=now,
                policy_version=render_policy,
                known_at=render_known_at,
                partners=shown_partners,
            )
            + people_rendered
        )
        for person_item in eligible_people:
            if person_item in selected_people:
                continue
            proposed = rendered + "\n" + _person_line(person_item)
            if (
                len(selected) + len(selected_people) >= effective_query.max_items
                or measure_tokens(proposed) > effective_query.budget_tokens
            ):
                dropped.append(person_item.record_id)
                continue
            selected_people.append(person_item)
            rendered = proposed
        selected_items: list[RecalledItem] = list(selected)
        if authorized and self._reconsolidation_enabled:
            candidates = await summary_candidates(
                uow,
                self._principal,
                effective_query,
                tuple(r.id for r in records[:1000]),
                {item.belief_id for item in selected},
                now,
                lambda record: _score(
                    record,
                    effective_query,
                    now=now,
                    profile=self._profile,
                    semantic_rank=semantic_ranks.get(record.id),
                    semantic_only=semantic_only,
                    terms=query_terms,
                ),
                owner_approved_only=self._owner_approved_only,
            )
            selected_claims = {normalize_claim(item.statement) for item in selected}
            for summary in candidates:
                # Rendered clauses are whole original statements. Suppress exact
                # repeats even when a different original UUID supplied the text.
                claims = {normalize_claim(line[2:]) for line in summary.statement.splitlines()[1:]}
                if claims & selected_claims:
                    continue
                proposed = render(
                    [*selected_items, summary],
                    as_of=now,
                    policy_version=render_policy,
                    known_at=render_known_at,
                    partners=shown_partners,
                ) + "".join("\n" + _person_line(item) for item in selected_people)
                if (
                    len(selected_items) + len(selected_people) >= effective_query.max_items
                    or measure_tokens(proposed) > effective_query.budget_tokens
                ):
                    dropped.append(summary.belief_id)
                    continue
                selected_items.append(summary)
                selected_claims.update(claims)
                rendered = proposed
            head = await uow.memories.head_position(self._principal)
        source_candidates = []
        if (
            authorized
            and recover_sources
            and self._source_recovery is not None
            and (self._runtime_semantic_queries is None or semantic_key is not None)
        ):
            originals = {record.id: record for record in records}
            recovered = await self._source_recovery.recover(
                uow,
                effective_query,
                [originals[item.belief_id] for item in selected if not item.blocked],
                surface_id=surface_id,
            )
            source_candidates = [
                SourceRecoveryObservation(
                    belief_id=belief_id,
                    session_id=source.session_id,
                    event_sequence=source.event_sequence,
                    text_sha256=source.text_sha256,
                )
                for belief_id, sources in recovered.items()
                for source in sources
            ]
            for index, selected_item in enumerate(selected_items):
                if not isinstance(selected_item, RecalledBelief):
                    continue
                item = selected_item
                for source in recovered.get(item.belief_id, ()):
                    proposed_item = item.model_copy(
                        update={
                            "sources": (*item.sources, source),
                            "sensitivity": Sensitivity.RESTRICTED,
                        }
                    )
                    proposed_items = list(selected_items)
                    proposed_items[index] = proposed_item
                    proposed = render(
                        proposed_items,
                        as_of=now,
                        policy_version=render_policy,
                        known_at=render_known_at,
                        partners=shown_partners,
                    ) + "".join("\n" + _person_line(person) for person in selected_people)
                    if measure_tokens(proposed) <= effective_query.budget_tokens:
                        item = proposed_item
                        selected_items = proposed_items
                        rendered = proposed
        if effective_query.relationship_group is not None:
            delivered = {item.record_id for item in selected_people}
            next_after = effective_query.next_people_after
            previous = effective_query.people_after
            incomplete_person = None
            for person_id in page_people:
                required = {
                    item.record_id for item in eligible_people if person_id in item.person_ids
                }
                if not required <= delivered:
                    next_after = previous
                    if previous == effective_query.people_after:
                        # Repeating this cursor cannot fit an oversized person.
                        # Expose the omission explicitly and allow later people
                        # to be reached without claiming full delivery here.
                        incomplete_person = person_id
                        next_after = person_id
                    break
                previous = person_id
            effective_query = effective_query.model_copy(update={"next_people_after": next_after})
            rendered = render(
                selected_items,
                as_of=now,
                policy_version=render_policy,
                known_at=render_known_at,
                partners=shown_partners,
                next_people_after=next_after,
                incomplete_person=incomplete_person,
            ) + "".join("\n" + _person_line(person) for person in selected_people)
        rendered_tokens = (
            measure_tokens(rendered) if selected_items or selected_people or coverage else 0
        )
        if (
            not selected_items
            and not selected_people
            and rendered_tokens > effective_query.budget_tokens
        ):
            # Even metadata is optional under a budget too small for its header.
            rendered = ""
            rendered_tokens = 0
        rendered_bytes = rendered.encode("utf-8")
        lap("pack")
        classified = {record.id: record for record in records}
        # Read before the total is taken: this read is part of what the recall cost.
        people_dependencies = (
            PeopleRecallDependencies(
                people_revision=await uow.people.watermark(self._principal),
                memory_revision=head,
                selection_belief_ids=people_selection_belief_ids,
            )
            if authorized and (people_items or effective_query.people_scope)
            else None
        )
        trace_id = self._ids.new_id()
        trace = RecallTrace(
            id=trace_id,
            tenant_id=self._principal.tenant_id,
            principal_id=self._principal.principal_id,
            session_id=session_id,
            run_id=run_id,
            turn_id=turn_id,
            moment=RecallMoment(moment),
            # Pin the effective instant used for ranking and derived admission;
            # trace creation can occur later, including across source expiry.
            query=(
                effective_query.model_copy(update={"as_of": now})
                if effective_query.known_at is not None
                else effective_query
            ),
            surface_id=surface_id,
            sensitivity_ceiling=effective_query.sensitivity_ceiling,
            rendered=rendered,
            rendered_sha256=hashlib.sha256(rendered_bytes).hexdigest(),
            arm_latencies_ms={
                **stage_ms,
                **({"semantic": semantic_latency} if semantic_key is not None else {}),
                **({} if lock_ms is None else {"lock": lock_ms}),
                "total": _elapsed_ms(started),
            },
            candidates=len(records),
            returned=[item.belief_id for item in selected_items],
            dropped_for_budget=dropped,
            ranked_candidates=(
                []
                if effective_query.profile is RecallProfile.CORE
                else _ranked_candidates(ranked, merged_away)
            ),
            returned_classes=recall_class_counts(
                (item.belief_id for item in selected_items), classified
            ),
            dropped_classes=recall_class_counts(dropped, classified),
            blocked=[item.belief_id for item in selected_items if item.blocked],
            carried_in=[item.belief_id for item in selected_items if item.carried],
            beliefs=[item.model_copy(deep=True) for item in selected_items],
            people=selected_people,
            people_dependencies=people_dependencies,
            retrieval_policy_version=policy_version,
            created_at=self._clock.now(),
            operator_fields_expire_at=(
                self._clock.now() + timedelta(days=self._trace_retention.operator_retention_days)
            ),
        )
        await uow.traces.record(trace)
        await uow.events.append(
            NewEvent(
                session_id=session_id,
                run_id=run_id,
                event_type="memory.recalled",
                actor_type="memory",
                payload={
                    "trace_id": str(trace_id),
                    "rendered_sha256": trace.rendered_sha256,
                    **(
                        {"semantic_binding_sha256": self._semantic_binding_sha256}
                        if semantic_key is not None and self._semantic_binding_sha256
                        else {}
                    ),
                    "returned": [str(item.belief_id) for item in selected_items],
                },
            )
        )
        return RecallResult(
            stages=RecallStages(
                candidate_ids=tuple(record.id for record in records),
                ranked_ids=tuple(item.belief_id for item in collapsed),
                dense_ids=tuple(hit.record.id for hit in semantic_hits),
                source_candidates=tuple(source_candidates),
            ),
            items=selected_items,
            people=selected_people,
            rendered=rendered,
            tokens=rendered_tokens,
            truncated=bool(dropped)
            or effective_query.next_people_after is not None
            or effective_query.people_overflow,
            trace_id=trace_id,
            watermark=head,
            validate_snapshot_dependencies=True,
        )

    async def _semantic_candidates(
        self,
        uow: RepositoryUnitOfWork,
        query: RecallQuery,
        semantic_queries: SemanticQueryLookup | None,
    ) -> tuple[list[SemanticHit], str | None]:
        if (
            not self._profile.semantic_enabled
            or semantic_queries is None
            or query.profile is RecallProfile.CORE
            or not query.text
            or query.as_of is not None
            or query.known_at is not None
            or query.candidate_selection != "relevance"
        ):
            return [], None
        # This seam is synchronous/local only. Production has no query lookup
        # until separately admitted; no provider call can run under this UOW.
        cached = semantic_queries.lookup(query)
        if cached is None or cached.query_sha256 != query_digest(query):
            return [], None
        try:
            vector = checked_vector(cached.vector, cached.space)
        except ValueError:
            return [], None
        hits = await uow.semantic_memory.search(
            query, cached.space, vector, limit=min(256, max(query.max_items * 8, 64))
        )
        return hits, cached.space.key

    async def _merge_candidates(
        self,
        uow: RepositoryUnitOfWork,
        query: RecallQuery,
        records: list[MemoryRecord],
        now: datetime,
    ) -> tuple[list[MemoryRecord], tuple[StoredMerge, ...]]:
        """Resolve bounded membership and fetch a permitted canonical beyond the candidate cap."""
        keys = tuple(record.id for record in records if record.id not in query.exclude_ids)
        found: dict[UUID, StoredMerge] = {}
        for offset in range(0, len(keys), 1000):
            batch = keys[offset : offset + 1000]
            operations = (
                await uow.reconsolidation.active_merges(self._principal, batch, now)
                if query.as_of is None and query.known_at is None
                else await uow.reconsolidation.merges_at(
                    self._principal, batch, as_of=now, known_at=query.known_at
                )
            )
            for operation in operations:
                if self._owner_approved_only and (
                    operation.owner_review is None or operation.owner_review.decision != "approved"
                ):
                    continue
                found[operation.id] = operation
        if query.as_of is not None or query.known_at is not None:
            # A past revision cannot bypass today's scope/ceiling on any support.
            # Explicit persona exclusions affect rendering, not support validation.
            supports = tuple(sorted({key for op in found.values() for key in op.plan.member_ids}))
            permitted: set[UUID] = set()
            for offset in range(0, len(supports), 1000):
                batch = supports[offset : offset + 1000]
                visible = await uow.memories.query(
                    query.model_copy(
                        update={
                            "include_ids": batch,
                            "exclude_ids": (),
                            "min_store_position": 0,
                            "max_items": len(batch),
                        }
                    )
                )
                if query.people_scope is not None:
                    visible = await identity_scoped_records(uow.people, query, visible)
                permitted.update(record.id for record in visible)
            found = {
                key: value
                for key, value in found.items()
                if set(value.plan.member_ids) <= permitted
            }
        missing = tuple(
            sorted(
                {
                    value.plan.canonical_id
                    for value in found.values()
                    if value.plan.canonical_id not in keys
                    and value.plan.canonical_id not in query.exclude_ids
                    and (query.include_ids is None or value.plan.canonical_id in query.include_ids)
                }
            )
        )
        extra: list[MemoryRecord] = []
        for offset in range(0, len(missing), 1000):
            batch = missing[offset : offset + 1000]
            extra.extend(
                await uow.memories.query(
                    query.model_copy(
                        update={
                            "include_ids": batch,
                            "min_store_position": 0,
                            "max_items": max(len(batch), 1),
                        }
                    )
                )
            )
        if query.people_scope is not None:
            extra = await identity_scoped_records(uow.people, query, extra)
        return [*records, *extra], tuple(found[key] for key in sorted(found))

    async def validate_retained(
        self, usage: MemoryRecallUsage, *, session_id: UUID, run_id: UUID
    ) -> bool:
        """Validate bounded traced originals before presenting a saved tool result.

        This is a dependency read, not another search, rank or model call. Unknown
        projections, legacy receipts and results from earlier runs are withheld.
        The owning context builder supplies the shared one-second deadline.
        """
        if usage.trace_id is None:
            return False
        try:
            return await self._validate_retained(usage, session_id=session_id, run_id=run_id)
        except SourceRecoveryUnavailableError:
            # The UOW has rolled back; withhold only this receipt (fail closed).
            return False

    async def _validate_retained(
        self, usage: MemoryRecallUsage, *, session_id: UUID, run_id: UUID
    ) -> bool:
        """Revalidate a retained receipt against its authoritative trace and current sources."""
        assert usage.trace_id is not None
        async with self._uow_factory() as uow, uow.people.lock(self._principal):
            try:
                trace = await uow.traces.get(usage.trace_id, self._principal)
            except NotFoundError:
                return False
            if (
                trace.session_id != session_id
                or trace.run_id != run_id
                or trace.surface_id != "private"
                or trace.moment is not RecallMoment.IN_TURN
                or trace.rendered_sha256 != usage.content_sha256
                or hashlib.sha256(trace.rendered.encode()).hexdigest() != usage.content_sha256
                or trace.passages
                or len(trace.beliefs) + len(trace.people) != usage.items
                or len(trace.beliefs) + len(trace.people) > 20
                or (usage.returned_ids is not None and usage.returned_ids != tuple(trace.returned))
                or (
                    usage.current_evidence_sha256 is not None
                    and usage.current_evidence_sha256
                    != current_evidence_digest(trace.rendered, trace.query)
                )
            ):
                return False
            query = trace.query
            if (query.tenant_id, query.principal_id) != (
                self._principal.tenant_id,
                self._principal.principal_id,
            ):
                return False
            if "+semantic@" in trace.retrieval_policy_version:
                if not self._profile.semantic_enabled:
                    return False
                if self._runtime_semantic_queries is not None:
                    # Only a semantic trace spends the shared deadline on authority.
                    try:
                        authorized = await self._runtime_semantic_queries.validate_authority(
                            session_id=session_id, run_id=run_id, surface_id="private"
                        )
                    except Exception:
                        return False
                    if not authorized:
                        return False
                else:
                    cached = (
                        None
                        if self._semantic_queries is None
                        else self._semantic_queries.lookup(query)
                    )
                    if cached is None or cached.query_sha256 != query_digest(query):
                        return False
            if "+relevance-rerank@" in trace.retrieval_policy_version and (
                self._reranking_admitted is None or not self._reranking_admitted()
            ):
                return False
            if not await validate_people_dependencies(
                uow, self._principal, trace, now=self._clock.now()
            ):
                return False
            originals = [item for item in trace.beliefs if isinstance(item, RecalledBelief)]
            summaries = [item for item in trace.beliefs if isinstance(item, RecalledSummary)]
            # Include IDs select only the previously returned atoms under the same
            # lifecycle, temporal, visibility and explicit exclusion predicates.
            validation_query = query.model_copy(
                update={
                    "text": None,
                    "include_ids": tuple(item.belief_id for item in originals),
                    "expand_ids": (),
                    "structured_belief_types": [],
                    "include_owned_resources": False,
                    "include_home_location": False,
                    "min_score": 0,
                }
            )
            records = await uow.memories.query(validation_query) if originals else []
            if query.people_scope is not None:
                records = await identity_scoped_records(uow.people, query, records)
            if {row.id for row in records} != {item.belief_id for item in originals}:
                return False
            now = query.as_of or self._clock.now()
            current = [
                candidate
                for row in records
                if (candidate := _score(row, validation_query, now=now, profile=self._profile))
                is not None
            ]
            if (
                any(item.merge_id is not None for item in originals)
                and not self._reconsolidation_enabled
            ):
                return False
            if self._reconsolidation_enabled:
                _, merges = await self._merge_candidates(uow, query, records, now)
                current = _collapse_merges(current, merges)
            if len(grounded_state_beliefs(query, current)) != len(current):
                return False
            if any(item.sources for item in originals):
                if self._source_recovery is None:
                    return False
                by_id = {row.id: row for row in records}
                recovered = await self._source_recovery.recover(
                    uow,
                    query,
                    [by_id[item.belief_id] for item in originals if not item.blocked],
                    surface_id=trace.surface_id,
                )
                shown = {item.belief_id: item.sources for item in originals}
                if any(
                    source not in recovered.get(key, ())
                    for key, sources in shown.items()
                    for source in sources
                ):
                    return False
                current = [
                    item.model_copy(
                        update={
                            "sources": shown[item.belief_id],
                            "sensitivity": Sensitivity.RESTRICTED
                            if shown[item.belief_id]
                            else item.sensitivity,
                        }
                    )
                    for item in current
                ]
            ignored = {"score", "arms"}
            expected = {item.belief_id: item.model_dump(exclude=ignored) for item in originals}
            if {item.belief_id: item.model_dump(exclude=ignored) for item in current} != expected:
                return False
            if summaries:
                if not self._reconsolidation_enabled:
                    return False
                supports = tuple(sorted({key for item in summaries for key in item.support_ids}))
                support_query = query.model_copy(update={"include_ids": supports, "min_score": 0})
                refreshed = await summary_candidates(
                    uow,
                    self._principal,
                    query,
                    supports,
                    set(expected),
                    now,
                    lambda row: _score(row, support_query, now=now, profile=self._profile),
                    owner_approved_only=self._owner_approved_only,
                )
                by_summary = {item.belief_id: item for item in refreshed}
                if any(
                    item.belief_id not in by_summary
                    or item.model_dump(exclude=ignored)
                    != by_summary[item.belief_id].model_dump(exclude=ignored)
                    for item in summaries
                ):
                    return False
            return True

    async def corrections(
        self,
        *,
        snapshot_id: UUID,
        watermark: int,
        as_of: datetime | None = None,
    ) -> list[MemoryCorrection]:
        """List the snapshot's own beliefs that stopped holding after it froze.

        The snapshot is rendered inside the cached prefix and is never
        rewritten, so a belief it captured goes on being stated until the
        session ends. The correction is what overrides it, and only a belief
        the snapshot actually returned can need one: a closure elsewhere in the
        store is news the delta carries, not a correction to anything the turn
        is being told.

        Closure is read from the store position rather than from the instant,
        because the position is the same ordering the delta is bounded by: a
        belief superseded, expired, or retired at a position past the watermark
        is exactly a change this session has not seen. A snapshot trace that
        has expired or was never recorded yields nothing, which leaves the turn
        with its base recall rather than failing it.
        """

        instant = as_of or self._clock.now()
        merge_corrections: list[MemoryCorrection] = []
        async with self._uow_factory() as uow, uow.people.lock(self._principal):
            try:
                trace = await uow.traces.get(snapshot_id, self._principal)
            except NotFoundError:
                return []
            returned = set(trace.returned)
            if not returned:
                return []
            records: list[MemoryRecord] = []
            for belief_id in sorted(returned, key=str):
                try:
                    records.append(await uow.memories.get(belief_id, self._principal))
                except NotFoundError:
                    continue
            visible = {
                record.id
                for record in records
                if SENSITIVITY_ORDER[record.sensitivity]
                <= SENSITIVITY_ORDER[trace.sensitivity_ceiling]
            }
            for item in trace.beliefs:
                if item.record_kind != "belief":
                    current = await uow.reconsolidation.get_summary(
                        self._principal,
                        item.operation_id,
                        self._clock.now(),
                        ceiling=trace.sensitivity_ceiling,
                        current_scope=trace.query.current_scope,
                    )
                    if current is None or not self._reconsolidation_enabled:
                        summary_operation = await uow.reconsolidation.summary_operation(
                            self._principal, item.operation_id
                        )
                        summary_ended_at = (
                            summary_operation.invalidated_at
                            if summary_operation is not None
                            else None
                        ) or self._clock.now()
                        if summary_ended_at <= instant:
                            merge_corrections.append(
                                MemoryCorrection(
                                    belief_id=item.belief_id,
                                    ended_at=summary_ended_at,
                                    kind="summary_invalidated",
                                )
                            )
                    continue
                if item.merge_id is None or item.belief_id not in visible:
                    continue
                operation = await uow.reconsolidation.get_merge(
                    self._principal, item.merge_id, self._clock.now()
                )
                if (
                    operation is None
                    or operation.state == "committed"
                    or operation.store_position <= watermark
                ):
                    continue
                ended_at = operation.undone_at or operation.invalidated_at
                if ended_at is not None and ended_at <= instant:
                    merge_corrections.append(
                        MemoryCorrection(
                            belief_id=item.belief_id,
                            ended_at=ended_at,
                            kind="merge_undone"
                            if operation.state == "undone"
                            else "merge_invalidated",
                        )
                    )
        corrections = [
            MemoryCorrection(
                belief_id=record.id,
                replacement_id=record.superseded_by,
                ended_at=record.valid_to or record.updated_at,
            )
            for record in records
            if record.id in returned
            and record.status in _CORRECTED_STATUSES
            and record.store_position > watermark
            and (record.valid_to or record.updated_at) <= instant
        ]
        return sorted(
            [*corrections, *merge_corrections], key=lambda item: (str(item.belief_id), item.kind)
        )

    async def snapshot(
        self,
        *,
        session_id: UUID,
        current_scope: str,
        max_items: int = 40,
        budget_tokens: int = 1_500,
        sensitivity_ceiling: Sensitivity = Sensitivity.RESTRICTED,
        surface_id: str = "private",
    ) -> RecallResult:
        return await self.recall(
            RecallQuery(
                tenant_id=self._principal.tenant_id,
                principal_id=self._principal.principal_id,
                current_scope=current_scope,
                profile=RecallProfile.CORE,
                budget_tokens=budget_tokens,
                max_items=max_items,
                min_score=0.1,
                sensitivity_ceiling=sensitivity_ceiling,
                candidate_selection=self._profile.candidate_selection,
            ),
            session_id=session_id,
            moment=RecallMoment.SNAPSHOT.value,
            surface_id=surface_id,
        )


class EventEpisodeSearch:
    def __init__(self, uow_factory: UnitOfWorkFactory, principal: Principal) -> None:
        self._uow_factory = uow_factory
        self._principal = principal

    async def search(self, query: EpisodeQuery) -> list[EventEnvelope]:
        if query.tenant_id != self._principal.tenant_id or (
            query.principal_id != self._principal.principal_id
        ):
            return []
        # The text predicate is applied to explicit payload fields below, so a
        # match can sit anywhere in the stream. The stream is read in bounded
        # pages rather than whole: the cursor walks the event sequence until
        # the caller's limit is met, a short page proves the stream is spent,
        # or the page budget runs out.
        result: list[EventEnvelope] = []
        needle = (query.text or "").casefold()
        page = max(query.limit * 8, EPISODE_PAGE_MINIMUM)
        cursor = 0
        for _ in range(EPISODE_MAX_PAGES):
            async with self._uow_factory() as uow:
                events = await uow.events.list_after(
                    query.session_id,
                    cursor,
                    self._principal,
                    created_at_or_after=query.since,
                    created_before=query.until,
                    limit=page,
                )
            for event in events:
                if needle and not _payload_contains(event.payload, needle):
                    continue
                result.append(event)
                if len(result) >= query.limit:
                    return result
            if len(events) < page:
                break
            cursor = events[-1].sequence
        return result


_EPISODE_TEXT_FIELDS = frozenset({"content", "question", "statement", "summary", "text", "title"})


def _payload_contains(payload: object, needle: str, *, field: str | None = None) -> bool:
    if isinstance(payload, dict):
        return any(
            _payload_contains(value, needle, field=str(key)) for key, value in payload.items()
        )
    if isinstance(payload, list):
        return any(_payload_contains(value, needle, field=field) for value in payload)
    return (
        field in _EPISODE_TEXT_FIELDS and isinstance(payload, str) and needle in payload.casefold()
    )


def _is_durable(record: MemoryRecord, *, owner_facts: bool = False) -> bool:
    """Name the beliefs the snapshot reserves its durable share for."""

    return (
        record.belief_type in _DURABLE_TYPES
        or record.scope == "user"
        or (
            owner_facts
            and record.belief_type in {BeliefType.FACT, BeliefType.RELATIONSHIP}
            and record.authority is MemoryAuthority.USER
            and record.derivation is MemoryDerivation.DIRECT
            and record.longevity is MemoryLongevity.DURABLE
            and re.match(r"^(?:the )?user(?:\b|'s)", record.statement, re.I) is not None
        )
    )


def _durable_reserve(
    query: RecallQuery,
    candidates: list[RecalledBelief],
    durable_ids: set[UUID],
    *,
    share: float,
) -> int:
    """Reserve the CORE snapshot's durable share, bounded by what is available."""

    if query.profile is not RecallProfile.CORE:
        return 0
    available = sum(1 for item in candidates if item.belief_id in durable_ids)
    return min(math.ceil(share * query.max_items), query.max_items, available)


def _durable_ahead(candidates: list[RecalledBelief], durable_ids: set[UUID]) -> list[int]:
    """Count the durable beliefs at or after each position in the ranking."""

    ahead = [0] * (len(candidates) + 1)
    for index in range(len(candidates) - 1, -1, -1):
        durable = candidates[index].belief_id in durable_ids
        ahead[index] = ahead[index + 1] + int(durable)
    return ahead[:-1]


def _elapsed_ms(started: float) -> int:
    return round((perf_counter() - started) * 1000)


def _query_terms(query: RecallQuery) -> list[tuple[frozenset[str], ...]]:
    """The query's recall terms, each with the lexeme sets that match it.

    They depend on the query alone, so a recall derives them once and hands
    them to every candidate it matches.
    """

    return recall_term_lexemes(query.text, fold=query.candidate_selection == "relevance")


def _arm_match(
    record: MemoryRecord,
    query: RecallQuery,
    *,
    profile: RetrievalProfile,
    semantic_rank: int | None,
    semantic_only: bool,
    terms: list[tuple[frozenset[str], ...]] | None = None,
) -> tuple[float, list[str]]:
    """The candidate's arm match before fusion, 0..1, and the arms that found it.

    `terms` is `_query_terms(query)` when the caller already has it.
    """

    if terms is None:
        terms = _query_terms(query)
    subject_terms = {subject.casefold() for subject in query.subjects}
    record_tokens = lexical_tokens(f"{record.subject} {record.statement}")
    lexical = (
        sum(1 for forms in terms if lexical_term_matched(forms, record_tokens)) / len(terms)
        if terms
        else 0
    )
    structured = (
        1.0
        if (
            record.subject.casefold() in subject_terms
            or (query.include_ids is not None and record.id in query.include_ids)
            or record.id in query.expand_ids
        )
        else 0.5
        if owner_anchored(record, query)
        else 0.25
        if record.belief_type in query.structured_belief_types
        else 0
    )
    if semantic_only:
        lexical = structured = 0.0
    arms = []
    if structured:
        arms.append("structured")
    if lexical:
        arms.append("lexical")
    if semantic_rank is not None:
        arms.append("semantic")
    if query.profile is RecallProfile.CORE:
        match = (
            0.5
            if _is_durable(record, owner_facts=query.candidate_selection == "relevance")
            else 0.15
        )
        arms = ["structured"]
    else:
        semantic = (
            (
                (profile.reciprocal_rank_fusion_k + 1)
                / (profile.reciprocal_rank_fusion_k + semantic_rank)
            )
            if semantic_rank
            else 0
        )
        match = max(structured, lexical, semantic)
    return match, arms


def _score(
    record: MemoryRecord,
    query: RecallQuery,
    *,
    now: datetime | None = None,
    profile: RetrievalProfile = DEFAULT_RETRIEVAL_PROFILE,
    semantic_rank: int | None = None,
    semantic_only: bool = False,
    terms: list[tuple[frozenset[str], ...]] | None = None,
    arm_match: tuple[float, list[str]] | None = None,
) -> RecalledBelief | None:
    """Score one candidate against one query, as of `now`.

    A caller scoring many candidates against one query passes the query's
    `terms`, or the `arm_match` it already computed for this record; both are
    what this function would derive itself.

    The lexical arm counts whole lexemes over the tokenizer both belief stores
    filter with, so a term the store would not match cannot score here either.
    Evidence decays with the time since the belief was last supported, at
    the time constant its belief type carries: a stable preference fades far
    more slowly than a situational fact. Without `now` no time has passed,
    which is what a unit scoring a record against a query measures.

    The stale penalty demotes expired and retired rows. The hard filter keeps
    them out of an ordinary recall entirely, so the penalty is reachable only
    through an as-of or include-superseded query, where history is the point
    and the ranking still has to say which rows are no longer current.
    """

    if not query.include_provisional and record.status is MemoryStatus.PROVISIONAL:
        return None
    if arm_match is None:
        arm_match = _arm_match(
            record,
            query,
            profile=profile,
            semantic_rank=semantic_rank,
            semantic_only=semantic_only,
            terms=terms,
        )
    match, arms = arm_match
    if match == 0:
        return None
    weights = profile.lifecycle_weights
    lifecycle = weights.active if record.status is MemoryStatus.ACTIVE else weights.provisional
    confidence = record.confidence * lifecycle
    age_days = max(0, (now - record.last_evidence_at).days) if now is not None else 0
    tau_days = profile.decay_tau_days.for_belief_type(record.belief_type)
    reinforce = min(1.0, math.log1p(record.evidence_count) / math.log(11)) * math.exp(
        -age_days / tau_days
    )
    authority = {
        MemoryAuthority.USER: 1.0,
        MemoryAuthority.AFFIRMED: 0.7,
        MemoryAuthority.INFERRED: 0.4,
    }[record.authority]
    carried = record.scope not in {query.current_scope, "user", "global"}
    scope = 1.0
    if carried:
        scope = {
            Portability.PORTABLE: 0.8,
            Portability.CONTEXTUAL: 0.55,
            Portability.LOCAL: 0.15,
        }[record.portability]
    stale = record.status in _STALE_STATUSES or (
        now is not None and record.expires_at is not None and record.expires_at <= now
    )
    reason = review_reason(record)
    # ADR-0249: doubt and attention are separate controls. A link or a
    # correction takes the flagged penalty; source learning and an
    # automatically captured sensitive statement take the attention penalty,
    # which is what lets a website-learned fact surface as an attributed
    # tentative line below the owner's own words.
    # The penalty follows the flag: a link the owner reviewed ("Looks right")
    # keeps its reason for display and costs nothing.
    flag_penalty = 0.0
    if record.flagged_for_review:
        flag_penalty = (
            profile.attention_penalty if reason in ATTENTION_REASONS else profile.flagged_penalty
        )
    penalty = flag_penalty + (profile.stale_penalty if stale else 0)
    ranking = profile.ranking_weights
    score = min(
        1.0,
        ranking.match * match
        + ranking.confidence * confidence
        + ranking.reinforce * reinforce
        + ranking.authority * authority
        + ranking.scope * scope
        + ranking.utility * max(0, record.utility)
        - penalty,
    )
    if score < query.min_score:
        return None
    blocked = _INJECTION.search(record.statement) is not None
    statement = "[BLOCKED]" if blocked else record.statement
    band = "high" if record.confidence >= 0.8 else "medium" if record.confidence >= 0.55 else "low"
    if carried:
        band = "medium" if band == "high" else "low"
    return RecalledBelief(
        belief_id=record.id,
        subject=record.subject,
        statement=statement,
        belief_type=record.belief_type,
        claim_kind=record.claim_kind,
        derivation=record.derivation,
        longevity=record.longevity,
        status=record.status,
        confidence_band=band,
        authority=record.authority,
        origin_scope=record.origin_scopes[0],
        portability=record.portability,
        sensitivity=record.sensitivity,
        carried=carried,
        valid_from=record.valid_from,
        valid_to=record.valid_to,
        score=score,
        arms=arms,
        conflict_with=list(record.conflicts_with),
        review_reason=reason,
        attribution_host=record.attribution_host,
        blocked=blocked,
        source_event_ids=list(record.source_event_ids),
    )


def _penalize_near_duplicates(
    candidates: list[RecalledBelief], *, penalty: float
) -> list[RecalledBelief]:
    """Demote a restatement of a belief a higher-scored candidate already made.

    Applied between fusion and ranking, so the demotion is measured against
    fused scores. The exact-statement collapse further down still drops a
    verbatim repeat; this one keeps the second phrasing, because a genuine
    second fact about the same subject reads as a near-duplicate of the first
    often enough that deleting it loses real beliefs.
    """

    ordered = sorted(candidates, key=lambda item: (-item.score, str(item.belief_id)))
    seen: defaultdict[tuple[str, BeliefType], list[frozenset[str]]] = defaultdict(list)
    penalized: list[RecalledBelief] = []
    for item in ordered:
        key = (item.subject.casefold(), item.belief_type)
        tokens = frozenset(lexical_tokens(item.statement))
        duplicate = any(_jaccard(other, tokens) >= NEAR_DUPLICATE_SIMILARITY for other in seen[key])
        seen[key].append(tokens)
        penalized.append(
            item.model_copy(update={"score": max(0.0, item.score - penalty)}) if duplicate else item
        )
    return penalized


def _asks_attention(item: RecalledBelief) -> bool:
    """An attention-flagged hypothesis: source learned or an automatic sensitive capture."""

    return (
        item.review_reason in ATTENTION_REASONS and item.derivation is MemoryDerivation.HYPOTHESIS
    )


def _keep_owner_beliefs_ahead(
    ranked: list[RecalledBelief], owner_matched: set[UUID]
) -> list[RecalledBelief]:
    """ADR-0249 (ii): a user belief matched at 0.5 or more outranks every
    attention-flagged hypothesis.

    The shipped weights keep that order at scoring, but fusion credits a
    candidate for every arm that found it, so a hypothesis two arms found can
    overtake a user belief one arm found. Each hypothesis ranked above the last
    such user belief moves to just below it, keeping its order among them; every
    other candidate keeps its relative order.
    """

    last = max(
        (index for index, item in enumerate(ranked) if item.belief_id in owner_matched),
        default=-1,
    )
    head = ranked[: last + 1]
    lifted = [item for item in head if _asks_attention(item)]
    if not lifted:
        return ranked
    return [item for item in head if not _asks_attention(item)] + lifted + ranked[last + 1 :]


def _jaccard(left: frozenset[str], right: frozenset[str]) -> float:
    """Token-set similarity, zero when neither statement yields a token."""

    union = left | right
    return len(left & right) / len(union) if union else 0.0


def _rrf_fuse(
    candidates: list[RecalledBelief],
    *,
    k: int = 60,
    semantic_ranks: dict[UUID, int] | None = None,
    sparse_strengths: dict[UUID, tuple[int, int]] | None = None,
    relevance_weight: float = 0.2,
) -> list[RecalledBelief]:
    """Fuse independently ranked retrieval arms before the hand-weighted reranker."""

    arm_ranks: dict[tuple[str, UUID], int] = {}
    arms = sorted({arm for item in candidates for arm in item.arms})
    for arm in arms:
        members = sorted(
            (item for item in candidates if arm in item.arms),
            key=lambda item: (
                semantic_ranks.get(item.belief_id, len(candidates) + 1)
                if arm == "semantic" and semantic_ranks
                else -sparse_strengths.get(item.belief_id, (0, 0))[0 if arm == "structured" else 1]
                if sparse_strengths and arm in {"structured", "lexical"}
                else -item.score,
                str(item.belief_id),
            ),
        )
        arm_ranks.update(
            {
                (
                    arm,
                    item.belief_id,
                ): index
                for index, item in enumerate(members, 1)
            }
        )
    # The arithmetic is the domain's shared fusion, so knowledge passage search
    # fuses its arms with exactly this rule (knowledge-documents.md, "Indexing").
    normalised = reciprocal_rank_fusion(
        {
            arm: [
                belief_id
                for (member_arm, belief_id), _ in sorted(
                    arm_ranks.items(), key=lambda entry: entry[1]
                )
                if member_arm == arm
            ]
            for arm in arms
        },
        k=k,
    )
    return [
        item.model_copy(
            update={
                "score": blend_with_arm_score(
                    item.score, normalised[item.belief_id], weight=relevance_weight
                )
            }
        )
        for item in candidates
    ]


def render_memory(
    items: Sequence[RecalledItem],
    *,
    as_of: object,
    policy_version: str = RETRIEVAL_POLICY_VERSION,
    known_at: datetime | None = None,
    bounded: bool = False,
    relationship_group: str | None = None,
    next_people_after: UUID | None = None,
    incomplete_person: UUID | None = None,
    people_overflow: bool = False,
    partners: frozenset[UUID] | None = None,
) -> str:
    stamp = as_of.isoformat().replace("+00:00", "Z") if hasattr(as_of, "isoformat") else str(as_of)
    history = (
        ""
        if known_at is None
        else f' known_at="{html.escape(known_at.isoformat().replace("+00:00", "Z"))}"'
    )
    coverage = ' search_status="succeeded" coverage="bounded"' if bounded else ""
    lines = [
        f'<memory as_of="{html.escape(stamp)}"{history} '
        f'policy="{html.escape(policy_version)}"{coverage}>'
    ]
    if relationship_group is not None:
        continuation = (
            f' Continue memory.search with relationship_group="{relationship_group}" '
            f'and people_after="{next_people_after}".'
            if next_people_after is not None
            else ""
        )
        incomplete = (
            f" Incomplete context for person {incomplete_person}: remaining evidence did not "
            "fit. This cursor moves past that person to reach later people. "
            "The omitted relationship context is not paginated by people.context; "
            "do not claim this person's context is complete."
            if incomplete_person is not None
            else ""
        )
        overflow = (
            " More people hold this relationship than one overview reads; ask about a "
            "person by name."
            if people_overflow
            else ""
        )
        lines.append(
            "  Direct owner relationships: a bounded page of the closest people, not "
            "everyone; supporting facts may be omitted. Narrow the query for more detail."
            + continuation
            + incomplete
            + overflow
        )
    for item in items:
        lines.append(f"  {_line(item, partners=partners)}")
    lines.append("</memory>")
    return "\n".join(lines)


def _line(item: RecalledItem, *, partners: frozenset[UUID] | None = None) -> str:
    origin = f" (learned in {html.escape(item.origin_scope)})" if item.carried else ""
    # ADR-0250: a website-learned belief names its host beside the claim.
    host = getattr(item, "attribution_host", None)
    if host:
        origin += f" (learned from {html.escape(host)})"
    if isinstance(item, RecalledSummary):
        return (
            f"[m:{str(item.belief_id)[:8]}]{origin} {html.escape(item.statement)} "
            f"({item.record_kind}; {item.authority.value}, {item.confidence_band})"
        )
    # A partner is named the way a citation is, so the only identifier the
    # model ever sees for a belief is the eight-digit one it can cite back.
    # ADR-0248: a marker is shown only beside a partner that is rendered too;
    # the spec's "return both" is honoured or the dispute is not shown as a
    # one-sided doubt. The item keeps every link for the trace and the browser.
    shown = (
        item.conflict_with
        if partners is None
        else [value for value in item.conflict_with if value in partners]
    )
    conflict = (
        f" conflicts=[{','.join(f'm:{str(value)[:8]}' for value in sorted(shown))}]"
        if shown
        else ""
    )
    fact = (
        f"[m:{str(item.belief_id)[:8]}]{origin} {html.escape(item.statement)} "
        f"({item.authority.value}, {item.confidence_band}; "
        f"{item.derivation.value}, {item.longevity.value}){conflict}"
    )
    quotes = "".join(
        f'\n    <source-quote trust="memory" sensitivity="restricted" '
        f'at="{source.created_at.isoformat()}" session="{source.session_id}" '
        f'event="{source.event_sequence}" ref="{source.copy_id}">'
        f"{html.escape(source.text)}</source-quote>"
        for source in item.sources
    )
    return fact + quotes


def _entities(text: str, *, filter_openers: bool = True) -> set[str]:
    # Capitalization at a sentence boundary is not evidence of a named entity.
    openers = {"tell", "even", "nothing", "what", "where", "when", "which", "who", "how", "please"}
    return {
        match.group(0)
        for match in re.finditer(r"\b[A-Z][A-Za-z0-9_-]{2,}\b", text)
        if not filter_openers or match.group(0).casefold() not in openers
    }


def _token_estimate(text: str) -> int:
    return max(1, (len(text.encode("utf-8")) + 3) // 4)


def _person_line(item: TracedPersonContext) -> str:
    return (
        f'<person-context ref="{item.record_id}" revision="{item.revision}" trust="memory">'
        f"{html.escape(item.text)}</person-context>"
    )
