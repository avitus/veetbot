"""PostgreSQL returns only a stored session title, as the in-memory store does (ADR-0411)."""

from agent_core.bootstrap import build
from tests.contract.session_title_parity_cases import a_read_never_derives_a_title
from tests.contract.support import principal
from tests.integration.m2_support import database_settings


async def test_a_read_never_derives_a_title() -> None:
    async with build(
        settings=database_settings(), principal=principal(), storage="postgres"
    ) as app:
        await a_read_never_derives_a_title(app.uow_factory)
