"""Owner model-settings store contract (ADR-0119).

The in-memory adapter runs here; the PostgreSQL adapter runs the same
functions in ``tests/integration/test_repository_contracts_postgres.py``.
"""

from collections.abc import Awaitable, Callable
from datetime import timedelta

import pytest

from agent_core.adapters.persistence.memory import InMemoryModelSettingsStore
from agent_core.domain.agents import Principal
from agent_core.domain.errors import ConflictError
from agent_core.domain.messages import ReasoningEffort
from agent_core.domain.model_settings import ModelChoice, ModelSettings
from agent_core.ports.model_settings import ModelSettingsStore
from tests.contract.support import NOW, principal

type Contract = Callable[[ModelSettingsStore, Principal], Awaitable[None]]


def settings(owner: Principal, *, version: int = 1, chat_policy: str = "astra") -> ModelSettings:
    return ModelSettings(
        tenant_id=owner.tenant_id,
        principal_id=owner.principal_id,
        version=version,
        chat=ModelChoice(model_policy=chat_policy, reasoning_effort=ReasoningEffort.HIGH),
        memory=ModelChoice(model_policy="balanced", reasoning_effort=None),
        created_at=NOW + timedelta(seconds=version),
    )


async def assert_unsaved_settings_read_as_absent_and_the_head_wins(
    store: ModelSettingsStore, owner: Principal
) -> None:
    assert await store.current(owner) is None

    await store.append_version(settings(owner, version=1), expected_version=0)
    await store.append_version(settings(owner, version=2, chat_policy="fable"), expected_version=1)

    assert await store.current(owner) == settings(owner, version=2, chat_policy="fable")


async def assert_a_write_must_name_the_current_head(
    store: ModelSettingsStore, owner: Principal
) -> None:
    first = settings(owner, version=1)
    await store.append_version(first, expected_version=0)

    with pytest.raises(ConflictError):
        await store.append_version(settings(owner, version=2), expected_version=0)
    with pytest.raises(ConflictError):
        await store.append_version(settings(owner, version=3), expected_version=1)
    # A refused write leaves the head where it was.
    assert await store.current(owner) == first


async def assert_settings_never_cross_principals(
    store: ModelSettingsStore, owner: Principal
) -> None:
    await store.append_version(settings(owner, version=1), expected_version=0)

    other = owner.model_copy(update={"principal_id": f"{owner.principal_id}-other"})
    assert await store.current(other) is None
    await store.append_version(settings(other, version=1, chat_policy="fable"), expected_version=0)
    assert await store.current(owner) == settings(owner, version=1)
    assert await store.current(other) == settings(other, version=1, chat_policy="fable")


CONTRACTS: tuple[Contract, ...] = (
    assert_unsaved_settings_read_as_absent_and_the_head_wins,
    assert_a_write_must_name_the_current_head,
    assert_settings_never_cross_principals,
)


@pytest.mark.parametrize(
    "contract", CONTRACTS, ids=lambda contract: contract.__name__.removeprefix("assert_")
)
async def test_in_memory_model_settings_store(contract: Contract) -> None:
    await contract(InMemoryModelSettingsStore(), principal())


def test_a_choice_rejects_a_malformed_policy_name() -> None:
    with pytest.raises(ValueError):
        ModelChoice(model_policy="Not A Policy")
