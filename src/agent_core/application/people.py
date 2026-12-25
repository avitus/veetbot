"""Principal-first People management and source-backed profile projection."""

from __future__ import annotations

import base64
import builtins
import hashlib
import json
from collections.abc import Awaitable, Callable, Iterator, Sequence
from datetime import datetime, timedelta
from typing import Protocol, cast
from uuid import NAMESPACE_URL, UUID, uuid5

from agent_core.application.authorization import require_scope
from agent_core.application.people_belief_erasure import belief_erasure_id
from agent_core.application.people_duplicates import PeopleDeduplicator
from agent_core.application.people_erasure import PeopleErasureService
from agent_core.application.people_identity import ASSIGNABLE_KINDS, PeopleIdentityService
from agent_core.application.people_imports import PeopleImportService
from agent_core.domain.agents import Principal
from agent_core.domain.correspondence import RetainedEmailMessage
from agent_core.domain.email import EmailThread
from agent_core.domain.errors import ConflictError, NotFoundError, ToolValidationError
from agent_core.domain.events import NewEvent
from agent_core.domain.hashing import canonical_json_sha256
from agent_core.domain.hazards import is_safe_text
from agent_core.domain.memory import (
    LIVE_MEMORY_STATUSES,
    SENSITIVITY_ORDER,
    MemoryRecord,
    Sensitivity,
)
from agent_core.domain.people import (
    OrganizationReference,
    PeopleCommitment,
    PeopleErasure,
    PeopleInteraction,
    PeopleMergeSuggestion,
    PeopleOperation,
    PeopleQuery,
    PeopleRecord,
    PeopleRelationshipFilter,
    PeopleSource,
    Person,
    PersonIdentifier,
    PersonMemoryLink,
    PersonMention,
    RelationshipAssertion,
    normalize_identifier,
    referenced_organizations,
    referenced_people,
)
from agent_core.domain.people_imports import (
    PeopleImportCancel,
    PeopleImportRequest,
    PeopleImportView,
)
from agent_core.domain.people_tools import HistoryEmailReference, PeopleSourceText
from agent_core.domain.people_views import (
    AddPersonAlias,
    AutomaticMergeDetail,
    CreatePerson,
    DirectoryPerson,
    EndPersonAlias,
    IdentityEvidenceView,
    LegacyPeopleLinkResult,
    MergeSuggestionDetail,
    MergeSuggestionPage,
    OwnerKinshipRepairReport,
    PeopleCorrectionRequest,
    PeopleCorrectionResult,
    PeopleCounts,
    PeopleDedupeReport,
    PeopleErasureView,
    PeopleEvidenceView,
    PeopleForgetRequest,
    PeopleIdentityRequest,
    PeoplePage,
    PeopleSectionPage,
    PeopleSectionQuery,
    PersonProfile,
    ResolveMergeSuggestion,
    UpdatePerson,
)
from agent_core.domain.views import MemoryView, Page
from agent_core.ports.determinism import Clock
from agent_core.ports.people_runtime import PeopleOwnerCorrections
from agent_core.ports.persistence import RepositoryUnitOfWork, UnitOfWorkFactory


def _key(principal: Principal, key: str) -> str:
    if not key or len(key) > 200:
        raise ToolValidationError("People idempotency key is invalid")
    return "people-write:" + canonical_json_sha256(
        [principal.tenant_id, principal.principal_id, key]
    )


# ADR-0227 part C: an owed reply joins Needs you when it is overdue or due
# within this window. A passive list, never a reminder or a notification.
OPEN_THREAD_WINDOW = timedelta(days=14)
# Bounds on the scans that back the counts and the open-thread list.
_SCAN_PAGES = 100
_COUNT_ATTEMPTS = 3


type PresentablePeople = (
    Person | PeoplePage | PersonProfile | MergeSuggestionDetail | MergeSuggestionPage
)


def _shown_people(result: PresentablePeople) -> Iterator[Person]:
    """Every person a public People response shows."""
    if isinstance(result, Person):
        yield result
    elif isinstance(result, PeoplePage):
        yield from result.items
    elif isinstance(result, MergeSuggestionDetail):
        yield from (result.source, result.target)
    elif isinstance(result, MergeSuggestionPage):
        for item in result.items:
            yield from (item.source, item.target)
    else:
        yield result.person
        for suggestion in result.merge_suggestions:
            yield from (suggestion.source, suggestion.target)
        for merge in result.automatic_merges:
            yield merge.merged


def _with_people(
    result: PresentablePeople, shown: dict[UUID, DirectoryPerson]
) -> PresentablePeople:
    """The response with each person replaced by its directory form (never persisted)."""

    def pair(item: MergeSuggestionDetail) -> MergeSuggestionDetail:
        return item.model_copy(
            update={"source": shown[item.source.id], "target": shown[item.target.id]}
        )

    if isinstance(result, Person):
        return shown[result.id]
    if isinstance(result, PeoplePage):
        return result.model_copy(update={"items": [shown[item.id] for item in result.items]})
    if isinstance(result, MergeSuggestionDetail):
        return pair(result)
    if isinstance(result, MergeSuggestionPage):
        return result.model_copy(update={"items": [pair(item) for item in result.items]})
    return result.model_copy(
        update={
            "person": shown[result.person.id],
            "merge_suggestions": [pair(item) for item in result.merge_suggestions],
            "automatic_merges": [
                merge.model_copy(update={"merged": shown[merge.merged.id]})
                for merge in result.automatic_merges
            ],
        }
    )


def _owed_soon(commitment: PeopleCommitment, horizon: datetime) -> bool:
    """An open promise the owner made to a person, with a supported due date in reach."""
    return (
        commitment.state == "open"
        and commitment.debtor.kind == "owner"
        and commitment.beneficiary.kind == "person"
        and commitment.beneficiary.id is not None
        and commitment.due_at is not None
        and commitment.due_precision in {"instant", "day"}
        and commitment.due_at <= horizon
    )


async def _supports(
    uow: RepositoryUnitOfWork,
    principal: Principal,
    person: Person,
    reference: UUID,
    ceiling: Sensitivity,
) -> bool:
    """Whether a source supports this person or one of their People records."""
    if reference in person.support_ids:
        return True
    return bool(
        await uow.people.query(
            PeopleQuery(
                tenant_id=principal.tenant_id,
                principal_id=principal.principal_id,
                person_id=person.id,
                source_id=reference,
                sensitivity_ceiling=ceiling,
                kinds=[
                    "identifier",
                    "mention",
                    "memory_link",
                    "relationship",
                    "interaction",
                    "commitment",
                ],
                limit=1,
            )
        )
    )


async def _email_thread_id(
    uow: RepositoryUnitOfWork, principal: Principal, source: PeopleSource
) -> UUID | None:
    """Email mode's cached conversation holding this exact message, if it still exists."""
    source_key = hashlib.sha256(f"{source.account_id}:{source.thread_id}".encode()).hexdigest()
    index = await uow.email.get(principal, "thread_source", source_key)
    if index is None:
        return None
    row = await uow.email.get(principal, "thread", str(index.payload.get("thread_id", "")))
    if row is None:
        return None
    thread = EmailThread.model_validate(row.payload)
    if (
        thread.account_id == source.account_id
        and thread.provider_thread_id == source.thread_id
        and any(message.id == source.message_id for message in thread.messages)
    ):
        return thread.id
    return None


class RetainedEmailReader(Protocol):
    """The original text Veetbot kept when it read an owner's email (ADR-0126)."""

    async def retained_message(
        self, account_id: str, thread_id: str, message_id: str, *, offset: int = 0
    ) -> RetainedEmailMessage | None: ...


