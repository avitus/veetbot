"""A session's title is the one a write stored; no read derives or writes one.

ADR-0411 retired the PostgreSQL-only recovery of a title from the first
``user.message.created`` event: every current path stores the title with the
first message, and the in-memory repository never derived one.
"""

from uuid import UUID

from agent_core.domain.events import NewEvent
from agent_core.domain.sessions import SessionTitleSource
from agent_core.ports.persistence import UnitOfWorkFactory
from tests.contract.support import NOW, principal, session

UNTITLED = UUID(int=0x7171)


async def a_read_never_derives_a_title(factory: UnitOfWorkFactory) -> None:
    owner = principal()
    async with factory() as uow:
        await uow.sessions.create(session().model_copy(update={"id": UNTITLED, "title": None}))
        await uow.events.append(
            NewEvent(
                session_id=UNTITLED,
                run_id=None,
                event_type="user.message.created",
                actor_type="principal",
                actor_id=owner.principal_id,
                payload={"content": [{"kind": "text", "text": "Plan the  garden"}]},
            )
        )
    async with factory() as uow:
        assert (await uow.sessions.get(UNTITLED, owner)).title is None
        listed = await uow.sessions.list(owner, limit=10)
        assert {item.id: item.title for item in listed}[UNTITLED] is None
        # An untitled session has nothing for the title pass to regenerate.
        assert not await uow.sessions.request_title(UNTITLED, owner, NOW)
    async with factory() as uow:
        stored = await uow.sessions.set_title_if_missing(UNTITLED, owner, "Plan the  garden")
        assert stored.title == "Plan the garden"
    async with factory() as uow:
        assert (await uow.sessions.get(UNTITLED, owner)).title == "Plan the garden"
        assert await uow.sessions.request_title(UNTITLED, owner, NOW)
        [pending] = await uow.sessions.pending_title_requests(owner, limit=10)
        assert pending.title_source is SessionTitleSource.FIRST_MESSAGE
        closed, changed = await uow.sessions.close(UNTITLED, owner, NOW)
        assert changed and closed.title == "Plan the garden"
