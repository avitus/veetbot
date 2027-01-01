"""The in-memory session repository returns only a stored title (ADR-0411)."""

from tests.contract.session_title_parity_cases import a_read_never_derives_a_title
from tests.contract.support import memory_uow_factory


async def test_a_read_never_derives_a_title() -> None:
    _, factory = await memory_uow_factory()
    await a_read_never_derives_a_title(factory)