class PublicPeopleService:
    def __init__(
        self,
        uow_factory: UnitOfWorkFactory,
        clock: Clock,
        *,
        surface_ceiling: Sensitivity = Sensitivity.SENSITIVE,
        identity: PeopleIdentityService | None = None,
        memory_for: Callable[[Principal], PeopleOwnerCorrections] | None = None,
        erasure: PeopleErasureService | None = None,
        legacy_linker: Callable[[Principal, int, str | None], Awaitable[LegacyPeopleLinkResult]]
        | None = None,
        duplicates: PeopleDeduplicator | None = None,
        email_sources: Callable[[Principal], RetainedEmailReader] | None = None,
        kinship_linker: Callable[[Principal, bool], Awaitable[OwnerKinshipRepairReport]]
        | None = None,
    ) -> None:
        self._uow_factory = uow_factory
        self._clock = clock
        self._surface_ceiling = surface_ceiling
        self._identity = identity
        self._memory_for = memory_for
        self._erasure = erasure
        self._legacy_linker = legacy_linker
        self._duplicates = duplicates
        self._email_sources = email_sources
        self._kinship_linker = kinship_linker
        self.imports = PeopleImportService(uow_factory, clock)

    async def link_existing(
        self, principal: Principal, *, limit: int = 100, cursor: str | None = None
    ) -> LegacyPeopleLinkResult:
        require_scope(principal, "people.write")
        if self._legacy_linker is None:
            raise ConflictError("legacy linking is unavailable")
        return await self._legacy_linker(principal, limit, cursor)

    async def link_kinship(
        self, principal: Principal, *, confirm: bool
    ) -> OwnerKinshipRepairReport:
        require_scope(principal, "people.write")
        if self._kinship_linker is None:
            raise ConflictError("kinship linking is unavailable")
        return await self._kinship_linker(principal, confirm)

    async def create_import(
        self, principal: Principal, request: PeopleImportRequest, *, key: str, ceiling: Sensitivity
    ) -> PeopleImportView:
        return await self.imports.submit(
            principal, request, key=key, ceiling=self._ceiling(ceiling)
        )

    async def list_imports(
        self,
        principal: Principal,
        *,
        ceiling: Sensitivity,
        limit: int = 50,
        cursor: str | None = None,
    ) -> Page[PeopleImportView]:
        return await self.imports.list(
            principal, ceiling=self._ceiling(ceiling), limit=limit, cursor=cursor
        )

    async def get_import(
        self, principal: Principal, job_id: UUID, *, ceiling: Sensitivity
    ) -> PeopleImportView:
        return await self.imports.get(principal, job_id, ceiling=self._ceiling(ceiling))

    async def cancel_import(
        self,
        principal: Principal,
        job_id: UUID,
        request: PeopleImportCancel,
        *,
        ceiling: Sensitivity,
        key: str,
    ) -> PeopleImportView:
        return await self.imports.cancel(
            principal, job_id, request, key=key, ceiling=self._ceiling(ceiling)
        )

    def _ceiling(self, requested: Sensitivity) -> Sensitivity:
        return min((requested, self._surface_ceiling), key=SENSITIVITY_ORDER.__getitem__)

    async def _replay(
        self,
        uow: RepositoryUnitOfWork,
        principal: Principal,
        key: str,
        request_hash: str,
        ceiling: Sensitivity,
    ) -> Person | None:
        event = await uow.events.get_by_derivation(key, principal)
        if event is None:
            return None
        if event.payload.get("request_hash") != request_hash:
            raise ConflictError("People idempotency key was reused")
        row = await uow.people.get(
            principal,
            UUID(event.payload["person_id"]),
            ceiling=ceiling,
            at_revision=int(event.payload["person_revision"]),
        )
        if not isinstance(row, Person):
            raise NotFoundError("person not found")
        return row

    async def _assertion(
        self,
        uow: RepositoryUnitOfWork,
        principal: Principal,
        *,
        session_id: UUID,
        key: str,
        request_hash: str,
        person: Person,
        text: str,
    ) -> PeopleSource:
        event = await uow.events.append(
            NewEvent(
                session_id=session_id,
                run_id=None,
                event_type="people.owner_assertion",
                actor_type="user",
                actor_id=principal.principal_id,
                derivation_key=key,
                payload={
                    "content": text,
                    "request_hash": request_hash,
                    "person_id": str(person.id),
                    "person_revision": person.revision,
                },
            )
        )
        source = PeopleSource(
            id=uuid5(NAMESPACE_URL, key + ":source"),
            tenant_id=principal.tenant_id,
            principal_id=principal.principal_id,
            created_at=self._clock.now(),
            updated_at=self._clock.now(),
            sensitivity=person.sensitivity,
            session_id=session_id,
            event_sequence=event.sequence,
            evidence_at=event.created_at,
            source_kind="owner",
            source_revision=request_hash,
        )
        await uow.people.put(source, expected_revision=0)
        return source

    async def create(
        self, principal: Principal, request: CreatePerson, *, key: str, ceiling: Sensitivity
    ) -> Person:
        require_scope(principal, "people.write")
        request = CreatePerson.model_validate(request.model_dump())
        ceiling = self._ceiling(ceiling)
        if SENSITIVITY_ORDER[request.sensitivity] > SENSITIVITY_ORDER[ceiling]:
            raise NotFoundError("person not found")
        name = request.display_name.strip()
        if not name or not is_safe_text(name):
            raise ToolValidationError("People label contains refused content")
        operation_key = _key(principal, key)
        request_hash = canonical_json_sha256(
            {"operation": "create", **request.model_dump(mode="json")}
        )
        async with self._uow_factory() as uow:
            await uow.sessions.get(request.session_id, principal)
            async with uow.people.lock(principal):
                replay = await self._replay(uow, principal, operation_key, request_hash, ceiling)
                if replay is not None:
                    return replay
                person = Person(
                    id=uuid5(NAMESPACE_URL, operation_key + ":person"),
                    tenant_id=principal.tenant_id,
                    principal_id=principal.principal_id,
                    display_name=name,
                    state="active",
                    sensitivity=request.sensitivity,
                    created_at=self._clock.now(),
                    updated_at=self._clock.now(),
                )
                source = await self._assertion(
                    uow,
                    principal,
                    session_id=request.session_id,
                    key=operation_key,
                    request_hash=request_hash,
                    person=person,
                    text=f"Owner created person: {name}",
                )
                person = person.model_copy(update={"support_ids": [source.id]})
                await uow.people.put(person, expected_revision=0)
                # The owner named this person, so the name identifies them when the
                # owner mentions them again in chat (ADR-0121).
                await uow.people.put(
                    PersonIdentifier(
                        id=uuid5(NAMESPACE_URL, operation_key + ":created-name"),
                        tenant_id=principal.tenant_id,
                        principal_id=principal.principal_id,
                        person_id=person.id,
                        created_at=self._clock.now(),
                        updated_at=self._clock.now(),
                        sensitivity=person.sensitivity,
                        identifier_kind="name",
                        namespace="owner",
                        value=name,
                        context="owner",
                        verification="owner_confirmed",
                        valid_from=self._clock.now(),
                        support_ids=[source.id],
                    ),
                    expected_revision=0,
                )
                return person

    async def update(
        self,
        principal: Principal,
        person_id: UUID,
        request: UpdatePerson,
        *,
        key: str,
        ceiling: Sensitivity,
    ) -> Person:
        require_scope(principal, "people.write")
        request = UpdatePerson.model_validate(request.model_dump())
        ceiling = self._ceiling(ceiling)
        operation_key = _key(principal, key)
        request_hash = canonical_json_sha256(
            {"operation": "update", "person_id": str(person_id), **request.model_dump(mode="json")}
        )
        if request.display_name is not None and (
            not request.display_name.strip() or not is_safe_text(request.display_name)
        ):
            raise ToolValidationError("People label contains refused content")
        async with self._uow_factory() as uow:
            await uow.sessions.get(request.session_id, principal)
            async with uow.people.lock(principal):
                replay = await self._replay(uow, principal, operation_key, request_hash, ceiling)
                if replay is not None:
                    return replay
                current = await uow.people.get(principal, person_id, ceiling=ceiling)
                if not isinstance(current, Person):
                    raise NotFoundError("person not found")
                if current.revision != request.expected_revision or current.state == "merged":
                    raise ConflictError("person revision changed")
                if (
                    request.display_name is None
                    and request.pinned is None
                    and request.alias is None
                    and request.confirm is None
                ):
                    raise ToolValidationError(
                        "person update requires a label, pin, alias or confirmation"
                    )
                alias = None
                assignment_copies: list[PersonIdentifier] = []
                if request.alias is not None:
                    if not is_safe_text(request.alias.model_dump_json()):
                        raise ToolValidationError("People alias contains refused content")
                    if isinstance(request.alias, AddPersonAlias):
                        try:
                            normalize_identifier(
                                request.alias.identifier_kind,
                                request.alias.namespace,
                                request.alias.value,
                            )
                        except ValueError as exc:
                            raise ToolValidationError("People alias is invalid") from exc
                        alias_id = uuid5(NAMESPACE_URL, operation_key + ":alias")
                        if await uow.people.is_erased(principal, alias_id):
                            raise ConflictError("People alias was erased")
                        alias = PersonIdentifier(
                            id=alias_id,
                            person_id=person_id,
                            tenant_id=principal.tenant_id,
                            principal_id=principal.principal_id,
                            created_at=self._clock.now(),
                            updated_at=self._clock.now(),
                            sensitivity=current.sensitivity,
                            identifier_kind=request.alias.identifier_kind,
                            namespace=request.alias.namespace,
                            value=request.alias.value.strip(),
                            context=request.alias.context,
                            verification="owner_confirmed",
                            valid_from=request.alias.valid_from or self._clock.now(),
                        )
                    elif isinstance(request.alias, EndPersonAlias):
                        existing = await uow.people.get(
                            principal, request.alias.identifier_id, ceiling=ceiling
                        )
                        if (
                            not isinstance(existing, PersonIdentifier)
                            or existing.person_id != person_id
                        ):
                            raise NotFoundError("person alias not found")
                        if (
                            existing.revision != request.alias.expected_revision
                            or existing.valid_to is not None
                        ):
                            raise ConflictError("person alias revision changed")
                        if request.alias.valid_to <= existing.valid_from:
                            raise ToolValidationError("alias end must follow its start")
                        alias = existing.model_copy(
                            update={
                                "valid_to": request.alias.valid_to,
                                "revision": existing.revision + 1,
                                "updated_at": max(
                                    self._clock.now(),
                                    existing.updated_at + timedelta(microseconds=1),
                                ),
                            }
                        )
                        assignment_copies = await self._assignment_copies_to_end(
                            uow, principal, alias, ceiling=ceiling
                        )
                updated = current.model_copy(
                    update={
                        "state": "active" if request.confirm else current.state,
                        "display_name": request.display_name.strip()
                        if request.display_name is not None
                        else current.display_name,
                        "pinned": current.pinned if request.pinned is None else request.pinned,
                        "revision": current.revision + 1,
                        "updated_at": max(
                            self._clock.now(), current.updated_at + timedelta(microseconds=1)
                        ),
                    }
                )
                if request.confirm and alias is None:
                    alias = PersonIdentifier(
                        id=uuid5(NAMESPACE_URL, operation_key + ":confirmed-name"),
                        tenant_id=principal.tenant_id,
                        principal_id=principal.principal_id,
                        person_id=person_id,
                        created_at=self._clock.now(),
                        updated_at=self._clock.now(),
                        sensitivity=current.sensitivity,
                        identifier_kind="name",
                        namespace="owner",
                        value=updated.display_name,
                        context="owner",
                        verification="owner_confirmed",
                        valid_from=self._clock.now(),
                    )
                source = await self._assertion(
                    uow,
                    principal,
                    session_id=request.session_id,
                    key=operation_key,
                    request_hash=request_hash,
                    person=updated,
                    text=(
                        f"Owner confirmed identity: {updated.display_name}"
                        if request.confirm
                        else f"Owner updated person: {updated.display_name}"
                    )
                    + (f"; alias {request.alias.model_dump_json()}" if request.alias else ""),
                )
                updated = updated.model_copy(update={"support_ids": [source.id]})
                await uow.people.put(updated, expected_revision=current.revision)
                if alias is not None:
                    await uow.people.put(
                        alias.model_copy(update={"support_ids": [source.id]}),
                        expected_revision=alias.revision - 1,
                    )
                for row in assignment_copies:
                    await uow.people.put(row, expected_revision=row.revision - 1)
                return updated

    async def _assignment_copies_to_end(
        self,
        uow: RepositoryUnitOfWork,
        principal: Principal,
        ended: PersonIdentifier,
        *,
        ceiling: Sensitivity,
    ) -> list[PersonIdentifier]:
        """Authorize all open copies before ending the assignment (ADR-0121)."""
        if ended.valid_to is None:
            return []
        copies: list[PersonIdentifier] = []
        value = normalize_identifier(ended.identifier_kind, ended.namespace, ended.value)
        after: UUID | None = None
        while True:
            page = await uow.people.query(
                PeopleQuery(
                    tenant_id=principal.tenant_id,
                    principal_id=principal.principal_id,
                    person_id=ended.person_id,
                    kinds=["identifier"],
                    identifier_value=value,
                    assigned="attached",
                    valid_at=ended.valid_to,
                    sensitivity_ceiling=Sensitivity.RESTRICTED,
                    after=after,
                    limit=100,
                )
            )
            for row in page[:100]:
                if (
                    not isinstance(row, PersonIdentifier)
                    or row.id == ended.id
                    or row.person_id != ended.person_id
                    or row.identifier_kind != ended.identifier_kind
                    or row.namespace != ended.namespace
                    or row.context != ended.context
                    or row.valid_to is not None
                    or row.valid_from >= ended.valid_to
                    or normalize_identifier(row.identifier_kind, row.namespace, row.value) != value
                ):
                    continue
                # Enumerate at full visibility so a hidden copy cannot leave the assignment open.
                if await uow.people.get(principal, row.id, ceiling=ceiling) is None:
                    raise NotFoundError("person alias not found")
                copies.append(
                    row.model_copy(
                        update={
                            "valid_to": ended.valid_to,
                            "revision": row.revision + 1,
                            "updated_at": max(
                                self._clock.now(), row.updated_at + timedelta(microseconds=1)
                            ),
                        }
                    )
                )
            if len(page) <= 100:
                return copies
            after = page[99].id

    async def get(
        self, principal: Principal, person_id: UUID, *, ceiling: Sensitivity
    ) -> PersonProfile:
        require_scope(principal, "people.read")
        ceiling = self._ceiling(ceiling)
        async with self._uow_factory() as uow, uow.people.lock(principal):
            person = await uow.people.get(principal, person_id, ceiling=ceiling)
            if not isinstance(person, Person) or not is_safe_text(person.display_name):
                raise NotFoundError("person not found")
            profile = PersonProfile(person=person)
            # Identifiers are read once per distinct assignment below; correspondence
            # writes one copy per message and those copies must not crowd out
            # facts or history (ADR-0121).
            aliases = await uow.people.query(
                PeopleQuery(
                    tenant_id=principal.tenant_id,
                    principal_id=principal.principal_id,
                    person_id=person.id,
                    sensitivity_ceiling=ceiling,
                    kinds=["identifier"],
                    distinct_assignments=True,
                    limit=100,
                )
            )
            profile.aliases.extend(
                row
                for row in aliases[:100]
                if isinstance(row, PersonIdentifier) and is_safe_text(row.model_dump_json())
            )
            aliases_truncated = len(aliases) > 100
            query = PeopleQuery(
                tenant_id=principal.tenant_id,
                principal_id=principal.principal_id,
                person_id=person.id,
                sensitivity_ceiling=ceiling,
                limit=100,
                kinds=["memory_link", "relationship", "interaction", "commitment"],
            )
            seen_beliefs: set[UUID] = set()
            for _ in range(10):
                rows = await uow.people.query(query)
                for row in rows[:100]:
                    if not is_safe_text(row.model_dump_json()):
                        continue
                    belief = None
                    if isinstance(row, (PersonMemoryLink, RelationshipAssertion, PeopleCommitment)):
                        if row.unresolved:
                            continue
                        belief = await self._live_belief(uow, principal, row.belief_id, ceiling)
                        if belief is None:
                            continue
                    if isinstance(row, PersonMemoryLink) and belief is not None:
                        if belief.id not in seen_beliefs:
                            profile.facts.append(MemoryView.from_record(belief))
                            profile.fact_revisions[belief.id] = belief.store_position
                            seen_beliefs.add(belief.id)
                    elif isinstance(row, PersonIdentifier):
                        profile.aliases.append(row)
                    elif isinstance(row, RelationshipAssertion):
                        profile.relationships.append(row)
                    elif isinstance(row, PeopleInteraction):
                        profile.history.append(row)
                    elif isinstance(row, PeopleCommitment):
                        profile.commitments.append(row)
                if len(rows) <= 100:
                    break
                query = query.model_copy(update={"after": rows[99].id})
            truncated = (
                aliases_truncated
                or len(rows) > 100
                or (
                    max(
                        len(profile.aliases),
                        len(profile.relationships),
                        len(profile.history),
                        len(profile.commitments),
                        len(profile.facts),
                    )
                    > 20
                )
            )
            profile.history.sort(
                key=lambda row: (
                    row.occurred_at is not None,
                    row.occurred_at.timestamp() if row.occurred_at else 0,
                    -row.id.int,
                ),
                reverse=True,
            )
            related_ids = (
                set().union(
                    *(
                        referenced_people(row) | referenced_organizations(row)
                        for row in profile.relationships[:20]
                    )
                )
                if profile.relationships
                else set()
            )
            for related_id in sorted(related_ids)[:40]:
                related = await uow.people.get(principal, related_id, ceiling=ceiling)
                if isinstance(related, (Person, OrganizationReference)) and is_safe_text(
                    related.display_name
                ):
                    profile.related_labels[related.id] = related.display_name
            suggestions, automatic = await self._merge_sections(uow, principal, person, ceiling)
            return profile.model_copy(
                update={
                    "merge_suggestions": suggestions,
                    "automatic_merges": automatic,
                    "aliases": profile.aliases[:20],
                    "relationships": profile.relationships[:20],
                    "history": profile.history[:20],
                    "commitments": profile.commitments[:20],
                    "facts": profile.facts[:20],
                    "fact_revisions": {
                        fact.id: profile.fact_revisions[fact.id] for fact in profile.facts[:20]
                    },
                    "truncated": truncated,
                }
            )

    async def _live_belief(
        self, uow: RepositoryUnitOfWork, principal: Principal, belief_id: UUID, ceiling: Sensitivity
    ) -> MemoryRecord | None:
        """The belief behind a People fact, when the owner may see it as live now."""
        try:
            belief = await uow.memories.get(belief_id, principal)
        except NotFoundError:
            return None
        now = self._clock.now()
        if (
            SENSITIVITY_ORDER[belief.sensitivity] > SENSITIVITY_ORDER[ceiling]
            or belief.status not in LIVE_MEMORY_STATUSES
            or belief.valid_from > now
            or (belief.valid_to is not None and belief.valid_to <= now)
            or (belief.expires_at is not None and belief.expires_at <= now)
            or not is_safe_text(belief.statement)
        ):
            return None
        return belief

    async def _open_threads(
        self, uow: RepositoryUnitOfWork, principal: Principal, ceiling: Sensitivity
    ) -> dict[UUID, PeopleCommitment]:
        """Each person's earliest open, owner-owed commitment due in the window (ADR-0227).

        Visible exactly as the person's Open threads section shows it: resolved,
        safe, and backed by a live belief at the ceiling. `proposed` and
        `uncertain` commitments never qualify.
        """
        horizon = self._clock.now() + OPEN_THREAD_WINDOW
        query = PeopleQuery(
            tenant_id=principal.tenant_id,
            principal_id=principal.principal_id,
            kinds=["commitment"],
            states=["open"],
            sensitivity_ceiling=ceiling,
            limit=100,
        )
        found: dict[UUID, PeopleCommitment] = {}
        for _ in range(_SCAN_PAGES):
            rows = await uow.people.query(query)
            for row in rows[:100]:
                if (
                    not isinstance(row, PeopleCommitment)
                    or row.unresolved
                    or not _owed_soon(row, horizon)
                    or not is_safe_text(row.model_dump_json())
                    or await self._live_belief(uow, principal, row.belief_id, ceiling) is None
                ):
                    continue
                person_id = row.beneficiary.id
                assert person_id is not None and row.due_at is not None
                current = found.get(person_id)
                if current is None or (row.due_at, row.id) < (current.due_at, current.id):
                    found[person_id] = row
            if len(rows) <= 100:
                break
            query = query.model_copy(update={"after": rows[99].id})
        return found

    async def _directory(
        self,
        uow: RepositoryUnitOfWork,
        principal: Principal,
        persons: Sequence[Person],
        ceiling: Sensitivity,
        *,
        as_of: datetime | None = None,
        threads: dict[UUID, PeopleCommitment] | None = None,
    ) -> list[DirectoryPerson]:
        """Persons with their last contact and next owed thread (ADR-0227)."""
        if not persons:
            return []
        last = await uow.people.last_interactions(
            principal,
            [person.id for person in persons],
            ceiling=ceiling,
            as_of=as_of or self._clock.now(),
        )
        if threads is None:
            threads = await self._open_threads(uow, principal, ceiling)
        return [
            DirectoryPerson.model_validate(
                {
                    **person.model_dump(),
                    "last_interaction_at": last.get(person.id),
                    "next_thread": threads.get(person.id),
                }
            )
            for person in persons
        ]

    # -- presentation (ADR-0227 part A) ------------------------------------------
    #
    # The directory facts are added only where a person is shown: the HTTP
    # routes and the CLI pass every response through one of these. Service
    # results stay plain domain records, which callers may write back.

    async def present[
        P: (Person, PeoplePage, PersonProfile, MergeSuggestionDetail, MergeSuggestionPage)
    ](
        self,
        principal: Principal,
        result: P,
        *,
        ceiling: Sensitivity,
        as_of: datetime | None = None,
    ) -> P:
        """The same result with each person it shows carrying their directory facts.

        The facts read history and open threads, so a caller without
        `people.read` (a write-only token) gets the person without them.
        """
        people = list(_shown_people(result))
        # A page that enriched its own rows (the open-thread list) is not read again.
        shown = {person.id: person for person in people if isinstance(person, DirectoryPerson)}
        persons = [person for person in people if not isinstance(person, DirectoryPerson)]
        if not persons:
            enriched: builtins.list[DirectoryPerson] = []
        elif "people.read" in principal.scopes:
            async with self._uow_factory() as uow:
                enriched = await self._directory(
                    uow, principal, persons, self._ceiling(ceiling), as_of=as_of
                )
        else:
            enriched = [DirectoryPerson.model_validate(person.model_dump()) for person in persons]
        shown.update({person.id: person for person in enriched})
        return cast(P, _with_people(result, shown))

    async def _merge_sections(
        self,
        uow: RepositoryUnitOfWork,
        principal: Principal,
        person: Person,
        ceiling: Sensitivity,
    ) -> tuple[list[MergeSuggestionDetail], list[AutomaticMergeDetail]]:
        """Open duplicate questions about this person, and merges into them to undo."""
        rows = await uow.people.query(
            PeopleQuery(
                tenant_id=principal.tenant_id,
                principal_id=principal.principal_id,
                kinds=["merge_suggestion", "operation"],
                person_id=person.id,
                sensitivity_ceiling=ceiling,
                limit=100,
            )
        )
        suggestions = []
        for row in rows[:100]:
            if isinstance(row, PeopleMergeSuggestion) and row.state == "open":
                detail = await self._suggestion_detail(uow, principal, row, ceiling)
                if detail is not None:
                    suggestions.append(detail)
        undone = {
            row.undo_of
            for row in rows[:100]
            if isinstance(row, PeopleOperation)
            and row.operation == "undo"
            and row.state == "completed"
        }
        automatic = []
        for row in rows[:100]:
            if (
                isinstance(row, PeopleOperation)
                and row.automatic
                and row.operation == "merge"
                and row.state == "completed"
                and row.id not in undone
                and row.person_ids[-1] == person.id
            ):
                merged = await uow.people.get(principal, row.person_ids[0], ceiling=ceiling)
                if isinstance(merged, Person) and is_safe_text(merged.display_name):
                    automatic.append(
                        AutomaticMergeDetail(
                            operation_id=row.id,
                            revision=row.revision,
                            merged=merged,
                            merged_at=row.updated_at,
                        )
                    )
        return suggestions[:20], automatic[:20]

    async def _suggestion_detail(
        self,
        uow: RepositoryUnitOfWork,
        principal: Principal,
        suggestion: PeopleMergeSuggestion,
        ceiling: Sensitivity,
    ) -> MergeSuggestionDetail | None:
        people = [
            await uow.people.get(principal, person_id, ceiling=ceiling)
            for person_id in (suggestion.source_id, suggestion.target_id)
        ]
        source, target = people
        if not (
            isinstance(source, Person)
            and isinstance(target, Person)
            and is_safe_text(source.display_name)
            and is_safe_text(target.display_name)
        ):
            return None
        return MergeSuggestionDetail(
            id=suggestion.id,
            revision=suggestion.revision,
            source=source,
            target=target,
            reason=suggestion.reason,
            family_name=suggestion.family_name,
            state=suggestion.state,
            created_at=suggestion.created_at,
            updated_at=suggestion.updated_at,
        )

    async def merge_suggestions(
        self,
        principal: Principal,
        *,
        ceiling: Sensitivity,
        limit: int = 50,
        cursor: str | None = None,
    ) -> MergeSuggestionPage:
        """Open possible duplicates, oldest identity pair first (ADR-0125)."""
        require_scope(principal, "people.read")
        ceiling = self._ceiling(ceiling)
        after: UUID | None = None
        if cursor is not None:
            try:
                if len(cursor) > 2048:
                    raise ValueError("cursor too long")
                after = UUID(json.loads(base64.urlsafe_b64decode(cursor.encode()))["after"])
            except (ValueError, KeyError, TypeError) as exc:
                raise ConflictError("People cursor is invalid; restart the list") from exc
        limit = min(max(limit, 1), 100)
        items: list[MergeSuggestionDetail] = []
        more = False
        query = PeopleQuery(
            tenant_id=principal.tenant_id,
            principal_id=principal.principal_id,
            kinds=["merge_suggestion"],
            states=["open"],
            sensitivity_ceiling=ceiling,
            after=after,
            limit=100,
        )
        async with self._uow_factory() as uow:
            while not more:
                page = await uow.people.query(query)
                for row in page[:100]:
                    if not isinstance(row, PeopleMergeSuggestion) or row.state != "open":
                        continue
                    if len(items) == limit:
                        more = True
                        break
                    detail = await self._suggestion_detail(uow, principal, row, ceiling)
                    if detail is not None:
                        items.append(detail)
                if len(page) <= 100:
                    break
                query = query.model_copy(update={"after": page[99].id})
        next_cursor = (
            base64.urlsafe_b64encode(json.dumps({"after": str(items[-1].id)}).encode()).decode()
            if more and items
            else None
        )
        return MergeSuggestionPage(items=items, next_cursor=next_cursor)

    async def resolve_merge_suggestion(
        self,
        principal: Principal,
        suggestion_id: UUID,
        request: ResolveMergeSuggestion,
        *,
        key: str,
        ceiling: Sensitivity,
    ) -> MergeSuggestionDetail:
        """Merge the pair, or keep them apart for good."""
        if self._duplicates is None:
            raise NotFoundError("merge suggestion not found")
        ceiling = self._ceiling(ceiling)
        decided = await self._duplicates.resolve(
            principal, suggestion_id, request, key=key, ceiling=ceiling
        )
        async with self._uow_factory() as uow:
            detail = await self._suggestion_detail(uow, principal, decided, ceiling)
        if detail is None:
            raise NotFoundError("merge suggestion not found")
        return detail

    async def dedupe(self, principal: Principal, *, apply: bool) -> PeopleDedupeReport:
        """Merge decisive duplicates and ask about the rest; `apply` false only reports."""
        if self._duplicates is None:
            raise NotFoundError("People duplicate handling is unavailable")
        return await self._duplicates.run(principal, apply=apply)

    async def list(
        self,
        principal: Principal,
        *,
        ceiling: Sensitivity,
        text: str | None = None,
        limit: int = 50,
        cursor: str | None = None,
        as_of: datetime | None = None,
        state: str | None = None,
        pinned: bool | None = None,
        sort: str = "id",
        relationship: PeopleRelationshipFilter | None = None,
        states: Sequence[str] | None = None,
        review: bool = False,
        open_threads: bool = False,
    ) -> PeoplePage:
        require_scope(principal, "people.read")
        ceiling = self._ceiling(ceiling)
        if open_threads:
            if (
                text
                or review
                or relationship is not None
                or pinned is not None
                or sort != "id"
                or state
                or states
                or as_of is not None
            ):
                raise ToolValidationError("open_threads stands alone among People filters")
            return await self._open_thread_page(principal, ceiling, limit=limit, cursor=cursor)
        return await self._list_rows(
            principal,
            ceiling=ceiling,
            text=text,
            limit=limit,
            cursor=cursor,
            as_of=as_of,
            state=state,
            pinned=pinned,
            sort=sort,
            relationship=relationship,
            states=states,
            review=review,
        )

    async def _list_rows(
        self,
        principal: Principal,
        *,
        ceiling: Sensitivity,
        text: str | None,
        limit: int,
        cursor: str | None,
        as_of: datetime | None,
        state: str | None,
        pinned: bool | None,
        sort: str,
        relationship: PeopleRelationshipFilter | None,
        states: Sequence[str] | None,
        review: bool,
    ) -> PeoplePage:
        """The directory page under the list's predicates, before enrichment."""
        try:
            normalized = None if not text else normalize_identifier("name", "owner", text)
        except ValueError as exc:
            raise ToolValidationError("invalid People directory search") from exc
        # People lists active and provisional people together (ADR-0121); the
        # set is sorted so the same states in any order bind the same cursor.
        requested = sorted({*(states or ()), *((state,) if state else ())})
        if not set(requested) <= {"active", "provisional", "merged"}:
            raise ToolValidationError("invalid People directory state")
        if sort not in {"id", "recent"}:
            raise ToolValidationError("invalid People directory sort")
        query = PeopleQuery(
            tenant_id=principal.tenant_id,
            principal_id=principal.principal_id,
            sort="recent" if sort == "recent" else "id",
            relationship=relationship,
            text=normalized,
            search_aliases=True,
            states=requested or None,
            pinned=pinned,
            needs_review=review,
            as_of=as_of or self._clock.now(),
            sensitivity_ceiling=ceiling,
            limit=min(max(limit, 1), 100),
        )
        binding = canonical_json_sha256(
            {
                "query": query.model_dump(mode="json", exclude={"as_of"}),
                "requested_as_of": as_of.isoformat() if as_of else None,
            }
        )
        after = None
        watermark = None
        if cursor is not None:
            try:
                if len(cursor) > 2048:
                    raise ValueError("cursor too long")
                decoded = json.loads(base64.urlsafe_b64decode(cursor.encode()))
                if decoded["binding"] != binding:
                    raise ValueError("cursor binding changed")
                after = UUID(decoded["after"])
                instant = datetime.fromisoformat(decoded["as_of"])
                if instant.tzinfo is None:
                    raise ValueError("cursor time must be aware")
                query = query.model_copy(update={"as_of": instant})
                watermark = decoded["watermark"]
            except (ValueError, KeyError, TypeError) as exc:
                raise ConflictError("People cursor is invalid; restart the list") from exc
        query = query.model_copy(update={"after": after})
        async with self._uow_factory() as uow:
            before = [
                await uow.people.watermark(principal),
                await uow.memories.head_position(principal),
            ]
            if watermark is not None and watermark != before:
                raise ConflictError("People changed; restart the list")
            rows = await uow.people.query(query)
            if [
                await uow.people.watermark(principal),
                await uow.memories.head_position(principal),
            ] != before:
                raise ConflictError("People changed; restart the list")
        items = [
            r for r in rows[: query.limit] if isinstance(r, Person) and is_safe_text(r.display_name)
        ]
        next_cursor = None
        if len(rows) > query.limit:
            next_cursor = base64.urlsafe_b64encode(
                json.dumps(
                    {
                        "binding": binding,
                        "as_of": query.as_of.isoformat() if query.as_of else None,
                        "watermark": before,
                        "after": str(rows[query.limit - 1].id),
                    },
                    sort_keys=True,
                ).encode()
            ).decode()
        return PeoplePage(items=items, next_cursor=next_cursor)

    async def _open_thread_page(
        self, principal: Principal, ceiling: Sensitivity, *, limit: int, cursor: str | None
    ) -> PeoplePage:
        """People the owner owes a reply soon, earliest due first (ADR-0227 part C)."""
        limit = min(max(limit, 1), 100)
        after: tuple[datetime, UUID] | None = None
        if cursor is not None:
            try:
                if len(cursor) > 2048:
                    raise ValueError("cursor too long")
                decoded = json.loads(base64.urlsafe_b64decode(cursor.encode()))
                if decoded.get("open_threads") is not True:
                    raise ValueError("cursor belongs to another list")
                instant = datetime.fromisoformat(decoded["due_at"])
                if instant.tzinfo is None:
                    raise ValueError("cursor time must be aware")
                after = (instant, UUID(decoded["after"]))
            except (ValueError, KeyError, TypeError) as exc:
                raise ConflictError("People cursor is invalid; restart the list") from exc
        async with self._uow_factory() as uow:
            threads = await self._open_threads(uow, principal, ceiling)
            owed = await self._owed_people(uow, principal, ceiling, threads)

            def due_key(person: Person) -> tuple[datetime, UUID]:
                at = threads[person.id].due_at
                assert at is not None
                return (at, person.id)

            ordered = sorted(owed, key=due_key)
            if after is not None:
                ordered = [person for person in ordered if due_key(person) > after]
            shown = ordered[:limit]
            # Enriched here with the scan this page already made.
            items = await self._directory(uow, principal, shown, ceiling, threads=threads)
        next_cursor = None
        if len(ordered) > limit:
            last = shown[-1]
            due = threads[last.id].due_at
            assert due is not None
            next_cursor = base64.urlsafe_b64encode(
                json.dumps(
                    {"open_threads": True, "due_at": due.isoformat(), "after": str(last.id)},
                    sort_keys=True,
                ).encode()
            ).decode()
        return PeoplePage(items=list(items), next_cursor=next_cursor)

    async def _owed_people(
        self,
        uow: RepositoryUnitOfWork,
        principal: Principal,
        ceiling: Sensitivity,
        threads: dict[UUID, PeopleCommitment],
    ) -> Sequence[Person]:
        """The directory people a thread names, as the default list would show them."""
        people: builtins.list[Person] = []
        for person_id in sorted(threads):
            person = await uow.people.get(principal, person_id, ceiling=ceiling)
            if (
                isinstance(person, Person)
                and person.state in {"active", "provisional"}
                and is_safe_text(person.display_name)
            ):
                people.append(person)
        return people

    async def counts(self, principal: Principal, *, ceiling: Sensitivity) -> PeopleCounts:
        """The sidebar's numbers, each under its own list's predicates (ADR-0227 part B)."""
        require_scope(principal, "people.read")
        ceiling = self._ceiling(ceiling)

        async def directory(review: bool) -> set[UUID]:
            # A change during the walk invalidates its cursor; start over a few
            # times before reporting the conflict, as a client would.
            for attempt in range(_COUNT_ATTEMPTS):
                found: set[UUID] = set()
                cursor = None
                try:
                    for _ in range(_SCAN_PAGES):
                        page = await self._list_rows(
                            principal,
                            ceiling=ceiling,
                            text=None,
                            limit=100,
                            cursor=cursor,
                            as_of=None,
                            state=None,
                            pinned=None,
                            sort="id",
                            relationship=None,
                            states=["active", "provisional"],
                            review=review,
                        )
                        found.update(person.id for person in page.items)
                        cursor = page.next_cursor
                        if cursor is None:
                            break
                except ConflictError:
                    if attempt + 1 == _COUNT_ATTEMPTS:
                        raise
                    continue
                return found
            raise AssertionError("unreachable")

        everyone = await directory(False)
        needs_review = await directory(True)
        duplicates, cursor = 0, None
        for _ in range(_SCAN_PAGES):
            suggestions = await self.merge_suggestions(
                principal, ceiling=ceiling, limit=100, cursor=cursor
            )
            duplicates += len(suggestions.items)
            cursor = suggestions.next_cursor
            if cursor is None:
                break
        async with self._uow_factory() as uow:
            threads = await self._open_threads(uow, principal, ceiling)
            owed = await self._owed_people(uow, principal, ceiling, threads)
        owed_ids = {person.id for person in owed}
        return PeopleCounts(
            everyone=len(everyone),
            needs_review=len(needs_review),
            possible_duplicates=duplicates,
            open_threads=len(owed_ids),
            needs_you=len(needs_review | owed_ids),
            counted_at=self._clock.now(),
        )

    async def section(
        self,
        principal: Principal,
        person_id: UUID,
        request: PeopleSectionQuery,
        *,
        ceiling: Sensitivity,
        run_id: UUID | None = None,
    ) -> PeopleSectionPage:
        require_scope(principal, "people.read")
        request = PeopleSectionQuery.model_validate(request.model_dump())
        if (
            request.since is not None
            and request.until is not None
            and request.since >= request.until
        ):
            raise ToolValidationError("history interval must be positive")
        ceiling = self._ceiling(ceiling)
        query = PeopleQuery(
            tenant_id=principal.tenant_id,
            principal_id=principal.principal_id,
            person_id=person_id,
            sensitivity_ceiling=ceiling,
            limit=100,
            kinds=ASSIGNABLE_KINDS
            if request.section == "identity-evidence"
            else [
                {"history": "interaction", "relationships": "relationship", "facts": "memory_link"}[
                    request.section
                ]
            ],
            as_of=request.as_of,
            known_at=request.known_at,
            since=request.since,
            until=request.until,
            channel=request.channel,
            interaction_kind=request.interaction_kind,
            unknown_time=request.unknown_time,
            sort="history" if request.section == "history" else "id",
        )
        binding = canonical_json_sha256(
            [query.model_dump(mode="json"), request.model_dump(mode="json", exclude={"cursor"})]
        )
        watermark = None
        if request.cursor:
            try:
                decoded = json.loads(base64.urlsafe_b64decode(request.cursor))
                if decoded["binding"] != binding:
                    raise ValueError("cursor binding")
                watermark = decoded["watermark"]
                query = query.model_copy(
                    update={
                        "after": UUID(decoded["after"]),
                        "after_event_at": datetime.fromisoformat(decoded["event_at"])
                        if decoded["event_at"]
                        else None,
                    }
                )
            except (ValueError, KeyError, TypeError) as exc:
                raise ConflictError("People cursor is invalid; restart the list") from exc
        items: list[
            RelationshipAssertion | PeopleInteraction | MemoryView | IdentityEvidenceView
        ] = []
        fact_revisions: dict[UUID, int] = {}
        seen_beliefs: set[UUID] = set()
        last: PeopleRecord | None = None
        has_more = False
        async with self._uow_factory() as uow, uow.people.lock(principal):
            person = await uow.people.get(
                principal, person_id, ceiling=ceiling, known_at=request.known_at
            )
            if not isinstance(person, Person) or not is_safe_text(person.display_name):
                raise NotFoundError("person not found")
            before = [
                await uow.people.watermark(principal),
                await uow.memories.head_position(principal),
            ]
            if watermark is not None and watermark != before:
                raise ConflictError("People changed; restart the list")
            for _ in range(10):
                rows = await uow.people.query(query)
                for row in rows[:100]:
                    if not is_safe_text(row.model_dump_json()):
                        continue
                    view: (
                        RelationshipAssertion
                        | PeopleInteraction
                        | MemoryView
                        | IdentityEvidenceView
                    )
                    if request.section == "identity-evidence":
                        repair_view = await self._identity_evidence(
                            uow, principal, row, ceiling, known_at=request.known_at
                        )
                        if repair_view is None:
                            continue
                        view = repair_view
                    elif isinstance(row, PeopleInteraction):
                        view = row
                    elif isinstance(row, (PersonMemoryLink, RelationshipAssertion)):
                        if row.unresolved:
                            continue
                        try:
                            belief = (
                                await uow.memories.get_at(
                                    row.belief_id, principal, known_at=request.known_at
                                )
                                if request.known_at is not None
                                else await uow.memories.get(row.belief_id, principal)
                            )
                        except NotFoundError:
                            continue
                        instant = request.as_of or self._clock.now()
                        if (
                            SENSITIVITY_ORDER[belief.sensitivity] > SENSITIVITY_ORDER[ceiling]
                            or not is_safe_text(belief.statement)
                            or (
                                request.known_at is not None
                                and belief.created_at > request.known_at
                            )
                        ):
                            continue
                        if not request.include_inactive and (
                            (request.as_of is None and belief.status not in LIVE_MEMORY_STATUSES)
                            or belief.valid_from > instant
                            or (belief.valid_to is not None and belief.valid_to <= instant)
                            or (belief.expires_at is not None and belief.expires_at <= instant)
                        ):
                            continue
                        if isinstance(row, PersonMemoryLink):
                            if belief.id in seen_beliefs:
                                continue
                            seen_beliefs.add(belief.id)
                            view = MemoryView.from_record(belief)
                        else:
                            view = row
                    else:
                        continue
                    if len(items) == request.limit:
                        has_more = True
                        break
                    items.append(view)
                    if isinstance(view, MemoryView):
                        fact_revisions[view.id] = belief.store_position
                    last = row
                if has_more or len(rows) <= 100:
                    break
                last_scanned = rows[99]
                query = query.model_copy(
                    update={
                        "after": last_scanned.id,
                        "after_event_at": last_scanned.occurred_at
                        if isinstance(last_scanned, PeopleInteraction)
                        else None,
                    }
                )
            else:
                # Bound sparse filtered walks without claiming complete coverage.
                has_more = True
                last = last_scanned
            after = [
                await uow.people.watermark(principal),
                await uow.memories.head_position(principal),
            ]
            if before != after:
                raise ConflictError("People changed; restart the list")
            if run_id is not None:
                run = await uow.runs.get(run_id, principal)
                await uow.events.append(
                    NewEvent(
                        session_id=run.session_id,
                        run_id=run.id,
                        event_type="people.context.used",
                        actor_type="memory",
                        payload={"record_ids": [str(person_id), *(str(item.id) for item in items)]},
                    )
                )
        cursor = None
        if has_more and last is not None:
            cursor = base64.urlsafe_b64encode(
                json.dumps(
                    {
                        "binding": binding,
                        "watermark": before,
                        "after": str(last.id),
                        "event_at": last.occurred_at.isoformat()
                        if isinstance(last, PeopleInteraction) and last.occurred_at
                        else None,
                    },
                    sort_keys=True,
                ).encode()
            ).decode()
        return PeopleSectionPage(items=items, next_cursor=cursor, fact_revisions=fact_revisions)

    async def _identity_evidence(
        self,
        uow: RepositoryUnitOfWork,
        principal: Principal,
        row: PeopleRecord,
        ceiling: Sensitivity,
        *,
        known_at: datetime | None = None,
    ) -> IdentityEvidenceView | None:
        belief_id = None
        unresolved = False
        if isinstance(row, (PersonMemoryLink, RelationshipAssertion, PeopleCommitment)):
            try:
                belief = (
                    await uow.memories.get_at(row.belief_id, principal, known_at=known_at)
                    if known_at is not None
                    else await uow.memories.get(row.belief_id, principal)
                )
            except NotFoundError:
                return None
            if SENSITIVITY_ORDER[belief.sensitivity] > SENSITIVITY_ORDER[
                ceiling
            ] or not is_safe_text(belief.statement):
                return None
            label = belief.statement
            belief_id = belief.id
            unresolved = row.unresolved
        elif isinstance(row, PersonIdentifier):
            label = row.value
        elif isinstance(row, PersonMention):
            label = f"{row.role.capitalize()} mention · characters {row.start}-{row.end}"
        elif isinstance(row, PeopleInteraction):
            label = row.summary
        else:
            return None
        return IdentityEvidenceView(
            id=row.id,
            revision=row.revision,
            kind=row.kind,
            label=label,
            belief_id=belief_id,
            support_ids=row.support_ids,
            unresolved=unresolved,
        )

    async def evidence(
        self, principal: Principal, person_id: UUID, reference: UUID, *, ceiling: Sensitivity
    ) -> PeopleEvidenceView:
        require_scope(principal, "people.read")
        ceiling = self._ceiling(ceiling)
        async with self._uow_factory() as uow:
            person = await uow.people.get(principal, person_id, ceiling=ceiling)
            source = await uow.people.get(principal, reference, ceiling=ceiling)
            if (
                not isinstance(person, Person)
                or not isinstance(source, PeopleSource)
                or not await _supports(uow, principal, person, reference, ceiling)
            ):
                raise NotFoundError("People evidence not found")
            require_scope(
                principal, "email.read" if source.source_kind == "email" else "session.read"
            )
            await uow.sessions.get(source.session_id, principal)
            owner_assertion = None
            if source.source_kind == "owner":
                events = await uow.events.list_after(
                    source.session_id, source.event_sequence - 1, principal, limit=1
                )
                event = next((row for row in events if row.sequence == source.event_sequence), None)
                if (
                    event is not None
                    and event.event_type == "people.owner_assertion"
                    and event.actor_id == principal.principal_id
                ):
                    content = event.payload.get("content")
                    if isinstance(content, str) and len(content) <= 16384:
                        owner_assertion = content
            email_thread_id = (
                await _email_thread_id(uow, principal, source)
                if source.source_kind == "email"
                else None
            )
            return PeopleEvidenceView(
                reference=reference,
                source_kind=source.source_kind,
                session_id=source.session_id,
                event_sequence=source.event_sequence,
                evidence_at=source.evidence_at,
                account_id=source.account_id,
                thread_id=source.thread_id,
                message_id=source.message_id,
                email_thread_id=email_thread_id,
                owner_assertion=owner_assertion,
            )

    async def history_email(
        self, principal: Principal, source_ids: Sequence[UUID], *, ceiling: Sensitivity
    ) -> HistoryEmailReference | None:
        """The message behind an email history item, and Email mode's cached thread.

        Only an owner with email access sees message identifiers (ADR-0126).
        """
        if "email.read" not in principal.scopes:
            return None
        ceiling = self._ceiling(ceiling)
        async with self._uow_factory() as uow:
            for source_id in source_ids:
                source = await uow.people.get(principal, source_id, ceiling=ceiling)
                if (
                    isinstance(source, PeopleSource)
                    and source.source_kind == "email"
                    and source.account_id
                    and source.thread_id
                    and source.message_id
                ):
                    return HistoryEmailReference(
                        account_id=source.account_id,
                        message_id=source.message_id,
                        provider_thread_id=source.thread_id,
                        thread_id=await _email_thread_id(uow, principal, source),
                    )
        return None

    async def source_text(
        self,
        principal: Principal,
        person_id: UUID,
        reference: UUID,
        *,
        ceiling: Sensitivity,
        offset: int = 0,
        run_id: UUID | None = None,
    ) -> PeopleSourceText:
        """The retained original text of one email behind this person's history (ADR-0126).

        It is read from the first-party read event Veetbot kept, not the Email
        cache, so it outlasts the thirty-day body window until the owner deletes
        the source or the session that fetched it.
        """
        require_scope(principal, "people.read")
        ceiling = self._ceiling(ceiling)
        async with self._uow_factory() as uow:
            person = await uow.people.get(principal, person_id, ceiling=ceiling)
            source = await uow.people.get(principal, reference, ceiling=ceiling)
            if (
                not isinstance(person, Person)
                or not is_safe_text(person.display_name)
                or not isinstance(source, PeopleSource)
                or source.source_kind != "email"
                or not source.account_id
                or not source.thread_id
                or not source.message_id
                or not await _supports(uow, principal, person, reference, ceiling)
            ):
                raise NotFoundError("People evidence not found")
            require_scope(principal, "email.read")
            thread_id = await _email_thread_id(uow, principal, source)
        message = (
            None
            if self._email_sources is None
            else await self._email_sources(principal).retained_message(
                source.account_id, source.thread_id, source.message_id, offset=offset
            )
        )
        if message is None:
            raise NotFoundError("The original email text is no longer retained")
        if run_id is not None:
            async with self._uow_factory() as uow:
                run = await uow.runs.get(run_id, principal)
                await uow.events.append(
                    NewEvent(
                        session_id=run.session_id,
                        run_id=run.id,
                        event_type="people.context.used",
                        actor_type="memory",
                        payload={"record_ids": [str(person_id), str(reference)]},
                    )
                )
        return PeopleSourceText(
            source_id=reference,
            account_id=source.account_id,
            message_id=source.message_id,
            thread_id=thread_id,
            sender=message.sender[:2000],
            to=message.to,
            cc=message.cc,
            subject=message.subject,
            sent_at=message.sent_at,
            text=message.text,
            offset=message.offset,
            next_offset=message.next_offset,
            complete=message.complete,
        )

    async def identity_operation(
        self,
        principal: Principal,
        request: PeopleIdentityRequest,
        *,
        key: str,
        ceiling: Sensitivity,
    ) -> PeopleOperation:
        if self._identity is None:
            raise NotFoundError("identity operation not found")
        return await self._identity.request(
            principal, request, key=key, ceiling=self._ceiling(ceiling)
        )

    async def operation(
        self, principal: Principal, operation_id: UUID, *, ceiling: Sensitivity
    ) -> PeopleOperation | PeopleErasureView:
        require_scope(principal, "people.read")
        async with self._uow_factory() as uow:
            row = await uow.people.get(principal, operation_id, ceiling=self._ceiling(ceiling))
            if isinstance(row, PeopleErasure) and self._erasure is not None:
                return await self._erasure.get(
                    principal, operation_id, ceiling=self._ceiling(ceiling)
                )
            if not isinstance(row, PeopleOperation):
                raise NotFoundError("identity operation not found")
            return row

    async def correct(
        self,
        principal: Principal,
        person_id: UUID,
        request: PeopleCorrectionRequest,
        *,
        key: str,
        ceiling: Sensitivity,
    ) -> PeopleCorrectionResult:
        require_scope(principal, "people.write")
        if self._memory_for is None:
            raise NotFoundError("People correction is unavailable")
        request = PeopleCorrectionRequest.model_validate(request.model_dump())
        if request.operation in {"correct", "changed"}:
            if (
                not request.statement
                or not request.statement.strip()
                or not is_safe_text(request.statement)
            ):
                raise ToolValidationError("correction requires a safe statement")
        elif request.statement is not None:
            raise ToolValidationError("unexpected correction statement")
        if request.projection is not None and request.operation not in {"correct", "changed"}:
            raise ToolValidationError("structured replacement requires a correction or change")
        ceiling = self._ceiling(ceiling)
        operation_key = _key(principal, key) + ":correction"
        digest = canonical_json_sha256([str(person_id), request.model_dump(mode="json")])
        async with (
            self._uow_factory() as uow,
            uow.email.lock(principal),
            uow.people.lock(principal),
        ):
            await uow.sessions.get(request.session_id, principal)
            person = await uow.people.get(principal, person_id, ceiling=ceiling)
            if not isinstance(person, Person) or person.state == "merged":
                raise NotFoundError("person not found")
            receipt = await uow.events.get_by_derivation(operation_key + ":completed", principal)
            if receipt is not None:
                if receipt.payload["request_hash"] != digest:
                    raise ConflictError("People idempotency key was reused")
                replay = PeopleCorrectionResult.model_validate(receipt.payload["result"])
                if replay.belief is not None:
                    live = await uow.memories.get(replay.belief.id, principal)
                    if any(
                        SENSITIVITY_ORDER[level] > SENSITIVITY_ORDER[ceiling]
                        for level in (live.sensitivity, replay.belief.sensitivity)
                    ):
                        raise NotFoundError("person not found")
                return replay
            if person.revision != request.expected_revision:
                raise ConflictError("person revision changed")
            belief = await uow.memories.get(request.belief_id, principal)
            if SENSITIVITY_ORDER[belief.sensitivity] > SENSITIVITY_ORDER[ceiling]:
                raise NotFoundError("memory not found")
            if belief.store_position != request.expected_position:
                raise ConflictError("memory revision changed")
            if request.effective_at is not None and (
                request.operation != "changed"
                or not belief.valid_from <= request.effective_at <= self._clock.now()
            ):
                raise ToolValidationError("change date must fall between the fact start and now")
            from agent_core.application.people_identity import assignments_for

            links = await assignments_for(uow.people, principal, person_id, ceiling)
            affected = [
                r
                for r in links
                if isinstance(r, (PersonMemoryLink, RelationshipAssertion, PeopleCommitment))
                and r.belief_id == belief.id
            ]
            if not affected:
                raise NotFoundError("person fact not found")
            projection: RelationshipAssertion | PeopleCommitment | None = None
            if request.projection is not None:
                selected = next((row for row in affected if row.id == request.projection.id), None)
                if not isinstance(selected, (RelationshipAssertion, PeopleCommitment)) or (
                    selected.kind != request.projection.kind
                ):
                    raise NotFoundError("person projection not found")
                if selected.revision != request.projection.expected_revision:
                    raise ConflictError("person projection revision changed")
                values = selected.model_dump() | request.projection.model_dump(
                    exclude={"id", "expected_revision", "kind"}
                )
                projection = type(selected).model_validate(values)
                if person_id not in referenced_people(projection) or not is_safe_text(
                    projection.model_dump_json()
                ):
                    raise ToolValidationError("replacement must describe this person safely")
                for endpoint_id in referenced_people(projection):
                    endpoint = await uow.people.get(principal, endpoint_id, ceiling=ceiling)
                    if not isinstance(endpoint, Person) or endpoint.state == "merged":
                        raise NotFoundError("relationship endpoint not found")
                for endpoint_id in referenced_organizations(projection):
                    endpoint = await uow.people.get(principal, endpoint_id, ceiling=ceiling)
                    if not isinstance(endpoint, OrganizationReference):
                        raise NotFoundError("relationship endpoint not found")
            source_id = uuid5(NAMESPACE_URL, operation_key + ":source")
            updated = Person.model_validate(
                person.model_dump()
                | {
                    "revision": person.revision + 1,
                    "updated_at": max(
                        self._clock.now(), person.updated_at + timedelta(microseconds=1)
                    ),
                    "support_ids": [source_id],
                }
            )
            source = await self._assertion(
                uow,
                principal,
                session_id=request.session_id,
                key=operation_key,
                request_hash=digest,
                person=updated,
                text=(request.statement or f"Owner {request.operation} fact {belief.id}")
                + (
                    "\nOwner structured correction: " + request.projection.model_dump_json()
                    if request.projection is not None
                    else ""
                ),
            )
            result = await self._memory_for(principal).correct_from_owner(
                belief.id,
                session_id=request.session_id,
                source_event_id=source.event_sequence,
                operation=request.operation,
                statement=request.statement,
                effective_at=request.effective_at,
                expected_position=request.expected_position,
                ceiling=ceiling,
                existing_uow=uow,
            )
            if (
                result is not None
                and SENSITIVITY_ORDER[result.sensitivity] > SENSITIVITY_ORDER[ceiling]
            ):
                raise NotFoundError("memory not found")
            for row in affected:
                if request.operation == "remove":
                    await uow.people.erase(principal, [row.id])
                elif isinstance(row, (RelationshipAssertion, PeopleCommitment)):
                    retained: dict[str, object] = {}
                    if request.operation == "affirm":
                        assert result is not None
                        retained = {
                            "belief_id": result.id,
                            "support_ids": [source.id],
                        }
                        if isinstance(row, PeopleCommitment):
                            retained["state_source_id"] = source.id
                    elif request.operation == "changed" and isinstance(row, RelationshipAssertion):
                        retained["valid_to"] = request.effective_at or self._clock.now()
                    await uow.people.put(
                        row.model_copy(
                            update={
                                **retained,
                                "unresolved": row.unresolved
                                if request.operation in {"affirm", "changed"}
                                else True,
                                "revision": row.revision + 1,
                                "updated_at": max(
                                    self._clock.now(), row.updated_at + timedelta(microseconds=1)
                                ),
                            }
                        ),
                        expected_revision=row.revision,
                    )
            if projection is not None:
                assert result is not None
                fields = projection.model_dump() | {
                    "id": uuid5(NAMESPACE_URL, operation_key + ":projection"),
                    "revision": 1,
                    "created_at": self._clock.now(),
                    "updated_at": self._clock.now(),
                    "belief_id": result.id,
                    "support_ids": [source.id],
                    "unresolved": False,
                    "sensitivity": max(
                        (projection.sensitivity, result.sensitivity),
                        key=SENSITIVITY_ORDER.__getitem__,
                    ),
                }
                if isinstance(projection, RelationshipAssertion):
                    fields.update(valid_from=result.valid_from, valid_to=None)
                    replacement_projection: RelationshipAssertion | PeopleCommitment = (
                        RelationshipAssertion.model_validate(fields)
                    )
                else:
                    fields.update(state_source_id=source.id, interaction_ids=[])
                    replacement_projection = PeopleCommitment.model_validate(fields)
                await uow.people.put(replacement_projection, expected_revision=0)
            if result is not None and request.operation != "reject":
                await uow.people.put(
                    PersonMemoryLink(
                        id=uuid5(NAMESPACE_URL, operation_key + ":link"),
                        tenant_id=principal.tenant_id,
                        principal_id=principal.principal_id,
                        person_id=person_id,
                        belief_id=result.id,
                        sensitivity=result.sensitivity,
                        created_at=self._clock.now(),
                        updated_at=self._clock.now(),
                        support_ids=[source.id],
                    ),
                    expected_revision=0,
                )
            await uow.people.put(updated, expected_revision=person.revision)
            removal = None
            if request.operation == "remove":
                erasure_receipt = await uow.people.get(
                    principal, belief_erasure_id(belief.id), ceiling=ceiling
                )
                if isinstance(erasure_receipt, PeopleErasure):
                    removal = PeopleErasureService.view(erasure_receipt).model_copy(
                        update={
                            "scope": "One fact and its generated copies; original messages remain."
                        }
                    )
            response = PeopleCorrectionResult(
                person_revision=updated.revision,
                belief=None if result is None else MemoryView.from_record(result),
                removed=result is None,
                erasure=removal,
            )
            await uow.events.append(
                NewEvent(
                    session_id=request.session_id,
                    run_id=None,
                    event_type="people.correction_completed",
                    actor_type="user",
                    actor_id=principal.principal_id,
                    derivation_key=operation_key + ":completed",
                    payload={"request_hash": digest, "result": response.model_dump(mode="json")},
                )
            )
            return response

    async def forget(
        self,
        principal: Principal,
        person_id: UUID,
        request: PeopleForgetRequest,
        *,
        key: str,
        ceiling: Sensitivity,
    ) -> PeopleErasureView:
        if self._erasure is None:
            raise NotFoundError("People erasure is unavailable")
        return await self._erasure.forget(
            principal, person_id, request, key=key, ceiling=self._ceiling(ceiling)
        )
